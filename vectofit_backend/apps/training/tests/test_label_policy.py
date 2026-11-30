import hashlib
import json
from datetime import date
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.analytics.services.fppa import M1_FEATURES
from apps.assessments.models import AssessmentSession, RepAssessment
from apps.datasets.models import Dataset, DatasetSample, DatasetVideo, KneeAdjudication, KneeAnnotation, Participant, ViewAngle
from apps.datasets.services.knee_label import knee_label_evidence
from apps.exercises.models import ExerciseVariant
from apps.training.models import TrainingJob
from apps.training.services.data_loader import TrainingConfigurationError, build_samples, prepare_knee_samples
from apps.training.services.label_policy import resolve_label_source
from apps.training.services.run_training_job import run_training_job
from apps.training.services.trainer import load_model


def rating(good):
    return {"left": {"grade": "aligned" if good else "deviated", "direction": "none" if good else "varus"},
            "right": {"grade": "aligned", "direction": "none"}, "notes": ""}


@override_settings(KNEE_TRAINING_ANNOTATOR_USERNAME="jaymorales", SECURE_SSL_REDIRECT=False)
class TrainingLabelPolicyTests(APITestCase):
    def setUp(self):
        users = get_user_model()
        self.jay = users.objects.create_user(username="jaymorales")
        self.other = users.objects.create_user(username="cliff")
        self.admin = users.objects.create_superuser(username="admin", email="admin@example.com", password="pass")
        self.dataset = Dataset.objects.create(name="Primary labels", purpose="training", status="READY", exercise_type="bodyweight_squat")
        self.angle = ViewAngle.objects.create(angle_variant="frontal")
        variant = ExerciseVariant.objects.create(name="Squat", exercise_variant="squat", variant_type="BW")
        self.samples = []
        for group in range(3):
            person = Participant.objects.create(participant_code=f"P{group}")
            video = DatasetVideo.objects.create(dataset=self.dataset, participant=person, view_angle=self.angle,
                                                status="READY", video_file=f"source-{group}.mp4")
            session = AssessmentSession.objects.create(user=self.jay, exercise_variant=variant, video_file=f"session-{group}.mp4")
            for index, good in enumerate((True, False), 1):
                points = {"left_hip": [100, 100], "right_hip": [140, 100],
                          "left_knee": [100 if good else 90, 150], "right_knee": [140, 150],
                          "left_ankle": [100, 200], "right_ankle": [140, 200]}
                frames = [{"landmarks": points, "timestamp_ms": i * 1000 / 30, "source_width": 1280,
                           "source_height": 720, "native_fps": 30, "frame_index": i} for i in range(12)]
                rep = RepAssessment.objects.create(session=session, rep_number=index, landmark_series=frames)
                sample = DatasetSample.objects.create(dataset=self.dataset, dataset_video=video, rep_assessment=rep)
                jay = KneeAnnotation.objects.create(sample=sample, annotator=self.jay, annotation=rating(good))
                other = KneeAnnotation.objects.create(sample=sample, annotator=self.other, annotation=rating(not good))
                KneeAdjudication.objects.create(sample=sample, annotation=rating(not good), adjudicator="expert",
                                                decision_date=date(2026, 11, 1), source_record_ids=[jay.pk, other.pk], import_sha256="a" * 64)
                self.samples.append(sample)

    def test_readiness_and_training_use_only_jay_despite_other_ratings_and_adjudication(self):
        source = resolve_label_source()
        self.assertEqual(source["annotator_id"], self.jay.pk)
        self.assertTrue(source["adjudication_deferred"])
        self.assertEqual(knee_label_evidence(self.samples[0])["target"], "bad")
        prepared = prepare_knee_samples([self.dataset])
        trained = build_samples([self.dataset], list(M1_FEATURES), view_angle="frontal", prediction_target="knee_alignment")
        self.assertEqual(prepared.labels, ["good", "bad"] * 3)
        self.assertEqual(trained.labels, prepared.labels)
        self.assertEqual(prepared.readiness_report()["label_source"], source)
        for metadata in prepared.sample_metadata:
            self.assertEqual(metadata["annotator_ids"], [self.jay.pk])
            self.assertIsNone(metadata["adjudication"])
        self.assertEqual(KneeAdjudication.objects.count(), 6)
        self.assertEqual(KneeAnnotation.objects.count(), 12)

    def test_missing_and_cleared_primary_ratings_never_fall_back(self):
        KneeAnnotation.objects.filter(sample=self.samples[0], annotator=self.jay).delete()
        KneeAnnotation.objects.create(sample=self.samples[1], annotator=self.jay, annotation=None)
        prepared = prepare_knee_samples([self.dataset])
        self.assertEqual(len(prepared.rows), 4)
        self.assertEqual(prepared.readiness_report()["exclusion_counts"], {"missing_annotation": 2})
        self.assertEqual(KneeAdjudication.objects.count(), 6)

    def test_missing_primary_account_fails_instead_of_using_adjudication(self):
        with override_settings(KNEE_TRAINING_ANNOTATOR_USERNAME="missing"):
            with self.assertRaisesRegex(TrainingConfigurationError, "annotator does not exist"):
                prepare_knee_samples([self.dataset])

    def test_explicit_legacy_policy_can_be_restored(self):
        with override_settings(KNEE_TRAINING_ANNOTATOR_USERNAME=""):
            prepared = prepare_knee_samples([self.dataset])
        self.assertEqual(prepared.labels, ["bad", "good"] * 3)
        self.assertEqual(prepared.label_source, {"kind": "consensus_adjudication"})

    def test_grouped_k_fold_requires_five_participants_at_request_time(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(reverse("training-job-create"), {
            "dataset_ids": [self.dataset.pk], "view_angle": "frontal",
            "prediction_target": "knee_alignment", "split_strategy": "grouped_k_fold",
        }, format="json")
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("at least five participants", str(response.data["split_strategy"]))

    def add_two_participants(self):
        for index, video in enumerate(self.dataset.videos.all()[:2]):
            participant = Participant.objects.create(participant_code=f"EXTRA{index}")
            original_samples = list(video.samples.all())
            video.pk = None
            video.participant = participant
            video.save()
            for sample in original_samples:
                annotation = KneeAnnotation.objects.get(sample=sample, annotator=self.jay).annotation
                sample.pk = None
                sample.dataset_video = video
                sample.save()
                KneeAnnotation.objects.create(sample=sample, annotator=self.jay, annotation=annotation)

    def test_grouped_k_fold_runs_through_api_and_worker(self):
        self.add_two_participants()
        self.client.force_authenticate(self.admin)
        with patch("apps.training.views._enqueue_training_job"):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(reverse("training-job-create"), {
                    "dataset_ids": [self.dataset.pk], "view_angle": "frontal",
                    "prediction_target": "knee_alignment", "split_strategy": "grouped_k_fold",
                    "hyperparameters": {"n_estimators": 10},
                }, format="json")
        self.assertEqual(response.status_code, 202, response.data)
        job = TrainingJob.objects.get(pk=response.data["id"])
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            run_training_job(job)
            job.refresh_from_db()
            self.assertEqual(job.metrics["fold_count"], 5)
            self.assertEqual(job.metrics["evaluation_method"], "grouped_k_fold")
            self.assertEqual(len(job.training_manifest["folds"]), 5)
            self.assertTrue(all(row["split"] == "out_of_fold" for row in job.training_manifest["samples"]))
            self.assertTrue(job.model_artifact)

    def test_request_pins_source_and_worker_preserves_it_when_default_changes(self):
        self.client.force_authenticate(self.admin)
        with patch("apps.training.views._enqueue_training_job"):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(reverse("training-job-create"), {
                    "dataset_ids": [self.dataset.pk], "view_angle": "frontal", "prediction_target": "knee_alignment",
                    "hyperparameters": {"n_estimators": 10},
                }, format="json")
        self.assertEqual(response.status_code, 202, response.data)
        job = TrainingJob.objects.get(pk=response.data["id"])
        self.assertEqual(job.training_manifest["label_source"]["annotator_id"], self.jay.pk)
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media, KNEE_TRAINING_ANNOTATOR_USERNAME="cliff"):
            run_training_job(job)
            job.refresh_from_db()
            self.assertEqual(job.status, "COMPLETED")
            self.assertEqual(job.metrics["label_source"]["annotator_id"], self.jay.pk)
            self.assertEqual(job.metrics["overall_class_distribution"], {"bad": 3, "good": 3})
            self.assertTrue(job.model_artifact)
            with job.model_artifact.open("rb") as artifact:
                self.assertEqual(load_model(artifact.read()).n_features_in_, 6)
            manifest = dict(job.training_manifest)
            digest = manifest.pop("manifest_sha256")
            expected = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
            self.assertEqual(digest, expected)
            self.assertTrue(all(r["annotator_ids"] == [self.jay.pk] for r in manifest["samples"]))
            self.assertEqual(manifest["label_source"]["annotator_id"], self.jay.pk)
        self.assertEqual(KneeAdjudication.objects.count(), 6)

    def test_geometry_api_worker_registry_and_inference_use_the_same_model(self):
        from apps.analytics.services.knee_geometry import FEATURE_SCHEMA_VERSION
        from .services.model_inference import predict_with_model, predict_repetition_with_active_model
        from .services.inference_simulation import validate_simulation_model
        from .services.model_card import build_model_card

        self.add_two_participants()
        self.client.force_authenticate(self.admin)
        with patch("apps.training.views._enqueue_training_job"):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(reverse("training-job-create"), {
                    "dataset_ids": [self.dataset.pk], "view_angle": "frontal",
                    "prediction_target": "knee_alignment", "algorithm": "geometry_auto",
                    "split_strategy": "grouped_k_fold",
                }, format="json")
        self.assertEqual(response.status_code, 202, response.data)
        job = TrainingJob.objects.get(pk=response.data["id"])
        self.assertEqual(job.feature_schema_version, FEATURE_SCHEMA_VERSION)
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media), patch(
            "apps.training.services.geometry_training.configurations",
            return_value=[{"kind": "xgboost", "max_depth": 1, "balanced": True}],
        ):
            run_training_job(job)
            job.refresh_from_db()
            registry = job.registry_entries.get()
            self.assertFalse(registry.is_active)
            self.assertEqual(job.metrics["fold_count"], 15)
            self.assertEqual(job.training_manifest["label_source"]["annotator_id"], self.jay.pk)
            self.assertEqual(job.training_manifest["selected_features"], job.feature_selection)
            self.assertTrue(build_model_card(registry)["activation"]["allowed"])
            with registry.artifact.open("rb") as artifact:
                model = load_model(artifact.read())
            features = job.training_manifest["samples"][0]["features"]
            prediction = predict_with_model(registry, features=features, feature_schema_version=FEATURE_SCHEMA_VERSION)
            expected = model.predict([[features[name] for name in job.feature_selection]])[0]
            self.assertEqual(prediction["predicted_class"], ["bad", "good"][expected])
            self.assertEqual(prediction["decision_threshold"], job.metrics["final_selection"]["threshold"])
            self.assertEqual(prediction["score_kind"], model.score_kind)
            validate_simulation_model(registry)
            registry.is_active = True
            registry.save(update_fields=["is_active"])
            assessment_prediction = predict_repetition_with_active_model(
                self.samples[0].rep_assessment.landmark_series,
                frame_width=1280, frame_height=720, native_fps=30, view_angle="frontal",
            )
            self.assertEqual(assessment_prediction["predicted_class"], prediction["predicted_class"])
            self.assertEqual(assessment_prediction["decision_threshold"], prediction["decision_threshold"])
