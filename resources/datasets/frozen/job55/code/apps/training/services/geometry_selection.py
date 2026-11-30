import numpy as np
from scipy.special import expit
from sklearn.ensemble import ExtraTreesClassifier
from sklearn.discriminant_analysis import (
    LinearDiscriminantAnalysis,
    QuadraticDiscriminantAnalysis,
)
from sklearn.feature_selection import SelectKBest, f_classif
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedGroupKFold
from sklearn.neighbors import KNeighborsClassifier
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.svm import SVC
from xgboost import XGBClassifier


def configurations(family="standard"):
    if family == "compact":
        return [
            {"kind": kind, **params, "balanced": False, "top_k": count}
            for kind, params in [
                ("lda", {}),
                ("qda", {"reg_param": 0.3}),
                ("qda", {"reg_param": 0.7}),
                ("knn", {"n_neighbors": 5}),
                ("knn", {"n_neighbors": 11}),
            ]
            for count in (4, 8, "all")
        ]
    return [
        {"kind": kind, **params, "balanced": balanced}
        for kind, params in [
            ("logistic", {"C": 1.0}),
            ("svm", {"C": 1.0}),
            ("svm", {"C": 10.0}),
            ("xgboost", {"max_depth": 1}),
            ("xgboost", {"max_depth": 2}),
            ("extra_trees", {"min_samples_leaf": 5}),
        ]
        for balanced in (False, True)
    ]


def model_for(config, y):
    weight = "balanced" if config["balanced"] else None
    if config["kind"] == "logistic":
        model = LogisticRegression(
            C=config["C"], class_weight=weight, max_iter=3000, random_state=42
        )
    elif config["kind"] == "svm":
        model = SVC(C=config["C"], kernel="rbf", class_weight=weight, random_state=42)
    elif config["kind"] == "extra_trees":
        model = ExtraTreesClassifier(
            min_samples_leaf=config["min_samples_leaf"],
            n_estimators=200,
            class_weight=weight,
            random_state=42,
            n_jobs=1,
        )
    elif config["kind"] == "xgboost":
        model = XGBClassifier(
            max_depth=config["max_depth"],
            n_estimators=100,
            learning_rate=0.1,
            scale_pos_weight=float(np.sum(y == 0) / np.sum(y == 1)) if weight else 1.0,
            tree_method="hist",
            random_state=42,
            n_jobs=1,
        )
    elif config["kind"] == "lda":
        model = LinearDiscriminantAnalysis(solver="lsqr", shrinkage="auto")
    elif config["kind"] == "qda":
        model = QuadraticDiscriminantAnalysis(reg_param=config["reg_param"])
    elif config["kind"] == "knn":
        model = KNeighborsClassifier(
            n_neighbors=config["n_neighbors"], weights="distance", n_jobs=1
        )
    else:
        raise ValueError(f"Unsupported model {config['kind']}")
    steps = [SimpleImputer(strategy="median", add_indicator=True), StandardScaler()]
    if "top_k" in config:
        steps.append(SelectKBest(f_classif, k=config["top_k"]))
    return make_pipeline(*steps, model)


def scores(model, X):
    if hasattr(model, "predict_proba"):
        return model.predict_proba(X)[:, 1]
    return expit(model.decision_function(X))


def mirrored_columns(columns):
    pairs = (
        ("left_", "right_"),
        ("fppa_l_", "fppa_r_"),
        ("fresh_left_", "fresh_right_"),
    )
    indices = []
    for name in columns:
        counterpart = name
        for left, right in pairs:
            if name.startswith(left):
                counterpart = right + name[len(left) :]
                break
            if name.startswith(right):
                counterpart = left + name[len(right) :]
                break
        indices.append(columns.index(counterpart))
    return indices


def fit_model(model, X, y, columns, mirror=False):
    if not mirror:
        return model.fit(X, y)
    permutation = mirrored_columns(columns)
    if permutation == list(range(len(columns))):
        return model.fit(X, y)
    augmented = np.concatenate([X, X[:, permutation]])
    labels = np.concatenate([y, y])
    step = model.steps[-1][0]
    return model.fit(
        augmented, labels, **{f"{step}__sample_weight": np.full(len(labels), 0.5)}
    )


def predict_scores(model, X, columns, mirror=False):
    values = scores(model, X)
    return (
        (values + scores(model, X[:, mirrored_columns(columns)])) / 2
        if mirror
        else values
    )


def threshold_result(y, values, threshold):
    pred = (values >= threshold).astype(int)
    recalls = [float(np.mean(pred[y == label] == label)) for label in (0, 1)]
    accuracy = float(np.mean(pred == y))
    balanced = float(np.mean(recalls))
    eligible = min(recalls) >= 0.5 and balanced >= 0.65
    key = (
        eligible,
        accuracy if eligible else balanced,
        balanced,
        -abs(threshold - 0.5),
    )
    return key, {
        "threshold": float(threshold),
        "accuracy": accuracy,
        "balanced_accuracy": balanced,
        "bad_recall": recalls[0],
        "good_recall": recalls[1],
        "meets_inner_recall_guard": eligible,
    }


def select_model(
    matrices,
    y,
    groups,
    candidates,
    thresholds,
    mirror=False,
    inner_folds=None,
    average_mirror=None,
):
    average_mirror = mirror if average_mirror is None else average_mirror
    folds = (
        list(inner_folds)
        if inner_folds is not None
        else list(
            StratifiedGroupKFold(3, shuffle=True, random_state=42).split(y, y, groups)
        )
    )
    for train, test in folds:
        if set(groups[train]) & set(groups[test]) or len(np.unique(y[train])) != 2:
            raise ValueError("Invalid inner participant fold")
    trials = []
    best_key = None
    selected = None
    for name, matrix in matrices.items():
        X = matrix["X"]
        for config in candidates:
            oof = np.full(len(y), np.nan)
            for train, test in folds:
                model = model_for(config, y[train])
                fit_model(
                    model, X[train], y[train], matrix.get("columns"), mirror=mirror
                )
                oof[test] = predict_scores(
                    model, X[test], matrix.get("columns"), mirror=average_mirror
                )
            if not np.isfinite(oof).all():
                raise ValueError("Missing inner predictions")
            outcomes = [threshold_result(y, oof, threshold) for threshold in thresholds]
            key, outcome = max(outcomes, key=lambda pair: pair[0])
            trial = {"feature_set": name, "config": config, **outcome}
            trials.append(trial)
            if best_key is None or key > best_key:
                best_key, selected = key, trial
    return selected, trials
