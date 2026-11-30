import hashlib
import json
from copy import deepcopy
from pathlib import Path

import numpy as np
from django.core.management.base import BaseCommand, CommandError
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from sklearn.model_selection import GroupKFold
from sklearn.metrics import precision_score

from apps.analytics.services import fppa
from apps.analytics.services.knee_geometry import (
    PROFILE_COLUMNS,
    extract_geometry_features,
)
from apps.datasets.models import DatasetSample
from apps.training.models import ModelRegistry, TrainingJob
from apps.training.services.data_loader import (
    _fppa_frames_from_landmark_series,
    _required_training_frame_rate,
)
from apps.training.services.geometry_selection import (
    configurations,
    model_for,
    scores,
    threshold_result,
)
from apps.training.services.geometry_training import THRESHOLDS
from apps.training.services.geometry_artifact import (
    GeometryModel,
    load_geometry_model,
    serialize_geometry_model,
)
from vectofit_backend.apps.training.experiments.pose_augmentation import (
    balanced_training_indices,
    pixel_frames,
    valgus_variant,
    warp_aligned,
)
from apps.training.services.trainer import training_environment
from apps.training.services.model_card import _manifest_digest
from apps.training.services.run_training_job import normalise_manifest_numbers
from .compare_annotator_labels import extended_metrics


def build_variants(rows, progress):
    records = {
        s.pk: s
        for s in DatasetSample.objects.filter(
            pk__in=[r["sample_id"] for r in rows if r["target"] == "good"]
        ).select_related("rep_assessment", "dataset")
    }
    variants, rejected = [], []
    for index, row in enumerate(rows):
        if row["target"] != "good":
            continue
        sample = records[row["sample_id"]]
        raw = _fppa_frames_from_landmark_series(sample.rep_assessment.landmark_series)
        width = next(
            (int(f["source_width"]) for f in raw if f.get("source_width")), 1280
        )
        height = next(
            (int(f["source_height"]) for f in raw if f.get("source_height")), 720
        )
        fps, _ = _required_training_frame_rate(sample, sample.dataset)
        baseline, meta = fppa.extract_fppa_features(
            raw, frame_width=width, frame_height=height, native_fps=fps
        )
        if not meta["valid"] or not all(
            np.isclose(baseline[k], row["features"][k]) for k in fppa.M1_FEATURES
        ):
            raise CommandError(f"Original FPPA changed for sample {sample.pk}")
        try:
            frames = pixel_frames(raw, width, height)
        except ValueError as exc:
            rejected.append({"sample_id": sample.pk, "reason": str(exc)})
            continue
        recipes = [
            (f"aligned_{exponent}_{mirror}", 1, exponent, mirror)
            for exponent in (0.7, 0.8, 0.9, 1.1, 1.2, 1.3)
            for mirror in (False, True)
        ]
        recipes += [
            (f"valgus_{pattern}", 0, sides, 12 if sample.pk % 2 else 18)
            for pattern, sides in (
                ("left", ("left",)),
                ("right", ("right",)),
                ("bilateral", fppa.SIDES),
            )
        ]
        for name, label, first, second in recipes:
            try:
                synthetic = (
                    warp_aligned(frames, first, second)
                    if label
                    else valgus_variant(frames, meta["bottom_offset"], first, second)
                )
                features, metadata = extract_geometry_features(
                    synthetic, frame_width=width, frame_height=height, native_fps=fps
                )
                if not metadata["valid"]:
                    raise ValueError("Synthetic trajectory failed extraction")
                if not label and any(
                    features[f"fppa_{side[0]}_bottom"] <= fppa.FPPA_CUTOFF_DEG
                    for side in first
                ):
                    raise ValueError(
                        "Smoothed synthetic bottom did not exceed inward cutoff"
                    )
                variants.append(
                    {
                        "variant_id": f"{sample.pk}:{name}",
                        "parent_index": index,
                        "source_sample_id": sample.pk,
                        "participant": row["participant_group"],
                        "label": label,
                        "label_origin": "inferred_pose_transform",
                        "transform": name,
                        "parameters": (
                            {"exponent": first, "mirror": second}
                            if label
                            else {"sides": list(first), "peak_degrees": second}
                        ),
                        "features": features,
                        "frames": synthetic,
                        "native_fps": fps,
                    }
                )
            except (ValueError, TypeError) as exc:
                rejected.append(
                    {"sample_id": sample.pk, "transform": name, "reason": str(exc)}
                )
        progress(f"Synthesized aligned parent {sample.pk}")
    return variants, rejected


