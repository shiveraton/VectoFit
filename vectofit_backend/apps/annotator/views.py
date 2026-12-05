import math
from django.conf import settings
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import F, Prefetch
from django.http import Http404
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404
from django.utils.crypto import constant_time_compare
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from rest_framework import serializers
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import AllowAny, BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import Profile
from apps.datasets.models import Dataset, KneeAnnotation
from apps.datasets.services.assignments import assigned_review_samples, assigned_samples, review_samples
from apps.datasets.services.frontal import require_frontal_annotation, sample_angle
from apps.datasets.services.media import protected_file_response
from apps.datasets.serializers import KneeAnnotationField
from apps.datasets.services.annotation import latest_annotation
from apps.datasets.services.knee_label import knee_target


class IsPublicAnnotator(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(
            user.is_authenticated
            and user.is_active
            and not user.is_staff
            and not user.is_superuser
            and getattr(getattr(user, "profile", None), "is_annotator", False)
        )


@method_decorator(never_cache, name="dispatch")
class PublicView(APIView):
    authentication_classes = (SessionAuthentication,)
    permission_classes = (IsPublicAnnotator,)


def identity(user):
    return {"id": user.pk, "username": user.username, "is_annotator": True}


class CsrfView(PublicView):
    permission_classes = (AllowAny,)

    def get(self, request):
        return Response({"csrfToken": get_token(request)})


class EnrollmentSerializer(serializers.Serializer):
    username = serializers.RegexField(r"^[\w.@+-]+$", max_length=150)
    email = serializers.EmailField()
    password = serializers.CharField(
        write_only=True, trim_whitespace=False, max_length=256
    )
    confirm_password = serializers.CharField(write_only=True, trim_whitespace=False)
    invitation_code = serializers.CharField(
        write_only=True, trim_whitespace=False, max_length=256
    )

    def validate(self, data):
        secret = settings.ANNOTATOR_INVITATION_CODE
        if not secret or not constant_time_compare(data["invitation_code"], secret):
            raise serializers.ValidationError("Invalid invitation code.")
        if data["password"] != data["confirm_password"]:
            raise serializers.ValidationError("Passwords do not match.")
        user = get_user_model()(username=data["username"], email=data["email"])
        try:
            validate_password(data["password"], user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"password": exc.messages}) from exc
        return data


@method_decorator(csrf_protect, name="dispatch")
class RegisterView(PublicView):
    permission_classes = (AllowAny,)

    def post(self, request):
        serializer = EnrollmentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            with transaction.atomic():
                user = get_user_model().objects.create_user(
                    username=data["username"],
                    email=data["email"],
                    password=data["password"],
                    is_staff=False,
                    is_superuser=False,
                )
                Profile.objects.update_or_create(
                    user=user, defaults={"is_annotator": True, "email": data["email"]}
                )
        except IntegrityError:
            raise serializers.ValidationError("Username is unavailable.")
        return Response({"detail": "Account created. Please sign in."}, status=201)


class CredentialsSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150)
    password = serializers.CharField(
        max_length=256, trim_whitespace=False, write_only=True
    )


@method_decorator(csrf_protect, name="dispatch")
class LoginView(PublicView):
    permission_classes = (AllowAny,)

    def post(self, request):
        serializer = CredentialsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = authenticate(request, **serializer.validated_data)
        if (
            not user
            or user.is_staff
            or user.is_superuser
            or not getattr(getattr(user, "profile", None), "is_annotator", False)
        ):
            return Response({"detail": "Invalid annotator credentials."}, status=403)
        login(request, user)
        return Response({**identity(user), "csrfToken": get_token(request)})


class MeView(PublicView):
    def get(self, request):
        return Response(identity(request.user))


class LogoutView(PublicView):
    def post(self, request):
        logout(request)
        return Response({"detail": "Signed out."})


def eligible_samples(user):
    return assigned_review_samples(user).select_related(
        "dataset",
        "rep_assessment",
        "dataset_video__participant",
        "dataset_video__view_angle",
    )


def sample_fps(sample):
    first, second = sample.first_pose or {}, sample.next_pose or {}
    fps = first.get("native_fps")
    if isinstance(fps, (int, float)) and math.isfinite(fps) and fps > 0:
        return float(fps)
    frames = (second.get("frame_index") or 0) - (first.get("frame_index") or 0)
    elapsed = (second.get("timestamp_ms") or 0) - (first.get("timestamp_ms") or 0)
    return frames * 1000 / elapsed if frames > 0 and elapsed > 0 else 0.0


