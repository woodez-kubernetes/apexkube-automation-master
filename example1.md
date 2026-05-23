# Example 1 — GitHub Actions release pipeline for Ansible playbooks

A worked example showing how to use the controller's API to drive Ansible playbook releases from a GitHub Actions workflow. The repository in this example: `woodez-kubernetes/ansible-test-1`.

The pipeline is opinionated: **PRs run a check-mode (`--check`) dry-run against staging; merging to `release-dev` deploys to staging; tagging a release (`v*`) deploys to prod.** Adapt the branch / tag names to your conventions.

---

## 1. Goals

1. **Every PR runs the changed playbooks in check mode** against staging inventory, so reviewers see whether the change is mechanically valid before approval.
2. **Merging to `release-dev` deploys to staging automatically** — no human gates after review.
3. **Tagging `v*` deploys to prod** — explicit human action; uses the immutable tag SHA, not a branch tip, so a force-push can't change what got deployed.
4. **A failed run blocks the workflow** so deploy gates (`needs:`) downstream can fence on success.
5. **The PR / commit gets a status check and a comment with a link to the Job page** so the operator can see exactly what ran without leaving GitHub.

Non-goals (deliberate, to keep the example tight):
- Multi-cluster fan-out.
- Approval-gated production runs (use GitHub `environments` with required reviewers if needed).
- Rolling deploys / canaries — encode those in the playbooks themselves.

---

## 2. Architecture

```
┌─────────────┐    push / PR    ┌──────────────┐    POST /launch/   ┌──────────────────┐
│ GitHub repo │ ──────────────► │ GH Actions   │ ─────────────────► │ Ansible          │
│ playbooks/  │                 │  workflow    │                    │ Controller       │
└─────────────┘                 │              │ ◄───── poll ───── │ (Django + Celery)│
                                │              │                    │                  │
                                │              │ ◄───── log ────── │  git clone repo  │
                                └──────────────┘                    │  ansible-runner  │
                                       │                            │  → managed hosts │
                                       ▼                            └──────────────────┘
                            ┌──────────────────┐
                            │ PR comment +     │
                            │ status check w/  │
                            │ link to Job page │
                            └──────────────────┘
```

Key invariants:

- **GitHub Actions never runs `ansible-playbook` itself.** It only POSTs to the controller. This keeps secrets (SSH keys, vault passwords, sudo creds) inside the controller — they never touch the GH runner.
- **The controller clones the same ref the workflow runs on.** The workflow passes the commit SHA as `git_branch` (or via a launch parameter); the controller pins to that SHA before running, so what's tested is what's deployed.

---

## 3. Branching & release model

| Ref pattern | Trigger | Env | Mode | Notes |
|---|---|---|---|---|
| Any PR branch | `pull_request: opened/synchronize` | staging | `--check` | Dry-run; no managed-host changes |
| `release-dev` | `push` | staging | apply | Auto-deploy to staging on merge |
| `v*` tag | `push: tags` | prod | apply | Explicit deploy; protected env |
| `workflow_dispatch` | manual | choose | choose | For backfills / hotfixes |

The controller has **two Project records**, one per environment. Each Project pins to its tracking ref (`release-dev` for staging, `release-prod` for prod). The workflow overrides the ref per-run via the `extra_vars` payload — the controller's `git_sha` field then records exactly what was deployed.

Wait — the controller as built today pins each Project to a fixed `git_branch` (it does `git fetch origin <branch>` then `reset --hard`). To deploy an arbitrary SHA from the workflow, you have two options:

- **(A) One Project per environment, branch follows the env**: workflow waits for the merge to land, then launches. The controller picks up `HEAD` of the env branch. Simple, but you can't deploy an ad-hoc SHA.
- **(B) Extend the runner** to accept an optional `git_ref` per launch, overriding `Project.git_branch`. Recommended for production, but requires a small code change (see §9.1).

This example uses **option (A)** because it works with the controller as-built. §9 describes the small enhancement for (B).

---

## 4. Controller-side setup (one-time)

### 4.1 Service-account user + API token

```bash
python manage.py shell -c "
from django.contrib.auth import get_user_model
get_user_model().objects.create_user(username='ci-github', is_staff=False)
"
python manage.py create_token ci-github
# → copy the token, save to GitHub repo Secrets as ANSIBLE_CONTROLLER_TOKEN
```

