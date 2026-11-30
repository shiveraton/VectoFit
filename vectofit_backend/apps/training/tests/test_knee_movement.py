from django.test import SimpleTestCase

from apps.analytics.services.knee_movement import movement_features


class KneeMovementTests(SimpleTestCase):
    def test_phase_boundaries_preserve_missing_frame_positions(self):
        features = movement_features({"left": [0, None, 20, 30, 40], "right": [0, None, 20, 30, 40]}, 2)
        self.assertEqual(features["movement_ascent_minus_descent_max"], 35)
        self.assertEqual(features["movement_inward_fraction_max"], 0.75)
        self.assertEqual(features["movement_relative_inward_peak_max"], 40)

    def test_swapping_sides_preserves_features(self):
        trace = {"left": [0, 5, 15, 5, 0], "right": [0, 10, 20, 10, 0]}
        self.assertEqual(movement_features(trace, 2), movement_features({"left": trace["right"], "right": trace["left"]}, 2))

    def test_missing_phase_is_imputed_in_training(self):
        features = movement_features({"left": [0, 10, 20], "right": [0, 10, 20]}, 0)
        self.assertIsNone(features["movement_ascent_minus_descent_max"])

    def test_invalid_alignment_is_rejected(self):
        with self.assertRaises(ValueError):
            movement_features({"left": [0, 1, 2], "right": [0, 1]}, 1)
