import logging

import numpy as np
from sklearn.metrics import accuracy_score, balanced_accuracy_score, classification_report, confusion_matrix, f1_score, precision_score, recall_score
from sklearn.model_selection import GroupKFold, StratifiedGroupKFold

from apps.analytics.services.knee_geometry import FEATURE_ORDER, PROFILE_COLUMNS
from ..models import TrainingJob
from .geometry_artifact import GeometryModel
from .geometry_selection import configurations, model_for, scores, select_model
from .trainer import InsufficientDataError, make_folds

logger = logging.getLogger(__name__)
THRESHOLDS = np.linspace(0.25, 0.75, 11).tolist()


def training_matrices(samples):
    indices = {name: index for index, name in enumerate(samples.feature_names)}
    if set(indices) != set(FEATURE_ORDER):
        raise InsufficientDataError('Geometry selection requires the complete geometry feature schema.')
    matrix = np.asarray(samples.rows, dtype=float)
    if np.isinf(matrix).any():
        raise InsufficientDataError('Geometry features contain infinite values.')
    return {name: {'columns': list(columns), 'X': matrix[:, [indices[column] for column in columns]]}
            for name, columns in PROFILE_COLUMNS.items()}


def select_and_fit(matrices, labels, groups):
    if len(set(groups)) < 3:
        raise InsufficientDataError('Geometry selection needs at least three training participants in each outer fold.')
    folds = list(GroupKFold(n_splits=3).split(labels, groups=groups))
    try:
        selected, trials = select_model(matrices, labels, groups, configurations(), THRESHOLDS, inner_folds=folds)
    except ValueError as exc:
        raise InsufficientDataError(str(exc)) from exc
    matrix = matrices[selected['feature_set']]
    pipeline = model_for(selected['config'], labels)
    pipeline.fit(matrix['X'], labels)
    return GeometryModel(pipeline, selected, matrix['columns']), trials


