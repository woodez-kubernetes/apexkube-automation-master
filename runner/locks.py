"""Redis-backed per-project lock for serializing job runs."""
import contextlib

import redis
from django.conf import settings


class LockBusy(RuntimeError):
    pass


def _client():
    return redis.Redis.from_url(settings.REDIS_URL)


@contextlib.contextmanager
def project_lock(project_id: int):
    key = f"ansible-controller:project:{project_id}:lock"
    client = _client()
    acquired = client.set(key, "1", nx=True, ex=settings.ANSIBLE_LOCK_TIMEOUT_SECONDS)
    if not acquired:
        raise LockBusy(f"project {project_id} is locked by another job")
    try:
        yield
    finally:
        client.delete(key)
