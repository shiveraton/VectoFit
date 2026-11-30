import numpy as np
from django.test import SimpleTestCase

from apps.training.management.commands.analyze_accuracy_failures import (
    pose_measurements,
    quality_groups,
)


def pose_frame(scale=1, shift=0, visibility=1):
    points = {
        "left_hip": [40, 20],
        "right_hip": [60, 20],
        "left_knee": [45, 50],
        "right_knee": [55, 50],
        "left_ankle": [40, 80],
        "right_ankle": [60, 80],
    }
    return {
        "landmarks": {
            name: [scale * v + shift for v in point] for name, point in points.items()
        },
        "visibility": {name: visibility for name in points},
    }


class AccuracyDiagnosisTests(SimpleTestCase):
    def test_relative_geometry_measures_change_from_start(self):
        frames = [pose_frame() for _ in range(5)]
        frames[2]["landmarks"]["left_knee"][0] = 48
        features, _ = pose_measurements(frames, 2, relative=True)
        self.assertAlmostEqual(
            features["relative_left_knee_ankle_offset_bottom_change"], 0.15
        )
        self.assertEqual(
            features["relative_right_knee_ankle_offset_bottom_change"], 0.0
        )
        self.assertEqual(features["relative_left_knee_ankle_offset_start"], 0.25)

    def test_quality_groups_do_not_split_identical_measurements(self):
        groups = quality_groups(np.zeros(8), np.asarray([True, False] * 4))
        self.assertEqual(groups, [{"n": 8, "min": 0.0, "max": 0.0, "error_rate": 0.5}])

    def test_geometry_ignores_uniform_scale_and_translation(self):
        original, _ = pose_measurements([pose_frame()] * 5, 2)
        transformed, _ = pose_measurements([pose_frame(scale=3, shift=100)] * 5, 2)
        self.assertEqual(original.keys(), transformed.keys())
        for name in original:
            self.assertAlmostEqual(original[name], transformed[name])
        self.assertEqual(original["knee_ankle_width_ratio_bottom"], 0.5)
        self.assertEqual(original["left_knee_ankle_offset_bottom"], 0.25)
        self.assertEqual(original["right_knee_ankle_offset_bottom"], 0.25)

    def test_invalid_frames_preserve_bottom_index(self):
        frames = [pose_frame(visibility=0.1), pose_frame(), pose_frame()]
        geometry, quality = pose_measurements(frames, 1)
        self.assertEqual(geometry["knee_ankle_width_ratio_bottom"], 0.5)
        self.assertAlmostEqual(quality["invalid_frame_fraction"], 1 / 3)
        with self.assertRaises(ValueError):
            pose_measurements(frames, 0)

    def test_marks_degenerate_stance_without_dropping_rep(self):
        frame = pose_frame()
        frame["landmarks"]["left_ankle"][0] = frame["landmarks"]["right_ankle"][0]
        geometry, quality = pose_measurements([frame] * 3, 1)
        self.assertIsNone(geometry["knee_ankle_width_ratio_bottom"])
        self.assertEqual(quality["unusable_geometry_fraction"], 1.0)
