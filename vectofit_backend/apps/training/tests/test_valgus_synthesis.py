from copy import deepcopy
from unittest.mock import Mock, patch
from types import SimpleNamespace

import numpy as np
from django.test import SimpleTestCase

from apps.analytics.services import fppa
from vectofit_backend.apps.training.experiments.compare_valgus_synthesis import (
    fit_augmented,
    registration_payload,
    select_augmented,
    selection_result,
)
from apps.training.services.geometry_selection import configurations, model_for
from vectofit_backend.apps.training.experiments.pose_augmentation import (
    balanced_training_indices,
    pixel_frames,
    valgus_variant,
    warp_aligned,
)
from apps.training.test_accuracy_diagnosis import pose_frame


class ValgusSynthesisTests(SimpleTestCase):
    def test_minimum_recall_selection_protects_the_weaker_class(self):
        labels = np.asarray([0] * 10 + [1] * 10)
        values = np.asarray([0.1] * 6 + [0.4] * 2 + [0.6] * 2 + [0.4] * 3 + [0.8] * 7)
        balanced = max(
            (
                selection_result(labels, values, t, "balanced_accuracy")
                for t in (0.35, 0.5)
            ),
            key=lambda pair: pair[0],
        )[1]
        minimum = max(
            (selection_result(labels, values, t, "min_recall") for t in (0.35, 0.5)),
            key=lambda pair: pair[0],
        )[1]
        self.assertEqual(balanced["threshold"], 0.35)
        self.assertEqual(minimum["threshold"], 0.5)
        self.assertGreater(
            min(minimum["good_recall"], minimum["bad_recall"]),
            min(balanced["good_recall"], balanced["bad_recall"]),
        )

    def test_only_synthetic_classifier_weights_are_reduced(self):
        model = SimpleNamespace(steps=[("classifier", None)], fit=Mock())
        X, y = np.zeros((4, 2)), np.asarray([0, 1, 0, 1])
        fit_augmented(model, X, y, 2, 0.25)
        np.testing.assert_array_equal(
            model.fit.call_args.kwargs["classifier__sample_weight"], [1, 1, 0.25, 0.25]
        )

    def test_every_candidate_family_accepts_synthetic_weights(self):
        y = np.asarray([0, 1] * 8)
        X = np.random.default_rng(42).normal(size=(len(y), 3))
        for config in configurations():
            with self.subTest(config=config):
                model = fit_augmented(model_for(config, y), X, y, 8, 0.25)
                self.assertEqual(len(model.predict(X)), len(y))

    def test_balanced_selection_can_prefer_better_aligned_recall_over_accuracy(self):
        labels = np.asarray([0] * 80 + [1] * 20)
        values = np.asarray(
            [0.1] * 50 + [0.4] * 20 + [0.6] * 10 + [0.4] * 10 + [0.8] * 10
        )
        accuracy = max(
            (selection_result(labels, values, t, "accuracy") for t in (0.35, 0.5)),
            key=lambda pair: pair[0],
        )[1]
        balanced = max(
            (
                selection_result(labels, values, t, "balanced_accuracy")
                for t in (0.35, 0.5)
            ),
            key=lambda pair: pair[0],
        )[1]
        self.assertEqual(accuracy["threshold"], 0.5)
        self.assertEqual(balanced["threshold"], 0.35)
        self.assertGreater(balanced["good_recall"], accuracy["good_recall"])
        self.assertGreater(balanced["balanced_accuracy"], accuracy["balanced_accuracy"])
        self.assertLess(balanced["accuracy"], accuracy["accuracy"])

    def test_registration_retains_inferred_provenance_and_real_test_ids(self):
        source = SimpleNamespace(
            pk=46,
            training_manifest={
                "samples": [
                    {"sample_id": 1, "participant_group": "p1", "label_origin": "human"}
                ]
            },
            metrics={"accuracy": 0.99},
        )
        variants = [
            {
                "variant_id": "1:valgus_left",
                "source_sample_id": 1,
                "participant": "p1",
                "label": 0,
                "transform": "valgus_left",
                "parameters": {},
                "features": {"x": 2},
            }
        ]
        records = [
            {
                "repeat": 1,
                "seed": 42,
                "real_training_ids": [1],
                "synthetic_training_ids": ["1:valgus_left"],
                "sample_ids": [2, 3],
                "labels": [0, 1],
                "predictions": [0, 0],
                "selected": {},
                "trials": [],
                "training_class_counts": [1, 1],
            }
        ]
        summary = {
            "augmented": {"accuracy": 0.5, "macro_f1": 1 / 3, "balanced_accuracy": 0.5},
            "repeats": [],
        }
        final = {
            "columns": ["x"],
            "selection": {"config": {}},
            "candidate_pool_sha256": "hash",
            "synthetic_training_ids": ["1:valgus_left"],
            "training_class_counts": [1, 1],
            "trials": [],
        }
        manifest, metrics = registration_payload(
            source,
            {"evaluation": "real only", "limitation": "inferred"},
            variants,
            records,
            summary,
            final,
        )
        self.assertEqual(
            manifest["samples"][-1]["label_origin"], "inferred_pose_transform"
        )
        self.assertEqual(manifest["test_sample_ids"], [1])
        self.assertEqual(manifest["train_sample_ids"], [1, "1:valgus_left"])
        self.assertEqual(metrics["accuracy"], 0.5)
        self.assertEqual(source.metrics["accuracy"], 0.99)
        self.assertEqual(len(source.training_manifest["samples"]), 1)

    def test_valgus_changes_only_selected_knee_and_preserves_source(self):
        frames = pixel_frames([pose_frame() for _ in range(11)], 100, 100)
        original = deepcopy(frames)
        changed = valgus_variant(frames, 5, ("left",), 18)
        self.assertEqual(frames, original)
        self.assertAlmostEqual(fppa._signed_fppa(changed[5], "left", 100, 100), 18)
        for index, frame in enumerate(changed):
            for name, point in frame["landmarks"].items():
                if name != "left_knee":
                    self.assertEqual(point, original[index]["landmarks"][name])
        self.assertEqual(changed[0], original[0])
        self.assertEqual(changed[-1], original[-1])

    def test_aligned_warp_changes_timing_and_mirror_preserves_angles(self):
        frames = pixel_frames([pose_frame() for _ in range(11)], 100, 100)
        frames[5]["landmarks"]["left_knee"]["x"] += 1
        warped = warp_aligned(frames, 0.8)
        self.assertNotEqual(warped, frames)
        mirrored = warp_aligned(frames, 1, True)
        self.assertAlmostEqual(
            fppa._signed_fppa(frames[5], "left", 100, 100),
            fppa._signed_fppa(mirrored[5], "right", 100, 100),
        )

    def test_low_visibility_is_rejected(self):
        with self.assertRaises(ValueError):
            pixel_frames([pose_frame(visibility=0.1)], 100, 100)

    def test_balancing_excludes_held_out_parents(self):
        variants = [
            {"parent_index": parent, "label": label}
            for parent in (1, 3)
            for label in (0, 1, 1, 1)
        ]
        y = np.asarray([0, 1, 0, 1])
        selected = balanced_training_indices([0, 1], y, variants)
        self.assertEqual(len(selected), 2)
        self.assertTrue(all(variants[i]["parent_index"] == 1 for i in selected))
        counts = np.bincount([*y[:2], *[variants[i]["label"] for i in selected]])
        self.assertEqual(counts[0], counts[1])

    def test_inner_validation_is_real_and_excludes_synthetic_relatives(self):
        y = np.asarray([0, 1] * 6)
        groups = np.repeat(np.arange(6), 2)
        variants = [
            {"parent_index": parent, "label": label}
            for parent in range(1, 12, 2)
            for label in (0, 1, 1, 1)
        ]
        matrix = {
            "symmetric": {
                "real": np.column_stack([groups, y]),
                "synthetic": np.asarray(
                    [[groups[r["parent_index"]], r["label"]] for r in variants]
                ),
            }
        }

        class Estimator:
            steps = [("classifier", None)]

            def fit(self, X, target, **kwargs):
                self.training_groups = set(X[:, 0])
                counts = np.bincount(target)
                assert counts[0] == counts[1]
                if kwargs:
                    weights = kwargs["classifier__sample_weight"]
                    assert np.all(weights[: len(X) // 2] == 1)
                    assert set(weights) <= {0.25, 0.5, 1.0}
                return self

            def predict_proba(self, X):
                assert not self.training_groups.intersection(X[:, 0])
                return np.column_stack([1 - X[:, 1], X[:, 1]])

        module = "apps.training.management.commands.compare_valgus_synthesis"
        with patch(f"{module}.configurations", return_value=[{"kind": "test"}]), patch(
            f"{module}.model_for", side_effect=lambda *args: Estimator()
        ):
            selected, trials = select_augmented(
                matrix, y, groups, variants, "min_recall", (0.25, 0.5, 1.0)
            )
        self.assertEqual(selected["accuracy"], 1)
        self.assertEqual(
            {trial["synthetic_weight"] for trial in trials}, {0.25, 0.5, 1.0}
        )
