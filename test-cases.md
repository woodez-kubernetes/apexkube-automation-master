# Test Cases — Django Ansible Controller

Manual test cases to exercise the controller end-to-end. Run them in roughly the order given — later cases assume the earlier ones passed.

Shared variables for the curl-based cases:

```bash
T=76b7ab83074cb30be8d6c3521f81260f3e864848        # admin's API token
BASE=http://127.0.0.1:8000/api/v1
PY=.venv/bin/python
```

Prerequisites:
- Postgres and Redis running on loopback
- `python manage.py runserver 127.0.0.1:8000` running
- `celery -A controller worker -l info` running
- Test repo at `/tmp/ansible-test-repo` with `ping.yml` (created during implementation; recreate per §A if missing)

Legend: ✅ = expected pass, ❌ = expected failure (verifying error path).

---

## §A — Test data setup

### TC-A01 — Recreate local test repo

**Preconditions**: none.
**Steps**:
```bash
rm -rf /tmp/ansible-test-repo && mkdir -p /tmp/ansible-test-repo && cd /tmp/ansible-test-repo
git init -q -b main
cat > ping.yml <<'YAML'
---
- hosts: localhost
  gather_facts: no
  tasks:
    - debug: { msg: "Hello from the controller" }
YAML
cat > fail.yml <<'YAML'
---
- hosts: localhost
  gather_facts: no
  tasks:
    - fail: { msg: "intentional failure" }
YAML
cat > slow.yml <<'YAML'
---
- hosts: localhost
  gather_facts: no
  tasks:
    - pause: { seconds: 30 }
YAML
git add . && git -c user.email=t@e.com -c user.name=test commit -q -m "init"
```
**Expected**: 3 playbooks present, single commit. ✅

### TC-A02 — Seed Project + Inventory via admin

**Preconditions**: TC-A01.
**Steps**:
1. Visit `/admin/`, log in as `admin` / `admin`.
2. Add Project: name=`test`, git_url=`/tmp/ansible-test-repo`, git_branch=`main`.
3. Add Inventory: name=`localhost-static`, source_type=`static`, content=`localhost ansible_connection=local`.

**Expected**: both objects listed; no errors. ✅

---

## §B — Authentication

### TC-B01 — Unauthenticated API request blocked

```bash
curl -s -o /dev/null -w "%{http_code}\n" $BASE/projects/
```
**Expected**: `401`. ❌-path. Body: `{"detail":"Authentication credentials were not provided."}`.

### TC-B02 — Bad token rejected

```bash
curl -s -H "Authorization: Token deadbeef" -o /dev/null -w "%{http_code}\n" $BASE/projects/
```
**Expected**: `401`. Body: `{"detail":"Invalid token."}`. ❌-path.

### TC-B03 — Valid token accepted

```bash
curl -s -H "Authorization: Token $T" -o /dev/null -w "%{http_code}\n" $BASE/projects/
```
**Expected**: `200`. ✅

### TC-B04 — `obtain_auth_token` endpoint

```bash
curl -s -X POST $BASE/auth/token/ -d "username=admin&password=admin"
```
**Expected**: `200` with `{"token":"<same as $T>"}`. ✅

### TC-B05 — `create_token --rotate` invalidates old token

```bash
OLD=$T
python manage.py create_token admin --rotate
NEW=$(python manage.py create_token admin)   # idempotent, returns the rotated one
curl -s -H "Authorization: Token $OLD" -o /dev/null -w "old=%{http_code}\n" $BASE/projects/
curl -s -H "Authorization: Token $NEW" -o /dev/null -w "new=%{http_code}\n" $BASE/projects/
export T=$NEW
```
**Expected**: `old=401`, `new=200`. ✅
**Cleanup**: update your shell var or `$T` for subsequent cases.

### TC-B06 — Unauthenticated UI redirects to login

```bash
curl -s -o /dev/null -w "%{http_code} -> %{redirect_url}\n" http://127.0.0.1:8000/projects/
```
**Expected**: `302 -> http://127.0.0.1:8000/login/?next=/projects/`. ✅

---

## §C — Resource CRUD via API

### TC-C01 — List projects (paginated)

```bash
curl -s -H "Authorization: Token $T" $BASE/projects/ | $PY -m json.tool
```
**Expected**: JSON with `count`, `next`, `previous`, `results[]` containing the `test` project. ✅

### TC-C02 — Create project via API

```bash
curl -s -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/projects/ \
  -d '{"name":"api-created","git_url":"/tmp/ansible-test-repo","git_branch":"main"}'
```
**Expected**: `201` with the new project record. ✅
**Verify**: row appears in admin `/admin/core/project/`.

