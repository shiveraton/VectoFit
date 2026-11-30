from unittest.mock import patch

import numpy as np
from django.test import SimpleTestCase

from apps.training.management.commands.optimize_knee_geometry import (
    feature_matrices,
    fit_model,
    mirrored_columns,
    model_for,
    predict_scores,
    select_model,
    threshold_result,
)


class KneeGeometryOptimizationTests(SimpleTestCase):
    def test_invariant_profiles_are_not_duplicated(self):
        class Model:
            def fit(self, X, y):
                self.rows = len(X)
                return self

        model = Model()
        fit_model(model, np.ones((3, 2)), np.asarray([0, 1, 0]), ["asym_peak", "width_ratio"], mirror=True)
        self.assertEqual(model.rows, 3)

    def test_training_only_mirroring_does_not_transform_validation_rows(self):
        y = np.tile([0, 1], 12)
        groups = np.repeat(np.arange(12), 2)
        X = np.column_stack([np.arange(24), y, y])
        visits = []

        class Model:
            steps = [("classifier", object())]

            def fit(self, values, labels, **params):
                self.groups = set(groups[values[:, 0].astype(int)])

            def predict_proba(self, values):
                if self.groups & set(groups[values[:, 0].astype(int)]):
                    raise AssertionError("Held-out participants entered training")
                visits.extend(values[:, 0].astype(int))
                return np.column_stack([1 - values[:, 1], values[:, 1]])

        with patch("apps.training.services.geometry_selection.model_for", return_value=Model()):
            selected, _ = select_model({"example": {"X": X, "columns": ["marker", "left_offset", "right_offset"]}},
                                       y, groups, [{"kind": "checked"}], [0.5], mirror=True, average_mirror=False)
        self.assertEqual(sorted(visits), list(range(24)))
        self.assertEqual(selected["accuracy"], 1.0)

    def test_feature_selection_uses_training_rows_only(self):
        y = np.tile([0, 1], 12)
        X = np.column_stack([y * 10 + np.arange(24) / 100, np.tile([0, 0, 1, 1], 6)])
        model = model_for({"kind": "lda", "balanced": False, "top_k": 1}, y)
        model.fit(X, y)
        selector = model.named_steps["selectkbest"]
        np.testing.assert_array_equal(selector.get_support(indices=True), [0])
        fitted_scores = selector.scores_.copy()
        model.predict(np.asarray([[0.0, 100000.0]]))
        np.testing.assert_array_equal(selector.scores_, fitted_scores)

    def test_mirroring_swaps_only_paired_measurements(self):
        columns = ["asym_peak", "fppa_l_peak", "fppa_r_peak", "left_offset", "right_offset"]
        indices = mirrored_columns(columns)
        self.assertEqual(indices, [0, 2, 1, 4, 3])
        X = np.arange(10).reshape(2, 5)
        np.testing.assert_array_equal(X[:, indices][:, indices], X)

    def test_training_augmentation_preserves_total_sample_weight(self):
        class Model:
            steps = [("classifier", object())]

            def fit(self, X, y, **params):
                self.X, self.y, self.weights = X, y, params["classifier__sample_weight"]
                return self

        model = Model()
        X = np.asarray([[1.0, 2.0], [3.0, 4.0]])
        fit_model(model, X, np.asarray([0, 1]), ["left_offset", "right_offset"], mirror=True)
        np.testing.assert_array_equal(model.X, [[1, 2], [3, 4], [2, 1], [4, 3]])
        np.testing.assert_array_equal(model.y, [0, 1, 0, 1])
        self.assertEqual(model.weights.sum(), len(X))

    def test_mirrored_prediction_is_orientation_invariant(self):
        class Model:
            def predict_proba(self, X):
                return np.column_stack([1 - X[:, 0], X[:, 0]])

        X = np.asarray([[0.9, 0.3], [0.2, 0.6]])
        columns = ["left_offset", "right_offset"]
        normal = predict_scores(Model(), X, columns, mirror=True)
        reflected = predict_scores(Model(), X[:, ::-1], columns, mirror=True)
        np.testing.assert_allclose(normal, reflected)

    def test_symmetric_features_ignore_side_names(self):
        geometry = {}
        for suffix in ("bottom", "median"):
            geometry[f"knee_ankle_width_ratio_{suffix}"] = 0.8
            geometry[f"ankle_hip_width_ratio_{suffix}"] = 1.3
            for name in ("knee_ankle_offset", "knee_legline_offset"):
                geometry[f"left_{name}_{suffix}"] = -0.2
                geometry[f"right_{name}_{suffix}"] = 0.1
        flipped = {name.replace("left_", "right_") if name.startswith("left_")
                   else name.replace("right_", "left_") if name.startswith("right_") else name: value
                   for name, value in geometry.items()}
        rows = [{"baseline": {"angle": 0.0}, "motion": {"change": 0.0}, "geometry": g}
                for g in (geometry, flipped)]
        matrix = feature_matrices(rows)["symmetric"]["X"]
        np.testing.assert_array_equal(matrix[0], matrix[1])

    def test_majority_prediction_fails_recall_guard(self):
        labels = np.asarray([0] * 8 + [1] * 2)
        _, result = threshold_result(labels, np.zeros(10), 0.5)
        self.assertEqual(result["accuracy"], 0.8)
        self.assertFalse(result["meets_inner_recall_guard"])

    def test_qualified_result_outranks_higher_accuracy_majority(self):
        y = np.asarray([0] * 8 + [1] * 2)
        majority, _ = threshold_result(y, np.zeros(10), 0.5)
        values = np.asarray([0] * 5 + [1] * 5)
        qualified, result = threshold_result(y, values, 0.5)
        self.assertTrue(result["meets_inner_recall_guard"])
        self.assertGreater(qualified, majority)

    def test_imputation_does_not_use_prediction_rows(self):
        model = model_for({"kind": "logistic", "balanced": False, "C": 1.0}, np.asarray([0, 0, 1, 1]))
        model.fit(np.asarray([[1.0], [2.0], [3.0], [np.nan]]), [0, 0, 1, 1])
        np.testing.assert_array_equal(model[0].statistics_, [2.0])
        model.predict(np.asarray([[1000.0], [np.nan]]))
        np.testing.assert_array_equal(model[0].statistics_, [2.0])

    def test_inner_predictions_use_other_participants(self):
        y = np.tile([0, 1], 12)
        groups = np.repeat(np.arange(12), 2)
        X = np.column_stack([np.arange(24), y])
        visits = []

        class CheckedModel:
            def fit(self, values, labels):
                self.training = set(groups[values[:, 0].astype(int)])

            def predict_proba(self, values):
                testing = set(groups[values[:, 0].astype(int)])
                if self.training & testing:
                    raise AssertionError("Participants overlap")
                visits.extend(values[:, 0].astype(int))
                return np.column_stack([1 - values[:, 1], values[:, 1]])

        with patch("apps.training.services.geometry_selection.model_for", return_value=CheckedModel()):
            selected, _ = select_model({"example": {"X": X}}, y, groups, [{"kind": "checked"}], [0.5])
        self.assertEqual(sorted(visits), list(range(24)))
        self.assertEqual(selected["accuracy"], 1.0)
