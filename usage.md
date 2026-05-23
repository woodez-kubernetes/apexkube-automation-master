# Usage Guide — Django Ansible Controller

A short operator's manual for the running dev controller. For the design rationale see [plan.md](plan.md); for the build sequence see [implementation.md](implementation.md).

---

## 1. Prerequisites

These must be running locally before the controller can start:

| Service | Port | Required |
|---|---|---|
| PostgreSQL 16 | 5432 | yes |
| Redis 7 | 6379 | yes |
| Python | 3.13 | yes (in `.venv/`) |
| `ansible-playbook` | — | yes (in `.venv/`) |

Quick sanity check:

```bash
pg_isready -h 127.0.0.1                 # accepting connections
redis-cli -h 127.0.0.1 ping             # PONG
.venv/bin/python --version              # Python 3.13.x
.venv/bin/ansible-playbook --version    # 2.18.x
```

If any fails, see [implementation.md §Phase 0](implementation.md) for the install track.

---

## 2. First-time setup (already done; reference only)

You only need to do these once per fresh checkout:

```bash
# 1. Create venv + install deps
python3.13 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 2. Generate secrets
python -c "import secrets; print(secrets.token_urlsafe(50))"               # → DJANGO_SECRET_KEY
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"   # → DJANGO_FERNET_KEY

# 3. Create .env from .env.example and paste the secrets in
cp .env.example .env
$EDITOR .env

# 4. Create Postgres role + db
psql -h 127.0.0.1 -U postgres -d postgres <<'SQL'
CREATE ROLE ansible_controller WITH LOGIN PASSWORD 'devpassword' CREATEDB;
CREATE DATABASE ansible_controller OWNER ansible_controller;
SQL

# 5. Migrate + create superuser
python manage.py migrate
DJANGO_SUPERUSER_PASSWORD=admin python manage.py createsuperuser --noinput --username admin --email admin@example.com
```

**Current dev credentials:**
- Admin user: `admin` / `admin`
- API token for `admin`: `76b7ab83074cb30be8d6c3521f81260f3e864848`

---

## 3. Running locally

Two terminals from the project root:

```bash
# Terminal 1 — web
source .venv/bin/activate
python manage.py runserver 127.0.0.1:8000

# Terminal 2 — Celery worker
source .venv/bin/activate
celery -A controller worker -l info --concurrency=2
```

URLs:
- UI: <http://127.0.0.1:8000/projects/>
- Admin: <http://127.0.0.1:8000/admin/>
- API root: <http://127.0.0.1:8000/api/v1/>

---

## 4. Managing users and tokens

### Create a service-account user

```bash
python manage.py shell -c "
from django.contrib.auth import get_user_model
get_user_model().objects.create_user(username='ci-github', password='unused-uses-token-only')
"
```

### Mint or rotate an API token

```bash
python manage.py create_token <username>            # idempotent — returns existing or creates new
python manage.py create_token <username> --rotate   # deletes existing token first
```

Store the token in your CI's secret manager (GitHub Actions secret, GitLab CI variable, etc.). Treat it like a password.

---

## 5. Creating projects, inventories, credentials

All three are managed through the admin (`/admin/`) or the API.

### Project

Points at a git repo containing playbooks.

| Field | Description |
|---|---|
| `name` | Human-readable label |
| `git_url` | Anything `git clone` accepts (`https://…`, `git@…`, `/local/path`) |
| `git_branch` | Branch to track (default `main`) |
| `playbook_dir` | Optional subpath where playbooks live (blank = repo root) |
| `scm_credential` | Optional SSH-key credential for private repos |

### Inventory

Two source types:

- **`static`** — paste an inventory file directly into the `content` field (encrypted at rest). Example: `localhost ansible_connection=local`.
- **`file`** — set `content` to a path inside the cloned project repo (e.g. `inventory/production.yml`).

### Credential

Three kinds; `secret` is encrypted at rest:

- **`ssh_key`** — paste an OpenSSH private key (used for either SCM access or managed-host SSH).
- **`vault_password`** — Ansible vault password.
- **`become_password`** — sudo/become password on managed hosts.

In admin, the `secret` field is hidden on the change form — leave blank to keep the current value, paste a new value to replace.

---

## 6. Using the API (CI/CD)

All endpoints require `Authorization: Token <key>`. Replies are JSON.

```bash
T=76b7ab83074cb30be8d6c3521f81260f3e864848
BASE=http://127.0.0.1:8000/api/v1
```

### List resources

```bash
curl -H "Authorization: Token $T" $BASE/projects/
curl -H "Authorization: Token $T" $BASE/inventories/
curl -H "Authorization: Token $T" $BASE/credentials/
curl -H "Authorization: Token $T" $BASE/jobs/
```

### Launch a job

```bash
curl -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/projects/1/launch/ \
  -d '{
    "playbook": "ping.yml",
    "inventory_id": 1,
    "credential_ids": [],
    "extra_vars": {"target_env": "staging"}
  }'
# → {"job_id": 5, "status_url": "/api/v1/jobs/5/"}
```

### Poll until terminal

```bash
JID=5
while true; do
  S=$(curl -s -H "Authorization: Token $T" $BASE/jobs/$JID/ | python -c "import sys,json; print(json.load(sys.stdin)['status'])")
  echo "$S"
  case "$S" in success|failed|canceled) break;; esac
  sleep 2
done
```

### Fetch the log (terminal jobs only)

```bash
curl -H "Authorization: Token $T" $BASE/jobs/$JID/log/
# → {"stdout": "...", "return_code": 0, "status": "success"}
```

Returns 404 with `{"detail":"job is not yet terminal"}` if the job is still running.

### Cancel a running job

