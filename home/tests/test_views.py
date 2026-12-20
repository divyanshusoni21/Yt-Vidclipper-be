"""API viewset tests for clip requests, downloads, speed edits, cancellation, and cleanup."""

import datetime
import shutil
import tempfile
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from home.models import (
    CLIP_RESOLUTION,
    CLIP_STATUS_CHOICES,
    Clip,
    ClipRequest,
    SpeedEditRequest,
    User,
    VideoDetail,
)
from home.views import DownloadClipViewSet

TEST_THROTTLE_CACHE = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "test-views-throttle",
    }
}


@override_settings(CACHES=TEST_THROTTLE_CACHE)
class ClipRequestViewSetTest(APITestCase):
    """Tests for ClipRequestViewSet endpoints (create, task_status, send_clip_to_email)."""

    def setUp(self):
        cache.clear()
        self.clipRequest = ClipRequest.objects.create(
            youtube_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            start_time=datetime.time(0, 0, 10),
            end_time=datetime.time(0, 0, 25),
            processing_log={"steps": [{"step": "init"}]},
            error_message="sample error",
            proxy="http://proxy.example.com:8080",
            rq_job_id="job-111",
        )

    def test_list_and_detail_crud_methods_are_disabled(self):
        # Only POST create + status/email actions are exposed; GET list and detail CRUD must be blocked.
        listUrl = reverse("clip-request-list")
        self.assertEqual(self.client.get(listUrl).status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

        detailUrl = f"{listUrl}{self.clipRequest.id}/"
        self.assertEqual(self.client.get(detailUrl).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.delete(detailUrl).status_code, status.HTTP_404_NOT_FOUND)

    @patch("home.services.ClipProcessingService._check_ffmpeg")
    @patch("home.views.process_clip_task.delay")
    def test_create_clip_request_success_dispatches_celery_task(self, mockDelay, mockCheckFfmpeg):
        # Creating a valid clip request saves the row, dispatches Celery task, and stores rq_job_id
        mockDelay.return_value = SimpleNamespace(id="celery-task-123")
        url = reverse("clip-request-list")
        payload = {
            "youtube_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "start_time": "00:00:05",
            "end_time": "00:00:20",
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["rq_job_id"], "celery-task-123")
        mockDelay.assert_called_once_with(response.data["id"])

    @patch("home.services.ClipProcessingService._check_ffmpeg")
    @patch("home.views.process_clip_task.delay")
    def test_create_clip_request_marks_failed_when_celery_dispatch_errors(self, mockDelay, mockCheckFfmpeg):
        # If Celery broker is unreachable during create, the saved ClipRequest is marked FAILED
        mockDelay.side_effect = RuntimeError("Broker connection refused")
        url = reverse("clip-request-list")
        payload = {
            "youtube_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "start_time": "00:00:05",
            "end_time": "00:00:20",
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        latestRequest = ClipRequest.objects.exclude(id=self.clipRequest.id).first()
        self.assertEqual(latestRequest.status, CLIP_STATUS_CHOICES.FAILED)
        self.assertIn("Broker connection refused", latestRequest.error_message)

    def test_task_status_requires_valid_clip_request_id(self):
        # Missing or non-existent clip_request_id returns 400; valid ID returns status without internal fields
        url = reverse("clip-request-task-status")

        missingParamRes = self.client.get(url)
        self.assertEqual(missingParamRes.status_code, status.HTTP_400_BAD_REQUEST)

        notFoundRes = self.client.get(url, {"clip_request_id": str(uuid.uuid4())})
        self.assertEqual(notFoundRes.status_code, status.HTTP_400_BAD_REQUEST)

        validRes = self.client.get(url, {"clip_request_id": str(self.clipRequest.id)})
        self.assertEqual(validRes.status_code, status.HTTP_200_OK)
        for excludedKey in ("processing_log", "rq_job_id", "proxy"):
            self.assertNotIn(excludedKey, validRes.data)

    @patch("home.serializers.frontendDomain", "https://clips.example.com")
    def test_task_status_returns_shareable_url_for_each_clip(self):
        # task_status should include a frontend shareable_url for every clip on the request
        clipObj = Clip.objects.create(
            clip_request=self.clipRequest,
            clip="clips/test/720p.mp4",
            resolution=CLIP_RESOLUTION.RES_720P,
            size=1.5,
            duration=15,
        )
        url = reverse("clip-request-task-status")
        response = self.client.get(url, {"clip_request_id": str(self.clipRequest.id)})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["clips"]), 1)
        self.assertEqual(
            response.data["clips"][0]["shareable_url"],
            f"https://clips.example.com/clip/{clipObj.id}",
        )

    @patch("home.views.sendMail")
    def test_send_clip_to_email_validates_state_and_does_not_create_user(self, mockSendMail):
        url = reverse("clip-request-send-clip-to-email")

        # Missing email parameter returns 400
        noEmailRes = self.client.get(url, {"clip_request_id": str(self.clipRequest.id)})
        self.assertEqual(noEmailRes.status_code, status.HTTP_400_BAD_REQUEST)

        # Cannot send email while clip request is still PENDING
        pendingRes = self.client.get(
            url,
            {"email": "newuser@example.com", "clip_request_id": str(self.clipRequest.id)},
        )
        self.assertEqual(pendingRes.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("PENDING", pendingRes.data["error"])

        # Mark request COMPLETED and verify invalid email format is rejected
        self.clipRequest.status = CLIP_STATUS_CHOICES.COMPLETED
        self.clipRequest.save(update_fields=["status"])

        invalidEmailRes = self.client.get(
            url,
            {"email": "not-an-email", "clip_request_id": str(self.clipRequest.id)},
        )
        self.assertEqual(invalidEmailRes.status_code, status.HTTP_400_BAD_REQUEST)

        # Valid email dispatches sendMail without creating a User record or mutating clipRequest.user
        successRes = self.client.get(
            url,
            {"email": "newuser@example.com", "clip_request_id": str(self.clipRequest.id)},
        )
        self.assertEqual(successRes.status_code, status.HTTP_200_OK)
        self.clipRequest.refresh_from_db()
        self.assertIsNone(self.clipRequest.user)
        self.assertEqual(User.objects.count(), 0)
        mockSendMail.assert_called_once()


class ClipViewSetTest(APITestCase):
    """Tests for ClipViewSet single-clip lookup used by the shareable player page."""

    def setUp(self):
        self.tempMediaDir = tempfile.mkdtemp()
        self.overrideMedia = override_settings(MEDIA_ROOT=self.tempMediaDir)
        self.overrideMedia.enable()

        self.clipRequest = ClipRequest.objects.create(
            youtube_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            start_time=datetime.time(0, 0, 10),
            end_time=datetime.time(0, 0, 20),
        )

    def tearDown(self):
        self.overrideMedia.disable()
        shutil.rmtree(self.tempMediaDir, ignore_errors=True)

    @patch("home.serializers.frontendDomain", "https://clips.example.com")
    def test_retrieve_clip_returns_playback_data_when_file_exists(self):
        clipFile = SimpleUploadedFile("720p.mp4", b"fake-mp4-content", content_type="video/mp4")
        clipObj = Clip.objects.create(
            clip_request=self.clipRequest,
            clip=clipFile,
            resolution=CLIP_RESOLUTION.RES_720P,
            size=1.2,
            duration=10,
        )
        url = reverse("clip-detail", kwargs={"pk": str(clipObj.id)})
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["id"], str(clipObj.id))
        self.assertEqual(response.data["resolution"], CLIP_RESOLUTION.RES_720P)
        self.assertEqual(
            response.data["shareable_url"],
            f"https://clips.example.com/clip/{clipObj.id}",
        )
        self.assertIn("/media/", response.data["clip"])

    def test_retrieve_clip_handles_invalid_missing_and_expired_clips(self):
        # Malformed UUID returns 400
        invalidUrl = reverse("clip-detail", kwargs={"pk": "not-a-uuid"})
        self.assertEqual(self.client.get(invalidUrl).status_code, status.HTTP_400_BAD_REQUEST)

        # Unknown UUID returns 404
        notFoundUrl = reverse("clip-detail", kwargs={"pk": str(uuid.uuid4())})
        self.assertEqual(self.client.get(notFoundUrl).status_code, status.HTTP_404_NOT_FOUND)

        # Clip row whose file was removed from disk returns 404
        expiredClip = Clip.objects.create(
            clip_request=self.clipRequest,
            clip="clips/missing/720p.mp4",
            resolution=CLIP_RESOLUTION.RES_720P,
        )
        expiredUrl = reverse("clip-detail", kwargs={"pk": str(expiredClip.id)})
        self.assertEqual(self.client.get(expiredUrl).status_code, status.HTTP_404_NOT_FOUND)