### 4.2 Credentials

In `/admin/core/credential/`:
- `gh-deploy-key` (kind=`ssh_key`) — the deploy key for `ansible-test-1.git` (read-only). Set as `scm_credential` on both Projects.
- `prod-ssh-key` (kind=`ssh_key`) — the SSH key the playbooks use to reach managed prod hosts.
- `staging-ssh-key` (kind=`ssh_key`) — same for staging.
- `vault-prod` (kind=`vault_password`) — Ansible Vault password for prod secrets.
- `vault-staging` (kind=`vault_password`) — same for staging.

### 4.3 Projects

| Name | git_url | git_branch | scm_credential |
|---|---|---|---|
| `ansible-test-1-staging` | `git@github.com:woodez-kubernetes/ansible-test-1.git` | `release-dev` | `gh-deploy-key` |
| `ansible-test-1-prod` | `git@github.com:woodez-kubernetes/ansible-test-1.git` | `release-prod` | `gh-deploy-key` |

### 4.4 Inventories

| Name | source_type | content |
|---|---|---|
| `staging` | `file` | `inventory/staging.yml` (path inside the repo) |
| `prod` | `file` | `inventory/prod.yml` |

Record the IDs assigned to each Project and Inventory — you'll plug them into the workflow as repository variables (not secrets — these aren't sensitive).

GitHub repo configuration (`Settings → Secrets and variables → Actions`):

- **Secrets**: `ANSIBLE_CONTROLLER_TOKEN`
- **Variables**:
  - `ANSIBLE_CONTROLLER_URL` = `https://ansible.example.internal`
  - `PROJECT_ID_STAGING`, `PROJECT_ID_PROD`
  - `INVENTORY_ID_STAGING`, `INVENTORY_ID_PROD`
  - `VAULT_CREDENTIAL_ID_STAGING`, `VAULT_CREDENTIAL_ID_PROD`
  - `SSH_CREDENTIAL_ID_STAGING`, `SSH_CREDENTIAL_ID_PROD`

---

## 5. Reusable launch action

Put this composite action in the **playbook repo** at `.github/actions/ansible-controller/action.yml`. It encapsulates launch + poll + log fetch so the per-event workflows stay small.

```yaml
# .github/actions/ansible-controller/action.yml
name: Run on Ansible Controller
description: POST to the controller, poll until terminal, fail on non-success.
inputs:
  controller_url:    { required: true }
  token:             { required: true }
  project_id:        { required: true }
  playbook:          { required: true }
  inventory_id:      { required: true }
  credential_ids:    { required: false, default: "[]" }   # JSON array
  extra_vars:        { required: false, default: "{}" }   # JSON object
  check_mode:        { required: false, default: "false" }
outputs:
  job_id:            { value: ${{ steps.launch.outputs.job_id }} }
  job_url:           { value: ${{ steps.launch.outputs.job_url }} }
  status:            { value: ${{ steps.poll.outputs.status }} }
runs:
  using: composite
  steps:
    - id: launch
      shell: bash
      run: |
        set -euo pipefail
        EXTRA='${{ inputs.extra_vars }}'
        if [ "${{ inputs.check_mode }}" = "true" ]; then
          EXTRA=$(jq -c '. + {ansible_check_mode: true}' <<< "$EXTRA")
        fi
        BODY=$(jq -nc \
          --arg pb "${{ inputs.playbook }}" \
          --argjson inv "${{ inputs.inventory_id }}" \
          --argjson creds '${{ inputs.credential_ids }}' \
          --argjson extra "$EXTRA" \
          '{playbook:$pb, inventory_id:$inv, credential_ids:$creds, extra_vars:$extra}')
        RESP=$(curl -fsS -H "Authorization: Token ${{ inputs.token }}" \
                       -H "Content-Type: application/json" \
                       -X POST "${{ inputs.controller_url }}/api/v1/projects/${{ inputs.project_id }}/launch/" \
                       -d "$BODY")
        JID=$(jq -r .job_id <<<"$RESP")
        echo "job_id=$JID" >> "$GITHUB_OUTPUT"
        echo "job_url=${{ inputs.controller_url }}/jobs/$JID/" >> "$GITHUB_OUTPUT"
        echo "::notice::Launched controller job $JID — ${{ inputs.controller_url }}/jobs/$JID/"
    - id: poll
      shell: bash
      run: |
        set -euo pipefail
        JID=${{ steps.launch.outputs.job_id }}
        for i in $(seq 1 360); do      # ~30 minutes at 5s
          STATUS=$(curl -fsS -H "Authorization: Token ${{ inputs.token }}" \
                              "${{ inputs.controller_url }}/api/v1/jobs/$JID/" \
                   | jq -r .status)
          echo "tick=$i status=$STATUS"
          case "$STATUS" in
            success|failed|canceled) break;;
          esac
          sleep 5
        done
        echo "status=$STATUS" >> "$GITHUB_OUTPUT"
        # Always print the log (success or failure) so it's in the GH Actions log
        curl -fsS -H "Authorization: Token ${{ inputs.token }}" \
                    "${{ inputs.controller_url }}/api/v1/jobs/$JID/log/" \
          | jq -r .stdout
        if [ "$STATUS" != "success" ]; then
          echo "::error::Ansible job $JID ended with status=$STATUS"
          exit 1
        fi
```