### TC-C03 — Update project (PATCH)

```bash
curl -s -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X PATCH $BASE/projects/<id>/ -d '{"git_branch":"develop"}'
```
**Expected**: `200`, `git_branch` updated. ✅

### TC-C04 — Delete project

```bash
curl -s -o /dev/null -w "%{http_code}\n" -H "Authorization: Token $T" -X DELETE $BASE/projects/<id>/
```
**Expected**: `204`. ✅
**Negative variant**: deleting a project with existing jobs returns `500` from `PROTECT` constraint — by design, blocks orphan jobs.

### TC-C05 — Create credential, `secret` is write-only

```bash
curl -s -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/credentials/ \
  -d '{"name":"vault-pw-1","kind":"vault_password","secret":"super-secret-value"}'
```
**Expected**: `201`. The response body has *no* `secret` field. ✅
**Verify**: subsequent `GET $BASE/credentials/<id>/` also omits `secret`. **Critical**: confirm the secret never appears in any API response.

### TC-C06 — Update credential without re-sending `secret` preserves it

```bash
ID=<credential-id>
curl -s -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X PATCH $BASE/credentials/$ID/ -d '{"name":"vault-pw-renamed"}'
```
**Expected**: `200`, name changed. ✅
**Verify in shell**: `Credential.objects.get(pk=$ID).secret == "super-secret-value"`.

### TC-C07 — Create inventory (static)

```bash
curl -s -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/inventories/ \
  -d '{"name":"inv-api","source_type":"static","content":"localhost ansible_connection=local"}'
```
**Expected**: `201`, response omits `content`. ✅

---

## §D — Job execution

### TC-D01 — Happy path: launch ping.yml

```bash
JID=$(curl -s -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/projects/1/launch/ \
  -d '{"playbook":"ping.yml","inventory_id":1}' \
  | $PY -c "import sys,json; print(json.load(sys.stdin)['job_id'])")
for i in $(seq 1 30); do
  S=$(curl -s -H "Authorization: Token $T" $BASE/jobs/$JID/ | $PY -c "import sys,json; print(json.load(sys.stdin)['status'])")
  echo "$S"; case "$S" in success|failed|canceled) break;; esac; sleep 1
done
curl -s -H "Authorization: Token $T" $BASE/jobs/$JID/log/ | $PY -c "import sys,json; j=json.load(sys.stdin); print('rc=',j['return_code']); print('\n'.join(j['stdout'].splitlines()[-5:]))"
```
**Expected**:
- Launch returns `{"job_id": N, "status_url": "/api/v1/jobs/N/"}` with HTTP 202.
- Status transitions: `pending → running → success` within ~10s.
- `return_code == 0`.
- stdout ends with `localhost : ok=1 …`.
- `git_sha` populated. ✅

### TC-D02 — Failure path: fail.yml

```bash
JID=$(curl -s -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/projects/1/launch/ -d '{"playbook":"fail.yml","inventory_id":1}' \
  | $PY -c "import sys,json; print(json.load(sys.stdin)['job_id'])")
# poll as in D01
```
**Expected**: `status=failed`, `return_code=2`, stdout contains `intentional failure`. ❌-path verified.

### TC-D03 — Missing playbook

```bash
curl -s -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/projects/1/launch/ -d '{"playbook":"does-not-exist.yml","inventory_id":1}'
# poll
```
**Expected**: `status=failed`, non-zero `return_code`, stdout contains `ERROR! the playbook` or `could not be found`. ❌-path.

### TC-D04 — Bad inventory id

```bash
curl -s -o /dev/null -w "%{http_code}\n" -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/projects/1/launch/ -d '{"playbook":"ping.yml","inventory_id":9999}'
```
**Expected**: `404`. No job created. ✅

### TC-D05 — Bad project id

```bash
curl -s -o /dev/null -w "%{http_code}\n" -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/projects/9999/launch/ -d '{"playbook":"ping.yml","inventory_id":1}'
```
**Expected**: `404`. ✅

### TC-D06 — Malformed launch body

```bash
curl -s -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/projects/1/launch/ -d '{"inventory_id":1}'   # missing playbook
```
**Expected**: `400`, body lists `playbook: ["This field is required."]`. ✅

### TC-D07 — Extra vars are passed to Ansible

