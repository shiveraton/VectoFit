import numpy as np
from django.test import SimpleTestCase

from apps.training.management.commands.extract_full_pose_features import angle, compact_pose_features, foot_world_features, sample_frame_indices


def frame(scale=1, shift=0):
    image = {"left_shoulder": [40, 0], "right_shoulder": [60, 0],
             "left_hip": [40, 20], "right_hip": [60, 20],
             "left_knee": [45, 50], "right_knee": [55, 50],
             "left_ankle": [40, 80], "right_ankle": [60, 80],
             "left_heel": [39, 80], "right_heel": [61, 80],
             "left_foot_index": [42, 90], "right_foot_index": [58, 90]}
    return {"landmarks": {name: [scale * v + shift for v in point] for name, point in image.items()},
            "visibility": dict.fromkeys(image, 1.0),
            "world": {name: [scale * point[0] / 100 + shift, scale * point[1] / 100 + shift, shift]
                      for name, point in image.items()}}


class FullPoseFeatureTests(SimpleTestCase):
    def test_compact_features_ignore_left_right_naming(self):
        features = foot_world_features([frame()] * 3, 1)
        for stat in ("bottom", "median"):
            for measure in ("knee_ankle_width_ratio", "ankle_hip_width_ratio"):
                features[f"fresh_{measure}_{stat}"] = 0.8
        flipped = {name.replace("left_", "right_", 1) if name.startswith("left_")
                   else name.replace("right_", "left_", 1) if name.startswith("right_") else name: value
                   for name, value in features.items()}
        self.assertEqual(compact_pose_features(features), compact_pose_features(flipped))

    def test_sampling_preserves_rep_bounds_and_bottom(self):
        indices = list(range(100, 200, 2))
        sampled = sample_frame_indices(indices, 17, 12)
        self.assertEqual(sampled, sorted(set(sampled)))
        self.assertTrue(set(sampled) <= set(indices))
        self.assertEqual(sampled[0], indices[0])
        self.assertEqual(sampled[-1], indices[-1])
        self.assertIn(indices[17], sampled)
        self.assertLessEqual(len(sampled), 13)

    def test_short_reps_keep_all_available_frames(self):
        self.assertEqual(sample_frame_indices([10, 12, 14], 1, 12), [10, 12, 14])

    def test_ratios_and_angles_ignore_scale_and_translation(self):
        original = foot_world_features([frame()] * 3, 1)
        transformed = foot_world_features([frame(scale=3, shift=100)] * 3, 1)
        for name in original:
            self.assertAlmostEqual(original[name], transformed[name])
        self.assertAlmostEqual(original["left_knee_toe_offset_bottom"], 0.15)
        self.assertAlmostEqual(original["right_knee_toe_offset_bottom"], 0.15)
        self.assertAlmostEqual(original["left_world_coronal_angle_bottom"], original["right_world_coronal_angle_bottom"])

    def test_missing_toes_do_not_discard_other_measurements(self):
        missing = frame()
        missing["visibility"]["left_foot_index"] = 0.1
        features = foot_world_features([missing] * 3, 1)
        self.assertIsNone(features["left_knee_toe_offset_bottom"])
        self.assertIsNotNone(features["right_knee_toe_offset_bottom"])
        self.assertIsNotNone(features["left_world_coronal_angle_bottom"])

    def test_missing_estimated_depth_is_explicit(self):
        missing = frame()
        missing["world"] = {}
        features = foot_world_features([missing] * 3, 1)
        self.assertIsNone(features["left_world_coronal_angle_bottom"])
        self.assertIsNotNone(features["left_knee_toe_offset_bottom"])

    def test_degenerate_angle_is_missing(self):
        self.assertIsNone(angle(np.zeros(3), np.ones(3)))
