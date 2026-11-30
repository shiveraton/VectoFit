import csv
import hashlib
import json
from datetime import date
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.management import call_command, CommandError
from django.test import override_settings
from rest_framework.test import APITestCase

from apps.annotator import tests as annotator_tests
from apps.datasets.models import KneeAdjudication, KneeAnnotation
from apps.datasets.services.knee_label import knee_label_evidence
from apps.datasets.serializers import KneeAnnotationField
from rest_framework.exceptions import ValidationError
from apps.training.services.data_loader import prepare_knee_samples
from apps.validation.agreement import consensus_labels


def rating(left="aligned", right="aligned"):
    return {
        "left": {"grade": left, "direction": "uncertain"},
        "right": {"grade": right, "direction": "uncertain"},
        "notes": "",
    }


@override_settings(KNEE_TRAINING_ANNOTATOR_USERNAME="")
class AdjudicationTests(APITestCase):
    setUp = annotator_tests.AssignmentAccessTests.setUp

    def decisions(self):
        records = [
            KneeAnnotation.objects.create(
                sample=self.sample, annotator=user, annotation=value
            )
            for user, value in [(self.user, rating()), (self.other, rating("deviated"))]
        ]
        return records

    def test_expert_override_preserves_originals_and_detects_stale_rating(self):
        records = self.decisions()
        KneeAdjudication.objects.create(
            sample=self.sample,
            annotation=rating(),
            adjudicator="EXP",
            decision_date=date(2026, 10, 28),
            source_record_ids=[r.pk for r in records],
            import_sha256="a" * 64,
        )
        self.assertEqual(knee_label_evidence(self.sample)["target"], "good")
        self.assertEqual(consensus_labels(self.sample)["overall"], "disputed")
        report = prepare_knee_samples([self.dataset]).readiness_report()
        self.assertEqual(report["exclusion_counts"], {"missing_landmark_data": 1})
        self.assertEqual(KneeAnnotation.objects.count(), 2)
        KneeAnnotation.objects.create(
            sample=self.sample, annotator=self.user, annotation=rating()
        )
        self.assertEqual(
            knee_label_evidence(self.sample)["target"], "stale_adjudication"
        )

    def test_import_dry_run_apply_repeat_and_changed_ratings(self):
        records = self.decisions()
        with TemporaryDirectory() as temp:
            root = Path(temp)
            hashes = {}
            for label, record in zip(["01", "02"], records):
                p = root / f"annotator_{label}.csv"
                row = dict(
                    record_id=record.pk,
                    sample_id=self.sample.pk,
                    annotation_json=json.dumps(record.annotation),
                    rubric_version=record.rubric_version,
                )
                with p.open("w", newline="") as stream:
                    writer = csv.DictWriter(stream, fieldnames=list(row))
                    writer.writeheader()
                    writer.writerow(row)
                hashes[p.name] = hashlib.sha256(p.read_bytes()).hexdigest()
            (root / "snapshot.json").write_text(
                json.dumps(dict(dataset_id=self.dataset.pk, sha256=hashes))
            )
            annotation = rating()
            for side in ["left", "right"]:
                annotation[side]["direction"] = "none"
            row = dict(
                sample_id=self.sample.pk,
                dataset_video_id=self.sample.dataset_video_id,
                rep_assessment_id=self.sample.rep_assessment_id,
                annotation=annotation,
                target="good",
                adjudicator="EXP",
                decision_date_as_entered="10/28/2026",
                original_record_ids=dict(A=records[0].pk, B=records[1].pk),
            )
            preview = root / "preview.json"
            preview.write_text(
                json.dumps(
                    dict(dataset_id=self.dataset.pk, input_sha256={}, samples=[row])
                )
            )
            kwargs = dict(
                preview=preview,
                original_export=root,
                output=root / "report.json",
                stdout=StringIO(),
            )
            call_command("import_knee_adjudications", **kwargs)
            self.assertEqual(KneeAdjudication.objects.count(), 0)
            call_command("import_knee_adjudications", apply=True, **kwargs)
            call_command("import_knee_adjudications", apply=True, **kwargs)
            self.assertEqual(KneeAdjudication.objects.count(), 1)
            self.assertEqual(KneeAnnotation.objects.count(), 2)
            KneeAnnotation.objects.create(
                sample=self.sample, annotator=self.user, annotation=rating()
            )
            with self.assertRaises(CommandError):
                call_command("import_knee_adjudications", apply=True, **kwargs)
            self.assertEqual(KneeAdjudication.objects.count(), 1)


class AnnotationCautionsTests(APITestCase):
    def test_historical_cautions_are_accepted_and_preserved(self):
        annotation = rating()
        annotation["cautions"] = {"lateral_foot_shift": True, "poor_visibility": False}
        self.assertEqual(
            KneeAnnotationField().to_internal_value(annotation), annotation
        )

    def test_cautions_do_not_hide_invalid_grades_or_invalid_flags(self):
        for grade, flag in [(None, False), ("aligned", "false")]:
            annotation = rating(grade)
            annotation["cautions"] = {
                "lateral_foot_shift": flag,
                "poor_visibility": False,
            }
            with self.assertRaises(ValidationError):
                KneeAnnotationField().to_internal_value(annotation)
