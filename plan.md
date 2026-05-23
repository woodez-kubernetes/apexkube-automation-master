# Plan: Simple Django Ansible Controller

Decisions locked in:

- **Execution**: Async via Celery + Redis
- **Playbook source**: Git repo, cloned per run
- **API auth**: DRF `TokenAuthentication` (per-user/service-account tokens)
- **UI**: Minimal Django-template UI
- **Secrets**: Encrypted in DB via `django-cryptography`
- **Job output**: Final log only, no live streaming
- **Deployment**: Bare metal with systemd units
- **Concurrency**: Serialize per-project, parallel across projects

---

## 1. Project layout

```
ansible_controller/
├── controller/              # Django project (settings, urls, wsgi, celery app)
├── core/                    # App: Project, Inventory, Credential, Job models
├── api/                     # DRF viewsets, serializers, token auth
├── ui/                      # Templates + class-based views (job list/detail, launch)
├── runner/                  # Celery tasks; ansible-runner integration
├── requirements.txt
├── manage.py
└── deploy/                  # systemd units, env-file template, nginx snippet
```

Stack: Django 5, DRF, Celery 5, Redis (broker + result backend), PostgreSQL, `ansible-runner`, `django-cryptography`, `gunicorn`.

---

## 2. Data model (`core/models.py`)

- **Project** — `name`, `git_url`, `git_branch`, `playbook_dir` (subpath in repo), `scm_credential_fk` (optional, for private repos). Cached clone path on disk.
- **Inventory** — `name`, `source_type` (`file` from project repo path | `static` text blob), `content` (encrypted if static), `project_fk` (optional).
- **Credential** — `name`, `kind` (`ssh_key` | `vault_password` | `become_password`), `secret` (`EncryptedTextField` from `django-cryptography`).
- **Job** — `project_fk`, `playbook` (filename in repo), `inventory_fk`, `credentials` (M2M), `status` (`pending` | `running` | `success` | `failed` | `canceled`), `extra_vars` (JSON), `triggered_by` (user FK), `started_at`, `finished_at`, `return_code`, `stdout` (TextField, populated post-run), `git_sha` (resolved at run time), `triggered_via` (`ui` | `api`).
- **Per-project serialization**: enforced via Redis lock keyed on project id (no DB table needed).

---

## 3. API (`api/urls.py`) — DRF, `Authorization: Token <key>`

- `POST /api/v1/auth/token/` — exchange username/password for a token (bootstrap only; tokens are normally created in admin and copied into CI secrets).
- `GET/POST /api/v1/projects/` — CRUD.
- `GET/POST /api/v1/inventories/`, `/credentials/` — CRUD (credential `secret` is write-only).
- `POST /api/v1/projects/<id>/launch/` — body: `{playbook, inventory_id, credential_ids, extra_vars}`. Creates a Job, dispatches Celery task, returns `{job_id, status_url}`.
- `GET /api/v1/jobs/<id>/` — status + metadata.
- `GET /api/v1/jobs/<id>/log/` — full stdout (404 until terminal state).
- `POST /api/v1/jobs/<id>/cancel/` — sets cancel flag; worker checks between tasks (best-effort via `ansible-runner` cancel callback).

**CI/CD usage pattern**: `POST .../launch/` → poll `GET .../jobs/<id>/` until status is terminal → fetch `/log/` if failed → fail the pipeline on non-success.

---

## 4. Job execution (`runner/tasks.py`)

Celery task `run_job(job_id)`:

1. Acquire Redis lock `project:<id>:lock` (blocking with timeout, or requeue if held → satisfies per-project serialization while leaving cross-project parallelism).
2. Mark Job `running`, set `started_at`.
3. Create temp working dir under `/var/lib/ansible-controller/runs/<job_id>/`.
4. `git fetch && git reset --hard origin/<branch>` against a cached clone (or initial `git clone --depth 1 --branch <branch>`), capture `git_sha`.
5. Materialize credentials into the runner `private_data_dir`:
   - SSH private key → `env/ssh_key` (mode `0600`)
   - Vault password → runner `passwords` dict / `env/passwords`
   - Become password → runner `passwords` dict
