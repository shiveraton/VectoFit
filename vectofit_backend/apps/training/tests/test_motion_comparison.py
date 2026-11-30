from unittest.mock import patch

import numpy as np
from django.test import SimpleTestCase

from apps.training.management.commands.compare_motion_features import compare, motion_features


class MotionComparisonTests(SimpleTestCase):
    def test_relative_features_ignore_constant_camera_offset(self):
        trace = {"left": [0, 2, None, 4, 2, 0], "right": [1, 3, None, 5, 3, 1]}
        shifted = {side: [None if v is None else v + 20 for v in values]
                   for side, values in trace.items()}
        original = motion_features(trace)
        adjusted = motion_features(shifted)
        for name in original:
            if "relative" in name or "change" in name or "std" in name or "asymmetry" in name:
                self.assertAlmostEqual(original[name], adjusted[name])

    def test_rejects_nonfinite_trajectory(self):
        with self.assertRaises(ValueError):
            motion_features({"left": [0, np.nan, 2], "right": [0, 1, 2]})

    def test_nested_comparison_holds_out_every_participant(self):
        rows = [{"sample_id": group * 4 + rep, "participant": f"p{group}",
                 "label": "good" if rep % 2 else "bad",
                 "baseline": {"angle": float(rep % 2)}, "motion": {"delta": float(rep % 2)}}
                for group in range(15) for rep in range(4)]
        with patch("apps.training.management.commands.compare_motion_features.candidates",
                   return_value=[{"kind": "logistic", "C": 1.0}]):
            result = compare({"rows": rows}, progress=lambda message: None)
        participants = {r["sample_id"]: r["participant"] for r in rows}
        tested = []
        for fold in result["folds"]:
            training = {participants[i] for i in fold["train_sample_ids"]}
            testing = {participants[i] for i in fold["test_sample_ids"]}
            self.assertFalse(training & testing)
            tested.extend(fold["test_sample_ids"])
        self.assertEqual(sorted(tested), sorted(participants))
        self.assertEqual(result["metrics"]["motion"]["accuracy"], 1.0)
