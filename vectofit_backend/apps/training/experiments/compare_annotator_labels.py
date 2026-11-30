import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np
from django.core.management.base import BaseCommand, CommandError
from sklearn.model_selection import GroupKFold

from apps.datasets.services.knee_label import knee_target
from apps.training.management.commands.compare_motion_features import estimator, metrics
from apps.training.management.commands.optimize_knee_geometry import (
    configurations,
    feature_matrices,
    model_for,
    scores,
    select_model,
)
from apps.training.services.trainer import training_environment


def isolated_target(records, annotator_id):
    matching = [r for r in records if r["annotator_id"] == annotator_id]
    if not matching:
        return "missing"
    latest = max(
        matching, key=lambda r: (datetime.fromisoformat(r["created_at"]), r["id"])
    )
    return knee_target(latest["annotation"])


def prepare_conditions(snapshot, annotations):
    source = {r["sample_id"]: r for r in annotations["rows"]}
    if len(source) != len(annotations["rows"]):
        raise ValueError("Duplicate samples in annotation export")
    raters = annotations["annotators"]
    if len(raters) != 2 or len({r["id"] for r in raters}) != 2:
        raise ValueError("Exactly two distinct original annotators are required")
    names = {r["id"]: f"annotator_{r['id']}" for r in raters}
    rows, labels, exclusions = (
        [],
        {name: [] for name in [*names.values(), "adjudicated"]},
        [],
    )
    for row in snapshot["rows"]:
        if row["sample_id"] not in source:
            raise ValueError("Frozen sample is missing from annotation export")
        records = source[row["sample_id"]]["annotations"]
        targets = {names[r["id"]]: isolated_target(records, r["id"]) for r in raters}
        invalid = {
            name: value
            for name, value in targets.items()
            if value not in {"good", "bad"}
        }
        if invalid:
            exclusions.append({"sample_id": row["sample_id"], "targets": invalid})
            continue
        if row["label"] not in {"good", "bad"}:
            raise ValueError("Adjudicated control has no binary label")
        rows.append(row)
        for name, target in targets.items():
            labels[name].append(int(target == "good"))
        labels["adjudicated"].append(int(row["label"] == "good"))
    if not rows or any(set(y) != {0, 1} for y in labels.values()):
        raise ValueError("Every label condition must contain both classes")
    return rows, {name: np.asarray(y) for name, y in labels.items()}, exclusions


def mapped_folds(rows, reference):
    lookup = {r["sample_id"]: i for i, r in enumerate(rows)}
    if len(lookup) != len(rows):
        raise ValueError("Duplicate feature samples")
    groups = np.asarray([r["participant"] for r in rows])
    tested = []
    result = []
    for fold in reference["folds"]:
        train = np.asarray(
            [lookup[i] for i in fold["train_sample_ids"] if i in lookup], dtype=int
        )
        test = np.asarray(
            [lookup[i] for i in fold["test_sample_ids"] if i in lookup], dtype=int
        )
        if not len(train) or not len(test) or set(groups[train]) & set(groups[test]):
            raise ValueError("Invalid reference participant split")
        if set(train) & set(test) or set(train) | set(test) != set(range(len(rows))):
            raise ValueError("Reference fold is not a complete partition")
        tested.extend(test.tolist())
        result.append((train, test))
    if sorted(tested) != list(range(len(rows))):
        raise ValueError("Reference folds must test every paired sample once")
    return result


def extended_metrics(y, pred):
    result = metrics(y, pred)
    matrix = result["confusion_matrix"]
    result["bad_recall"] = matrix[0][0] / sum(matrix[0]) if sum(matrix[0]) else None
    result["good_recall"] = matrix[1][1] / sum(matrix[1]) if sum(matrix[1]) else None
    return result


