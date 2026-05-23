from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse_lazy
from django.views.generic import CreateView, DetailView, ListView, View

from core.models import Inventory, Job, Project
from runner.tasks import run_job

from .utils import list_playbooks


class ProjectListView(LoginRequiredMixin, ListView):
    model = Project
    template_name = "ui/projects/list.html"
    context_object_name = "projects"


class ProjectCreateView(LoginRequiredMixin, CreateView):
    model = Project
    fields = ["name", "git_url", "git_branch", "playbook_dir", "scm_credential"]
    template_name = "ui/projects/form.html"
    success_url = reverse_lazy("ui-project-list")


class ProjectDetailView(LoginRequiredMixin, DetailView):
    model = Project
    template_name = "ui/projects/detail.html"
    context_object_name = "project"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["playbooks"] = list_playbooks(self.object)
        ctx["inventories"] = Inventory.objects.all()
        return ctx


class JobLaunchView(LoginRequiredMixin, View):
    def post(self, request, project_id):
        project = get_object_or_404(Project, pk=project_id)
        playbook = request.POST.get("playbook", "").strip()
        inventory_id = request.POST.get("inventory_id")
        if not playbook or not inventory_id:
            return redirect("ui-project-detail", pk=project.id)
        inventory = get_object_or_404(Inventory, pk=int(inventory_id))
        job = Job.objects.create(
            project=project,
            playbook=playbook,
            inventory=inventory,
            triggered_by=request.user,
            triggered_via=Job.TriggeredVia.UI,
        )
        run_job.delay(job.id)
        return redirect("ui-job-detail", pk=job.id)


class JobListView(LoginRequiredMixin, ListView):
    model = Job
    template_name = "ui/jobs/list.html"
    context_object_name = "jobs"
    paginate_by = 50


class JobDetailView(LoginRequiredMixin, DetailView):
    model = Job
    template_name = "ui/jobs/detail.html"
    context_object_name = "job"
