# Implementation Plan: Django Ansible Controller

## Context

The repo is a fresh git checkout containing only `plan.md`, `README.md`, and `.gitignore`. `plan.md` locks in all architectural decisions (Django 5 + DRF, Celery + Redis, Postgres, git-sourced playbooks, DRF token auth, encrypted creds, systemd on bare metal, per-project serialization via Redis lock). This implementation plan turns those decisions into a concrete, ordered build sequence so a developer (or Claude) can execute it end-to-end without re-deciding.

---

## Phase 0 — Technology prerequisites

**Goal**: every external dependency the Django app talks to is installed, running, and reachable on `localhost` before any Python code is written. This phase is purely host setup — no project files are created.

Two tracks: **macOS dev** (your workstation) and **Linux prod** (the deploy target). Phase 6 wraps the Linux flow into a runbook; this phase covers it once for context.

### 0.1 — Tool inventory

| Tool | Min version | Purpose | Install track |
|---|---|---|---|
| Python | 3.12 | Django + Celery runtime | macOS + Linux |
| Git | 2.30+ | Clone playbook repos at run time | macOS + Linux |
| PostgreSQL | 15+ | Primary datastore | macOS + Linux |
| Redis | 7+ | Celery broker + project locks | macOS + Linux |
| OpenSSH client | any | Required by `ansible-runner` for managed-host connections | macOS + Linux |
| nginx | 1.24+ | TLS termination + reverse proxy | Linux only (Phase 6) |
| `sshpass` | any | Optional — only if any inventory uses password auth | macOS + Linux |

Versions chosen to match the latest LTS / current stable in each ecosystem as of 2026. Pin to whatever's in your distro/Homebrew unless a CVE forces a newer point release.

### 0.2 — macOS dev setup

**Current state (verified 2026-05-11)**: PostgreSQL 16 and Redis are already running on this workstation — `redis-cli ping` returns `PONG` on `127.0.0.1:6379` and `pg_isready -h 127.0.0.1` reports accepting on `5432`. The Postgres instance is a containerized Debian build (not Homebrew), accessible as the `postgres` superuser without a password on loopback. Steps 1–3 below are therefore reference-only — skip directly to step 4.