class DownloadClipViewSetTest(APITestCase):
    """Tests for DownloadClipViewSet file streaming, validation, and filename sanitization."""

    def setUp(self):
        self.tempMediaDir = tempfile.mkdtemp()
        self.overrideMedia = override_settings(MEDIA_ROOT=self.tempMediaDir)
        self.overrideMedia.enable()

        self.videoDetail = VideoDetail.objects.create(
            video_id="dQw4w9WgXcQ",
            video_title='My:Awesome*Video?"Title"<>|',
        )
        self.clipRequest = ClipRequest.objects.create(
            youtube_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            start_time=datetime.time(0, 0, 10),
            end_time=datetime.time(0, 0, 20),
            video_info=self.videoDetail,
        )

    def tearDown(self):
        self.overrideMedia.disable()
        shutil.rmtree(self.tempMediaDir, ignore_errors=True)

    def _close_streaming_response(self, response):
        # Calling response.close() on a streaming FileResponse fires Django's
        # request_finished signal outside ClientHandler, which triggers
        # close_old_connections() and closes TestCase's atomic DB connection.
        fileHandle = getattr(response, "file_to_stream", None)
        if fileHandle and not fileHandle.closed:
            fileHandle.close()

    @override_settings(USE_NGINX_ACCEL_REDIRECT=False)
    def test_download_clip_success_and_headers(self):
        # Local dev fallback streams valid clip file as video/mp4 attachment with security headers
        clipFile = SimpleUploadedFile("720p.mp4", b"fake-mp4-binary-content", content_type="video/mp4")
        clipObj = Clip.objects.create(
            clip_request=self.clipRequest,
            clip=clipFile,
            resolution=CLIP_RESOLUTION.RES_720P,
        )
        url = reverse("download-clip-detail", kwargs={"pk": str(clipObj.id)})
        response = self.client.get(url, {"file_type": "clip"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response["Content-Type"], "video/mp4")
        self.assertIn("attachment;", response["Content-Disposition"])
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")
        self._close_streaming_response(response)

    @override_settings(USE_NGINX_ACCEL_REDIRECT=True, NGINX_ACCEL_REDIRECT_PREFIX="/internal_media")
    def test_download_clip_uses_nginx_x_accel_redirect_when_enabled(self):
        # Production mode returns empty response with X-Accel-Redirect so Nginx streams bytes from disk
        clipFile = SimpleUploadedFile("720p.mp4", b"fake-mp4-binary-content", content_type="video/mp4")
        clipObj = Clip.objects.create(
            clip_request=self.clipRequest,
            clip=clipFile,
            resolution=CLIP_RESOLUTION.RES_720P,
        )
        url = reverse("download-clip-detail", kwargs={"pk": str(clipObj.id)})
        response = self.client.get(url, {"file_type": "clip"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.content, b"")
        self.assertEqual(response["Content-Type"], "video/mp4")
        self.assertEqual(response["X-Accel-Redirect"], f"/internal_media/{clipObj.clip.name}")
        self.assertIn("attachment;", response["Content-Disposition"])
        # CommonMiddleware sets Content-Length to 0 for the empty internal redirect body (not the file size)
        self.assertEqual(response["Content-Length"], "0")
        self.assertEqual(response["Access-Control-Expose-Headers"], "Content-Disposition")

    @override_settings(USE_NGINX_ACCEL_REDIRECT=False)
    def test_download_speed_edit_success(self):
        # Valid speed_edit output video should be served when file_type=speed_edit
        outputVideo = SimpleUploadedFile("speed_1_5x.mp4", b"speed-edited-bytes", content_type="video/mp4")
        speedEditObj = SpeedEditRequest.objects.create(
            speed_factor=1.5,
            output_video=outputVideo,
        )
        url = reverse("download-clip-detail", kwargs={"pk": str(speedEditObj.id)})
        response = self.client.get(url, {"file_type": "speed_edit"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("speed_edit_1.5x.mp4", response["Content-Disposition"])
        self._close_streaming_response(response)

    def test_download_errors_on_invalid_type_missing_record_or_empty_file(self):
        # Invalid file_type returns 400
        invalidTypeUrl = reverse("download-clip-detail", kwargs={"pk": str(uuid.uuid4())})
        invalidRes = self.client.get(invalidTypeUrl, {"file_type": "invalid"})
        self.assertEqual(invalidRes.status_code, status.HTTP_400_BAD_REQUEST)

        # Malformed UUID returns 400
        malformedUuidUrl = reverse("download-clip-detail", kwargs={"pk": "not-a-uuid"})
        self.assertEqual(self.client.get(malformedUuidUrl).status_code, status.HTTP_400_BAD_REQUEST)

        # Non-existent clip ID returns 404
        notFoundRes = self.client.get(invalidTypeUrl, {"file_type": "clip"})
        self.assertEqual(notFoundRes.status_code, status.HTTP_404_NOT_FOUND)

        # Empty (0-byte) file on disk is rejected with 404 without exposing internal paths
        emptyClipFile = SimpleUploadedFile("empty.mp4", b"", content_type="video/mp4")
        emptyClip = Clip.objects.create(
            clip_request=self.clipRequest,
            clip=emptyClipFile,
            resolution=CLIP_RESOLUTION.RES_720P,
        )
        emptyUrl = reverse("download-clip-detail", kwargs={"pk": str(emptyClip.id)})
        emptyRes = self.client.get(emptyUrl, {"file_type": "clip"})
        self.assertEqual(emptyRes.status_code, status.HTTP_404_NOT_FOUND)
        self.assertNotIn(self.tempMediaDir, str(emptyRes.data))

    def test_generate_download_filename_sanitizes_and_truncates_long_titles(self):
        # Ensure special characters are replaced with '_' and titles > 50 chars are truncated
        viewSet = DownloadClipViewSet()
        self.videoDetail.video_title = "A" * 60 + ":*?"
        self.videoDetail.save()
        clipObj = Clip(clip_request=self.clipRequest, resolution="480p")

        fileName = viewSet._generate_download_filename(clipObj, fileType="clip")
        self.assertEqual(fileName, f"{'A' * 50}_480p.mp4")


@override_settings(CACHES=TEST_THROTTLE_CACHE)
class SpeedEditViewSetTest(APITestCase):
    """Tests for SpeedEditViewSet create and status endpoints."""

    def setUp(self):
        cache.clear()
        self.tempMediaDir = tempfile.mkdtemp()
        self.overrideMedia = override_settings(MEDIA_ROOT=self.tempMediaDir)
        self.overrideMedia.enable()

        self.clipRequest = ClipRequest.objects.create(
            youtube_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            start_time=datetime.time(0, 0, 10),
            end_time=datetime.time(0, 0, 20),
        )
        self.clipObj = Clip.objects.create(
            clip_request=self.clipRequest,
            clip=SimpleUploadedFile("clip.mp4", b"clip-bytes", content_type="video/mp4"),
            resolution=CLIP_RESOLUTION.RES_720P,
            size=1.0,
        )

    def tearDown(self):
        self.overrideMedia.disable()
        shutil.rmtree(self.tempMediaDir, ignore_errors=True)

    @patch("home.views.process_speed_edit_task.delay")
    def test_create_speed_edit_request_success(self, mockDelay):
        # Creating a speed edit request dispatches process_speed_edit_task and stores rq_job_id
        mockDelay.return_value = SimpleNamespace(id="speed-job-999")
        url = reverse("speed-edit-list")
        payload = {
            "source_clip": str(self.clipObj.id),
            "speed_factor": 1.5,
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["rq_job_id"], "speed-job-999")
        mockDelay.assert_called_once_with(response.data["id"])

    def test_list_and_detail_crud_methods_are_disabled(self):
        # SpeedEditViewSet exposes only POST create + GET status; list and detail CRUD must be blocked.
        listUrl = reverse("speed-edit-list")
        self.assertEqual(self.client.get(listUrl).status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

        speedEdit = SpeedEditRequest.objects.create(source_clip=self.clipObj, speed_factor=1.5)
        detailUrl = f"{listUrl}{speedEdit.id}/"
        self.assertEqual(self.client.get(detailUrl).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.delete(detailUrl).status_code, status.HTTP_404_NOT_FOUND)

    def test_status_action_returns_speed_edit_details_or_400(self):
        speedEdit = SpeedEditRequest.objects.create(
            source_clip=self.clipObj,
            speed_factor=1.5,
        )
        url = reverse("speed-edit-status")

        # Missing request_id returns 400
        missingRes = self.client.get(url)
        self.assertEqual(missingRes.status_code, status.HTTP_400_BAD_REQUEST)

        # Valid request_id returns 200
        validRes = self.client.get(url, {"request_id": str(speedEdit.id)})
        self.assertEqual(validRes.status_code, status.HTTP_200_OK)
        self.assertEqual(validRes.data["id"], str(speedEdit.id))


class CancelRequestViewSetTest(APITestCase):
    """Tests for CancelRequestViewSet."""

    def setUp(self):
        self.clipRequest = ClipRequest.objects.create(
            youtube_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            start_time=datetime.time(0, 0, 10),
            end_time=datetime.time(0, 0, 20),
            status=CLIP_STATUS_CHOICES.PROCESSING,
            rq_job_id="active-job-id",
        )

    @patch("home.views.cleanup_cancelled_dir_task.apply_async")
    @patch("home.views.celery_app.control.revoke")
    @patch("home.views.celery_app.AsyncResult")
    def test_cancel_running_request_terminates_worker_and_schedules_dir_cleanup(
        self, mockAsyncResult, mockRevoke, mockCleanupAsync
    ):
        # When task state is STARTED, revoke must use terminate=True and schedule delayed folder cleanup
        mockAsyncResult.return_value = SimpleNamespace(state="STARTED")
        url = reverse("cancel-request")
        response = self.client.post(
            url,
            {"request_type": "clip_request", "request_id": str(self.clipRequest.id)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.clipRequest.refresh_from_db()
        self.assertEqual(self.clipRequest.status, CLIP_STATUS_CHOICES.CANCELLED)
        mockRevoke.assert_called_once_with("active-job-id", terminate=True, signal="SIGTERM")
        mockCleanupAsync.assert_called_once_with(
            args=[str(self.clipRequest.id), "clip_request"],
            countdown=30,
        )

    @patch("home.views.cleanup_cancelled_dir_task.apply_async")
    @patch("home.views.celery_app.control.revoke")
    @patch("home.views.celery_app.AsyncResult")
    def test_cancel_queued_request_revokes_without_terminate(
        self, mockAsyncResult, mockRevoke, mockCleanupAsync
    ):
        # When task state is PENDING, revoke drops it from queue without terminating worker or scheduling cleanup
        mockAsyncResult.return_value = SimpleNamespace(state="PENDING")
        url = reverse("cancel-request")
        response = self.client.post(
            url,
            {"request_type": "clip_request", "request_id": str(self.clipRequest.id)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mockRevoke.assert_called_once_with("active-job-id")
        mockCleanupAsync.assert_not_called()

    def test_cancel_completed_request_returns_400(self):
        # Already completed requests cannot be cancelled
        self.clipRequest.status = CLIP_STATUS_CHOICES.COMPLETED
        self.clipRequest.save(update_fields=["status"])
        url = reverse("cancel-request")
        response = self.client.post(
            url,
            {"request_type": "clip_request", "request_id": str(self.clipRequest.id)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


@override_settings(CACHES=TEST_THROTTLE_CACHE, ENABLE_RATE_LIMIT=True)
class MediaProcessThrottlingTest(APITestCase):
    """Tests for per-endpoint burst and hourly throttling on clip and speed-edit creation."""

    def setUp(self):
        cache.clear()
        self.tempMediaDir = tempfile.mkdtemp()
        self.overrideMedia = override_settings(MEDIA_ROOT=self.tempMediaDir)
        self.overrideMedia.enable()

        self.clipRequest = ClipRequest.objects.create(
            youtube_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            start_time=datetime.time(0, 0, 10),
            end_time=datetime.time(0, 0, 20),
        )
        self.clipObj = Clip.objects.create(
            clip_request=self.clipRequest,
            clip=SimpleUploadedFile("clip.mp4", b"clip-bytes", content_type="video/mp4"),
            resolution=CLIP_RESOLUTION.RES_720P,
            size=1.0,
        )
        self.clipPayload = {
            "youtube_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "start_time": "00:00:05",
            "end_time": "00:00:20",
        }
        self.speedPayload = {
            "source_clip": str(self.clipObj.id),
            "speed_factor": 1.5,
        }

    def tearDown(self):
        cache.clear()
        self.overrideMedia.disable()
        shutil.rmtree(self.tempMediaDir, ignore_errors=True)

    @patch("home.services.ClipProcessingService._check_ffmpeg")
    @patch("home.views.process_speed_edit_task.delay")
    @patch("home.views.process_clip_task.delay")
    def test_clip_burst_limit_blocks_third_request_without_affecting_speed_edit_or_polling(
        self, mockClipDelay, mockSpeedDelay, mockCheckFfmpeg
    ):
        # Clip creation allows 2/min; 3rd returns 429 while polling and speed-edit remain unaffected
        mockClipDelay.return_value = SimpleNamespace(id="clip-job")
        mockSpeedDelay.return_value = SimpleNamespace(id="speed-job")

        clipUrl = reverse("clip-request-list")
        speedUrl = reverse("speed-edit-list")

        for _ in range(2):
            self.assertEqual(
                self.client.post(clipUrl, self.clipPayload, format="json").status_code,
                status.HTTP_201_CREATED,
            )

        blockedClipRes = self.client.post(clipUrl, self.clipPayload, format="json")
        self.assertEqual(blockedClipRes.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertIn("Retry-After", blockedClipRes.headers)

        # Speed edit has its own bucket so it must still succeed
        self.assertEqual(
            self.client.post(speedUrl, self.speedPayload, format="json").status_code,
            status.HTTP_201_CREATED,
        )

        # Clip status polling must remain accessible even after clip create is throttled
        clipStatusRes = self.client.get(
            reverse("clip-request-task-status"),
            {"clip_request_id": str(self.clipRequest.id)},
        )
        self.assertEqual(clipStatusRes.status_code, status.HTTP_200_OK)

    @patch("home.services.ClipProcessingService._check_ffmpeg")
    @patch("home.views.process_clip_task.delay")
    @patch("home.views.process_speed_edit_task.delay")
    def test_speed_edit_burst_limit_blocks_third_request_without_affecting_clip_or_polling(
        self, mockSpeedDelay, mockClipDelay, mockCheckFfmpeg
    ):
        # Speed edit creation allows 2/min; 3rd returns 429 while polling and clip creation stay open
        mockSpeedDelay.return_value = SimpleNamespace(id="speed-job")
        mockClipDelay.return_value = SimpleNamespace(id="clip-job")

        speedUrl = reverse("speed-edit-list")
        clipUrl = reverse("clip-request-list")

        for _ in range(2):
            self.assertEqual(
                self.client.post(speedUrl, self.speedPayload, format="json").status_code,
                status.HTTP_201_CREATED,
            )

        blockedSpeedRes = self.client.post(speedUrl, self.speedPayload, format="json")
        self.assertEqual(blockedSpeedRes.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertIn("Retry-After", blockedSpeedRes.headers)

        # Clip creation has its own bucket so it must still succeed
        self.assertEqual(
            self.client.post(clipUrl, self.clipPayload, format="json").status_code,
            status.HTTP_201_CREATED,
        )

        speedEdit = SpeedEditRequest.objects.create(source_clip=self.clipObj, speed_factor=1.5)
        speedStatusRes = self.client.get(
            reverse("speed-edit-status"),
            {"request_id": str(speedEdit.id)},
        )
        self.assertEqual(speedStatusRes.status_code, status.HTTP_200_OK)

    @patch("home.services.ClipProcessingService._check_ffmpeg")
    @patch("home.views.process_clip_task.delay")
    def test_clip_hourly_limit_blocks_eleventh_request_across_minutes(self, mockClipDelay, mockCheckFfmpeg):
        # Simulate 5 bursts of 2 clip requests spaced 70s apart (10 total); 11th must hit 10/hour cap
        mockClipDelay.return_value = SimpleNamespace(id="clip-job")
        clipUrl = reverse("clip-request-list")
        fakeClock = {"now": 1_000_000.0}

        def current_time():
            return fakeClock["now"]

        with (
            patch("home.throttles.ClipBurstThrottle.timer", side_effect=current_time),
            patch("home.throttles.ClipHourlyThrottle.timer", side_effect=current_time),
        ):
            for _ in range(5):
                for _ in range(2):
                    res = self.client.post(clipUrl, self.clipPayload, format="json")
                    self.assertEqual(res.status_code, status.HTTP_201_CREATED)
                # Advance >60s after each batch so the 2/min burst resets and the 11th hits 10/hour
                fakeClock["now"] += 70.0

            blockedRes = self.client.post(clipUrl, self.clipPayload, format="json")
            self.assertEqual(blockedRes.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    @patch("home.views.process_speed_edit_task.delay")
    def test_speed_edit_hourly_limit_blocks_eleventh_request_across_minutes(self, mockSpeedDelay):
        # Simulate 5 bursts of 2 speed-edit requests spaced 70s apart (10 total); 11th must hit 10/hour cap
        mockSpeedDelay.return_value = SimpleNamespace(id="speed-job")
        speedUrl = reverse("speed-edit-list")
        fakeClock = {"now": 2_000_000.0}

        def current_time():
            return fakeClock["now"]

        with (
            patch("home.throttles.SpeedEditBurstThrottle.timer", side_effect=current_time),
            patch("home.throttles.SpeedEditHourlyThrottle.timer", side_effect=current_time),
        ):
            for _ in range(5):
                for _ in range(2):
                    res = self.client.post(speedUrl, self.speedPayload, format="json")
                    self.assertEqual(res.status_code, status.HTTP_201_CREATED)
                # Advance >60s after each batch so the 2/min burst resets and the 11th hits 10/hour
                fakeClock["now"] += 70.0

            blockedRes = self.client.post(speedUrl, self.speedPayload, format="json")
            self.assertEqual(blockedRes.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    @patch("home.services.ClipProcessingService._check_ffmpeg")
    @patch("home.views.process_clip_task.delay")
    def test_num_proxies_reads_trusted_client_ip_from_forwarded_header(
        self, mockClipDelay, mockCheckFfmpeg
    ):
        # With NUM_PROXIES=1, DRF reads the rightmost X-Forwarded-For IP added by Nginx, ignoring spoofed prefixes
        mockClipDelay.return_value = SimpleNamespace(id="clip-job")
        clipUrl = reverse("clip-request-list")
        proxyRestSettings = {**settings.REST_FRAMEWORK, "NUM_PROXIES": 1}

        with override_settings(REST_FRAMEWORK=proxyRestSettings):
            for spoofedIp in ("1.1.1.1", "2.2.2.2"):
                res = self.client.post(
                    clipUrl,
                    self.clipPayload,
                    format="json",
                    HTTP_X_FORWARDED_FOR=f"{spoofedIp}, 203.0.113.10",
                )
                self.assertEqual(res.status_code, status.HTTP_201_CREATED)

            # 3rd request from same real client IP (203.0.113.10) is blocked despite new spoofed prefix
            blockedRes = self.client.post(
                clipUrl,
                self.clipPayload,
                format="json",
                HTTP_X_FORWARDED_FOR="3.3.3.3, 203.0.113.10",
            )
            self.assertEqual(blockedRes.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

            # Different real client IP gets its own fresh bucket
            otherIpRes = self.client.post(
                clipUrl,
                self.clipPayload,
                format="json",
                HTTP_X_FORWARDED_FOR="203.0.113.99",
            )
            self.assertEqual(otherIpRes.status_code, status.HTTP_201_CREATED)

    @override_settings(ENABLE_RATE_LIMIT=False)
    @patch("home.services.ClipProcessingService._check_ffmpeg")
    @patch("home.views.process_clip_task.delay")
    def test_rate_limit_can_be_disabled_via_setting(self, mockClipDelay, mockCheckFfmpeg):
        # When ENABLE_RATE_LIMIT is False (e.g. local dev), requests beyond 2/min are not throttled
        mockClipDelay.return_value = SimpleNamespace(id="clip-job")
        clipUrl = reverse("clip-request-list")

        for _ in range(4):
            res = self.client.post(clipUrl, self.clipPayload, format="json")
            self.assertEqual(res.status_code, status.HTTP_201_CREATED)

    @patch("home.views.sendMail")
    def test_email_burst_limit_blocks_fifth_request_without_affecting_polling(self, mockSendMail):
        # Email delivery allows 4/min; 5th returns 429 while status polling remains accessible
        self.clipRequest.status = CLIP_STATUS_CHOICES.COMPLETED
        self.clipRequest.save(update_fields=["status"])
        emailUrl = reverse("clip-request-send-clip-to-email")
        emailParams = {"email": "user@example.com", "clip_request_id": str(self.clipRequest.id)}

        for _ in range(4):
            self.assertEqual(
                self.client.get(emailUrl, emailParams).status_code,
                status.HTTP_200_OK,
            )

        blockedEmailRes = self.client.get(emailUrl, emailParams)
        self.assertEqual(blockedEmailRes.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertIn("Retry-After", blockedEmailRes.headers)

        statusRes = self.client.get(
            reverse("clip-request-task-status"),
            {"clip_request_id": str(self.clipRequest.id)},
        )
        self.assertEqual(statusRes.status_code, status.HTTP_200_OK)

    @patch("home.views.sendMail")
    def test_email_hourly_limit_blocks_sixteenth_request_across_minutes(self, mockSendMail):
        # Send 15 email requests spaced >60s apart in batches <=4; 16th must hit the 15/hour cap
        self.clipRequest.status = CLIP_STATUS_CHOICES.COMPLETED
        self.clipRequest.save(update_fields=["status"])
        emailUrl = reverse("clip-request-send-clip-to-email")
        emailParams = {"email": "user@example.com", "clip_request_id": str(self.clipRequest.id)}
        fakeClock = {"now": 3_000_000.0}

        def current_time():
            return fakeClock["now"]

        with (
            patch("home.throttles.EmailBurstThrottle.timer", side_effect=current_time),
            patch("home.throttles.EmailHourlyThrottle.timer", side_effect=current_time),
        ):
            for batchSize in (4, 4, 4, 3):
                for _ in range(batchSize):
                    res = self.client.get(emailUrl, emailParams)
                    self.assertEqual(res.status_code, status.HTTP_200_OK)
                # Advance >60s after each batch so the 4/min burst resets before hitting 15/hour
                fakeClock["now"] += 70.0

            blockedRes = self.client.get(emailUrl, emailParams)
            self.assertEqual(blockedRes.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    @override_settings(ENABLE_RATE_LIMIT=False)
    @patch("home.views.sendMail")
    def test_email_rate_limit_can_be_disabled_via_setting(self, mockSendMail):
        # When ENABLE_RATE_LIMIT is False, email requests beyond 4/min are not throttled
        self.clipRequest.status = CLIP_STATUS_CHOICES.COMPLETED
        self.clipRequest.save(update_fields=["status"])
        emailUrl = reverse("clip-request-send-clip-to-email")
        emailParams = {"email": "user@example.com", "clip_request_id": str(self.clipRequest.id)}

        for _ in range(5):
            res = self.client.get(emailUrl, emailParams)
            self.assertEqual(res.status_code, status.HTTP_200_OK)
