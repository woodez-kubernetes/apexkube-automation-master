"""Helpers for the UI layer."""
from pathlib import Path

from runner.git_ops import sync_repo


def list_playbooks(project) -> list[str]:
    """Return playbook filenames (relative to playbook_dir) found in the cached clone."""
    try:
        clone_path, _ = sync_repo(project)
    except Exception:
        return []
    root: Path = clone_path / project.playbook_dir if project.playbook_dir else clone_path
    if not root.exists():
        return []
    names = sorted({p.name for p in root.glob("*.yml")} | {p.name for p in root.glob("*.yaml")})
    return names