```bash
# Add to /tmp/ansible-test-repo: echo-var.yml
cat > /tmp/ansible-test-repo/echo-var.yml <<'YAML'
---
- hosts: localhost
  gather_facts: no
  tasks: [{ debug: { msg: "got={{ injected }}" } }]
YAML
git -C /tmp/ansible-test-repo add echo-var.yml && git -C /tmp/ansible-test-repo -c user.email=t@e.com -c user.name=t commit -qm v
rm -rf var/repos/project-1   # force re-clone so new file is visible

JID=$(curl -s -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/projects/1/launch/ \
  -d '{"playbook":"echo-var.yml","inventory_id":1,"extra_vars":{"injected":"hello-world"}}' \
  | $PY -c "import sys,json; print(json.load(sys.stdin)['job_id'])")
# poll, then read log
```
**Expected**: stdout contains `got=hello-world`. ✅

### TC-D08 — `/log/` returns 404 while job is non-terminal

Launch `slow.yml` (30s pause). Immediately:

```bash
curl -s -o /dev/null -w "%{http_code}\n" -H "Authorization: Token $T" $BASE/jobs/<id>/log/
```
**Expected**: `404` with body `{"detail":"job is not yet terminal"}`. Re-check after status is `success` → returns `200` with stdout. ✅

### TC-D09 — Cancel a running job

```bash
JID=$(curl -s -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/projects/1/launch/ -d '{"playbook":"slow.yml","inventory_id":1}' \
  | $PY -c "import sys,json; print(json.load(sys.stdin)['job_id'])")
sleep 3
curl -s -X POST -H "Authorization: Token $T" $BASE/jobs/$JID/cancel/
# poll
```
**Expected**: cancel returns `202 {"detail":"cancel requested"}`. Job transitions to `canceled` (or `failed`) within a few seconds. ✅
**Note**: cancel is best-effort — Ansible checks the callback between tasks, so a 30-second `pause` may finish before cancel takes effect. Re-run with a long playbook that has multiple tasks for a clean cancel.

### TC-D10 — Cancel already-terminal job

```bash
curl -s -o /dev/null -w "%{http_code}\n" -X POST -H "Authorization: Token $T" $BASE/jobs/<terminal-id>/cancel/
```
**Expected**: `409` with `{"detail":"job is already terminal"}`. ❌-path.

---

## §E — Concurrency (per-project lock)

### TC-E01 — Two jobs on same project serialize

Open two terminals; launch slow.yml twice within a second:

```bash
# Terminal 1 & 2 simultaneously:
curl -s -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/projects/1/launch/ -d '{"playbook":"slow.yml","inventory_id":1}'
```

**Expected**:
- Both return `202` immediately.
- Inspect `/jobs/` — one is `running`, the other `pending` (or sits in pending while Celery retries).
- Lock key visible: `redis-cli get ansible-controller:project:1:lock` → `1`.
- After ~30s, the first finishes; the second starts; both end `success`. ✅

### TC-E02 — Two jobs on different projects run in parallel

Create a second project (TC-C02) pointing at the same `/tmp/ansible-test-repo`. Launch slow.yml on both at once.

**Expected**: both `running` simultaneously (assuming Celery `--concurrency >= 2`). Two distinct lock keys exist. ✅

### TC-E03 — Stale lock recovery (manual)

```bash
# Simulate a worker crash mid-job:
redis-cli set ansible-controller:project:1:lock 1 EX 3600
```
Launch a job for project 1.
**Expected**: job stays `pending` (Celery retries every 5s). Manually clear: `redis-cli del ansible-controller:project:1:lock` — job picks up on next retry tick.

### TC-E04 — Lock TTL prevents indefinite stuck

Set `ANSIBLE_LOCK_TIMEOUT_SECONDS=10` in `.env` and restart worker. Run TC-E03 again with a 10s wait instead of manual delete.
**Expected**: lock auto-expires, queued job runs. ✅
**Reset** `ANSIBLE_LOCK_TIMEOUT_SECONDS=3600` afterward.

---

## §F — Credentials & encryption

### TC-F01 — Secrets are encrypted at rest

```bash
psql -h 127.0.0.1 -U ansible_controller -d ansible_controller \
  -c "SELECT id, name, kind, encode(secret,'escape') FROM core_credential LIMIT 5;"
```
**Expected**: `secret` column shows binary/base64 garbage, *not* plaintext. ✅
**Critical**: if any row's secret is human-readable, encryption is broken — stop and investigate.

### TC-F02 — Vault password materialization

