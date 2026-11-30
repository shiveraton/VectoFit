from unittest.mock import patch

import numpy as np
from django.test import SimpleTestCase

from apps.analytics.services.knee_geometry import FEATURE_ORDER, PROFILE_COLUMNS, extract_geometry_features
from .models import TrainingJob
from .services.data_loader import SampleSet
from .services.geometry_artifact import GeometryModel
from .services.geometry_selection import model_for
from .services.geometry_training import select_and_fit, train_geometry
from .services.trainer import load_model, serialize_model
from .test_accuracy_diagnosis import pose_frame


class GeometryPipelineTests(SimpleTestCase):
    def test_manifest_hash_survives_database_signed_zero_normalisation(self):
        import json
        from .services.run_training_job import normalise_manifest_numbers
        from .services.model_card import _manifest_digest

        manifest = normalise_manifest_numbers({'samples': [{'features': {'offset': -0.0}}]})
        digest = _manifest_digest(manifest)
        stored = json.loads(json.dumps(manifest).replace('-0.0', '0.0'))
        self.assertEqual(digest, _manifest_digest(stored))
        self.assertNotIn('-0.0', json.dumps(manifest))

    def test_feature_profiles_and_missing_geometry_use_the_shared_schema(self):
        frames = [pose_frame() for _ in range(12)]
        for index, frame in enumerate(frames):
            frame['timestamp_ms'] = index * 1000 / 30
        features, metadata = extract_geometry_features(frames, frame_width=1280, frame_height=720, native_fps=30)
        self.assertTrue(metadata['valid'])
        self.assertEqual(set(features), set(FEATURE_ORDER))
        self.assertEqual({name: len(columns) for name, columns in PROFILE_COLUMNS.items()},
                         {'geometry': 30, 'combined': 47, 'symmetric': 20})
        for frame in frames:
            frame['landmarks']['left_ankle'][0] = frame['landmarks']['right_ankle'][0]
        features, _ = extract_geometry_features(frames, frame_width=1280, frame_height=720, native_fps=30)
        self.assertIsNone(features['knee_ankle_width_ratio_bottom'])

    def test_every_model_family_retains_preprocessing_scores_and_threshold_after_loading(self):
        labels = np.tile([0, 1], 12)
        matrix = np.random.default_rng(42).normal(size=(24, 3))
        matrix[:, 0] += labels * 2
        matrix[0, 1] = np.nan
        configs = [{'kind': 'xgboost', 'max_depth': 1, 'balanced': True},
                   {'kind': 'svm', 'C': 1.0, 'balanced': True},
                   {'kind': 'logistic', 'C': 1.0, 'balanced': False},
                   {'kind': 'extra_trees', 'min_samples_leaf': 5, 'balanced': True}]
        for config in configs:
            with self.subTest(model=config['kind']):
                pipeline = model_for(config, labels).fit(matrix, labels)
                model = GeometryModel(pipeline, {'config': config, 'threshold': 0.7}, ['a', 'b', 'c'])
                restored = load_model(serialize_model(model))
                np.testing.assert_allclose(restored.predict_proba(matrix), model.predict_proba(matrix))
                np.testing.assert_array_equal(restored.predict(matrix), model.predict(matrix))
                self.assertEqual(restored.threshold, 0.7)
                self.assertEqual(restored.columns, ['a', 'b', 'c'])
                corrupted = bytearray(serialize_model(model))
                corrupted[-1] = ord('x') if corrupted[-1] != ord('x') else ord('y')
                with patch('apps.training.services.geometry_artifact.pickle.loads') as unpickle:
                    with self.assertRaisesRegex(ValueError, 'signature'):
                        load_model(bytes(corrupted))
                    unpickle.assert_not_called()

    def test_outer_participants_never_enter_inner_selection_and_each_repeat_covers_all_samples(self):
        labels = ['bad', 'good'] * 12
        rows = np.random.default_rng(42).normal(size=(24, len(FEATURE_ORDER)))
        samples = SampleSet(features=list(FEATURE_ORDER), feature_names=list(FEATURE_ORDER),
                            rows=rows.tolist(), labels=labels, groups=np.repeat(np.arange(12), 2).tolist(),
                            sample_ids=list(range(24)), warnings=[], errors=[], prediction_target='knee_alignment')
        with patch('apps.training.services.geometry_training.configurations', return_value=[
            {'kind': 'xgboost', 'max_depth': 1, 'balanced': True}]), patch(
                'apps.training.services.geometry_training.select_and_fit', wraps=select_and_fit) as select:
            result = train_geometry(samples, split_strategy=TrainingJob.TrainingSplit.GROUPED_K_FOLD, test_size=0.3)
        self.assertEqual(len(result['folds']), 15)
        self.assertEqual(len(select.call_args_list), 16)
        for repeat in (1, 2, 3):
            tested = []
            for index, fold in enumerate(result['folds']):
                training_groups = set(select.call_args_list[index].args[2])
                test_groups = {samples.groups[i] for i in fold['test_idx']}
                self.assertFalse(training_groups & test_groups)
                if fold['repeat'] == repeat:
                    tested.extend(fold['test_idx'])
            self.assertEqual(sorted(tested), list(range(24)))
        self.assertEqual(len(result['metrics']['oof_predictions']), 72)
        self.assertEqual([row['sample_id'] for row in result['metrics']['oof_predictions']], list(range(24)) * 3)
        for row, probabilities in zip(result['metrics']['oof_predictions'], result['metrics']['held_out_probabilities']):
            self.assertEqual(row['good_score'], probabilities['good'])
            self.assertEqual(row['prediction'], int(row['good_score'] >= row['threshold']))
        self.assertEqual(np.sum(result['metrics']['confusion_matrix']), 72)
        self.assertAlmostEqual(result['metrics']['accuracy'], np.mean([r['accuracy'] for r in result['metrics']['repeat_metrics']]))