def sample_data(sample, user, fps=None):
    records = getattr(sample, "session_annotations", None)
    if records is None:
        record = latest_annotation(sample, user)
    else:
        record = records[0] if records else None
    annotation = record.annotation if record else None
    rep, video = sample.rep_assessment, sample.dataset_video
    return {
        "id": sample.pk,
        "dataset": sample.dataset_id,
        "view_angle_name": sample_angle(sample),
        "dataset_video": {
            "id": video.pk,
            "video_url": f"/api/annotator/videos/{video.pk}/",
            "participant_code": video.participant.participant_code,
            "view_angle_name": video.view_angle.angle_variant,
        } if video else None,
        "video_fps": fps,
        "knee_annotation": annotation,
        "target_label": knee_target(annotation) if annotation else None,
        "rep_assessment": {
            "id": rep.pk,
            "rep_number": rep.rep_number,
            "start_frame": rep.start_frame,
            "end_frame": rep.end_frame,
        },
    }


class DatasetListView(PublicView):
    def get(self, request):
        ids = eligible_samples(request.user).values("dataset_id")
        return Response(
            [
                {"id": dataset.pk, "name": dataset.name}
                for dataset in Dataset.objects.filter(pk__in=ids).order_by("pk")
            ]
        )


class SessionView(PublicView):
    def get(self, request, dataset_id):
        samples = list(
            eligible_samples(request.user)
            .filter(dataset_id=dataset_id)
            .annotate(
                first_pose=F("rep_assessment__landmark_series__0"),
                next_pose=F("rep_assessment__landmark_series__1"),
            )
            .defer("rep_assessment__landmark_series")
            .prefetch_related(Prefetch(
                "knee_annotation_records",
                queryset=KneeAnnotation.objects.filter(annotator=request.user).order_by("-created_at", "-id"),
                to_attr="session_annotations",
            ))
            .order_by("dataset_video_id", "rep_assessment__rep_number", "id")
        )
        if not samples:
            raise Http404
        rows = [
            sample_data(sample, request.user, sample_fps(sample))
            for sample in samples
        ]
        return Response(
            {
                "dataset": {
                    "id": dataset_id,
                    "name": samples[0].dataset.name,
                    "video_url": f"/api/annotator/datasets/{dataset_id}/video/" if samples[0].dataset.video_file else None,
                    "sample_count": len(rows),
                    "labelled_sample_count": sum(
                        row["knee_annotation"] is not None for row in rows
                    ),
                },
                "fps": 0,
                "samples": rows,
            }
        )


class PublicKneeAnnotationField(KneeAnnotationField):
    def to_internal_value(self, value):
        try:
            return super().to_internal_value(value)
        except (TypeError, KeyError) as exc:
            raise serializers.ValidationError(
                "Invalid knee annotation values."
            ) from exc


class RatingSerializer(serializers.Serializer):
    knee_annotation = PublicKneeAnnotationField(allow_null=True)

    def validate_knee_annotation(self, value):
        if value is not None and any(
            value[side]["grade"] is None for side in ("left", "right")
        ):
            raise serializers.ValidationError("Assess both knees before saving.")
        if value is not None and len(value["notes"]) > 4000:
            raise serializers.ValidationError("Notes must be at most 4000 characters.")
        return value


class RatingView(PublicView):
    def patch(self, request, sample_id):
        serializer = RatingSerializer(data=request.data)
        if not isinstance(request.data, dict) or set(request.data) != {
            "knee_annotation"
        }:
            raise serializers.ValidationError("Only knee_annotation may be changed.")
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            sample = get_object_or_404(
                assigned_samples(request.user).select_for_update(of=("self",)),
                pk=sample_id,
            )
            require_frontal_annotation(sample)
            if not review_samples().filter(pk=sample.pk).exists():
                raise Http404
            # Append a tombstone when clearing; preserve every other rater and history.
            KneeAnnotation.objects.create(
                sample=sample,
                annotator=request.user,
                annotation=serializer.validated_data["knee_annotation"],
            )
        return Response(sample_data(sample, request.user))


class VideoView(PublicView):
    def get(self, request, video_id):
        sample = (
            eligible_samples(request.user).filter(dataset_video_id=video_id).first()
        )
        if sample is None:
            raise Http404
        file = sample.dataset_video.video_file
        suffix = file.name.rsplit(".", 1)[-1].lower() if "." in file.name else "bin"
        return protected_file_response(request, file, filename=f"review-video.{suffix}")


class LegacyVideoView(PublicView):
    def get(self, request, dataset_id):
        sample = eligible_samples(request.user).filter(dataset_id=dataset_id, dataset_video__isnull=True).first()
        if sample is None or not sample.dataset.video_file:
            raise Http404
        return protected_file_response(request, sample.dataset.video_file, filename="review-video.mp4")