1. Create a vaulted playbook: in `/tmp/ansible-test-repo`, run `ansible-vault encrypt_string --vault-password-file=<(echo testpw) "vaulted-value" --name=secret_var > vaulted.yml.partial`, then assemble into `vaulted.yml`:
```yaml
---
- hosts: localhost
  gather_facts: no
  vars:
    secret_var: !vault |
      <paste the encrypted block>
  tasks: [{ debug: { var: secret_var } }]
```
Commit, clear `var/repos/project-1`.
2. Create a `vault_password` credential with secret `testpw`.
3. Launch `vaulted.yml` with `credential_ids: [<vault-cred-id>]`.

**Expected**: job succeeds, stdout shows `secret_var: vaulted-value`. ✅

### TC-F03 — Wrong vault password fails

Repeat TC-F02 with a credential whose secret is `wrong`.
**Expected**: job `failed`, stdout contains `Decryption failed`. ❌-path.

### TC-F04 — SSH key materialization permissions

After a job that uses an `ssh_key` credential, inspect the run dir during execution (in a long-running job):

```bash
ls -l var/runs/<job-id>/env/ssh_key
```
**Expected**: mode `-rw-------` (0600), owned by current user. ✅
After completion: file gone (run dir is wiped).

### TC-F05 — Admin form hides existing secret

1. In `/admin/core/credential/<id>/change/`, open an existing credential.
2. The `secret` field shows an empty textarea with placeholder hint.
3. Save without typing anything.
4. Re-open — original value still works (verify by launching a job that uses it).

**Expected**: no accidental clobber on a no-op save. ✅

---

## §G — Git operations

### TC-G01 — Initial clone

Delete `var/repos/project-1`. Launch any job.
**Expected**: `var/repos/project-1/.git` exists after the job; clone took place; `git_sha` populated on the Job row. ✅

### TC-G02 — Subsequent jobs reuse + fast-forward

Make a new commit in `/tmp/ansible-test-repo`. Launch a job.
**Expected**: no `git clone` in process tree (only `git fetch` + `git reset --hard`); new `git_sha` reflects the latest commit. ✅
**Verify**: `git -C var/repos/project-1 log --oneline | head -3` shows latest commit.

### TC-G03 — Force-push handling

```bash
cd /tmp/ansible-test-repo
git commit --amend --no-edit                # rewrite history
git -c receive.denyNonFastForwards=false push -f .   # force-push to itself
```
Launch a job.
**Expected**: `git reset --hard origin/main` discards the cached working tree's diverged state; job runs against the rewritten head. ✅

### TC-G04 — Non-existent branch

Create a Project with `git_branch=does-not-exist`. Launch.
**Expected**: job `failed`, stdout contains `couldn't find remote ref`. ❌-path.

### TC-G05 — Unreachable git_url

Create a Project with `git_url=/no/such/path`. Launch.
**Expected**: job `failed`, stdout contains git's "does not appear to be a git repository" or similar. ❌-path.

### TC-G06 — Project with `playbook_dir`

Add a subdir to the test repo:
```bash
mkdir -p /tmp/ansible-test-repo/playbooks && mv /tmp/ansible-test-repo/ping.yml /tmp/ansible-test-repo/playbooks/
git -C /tmp/ansible-test-repo add -A && git -C /tmp/ansible-test-repo -c user.email=t@e.com -c user.name=t commit -qm move
rm -rf var/repos/project-1
```
Update Project's `playbook_dir=playbooks`. Launch `ping.yml`.
**Expected**: job succeeds; private_data_dir's `project/` symlink targets `…/playbooks/`. ✅

---

## §H — UI flows

### TC-H01 — Login + project list

Open `/login/`, sign in as `admin` / `admin`. Land on `/projects/`.
**Expected**: project table renders; navigation header visible. ✅

### TC-H02 — Logout

Click Logout in header.
**Expected**: redirected to `/login/`; subsequent `/projects/` redirects back to login. ✅

### TC-H03 — Create project via UI

`/projects/new/`, fill form, submit.
**Expected**: redirected to `/projects/` with new row. ✅

### TC-H04 — Project detail shows playbooks

`/projects/1/`.
**Expected**: dropdown lists `ping.yml`, `fail.yml`, `slow.yml`, `echo-var.yml`, etc. ✅
**Edge case**: a project pointing at an unreachable repo shows the "no playbooks discovered" message — not a 500.

### TC-H05 — Launch via UI

Pick `ping.yml` + `localhost-static`, click Launch.
**Expected**:
- Redirected to `/jobs/<id>/`.
- Page has `<meta http-equiv="refresh" content="5">` in `<head>` while non-terminal.
- After ~5s refresh, status becomes `success`, badge turns green, refresh meta is gone.
- stdout block contains "ok=1". ✅

