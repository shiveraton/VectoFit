from unittest.mock import patch

from django.test import TestCase

from apps.training.models import TrainingJob
from apps.training.tasks import run_training_job_task


class TrainingTaskStatusTests(TestCase):
    @patch("apps.training.tasks.run_training_job")
    def test_dispatch_uses_persisted_configuration_and_skips_duplicates(self, run):
        job = TrainingJob.objects.create()
        run_training_job_task.run(job.pk, dataset_ids=[21], prediction_target="knee_alignment")
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs, {})
        self.assertEqual(run.call_args.args[0].pk, job.pk)
        run_training_job_task.run(job.pk)
        run.assert_called_once()

    @patch("apps.training.tasks.run_training_job", side_effect=ValueError("Training failed"))
    def test_failure_is_saved_and_not_restarted(self, run):
        job = TrainingJob.objects.create()
        with self.assertRaisesMessage(ValueError, "Training failed"):
            run_training_job_task.run(job.pk)
        job.refresh_from_db()
        self.assertEqual(job.status, TrainingJob.Status.FAILED)
        self.assertEqual(job.error_message, "Training failed")
        self.assertIsNotNone(job.completed_at)
        self.assertEqual(run_training_job_task.run(job.pk), TrainingJob.Status.FAILED)
        run.assert_called_once()