def selection_result(labels, values, threshold, metric):
    key, outcome = threshold_result(labels, values, threshold)
    if metric == "balanced_accuracy":
        key = (
            outcome["meets_inner_recall_guard"],
            outcome["balanced_accuracy"],
            min(outcome["bad_recall"], outcome["good_recall"]),
            outcome["accuracy"],
            -abs(threshold - 0.5),
        )
    elif metric == "min_recall":
        key = (
            min(outcome["bad_recall"], outcome["good_recall"]),
            outcome["balanced_accuracy"],
            outcome["accuracy"],
            -abs(threshold - 0.5),
        )
    elif metric != "accuracy":
        raise ValueError(f"Unsupported selection metric: {metric}")
    return key, outcome


def fit_augmented(model, X, labels, real_count, synthetic_weight):
    if synthetic_weight == 1:
        return model.fit(X, labels)
    weights = np.concatenate(
        [np.ones(real_count), np.full(len(labels) - real_count, synthetic_weight)]
    )
    return model.fit(X, labels, **{f"{model.steps[-1][0]}__sample_weight": weights})


def select_augmented(
    matrices,
    labels,
    groups,
    variants,
    selection_metric="accuracy",
    synthetic_weights=(1.0,),
):
    folds = list(GroupKFold(3).split(labels, groups=groups))
    synthetic_labels = np.asarray([r["label"] for r in variants])
    training = []
    for train, test in folds:
        selected = balanced_training_indices(train, labels, variants)
        training.append(
            (
                train,
                test,
                selected,
                np.concatenate([labels[train], synthetic_labels[selected]]),
            )
        )
    best, selection, trials = None, None, []
    for profile, matrix in matrices.items():
        for config in configurations():
            for weight in synthetic_weights:
                oof = np.full(len(labels), np.nan)
                for train, test, selected, target in training:
                    X = np.concatenate(
                        [matrix["real"][train], matrix["synthetic"][selected]]
                    )
                    model = fit_augmented(
                        model_for(config, target), X, target, len(train), weight
                    )
                    oof[test] = scores(model, matrix["real"][test])
                if not np.isfinite(oof).all():
                    raise ValueError("Missing real inner predictions")
                key, outcome = max(
                    (
                        selection_result(labels, oof, t, selection_metric)
                        for t in THRESHOLDS
                    ),
                    key=lambda pair: pair[0],
                )
                trial = {"feature_set": profile, "config": config, **outcome}
                if tuple(synthetic_weights) != (1.0,):
                    trial["synthetic_weight"] = float(weight)
                trials.append(trial)
                if best is None or key > best:
                    best, selection = key, trial
    return selection, trials