---

## 6. Workflow: PR check (dry-run on staging)

```yaml
# .github/workflows/pr-check.yml
name: PR check (ansible dry-run)
on:
  pull_request:
    paths: ['**.yml', '**.yaml', 'inventory/**', 'roles/**', 'group_vars/**']

permissions:
  pull-requests: write    # so we can comment back
  contents: read

jobs:
  detect:
    runs-on: ubuntu-latest
    outputs:
      playbooks: ${{ steps.changed.outputs.playbooks }}
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }
      - id: changed
        run: |
          # Find playbooks (top-level *.yml) touched in this PR.
          PB=$(git diff --name-only origin/${{ github.base_ref }}...HEAD \
               | grep -E '^[^/]+\.ya?ml$' || true)
          echo "playbooks<<EOF" >> "$GITHUB_OUTPUT"
          echo "$PB" >> "$GITHUB_OUTPUT"
          echo "EOF" >> "$GITHUB_OUTPUT"

  dry-run:
    needs: detect
    if: needs.detect.outputs.playbooks != ''
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        playbook: ${{ fromJSON(format('[{0}]', join(split(needs.detect.outputs.playbooks, '\n'), ','))) }}
    steps:
      - uses: actions/checkout@v4
      - id: run
        uses: ./.github/actions/ansible-controller
        with:
          controller_url: ${{ vars.ANSIBLE_CONTROLLER_URL }}
          token:          ${{ secrets.ANSIBLE_CONTROLLER_TOKEN }}
          project_id:     ${{ vars.PROJECT_ID_STAGING }}
          playbook:       ${{ matrix.playbook }}
          inventory_id:   ${{ vars.INVENTORY_ID_STAGING }}
          credential_ids: '[${{ vars.VAULT_CREDENTIAL_ID_STAGING }}, ${{ vars.SSH_CREDENTIAL_ID_STAGING }}]'
          extra_vars:     '{"git_sha":"${{ github.event.pull_request.head.sha }}"}'
          check_mode:     'true'
      - name: Comment on PR
        uses: peter-evans/create-or-update-comment@v4
        with:
          issue-number: ${{ github.event.pull_request.number }}
          body: |
            **Ansible dry-run**: `${{ matrix.playbook }}` against staging — **${{ steps.run.outputs.status }}**
            Controller job: ${{ steps.run.outputs.job_url }}
```

Notes:
- `paths:` filter keeps the workflow from firing on README-only PRs.
- The matrix runs each changed playbook in parallel — `fail-fast: false` lets every result surface, not just the first failure.
- `check_mode: 'true'` adds `ansible_check_mode: true` to extra_vars. The playbooks must opt in via `check_mode: yes` or rely on Ansible's `--check` semantics (the runner doesn't pass `--check` automatically; see §9.2).

---

## 7. Workflow: staging deploy on merge to `release-dev`

