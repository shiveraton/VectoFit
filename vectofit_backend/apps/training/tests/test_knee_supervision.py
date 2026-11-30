from unittest.mock import patch

import numpy as np
from django.test import SimpleTestCase

from apps.training.management.commands.compare_knee_supervision import knee_labels, knee_matrices, rep_scores, select_knee_model


def annotation(left, right):
    return {"left": {"grade": left}, "right": {"grade": right}}


class KneeSupervisionTests(SimpleTestCase):
    def test_each_knee_uses_its_own_foot_measurements(self):
        full_pose = {f"{side}_{measure}_{stat}": value
                     for side, value in (("left", 1.0), ("right", -2.0))
                     for stat in ("bottom", "median", "p10", "p90")
                     for measure in ("knee_toe_offset", "knee_foot_center_offset", "foot_outward", "world_coronal_angle", "world_knee_inward")}
        baseline = {f"fppa_{side}_{stat}": 0.0 for side in ("l", "r") for stat in ("bottom", "peak")}
        baseline.update(asym_bottom=0.0, asym_peak=0.0)
        row = {"geometry": {}, "baseline": baseline,
               "motion": {"left_start": 0.0, "right_start": 0.0, "median_asymmetry": 0.0}, "full_pose": full_pose}
        matrices = knee_matrices([row])
        matrix = matrices["foot_alignment"]
        signed = matrix["columns"].index("knee_toe_offset_bottom")
        absolute = matrix["columns"].index("absolute_knee_toe_offset_bottom")
        np.testing.assert_array_equal(matrix["X"][0, :, signed], [1.0, -2.0])
        np.testing.assert_array_equal(matrix["X"][0, :, absolute], [1.0, 2.0])
        self.assertEqual(len(matrices["foot_2d_compact"]["columns"]), 10)
        self.assertEqual(len(matrices["world_3d_compact"]["columns"]), 8)
        self.assertFalse(any("world_" in name for name in matrices["foot_2d_compact"]["columns"]))
        self.assertTrue(all("world_" in name for name in matrices["world_3d_compact"]["columns"]))

    def test_uses_settled_adjudication_before_original_ratings(self):
        row = {"sample_id": 1, "label": "bad", "evidence": {
            "adjudication": {"status": "current", "annotation": annotation("deviated", "aligned")},
            "knee_annotations": [{"annotation": annotation("aligned", "aligned")}]}}
        self.assertEqual(knee_labels(row), [0, 1])

    def test_rejects_disagreement_without_current_adjudication(self):
        row = {"sample_id": 1, "label": "bad", "evidence": {
            "knee_annotations": [{"annotation": annotation("aligned", "aligned")},
                                 {"annotation": annotation("deviated", "aligned")}]}}
        with self.assertRaises(ValueError):
            knee_labels(row)

    def test_rejects_inconsistent_rep_target(self):
        row = {"sample_id": 1, "label": "good", "evidence": {
            "knee_annotations": [{"annotation": annotation("deviated", "aligned")}]}}
        with self.assertRaises(ValueError):
            knee_labels(row)

    def test_either_deviated_knee_makes_rep_bad(self):
        class Model:
            def predict_proba(self, X):
                return np.column_stack([1 - X[:, 0], X[:, 0]])

        X = np.asarray([[[0.9], [0.1]], [[0.9], [0.8]]])
        np.testing.assert_array_equal(rep_scores(Model(), X).min(axis=1) >= 0.5, [False, True])

    def test_both_knees_stay_with_their_participant(self):
        rep_y = np.tile([0, 1], 12)
        groups = np.repeat(np.arange(12), 2)
        knee_y = np.column_stack([rep_y, np.ones(24, dtype=int)])
        X = np.stack([np.repeat(np.arange(24)[:, None], 2, axis=1), knee_y], axis=-1)
        visits = []

        class Model:
            def fit(self, values, labels):
                self.groups = set(groups[values[:, 0].astype(int)])

            def predict_proba(self, values):
                if self.groups & set(groups[values[:, 0].astype(int)]):
                    raise AssertionError("Knees from the same participant crossed folds")
                visits.extend(values[:, 0].astype(int))
                return np.column_stack([1 - values[:, 1], values[:, 1]])

        plan = {"candidates": [{"kind": "checked"}], "thresholds": [0.5]}
        with patch("apps.training.management.commands.compare_knee_supervision.model_for", return_value=Model()):
            selected, _ = select_knee_model({"example": {"X": X}}, rep_y, knee_y, groups, plan)
        np.testing.assert_array_equal(sorted(visits), np.repeat(np.arange(24), 2))
        self.assertEqual(selected["accuracy"], 1.0)