def registration_payload(source, plan, variants, records, summary, final):
    manifest = deepcopy(source.training_manifest)
    synthetic = [
        {
            "sample_id": row["variant_id"],
            "source_sample_id": row["source_sample_id"],
            "participant_group": row["participant"],
            "target": "good" if row["label"] else "bad",
            "label_origin": "inferred_pose_transform",
            "transform": row["transform"],
            "parameters": row["parameters"],
            "features": row["features"],
            "split": "training_candidate_only",
        }
        for row in variants
    ]
    real_ids = [row["sample_id"] for row in manifest["samples"]]
    manifest.update(
        {
            "pipeline": "geometry_synthetic_valgus_v1",
            "source_job_id": source.pk,
            "samples": manifest["samples"] + synthetic,
            "train_sample_ids": real_ids + final["synthetic_training_ids"],
            "test_sample_ids": real_ids,
            "selected_features": final["columns"],
            "hyperparameters": final["selection"]["config"],
            "final_selection": final["selection"],
            "augmentation": {
                "plan": plan,
                "candidate_pool_sha256": final["candidate_pool_sha256"],
                "real_count": len(real_ids),
                "synthetic_candidate_count": len(synthetic),
                "final_synthetic_count": len(final["synthetic_training_ids"]),
            },
            "folds": [
                {
                    "repeat": r["repeat"],
                    "seed": r["seed"],
                    "train_sample_ids": r["real_training_ids"]
                    + r["synthetic_training_ids"],
                    "test_sample_ids": r["sample_ids"],
                    "selected": r["selected"],
                    "inner_trials": r["trials"],
                    "training_class_counts": r["training_class_counts"],
                }
                for r in records
            ],
        }
    )
    metrics = deepcopy(source.metrics)
    metrics.update(summary["augmented"])
    metrics.update(
        {
            "pipeline": manifest["pipeline"],
            "final_selection": final["selection"],
            "final_inner_trials": final["trials"],
            "feature_names": final["columns"],
            "feature_importances": {},
            "repeat_metrics": summary["repeats"],
            "score_kind": (
                "transformed_decision_score"
                if final["selection"]["config"].get("kind") == "svm"
                else "uncalibrated_probability"
            ),
            "feature_names_note": "Geometry classifier with inferred pose augmentation; final estimator recorded in final_selection",
            "held_out_probabilities": [],
            "oof_predictions": [],
            "precision": float(
                precision_score(
                    [v for r in records for v in r["labels"]],
                    [v for r in records for v in r["predictions"]],
                    average="macro",
                    zero_division=0,
                )
            ),
            "f1": summary["augmented"]["macro_f1"],
            "recall": summary["augmented"]["balanced_accuracy"],
            "synthetic_evaluation": summary,
            "train_class_distribution": dict(
                zip(("bad", "good"), final["training_class_counts"])
            ),
            "evaluation_note": plan["evaluation"] + "; " + plan["limitation"],
        }
    )
    participants = {
        row["sample_id"]: row["participant_group"]
        for row in source.training_manifest["samples"]
    }
    for number, record in enumerate(records):
        for index, (sid, label, prediction) in enumerate(
            zip(record["sample_ids"], record["labels"], record["predictions"])
        ):
            result = {
                "sample_id": sid,
                "label": label,
                "prediction": prediction,
                "repeat": record["repeat"],
                "seed": record["seed"],
                "participant": participants.get(sid),
                "fold": str(number % 5 + 1),
            }
            if "scores" in record:
                value = record["scores"][index]
                result.update(
                    {"good_score": value, "threshold": record["selected"]["threshold"]}
                )
                metrics["held_out_probabilities"].append(
                    {"bad": 1 - value, "good": value}
                )
            metrics["oof_predictions"].append(result)
    return manifest, metrics


def register_run(
    source, output, plan, variants, records, summary, final, artifact, started_at
):
    marker = output / "registered_run.json"
    if marker.exists():
        existing = json.loads(marker.read_text())
        entry = ModelRegistry.objects.get(pk=existing["model_id"])
        if entry.training_job_id != existing["job_id"]:
            raise CommandError("Registered run marker does not match the registry")
        return existing
    manifest, metrics = registration_payload(
        source, plan, variants, records, summary, final
    )
    with transaction.atomic():
        job = TrainingJob.objects.create(
            algorithm=source.algorithm,
            view_angle=source.view_angle,
            prediction_target=source.prediction_target,
            feature_schema_version=source.feature_schema_version,
            feature_selection=final["columns"],
            hyperparameters=final["selection"]["config"],
            random_seed=source.random_seed,
            test_size=source.test_size,
            split_strategy=source.split_strategy,
            status=TrainingJob.Status.COMPLETED,
            started_at=started_at,
            completed_at=timezone.now(),
            sample_count=len(manifest["samples"]),
            train_count=len(manifest["train_sample_ids"]),
            test_count=len(manifest["test_sample_ids"]),
            metrics=metrics,
            feature_warnings=[
                *source.feature_warnings,
                "Experimental synthetic pose labels are inferred, not human annotations. Evaluation uses real repetitions only.",
            ],
        )
        job.datasets.set(source.datasets.all())
        manifest["job_id"] = job.pk
        manifest.pop("manifest_sha256", None)
        manifest = normalise_manifest_numbers(manifest)
        manifest["manifest_sha256"] = _manifest_digest(manifest)
        job.training_manifest = manifest
        job.model_artifact.save(
            f"training_job_{job.pk}.vfg", ContentFile(artifact), save=False
        )
        job.save(update_fields=["training_manifest", "model_artifact"])
        entry = ModelRegistry.objects.create(
            training_job=job,
            name="vectofit-synthetic-valgus-experimental",
            version=f"synthetic-{job.pk}",
            algorithm=job.algorithm,
            metrics=metrics,
            is_active=False,
        )
        entry.artifact.save(f"synthetic-{job.pk}.vfg", ContentFile(artifact))
    result = {"job_id": job.pk, "model_id": entry.pk, "is_active": False}
    marker.write_text(json.dumps(result, indent=2))
    return result


