import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from django.test import SimpleTestCase

from vectofit_backend.apps.training.experiments.test_annotator_augmentation import (
    export_variants,
)


class SyntheticVariantTests(SimpleTestCase):
    def test_variants_keep_parent_labels_and_participant_groups(self):
        rows = [
            {"sample_id": 10, "participant": "p1"},
            {"sample_id": 20, "participant": "p2"},
        ]
        matrix = {
            "X": np.asarray([[1.0, 2.0], [3.0, 4.0]]),
            "columns": ["left_offset", "right_offset"],
        }
        with TemporaryDirectory() as directory:
            summary = export_variants(
                rows,
                np.asarray([1, 0]),
                {"id": 18, "username": "jaymorales"},
                matrix,
                Path(directory),
            )
            data = json.loads((Path(directory) / "training_variants.json").read_text())
        self.assertEqual(summary["real_reps"], 2)
        self.assertEqual(summary["synthetic_variants"], 2)
        self.assertEqual(summary["independent_participants"], 2)
        for index, source in enumerate(rows):
            original, mirror = data["rows"][index * 2 : index * 2 + 2]
            self.assertEqual(original["source_sample_id"], mirror["source_sample_id"])
            self.assertEqual(original["participant"], mirror["participant"])
            self.assertEqual(original["label"], mirror["label"])
            self.assertEqual(mirror["features"], original["features"][::-1])
            self.assertEqual(
                mirror["label_origin"], "inferred_label_preserving_transform"
            )
