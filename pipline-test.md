# Pipeline build-out plan — stage-by-stage

A sequenced plan for piloting a GitHub Actions pipeline that drives the Ansible controller. Each stage is a self-contained, verifiable increment. **Do not start a stage until the previous one's "Exit criteria" is met.**

Companion docs:
- [example1.md](example1.md) — the *final* pipeline architecture (target state).
- [usage.md](usage.md) — controller operator manual.
- [test-cases.md](test-cases.md) — controller-level test cases.

The goal of this doc is to get there incrementally so you can isolate failures: each stage exercises one new mechanism on top of a known-good base.

---

## Stage 0 — Prerequisites

**Goal**: every external dependency is in place. No new pipeline code yet.

### What to check

- [ ] Controller is reachable from the public internet (or a GitHub-hosted runner can reach it via your VPN / self-hosted runner). Quick test from a non-controller host: `curl https://<controller-host>/admin/login/` returns 200.
- [ ] A GitHub repo exists with at least one playbook. For this plan we'll use `woodez-kubernetes/ansible-test-1` with a `release-dev` branch.
- [ ] The repo has a `site.yml` or `ping.yml` you're willing to run as the very first end-to-end target.
- [ ] A controller service account exists and you have its API token:
  ```bash
  python manage.py shell -c "from django.contrib.auth import get_user_model; get_user_model().objects.create_user(username='ci-github')"
  python manage.py create_token ci-github
  ```
(.venv) Kevins-MacBook-Air:apexkube-automation-master kwood$ python manage.py create_token ci-github
09c38e19b525003b9c41c0bde89be6a78c853371

- [ ] A Project, Inventory, and (if needed) Credentials are configured in the controller admin. Note their IDs.
- [ ] A `localhost` inventory or a staging environment exists you can blast without consequence.

### Exit criteria

You can launch the chosen first-target playbook *manually* via `curl` from your laptop, watch it succeed, and see the Job page render. If you can't do that, **stop**. The CI pipeline only adds more failure modes on top of a working controller.

```bash
T=<token>
BASE=https://<controller>/api/v1
curl -fsS -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/projects/<id>/launch/ \
  -d '{"playbook":"slow.yml","inventory_id":<id>}'
```

```bash
T=<token>
BASE=https://<controller>/api/v1
curl -fsS -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/projects/1/launch/ \
  -d '{"playbook":"slow.yml","inventory_id":1}'
```

---

## Stage 1 — First contact (manual dispatch)

**Goal**: a GitHub Actions workflow that, when manually triggered, posts to the controller and waits for success. Zero gating, zero branching logic — just prove the wire works.

### What to build

`.github/workflows/pipeline-stage1.yml` in the playbook repo:

```yaml
name: stage1-manual-launch
on:
  workflow_dispatch:
    inputs:
      playbook:
        description: "Playbook filename"
        required: true
        default: "ping.yml"

jobs:
  launch:
    runs-on: ubuntu-latest
    steps:
      - name: Launch and poll
        env:
          T: ${{ secrets.ANSIBLE_CONTROLLER_TOKEN }}
          BASE: ${{ vars.ANSIBLE_CONTROLLER_URL }}/api/v1
          PROJECT_ID: ${{ vars.PROJECT_ID_STAGING }}
          INVENTORY_ID: ${{ vars.INVENTORY_ID_STAGING }}
          PLAYBOOK: ${{ github.event.inputs.playbook }}
        run: |
          set -euo pipefail
          BODY=$(jq -nc --arg pb "$PLAYBOOK" --argjson inv "$INVENTORY_ID" \
                       '{playbook:$pb, inventory_id:$inv, credential_ids:[], extra_vars:{}}')
          RESP=$(curl -fsS -H "Authorization: Token $T" -H "Content-Type: application/json" \
                       -X POST "$BASE/projects/$PROJECT_ID/launch/" -d "$BODY")
          JID=$(jq -r .job_id <<<"$RESP")
          echo "::notice::Launched job $JID"
          for i in $(seq 1 120); do
            S=$(curl -fsS -H "Authorization: Token $T" "$BASE/jobs/$JID/" | jq -r .status)
            echo "tick=$i status=$S"
            case "$S" in success|failed|canceled) break;; esac
            sleep 5
          done
          curl -fsS -H "Authorization: Token $T" "$BASE/jobs/$JID/log/" | jq -r .stdout
          [ "$S" = "success" ] || exit 1
```

