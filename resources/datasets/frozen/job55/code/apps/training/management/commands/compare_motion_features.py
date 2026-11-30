from apps.analytics.services.knee_geometry import motion_features
import hashlib
import json
from pathlib import Path

import numpy as np
from django.core.management.base import BaseCommand, CommandError
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.impute import SimpleImputer
from sklearn.metrics import accuracy_score, balanced_accuracy_score, confusion_matrix, f1_score
from sklearn.model_selection import StratifiedGroupKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from xgboost import XGBClassifier

from apps.analytics.services import fppa
from apps.datasets.models import DatasetSample
from apps.training.services.data_loader import (
    _fppa_frames_from_landmark_series,
    _required_training_frame_rate,
    build_samples,
    resolve_datasets,
)
from apps.training.services.trainer import training_environment


def snapshot(dataset_id):
    samples = build_samples(resolve_datasets([dataset_id]), list(fppa.M1_FEATURES),
                            view_angle="frontal", prediction_target="knee_alignment")
    records = {s.pk: s for s in DatasetSample.objects.filter(pk__in=samples.sample_ids)
               .select_related("rep_assessment", "dataset")}
    rows = []
    for sid, group, label, baseline, evidence in zip(
        samples.sample_ids, samples.groups, samples.labels, samples.rows, samples.sample_metadata
    ):
        sample = records[sid]
        frames = _fppa_frames_from_landmark_series(sample.rep_assessment.landmark_series)
        width = next((int(f["source_width"]) for f in frames if f.get("source_width")), 1280)
        height = next((int(f["source_height"]) for f in frames if f.get("source_height")), 720)
        fps, _ = _required_training_frame_rate(sample, sample.dataset)
        extracted, meta = fppa.extract_fppa_features(
            frames, frame_width=width, frame_height=height, native_fps=fps, include_trace=True
        )
        if not meta["valid"] or not np.allclose(baseline, [extracted[k] for k in fppa.M1_FEATURES]):
            raise CommandError(f"Feature extraction changed for sample {sid}")
        rows.append({"sample_id": sid, "participant": group, "label": label,
                     "baseline": dict(zip(fppa.M1_FEATURES, baseline)),
                     "motion": motion_features(meta["trace"]), "evidence": evidence})
    return {"dataset_id": dataset_id, "environment": training_environment(),
            "eligibility": samples.readiness_report(), "rows": rows}


def candidates():
    return ([{"kind": "logistic", "C": c} for c in (0.1, 1.0, 10.0)]
            + [{"kind": "forest", "min_samples_leaf": leaf} for leaf in (3, 8)]
            + [{"kind": "xgboost", "max_depth": depth} for depth in (1, 2, 3)])


def estimator(config, labels):
    params = {k: v for k, v in config.items() if k != "kind"}
    if config["kind"] == "logistic":
        return make_pipeline(SimpleImputer(strategy="median", add_indicator=True), StandardScaler(), LogisticRegression(
            **params, class_weight="balanced", max_iter=2000, random_state=42))
    if config["kind"] == "forest":
        return make_pipeline(SimpleImputer(strategy="median", add_indicator=True),
                             RandomForestClassifier(**params, n_estimators=200,
                                      class_weight="balanced", random_state=42, n_jobs=1))
    return make_pipeline(SimpleImputer(strategy="median", add_indicator=True),
                         XGBClassifier(**params, n_estimators=100, learning_rate=0.1,
                         scale_pos_weight=float(np.sum(labels == 0) / np.sum(labels == 1)),
                         tree_method="hist", random_state=42, n_jobs=1))


def metrics(y, pred):
    return {"accuracy": float(accuracy_score(y, pred)),
            "balanced_accuracy": float(balanced_accuracy_score(y, pred)),
            "macro_f1": float(f1_score(y, pred, average="macro", zero_division=0)),
            "confusion_matrix": confusion_matrix(y, pred, labels=[0, 1]).tolist()}