6. Materialize inventory (file path from the cloned repo, or write static content to `inventory/hosts`).
7. Invoke `ansible_runner.interface.run(private_data_dir=..., playbook=..., extravars=..., cmdline=...)`.
8. On completion: persist `return_code`, `stdout` (concatenated from runner artifacts), `status`, `finished_at`. `shutil.rmtree` the run directory.
9. Release the Redis lock — always, in a `finally` block.

Celery worker `--concurrency=N` controls cross-project parallelism. Per-project serialization is enforced by the Redis lock; no need for a separate queue per project.

---

## 5. Auth & permissions

- DRF `TokenAuthentication` + `IsAuthenticated` globally.
- Tokens minted via Django admin, one per service account (e.g. `ci-github`, `ci-gitlab`).
- Object-level permissions are out of scope for v1; any authenticated token can launch any project. Row-level perms can be added later if needed.

---

## 6. UI (`ui/`) — server-rendered, no JS framework

- `/` — login (Django auth).
- `/projects/` — list + "New" form.
- `/projects/<id>/` — detail + "Launch" form (playbook dropdown read from cached clone, inventory/credential selects, extra_vars textarea).
- `/jobs/` — table: id, project, status (color), started, duration, triggered_by/via.
- `/jobs/<id>/` — metadata + `<pre>` block of `stdout`. Auto-refresh every 5s via `<meta http-equiv="refresh">` while the job is non-terminal — cheap "live-ish" output without WebSockets, consistent with the "final log only" decision.

---

## 7. Deployment (`deploy/`) — systemd on bare metal

Three units, one env-file (`/etc/ansible-controller/env`):

- `ansible-controller-web.service` — `gunicorn controller.wsgi:application -w 4 -b 127.0.0.1:8000`
- `ansible-controller-worker.service` — `celery -A controller worker -l info -c 4`
- (optional) `ansible-controller-beat.service` — only if scheduled jobs are added later

Front with nginx (TLS termination + reverse proxy to gunicorn). Postgres and Redis run as their own packaged services. A dedicated `ansible-controller` system user owns `/var/lib/ansible-controller/` (run dirs, git cache).

Required environment variables:

- `DJANGO_SECRET_KEY`
- `DJANGO_FERNET_KEY` (for `django-cryptography`)
- `DATABASE_URL`
- `REDIS_URL`
- `ALLOWED_HOSTS`

---

## 8. Implementation phases

1. **Scaffold** — Django project, apps, settings split (base/prod), DRF + Celery wired up, Postgres + Redis configs.
2. **Models + admin** — Project, Inventory, Credential, Job; register in admin so everything is manageable before the UI exists.
3. **Runner** — `ansible-runner` task with git clone, credential materialization, lock, output capture. Smoke-test with a hello-world playbook against localhost.
4. **API** — viewsets, token auth, `/launch/` + `/jobs/` + `/log/`. Smoke-test with `curl` from a fake CI script.
5. **UI** — login, project list/detail, job list/detail with auto-refresh.
6. **Deploy** — systemd units, env file, nginx config, runbook for token creation.
7. **Hardening** — rate-limit `/launch/`, audit log on credential reads, log redaction for `no_log` tasks.

---

## 9. Open items / risks to revisit

- **Repo cache invalidation**: a force-push could leave a cached clone stale. Mitigation: always `git fetch && git reset --hard origin/<branch>` per run rather than `git pull`.
- **Cancel semantics**: `ansible-runner` supports a cancel callback, but mid-task kills can leave hosts half-configured. Acceptable for "best-effort," but worth documenting in the API.
- **Token rotation**: DRF tokens are non-expiring. If compliance requires rotation, swap to `simplejwt` or add an `expires_at` column; otherwise document manual rotation in the admin.