GitHub repo configuration (one-time, `Settings → Secrets and variables → Actions`):
- **Secret**: `ANSIBLE_CONTROLLER_TOKEN` = the token from Stage 0
- **Variables**: `ANSIBLE_CONTROLLER_URL`, `PROJECT_ID_STAGING`, `INVENTORY_ID_STAGING`

### How to verify

1. GitHub UI → Actions tab → `stage1-manual-launch` → "Run workflow" → keep default `ping.yml`.
2. Watch the workflow log: should show `::notice::Launched job N`, then tick=… status=pending → running → success.
3. Open the controller's `/jobs/<N>/` — same stdout.

### Common pitfalls

| Symptom | Cause | Fix |
|---|---|---|
| `curl: (7) Failed to connect` | Controller unreachable from GH runner | Use a self-hosted runner, or expose controller publicly |
| `401 Invalid token` | Token rotated / wrong | Re-mint, update secret |
| `404 No Project matches` | `PROJECT_ID_STAGING` wrong | Check admin, fix variable |
| Hangs at `pending` forever | Celery worker not running on controller | `systemctl status ansible-controller-worker` (or restart) |

### Exit criteria

- [ ] Manual workflow run completes with green check.
- [ ] Controller Job page shows the same SHA the workflow ran against.
- [ ] You understand which knob to turn for each failure class above.

---

## Stage 2 — PR check (dry-run on PR)

**Goal**: opening a pull request automatically runs the touched playbook(s) in check-mode against staging. The PR's check status reflects pass/fail.

### Pre-reqs

- Stage 1 green.
- Your playbooks tolerate `ansible_check_mode: true` (or you accept that some tasks will error in check mode).
- The repo has a base branch (e.g. `release-dev`) you can PR against.

### What to build

`.github/workflows/pipeline-stage2-pr.yml`:

```yaml
name: stage2-pr-check
on:
  pull_request:
    paths: ['**.yml', '**.yaml']

permissions:
  pull-requests: write
  contents: read

jobs:
  detect-changes:
    runs-on: ubuntu-latest
    outputs:
      playbooks: ${{ steps.detect.outputs.playbooks }}
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }
      - id: detect
        run: |
          PB=$(git diff --name-only origin/${{ github.base_ref }}...HEAD \
               | grep -E '^[^/]+\.ya?ml$' \
               | jq -R . | jq -sc .)
          echo "playbooks=$PB" >> "$GITHUB_OUTPUT"
          echo "Found playbooks: $PB"

  dry-run:
    needs: detect-changes
    if: needs.detect-changes.outputs.playbooks != '[]'
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        playbook: ${{ fromJSON(needs.detect-changes.outputs.playbooks) }}
    steps:
      - name: Launch (check mode)
        env:
          T: ${{ secrets.ANSIBLE_CONTROLLER_TOKEN }}
          BASE: ${{ vars.ANSIBLE_CONTROLLER_URL }}/api/v1
        run: |
          set -euo pipefail
          BODY=$(jq -nc --arg pb "${{ matrix.playbook }}" \
                        --argjson inv ${{ vars.INVENTORY_ID_STAGING }} \
                        '{playbook:$pb, inventory_id:$inv,
                          credential_ids:[],
                          extra_vars:{ansible_check_mode:true,
                                      git_sha:"${{ github.event.pull_request.head.sha }}"}}')
          JID=$(curl -fsS -H "Authorization: Token $T" -H "Content-Type: application/json" \
                       -X POST "$BASE/projects/${{ vars.PROJECT_ID_STAGING }}/launch/" \
                       -d "$BODY" | jq -r .job_id)
          echo "JID=$JID" >> "$GITHUB_ENV"
          for i in $(seq 1 120); do
            S=$(curl -fsS -H "Authorization: Token $T" "$BASE/jobs/$JID/" | jq -r .status)
            case "$S" in success|failed|canceled) break;; esac
            sleep 5
          done
          curl -fsS -H "Authorization: Token $T" "$BASE/jobs/$JID/log/" | jq -r .stdout
          echo "FINAL_STATUS=$S" >> "$GITHUB_ENV"
          [ "$S" = "success" ] || exit 1

      - name: Comment on PR
        if: always()
        uses: peter-evans/create-or-update-comment@v4
        with:
          issue-number: ${{ github.event.pull_request.number }}
          body: |
            **${{ matrix.playbook }}** dry-run → ${{ env.FINAL_STATUS || 'unknown' }}
            Job: ${{ vars.ANSIBLE_CONTROLLER_URL }}/jobs/${{ env.JID }}/
```

