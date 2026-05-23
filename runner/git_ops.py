"""Clone / refresh a project's git repository for a playbook run."""
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from django.conf import settings


class GitError(RuntimeError):
    pass


def _run(cmd, cwd=None, env=None):
    result = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    if result.returncode != 0:
        raise GitError(f"{' '.join(cmd)} failed (exit {result.returncode}): {result.stderr.strip()}")
    return result.stdout.strip()


def _ssh_env(scm_credential):
    """Return (env, cleanup) — env has GIT_SSH_COMMAND pointing at a tempfile key."""
    env = os.environ.copy()
    if scm_credential is None:
        return env, lambda: None
    fd, path = tempfile.mkstemp(prefix="scm-key-", suffix=".pem")
    try:
        os.write(fd, scm_credential.secret.encode())
    finally:
        os.close(fd)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    env["GIT_SSH_COMMAND"] = f"ssh -i {path} -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null"
    return env, lambda: os.unlink(path)


def sync_repo(project) -> tuple[Path, str]:
    """Clone or fast-forward project's repo. Returns (path, head_sha)."""
    cache_dir: Path = settings.ANSIBLE_REPO_CACHE_DIR
    cache_dir.mkdir(parents=True, exist_ok=True)
    clone_path = cache_dir / f"project-{project.id}"
    env, cleanup = _ssh_env(project.scm_credential)
    try:
        if not clone_path.exists():
            _run(["git", "clone", "--branch", project.git_branch, project.git_url, str(clone_path)], env=env)
        else:
            _run(["git", "fetch", "origin", project.git_branch], cwd=clone_path, env=env)
            _run(["git", "reset", "--hard", f"origin/{project.git_branch}"], cwd=clone_path, env=env)
            _run(["git", "clean", "-fdx"], cwd=clone_path, env=env)
        sha = _run(["git", "rev-parse", "HEAD"], cwd=clone_path, env=env)
        return clone_path, sha
    finally:
        cleanup()


def remove_repo_cache(project_id: int) -> None:
    cache_dir: Path = settings.ANSIBLE_REPO_CACHE_DIR
    shutil.rmtree(cache_dir / f"project-{project_id}", ignore_errors=True)