def train_geometry(samples, *, split_strategy, test_size):
    matrices = training_matrices(samples)
    labels = np.asarray([int(label == 'good') for label in samples.labels])
    groups = np.asarray(samples.groups)
    if set(samples.labels) != {'good', 'bad'} or len(set(groups)) < 4:
        raise InsufficientDataError('Geometry training requires both classes and at least four participants.')
    repeated = split_strategy == TrainingJob.TrainingSplit.GROUPED_K_FOLD
    seeds = [42, 142, 242] if repeated else [42]
    records, actual, predicted, held_out, oof, repeat_metrics = [], [], [], [], [], []
    for repeat, seed in enumerate(seeds, 1):
        if repeated:
            if len(set(groups)) < 5:
                raise InsufficientDataError('Grouped 5-Fold needs at least five participants.')
            folds = [(str(index), train, test) for index, (train, test) in enumerate(
                StratifiedGroupKFold(5, shuffle=True, random_state=seed).split(labels, labels, groups), 1)]
        else:
            folds = make_folds(split_strategy, groups, test_size, seed)
        repeat_actual, repeat_predicted = [], []
        for name, train, test in folds:
            if set(groups[train]) & set(groups[test]):
                raise InsufficientDataError('Participant overlap in outer fold.')
            training = {profile: {'columns': matrix['columns'], 'X': matrix['X'][train]}
                        for profile, matrix in matrices.items()}
            model, trials = select_and_fit(training, labels[train], groups[train])
            values = scores(model.pipeline, matrices[model.selection['feature_set']]['X'][test])
            predictions = (values >= model.threshold).astype(int)
            repeat_actual.extend(labels[test].tolist())
            repeat_predicted.extend(predictions.tolist())
            actual.extend(labels[test].tolist())
            predicted.extend(predictions.tolist())
            held_out.extend([{'bad': float(1 - value), 'good': float(value)} for value in values])
            oof.extend([{'sample_id': samples.sample_ids[index], 'participant': str(groups[index]),
                         'label': int(labels[index]), 'prediction': int(prediction), 'repeat': repeat,
                         'fold': name, 'good_score': float(value), 'threshold': model.threshold,
                         'score_kind': model.score_kind}
                        for index, prediction, value in zip(test, predictions, values)])
            records.append({'participant': name, 'repeat': repeat, 'seed': seed,
                            'train_idx': train.tolist(), 'test_idx': test.tolist(),
                            'selected': model.selection, 'inner_trials': trials,
                            'feature_names': model.columns})
            logger.info('Geometry training completed repeat %s fold %s: %s', repeat, name, model.selection)
        repeat_metrics.append({'seed': seed, 'accuracy': float(accuracy_score(repeat_actual, repeat_predicted)),
                               'balanced_accuracy': float(balanced_accuracy_score(repeat_actual, repeat_predicted))})
    model, trials = select_and_fit(matrices, labels, groups)
    targets = ['bad', 'good']
    train_idx = records[0]['train_idx'] if split_strategy == TrainingJob.TrainingSplit.HOLDOUT else list(range(len(labels)))
    test_idx = records[0]['test_idx'] if split_strategy == TrainingJob.TrainingSplit.HOLDOUT else list(range(len(labels)))
    if split_strategy != TrainingJob.TrainingSplit.HOLDOUT:
        sample_order = {sample_id: index for index, sample_id in enumerate(samples.sample_ids)}
        ordered = sorted(zip(oof, held_out), key=lambda pair: (pair[0]['repeat'], sample_order[pair[0]['sample_id']]))
        oof = [row for row, _ in ordered]
        held_out = [probabilities for _, probabilities in ordered]
    def distribution(indices):
        return {name: int(np.sum(labels[indices] == index)) for index, name in enumerate(targets)}
    metrics = {
        'evaluation_method': split_strategy, 'pipeline': 'geometry_nested_v1',
        'fold_count': len(records), 'outer_folds_per_repeat': len(records) // len(seeds),
        'evaluation_repeats': len(seeds), 'repeat_metrics': repeat_metrics, 'inner_fold_count': 3,
        'accuracy': float(accuracy_score(actual, predicted)),
        'balanced_accuracy': float(balanced_accuracy_score(actual, predicted)),
        'f1': float(f1_score(actual, predicted, average='macro', zero_division=0)),
        'precision': float(precision_score(actual, predicted, average='macro', zero_division=0)),
        'recall': float(recall_score(actual, predicted, average='macro', zero_division=0)),
        'macro_f1': float(f1_score(actual, predicted, average='macro', zero_division=0)),
        'averaging': 'macro', 'confusion_matrix': confusion_matrix(actual, predicted, labels=[0, 1]).tolist(),
        'classification_report': classification_report(actual, predicted, labels=[0, 1], target_names=targets, zero_division=0),
        'class_mapping': {'0': 'bad', '1': 'good'}, 'target_names': targets,
        'prediction_target': 'knee_alignment', 'held_out_probabilities': held_out,
        'train_class_distribution': distribution(train_idx), 'test_class_distribution': distribution(test_idx),
        'overall_class_distribution': distribution(list(range(len(labels)))),
        'train_participant_count': len(set(groups[records[0]['train_idx']])),
        'test_participant_count': len(set(groups[records[0]['test_idx']])),
        'feature_names': model.columns, 'feature_importances': {},
        'final_selection': model.selection, 'final_inner_trials': trials,
        'score_kind': model.score_kind,
        'evaluation_note': 'Outer participants are excluded from preprocessing, feature/model selection and threshold tuning. Repeats reuse participants; this is exploratory validation.',
    }
    if split_strategy != TrainingJob.TrainingSplit.HOLDOUT:
        metrics['oof_predictions'] = oof
    return {'model': model, 'metrics': metrics, 'train_idx': train_idx, 'test_idx': test_idx,
            'feature_names': model.columns, 'hyperparameters': model.selection['config'],
            'seed': 42, 'folds': records, 'final_scale_pos_weight': None, 'task_profile': 'quality',
            'target_names': targets, 'class_mapping': metrics['class_mapping']}