### How to verify

1. Open a PR that modifies `ping.yml`.
2. Within ~30s the `stage2-pr-check / dry-run` job should appear in the PR's checks panel.
3. Job runs, posts a comment with the controller Job link. PR check turns green/red.
4. Make a deliberately broken edit (e.g. invalid YAML) and confirm the check fails red.

### Pitfalls

- **Empty matrix error**: if you change only non-`.yml` files, `playbooks=[]` — the `if:` guard skips the dry-run job. That's intentional but check the workflow log to confirm.
- **`ansible_check_mode: true` ignored by playbook**: the controller currently does *not* pass `--check` to `ansible-playbook`. The variable is available to tasks (via `when: not ansible_check_mode | default(false)`), but tasks without that guard still execute. See [example1.md §9.2](example1.md) — until that enhancement, "dry run" requires playbook-side discipline.
- **Comments pile up on long PRs**: the action above creates a new comment each run. Use `peter-evans/find-comment` + update if it gets noisy.

### Exit criteria

- [ ] PR check passes for a known-good change.
- [ ] PR check fails for a deliberately broken change.
- [ ] Comment with controller Job link appears on the PR.

---

## Stage 3 — Auto-deploy staging on merge

**Goal**: merging a PR to `release-dev` automatically deploys to staging (no check mode — real apply).

### Pre-reqs

