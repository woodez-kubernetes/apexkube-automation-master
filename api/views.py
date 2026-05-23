from django.shortcuts import get_object_or_404
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from core.models import Credential, Inventory, Job, Project
from runner.tasks import run_job

from .serializers import (CredentialSerializer, InventorySerializer, JobSerializer,
                          LaunchSerializer, ProjectSerializer)


class ProjectViewSet(viewsets.ModelViewSet):
    queryset = Project.objects.all()
    serializer_class = ProjectSerializer


class InventoryViewSet(viewsets.ModelViewSet):
    queryset = Inventory.objects.all()
    serializer_class = InventorySerializer


class CredentialViewSet(viewsets.ModelViewSet):
    queryset = Credential.objects.all()
    serializer_class = CredentialSerializer


class JobViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Job.objects.all()
    serializer_class = JobSerializer

    @action(detail=True, methods=["get"])
    def log(self, request, pk=None):
        job = self.get_object()
        if not job.is_terminal:
            return Response({"detail": "job is not yet terminal"}, status=status.HTTP_404_NOT_FOUND)
        return Response({"stdout": job.stdout, "return_code": job.return_code, "status": job.status})

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        job = self.get_object()
        if job.is_terminal:
            return Response({"detail": "job is already terminal"}, status=status.HTTP_409_CONFLICT)
        Job.objects.filter(pk=job.pk).update(cancel_requested=True)
        return Response({"detail": "cancel requested"}, status=status.HTTP_202_ACCEPTED)


class LaunchView(APIView):
    def post(self, request, project_id):
        project = get_object_or_404(Project, pk=project_id)
        serializer = LaunchSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        inventory = get_object_or_404(Inventory, pk=data["inventory_id"])
        credentials = Credential.objects.filter(pk__in=data.get("credential_ids", []))

        job = Job.objects.create(
            project=project,
            playbook=data["playbook"],
            inventory=inventory,
            extra_vars=data.get("extra_vars", {}),
            triggered_by=request.user if request.user.is_authenticated else None,
            triggered_via=Job.TriggeredVia.API,
        )
        if credentials.exists():
            job.credentials.set(credentials)
        run_job.delay(job.id)
        return Response(
            {"job_id": job.id, "status_url": f"/api/v1/jobs/{job.id}/"},
            status=status.HTTP_202_ACCEPTED,
        )
