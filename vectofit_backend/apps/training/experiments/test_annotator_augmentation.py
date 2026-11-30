import hashlib
import json
from pathlib import Path

import numpy as np
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from vectofit_backend.apps.training.experiments.compare_annotator_labels import (
    extended_metrics,
    mapped_folds,
    prepare_conditions,
)
from apps.training.management.commands.optimize_knee_geometry import (
    feature_matrices,
    fit_model,
    mirrored_columns,
    model_for,
    scores,
    select_model,
)
from apps.training.services.trainer import training_environment


def export_variants(rows, y, annotator, matrix, output):
    X = matrix["X"]
    reflected = X[:, mirrored_columns(matrix["columns"])]
    records = []
    duplicates = 0
    for index, row in enumerate(rows):
        identical = bool(np.allclose(X[index], reflected[index], equal_nan=True))
        duplicates += identical
        for transform, values in (("original", X[index]), ("mirror", reflected[index])):
            records.append(
                {
                    "variant_id": f"{row['sample_id']}:{transform}",
                    "source_sample_id": row["sample_id"],
                    "participant": row["participant"],
                    "label": int(y[index]),
                    "label_origin": (
                        "original_rating"
                        if transform == "original"
                        else "inferred_label_preserving_transform"
                    ),
                    "transform": transform,
                    "identical_to_parent": identical if transform == "mirror" else True,
                    "features": values.tolist(),
                }
            )
    payload = {
        "annotator": annotator,
        "feature_order": matrix["columns"],
        "real_reps": len(rows),
        "synthetic_variants": len(rows),
        "identical_mirrors": duplicates,
        "independent_participants": len({r["participant"] for r in rows}),
        "usage": "Training variants only. Partition REAL participants first, then generate variants within training folds. Validation and test sets contain real reps only.",
        "rows": records,
    }
    (output / "training_variants.json").write_text(
        json.dumps(payload, indent=2, allow_nan=False)
    )
    return {
        key: value
        for key, value in payload.items()
        if key not in {"rows", "feature_order"}
    }


def run_augmentation(rows, y, condition, baselines, plan, output, progress):
    groups = np.asarray([r["participant"] for r in rows])
    matrices = feature_matrices(rows)
    matrices = {name: matrices[name] for name in plan["feature_sets"]}
    results = []
    for seed, baseline in baselines.items():
        original = baseline["conditions"][condition]
        if [r["sample_id"] for r in original["predictions"]] != [
            r["sample_id"] for r in rows
        ]:
            raise ValueError("Baseline sample order changed")
        np.testing.assert_array_equal([r["label"] for r in original["predictions"]], y)
        records = [r for r in baseline["folds"] if r["condition"] == condition]
        folds = mapped_folds(rows, {"folds": records})
        prediction = np.full(len(rows), -1)
        fitted = []
        for index, ((train, test), reference) in enumerate(zip(folds, records)):
            path = output / f"seed_{seed}_fold_{index}.json"
            if path.exists():
                record = json.loads(path.read_text())
                if (
                    record["train_sample_ids"] != reference["train_sample_ids"]
                    or record["test_sample_ids"] != reference["test_sample_ids"]
                ):
                    raise ValueError("Cached augmentation folds changed")
            else:
                local = {
                    rows[i]["sample_id"]: position for position, i in enumerate(train)
                }
                inner = [
                    (
                        np.asarray([local[i] for i in fold["train_sample_ids"]]),
                        np.asarray([local[i] for i in fold["validation_sample_ids"]]),
                    )
                    for fold in reference["inner_folds"]
                ]
                training = {
                    name: {"X": matrix["X"][train], "columns": matrix["columns"]}
                    for name, matrix in matrices.items()
                }
                selected, trials = select_model(
                    training,
                    y[train],
                    groups[train],
                    plan["candidates"],
                    plan["thresholds"],
                    mirror=True,
                    inner_folds=inner,
                    average_mirror=False,
                )
                matrix = matrices[selected["feature_set"]]
                model = model_for(selected["config"], y[train])
                fit_model(
                    model, matrix["X"][train], y[train], matrix["columns"], mirror=True
                )
                values = scores(model, matrix["X"][test])
                changed = mirrored_columns(matrix["columns"]) != list(
                    range(len(matrix["columns"]))
                )
                record = {
                    "seed": seed,
                    "fold": index,
                    "selected": selected,
                    "trials": trials,
                    "train_sample_ids": reference["train_sample_ids"],
                    "test_sample_ids": reference["test_sample_ids"],
                    "inner_folds": reference["inner_folds"],
                    "synthetic_training_count": len(train) if changed else 0,
                    "scores": values.tolist(),
                    "predictions": (values >= selected["threshold"])
                    .astype(int)
                    .tolist(),
                }
                path.write_text(json.dumps(record, indent=2))
            prediction[test] = record["predictions"]
            fitted.append(record)
            progress(
                f"Finished training-only augmentation seed {seed}, participant fold {index + 1}/5"
            )
        if np.any(prediction < 0):
            raise ValueError("Incomplete real test predictions")
        result = {
            "seed": seed,
            "real_only": original["own_label_metrics"]["selected_geometry"],
            "augmented": extended_metrics(y, prediction),
            "folds": fitted,
            "predictions": [
                {
                    "sample_id": r["sample_id"],
                    "participant": r["participant"],
                    "label": int(y[i]),
                    "real_only": original["predictions"][i]["selected_geometry"],
                    "augmented": int(prediction[i]),
                }
                for i, r in enumerate(rows)
            ],
        }
        (output / f"seed_{seed}_results.json").write_text(json.dumps(result, indent=2))
        results.append(result)
        progress(
            f"Seed {seed}: real-only {result['real_only']['accuracy']:.1%}; augmented {result['augmented']['accuracy']:.1%}"
        )
    return results