class Command(BaseCommand):
    help = "Evaluate isolated valgus synthesis and aligned class balancing on real Job 46 folds."

    def add_arguments(self, parser):
        parser.add_argument("--job", type=int, default=46)
        parser.add_argument("--output-dir", required=True)
        parser.add_argument("--register", action="store_true")
        parser.add_argument(
            "--selection-metric",
            choices=["accuracy", "balanced_accuracy", "min_recall"],
            default="accuracy",
        )
        parser.add_argument("--synthetic-weights", nargs="+", type=float, default=[1.0])

    def handle(self, *args, **options):
        started_at = timezone.now()
        weights = options["synthetic_weights"]
        if len(set(weights)) != len(weights) or any(
            not np.isfinite(w) or not 0 < w <= 1 for w in weights
        ):
            raise CommandError(
                "Synthetic weights must be distinct finite values in (0, 1]"
            )
        job = TrainingJob.objects.get(pk=options["job"])
        if job.algorithm != "geometry_auto" or job.status != "COMPLETED":
            raise CommandError("A completed geometry job is required")
        output = Path(options["output_dir"])
        output.mkdir(parents=True, exist_ok=True)
        rows = job.training_manifest["samples"]
        plan = {
            "job": job.pk,
            "recipe_version": 1,
            "manifest_hash": hashlib.sha256(
                json.dumps(job.training_manifest, sort_keys=True).encode()
            ).hexdigest(),
            "environment": training_environment(),
            "candidates": configurations(),
            "thresholds": THRESHOLDS,
            "good_variants": "time warp exponents .7,.8,.9,1.1,1.2,1.3 with and without mirroring",
            "bad_variants": "left/right/bilateral inward knee displacement; 12 or 18 degree target by parent ID parity",
            "balancing": "retain real rows and all candidate bad variants; sample inferred good variants to equal class counts inside each training partition",
            "evaluation": "original real outer and inner participants only; synthetic candidates filtered by parent at every training split",
            "limitation": "inferred labels; 2D landmark perturbations do not establish biomechanical validity; repeated previously examined participants",
        }
        if options["selection_metric"] != "accuracy":
            plan["selection_metric"] = options["selection_metric"]
        if weights != [1.0]:
            plan["synthetic_weights"] = weights
            plan["weighting_scope"] = (
                "classifier sample weights; real rows have weight 1; fold-local imputation/scaling remain unweighted"
            )
        plan_path = output / "plan.json"
        if plan_path.exists() and json.loads(plan_path.read_text()) != plan:
            raise CommandError("Existing output belongs to a different plan")
        plan_path.write_text(json.dumps(plan, indent=2))
        snapshot_path = output / "synthetic_candidates.json"
        if snapshot_path.exists():
            snapshot = json.loads(snapshot_path.read_text())
        else:
            variants, rejected = build_variants(rows, self.stdout.write)
            snapshot = {"variants": variants, "rejected": rejected}
            snapshot_path.write_text(json.dumps(snapshot, indent=2, allow_nan=False))
        variants = snapshot["variants"]
        self.stdout.write(
            f"Candidate pool: {len(variants)} synthetic sequences, {len(snapshot['rejected'])} rejected recipes"
        )
        self.stdout.flush()
        y = np.asarray([int(r["target"] == "good") for r in rows])
        groups = np.asarray([r["participant_group"] for r in rows])
        lookup = {r["sample_id"]: i for i, r in enumerate(rows)}
        matrices = {
            name: {
                "real": np.asarray(
                    [[r["features"][k] for k in columns] for r in rows], dtype=float
                ),
                "synthetic": np.asarray(
                    [[r["features"][k] for k in columns] for r in variants], dtype=float
                ),
            }
            for name, columns in PROFILE_COLUMNS.items()
        }
        baseline = {
            (r["repeat"], r["sample_id"]): r["prediction"]
            for r in job.metrics["oof_predictions"]
        }
        records = []
        for number, fold in enumerate(job.training_manifest["folds"]):
            path = output / f"fold_{number + 1}.json"
            if path.exists():
                records.append(json.loads(path.read_text()))
                continue
            train = np.asarray([lookup[sid] for sid in fold["train_sample_ids"]])
            test = np.asarray([lookup[sid] for sid in fold["test_sample_ids"]])
            if set(groups[train]) & set(groups[test]):
                raise CommandError("Participant overlap")
            local = {int(index): position for position, index in enumerate(train)}
            eligible = [
                i for i, row in enumerate(variants) if row["parent_index"] in local
            ]
            local_variants = [
                {**variants[i], "parent_index": local[variants[i]["parent_index"]]}
                for i in eligible
            ]
            training = {
                name: {
                    "real": matrix["real"][train],
                    "synthetic": matrix["synthetic"][eligible],
                }
                for name, matrix in matrices.items()
            }
            selected, trials = select_augmented(
                training,
                y[train],
                groups[train],
                local_variants,
                options["selection_metric"],
                weights,
            )
            chosen = balanced_training_indices(
                np.arange(len(train)), y[train], local_variants
            )
            profile = selected["feature_set"]
            target = np.concatenate(
                [y[train], [local_variants[i]["label"] for i in chosen]]
            )
            X = np.concatenate(
                [training[profile]["real"], training[profile]["synthetic"][chosen]]
            )
            model = fit_augmented(
                model_for(selected["config"], target),
                X,
                target,
                len(train),
                selected.get("synthetic_weight", 1.0),
            )
            values = scores(model, matrices[profile]["real"][test])
            reference = fold["selected"]
            control = model_for(reference["config"], y[train]).fit(
                matrices[reference["feature_set"]]["real"][train], y[train]
            )
            original = (
                scores(control, matrices[reference["feature_set"]]["real"][test])
                >= reference["threshold"]
            ).astype(int)
            ids = [rows[i]["sample_id"] for i in test]
            if original.tolist() != [baseline[(fold["repeat"], sid)] for sid in ids]:
                raise CommandError("Baseline predictions changed")
            record = {
                "repeat": fold["repeat"],
                "seed": fold["seed"],
                "sample_ids": ids,
                "labels": y[test].tolist(),
                "baseline": original.tolist(),
                "predictions": (values >= selected["threshold"]).astype(int).tolist(),
                "scores": values.tolist(),
                "selected": selected,
                "trials": trials,
                "real_training_ids": fold["train_sample_ids"],
                "synthetic_training_ids": [
                    local_variants[i]["variant_id"] for i in chosen
                ],
                "training_class_counts": np.bincount(target, minlength=2).tolist(),
            }
            path.write_text(json.dumps(record, indent=2))
            records.append(record)
            self.stdout.write(
                f"Completed synthesis fold {number + 1}/15; training counts {record['training_class_counts']}"
            )
            self.stdout.flush()
        actual = [v for r in records for v in r["labels"]]
        summary = {
            "job": job.pk,
            "baseline": extended_metrics(
                actual, [v for r in records for v in r["baseline"]]
            ),
            "augmented": extended_metrics(
                actual, [v for r in records for v in r["predictions"]]
            ),
            "repeats": [
                {
                    "repeat": repeat,
                    **extended_metrics(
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
                            for v in r["predictions"]
                        ],
                    ),
                }
                for repeat in (1, 2, 3)
            ],
        }
        for subtype in ("valgus", "varus"):
            ids = {
                r["sample_id"]
                for r in rows
                if any(
                    a.get("annotator_id")
                    == job.training_manifest["label_source"].get("annotator_id")
                    and any(
                        (a.get("annotation") or {}).get(side, {}).get("grade")
                        == "deviated"
                        and (a.get("annotation") or {}).get(side, {}).get("direction")
                        == subtype
                        for side in fppa.SIDES
                    )
                    for a in r.get("knee_annotations", [])
                )
            }
            pairs = [
                (base, pred)
                for r in records
                for sid, base, pred in zip(
                    r["sample_ids"], r["baseline"], r["predictions"]
                )
                if sid in ids
            ]
            summary[subtype] = {
                "real_samples": len(ids),
                "repeated_predictions": len(pairs),
                "baseline_deviation_recall": (
                    float(np.mean([b == 0 for b, _ in pairs])) if pairs else None
                ),
                "augmented_deviation_recall": (
                    float(np.mean([p == 0 for _, p in pairs])) if pairs else None
                ),
            }
        summary["stability"] = {
            "both_recalls_at_least_80_in_every_repeat": all(
                min(r["good_recall"], r["bad_recall"]) >= 0.8
                for r in summary["repeats"]
            ),
            "minimum_repeat_aligned_recall": min(
                r["good_recall"] for r in summary["repeats"]
            ),
            "minimum_repeat_deviation_recall": min(
                r["bad_recall"] for r in summary["repeats"]
            ),
            "selected_weight_counts": {
                str(w): sum(
                    r["selected"].get("synthetic_weight", 1.0) == w for r in records
                )
                for w in weights
            },
        }
        selected, trials = select_augmented(
            matrices, y, groups, variants, options["selection_metric"], weights
        )
        chosen = balanced_training_indices(np.arange(len(rows)), y, variants)
        profile = selected["feature_set"]
        target = np.concatenate([y, [variants[i]["label"] for i in chosen]])
        X = np.concatenate(
            [matrices[profile]["real"], matrices[profile]["synthetic"][chosen]]
        )
        pipeline = fit_augmented(
            model_for(selected["config"], target),
            X,
            target,
            len(rows),
            selected.get("synthetic_weight", 1.0),
        )
        model = GeometryModel(pipeline, selected, PROFILE_COLUMNS[profile])
        artifact = serialize_geometry_model(model)
        restored = load_geometry_model(artifact)
        np.testing.assert_allclose(
            model.predict_proba(matrices[profile]["real"]),
            restored.predict_proba(matrices[profile]["real"]),
        )
        (output / "experimental_model.vfg").write_bytes(artifact)
        final = {
            "selection": selected,
            "trials": trials,
            "columns": model.columns,
            "training_class_counts": np.bincount(target, minlength=2).tolist(),
            "synthetic_training_ids": [variants[i]["variant_id"] for i in chosen],
            "artifact_sha256": hashlib.sha256(artifact).hexdigest(),
            "candidate_pool_sha256": hashlib.sha256(
                snapshot_path.read_bytes()
            ).hexdigest(),
            "status": "local experimental artifact only; not registered or activated",
        }
        (output / "final_model.json").write_text(json.dumps(final, indent=2))
        summary["final_model"] = {
            k: v
            for k, v in final.items()
            if k not in {"trials", "synthetic_training_ids", "columns"}
        }
        (output / "summary.json").write_text(json.dumps(summary, indent=2))
        if options["register"]:
            summary["registered_run"] = register_run(
                job,
                output,
                plan,
                variants,
                records,
                summary,
                final,
                artifact,
                started_at,
            )
            (output / "summary.json").write_text(json.dumps(summary, indent=2))
        self.stdout.write(json.dumps(summary, indent=2))
