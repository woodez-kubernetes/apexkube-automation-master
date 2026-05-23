"""Materialize Credential records into ansible-runner private_data_dir layout."""
import os
import stat
from pathlib import Path

from core.models import Credential


def materialize(job, private_data_dir: Path) -> dict[str, str]:
    """Write keys to disk, return passwords dict for ansible_runner.interface.run."""
    env_dir = private_data_dir / "env"
    env_dir.mkdir(parents=True, exist_ok=True)

    passwords: dict[str, str] = {}
    ssh_key_written = False

    for cred in job.credentials.all():
        if cred.kind == Credential.Kind.SSH_KEY:
            if ssh_key_written:
                continue
            key_path = env_dir / "ssh_key"
            key_path.write_text(cred.secret if cred.secret.endswith("\n") else cred.secret + "\n")
            os.chmod(key_path, stat.S_IRUSR | stat.S_IWUSR)
            ssh_key_written = True
        elif cred.kind == Credential.Kind.VAULT_PASSWORD:
            passwords[r"^Vault password.*:\s*$"] = cred.secret
        elif cred.kind == Credential.Kind.BECOME_PASSWORD:
            passwords[r"^BECOME password.*:\s*$"] = cred.secret

    return passwords
