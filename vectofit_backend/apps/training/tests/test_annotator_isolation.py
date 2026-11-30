from copy import deepcopy

import numpy as np
from django.test import SimpleTestCase

from vectofit_backend.apps.training.experiments.compare_annotator_labels import isolated_target, mapped_folds, prepare_conditions


def rating(record_id, annotator_id, good, created_at="2026-11-01T10:00:00+00:00"):
    return {"id": record_id, "annotator_id": annotator_id, "created_at": created_at,
            "annotation": {"left": {"grade": "aligned" if good else "deviated"},
                           "right": {"grade": "aligned"}}}


class AnnotatorIsolationTests(SimpleTestCase):
    def test_latest_rating_uses_actual_timestamp_then_record_id(self):
        records = [rating(1, 1, True, "2026-11-01T11:00:00+02:00"),
                   rating(2, 1, False, "2026-11-01T10:00:00+00:00"), rating(3, 2, True)]
        self.assertEqual(isolated_target(records, 1), "bad")
        records.append(rating(4, 1, True))
        self.assertEqual(isolated_target(records, 1), "good")

    def test_cleared_latest_rating_does_not_fall_back(self):
        records = [rating(1, 1, True), {**rating(2, 1, True), "annotation": None}]
        self.assertEqual(isolated_target(records, 1), "incomplete")
        self.assertEqual(isolated_target(records, 2), "missing")

    def test_original_labels_are_independent_of_adjudication(self):
        snapshot = {"rows": [{"sample_id": 1, "participant": "p1", "label": "good"},
                             {"sample_id": 2, "participant": "p2", "label": "bad"}]}
        before = deepcopy(snapshot)
        annotations = {"annotators": [{"id": 1}, {"id": 2}], "rows": [
            {"sample_id": 1, "annotations": [rating(1, 1, False), rating(2, 2, True)]},
            {"sample_id": 2, "annotations": [rating(3, 1, True), rating(4, 2, False)]}]}
        rows, labels, exclusions = prepare_conditions(snapshot, annotations)
        np.testing.assert_array_equal(labels["annotator_1"], [0, 1])
        np.testing.assert_array_equal(labels["annotator_2"], [1, 0])
        np.testing.assert_array_equal(labels["adjudicated"], [1, 0])
        self.assertEqual(len(rows), 2)
        self.assertFalse(exclusions)
        self.assertEqual(snapshot, before)

    def test_missing_rating_excludes_case_from_every_paired_condition(self):
        snapshot = {"rows": [{"sample_id": i, "participant": f"p{i}", "label": "good" if i == 1 else "bad"} for i in (1, 2, 3)]}
        annotations = {"annotators": [{"id": 1}, {"id": 2}], "rows": [
            {"sample_id": 1, "annotations": [rating(1, 1, True), rating(2, 2, True)]},
            {"sample_id": 2, "annotations": [rating(3, 1, False), rating(4, 2, False)]},
            {"sample_id": 3, "annotations": [rating(5, 1, True)]}]}
        rows, labels, exclusions = prepare_conditions(snapshot, annotations)
        self.assertEqual([r["sample_id"] for r in rows], [1, 2])
        self.assertTrue(all(len(y) == 2 for y in labels.values()))
        self.assertEqual(exclusions, [{"sample_id": 3, "targets": {"annotator_2": "missing"}}])

    def test_reference_folds_cover_each_case_once(self):
        rows = [{"sample_id": i, "participant": "p1" if i < 3 else "p2"} for i in (1, 2, 3, 4)]
        reference = {"folds": [{"train_sample_ids": [1, 2], "test_sample_ids": [3, 4]},
                               {"train_sample_ids": [3, 4], "test_sample_ids": [1, 2]}]}
        folds = mapped_folds(rows, reference)
        self.assertEqual(sorted(i for _, test in folds for i in test), [0, 1, 2, 3])
        reference["folds"][0] = {"train_sample_ids": [1, 3], "test_sample_ids": [2, 4]}
        with self.assertRaises(ValueError):
            mapped_folds(rows, reference)
