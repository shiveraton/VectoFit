import math
from typing import ClassVar

from rest_framework import serializers

from apps.analytics.services.feature_schemas import schema_for_target

from .config import default_hyperparameters, validate_hyperparameters
from .models import ModelRegistry, TrainingJob


class TrainingJobSerializer(serializers.ModelSerializer):
    dataset_ids = serializers.PrimaryKeyRelatedField(
        many=True, read_only=True, source="datasets"
    )
    dataset_names = serializers.SerializerMethodField()
    has_artifact = serializers.SerializerMethodField()
    artifact_url = serializers.SerializerMethodField()
    training_manifest_summary = serializers.SerializerMethodField()

    class Meta:
        model = TrainingJob
        fields: ClassVar[list] = [
            "id",
            "dataset_ids",
            "dataset_names",
            "algorithm",
            "view_angle",
            "prediction_target",
            "feature_schema_version",
            "training_manifest_summary",
            "feature_selection",
            "hyperparameters",
            "split_strategy",
            "status",
            "error_message",
            "created_at",
            "started_at",
            "completed_at",
            "sample_count",
            "train_count",
            "test_count",
            "metrics",
            "feature_warnings",
            "has_artifact",
            "artifact_url",
        ]
        read_only_fields = fields

    def get_training_manifest_summary(self, obj):
        manifest = obj.training_manifest or {}
        samples = manifest.get("samples", [])
        train_ids = manifest.get("train_sample_ids", [])
        test_ids = manifest.get("test_sample_ids", [])
        return {
            "manifest_version": manifest.get("manifest_version"),
            "label_source": manifest.get("label_source"),
            "sample_count": len(samples),
            "train_sample_count": len(train_ids),
            "test_sample_count": len(test_ids),
            "class_mapping": manifest.get("class_mapping", {}),
            "feature_schema_version": manifest.get(
                "feature_schema_version", obj.feature_schema_version
            ),
            "manifest_sha256": manifest.get("manifest_sha256"),
            "view_angle": manifest.get("view_angle", obj.view_angle),
            "prediction_target": manifest.get(
                "prediction_target", obj.prediction_target
            ),
        }

    def get_dataset_names(self, obj):
        return [dataset.name for dataset in obj.datasets.all()]

    def get_has_artifact(self, obj):
        return bool(obj.model_artifact)

    def get_artifact_url(self, obj):
        if not obj.model_artifact:
            return None
        request = self.context.get("request")
        url = obj.model_artifact.url
        return request.build_absolute_uri(url) if request else url


