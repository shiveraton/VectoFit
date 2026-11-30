import hashlib
import json
from pathlib import Path

import numpy as np
from django.core.management.base import BaseCommand, CommandError
from sklearn.model_selection import GroupKFold

from apps.analytics.services import fppa
from apps.analytics.services.knee_geometry import PROFILE_COLUMNS
from apps.analytics.services.knee_movement import movement_features
from apps.datasets.models import DatasetSample
from apps.training.models import TrainingJob
from apps.training.services.data_loader import (
    _fppa_frames_from_landmark_series,
    _required_training_frame_rate,
)
from apps.training.services.geometry_selection import (
    configurations,
    model_for,
    scores,
    select_model,
)
from apps.training.services.geometry_training import THRESHOLDS
from apps.training.management.commands.compare_motion_features import metrics


def extract_rows(job):
    rows = job.training_manifest["samples"]
    records = {
        s.pk: s
        for s in DatasetSample.objects.filter(
            pk__in=[r["sample_id"] for r in rows]
        ).select_related("rep_assessment", "dataset")
    }
    movement = []
    for row in rows:
        sample = records[row["sample_id"]]
        frames = _fppa_frames_from_landmark_series(
            sample.rep_assessment.landmark_series
        )
        width = next(
            (int(f["source_width"]) for f in frames if f.get("source_width")), 1280
        )
        height = next(
            (int(f["source_height"]) for f in frames if f.get("source_height")), 720
        )
        fps, _ = _required_training_frame_rate(sample, sample.dataset)
        baseline, meta = fppa.extract_fppa_features(
            frames,
            frame_width=width,
            frame_height=height,
            native_fps=fps,
            include_trace=True,
        )
        if (
            not meta["valid"]
            or meta["bottom_offset"] != row["fppa_metadata"]["bottom_offset"]
        ):
            raise CommandError(f"Trajectory changed for sample {sample.pk}")
        if not all(
            np.isclose(baseline[k], row["features"][k]) for k in fppa.M1_FEATURES
        ):
            raise CommandError(f"FPPA changed for sample {sample.pk}")
        movement.append(movement_features(meta["trace"], meta["bottom_offset"]))
    return rows, movement