```bash
curl -H "Authorization: Token $T" -X POST $BASE/jobs/$JID/cancel/
# → 202 {"detail":"cancel requested"}
```

Best-effort — the worker checks the cancel flag between Ansible tasks.

### Full CI/CD example (bash)

```bash
#!/usr/bin/env bash
set -euo pipefail
T=$ANSIBLE_CONTROLLER_TOKEN          # from CI secrets
BASE=https://ansible.example.internal/api/v1

JOB=$(curl -fsS -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/projects/$PROJECT_ID/launch/ \
  -d "{\"playbook\":\"deploy.yml\",\"inventory_id\":$INV_ID,\"extra_vars\":{\"git_sha\":\"$GIT_SHA\"}}" \
  | python -c "import sys,json; print(json.load(sys.stdin)['job_id'])")

echo "launched job $JOB"

while true; do
  STATUS=$(curl -fsS -H "Authorization: Token $T" $BASE/jobs/$JOB/ \
           | python -c "import sys,json; print(json.load(sys.stdin)['status'])")
  echo "  $STATUS"
  case "$STATUS" in success) break;; failed|canceled) curl -fsS -H "Authorization: Token $T" $BASE/jobs/$JOB/log/; exit 1;; esac
  sleep 5
done
```

---

## 7. Using the UI

1. Visit <http://127.0.0.1:8000/login/>, sign in as `admin` / `admin`.
2. **Projects** (`/projects/`) — list of configured repos. Click **+ New project** to add one.
3. **Project detail** (`/projects/<id>/`) — shows discovered playbooks (auto-detected from the cached clone) and a launch form.
4. **Launch form** — pick a playbook + inventory, click Launch. You'll be redirected to the job's detail page.
5. **Job detail** (`/jobs/<id>/`) — metadata + stdout. Auto-refreshes every 5 seconds until the job is terminal (`success` / `failed` / `canceled`).
6. **Jobs list** (`/jobs/`) — all jobs with status badges, paginated 50 at a time.

---

## 8. Concurrency model

- **Per-project serialization**: a Redis lock keyed `ansible-controller:project:<id>:lock` ensures only one job per project runs at a time. Other launches for the same project queue inside Celery (the task retries every 5s on lock-busy).
- **Cross-project parallelism**: scale by raising `--concurrency=N` on the Celery worker (default 2 in dev).
- **Lock timeout**: 3600s default (override with `ANSIBLE_LOCK_TIMEOUT_SECONDS` env var). The lock is released in a `finally` block, so stuck locks should be rare.

---

## 9. Where things live on disk

| Path | Purpose |
|---|---|
| `var/repos/project-<id>/` | Cached git clone of each Project, refreshed on every job (`git fetch && git reset --hard`) |
| `var/runs/<job-id>/` | Ephemeral `ansible-runner` private_data_dir; deleted after each job |
| `db.sqlite3` | *Not used* — we're on Postgres |
| `.env` | Local secrets (gitignored) |

Override paths via `ANSIBLE_REPO_CACHE_DIR` and `ANSIBLE_RUN_DIR` env vars.

---

## 10. Common operations

### Clear cached repos (force a fresh clone)

```bash
rm -rf var/repos/project-<id>
```

### Drop and recreate the database

```bash
psql -h 127.0.0.1 -U postgres -d postgres -c "DROP DATABASE ansible_controller; CREATE DATABASE ansible_controller OWNER ansible_controller;"
python manage.py migrate
DJANGO_SUPERUSER_PASSWORD=admin python manage.py createsuperuser --noinput --username admin --email admin@example.com
```

### Inspect Celery queue / workers

```bash
celery -A controller inspect active        # running tasks
celery -A controller inspect reserved      # queued tasks
celery -A controller inspect stats         # worker stats
```

### Replay a failed job

Jobs are immutable — create a new one. The fastest path is `manage.py shell`:

```python
from core.models import Job
from runner.tasks import run_job
old = Job.objects.get(pk=42)
new = Job.objects.create(
    project=old.project, playbook=old.playbook, inventory=old.inventory,
    extra_vars=old.extra_vars, triggered_via=Job.TriggeredVia.UI,
)
new.credentials.set(old.credentials.all())
run_job.delay(new.id)
```

---

## 11. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `LockBusy` retries indefinitely | A prior job crashed without releasing | Check Redis: `redis-cli del ansible-controller:project:<id>:lock` |
| `git clone` fails on a private repo | No SCM credential attached, or wrong key | Add an `ssh_key` Credential, set it as `scm_credential` on the Project |
| Playbook not in the dropdown | `playbook_dir` is wrong, or repo unreachable | Check `var/repos/project-<id>/` exists; clear cache and re-launch |
| Job stuck in `pending` | Celery worker isn't running | `celery -A controller worker -l info` in a separate terminal |
| `secret` shows up blank in admin | Working as designed — leave blank to keep, paste to replace | n/a |
| `KeyError: 'DJANGO_FERNET_KEY'` on startup | `.env` is missing or not in repo root | Regenerate per §2 step 2 |
| `psycopg.OperationalError` on migrate | DB or role not created | Run the SQL block in §2 step 4 |

---

## 12. Production notes (when you're ready)

This dev setup is **not production-ready**. Before shipping:

- Switch `DJANGO_ENV=prod` (forces `DEBUG=False`, secure cookies).
- Run behind nginx with TLS — see Phase 6 in [implementation.md](implementation.md).
- Use systemd units (templates also in Phase 6) for the gunicorn + Celery processes.
- Set `ALLOWED_HOSTS` to your real hostname.
- Use a real password for the `ansible_controller` DB role and a Redis `requirepass`.
- Rotate the `admin` user's password and prune unused tokens.
- Apply Phase 7 hardening: rate-limit `/launch/`, audit-log credential reads, etc.