def run_comparison(rows, labels, references, plan, output, progress):
    groups = np.asarray([r["participant"] for r in rows])
    matrices = feature_matrices(rows)
    matrices = {name: matrices[name] for name in plan["feature_sets"]}
    baseline_columns = sorted(rows[0]["baseline"])
    baseline = np.asarray(
        [[r["baseline"][c] for c in baseline_columns] for r in rows], dtype=float
    )
    results = []
    for seed, reference in references.items():
        folds = mapped_folds(rows, reference)
        predictions = {
            name: {
                method: np.full(len(rows), -1)
                for method in ("majority", "fixed_fppa", "selected_geometry")
            }
            for name in labels
        }
        records = []
        for index, (train, test) in enumerate(folds):
            inner = list(
                GroupKFold(n_splits=3).split(np.zeros(len(train)), groups=groups[train])
            )

            def fit_condition(item):
                condition, y = item
                if len(np.unique(y[train])) != 2:
                    raise ValueError(
                        f"{condition} outer training fold is missing a class"
                    )
                path = output / f"seed_{seed}_fold_{index}_{condition}.json"
                if path.exists():
                    record = json.loads(path.read_text())
                    if record["train_sample_ids"] != [
                        rows[i]["sample_id"] for i in train
                    ] or record["test_sample_ids"] != [
                        rows[i]["sample_id"] for i in test
                    ]:
                        raise ValueError("Cached sample partitions changed")
                else:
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
                        inner_folds=inner,
                    )
                    X = matrices[selected["feature_set"]]["X"]
                    model = model_for(selected["config"], y[train])
                    model.fit(X[train], y[train])
                    values = scores(model, X[test])
                    fixed = estimator({"kind": "xgboost", "max_depth": 2}, y[train])
                    fixed.fit(baseline[train], y[train])
                    record = {
                        "seed": seed,
                        "fold": index,
                        "condition": condition,
                        "train_sample_ids": [rows[i]["sample_id"] for i in train],
                        "test_sample_ids": [rows[i]["sample_id"] for i in test],
                        "inner_folds": [
                            {
                                "train_sample_ids": [
                                    rows[train[i]]["sample_id"] for i in itrain
                                ],
                                "validation_sample_ids": [
                                    rows[train[i]]["sample_id"] for i in ival
                                ],
                            }
                            for itrain, ival in inner
                        ],
                        "selected": selected,
                        "trials": trials,
                        "scores": values.tolist(),
                        "predictions": {
                            "majority": [int(np.mean(y[train]) >= 0.5)] * len(test),
                            "fixed_fppa": fixed.predict(baseline[test])
                            .astype(int)
                            .tolist(),
                            "selected_geometry": (values >= selected["threshold"])
                            .astype(int)
                            .tolist(),
                        },
                    }
                    path.write_text(json.dumps(record, indent=2))
                return condition, record

            with ThreadPoolExecutor(max_workers=len(labels)) as executor:
                fitted = list(executor.map(fit_condition, labels.items()))
            for condition, record in fitted:
                for method, pred in record["predictions"].items():
                    predictions[condition][method][test] = pred
                records.append(record)
            progress(
                f"Finished label comparison seed {seed}, participant fold {index + 1}/5"
            )
        condition_results = {}
        for condition, methods in predictions.items():
            if any(np.any(pred < 0) for pred in methods.values()):
                raise ValueError("Some paired samples were not evaluated")
            condition_results[condition] = {
                "own_label_metrics": {
                    method: extended_metrics(labels[condition], pred)
                    for method, pred in methods.items()
                },
                "cross_label_metrics": {
                    other: extended_metrics(y, methods["selected_geometry"])
                    for other, y in labels.items()
                },
                "predictions": [
                    {
                        "sample_id": r["sample_id"],
                        "participant": r["participant"],
                        "label": int(labels[condition][i]),
                        **{method: int(pred[i]) for method, pred in methods.items()},
                    }
                    for i, r in enumerate(rows)
                ],
            }
        result = {"seed": seed, "conditions": condition_results, "folds": records}
        (output / f"seed_{seed}_results.json").write_text(json.dumps(result, indent=2))
        results.append(result)
        progress(
            json.dumps(
                {
                    "seed": seed,
                    "accuracy": {
                        name: r["own_label_metrics"]["selected_geometry"]["accuracy"]
                        for name, r in condition_results.items()
                    },
                }
            )
        )
    return results


