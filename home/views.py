import os
import traceback
import uuid
from urllib.parse import quote

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.http import FileResponse, HttpResponse
from django.utils.http import content_disposition_header
from rest_framework import generics, mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from utility.functions import format_validation_errors, runSerializer, sendMail
from yt_helper.celery import app as celery_app
from yt_helper.settings import logger

from .models import CLIP_STATUS_CHOICES, Clip, ClipRequest, SpeedEditRequest
from .serializers import (
    ClipRequestSerializer,
    ClipSerializer,
    SpeedEditRequestSerializer,
)
from .tasks import (
    cleanup_cancelled_dir_task,
    process_clip_task,
    process_speed_edit_task,
)
from .throttles import (
    ClipBurstThrottle,
    ClipHourlyThrottle,
    CreateActionThrottleMixin,
    EmailBurstThrottle,
    EmailHourlyThrottle,
    SpeedEditBurstThrottle,
    SpeedEditHourlyThrottle,
)
from .utils import update_obj_status


class ClipRequestViewSet(CreateActionThrottleMixin, mixins.CreateModelMixin, viewsets.GenericViewSet):
    """
    ViewSet for creating clip requests, polling task status, and emailing completed clips.

    """
    queryset = ClipRequest.objects.all()
    serializer_class = ClipRequestSerializer
    create_throttle_classes = [ClipBurstThrottle, ClipHourlyThrottle]

    def create(self, request, *args, **kwargs):
        """
        Create a new clip request using runSerializer with transaction management
        """
        try:
            logger.info(f"Creating new clip request with data: {request.data}")

            # Commit the row before the worker runs. Celery does not wait for this transaction.
            with transaction.atomic():
                clipRequest, serializer = runSerializer(
                    ClipRequestSerializer, 
                    request.data, 
                    request=request
                )
            
            try:
                # Dispatch background processing task via Celery
                celeryTask = process_clip_task.delay(str(clipRequest.id))

                # Save celery task ID in existing rq_job_id field without requiring database migrations
                clipRequest.rq_job_id = celeryTask.id
                clipRequest.save(update_fields=['rq_job_id'])

                responseData = ClipRequestSerializer(clipRequest, context={'request': request}).data

                return Response(responseData, status=status.HTTP_201_CREATED)

            except Exception as e:
                # Update status to failed with error message
                update_obj_status(clipRequest, status=CLIP_STATUS_CHOICES.FAILED, errorMessage=str(e))
                raise Exception(e)

        except Exception as e:
            logger.error(traceback.format_exc())
            
            return Response({
                'error': 'Failed to create clip request',
                'details': str(e)
            }, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['get'])
    def task_status(self, request, pk=None):
        """
        Get background task status for a clip request
        """
        try:
            clipRequestId = request.query_params.get('clip_request_id')
            if not clipRequestId:
                raise Exception('clip_request_id parameter is required')
            
            clipRequest = ClipRequest.objects.filter(id=clipRequestId).select_related('video_info').first()
            if not clipRequest:
                raise Exception(f"Clip request not found: {clipRequestId}")

            serializer = ClipRequestSerializer(clipRequest,context={'request': request, 'exclude_fields':["processing_log","rq_job_id","proxy","user","updated_at","is_active",]})
            return Response(serializer.data)
            
        except Exception as e:
            logger.error(traceback.format_exc())
            return Response({
                'error': 'Failed to get task status',
                'details': str(e)
            }, status=status.HTTP_400_BAD_REQUEST)

    @action(
        detail=False,
        methods=['get'],
        throttle_classes=(EmailBurstThrottle, EmailHourlyThrottle),
    )
    def send_clip_to_email(self,request):
        """
        Send email to the user with the clip request details
        """
        try:
            email = request.GET.get('email')
            if not email :
                raise Exception('User email is required')
            
            # Validate email syntax before queuing an outbound Brevo request.
            try:
                validate_email(email)
            except DjangoValidationError:
                return Response({'error': 'Invalid email address'}, status=status.HTTP_400_BAD_REQUEST)

            clipRequestId = request.GET.get('clip_request_id')
            if not clipRequestId:
                raise Exception('clip_request_id  is required')
            
            clipRequest = ClipRequest.objects.filter(id=clipRequestId).first()
            if not clipRequest:
                raise Exception(f"Clip request not found: {clipRequestId}")

            # Only send email when clip processing has successfully completed
            if clipRequest.status != CLIP_STATUS_CHOICES.COMPLETED:
                raise Exception(f"Cannot send email: clip request is in {clipRequest.status.upper()} state")
            
            # send email to the user with the clip request details without creating a User record
            clipRequestSerializedData = ClipRequestSerializer(clipRequest,context={'request': request}).data
            
            email_body = {
                "clip_request": clipRequestSerializedData,
                'type': 'get_clips'
            }
            
            sendMail(email_body, email, subject='Your clip request is ready')
            
            return Response({"success": "Email sent successfully"}, status=status.HTTP_200_OK)

        except Exception as e:
            logger.error(traceback.format_exc())
            return Response({
                'error': str(e)
            }, status=status.HTTP_400_BAD_REQUEST)


