# Setting up SSH access to remote hosts

How to wire the controller up to a new inventory of managed hosts that require SSH key authentication. Five steps end-to-end: generate keypair, distribute the public key, store the private key as a Credential, define the Inventory, launch a job with the credential attached.

Companion docs:
- [usage.md](usage.md) — controller operator manual.
- [test-cases.md §F](test-cases.md) — credential encryption / materialization test cases.

---

## 1. Generate an SSH key pair

On your workstation:

```bash
ssh-keygen -t ed25519 -C "ansible-controller" -f ~/.ssh/ansible_controller_key -N ""
```

That produces two files:
- `~/.ssh/ansible_controller_key` — the **private** key (stays inside the controller as an encrypted Credential).
- `~/.ssh/ansible_controller_key.pub` — the **public** key (gets distributed to managed hosts).

`-N ""` skips the passphrase. The controller can't be interactively prompted, so the key must be passphraseless. If your security policy requires passphrases, use an SSH agent on the controller host instead (out of scope for this walkthrough).

---

## 2. Distribute the public key to managed hosts

For each managed host:

```bash
ssh-copy-id -i ~/.ssh/ansible_controller_key.pub user@host.example.com
```

Or manually:

```bash
cat ~/.ssh/ansible_controller_key.pub \
  | ssh user@host.example.com 'mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys'
```

**Verify it works before involving the controller**:

```bash
ssh -i ~/.ssh/ansible_controller_key user@host.example.com 'whoami && hostname'
```

If that fails, fix it now — the controller will inherit any auth issue and you'll spend time debugging the wrong layer.

---

## 3. Store the private key as a Credential

Two options. Pick one.

### Option A — Django admin (simpler for one-offs)

