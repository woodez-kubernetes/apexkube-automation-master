from django.urls import include, path
from rest_framework.authtoken.views import obtain_auth_token
from rest_framework.routers import DefaultRouter

from .views import CredentialViewSet, InventoryViewSet, JobViewSet, LaunchView, ProjectViewSet

router = DefaultRouter()
router.register("projects", ProjectViewSet)
router.register("inventories", InventoryViewSet)
router.register("credentials", CredentialViewSet)
router.register("jobs", JobViewSet)

urlpatterns = [
    path("auth/token/", obtain_auth_token, name="api-token"),
    path("projects/<int:project_id>/launch/", LaunchView.as_view(), name="api-project-launch"),
    path("", include(router.urls)),
]