def write_summary(rows, labels, results, plan, output):
    summary = {}
    for condition, y in labels.items():
        methods = {}
        for method in ("majority", "fixed_fppa", "selected_geometry"):
            values = [
                r["conditions"][condition]["own_label_metrics"][method] for r in results
            ]
            methods[method] = {
                "mean_accuracy": float(np.mean([v["accuracy"] for v in values])),
                "accuracy_range": [
                    min(v["accuracy"] for v in values),
                    max(v["accuracy"] for v in values),
                ],
                "mean_balanced_accuracy": float(
                    np.mean([v["balanced_accuracy"] for v in values])
                ),
                "mean_macro_f1": float(np.mean([v["macro_f1"] for v in values])),
                "mean_bad_recall": float(np.mean([v["bad_recall"] for v in values])),
                "mean_good_recall": float(np.mean([v["good_recall"] for v in values])),
            }
        cross = {
            other: {
                key: float(
                    np.mean(
                        [
                            r["conditions"][condition]["cross_label_metrics"][other][
                                key
                            ]
                            for r in results
                        ]
                    )
                )
                for key in (
                    "accuracy",
                    "balanced_accuracy",
                    "macro_f1",
                    "good_recall",
                    "bad_recall",
                )
            }
            for other in labels
        }
        summary[condition] = {
            "class_counts": {"bad": int(np.sum(y == 0)), "good": int(np.sum(y == 1))},
            "methods": methods,
            "cross_label_metrics": cross,
        }
    payload = {
        "plan": plan,
        "reps": len(rows),
        "participants": len({r["participant"] for r in rows}),
        "summary": summary,
        "pairwise_label_disagreements": {
            f"{a} vs {b}": int(np.sum(labels[a] != labels[b]))
            for index, a in enumerate(labels)
            for b in list(labels)[index + 1 :]
        },
        "seeds": [
            {
                "seed": r["seed"],
                "conditions": {
                    name: values["own_label_metrics"]
                    for name, values in r["conditions"].items()
                },
            }
            for r in results
        ],
    }
    (output / "summary.json").write_text(json.dumps(payload, indent=2))
    display = {f"annotator_{a['id']}": a["username"] for a in plan["annotators"]}
    display["adjudicated"] = "Adjudicated control"
    lines = [
        "Original annotator isolation experiment",
        "",
        f"Same {payload['reps']} reps and {payload['participants']} participants in all three label conditions.",
        "Original annotator targets use only that annotator's latest rating; adjudication and the other rating are bypassed.",
        "Original database records and adjudications were not modified.",
        "",
        "Label source | Bad / good | Majority accuracy | Fixed FPPA accuracy | Selected geometry accuracy | Range | Balanced accuracy | Good recall",
    ]
    for condition, values in summary.items():
        m = values["methods"]
        selected = m["selected_geometry"]
        low, high = selected["accuracy_range"]
        counts = values["class_counts"]
        lines.append(
            f"{display[condition]} | {counts['bad']} / {counts['good']} | {m['majority']['mean_accuracy']:.1%} | {m['fixed_fppa']['mean_accuracy']:.1%} | {selected['mean_accuracy']:.1%} | {low:.1%}-{high:.1%} | {selected['mean_balanced_accuracy']:.1%} | {selected['mean_good_recall']:.1%}"
        )
    lines += [
        "",
        "Selected models evaluated against the same final labels:",
        "Training labels | Final-label accuracy | Final-label balanced accuracy",
    ]
    for condition, values in summary.items():
        cross = values["cross_label_metrics"]["adjudicated"]
        lines.append(
            f"{display[condition]} | {cross['accuracy']:.1%} | {cross['balanced_accuracy']:.1%}"
        )
    lines += ["", "Pairwise label disagreements:"]
    lines += [
        f"{names}: {count}/{len(rows)}"
        for names, count in payload["pairwise_label_disagreements"].items()
    ]
    lines += [
        "",
        "The three original outer participant partitions are reused unchanged. Inner GroupKFold assignments ignore labels and are identical across conditions.",
        "All preprocessing, class weighting, feature/model selection, and thresholds use only each condition's training labels.",
        "Fixed FPPA: six features, XGBoost depth 2, 100 trees, learning rate .1, fold-local class weighting, threshold .5.",
        "Selected geometry: same 12 candidates, three feature profiles, and training-only thresholds for all conditions.",
        "The control was rerun under the same label-independent inner folds; historical scores are not substituted.",
        "Higher within-annotator accuracy means that rater's labels were easier for this pipeline to predict; it does not establish that rater is more accurate or that adjudication is wrong.",
        "Cross-label evaluations are saved in each seed result and never used for model selection.",
        "These are exploratory comparisons on repeatedly examined data, not independent validation.",
    ]
    (output / "report.txt").write_text("\n".join(lines) + "\n")
    return summary


