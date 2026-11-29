from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import (
    CancelRequestViewSet,
    CleanupOldFilesViewSet,
    ClipRequestViewSet,
    ClipViewSet,
    DownloadClipViewSet,
    SpeedEditViewSet,
)

router = DefaultRouter()
router.register('clip-request', ClipRequestViewSet, basename='clip-request')
router.register('clip', ClipViewSet, basename='clip')
router.register('download-clip', DownloadClipViewSet, basename='download-clip')
router.register('speed-edit', SpeedEditViewSet, basename='speed-edit')

urlpatterns = [
    path('', include(router.urls)),
    path('cancel-request/', CancelRequestViewSet.as_view(), name='cancel-request'),
    path('cleanup-old-files/', CleanupOldFilesViewSet.as_view(), name='cleanup-old-files'),
]
