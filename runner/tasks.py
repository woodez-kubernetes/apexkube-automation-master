"""Celery task: run an Ansible job."""
import shutil
import traceback
from pathlib import Path

import ansible_runner
from celery import shared_task
from django.conf import settings
from django.utils import timezone

from core.models import Inventory, Job

from .credentials import materialize
from .git_ops import sync_repo
from .locks import LockBusy, project_lock


def _save(job: Job, **fields):
    for k, v in fields.items():
        setattr(job, k, v)
    job.save(update_fields=list(fields.keys()))


def _prepare_private_data_dir(job: Job, clone_path: Path) -> Path:
    private_data_dir = Path(settings.ANSIBLE_RUN_DIR) / str(job.id)
    if private_data_dir.exists():
        shutil.rmtree(private_data_dir)
    (private_data_dir / "env").mkdir(parents=True, exist_ok=True)
    (private_data_dir / "inventory").mkdir(parents=True, exist_ok=True)

    project_src = clone_path / job.project.playbook_dir if job.project.playbook_dir else clone_path
    project_link = private_data_dir / "project"
    project_link.symlink_to(project_src.resolve())

    inv = job.inventory
    if inv.source_type == Inventory.SourceType.STATIC:
        (private_data_dir / "inventory" / "hosts").write_text(inv.content)
    elif inv.source_type == Inventory.SourceType.FILE:
        # ansible-runner accepts an absolute inventory path via the runner-side
        # symlinked project; copy/symlink the file into the inventory/ subdir.
        src = (project_src / inv.content).resolve()
        (private_data_dir / "inventory" / src.name).symlink_to(src)

    return private_data_dir


@shared_task(bind=True, max_retries=None)
def run_job(self, job_id: int) -> str:
    job = Job.objects.get(pk=job_id)
    try:
        with project_lock(job.project_id):
            _save(job, status=Job.Status.RUNNING, started_at=timezone.now())
            clone_path, git_sha = sync_repo(job.project)
            _save(job, git_sha=git_sha)
            private_data_dir = _prepare_private_data_dir(job, clone_path)
            passwords = materialize(job, private_data_dir)
            extravars = dict(job.extra_vars or {})
            cmdline_flags = []
            if extravars.pop("ansible_check_mode", False):
                cmdline_flags.append("--check")
            if extravars.pop("ansible_diff_mode", False):
                cmdline_flags.append("--diff")
            cmdline = " ".join(cmdline_flags) if cmdline_flags else None
            try:
                result = ansible_runner.interface.run(
                    private_data_dir=str(private_data_dir),
                    playbook=job.playbook,
                    extravars=extravars,
                    passwords=passwords or None,
                    cmdline=cmdline,
                    quiet=True,
                    cancel_callback=lambda: Job.objects.filter(pk=job_id, cancel_requested=True).exists(),
                )
                stdout_path = private_data_dir / "artifacts" / (result.config.ident if hasattr(result, "config") else "") / "stdout"
                stdout = ""
                if hasattr(result, "stdout") and result.stdout is not None:
                    try:
                        result.stdout.seek(0)
                        stdout = result.stdout.read()
                    except (ValueError, OSError):
                        stdout = ""
                if not stdout and stdout_path.exists():
                    stdout = stdout_path.read_text()

                if result.status == "canceled":
                    final_status = Job.Status.CANCELED
                elif result.rc == 0:
                    final_status = Job.Status.SUCCESS
                else:
                    final_status = Job.Status.FAILED
                _save(
                    job,
                    status=final_status,
                    return_code=result.rc,
                    stdout=stdout,
                    finished_at=timezone.now(),
                )
            finally:
                shutil.rmtree(private_data_dir, ignore_errors=True)
    except LockBusy:
        _save(job, status=Job.Status.PENDING)
        raise self.retry(countdown=5, exc=None)
    except Exception:
        _save(
            job,
            status=Job.Status.FAILED,
            stdout=(job.stdout or "") + "\n" + traceback.format_exc(),
            finished_at=timezone.now(),
        )
        raise
    return job.status