class Command(BaseCommand):
    help = "Compare each original knee annotator against a matched adjudicated control."

    def add_arguments(self, parser):
        parser.add_argument("--snapshot", required=True)
        parser.add_argument("--annotations", required=True)
        parser.add_argument("--reference-dir", required=True)
        parser.add_argument("--output-dir", required=True)

    def handle(self, *args, **options):
        snapshot = json.loads(Path(options["snapshot"]).read_text())
        annotations = json.loads(Path(options["annotations"]).read_text())
        if snapshot["dataset_id"] != annotations["dataset_id"]:
            raise CommandError("Annotation export belongs to a different dataset")
        rows, labels, exclusions = prepare_conditions(snapshot, annotations)
        output = Path(options["output_dir"])
        output.mkdir(parents=True, exist_ok=True)
        seeds = [42, 142, 242]
        references = {
            seed: json.loads(
                (
                    Path(options["reference_dir"]) / f"seed_{seed}_results.json"
                ).read_text()
            )
            for seed in seeds
        }
        plan = {
            "dataset_id": snapshot["dataset_id"],
            "annotators": annotations["annotators"],
            "snapshot_sha256": hashlib.sha256(
                json.dumps(snapshot, sort_keys=True).encode()
            ).hexdigest(),
            "annotations_sha256": hashlib.sha256(
                json.dumps(annotations, sort_keys=True).encode()
            ).hexdigest(),
            "references_sha256": hashlib.sha256(
                json.dumps(references, sort_keys=True).encode()
            ).hexdigest(),
            "environment": training_environment(),
            "seeds": seeds,
            "feature_sets": ["geometry", "combined", "symmetric"],
            "candidates": configurations(),
            "thresholds": np.linspace(0.25, 0.75, 11).tolist(),
            "selection": "inner own-label accuracy with balanced accuracy >= .65 and each class recall >= .5; fallback to balanced accuracy",
            "common_sample_ids": [r["sample_id"] for r in rows],
            "paired_exclusions": exclusions,
            "source_samples_without_frozen_features": sorted(
                {r["sample_id"] for r in annotations["rows"]}
                - {r["sample_id"] for r in snapshot["rows"]}
            ),
            "inner_folds": "GroupKFold(3), label-independent, fixed across label conditions",
        }
        path = output / "plan.json"
        if path.exists() and json.loads(path.read_text()) != plan:
            raise CommandError(
                "Existing output belongs to a different annotation experiment"
            )
        path.write_text(json.dumps(plan, indent=2))
        self.stdout.write(
            f"Frozen matched experiment: {len(rows)} reps, isolated original annotators plus adjudicated control"
        )
        self.stdout.flush()
        results = run_comparison(
            rows, labels, references, plan, output, self.stdout.write
        )
        self.stdout.write(
            json.dumps(write_summary(rows, labels, results, plan, output), indent=2)
        )