class Command(BaseCommand):
    help = "Compare added movement features using a completed geometry job's frozen labels and folds."

    def add_arguments(self, parser):
        parser.add_argument("--job", type=int, default=46)
        parser.add_argument("--output-dir", required=True)

    def handle(self, *args, **options):
        job = TrainingJob.objects.get(pk=options["job"])
        if job.algorithm != "geometry_auto" or job.status != "COMPLETED":
            raise CommandError("A completed geometry job is required")
        rows, movement = extract_rows(job)
        output = Path(options["output_dir"])
        output.mkdir(parents=True, exist_ok=True)
        snapshot = {
            "job": job.pk,
            "manifest": job.training_manifest,
            "movement": movement,
        }
        digest = hashlib.sha256(
            json.dumps(snapshot, sort_keys=True).encode()
        ).hexdigest()
        plan = {
            "snapshot_sha256": digest,
            "profiles": ["geometry", "combined", "symmetric"],
            "candidates": configurations(),
            "thresholds": THRESHOLDS,
            "inner_folds": "GroupKFold(3)",
            "outer_folds": "exact source job partitions",
            "interpretation": "Exploratory paired comparison on previously examined participants",
        }
        plan_path = output / "plan.json"
        if plan_path.exists() and json.loads(plan_path.read_text()) != plan:
            raise CommandError("Output directory belongs to a different experiment")
        plan_path.write_text(json.dumps(plan, indent=2))
        (output / "snapshot.json").write_text(json.dumps(snapshot, indent=2))
        y = np.asarray([int(r["target"] == "good") for r in rows])
        groups = np.asarray([r["participant_group"] for r in rows])
        lookup = {r["sample_id"]: i for i, r in enumerate(rows)}
        matrices = {}
        for profile in plan["profiles"]:
            columns = list(PROFILE_COLUMNS[profile])
            values = [{k: r["features"][k] for k in columns} for r in rows]
            matrices[profile] = {
                "columns": columns,
                "X": np.asarray([[r[k] for k in columns] for r in values], dtype=float),
            }
            columns = columns + sorted(movement[0])
            matrices[profile + "_movement"] = {
                "columns": columns,
                "X": np.asarray(
                    [
                        [{**r, **m}[k] for k in columns]
                        for r, m in zip(values, movement)
                    ],
                    dtype=float,
                ),
            }
        records = []
        self.stdout.write(
            f"Comparing {len(rows)} repetitions, {len(set(groups))} participants, {len(movement[0])} new features",
            ending="\n",
        )
        self.stdout.flush()
        for number, fold in enumerate(job.training_manifest["folds"]):
            path = output / f"fold_{number + 1}.json"
            if path.exists():
                records.append(json.loads(path.read_text()))
                continue
            train = np.asarray([lookup[sid] for sid in fold["train_sample_ids"]])
            test = np.asarray([lookup[sid] for sid in fold["test_sample_ids"]])
            if set(groups[train]) & set(groups[test]):
                raise CommandError("Participant overlap in saved folds")
            inner = list(GroupKFold(3).split(y[train], groups=groups[train]))
            record = {
                "repeat": fold["repeat"],
                "seed": fold["seed"],
                "sample_ids": [rows[i]["sample_id"] for i in test],
                "labels": y[test].tolist(),
                "arms": {},
            }
            for arm in ("baseline", "movement"):
                names = [
                    name
                    for name in matrices
                    if name.endswith("_movement") == (arm == "movement")
                ]
                training = {
                    name: {**matrices[name], "X": matrices[name]["X"][train]}
                    for name in names
                }
                if arm == "baseline":
                    selected, trials = fold["selected"], fold["inner_trials"]
                else:
                    selected, trials = select_model(
                        training,
                        y[train],
                        groups[train],
                        configurations(),
                        THRESHOLDS,
                        inner_folds=inner,
                    )
                matrix = matrices[selected["feature_set"]]
                model = model_for(selected["config"], y[train])
                model.fit(matrix["X"][train], y[train])
                values = scores(model, matrix["X"][test])
                record["arms"][arm] = {
                    "selected": selected,
                    "trials": trials,
                    "predictions": (values >= selected["threshold"])
                    .astype(int)
                    .tolist(),
                }
            path.write_text(json.dumps(record, indent=2))
            records.append(record)
            self.stdout.write(
                f"Completed paired fold {number + 1}/{len(job.training_manifest['folds'])}"
            )
            self.stdout.flush()
        summary = {
            "job": job.pk,
            "source_accuracy": job.metrics["accuracy"],
            "plan": plan,
            "arms": {},
        }
        for arm in ("baseline", "movement"):
            actual = [v for r in records for v in r["labels"]]
            predicted = [v for r in records for v in r["arms"][arm]["predictions"]]
            summary["arms"][arm] = metrics(actual, predicted)
            summary["arms"][arm]["repeats"] = [
                {
                    "repeat": repeat,
                    **metrics(
                        [
                            v
                            for r in records
                            if r["repeat"] == repeat
                            for v in r["labels"]
                        ],
                        [
                            v
                            for r in records
                            if r["repeat"] == repeat
                            for v in r["arms"][arm]["predictions"]
                        ],
                    ),
                }
                for repeat in sorted({r["repeat"] for r in records})
            ]
        saved = {
            (r["repeat"], r["sample_id"]): r["prediction"]
            for r in job.metrics["oof_predictions"]
        }
        reproduced = all(
            saved[(r["repeat"], sid)] == pred
            for r in records
            for sid, pred in zip(r["sample_ids"], r["arms"]["baseline"]["predictions"])
        )
        if not reproduced or not np.isclose(
            summary["arms"]["baseline"]["accuracy"], job.metrics["accuracy"]
        ):
            raise CommandError(
                "Baseline did not reproduce the source accuracy; inspect saved folds before interpreting movement results"
            )
        summary["accuracy_change"] = (
            summary["arms"]["movement"]["accuracy"]
            - summary["arms"]["baseline"]["accuracy"]
        )
        (output / "summary.json").write_text(json.dumps(summary, indent=2))
        self.stdout.write(json.dumps(summary, indent=2))