class TrainingJobRequestSerializer(serializers.Serializer):
    dataset_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        allow_empty=False,
        help_text="Primary keys of the Datasets to train on.",
    )
    algorithm = serializers.ChoiceField(
        choices=TrainingJob.Algorithm.choices,
        default=TrainingJob.Algorithm.XGBOOST,
    )
    split_strategy = serializers.ChoiceField(
        choices=TrainingJob.TrainingSplit.choices,
        default=TrainingJob.TrainingSplit.HOLDOUT,
    )
    view_angle = serializers.ChoiceField(
        choices=[
            ("diagonal", "Diagonal"),
            ("frontal", "Frontal"),
            ("sagittal", "Sagittal"),
        ],
        required=True,
    )
    prediction_target = serializers.ChoiceField(
        choices=TrainingJob.PredictionTarget.choices,
        default=TrainingJob.PredictionTarget.BINARY_FORM,
    )
    feature_selection = serializers.ListField(
        child=serializers.CharField(),
        allow_empty=False,
        required=False,
        help_text="Non-empty input feature subset. Omitted means all features for the target schema.",
    )
    hyperparameters = serializers.DictField(
        required=False, default=default_hyperparameters
    )
    test_size = serializers.FloatField(default=0.3, min_value=0.1, max_value=0.5)

    def to_internal_value(self, data):
        unknown = sorted(set(data) - set(self.fields))
        if unknown:
            raise serializers.ValidationError(
                {name: "Unknown training field." for name in unknown}
            )
        return super().to_internal_value(data)

    def validate_hyperparameters(self, value):
        try:
            return validate_hyperparameters(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate_dataset_ids(self, value):
        from apps.datasets.models import Dataset

        requested = list(dict.fromkeys(value))
        existing = set(
            Dataset.objects.filter(pk__in=requested).values_list("id", flat=True)
        )
        missing = [pk for pk in requested if pk not in existing]
        if missing:
            raise serializers.ValidationError(f"Unknown dataset id(s): {missing}.")
        return requested

    def validate(self, attrs):
        from apps.datasets.models import Dataset, DatasetVideo

        dataset_ids = attrs["dataset_ids"]
        angle = attrs["view_angle"]
        target = attrs["prediction_target"]
        if target == TrainingJob.PredictionTarget.KNEE_ALIGNMENT:
            from .services.label_policy import resolve_label_source

            try:
                attrs["label_source"] = resolve_label_source()
            except ValueError as exc:
                raise serializers.ValidationError(
                    {"prediction_target": str(exc)}
                ) from exc
        from apps.analytics.services.feature_schemas import schema_for_training

        try:
            schema = schema_for_training(target, attrs["algorithm"])
        except ValueError as exc:
            raise serializers.ValidationError({"algorithm": str(exc)}) from exc
        if attrs["algorithm"] == TrainingJob.Algorithm.GEOMETRY:
            if self.initial_data.get("hyperparameters"):
                raise serializers.ValidationError(
                    {
                        "hyperparameters": "Geometry mode selects its settings inside training folds."
                    }
                )
            if attrs.get("feature_selection") and set(
                attrs["feature_selection"]
            ) != set(schema.feature_order):
                raise serializers.ValidationError(
                    {
                        "feature_selection": "Geometry mode requires the complete feature schema for automatic profile selection."
                    }
                )
            attrs["hyperparameters"] = {}
        selected_features = attrs.get("feature_selection")
        if target == TrainingJob.PredictionTarget.KNEE_ALIGNMENT:
            if angle != "frontal":
                raise serializers.ValidationError(
                    {"view_angle": "FPPA training requires the frontal view."}
                )
        if selected_features is None:
            attrs["feature_selection"] = list(schema.feature_order)
        elif set(selected_features) - set(schema.feature_order):
            raise serializers.ValidationError(
                {
                    "feature_selection": (
                        f"Features must belong to the {schema.version} schema: "
                        f"{list(schema.feature_order)}"
                    )
                }
            )
        attrs["feature_selection"] = [
            name for name in schema.feature_order if name in attrs["feature_selection"]
        ]
        datasets = list(
            Dataset.objects.select_related("view_angle")
            .prefetch_related("videos__view_angle")
            .filter(pk__in=dataset_ids)
        )
        by_id = {dataset.pk: dataset for dataset in datasets}
        incompatible = []
        target_classes = set()
        binary_classes = set()
        participant_ids = set()

        for dataset_id in dataset_ids:
            dataset = by_id[dataset_id]
            if dataset.purpose != "training":
                incompatible.append(f"{dataset.name}: purpose must be 'training'")
            if dataset.status != "READY":
                incompatible.append(
                    f"{dataset.name}: status must be READY (currently {dataset.status})"
                )

            ready_angles = set(
                dataset.videos.filter(status=DatasetVideo.Status.READY).values_list(
                    "view_angle__angle_variant", flat=True
                )
            )
            if (
                not dataset.videos.exists()
                and dataset.view_angle_id
                and dataset.view_angle
            ):
                ready_angles.add(dataset.view_angle.angle_variant)
            if angle not in ready_angles:
                incompatible.append(
                    f"{dataset.name}: no READY data for the {angle} camera angle"
                )
                continue

            samples = dataset.samples.all()
            if target != TrainingJob.PredictionTarget.KNEE_ALIGNMENT:
                samples = samples.filter(is_correct__isnull=False)
            if dataset.videos.exists():
                samples = samples.filter(
                    dataset_video__view_angle__angle_variant=angle,
                    dataset_video__status=DatasetVideo.Status.READY,
                )
            else:
                samples = samples.filter(
                    dataset_video__isnull=True,
                    dataset__view_angle__angle_variant=angle,
                )

            if target == TrainingJob.PredictionTarget.BINARY_FORM:
                present = set(samples.values_list("is_correct", flat=True))
                binary_classes.update(present)
                if not present:
                    incompatible.append(
                        f"{dataset.name}: no labelled samples for {angle}"
                    )
            elif target == TrainingJob.PredictionTarget.KNEE_ALIGNMENT:
                from .services.label_policy import training_label_evidence

                for sample in samples.select_related(
                    "knee_adjudication"
                ).prefetch_related("knee_annotation_records"):
                    target_value = training_label_evidence(
                        sample, attrs["label_source"]
                    )["target"]
                    if target_value in {"good", "bad"}:
                        target_classes.add(target_value)
            else:
                for sample in samples.values("is_correct", "error_label"):
                    if sample["is_correct"]:
                        target_classes.add("correct_form")
                    else:
                        error_label = "_".join(
                            (sample["error_label"] or "").strip().casefold().split()
                        )
                        if error_label and error_label != "correct_form":
                            target_classes.add(error_label)

            if dataset.videos.exists():
                participant_ids.update(
                    samples.exclude(
                        dataset_video__participant__isnull=True
                    ).values_list("dataset_video__participant_id", flat=True)
                )
            elif dataset.participant_id:
                participant_ids.add(dataset.participant_id)

        if incompatible:
            raise serializers.ValidationError({"dataset_ids": incompatible})

        if len(participant_ids) < 2:
            raise serializers.ValidationError(
                {
                    "dataset_ids": (
                        "Group by Participant requires at least two distinct participants "
                        "with labelled repetitions. Select datasets containing another "
                        "participant before training."
                    )
                }
            )

        if (
            attrs["algorithm"] == TrainingJob.Algorithm.GEOMETRY
            and len(participant_ids) < 4
        ):
            raise serializers.ValidationError(
                {
                    "split_strategy": "Geometry selection needs at least four participants."
                }
            )

        if (
            attrs["split_strategy"] == TrainingJob.TrainingSplit.HOLDOUT
            and len(participant_ids) < 3
        ):
            raise serializers.ValidationError(
                {"split_strategy": "Holdout needs at least three participants."}
            )

        if (
            attrs["split_strategy"] == TrainingJob.TrainingSplit.GROUPED_K_FOLD
            and len(participant_ids) < 5
        ):
            raise serializers.ValidationError(
                {"split_strategy": "Grouped 5-Fold needs at least five participants."}
            )

        if target == TrainingJob.PredictionTarget.BINARY_FORM and binary_classes != {
            False,
            True,
        }:
            observed = sorted("GOOD" if value else "BAD" for value in binary_classes)
            raise serializers.ValidationError(
                {
                    "prediction_target": (
                        "Binary form training requires both GOOD and BAD labelled samples "
                        f"for the selected camera angle; observed classes: {observed or ['none']}."
                    )
                }
            )

        if (
            target == TrainingJob.PredictionTarget.ERROR_TYPE
            and len(target_classes) < 2
        ):
            raise serializers.ValidationError(
                {
                    "prediction_target": (
                        "Error-type training requires at least two target classes: "
                        "correct_form and one or more populated error_label categories. "
                        "Annotate incorrect repetitions with specific error labels first."
                    )
                }
            )
        if (
            target == TrainingJob.PredictionTarget.KNEE_ALIGNMENT
            and target_classes
            != {
                "good",
                "bad",
            }
        ):
            raise serializers.ValidationError(
                {
                    "prediction_target": (
                        "Knee-alignment training requires both good and bad "
                        "final annotator targets."
                    )
                }
            )
        return attrs

    def validate_feature_selection(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError("Feature selection must be a list.")
        return list(dict.fromkeys(value))


class ModelPredictionRequestSerializer(serializers.Serializer):
    model_name = serializers.CharField(
        max_length=100, required=False, default="vectofit-squat-classifier"
    )
    view_angle = serializers.ChoiceField(
        choices=[
            ("diagonal", "Diagonal"),
            ("frontal", "Frontal"),
            ("sagittal", "Sagittal"),
        ]
    )
    prediction_target = serializers.ChoiceField(
        choices=TrainingJob.PredictionTarget.choices
    )
    feature_schema_version = serializers.CharField(max_length=48)
    features = serializers.DictField(
        child=serializers.FloatField(allow_null=True), allow_empty=False
    )

    def validate_features(self, value):
        invalid = [
            name
            for name, number in value.items()
            if number is not None and not math.isfinite(number)
        ]
        if invalid:
            raise serializers.ValidationError(
                f"Features must be finite numbers: {invalid}"
            )
        return value


class ModelRegistrySerializer(serializers.ModelSerializer):
    view_angle = serializers.CharField(source="training_job.view_angle", read_only=True)
    prediction_target = serializers.CharField(
        source="training_job.prediction_target", read_only=True
    )
    feature_schema_version = serializers.CharField(
        source="training_job.feature_schema_version", read_only=True
    )

    class Meta:
        model = ModelRegistry
        fields: ClassVar[list] = [
            "id",
            "name",
            "version",
            "training_job",
            "algorithm",
            "view_angle",
            "prediction_target",
            "feature_schema_version",
            "metrics",
            "is_active",
            "created_at",
        ]
        read_only_fields = fields


class ModelStateSerializer(serializers.ModelSerializer):
    view_angle = serializers.CharField(source="training_job.view_angle", read_only=True)
    prediction_target = serializers.CharField(
        source="training_job.prediction_target", read_only=True
    )
    feature_schema_version = serializers.CharField(
        source="training_job.feature_schema_version", read_only=True
    )
    artifact_available = serializers.SerializerMethodField()
    training = serializers.SerializerMethodField()
    features = serializers.SerializerMethodField()
    evaluation = serializers.SerializerMethodField()
    feature_warnings = serializers.SerializerMethodField()
    training_manifest = serializers.SerializerMethodField()
    model_card = serializers.SerializerMethodField()

    class Meta:
        model = ModelRegistry
        fields: ClassVar[list] = [
            "id",
            "name",
            "version",
            "algorithm",
            "view_angle",
            "prediction_target",
            "feature_schema_version",
            "is_active",
            "created_at",
            "artifact_available",
            "training",
            "training_manifest",
            "features",
            "evaluation",
            "feature_warnings",
            "model_card",
        ]
        read_only_fields = fields

    @staticmethod
    def _metric(metrics, key):
        value = metrics.get(key)

        return float(value) if isinstance(value, (int, float)) else None

    def get_artifact_available(self, obj):
        return bool(obj.artifact or obj.training_job.model_artifact)

    def get_training(self, obj):
        job = obj.training_job

        return {
            "job_id": job.id,
            "status": job.status,
            "view_angle": job.view_angle,
            "prediction_target": job.prediction_target,
            "feature_schema_version": job.feature_schema_version,
            "dataset_names": [dataset.name for dataset in job.datasets.all()],
            "sample_count": job.sample_count,
            "train_count": job.train_count,
            "test_count": job.test_count,
            "split_strategy": job.split_strategy,
            "created_at": job.created_at,
            "started_at": job.started_at,
            "completed_at": job.completed_at,
        }

    def get_training_manifest(self, obj):
        job = obj.training_job
        manifest = job.training_manifest or {}

        return manifest if isinstance(manifest, dict) else {}

    def get_features(self, obj):
        metrics = obj.training_job.metrics or obj.metrics or {}

        selected = (
            obj.training_job.feature_selection or metrics.get("feature_names") or []
        )

        importances = metrics.get("feature_importances") or {}

        return {
            "selected": list(selected),
            "importances": {
                str(name): float(value)
                for name, value in importances.items()
                if isinstance(value, (int, float))
            },
        }

    @staticmethod
    def _class_metadata(obj, metrics):
        manifest = obj.training_job.training_manifest or {}
        raw_mapping = (
            manifest.get("class_mapping") or metrics.get("class_mapping") or {}
        )
        raw_names = manifest.get("target_names") or metrics.get("target_names") or []

        mapping = {}
        if isinstance(raw_mapping, dict):
            for key, value in raw_mapping.items():
                try:
                    mapping[int(key)] = str(value)
                except (TypeError, ValueError):
                    continue

        target_names = (
            [str(name) for name in raw_names] if isinstance(raw_names, list) else []
        )
        if not mapping and target_names:
            mapping = {index: name for index, name in enumerate(target_names)}
        if not target_names and mapping:
            target_names = [mapping[index] for index in sorted(mapping)]

        return mapping, target_names

    @staticmethod
    def _per_class_metrics(confusion_matrix, target_names):
        if not isinstance(confusion_matrix, list) or not confusion_matrix:
            return []
        size = len(confusion_matrix)
        if any(
            not isinstance(row, list) or len(row) != size for row in confusion_matrix
        ):
            return []

        per_class = []
        for index in range(size):
            true_positive = confusion_matrix[index][index]
            predicted_count = sum(confusion_matrix[row][index] for row in range(size))
            support = sum(confusion_matrix[index])
            false_positive = predicted_count - true_positive
            false_negative = support - true_positive

            precision = true_positive / predicted_count if predicted_count else None
            recall = true_positive / support if support else None
            if precision is None or recall is None or precision + recall == 0:
                f1 = 0.0 if (precision is not None and recall is not None) else None
            else:
                f1 = 2 * precision * recall / (precision + recall)

            per_class.append(
                {
                    "index": index,
                    "label": (
                        target_names[index]
                        if index < len(target_names)
                        else f"Class {index}"
                    ),
                    "support": support,
                    "predicted_count": predicted_count,
                    "precision": precision,
                    "recall": recall,
                    "f1": f1,
                }
            )
        return per_class

    def get_evaluation(self, obj):
        metrics = obj.training_job.metrics or obj.metrics or {}
        manifest = obj.training_job.training_manifest or {}
        confusion_matrix = metrics.get("confusion_matrix") or []
        class_mapping, target_names = self._class_metadata(obj, metrics)

        return {
            "accuracy": self._metric(
                metrics,
                "accuracy",
            ),
            "balanced_accuracy": self._metric(
                metrics,
                "balanced_accuracy",
            ),
            "precision": self._metric(
                metrics,
                "precision",
            ),
            "recall": self._metric(
                metrics,
                "recall",
            ),
            "f1": self._metric(
                metrics,
                "f1",
            ),
            "confusion_matrix": confusion_matrix,
            "class_mapping": {
                str(index): name for index, name in sorted(class_mapping.items())
            },
            "target_names": target_names,
            "per_class": self._per_class_metrics(confusion_matrix, target_names),
            "overall_class_distribution": (
                metrics.get("overall_class_distribution") or {}
            ),
            "train_class_distribution": (metrics.get("train_class_distribution") or {}),
            "test_class_distribution": (metrics.get("test_class_distribution") or {}),
            "evaluation_scope": "held_out_test_set",
            "test_count": (
                len(manifest.get("test_sample_ids") or [])
                if isinstance(manifest.get("test_sample_ids"), list)
                else obj.training_job.test_count
            ),
        }

    def get_feature_warnings(self, obj):
        return list(obj.training_job.feature_warnings or [])

    def get_model_card(self, obj):
        from .services.model_card import build_model_card

        return build_model_card(obj)