```yaml
# .github/workflows/deploy-staging.yml
name: Deploy to staging
on:
  push:
    branches: [release-dev]

concurrency:
  group: deploy-staging   # serialize staging deploys
  cancel-in-progress: false

jobs:
  deploy:
    runs-on: ubuntu-latest
    environment: staging   # adds a deployment record + (optional) reviewer gate
    steps:
      - uses: actions/checkout@v4
      - id: changed
        # Only re-run the playbooks that actually changed in the merge.
        run: |
          PB=$(git diff --name-only HEAD^ HEAD | grep -E '^[^/]+\.ya?ml$' || true)
          [ -z "$PB" ] && PB="site.yml"   # fallback: full site playbook
          echo "playbooks<<EOF" >> "$GITHUB_OUTPUT"
          echo "$PB" >> "$GITHUB_OUTPUT"
          echo "EOF" >> "$GITHUB_OUTPUT"
      - name: Deploy each playbook
        run: |
          while IFS= read -r PB; do
            [ -z "$PB" ] && continue
            echo "::group::Deploying $PB"
            curl -fsS -H "Authorization: Token ${{ secrets.ANSIBLE_CONTROLLER_TOKEN }}" \
                  -H "Content-Type: application/json" \
                  -X POST "${{ vars.ANSIBLE_CONTROLLER_URL }}/api/v1/projects/${{ vars.PROJECT_ID_STAGING }}/launch/" \
                  -d "$(jq -nc --arg pb "$PB" --argjson inv ${{ vars.INVENTORY_ID_STAGING }} \
                                --argjson creds '[${{ vars.VAULT_CREDENTIAL_ID_STAGING }}, ${{ vars.SSH_CREDENTIAL_ID_STAGING }}]' \
                                '{playbook:$pb, inventory_id:$inv, credential_ids:$creds}')"
            echo "::endgroup::"
          done <<< "${{ steps.changed.outputs.playbooks }}"
```

In practice you'd factor this to reuse the composite action from §5 (matrix over playbooks). It's spelled out inline above for clarity.

---

## 8. Workflow: prod deploy on tag

```yaml
# .github/workflows/deploy-prod.yml
name: Deploy to production
on:
  push:
    tags: ['v*']

concurrency:
  group: deploy-prod
  cancel-in-progress: false

jobs:
  deploy:
    runs-on: ubuntu-latest
    environment: production   # configure required reviewers in repo settings
    steps:
      - uses: actions/checkout@v4
        with: { ref: ${{ github.ref }} }
      - name: Apply site.yml to prod
        uses: ./.github/actions/ansible-controller
        with:
          controller_url: ${{ vars.ANSIBLE_CONTROLLER_URL }}
          token:          ${{ secrets.ANSIBLE_CONTROLLER_TOKEN }}
          project_id:     ${{ vars.PROJECT_ID_PROD }}
          playbook:       site.yml
          inventory_id:   ${{ vars.INVENTORY_ID_PROD }}
          credential_ids: '[${{ vars.VAULT_CREDENTIAL_ID_PROD }}, ${{ vars.SSH_CREDENTIAL_ID_PROD }}]'
          extra_vars:     '{"release_tag":"${{ github.ref_name }}"}'
```

The `environment: production` line is what gates this on a required reviewer in `Settings → Environments → production`. Configure that in the GitHub UI; the workflow needs no extra code.

---

## 9. Known gaps / suggested enhancements

These are real limitations of the controller as built today. Document them, decide which you care about, then either accept the constraint or extend the code.

### 9.1 Deploy an arbitrary SHA (not just the branch tip)

**Problem.** The controller pins each Project to a fixed branch (`Project.git_branch`). When the workflow fires, the controller fetches `HEAD` of that branch at job-launch time. If a fast-follower push lands between merge and deploy, the deploy uses the *newer* SHA — not the one the workflow was triggered on.

**Fix (small).** Add a `ref` field to `LaunchSerializer`. If provided, override `Project.git_branch` for that run:

```python
# runner/git_ops.py
def sync_repo(project, ref: str | None = None) -> tuple[Path, str]:
    target = ref or project.git_branch
    ...
    _run(["git", "fetch", "origin", target], cwd=clone_path, env=env)
    _run(["git", "reset", "--hard", f"origin/{target}" if "/" not in target else target], ...)
```