- Stage 2 green and trusted (you're confident a passing PR is safe to deploy).
- Staging inventory is real but blast-radius-limited (you accept brief breakage).

### What to build

`.github/workflows/pipeline-stage3-staging.yml`:

```yaml
name: stage3-deploy-staging
on:
  push:
    branches: [release-dev]

concurrency:
  group: deploy-staging
  cancel-in-progress: false

jobs:
  deploy:
    runs-on: ubuntu-latest
    environment: staging
    steps:
      - uses: actions/checkout@v4
      - name: Detect changed playbooks
        id: detect
        run: |
          PB=$(git diff --name-only HEAD^ HEAD | grep -E '^[^/]+\.ya?ml$' | jq -R . | jq -sc .)
          [ "$PB" = "[]" ] && PB='["site.yml"]'   # fallback: full site
          echo "playbooks=$PB" >> "$GITHUB_OUTPUT"
      - name: Deploy each
        env:
          T: ${{ secrets.ANSIBLE_CONTROLLER_TOKEN }}
          BASE: ${{ vars.ANSIBLE_CONTROLLER_URL }}/api/v1
        run: |
          set -euo pipefail
          for PB in $(jq -r '.[]' <<<'${{ steps.detect.outputs.playbooks }}'); do
            echo "::group::Deploying $PB"
            JID=$(curl -fsS -H "Authorization: Token $T" -H "Content-Type: application/json" \
                         -X POST "$BASE/projects/${{ vars.PROJECT_ID_STAGING }}/launch/" \
                         -d "$(jq -nc --arg pb "$PB" \
                                       --argjson inv ${{ vars.INVENTORY_ID_STAGING }} \
                                       '{playbook:$pb, inventory_id:$inv, credential_ids:[]}')" \
                  | jq -r .job_id)
            for i in $(seq 1 360); do
              S=$(curl -fsS -H "Authorization: Token $T" "$BASE/jobs/$JID/" | jq -r .status)
              case "$S" in success|failed|canceled) break;; esac; sleep 5
            done
            curl -fsS -H "Authorization: Token $T" "$BASE/jobs/$JID/log/" | jq -r .stdout
            [ "$S" = "success" ] || { echo "::error::$PB → $S (job $JID)"; exit 1; }
            echo "::endgroup::"
          done
```

### How to verify

1. Merge a PR to `release-dev`.
2. `stage3-deploy-staging` fires; workflow log shows each changed playbook launching.
3. Open the controller's `/jobs/?triggered_via=api` filter — should see the new staging job(s).
4. Confirm the actual managed-host state changed (the *real* test — e.g. ssh in and check the package version).
5. **Race-condition test**: merge two PRs back-to-back. Both workflow runs should fire; the `concurrency:` block makes the second one queue behind the first. The controller's per-project Redis lock would *also* serialize them — `concurrency:` is the GH-side complement.

### Pitfalls

- **Wrong inventory wired up**: deploying to prod from a staging workflow is the #1 way to wreck production. Double-check `INVENTORY_ID_STAGING` truly points at a staging inventory. Treat this as a config-audit step every time you onboard a new project.
- **Drift between branch and what was tested**: if commits land on `release-dev` between when the PR check ran and when the deploy fires (e.g. someone else merges first), the deploy may run a *different* SHA than was checked. See [example1.md §9.1](example1.md). For now, accept the small race or add a `concurrency` group on the PR check too.
- **Long playbooks time out**: 360 ticks × 5s = 30 min. If your `site.yml` takes longer, bump the loop count.

### Exit criteria

- [ ] Merge to `release-dev` deploys changed playbooks to staging end-to-end.
- [ ] A deliberately failing playbook fails the workflow (check status red on the merge commit).
- [ ] Two rapid merges serialize correctly — no two workflows running in parallel against the same project.

---

## Stage 4 — Tagged release to prod (with approval gate)

**Goal**: a `v*` tag pushed by a maintainer deploys to prod after a human approves in the GitHub UI.

### Pre-reqs

- Stage 3 green and stable for at least a few staging deploys.
- A prod inventory + credentials configured on the controller (separate from staging).
- A second Project (`*-prod`) on the controller, pinned to `release-prod` (or whatever your prod branch is).

### What to build

1. **GitHub UI**: `Settings → Environments → New environment → production`. Add yourself (or the ops lead) as a **Required reviewer**. Check "Wait timer: 0".

2. `.github/workflows/pipeline-stage4-prod.yml`:

```yaml
name: stage4-deploy-prod
on:
  push:
    tags: ['v*']

concurrency:
  group: deploy-prod
  cancel-in-progress: false

jobs:
  deploy:
    runs-on: ubuntu-latest
    environment: production       # ← required reviewer gate
    steps:
      - uses: actions/checkout@v4
        with: { ref: ${{ github.ref }} }
      - name: Apply site.yml to prod
        env:
          T: ${{ secrets.ANSIBLE_CONTROLLER_TOKEN }}
          BASE: ${{ vars.ANSIBLE_CONTROLLER_URL }}/api/v1
        run: |
          set -euo pipefail
          BODY=$(jq -nc --argjson inv ${{ vars.INVENTORY_ID_PROD }} \
                        --arg tag "${{ github.ref_name }}" \
                        '{playbook:"site.yml", inventory_id:$inv,
                          credential_ids:[${{ vars.VAULT_CREDENTIAL_ID_PROD }}, ${{ vars.SSH_CREDENTIAL_ID_PROD }}],
                          extra_vars:{release_tag:$tag}}')
          JID=$(curl -fsS -H "Authorization: Token $T" -H "Content-Type: application/json" \
                       -X POST "$BASE/projects/${{ vars.PROJECT_ID_PROD }}/launch/" \
                       -d "$BODY" | jq -r .job_id)
          echo "::notice::Prod job $JID — ${{ vars.ANSIBLE_CONTROLLER_URL }}/jobs/$JID/"
          for i in $(seq 1 720); do      # ~1 hour ceiling for prod
            S=$(curl -fsS -H "Authorization: Token $T" "$BASE/jobs/$JID/" | jq -r .status)
            echo "tick=$i status=$S"
            case "$S" in success|failed|canceled) break;; esac; sleep 5
          done
          curl -fsS -H "Authorization: Token $T" "$BASE/jobs/$JID/log/" | jq -r .stdout
          [ "$S" = "success" ] || exit 1
```

### How to verify

1. From `release-dev` (which has been deployed to staging and looks good), tag:
   ```bash
   git tag v0.1.0
   git push --tags
   ```
2. Workflow appears as "Waiting" with an "Approve and run" button. Click Approve.
3. Workflow proceeds; deploy lands on prod. Verify on a managed prod host.
4. Tag a deliberately broken release (e.g. `v0.1.0-bad`) and confirm:
   - The reviewer can still approve (no auto-block).
   - The deploy fails.
   - The release is *not* auto-rolled-back (see Stage 6).

### Pitfalls

- **Reviewer self-approving**: by default a reviewer can approve their own workflow. If that violates your policy, in environment settings check "Prevent self-review".
- **Tag deletion**: deleting `v0.1.0` and re-pushing doesn't trigger the workflow again automatically. Use a fresh tag.
- **Concurrent prod deploys**: `concurrency.cancel-in-progress: false` means the second tag queues, doesn't preempt. That's the right default for prod.

### Exit criteria

- [ ] Tag push pauses for approval.
- [ ] After approval, prod deploy completes and changes are visible on managed hosts.
- [ ] Workflow exits non-zero on a failed deploy.
- [ ] The Job's `git_sha` on the controller matches the tag's commit SHA.

---

## Stage 5 — Feedback loops

**Goal**: surface controller-side results inside GitHub so operators don't have to alt-tab between tools.

### What to build

Pick one or more, in order of impact:

1. **PR comment with deploy summary** (already in Stage 2 for check-mode; copy to Stage 3 for staging deploys too — but post on the merge commit, not the PR).
2. **Commit status check via GitHub Deployments API**. After a deploy, POST `/repos/:owner/:repo/deployments` with `environment=staging|production`, then mark it `success` / `failure`. Shows up under "Deployments" on the repo home.
3. **Slack / chat notification**. Add a final step in stage3/stage4 that calls a webhook with the job result + controller link.

Sample step for option 2:

```yaml
      - name: Create GitHub deployment
        uses: chrnorm/deployment-action@v2
        id: deployment
        with:
          token: ${{ github.token }}
          environment: staging
          ref: ${{ github.sha }}
      - name: Mark deployment status
        if: always()
        uses: chrnorm/deployment-status@v2
        with:
          token: ${{ github.token }}
          state: ${{ job.status == 'success' && 'success' || 'failure' }}
          environment-url: ${{ vars.ANSIBLE_CONTROLLER_URL }}/jobs/${{ env.JID }}/
          deployment-id: ${{ steps.deployment.outputs.deployment_id }}
```

### How to verify

- After a staging deploy, the repo's "Deployments" section shows a green/red entry linking to the controller Job.
- A failing deploy is visible without opening the workflow log.

### Exit criteria

- [ ] Deploy status visible in the repo UI (not just inside Actions tab).
- [ ] At least one notification channel reaches the team without anyone polling.

---

## Stage 6 — Hardening

**Goal**: the pipeline is robust against the failure modes you'll actually hit.

### Work items (independent — do whichever matter)

1. **Auto-timeout in the poll loop**. Stage 1's `for i in $(seq 1 120)` exits the loop after ~10 min, but `[ "$S" = "success" ] || exit 1` then fails because `$S` is `running`. That's correct behavior — confirm it triggers as expected with a stuck job.
2. **Detect controller unavailability separately**. Wrap launch curl in a retry: `curl --retry 3 --retry-delay 5 --retry-connrefused`. A flaky network shouldn't mark a deploy as failed.
3. **Force-clear stale repo cache** when changing a Project's `git_url`. Add a workflow_dispatch maintenance job that hits a controller management endpoint (`POST /api/v1/projects/<id>/clear_cache/`) — **note**: this endpoint doesn't exist yet. Either build it (small change) or document the manual `rm -rf var/repos/project-<id>` runbook.
4. **Rotate `ANSIBLE_CONTROLLER_TOKEN` quarterly**. Add a calendar reminder; runbook in [usage.md §4](usage.md). Use `python manage.py create_token ci-github --rotate` and update the GitHub secret.
5. **Rollback playbook**. Have a separate `rollback.yml` and a `workflow_dispatch` workflow that takes a tag input and re-deploys it to prod. Simpler than trying to make the forward playbook self-revert.
6. **Sentry/error tracking on the controller**. Pipeline failures with no stdout (e.g. a Python traceback from the runner before ansible-runner starts) are hard to debug — pipe controller Celery logs to an aggregator.
7. **Audit-log query**: a `workflow_dispatch` that lists prod deploys in the last 30 days (`GET /api/v1/jobs/?project=<prod-id>&status=success&limit=30`). Useful for change advisory.

### Exit criteria

- [ ] You have a written runbook for the top 5 failure modes (controller down, token expired, lock stuck, repo cache stale, prod playbook hangs).
- [ ] A rollback path exists and has been exercised at least once in a sandbox.

---

## Cross-stage checklist

After all six stages, the following must be true. Treat this as a pre-shipping gate:

- [ ] Stage 1 manual workflow still works (regression smoke).
- [ ] Stage 2 PR check fires on every `.yml` change.
- [ ] Stage 3 deploys to staging exactly once per merge, serialized.
- [ ] Stage 4 requires human approval and uses the immutable tag SHA.
- [ ] Stage 5 surfaces deploy status without opening the Actions tab.
- [ ] Stage 6 runbooks documented in this repo (or linked from it).
- [ ] One end-to-end "developer journey" test: open PR → check passes → merge → staging deploys → tag → prod approval → prod deploys → all observable in GitHub.

If any box is unchecked, you're in dev/test, not production.