def compare(data, progress=print, feature_sets=("motion",), outer_seed=42):
    rows = data["rows"]
    y = np.asarray([int(r["label"] == "good") for r in rows])
    groups = np.asarray([r["participant"] for r in rows])
    outer = list(StratifiedGroupKFold(5, shuffle=True, random_state=outer_seed).split(y, y, groups))
    predictions = {name: np.full(len(y), -1) for name in ("majority", "current_fixed", "baseline", *feature_sets)}
    folds = []
    for fold, (train, test) in enumerate(outer):
        assert not set(groups[train]) & set(groups[test])
        inner = list(StratifiedGroupKFold(3, shuffle=True, random_state=42).split(y[train], y[train], groups[train]))
        predictions["majority"][test] = int(np.mean(y[train]) >= 0.5)
        record = {"fold": fold, "train_sample_ids": [rows[i]["sample_id"] for i in train],
                  "test_sample_ids": [rows[i]["sample_id"] for i in test], "selected": {}}
        for name in ("baseline", *feature_sets):
            features = [{**r["baseline"], **(r[name] if name != "baseline" else {})} for r in rows]
            columns = sorted(features[0])
            X = np.asarray([[r[c] for c in columns] for r in features], dtype=float)
            if name == "baseline":
                fixed = estimator({"kind": "xgboost", "max_depth": 2}, y[train])
                fixed.fit(X[train], y[train])
                predictions["current_fixed"][test] = fixed.predict(X[test])
            scores = []
            for config in candidates():
                inner_pred = np.full(len(train), -1)
                for itrain, ival in inner:
                    assert not set(groups[train[itrain]]) & set(groups[train[ival]])
                    if len(np.unique(y[train[itrain]])) != 2:
                        raise ValueError("Inner training fold is missing a class")
                    model = estimator(config, y[train[itrain]])
                    model.fit(X[train[itrain]], y[train[itrain]])
                    inner_pred[ival] = model.predict(X[train[ival]])
                scores.append(balanced_accuracy_score(y[train], inner_pred))
            best = int(np.argmax(scores))
            model = estimator(candidates()[best], y[train])
            model.fit(X[train], y[train])
            predictions[name][test] = model.predict(X[test])
            record["selected"][name] = {"config": candidates()[best], "inner_balanced_accuracy": scores[best], "features": columns}
        folds.append(record)
        progress(f"Finished outer fold {fold + 1}/5")
    return {"evaluation": "exploratory nested 5-fold participant CV; inner 3-fold selection by balanced accuracy; fixed 0.5 threshold",
            "outer_seed": outer_seed,
            "environment": training_environment(), "snapshot_sha256": hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest(),
            "metrics": {name: metrics(y, p) for name, p in predictions.items()}, "folds": folds,
            "predictions": [{"sample_id": r["sample_id"], "participant": r["participant"], "label": int(y[i]),
                             **{name: int(p[i]) for name, p in predictions.items()}} for i, r in enumerate(rows)]}


class Command(BaseCommand):
    help = "Compare FPPA and trajectory summaries with nested participant cross-validation."

    def add_arguments(self, parser):
        parser.add_argument("--dataset", type=int, default=21)
        parser.add_argument("--snapshot", required=True)
        parser.add_argument("--output", required=True)
        parser.add_argument("--feature-sets", nargs="+", default=["motion"], choices=["motion", "geometry", "relative_geometry", "fresh_geometry", "full_pose", "full_pose_compact"])
        parser.add_argument("--outer-seeds", nargs="+", type=int, default=[42])

    def handle(self, *args, **options):
        path = Path(options["snapshot"])
        if path.exists():
            data = json.loads(path.read_text())
            if data["dataset_id"] != options["dataset"]:
                raise CommandError("Snapshot belongs to a different dataset")
        else:
            data = snapshot(options["dataset"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, indent=2))
        self.stdout.write(f"Frozen {len(data['rows'])} eligible reps")
        self.stdout.flush()
        output = Path(options["output"])
        output.parent.mkdir(parents=True, exist_ok=True)
        plan = {"snapshot_sha256": hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest(),
                "feature_sets": options["feature_sets"], "outer_seeds": options["outer_seeds"],
                "candidates": candidates(), "selection": "inner balanced accuracy, fixed threshold 0.5"}
        plan_path = output.with_suffix(".plan.json")
        if plan_path.exists() and json.loads(plan_path.read_text()) != plan:
            raise CommandError("Output belongs to a different feature comparison plan")
        plan_path.write_text(json.dumps(plan, indent=2))
        results = []
        for seed in options["outer_seeds"]:
            result = compare(data, self.stdout.write, feature_sets=options["feature_sets"], outer_seed=seed)
            results.append(result)
            output.with_name(f"{output.stem}_seed_{seed}.json").write_text(json.dumps(result, indent=2))
            self.stdout.write(json.dumps({"seed": seed, "metrics": result["metrics"]}, indent=2))
            self.stdout.flush()
        output.write_text(json.dumps(results[0] if len(results) == 1 else {"plan": plan, "results": results}, indent=2))