### TC-H06 — Job list pagination

In a shell, generate 60 jobs (loop the launch API). Visit `/jobs/`.
**Expected**: 50 rows on page 1, footer says "Page 1 of 2". ✅

### TC-H07 — Status pill colors

Eyeball `/jobs/` after a mix of outcomes.
**Expected**:
- `success` = green
- `failed` = red
- `running` = amber
- `pending` = gray
- `canceled` = gray ✅

### TC-H08 — Admin is reachable

`/admin/` → can view/edit Project, Inventory, Credential, Job, plus standard auth models.
**Expected**: Job change view is read-only for execution fields (status, return_code, stdout, git_sha). ✅

---

## §I — Settings & environment

### TC-I01 — Missing `DJANGO_FERNET_KEY` blocks app

Comment out `DJANGO_FERNET_KEY` in `.env`. Restart server.
**Expected**: startup fails with a clear error about the cryptography key. ❌-path / fail-fast.
**Restore** before continuing.

### TC-I02 — `DJANGO_ENV=prod` switches settings

```bash
DJANGO_ENV=prod python manage.py check 2>&1 | head
```
**Expected**: `check` passes; `DEBUG=False`; secure cookie settings active. ✅
**Note**: without a real cert + nginx, `runserver` under prod settings will misbehave (CSRF over HTTP). Don't run prod in dev.

### TC-I03 — Custom paths via env

Set `ANSIBLE_RUN_DIR=/tmp/runs ANSIBLE_REPO_CACHE_DIR=/tmp/repos`, restart worker, launch a job.
**Expected**: artifacts appear under `/tmp/runs/<id>/` and `/tmp/repos/project-<id>/`. ✅

---

## §J — Negative & abuse

### TC-J01 — Inject shell metacharacters into `extra_vars`

```bash
curl -s -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/projects/1/launch/ \
  -d '{"playbook":"echo-var.yml","inventory_id":1,"extra_vars":{"injected":"; touch /tmp/pwned ; #"}}'
```
**Expected**: job succeeds; stdout shows the literal string; **no** `/tmp/pwned` file created. ansible-runner passes extravars via file, not shell. ✅ (Security control verified.)

### TC-J02 — Very large `extra_vars`

Send a 64 KB JSON object as `extra_vars`.
**Expected**: job runs; stored intact in `Job.extra_vars`. ✅
**Upper bound**: 1 MB-ish — Postgres JSONField has practical limits; document if hit.

### TC-J03 — Concurrent launches (load smoke)

```bash
for i in $(seq 1 20); do
  curl -s -H "Authorization: Token $T" -H "Content-Type: application/json" \
    -X POST $BASE/projects/1/launch/ -d '{"playbook":"ping.yml","inventory_id":1}' &
done
wait
```
**Expected**: 20 jobs created, all eventually `success`, but executed serially per project (TC-E01 behavior). Total wall time ≈ 20 × per-job runtime. ✅

### TC-J04 — Read another user's job

Create a second user via admin. Mint a token. Launch a job as the second user. Then call the first user's token against the second user's job id.

```bash
curl -s -H "Authorization: Token $T" $BASE/jobs/<other-users-job>/ | $PY -m json.tool
```
**Expected (current behavior)**: `200`. Any authenticated user can read any job. **Documented gap** — object-level perms are intentionally out of scope per [plan.md §5]. If multi-tenant isolation is later required, treat as a bug.

---

## §K — Performance / soak (optional)

### TC-K01 — 100 sequential jobs

Script 100 launches sequentially (wait for each to finish). Track wall time + memory of the Celery worker process.
**Expected**: stable RSS, no leaks. Worker should not exceed ~200 MB resident.

### TC-K02 — Worker restart mid-job

Launch slow.yml. While `running`, `Ctrl-C` the Celery worker.
**Expected**: job is left as `running` in DB (worker didn't get to write final status). Restart worker — task is re-delivered (`acks_late=True`). New run picks up; either succeeds or the lock guard triggers a re-attempt. Confirm DB ends in a terminal state. ✅
**Note**: re-runs of non-idempotent playbooks may have side effects — known risk.

---

## §L — Regression checklist

Quick smoke run after any code change. All five must pass before considering a deploy safe:

- [ ] TC-B01, TC-B03 — auth boundaries
- [ ] TC-D01 — happy path
- [ ] TC-D02 — failure path
- [ ] TC-E01 — concurrency
- [ ] TC-F01 — secrets stay encrypted

If all five green: ship. If any red: stop and triage.