class DownloadClipViewSet(viewsets.ViewSet):
    """
    ViewSet for secure file download with proper headers.
    Offloads byte streaming to Nginx via X-Accel-Redirect in production, with a FileResponse fallback for local dev.
    """
    permission_classes = [AllowAny]

    def _generate_download_filename(self, clip,fileType:str="clip"):
        """
        Generate download filename based on clip request and clip resolution
        """
        if fileType == "clip":
            clipRequest = clip.clip_request
            video_title = 'clip'
            if clipRequest.video_info and clipRequest.video_info.video_title:
                # Sanitize video title for filename
                video_title = clipRequest.video_info.video_title
                # Remove invalid filename characters
                invalid_chars = '<>:"/\\|?*'
                for char in invalid_chars:
                    video_title = video_title.replace(char, '_')
                # Limit length
                if len(video_title) > 50:
                    video_title = video_title[:50]
            resolution = clip.resolution or '720p'

            fileName = f"{video_title}_{resolution}.mp4"

        elif fileType == "speed_edit":
            speedEditRequest = clip
            video_title = 'speed_edit'
            speed_factor = speedEditRequest.speed_factor
            fileName = f"{video_title}_{speed_factor}x.mp4"

        return fileName


    def retrieve(self, request, pk=None):
        """
        Validate clip/speed-edit file availability and serve it as an MP4 download.
        """
        try:
            logger.info(f"Download request for clip {pk}")
            fileType = request.query_params.get('file_type', 'clip').lower()

            if fileType not in ("clip", "speed_edit"):
                return Response(
                    {'error': f"Invalid file type: {fileType}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Validate UUID upfront so malformed IDs return 400 instead of a DB cast error.
            try:
                uuid.UUID(str(pk))
            except (ValueError, TypeError):
                return Response(
                    {'error': 'Invalid file ID'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            fileObj = None
            fileField = None
            if fileType == "clip":
                fileObj = Clip.objects.select_related('clip_request__video_info').filter(id=pk).first()
                if not fileObj:
                    return Response(
                        {'error': 'Clip not found'},
                        status=status.HTTP_404_NOT_FOUND,
                    )
                fileField = fileObj.clip
            elif fileType == "speed_edit":
                fileObj = SpeedEditRequest.objects.filter(id=pk).first()
                if not fileObj:
                    return Response(
                        {'error': 'Speed edit request not found'},
                        status=status.HTTP_404_NOT_FOUND,
                    )
                fileField = fileObj.output_video

            if not fileField or not fileField.name:
                return Response(
                    {'error': 'Requested file is not available'},
                    status=status.HTTP_404_NOT_FOUND,
                )

            fullFilePath = fileField.path
            realMediaRoot = os.path.realpath(settings.MEDIA_ROOT)
            realFilePath = os.path.realpath(fullFilePath)

            # Reject any file path resolving outside MEDIA_ROOT before handing it to Nginx or opening it.
            try:
                isInsideMedia = os.path.commonpath([realFilePath, realMediaRoot]) == realMediaRoot
            except ValueError:
                isInsideMedia = False

            if not isInsideMedia:
                logger.warning(f"Blocked download path outside MEDIA_ROOT for {pk}")
                return Response(
                    {'error': 'Requested file is not available'},
                    status=status.HTTP_404_NOT_FOUND,
                )

            # Validate file existence and non-empty size on disk without exposing internal paths to callers.
            if not os.path.exists(realFilePath):
                logger.warning(f"File not found on disk for {pk}: {realFilePath}")
                return Response(
                    {'error': 'This file has expired or is no longer available.'},
                    status=status.HTTP_404_NOT_FOUND,
                )

            fileSize = os.path.getsize(realFilePath)
            if fileSize == 0:
                logger.warning(f"Empty file found on disk for {pk}: {realFilePath}")
                return Response(
                    {'error': 'Requested file is empty or unavailable.'},
                    status=status.HTTP_404_NOT_FOUND,
                )

            filename = self._generate_download_filename(fileObj, fileType)

            if getattr(settings, "USE_NGINX_ACCEL_REDIRECT", False):
                # Return an empty response with X-Accel-Redirect so Nginx streams the MP4 from disk
                # (with Range support and Content-Length) instead of occupying a Gunicorn worker thread.
                relativeMediaPath = os.path.relpath(realFilePath, realMediaRoot).replace(os.sep, '/')
                accelPrefix = getattr(settings, "NGINX_ACCEL_REDIRECT_PREFIX", "/internal_media").rstrip("/")
                accelRedirectUrl = f"{accelPrefix}/{quote(relativeMediaPath, safe='/')}"

                response = HttpResponse(content_type='video/mp4')
                response['X-Accel-Redirect'] = accelRedirectUrl
                response['Content-Disposition'] = content_disposition_header(
                    as_attachment=True,
                    filename=filename,
                )
            else:
                # Local development fallback when running without an Nginx reverse proxy in front.
                # FileResponse takes ownership of the open handle and closes it after streaming completes.
                response = FileResponse(
                    open(realFilePath, 'rb'),  # noqa: SIM115
                    content_type='video/mp4',
                    as_attachment=True,
                    filename=filename,
                )
                response['Content-Length'] = fileSize

            # Shared cache and CORS headers for both Nginx offload and local fallback responses.
            response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
            response['Pragma'] = 'no-cache'
            response['Expires'] = '0'
            response['Access-Control-Allow-Origin'] = '*'
            response['Access-Control-Expose-Headers'] = 'Content-Disposition'

            logger.info(f"Successfully serving file {filename}, id: {pk}")
            return response

        except Exception as e:  # noqa: BLE001
            logger.error(f"Download failed for clip {pk}: {e!s}")
            logger.error(traceback.format_exc())
            return Response(
                {'error': 'Download failed'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
    

class ClipViewSet(viewsets.ViewSet):
    """
    Read-only ViewSet for fetching a single generated clip by ID.
    Used by the public shareable clip player page.
    """
    permission_classes = (AllowAny,)

    def retrieve(self, request, pk=None):
        """
        Return clip playback URL and metadata when the clip exists and its file is on disk.
        """
        # Validate UUID upfront so malformed IDs return 400 instead of a DB cast error.
        try:
            uuid.UUID(str(pk))
        except (ValueError, TypeError):
            return Response(
                {'error': 'Invalid clip ID'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        clipObj = Clip.objects.filter(id=pk, is_active=True).first()
        if not clipObj:
            return Response(
                {'error': 'Clip not found'},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Retention cleanup removes MP4 files on disk while DB rows remain, so verify file availability.
        try:
            fullFilePath = clipObj.clip.path if clipObj.clip else ''
            hasValidFile = (
                bool(fullFilePath)
                and os.path.exists(fullFilePath)
                and os.path.getsize(fullFilePath) > 0
            )
        except (OSError, ValueError) as exc:
            logger.error(f"Error inspecting clip file {pk}: {exc}")
            return Response(
                {'error': 'Failed to access clip file'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        if not hasValidFile:
            return Response(
                {'error': 'This clip has expired or is no longer available.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = ClipSerializer(
            clipObj,
            context={
                'request': request,
                'fields': ['id', 'clip', 'size', 'resolution', 'duration', 'shareable_url'],
            },
        )
        return Response(serializer.data, status=status.HTTP_200_OK)


class SpeedEditViewSet(CreateActionThrottleMixin, mixins.CreateModelMixin, viewsets.GenericViewSet):
    """
    ViewSet for speed editing service.
    Exposes  POST (create) and GET status lookup. 
    """
    queryset = SpeedEditRequest.objects.all()
    serializer_class = SpeedEditRequestSerializer
    permission_classes = [AllowAny] 
    create_throttle_classes = [SpeedEditBurstThrottle,SpeedEditHourlyThrottle]
    
    def create(self, request, *args, **kwargs):
        """
        Create a new speed edit request
        """
        try:
            logger.info(f"Creating speed edit request with data: {request.data}")
            
            # Commit the row before the worker runs. Celery does not wait for this transaction.
            with transaction.atomic():
                speedEditRequest, serializer = runSerializer(
                    SpeedEditRequestSerializer,
                    request.data,
                    request=request
                )
            try :
                # Dispatch background speed edit processing task via Celery
                celeryTask = process_speed_edit_task.delay(str(speedEditRequest.id))
                jobId = celeryTask.id
                speedEditRequest.rq_job_id = jobId
                speedEditRequest.save(update_fields=['rq_job_id'])
                
                responseData = SpeedEditRequestSerializer(speedEditRequest, context={'request': request}).data
                
                return Response(responseData, status=status.HTTP_201_CREATED)
            except Exception as e:
                # Update status to failed with error message
                update_obj_status(speedEditRequest, status=CLIP_STATUS_CHOICES.FAILED, errorMessage=str(e))
                raise Exception(e)

        except Exception as e:
            e = format_validation_errors(e,self.get_exception_handler_context())
            logger.error(traceback.format_exc())
            return Response({
                'error': str(e)
            }, status=status.HTTP_400_BAD_REQUEST)
    
    @action(detail=False, methods=['get'])
    def status(self, request):
        """Get status of a speed edit request"""
        try:
            requestId = request.query_params.get('request_id')
            if not requestId:
                raise Exception('request_id parameter is required')
            
            speedEditRequest = SpeedEditRequest.objects.filter(id=requestId).first()
            if not speedEditRequest:
                raise Exception(f"Speed edit request not found: {requestId}")

            serializer = SpeedEditRequestSerializer(speedEditRequest, context={'request': request})
            return Response(serializer.data)
            
        except Exception as e:
            logger.error(traceback.format_exc())
            return Response({
                'error': 'Failed to get status',
                'details': str(e)
            }, status=status.HTTP_400_BAD_REQUEST)


class CancelRequestViewSet(generics.GenericAPIView):
    """
    Unified cancel API for clip requests and speed edit requests.
    POST with body: { "request_type": "clip_request" | "speed_edit", "request_id": "<uuid>" }
    """

    def post(self, request):
        """
        Cancel a clip request or speed edit request
        """
        
        try:
            requestType = request.data.get('request_type')
            requestId = request.data.get('request_id')

            if not requestType or not requestId:
                raise Exception('request_type and request_id are required')
            if requestType not in ('clip_request', 'speed_edit'):
                raise Exception('Invalid request_type')
            requestObj = None

            if requestType == 'clip_request':
                requestObj = ClipRequest.objects.filter(id=requestId).first()

            elif requestType == 'speed_edit':
                requestObj = SpeedEditRequest.objects.filter(id=requestId).first()

            if not requestObj:
                raise Exception(f"{requestType} request not found: {requestId}")

            self.cancel_request(requestObj, requestType)

            return Response({'status': 'Request cancelled successfully', 'request_type': requestType}, status=status.HTTP_200_OK)
        except Exception as e:
            logger.error(traceback.format_exc())
            return Response({
                'error': str(e),
            }, status=status.HTTP_400_BAD_REQUEST)

    def cancel_request(self, requestObj, requestType):
        jobWasRunning = False

        with transaction.atomic():
            if not (requestObj.status == CLIP_STATUS_CHOICES.PENDING or requestObj.status == CLIP_STATUS_CHOICES.PROCESSING):
                raise Exception(f'Cannot cancel, {requestType} request is in {requestObj.status.upper()} state')

            jobId = requestObj.rq_job_id
            # Commit cancelled before revoke. acks_late can redeliver the task, and it must see this status.
            update_obj_status(requestObj, status=CLIP_STATUS_CHOICES.CANCELLED)

        if jobId:
            taskResult = celery_app.AsyncResult(jobId)
            # STARTED means ffmpeg may already be running, so stop that worker child.
            if taskResult.state == 'STARTED':
                celery_app.control.revoke(jobId, terminate=True, signal='SIGTERM')
                jobWasRunning = True
            else:
                # Still queued. Revoke so a worker that reserved it will drop it.
                celery_app.control.revoke(jobId)

        logger.info(f"Cancelled {requestType} request {requestObj.id}, jobWasRunning: {jobWasRunning}")

        if jobWasRunning:
            # Wait so a stopped ffmpeg can release the folder before we delete it.
            cleanup_cancelled_dir_task.apply_async(
                args=[str(requestObj.id), requestType],
                countdown=30,
            )