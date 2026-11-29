import csv
import hashlib
import json
from datetime import datetime
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction, OperationalError
from rest_framework.exceptions import ValidationError

from apps.datasets.models import DatasetSample, KneeAdjudication, KneeAnnotation
from apps.datasets.serializers import KneeAnnotationField
from apps.datasets.services.knee_label import knee_target


class Command(BaseCommand):
    help = "Validate expert decisions; write only with --apply. Original ratings are preserved."

    def add_arguments(self, parser):
        parser.add_argument("--preview", type=Path, required=True)
        parser.add_argument("--original-export", type=Path, required=True)
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--output", type=Path, required=True)

    def handle(self, *args, **options):
        try:
            report = self.run_import(options)
        except (ValueError, KeyError, OSError, ValidationError, OperationalError) as exc:
            raise CommandError(str(exc)) from exc
        options["output"].write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        self.stdout.write(json.dumps(report, indent=2))

    @transaction.atomic
    def run_import(self, options):
        content = options["preview"].read_bytes()
        plan = json.loads(content)
        digest = hashlib.sha256(content).hexdigest()
        for name, expected in plan["input_sha256"].items():
            path = Path(name)
            if not path.exists():
                path = Path.cwd().parent / name
            if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                raise CommandError(f"Input changed; regenerate preview: {name}")
        original = options["original_export"]
        snapshot = json.loads((original / "snapshot.json").read_text())
        if snapshot["dataset_id"] != plan["dataset_id"]:
            raise CommandError("Export and preview datasets differ.")
        frozen = {}
        for name, expected in snapshot["sha256"].items():
            path = original / name
            if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                raise CommandError(f"Original export changed: {name}")
            if name.startswith("annotator_"):
                with path.open(encoding="utf-8-sig", newline="") as stream:
                    for row in csv.DictReader(stream):
                        if row["record_id"]:
                            frozen[int(row["record_id"])] = row
        ids = [row["sample_id"] for row in plan["samples"]]
        if not ids or len(ids) != len(set(ids)):
            raise CommandError("Sample IDs must be nonempty and unique.")
        samples = {s.pk: s for s in DatasetSample.objects.select_for_update().filter(pk__in=ids)}
        if set(samples) != set(ids):
            raise CommandError("Samples missing from this database.")
        table_exists = KneeAdjudication._meta.db_table in connection.introspection.table_names()
        if options["apply"] and not table_exists:
            raise CommandError("Run migrate datasets before applying adjudications.")
        changes = []
        for row in plan["samples"]:
            sample = samples[row["sample_id"]]
            if (sample.dataset_id != plan["dataset_id"] or
                sample.dataset_video_id != row["dataset_video_id"] or
                sample.rep_assessment_id != row["rep_assessment_id"]):
                raise CommandError(f"Sample identity mismatch: {sample.pk}")
            latest = {}
            for record in KneeAnnotation.objects.filter(sample=sample).order_by("-created_at", "-id"):
                latest.setdefault(record.annotator_id, record)
            source_ids = sorted(row["original_record_ids"].values())
            if sorted(r.pk for r in latest.values()) != source_ids:
                raise CommandError(f"Ratings changed since export: {sample.pk}")
            for record in latest.values():
                old = frozen[record.pk]
                if (record.annotator_id is None or old["sample_id"] != str(sample.pk) or
                    json.loads(old["annotation_json"]) != record.annotation or
                    old["rubric_version"] != record.rubric_version):
                    raise CommandError(f"Original rating mismatch: {sample.pk}")
            annotation = KneeAnnotationField().to_internal_value(row["annotation"])
            if annotation is None or knee_target(annotation) != row["target"]:
                raise CommandError(f"Invalid final target: {sample.pk}")
            for side in ("left", "right"):
                knee = annotation[side]
                if (knee["grade"] == "aligned" and knee["direction"] != "none") or (knee["grade"] == "deviated" and knee["direction"] not in {"valgus", "varus", "uncertain"}):
                    raise CommandError(f"Invalid direction: {sample.pk} {side}")
            if not row["adjudicator"].strip():
                raise CommandError("Expert identifier is required.")
            values = dict(annotation=annotation, adjudicator=row["adjudicator"],
                decision_date=datetime.strptime(row["decision_date_as_entered"], "%m/%d/%Y").date(),
                source_record_ids=source_ids, import_sha256=digest)
            existing = KneeAdjudication.objects.filter(sample=sample).first() if table_exists else None
            if existing:
                if any(getattr(existing, key) != value for key, value in values.items()):
                    raise CommandError(f"Different adjudication already exists: {sample.pk}")
                action = "unchanged"
            else:
                action = "create"
                if options["apply"]:
                    KneeAdjudication.objects.create(sample=sample, **values)
            changes.append(dict(sample_id=sample.pk, target=row["target"], action=action))
        return dict(mode="applied" if options["apply"] else "dry_run", dataset_id=plan["dataset_id"],
            migration_required=not table_exists, import_sha256=digest, created=sum(r["action"] == "create" for r in changes),
            unchanged=sum(r["action"] == "unchanged" for r in changes), samples=changes)