class Command(BaseCommand):
    help = "Generate inspectable mirrored variants and evaluate training-only augmentation on real held-out people."

    def add_arguments(self, parser):
        parser.add_argument("--snapshot", required=True)
        parser.add_argument("--annotations", required=True)
        parser.add_argument("--baseline-dir", required=True)
        parser.add_argument("--output-dir", required=True)
        parser.add_argument(
            "--annotator", default=settings.KNEE_TRAINING_ANNOTATOR_USERNAME
        )

    def handle(self, *args, **options):
        snapshot = json.loads(Path(options["snapshot"]).read_text())
        annotations = json.loads(Path(options["annotations"]).read_text())
        baseline_dir = Path(options["baseline_dir"])
        baseline_plan = json.loads((baseline_dir / "plan.json").read_text())
        for data, key in (
            (snapshot, "snapshot_sha256"),
            (annotations, "annotations_sha256"),
        ):
            if (
                hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
                != baseline_plan[key]
            ):
                raise CommandError("Input data differ from the real-only baseline")
        annotator = next(
            (
                a
                for a in annotations["annotators"]
                if a["username"] == options["annotator"]
            ),
            None,
        )
        if annotator is None:
            raise CommandError("Annotator is absent from the frozen original ratings")
        rows, labels, excluded = prepare_conditions(snapshot, annotations)
        condition = f"annotator_{annotator['id']}"
        y = labels[condition]
        baselines = {
            seed: json.loads((baseline_dir / f"seed_{seed}_results.json").read_text())
            for seed in baseline_plan["seeds"]
        }
        output = Path(options["output_dir"])
        output.mkdir(parents=True, exist_ok=True)
        plan = {
            "annotator": annotator,
            "environment": training_environment(),
            "baseline_plan_sha256": hashlib.sha256(
                json.dumps(baseline_plan, sort_keys=True).encode()
            ).hexdigest(),
            "baseline_results_sha256": hashlib.sha256(
                json.dumps(baselines, sort_keys=True).encode()
            ).hexdigest(),
            "feature_sets": baseline_plan["feature_sets"],
            "candidates": baseline_plan["candidates"],
            "thresholds": baseline_plan["thresholds"],
            "paired_exclusions": excluded,
            "augmentation": "left/right feature permutation within inner and outer training folds only; both copies half-weighted",
            "inference": "original real features only; no test-time mirroring or synthetic test cases",
            "invariant_profiles": "no copies are added when every feature is already left/right invariant",
            "interpretation": "synthetic variants do not add independent people; exploratory on previously examined participants",
        }
        path = output / "plan.json"
        if path.exists() and json.loads(path.read_text()) != plan:
            raise CommandError("Output belongs to a different augmentation plan")
        path.write_text(json.dumps(plan, indent=2))
        export = export_variants(
            rows, y, annotator, feature_matrices(rows)["geometry"], output
        )
        self.stdout.write(
            f"Generated {export['synthetic_variants']} mirrored variants from {export['real_reps']} real reps; held-out evaluation remains real-only"
        )
        self.stdout.flush()
        results = run_augmentation(
            rows, y, condition, baselines, plan, output, self.stdout.write
        )
        summary = {
            name: {
                key: float(np.mean([r[name][key] for r in results]))
                for key in (
                    "accuracy",
                    "balanced_accuracy",
                    "macro_f1",
                    "bad_recall",
                    "good_recall",
                )
            }
            for name in ("real_only", "augmented")
        }
        (output / "summary.json").write_text(
            json.dumps(
                {
                    "plan": plan,
                    "export": export,
                    "summary": summary,
                    "seeds": [
                        {
                            k: v
                            for k, v in r.items()
                            if k not in {"folds", "predictions"}
                        }
                        for r in results
                    ],
                },
                indent=2,
            )
        )
        lines = [
            "Training-only synthetic augmentation",
            "",
            f"Annotator: {annotator['username']}",
            f"{len(rows)} real reps; {export['synthetic_variants']} mirrored variants; {export['independent_participants']} independent people.",
            "Real held-out participants, original labels, outer folds, inner folds, candidates, thresholds, and features match the real-only baseline.",
            "Synthetic data are generated only after selecting training folds. Synthetic variants never enter validation or test sets.",
            "Original and mirrored training copies share the original sample's weight. Already invariant feature profiles are not duplicated.",
            "Inference uses original real inputs only.",
            "",
            "Seed | Real-only accuracy | Augmented accuracy",
        ]
        lines += [
            f"{r['seed']} | {r['real_only']['accuracy']:.1%} | {r['augmented']['accuracy']:.1%}"
            for r in results
        ]
        lines += ["", "Method | Mean accuracy | Balanced accuracy | Good recall"]
        lines += [
            f"{name} | {m['accuracy']:.1%} | {m['balanced_accuracy']:.1%} | {m['good_recall']:.1%}"
            for name, m in summary.items()
        ]
        lines += [
            "",
            plan["interpretation"],
            "The JSON export is inspectable provenance, not a ready-made train/test split.",
        ]
        (output / "report.txt").write_text("\n".join(lines) + "\n")
        self.stdout.write(json.dumps(summary, indent=2))