Then the workflow passes `extra_vars` *plus* a `ref: ${{ github.sha }}`. The launch endpoint extracts `ref` and forwards it to `run_job.delay(job.id, ref=ref)`. The Job's `git_sha` already records what actually ran.

This is the single most valuable enhancement for CI integration — without it, every deploy has a small race window.

### 9.2 True `--check` mode

The current runner doesn't translate `ansible_check_mode: true` into `ansible-playbook --check`. Two paths:

- Have the playbook author wrap risky tasks in `when: not ansible_check_mode | default(false)` — works, but easy to forget.
- Extend `runner/tasks.py` to pop a `_check_mode` key out of `extra_vars` and pass `cmdline='--check'` to `ansible_runner.interface.run`. Cleaner, ~5 lines.

### 9.3 PR status check (commit status, not just a comment)

Comments are noisy on busy PRs. Use [`peter-evans/commit-comment`](https://github.com/peter-evans/commit-comment) or the GitHub Deployments API (`POST /repos/:owner/:repo/deployments`) to attach a status check that turns the PR's merge button red on failure. The pr-check workflow already fails the job on non-success, so this is mostly cosmetic — but it makes the signal louder.

### 9.4 Idempotent re-run

If the runner crashes mid-job (Phase K02 in [test-cases.md](test-cases.md)), the workflow's poll loop sees `status=running` indefinitely. Add a max-wait + auto-fail in the composite action (`exit 1` after N ticks). 360 ticks @ 5s = 30 minutes is the current ceiling; tune to your longest playbook.

### 9.5 Rollback

There is no first-class rollback. The pragmatic recipe:

1. Identify the last-good tag from the prod deploys list.
2. `git checkout <last-good-tag> && git tag v$(date +%s)-rollback && git push --tags`.
3. The prod workflow fires on the new tag, redeploying the older code.

For DB-affecting playbooks, encode rollback as an explicit `playbook` (e.g. `rollback.yml`) and dispatch it via `workflow_dispatch`. Don't try to make the forward playbook "self-rolling-back" — it ends in tears.

---

## 10. End-to-end walkthrough

A developer's experience using this pipeline, top to bottom:

1. **Open a PR** modifying `roles/web/tasks/main.yml` and `deploy.yml`. The `pr-check` workflow fires; `deploy.yml` runs in check-mode against staging. The Ansible Controller's job page (linked in the PR comment) shows the diff Ansible *would* make. Reviewer approves.
2. **Merge to `release-dev`.** The `deploy-staging` workflow runs `deploy.yml` for real against the staging inventory. The controller serializes against any in-flight staging job (per-project Redis lock). Job ends `success` in ~3 min. The merge commit's check status goes green.
3. **Tag `v1.4.0` from `release-dev`.** The `deploy-prod` workflow fires but pauses on the `production` environment's required-reviewer gate. An ops lead clicks Approve in the GitHub UI. The workflow proceeds, launches `site.yml` against the prod project. The controller's job page is linked from the workflow run; both the workflow log and the Job's stdout in the controller contain the full Ansible output.
4. **Something breaks.** The workflow exits non-zero; the GitHub deployment is marked `failed`. The operator opens the controller's job page, sees the failing task in the Ansible recap, fixes the playbook, opens another PR.
5. **Audit later.** All runs are queryable: `curl .../api/v1/jobs/?project=2&status=success` for the prod history. `git_sha` on each job ties it back to a specific commit.

---

## 11. Checklist before shipping this pipeline

- [ ] Service-account user + token created; token stored as `ANSIBLE_CONTROLLER_TOKEN` secret.
- [ ] Two Projects + two Inventories + four credentials created in the controller admin.
- [ ] Repository variables populated (IDs, controller URL).
- [ ] `release-dev` and `release-prod` branches exist on the repo.
- [ ] GitHub `environments`: `staging` (auto), `production` (required reviewers).
- [ ] `.github/actions/ansible-controller/action.yml` committed.
- [ ] Three workflow files committed.
- [ ] First end-to-end run done in a sandbox before pointing real traffic at it.
- [ ] (Recommended) Enhancement 9.1 implemented if you care about the SHA-race.

If all boxes check, you have an audited, gated, hands-off Ansible release pipeline whose only secret on the GH side is one API token.