1. Open `/admin/core/credential/add/`.
2. **Name**: `managed-hosts-ssh` (any label — but be descriptive; you'll pick it from a list later).
3. **Kind**: `SSH key`.
4. **Secret**: paste the **entire** contents of `~/.ssh/ansible_controller_key`, including the `-----BEGIN OPENSSH PRIVATE KEY-----` / `-----END OPENSSH PRIVATE KEY-----` lines and the trailing newline.
5. **Save**.

The `secret` is encrypted at rest via django-cryptography. On re-open, the field appears blank — that's intentional (leave blank to keep, paste a new value to replace).

### Option B — API (scriptable)

```bash
T=<your-api-token>
BASE=http://192.168.2.155:8000/api/v1

curl -fsS -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/credentials/ \
  -d "$(jq -nc --arg s "$(cat ~/.ssh/ansible_controller_key)" \
            '{name:"managed-hosts-ssh", kind:"ssh_key", secret:$s}')"
# → {"id": 2, "name": "managed-hosts-ssh", "kind": "ssh_key"}
```

Note the returned `id` — you'll need it on every job launch that uses this key. The API response **does not** echo back the `secret` (write-only field).

---

## 4. Define the Inventory

The inventory tells Ansible which hosts to target and which user to log in as. For the controller, the simplest path is a `static` inventory in INI format:

```ini
[webservers]
web1.example.com
web2.example.com

[dbservers]
db1.example.com ansible_port=2222

[all:vars]
ansible_user=deploy
ansible_ssh_common_args='-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null'
```

Key points:

- **`ansible_user`** is the username on the managed host (whatever you added to `authorized_keys` under). Override per-host if it differs across the fleet.
- **`StrictHostKeyChecking=no`** skips the first-time host-key prompt that would otherwise hang the controller forever. Acceptable for trusted internal networks; for stronger security, pre-populate a known_hosts file and mount it into the runner.
- **You do not put `ansible_ssh_private_key_file=` in the inventory.** The controller injects the key into `private_data_dir/env/ssh_key` at run time; ansible-runner finds it automatically.
- Per-host overrides (e.g. non-standard SSH port) sit next to the hostname: `db1.example.com ansible_port=2222 ansible_user=postgres`.

Create it via either path:

### Admin

`/admin/core/inventory/add/` → name=`prod-webservers`, source_type=`Static content`, paste the INI above into `content`, save.

### API

```bash
INV_CONTENT='[webservers]
web1.example.com
web2.example.com

[all:vars]
ansible_user=deploy
ansible_ssh_common_args=-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null'

curl -fsS -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/inventories/ \
  -d "$(jq -nc --arg c "$INV_CONTENT" '{name:"prod-webservers", source_type:"static", content:$c}')"
```

---

## 5. Launch a job that uses the key

The credential is **not** auto-attached to a Project or Inventory — you pass it per-launch via `credential_ids`:

```bash
curl -fsS -H "Authorization: Token $T" -H "Content-Type: application/json" \
  -X POST $BASE/projects/1/launch/ \
  -d '{
    "playbook": "site.yml",
    "inventory_id": 2,
    "credential_ids": [2]
  }'
```

The Celery task will:

1. Look up Credential id `2`.
2. Write its `secret` to `var/runs/<job-id>/env/ssh_key` with mode `0600`.
3. Invoke `ansible-runner`, which automatically uses `env/ssh_key` as the private key for all SSH connections in this run.
4. Wipe the run directory when the job finishes — the key never persists on disk outside the encrypted DB column.

You can also pass multiple credential IDs in one launch (e.g. SSH key + vault password + become password):

```json
{ "playbook": "site.yml", "inventory_id": 2, "credential_ids": [2, 3, 4] }
```

---

## Verify

After the first launch, check the job page or `/log/` endpoint:

```bash
curl -fsS -H "Authorization: Token $T" $BASE/jobs/<id>/log/ | jq -r .stdout | head -30
```

Look for `ok:` against each host (rather than `unreachable=1` in the PLAY RECAP).

### Common failure modes

| Symptom | Cause | Fix |
|---|---|---|
| `Permission denied (publickey)` | Public key not in target's `authorized_keys`, or wrong `ansible_user` | Re-run `ssh-copy-id`; verify `ansible_user` in inventory matches the username under which the key was authorized |
| `Host key verification failed` | `StrictHostKeyChecking` not disabled and host unknown | Add the `ansible_ssh_common_args` line from §4 |
| `Connection timed out` | Firewall, wrong port, or wrong hostname | `nc -zv host 22` from the controller host first |
| `Load key … bad permissions` | Key written with wrong mode (shouldn't happen — runner sets 0600) | During a long-running job, inspect `var/runs/<id>/env/ssh_key` to confirm `-rw-------` |
| `unreachable: true` with `msg: SSH Error` | Network / DNS / wrong hostname | SSH manually from the controller host to verify the path works before blaming Ansible |

---

## Add-on: sudo / become password

If your playbook uses `become: yes` and `sudo` is password-protected on the managed host:

1. Add a second Credential with **kind**=`Become password`, **secret**=the sudo password.
2. Include both credential IDs in `credential_ids` at launch: `[2, 3]`.
3. The runner injects the password into the right ansible-runner prompt regex (`^BECOME password.*:\s*$`).

Most production setups use passwordless sudo for the deploy user (`%deploy ALL=(ALL) NOPASSWD: ALL` in `/etc/sudoers.d/deploy`), in which case you only need the SSH key.

---

## Add-on: per-host SSH key

If different hosts need different keys (different deploy users, different fleets), you can still do this with the current model — each Credential is named, and you pass whichever set of `credential_ids` is right for the launch. The runner writes the *last* SSH key it sees into `env/ssh_key` (see [runner/credentials.py](runner/credentials.py)), so the practical pattern is **one SSH key per Inventory**, with one Credential per fleet. Mix-and-match works at launch time, not at inventory time.

If you need true per-host keys *within a single inventory*, that's outside the current scope — you'd either consolidate to one shared deploy key (recommended) or extend the inventory format to specify `ansible_ssh_private_key_file` per host and mount multiple keys, which the current runner doesn't support without code changes.

---

## Security notes

- The Credential's `secret` is encrypted at rest with the Fernet key in `DJANGO_FERNET_KEY`. **Losing that key is equivalent to losing every stored credential** — back it up alongside the database.
- The `secret` is never returned in any API response. Verify with [test-cases.md TC-C05](test-cases.md).
- The on-disk key file in `var/runs/<id>/env/ssh_key` exists only for the duration of the job and is removed in the runner's `finally` block.
- Anyone with admin access to the controller can read decrypted credentials via `manage.py shell`. Treat controller access as equivalent to having every stored SSH key.
- For prod, mount a real `known_hosts` file instead of disabling `StrictHostKeyChecking` — this prevents a compromised intermediate from MITM'ing the SSH connection.
