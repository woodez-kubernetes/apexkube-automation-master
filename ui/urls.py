from django.urls import path

from .views import (JobDetailView, JobLaunchView, JobListView, ProjectCreateView,
                    ProjectDetailView, ProjectListView)

urlpatterns = [
    path("projects/", ProjectListView.as_view(), name="ui-project-list"),
    path("projects/new/", ProjectCreateView.as_view(), name="ui-project-create"),
    path("projects/<int:pk>/", ProjectDetailView.as_view(), name="ui-project-detail"),
    path("projects/<int:project_id>/launch/", JobLaunchView.as_view(), name="ui-job-launch"),
    path("jobs/", JobListView.as_view(), name="ui-job-list"),
    path("jobs/<int:pk>/", JobDetailView.as_view(), name="ui-job-detail"),
]