1. **(Skip — already done)** Install Homebrew: `/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"`.
2. **(Skip — already done)** Install runtime tools: `brew install python@3.12 git openssh sshpass`. PostgreSQL and Redis are already provided by the existing setup, so the `postgresql@16` and `redis` formulae are *not* needed; installing them would conflict with the running services. (`sshpass` lives in a tap — if needed: `brew tap esolitos/ipa && brew install esolitos/ipa/sshpass`.)
3. **(Skip — already running)** Service start: not applicable. Both services are already listening on their default loopback ports.
4. **Create the app database + role** (Postgres has no `kwood` role on this install, so connect as `postgres`):
   ```bash
   psql -h 127.0.0.1 -U postgres -d postgres <<'SQL'
   CREATE ROLE ansible_controller WITH LOGIN PASSWORD 'devpassword' CREATEDB;
   CREATE DATABASE ansible_controller OWNER ansible_controller;
   SQL
   ```
   Resulting `DATABASE_URL` for `.env`: `postgres://ansible_controller:devpassword@127.0.0.1:5432/ansible_controller`. (Use `127.0.0.1`, not `localhost`, to force TCP — the container doesn't expose a unix socket on the host.)
   Verify: `psql "postgres://ansible_controller:devpassword@127.0.0.1:5432/ansible_controller" -c '\conninfo'`.
5. **Verify Python version**: `python3.12 --version` → `Python 3.12.x`. Install via `brew install python@3.12` if missing. This is what Phase 1 step 1 will use to create the venv.
6. **Verify Git can clone over HTTPS**: `git ls-remote https://github.com/ansible/ansible-examples HEAD` should print a sha and exit 0.
7. **Sanity-check Redis URL**: `REDIS_URL=redis://127.0.0.1:6379/0` will be used by both Celery and the project lock. No password needed in dev — confirmed `AUTH` is not enforced on this instance.

### 0.3 — Linux prod setup (Debian/Ubuntu apt)

This is the long-form version of what Phase 6's `INSTALL.md` step 1 condenses. Run as root or with `sudo`:

1. **System packages**: `apt update && apt install -y python3.12 python3.12-venv python3.12-dev build-essential libpq-dev postgresql redis-server nginx git openssh-client sshpass curl ca-certificates`.
   - `libpq-dev` + `build-essential` are required so `psycopg[binary]` falls back to source build if a wheel isn't available for the host arch.
   - If your distro doesn't ship 3.12 in main repos, use the deadsnakes PPA: `add-apt-repository ppa:deadsnakes/ppa && apt update && apt install python3.12 python3.12-venv python3.12-dev`.
2. **Postgres role + database** (run as `postgres` user):
   ```bash
   sudo -u postgres createuser ansible_controller --pwprompt   # set a strong password, store in secrets manager
   sudo -u postgres createdb -O ansible_controller ansible_controller
   ```
   Edit `/etc/postgresql/<ver>/main/pg_hba.conf` and confirm the `local` line for the `ansible_controller` DB uses `scram-sha-256` (default on PG15+). Reload: `systemctl reload postgresql`.
3. **Redis hardening** (don't skip on a multi-tenant or internet-facing host):
   - In `/etc/redis/redis.conf`: confirm `bind 127.0.0.1 ::1`, set `requirepass <strong-secret>`, ensure `protected-mode yes`. `systemctl restart redis-server`.
   - Resulting `REDIS_URL` for `/etc/ansible-controller/env`: `redis://:<password>@127.0.0.1:6379/0`.
4. **Enable services on boot**: `systemctl enable --now postgresql redis-server`. (nginx is enabled in Phase 6 after the site config exists.)
5. **Firewall**: open 443 inbound, leave 5432 / 6379 closed to the world (loopback only).
6. **Verification**:
   - `pg_isready -h localhost -U ansible_controller -d ansible_controller` → accepting.
   - `redis-cli -a <password> ping` → `PONG`.
   - `python3.12 -c "import sys; print(sys.version_info)"` → `>= (3, 12)`.
   - `git --version` and `ssh -V` both print versions.

### 0.4 — Ansible runtime concerns (both tracks)

`ansible-runner` is installed via `pip` in Phase 1 step 3, which pulls in `ansible-core` as a transitive dep — **do not** also `apt install ansible` or `brew install ansible`, as the system package will shadow the venv copy on `PATH`. Confirm post-Phase-1 with `which ansible-playbook` returning a path under `.venv/`.

The host running the worker also needs:
- `ssh` client (covered above).
- For any playbook that uses `become: yes` with sudo on the *control* node, no extra setup. For becomes on managed nodes, the managed nodes — not the controller — need sudo configured.
- Outbound network access to managed hosts on whatever ports the inventory uses (typically 22).

### 0.5 — `.env` baseline (dev)

After this phase, you should be able to populate `.env.example` (created in Phase 1 step 9) with these values for local dev:

```
DJANGO_SETTINGS_MODULE=controller.settings.dev
DJANGO_SECRET_KEY=<generate via: python -c "import secrets; print(secrets.token_urlsafe(50))">
DJANGO_FERNET_KEY=<generate via: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())">
DATABASE_URL=postgres://ansible_controller:devpassword@127.0.0.1:5432/ansible_controller
REDIS_URL=redis://127.0.0.1:6379/0
ALLOWED_HOSTS=localhost,127.0.0.1
```

`cryptography` ships with `ansible-runner`, so the second one-liner works only after Phase 1 step 3. Generate it then; until that point, leave the value as a placeholder.

### 0.6 — Phase 0 verification checklist

Before starting Phase 1, all of the following must be true:

- [ ] `python3.12 --version` prints `Python 3.12.x`.
- [x] `pg_isready -h 127.0.0.1` reports the server is accepting connections. **(verified 2026-05-11)**
- [ ] `psql "postgres://ansible_controller:devpassword@127.0.0.1:5432/ansible_controller" -c '\dt'` connects (empty result is fine). *Requires step 0.2.4.*
- [x] `redis-cli -h 127.0.0.1 ping` returns `PONG`. **(verified 2026-05-11)**
- [ ] `git --version` prints `2.x`.
- [ ] No system-wide `ansible` install shadows the upcoming venv (`which ansible` should return nothing or only paths under `.venv/`).

If any check fails, fix it here — Phase 1 assumes all of the above.

---

## Phase 1 — Scaffold

**Goal**: a Django project that boots, talks to Postgres + Redis, and has Celery wired up.

1. Create and activate venv at project root: `python -m venv .venv && source .venv/bin/activate`. (Per global rule: always activate venv before pip.)
2. Create `requirements.txt` with pinned versions:
   - `Django>=5.0,<5.1`
   - `djangorestframework`
   - `celery[redis]`
   - `redis`
   - `psycopg[binary]`
   - `ansible-runner`
   - `django-cryptography-django5` (the maintained fork that supports Django 5)
   - `gunicorn`
   - `python-dotenv`
   - `dj-database-url`
3. `pip install -r requirements.txt`.
4. `django-admin startproject controller .` (project at repo root, not nested).
5. Split settings into `controller/settings/{__init__.py,base.py,dev.py,prod.py}`. Move generated `settings.py` content into `base.py`. `__init__.py` selects via `DJANGO_SETTINGS_MODULE` env var with `dev` default.
6. In `base.py`: read env via `python-dotenv`; configure `DATABASES` from `DATABASE_URL`, set `SECRET_KEY` from env, `ALLOWED_HOSTS` from env, add `rest_framework`, `rest_framework.authtoken`, `django_cryptography`, `core`, `api`, `ui`, `runner` to `INSTALLED_APPS`.
7. Create the four apps: `python manage.py startapp core api ui runner` (one at a time).
8. Add `controller/celery.py` with the standard Celery app pattern (autodiscovery from installed apps, broker/backend from `REDIS_URL`). Import in `controller/__init__.py` so `@shared_task` works.
9. Create `.env.example` at repo root listing every required var: `DJANGO_SECRET_KEY`, `DJANGO_FERNET_KEY`, `DATABASE_URL`, `REDIS_URL`, `ALLOWED_HOSTS`, `DJANGO_SETTINGS_MODULE`.
10. Generate a Fernet key once (`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`) and document it in `.env.example` as the value source for `DJANGO_FERNET_KEY`. Wire into `base.py` as `CRYPTOGRAPHY_KEY`.
11. **Verification**: `python manage.py check`, then `python manage.py migrate`, then `python manage.py runserver` returns 200 on `/admin/`. Start a Celery worker (`celery -A controller worker -l info`) and confirm it connects to Redis.

---

## Phase 2 — Models + admin

**Goal**: full domain model manageable through `/admin/` before any custom UI or API exists.

1. In `core/models.py` define (in this order — FKs require it):
   - `Credential(name, kind, secret)` — `kind` is `TextChoices` (`SSH_KEY`, `VAULT_PASSWORD`, `BECOME_PASSWORD`); `secret` is `EncryptedTextField`.
   - `Project(name, git_url, git_branch='main', playbook_dir='', scm_credential=FK(Credential, null=True))`.
   - `Inventory(name, source_type, content='', project=FK(Project, null=True))` — `source_type` is `TextChoices` (`FILE`, `STATIC`); `content` is `EncryptedTextField` (used only when `source_type=STATIC`).
   - `Job(project, playbook, inventory, credentials=M2M(Credential), status, extra_vars=JSONField(default=dict), triggered_by=FK(User), started_at=null, finished_at=null, return_code=null, stdout=TextField(blank=True), git_sha='', triggered_via)` — `status` and `triggered_via` are `TextChoices`. Default `status='pending'`. Add `class Meta: ordering = ['-id']`.
2. `python manage.py makemigrations core && python manage.py migrate`.
3. In `core/admin.py` register all four with `ModelAdmin` subclasses. Mark `Credential.secret` and `Inventory.content` write-only by overriding `get_form` / using `formfield_overrides` so they don't render in change views (or render as empty PasswordInput).
4. For `Job` admin: make all fields readonly except in add view; add a list filter on `status` and `project`; add `git_sha` and `return_code` as readonly columns.
5. Create a superuser: `python manage.py createsuperuser`.
6. **Verification**: log into `/admin/`, create a Credential (SSH key paste-in), a Project pointing at a public Ansible repo (e.g. `https://github.com/ansible/ansible-examples`), and an Inventory of type `STATIC` with `localhost ansible_connection=local`. Re-open Credential in admin and confirm `secret` is not displayed. Confirm row exists in DB with encrypted bytes via `python manage.py dbshell`.

---

## Phase 3 — Runner

**Goal**: Celery task that, given a `Job` id, clones the repo, runs the playbook via `ansible-runner`, and writes results back to the DB. Smoke-tested locally before any API exists.

1. Create runtime directories owned by the dev user: `mkdir -p var/runs var/repos` at the repo root for dev; production paths (`/var/lib/ansible-controller/{runs,repos}`) come later in Phase 6. Add `var/` to `.gitignore`.
2. Add settings: `ANSIBLE_RUN_DIR`, `ANSIBLE_REPO_CACHE_DIR`, `ANSIBLE_LOCK_TIMEOUT_SECONDS=10` in `base.py`, all overridable by env.
3. Create `runner/git_ops.py` with `sync_repo(project) -> (clone_path, git_sha)`:
   - Path: `f"{ANSIBLE_REPO_CACHE_DIR}/project-{project.id}"`.
   - If path doesn't exist: `git clone --branch <branch> <url> <path>`.
   - Else: `git fetch origin <branch>` then `git reset --hard origin/<branch>` and `git clean -fdx`.
   - Resolve sha: `git rev-parse HEAD`.
   - If `project.scm_credential` is set, write the SSH key to a tempfile and prepend `GIT_SSH_COMMAND="ssh -i <tempfile> -o StrictHostKeyChecking=no"` to env; remove tempfile in `finally`.
   - Use `subprocess.run(check=True, capture_output=True)`; raise on failure with stderr in the exception message.
4. Create `runner/credentials.py` with `materialize(job, private_data_dir)`:
   - For each `Credential` in `job.credentials.all()`:
     - `SSH_KEY` → write to `<private_data_dir>/env/ssh_key`, `chmod 0600`.
     - `VAULT_PASSWORD` → add to runner `passwords` dict keyed `^Vault password.*:\s*$`.
     - `BECOME_PASSWORD` → add to `passwords` dict keyed `^BECOME password.*:\s*$`.
   - Return the `passwords` dict.
5. Create `runner/locks.py` with a context manager `project_lock(project_id)`:
   - Use `redis.Redis.from_url(settings.REDIS_URL)`; `SET key NX EX <timeout*60>` to acquire; `DEL` to release.
   - If acquire fails, raise `LockBusy`. (The Celery task will catch this and `self.retry(countdown=5)`.)
6. Create `runner/tasks.py` with `@shared_task(bind=True, max_retries=None) def run_job(self, job_id)`:
   - Load Job, set status to `running`, `started_at=now()`.
   - `with project_lock(job.project_id):` (catch `LockBusy` → `self.retry(countdown=5)`; re-mark status `pending` before retry).
   - `clone_path, git_sha = sync_repo(job.project)`; persist `job.git_sha`.
   - Build `private_data_dir = f"{ANSIBLE_RUN_DIR}/{job.id}"`; `mkdir -p` its `inventory/`, `env/`, `project/` subdirs.
   - Symlink or copy the cloned repo's playbook dir into `<private_data_dir>/project/`.
   - Resolve inventory: if `FILE`, use the path inside the clone; if `STATIC`, write `inventory.content` to `<private_data_dir>/inventory/hosts`.
   - `passwords = materialize(job, private_data_dir)`.
   - Call `ansible_runner.interface.run(private_data_dir=..., playbook=job.playbook, extravars=job.extra_vars, passwords=passwords, quiet=True)`.
   - Capture `result.rc`, `result.stdout.read()` (after `result.stdout.seek(0)`), set `status='success' if rc==0 else 'failed'`, `return_code=rc`, `finished_at=now()`.
   - In a `finally` block: `shutil.rmtree(private_data_dir, ignore_errors=True)`.
   - On any unhandled exception: set `status='failed'`, `stdout = traceback.format_exc()`, `finished_at=now()`, then re-raise so Celery records the failure.
7. **Verification**: in `manage.py shell`, create a Job referencing the seeded Project + static localhost inventory + a trivial playbook (e.g. `ping.yml`) and call `run_job.delay(job.id)`. Confirm via admin that the Job transitions `pending → running → success`, `return_code=0`, and `stdout` contains `ok=1`. Re-run with a deliberately failing playbook and confirm `status='failed'` with non-zero `return_code`.

---

## Phase 4 — API

**Goal**: token-authenticated REST API sufficient for CI/CD to launch jobs and poll for results.

1. In `controller/settings/base.py` add DRF defaults:
   - `DEFAULT_AUTHENTICATION_CLASSES = ['rest_framework.authentication.TokenAuthentication']`
   - `DEFAULT_PERMISSION_CLASSES = ['rest_framework.permissions.IsAuthenticated']`
   - `DEFAULT_PAGINATION_CLASS = 'rest_framework.pagination.PageNumberPagination'`, `PAGE_SIZE=50`.
2. `python manage.py migrate` to create the `authtoken_token` table.
3. In `api/serializers.py`:
   - `ProjectSerializer`, `InventorySerializer`, `CredentialSerializer` — full CRUD; `secret` and `content` declared with `write_only=True`.
   - `JobSerializer` — read-only for most fields; nested project/inventory/credentials by name.
   - `LaunchSerializer(playbook, inventory_id, credential_ids=ListField, extra_vars=dict)` — input validation for `/launch/`.
4. In `api/views.py`:
   - `ProjectViewSet`, `InventoryViewSet`, `CredentialViewSet` (`ModelViewSet`).
   - `JobViewSet(ReadOnlyModelViewSet)` with extra `@action(detail=True) def log` returning `{stdout}` (404 if not terminal) and `@action(detail=True, methods=['post']) def cancel` (sets a flag, returns 202).
   - `LaunchView(APIView)` at `projects/<id>/launch/`: validates input, creates Job with `triggered_via='api'`, `triggered_by=request.user`, calls `run_job.delay(job.id)`, returns `{job_id, status_url}` with status 202.
5. In `api/urls.py` register a DRF `DefaultRouter` for the four viewsets and add the launch path. In `controller/urls.py` mount under `/api/v1/`.
6. Token bootstrap endpoint: use DRF's built-in `obtain_auth_token` view at `/api/v1/auth/token/`.
7. Add a `core/management/commands/create_token.py` command for ops: `python manage.py create_token <username>` prints the token. Useful for bootstrapping CI service accounts without going through admin.
8. **Verification**: create a service-account user + token via `create_token`. Walk through the CI flow with `curl`:
   - `curl -H "Authorization: Token $T" -X POST .../api/v1/projects/1/launch/ -d '{"playbook": "ping.yml", "inventory_id": 1, "credential_ids": [], "extra_vars": {}}' -H "Content-Type: application/json"` → returns `{job_id, status_url}`.
   - Poll `curl -H "Authorization: Token $T" .../api/v1/jobs/<id>/` until `status` is terminal.
   - `curl .../api/v1/jobs/<id>/log/` returns full stdout. Confirm 401 without token, 403 with bad token.

---

## Phase 5 — UI

**Goal**: minimal Django-template UI sufficient for humans to launch and inspect jobs without using the admin.

1. Add `LOGIN_URL='/login/'`, `LOGIN_REDIRECT_URL='/projects/'`, `LOGOUT_REDIRECT_URL='/login/'` to `base.py`. Add `'django.contrib.auth.urls'` include in `controller/urls.py` (provides login/logout views).
2. Create `ui/templates/ui/base.html` with shared layout: nav (Projects, Jobs, Logout), `{% block content %}`, minimal CSS in a `<style>` block (no framework — keep it dependency-free).
3. Create class-based views in `ui/views.py`, all subclassing `LoginRequiredMixin`:
   - `ProjectListView(ListView)` → `ui/templates/ui/projects/list.html`.
   - `ProjectCreateView(CreateView)` and `ProjectDetailView(DetailView)`. Detail page lists playbooks discovered by scanning the project's cached clone for `*.yml`/`*.yaml` at `playbook_dir`; shows a launch form.
   - `JobLaunchView(View)` POST handler: validates form, creates Job with `triggered_via='ui'`, calls `run_job.delay(...)`, redirects to job detail.
   - `JobListView(ListView)` with status badges (color via inline class).
   - `JobDetailView(DetailView)` — renders metadata + `<pre>{{ job.stdout }}</pre>`. If `status in ('pending','running')`, includes `<meta http-equiv="refresh" content="5">` in the head.
4. Wire URLs in `ui/urls.py` and include under `/` in `controller/urls.py` (mount api routes first to avoid greedy matches).
5. Helper for playbook discovery: `ui/utils.py::list_playbooks(project) -> list[str]` — reuses `runner.git_ops.sync_repo` to ensure a clone exists, then `glob` over `*.yml`/`*.yaml` under `playbook_dir`. Cache with `functools.lru_cache` keyed on `(project_id, git_sha)` if startup is sluggish — premature otherwise.
6. **Verification**: log in at `/login/`, create a Project via UI, view detail page (playbooks should populate), launch a job, watch the detail page auto-refresh until terminal, see final stdout. Confirm logout redirects properly. Confirm anonymous access to any `/projects/...` URL redirects to `/login/`.

---

## Phase 6 — Deploy (bare metal + systemd)

**Goal**: a runbook + systemd units to stand up the controller on a clean Linux host.

1. Create `deploy/` directory with these files:
   - `deploy/ansible-controller-web.service` — `ExecStart=/opt/ansible-controller/.venv/bin/gunicorn controller.wsgi:application -w 4 -b 127.0.0.1:8000`, `EnvironmentFile=/etc/ansible-controller/env`, `User=ansible-controller`, `WorkingDirectory=/opt/ansible-controller`, `Restart=on-failure`.
   - `deploy/ansible-controller-worker.service` — same but `ExecStart=.../celery -A controller worker -l info -c 4`.
   - `deploy/env.example` — template for `/etc/ansible-controller/env` with all required vars.
   - `deploy/nginx.conf.example` — minimal server block: TLS termination (cert paths as comments), reverse proxy to `127.0.0.1:8000`, static files served from `/opt/ansible-controller/staticfiles/`.
   - `deploy/INSTALL.md` — step-by-step runbook (see step 3 below).
2. Production settings (`controller/settings/prod.py`): `DEBUG=False`, `SECURE_PROXY_SSL_HEADER`, `SESSION_COOKIE_SECURE=True`, `CSRF_COOKIE_SECURE=True`, `STATIC_ROOT='/opt/ansible-controller/staticfiles'`. Add `python manage.py collectstatic` step to runbook.
3. `deploy/INSTALL.md` content (ordered):
   1. `apt install python3.12 python3.12-venv postgresql redis-server nginx git`.
   2. `useradd -r -m -d /opt/ansible-controller -s /bin/bash ansible-controller`.
   3. As that user: clone repo to `/opt/ansible-controller/app`, create venv, `pip install -r requirements.txt gunicorn`.
   4. `mkdir -p /var/lib/ansible-controller/{runs,repos}`, `chown -R ansible-controller: /var/lib/ansible-controller`.
   5. `mkdir /etc/ansible-controller && cp deploy/env.example /etc/ansible-controller/env`, fill in secrets, `chmod 600`.
   6. `python manage.py migrate && python manage.py collectstatic --noinput`.
   7. `cp deploy/*.service /etc/systemd/system/ && systemctl daemon-reload && systemctl enable --now ansible-controller-web ansible-controller-worker`.
   8. `cp deploy/nginx.conf.example /etc/nginx/sites-available/ansible-controller`, edit for hostname/cert paths, `ln -s` into `sites-enabled`, `nginx -t && systemctl reload nginx`.
   9. `python manage.py createsuperuser` and `python manage.py create_token <ci-user>`; document where to store the token (CI secrets manager).
4. **Verification**: spin up a fresh VM (or container with systemd), follow `INSTALL.md` verbatim, confirm the full Phase 4 curl flow works against the public URL over HTTPS. Reboot the host; confirm both services come back up.

---

## Phase 7 — Hardening

**Goal**: ship-ready security and operational polish. Each item is independent — implement and verify in any order.

1. **Rate-limit `/launch/`**: add DRF throttle classes (`UserRateThrottle` with scope `launch`, e.g. `30/minute`) and apply only to `LaunchView`. Verify with a tight loop of curl calls returning 429 after the threshold.
2. **Audit log on credential reads**: in `runner/credentials.py::materialize`, before reading `secret`, write a row to a new `core.AuditLog(actor, action, target_type, target_id, job_id, created_at)` model. Migration + admin readonly view. Verify by running a job and confirming a row per credential touched.
3. **`no_log` redaction**: pass `cmdline='-v'` (not `-vvv`) by default and trust Ansible's own `no_log: true` redaction; document this in `deploy/INSTALL.md`. Add a settings flag `ANSIBLE_VERBOSITY` (default 1) and validate it's not raised above 2 in prod settings to avoid leaking secrets.
4. **Token rotation hooks**: add a `last_used_at` and `expires_at` column to a custom token model (subclass DRF's `Token` via `AUTH_USER_MODEL`-style swap) — *or* document manual rotation in `deploy/INSTALL.md` as the chosen path. Pick the documented-only path unless compliance pushes otherwise (per plan.md §9).
5. **Cancel implementation**: add `Job.cancel_requested=BooleanField(default=False)`. The Celery task passes `cancel_callback=lambda: Job.objects.get(id=job_id).cancel_requested` to `ansible_runner.interface.run`. Update `JobViewSet.cancel` to flip the flag. Verify with a long-running playbook that cancel transitions status to `canceled` mid-run.

---

## Critical files to be created (summary)

- `requirements.txt`, `.env.example`, `manage.py` (auto), `.gitignore` (extend)
- `controller/{__init__.py,celery.py,urls.py,wsgi.py,asgi.py}`
- `controller/settings/{__init__.py,base.py,dev.py,prod.py}`
- `core/{models.py,admin.py,management/commands/create_token.py}`
- `api/{serializers.py,views.py,urls.py}`
- `runner/{git_ops.py,credentials.py,locks.py,tasks.py}`
- `ui/{views.py,urls.py,utils.py,templates/ui/base.html,templates/ui/projects/{list,detail,form}.html,templates/ui/jobs/{list,detail}.html,templates/registration/login.html}`
- `deploy/{ansible-controller-web.service,ansible-controller-worker.service,env.example,nginx.conf.example,INSTALL.md}`

## Existing utilities to reuse

- `ansible_runner.interface.run` — handles `private_data_dir`, passwords, extravars; do **not** shell out to `ansible-playbook` directly.
- DRF's `obtain_auth_token`, `TokenAuthentication`, `Token` model — no custom auth code needed.
- `django-cryptography-django5`'s `EncryptedTextField` — drop-in for storing credentials.
- Django's built-in `auth.urls` for login/logout views.

## End-to-end verification

After Phase 5, the following must succeed locally:

1. `python manage.py runserver` in one terminal, `celery -A controller worker -l info` in another.
2. Log in to `/admin/`, create a Project pointing at a public Ansible repo with a localhost-friendly playbook.
3. Generate a token via `python manage.py create_token <user>`.
4. From a third terminal, run the CI flow: `POST /launch/` → poll `GET /jobs/<id>/` → fetch `/log/` on success.
5. Open the UI at `/projects/<id>/`, launch the same playbook, watch the job page auto-refresh to `success`.
6. Force a failure (bad inventory) and confirm status goes to `failed`, log contains the error, return code is non-zero.

After Phase 6, repeat the same flow against a fresh VM provisioned via `INSTALL.md`.