from django.test import SimpleTestCase

from apps.training.management.commands.combine_knee_experiments import combine_predictions


class KneeEnsembleTests(SimpleTestCase):
    def test_aligns_samples_by_id_before_voting(self):
        def row(sid, label, prediction):
            return {"sample_id": sid, "participant": f"p{sid}", "label": label, "prediction": prediction}

        members = [[row(1, 0, 0), row(2, 1, 1)],
                   [row(2, 1, 1), row(1, 0, 1)],
                   [row(1, 0, 0), row(2, 1, 0)]]
        result = combine_predictions(members)
        self.assertEqual([(r["sample_id"], r["prediction"]) for r in result], [(1, 0), (2, 1)])

    def test_rejects_different_ground_truth(self):
        original = {"sample_id": 1, "participant": "p1", "label": 0, "prediction": 0}
        changed = {**original, "label": 1}
        with self.assertRaises(ValueError):
            combine_predictions([[original], [changed], [original]])

    def test_rejects_missing_predictions(self):
        original = {"sample_id": 1, "participant": "p1", "label": 0, "prediction": 0}
        with self.assertRaises(ValueError):
            combine_predictions([[original], [], [original]])

    def test_rejects_duplicate_samples(self):
        original = {"sample_id": 1, "participant": "p1", "label": 0, "prediction": 0}
        with self.assertRaises(ValueError):
            combine_predictions([[original, original], [original], [original]])
