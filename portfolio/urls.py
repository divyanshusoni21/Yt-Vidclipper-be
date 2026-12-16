from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import BlogViewSet, PortfolioVideoViewSet

portfolioRouter = DefaultRouter()
portfolioRouter.register("blogs", BlogViewSet, basename="blogs")
portfolioRouter.register("videos", PortfolioVideoViewSet, basename="videos")

urlpatterns = [
    path("", include(portfolioRouter.urls)),
]
