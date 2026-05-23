from django.conf import settings
from django.db import models
from django_cryptography.fields import encrypt


class Credential(models.Model):
    class Kind(models.TextChoices):
        SSH_KEY = "ssh_key", "SSH key"
        VAULT_PASSWORD = "vault_password", "Vault password"
        BECOME_PASSWORD = "become_password", "Become password"

    name = models.CharField(max_length=200, unique=True)
    kind = models.CharField(max_length=32, choices=Kind.choices)
    secret = encrypt(models.TextField())

    def __str__(self):
        return f"{self.name} ({self.get_kind_display()})"


class Project(models.Model):
    name = models.CharField(max_length=200, unique=True)
    git_url = models.CharField(max_length=500)
    git_branch = models.CharField(max_length=200, default="main")
    playbook_dir = models.CharField(max_length=200, blank=True, default="")
    scm_credential = models.ForeignKey(
        Credential, null=True, blank=True, on_delete=models.SET_NULL, related_name="scm_projects"
    )

    def __str__(self):
        return self.name


class Inventory(models.Model):
    class SourceType(models.TextChoices):
        FILE = "file", "File in repo"
        STATIC = "static", "Static content"

    name = models.CharField(max_length=200, unique=True)
    source_type = models.CharField(max_length=16, choices=SourceType.choices)
    content = encrypt(models.TextField(blank=True, default=""))
    project = models.ForeignKey(Project, null=True, blank=True, on_delete=models.SET_NULL, related_name="inventories")

    class Meta:
        verbose_name_plural = "Inventories"

    def __str__(self):
        return self.name


class Job(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        SUCCESS = "success", "Success"
        FAILED = "failed", "Failed"
        CANCELED = "canceled", "Canceled"

    class TriggeredVia(models.TextChoices):
        API = "api", "API"
        UI = "ui", "UI"

    TERMINAL_STATUSES = {Status.SUCCESS, Status.FAILED, Status.CANCELED}

    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="jobs")
    playbook = models.CharField(max_length=300)
    inventory = models.ForeignKey(Inventory, on_delete=models.PROTECT, related_name="jobs")
    credentials = models.ManyToManyField(Credential, blank=True, related_name="jobs")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    extra_vars = models.JSONField(default=dict, blank=True)
    triggered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="triggered_jobs"
    )
    triggered_via = models.CharField(max_length=8, choices=TriggeredVia.choices)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    return_code = models.IntegerField(null=True, blank=True)
    stdout = models.TextField(blank=True, default="")
    git_sha = models.CharField(max_length=64, blank=True, default="")
    cancel_requested = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]

    def __str__(self):
        return f"Job #{self.pk} {self.project.name}/{self.playbook} [{self.status}]"

    @property
    def is_terminal(self) -> bool:
        return self.status in self.TERMINAL_STATUSES
