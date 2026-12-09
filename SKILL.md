---
name: rivshub-release
description: Upgrade or downgrade a remote Enrigin (ECU) Debian/Ubuntu machine to a specified RivsHub release version — the rivs-sdk all-in-one container image and/or the rivs-driver ECU driver. Use when asked to install, upgrade, downgrade, roll back, or verify the Enrigin SDK/driver on a machine reachable by IP. The skill discovers the machine environment, installs the rivshub CLI if missing, registers automatically by detecting the accelerator (no customer account needed), resolves the requested release against the published version catalog, applies it (including downgrades), and verifies the result end to end.
license: MIT
---

# RivsHub release upgrade / downgrade

Operate on a **target machine** over SSH. The skill runs on the controller machine and
drives `rivshub` on the target. Nothing is installed on the controller.

## What "release version" means here

| Component | What it actually is | Restart | Needs sudo |
|---|---|---|---|
| `rivs-sdk` (default) | `all_in_one_*` docker image, 23–30 GB | none | no |
| `rivs-driver` | ECU kernel driver + `erml`/`ersmi` debs | **reboot** | yes |

`rivs-sdk` versions look like `1.0.6.0-v1`, `1.0.5.2-v1`, `1.0.5.1-v1`. The published
catalog is fetched by `rivshub update check`; registration is automatic when an Enrigin
accelerator (PCI vendor `1fbd`) is present — **no account, no activation code**.

Public entry point: <https://rivshub.enrigin.com.cn/download> (`install.sh`, desktop/cli deb+rpm).

## Prerequisites

- Controller: `python3`, `ssh` and, for password auth, `sshpass`.
- Target: Linux with a Debian-family userland (`dpkg` + `apt-get`; Ubuntu/Debian/UOS/Kylin
  are accepted, others proceed with a warning), x86_64 or aarch64, an Enrigin accelerator,
  `curl`, `sudo` (if not root), `docker` (for `rivs-sdk`; the user must be in the `docker` group).
- Target must reach `https://rivshub.enrigin.com.cn`.

Pass the SSH password through `RIVSHUB_SSH_PASSWORD` (preferred) or `--password-file`.
Use `--identity` when key auth works. For drivers, also provide the sudo password
(`--sudo-password`/`RIVSHUB_SUDO_PASSWORD`) unless sudo is passwordless or the user is root.

## Workflow

Resolve `SKILL_DIR` to this directory (normally `~/.claude/skills/rivshub-release`).

### 1. Discover + plan (read-only)

```bash
python3 "$SKILL_DIR/scripts/rivshub_release.py" \
  --host 192.0.2.10 --user ubuntu \
  --component rivs-sdk --version 1.0.5.2-v1 \
  --mode plan
```

This prints: OS/arch/kernel, accelerator count, rivshub/docker presence, current
versions, whether the target version is installable here (compat/blockers/requires),
the download size, free disk, and the exact action. It installs the CLI only if it is
missing (still read-only w.r.t. the release). Show the plan to the user.

### 2. Apply

```bash
python3 "$SKILL_DIR/scripts/rivshub_release.py" \
  --host 192.0.2.10 --user ubuntu \
  --component rivs-sdk --version 1.0.5.2-v1 \
  --mode apply --yes
```

- Downgrade (`target < current`) is refused unless `--allow-downgrade` is given.
  Only pass it when the user explicitly asked to downgrade.
- The apply runs detached on the target (downloads survive SSH drops) and is polled.
  A 30 GB image can take tens of minutes.
- Driver apply additionally needs `--allow-reboot` (the skill never reboots by itself
  unless `--reboot` is passed) and, for running ModelHub instances, `--stop-workloads`.

### 3. Verify

```bash
python3 "$SKILL_DIR/scripts/rivshub_release.py" \
  --host 192.0.2.10 --user ubuntu \
  --component rivs-sdk --version 1.0.5.2-v1 \
  --mode verify
```

SDK verification checks the local docker image ID against the published `imageId`, then
runs a smoke container (`/opt/rivs/bin/rivsexec` present and responding). **The docker
image is the source of truth**: `rivshub update status` reports `current` as the newest
image present locally, so after a downgrade it still shows the newer version until that
image is removed. The applied version is confirmed from the job/history record plus the
image ID, not from `status.current`. Driver verification checks `rivshub update status`,
`ersmi -q -d DRIVER`, `modinfo enrigin`, and reports `awaiting-restart` until the
machine reboots.

`--mode all` chains discover → install CLI → check → plan → apply → verify.
Use `--json-out report.json` for a machine-readable report.

## Safety rules

- **Never** run the whole `rivshub` command with `sudo`; it uses the user's
  `~/.config/RivsHub` state and only escalates for the package-install step.
- Show the plan before applying. Ask the user explicitly before a **downgrade**, a
  **driver update**, or anything that needs a **reboot**. Upgrades of `rivs-sdk` are
  non-disruptive to running containers and may proceed after the plan is shown.
- Do not stop customer containers/processes. For driver updates, only `--stop-workloads`
  (ModelHub instances) when the user agrees, and warn that other workloads holding
  `/dev/ecu*` will also need to be stopped.
- The skill refuses when: no accelerator, device revoked, no eligible version,
  blockers present, arch/OS unsupported, `requires` unsatisfied, or insufficient disk.

## Known quirks

- `rivshub update check --json` may print `ignoring the rivs-driver version list:
  invalid version list: rivs-driver: bad downloads` on stderr. The `rivs-driver`
  catalog can be absent from the external channel; `rivs-sdk` still works. Treat
  driver as unavailable (action `local-only`) instead of retrying forever.
- `rivs-sdk` current version is detected from the docker image, so a pre-existing
  image (e.g. copied from another machine) is recognized without download.
- **Downgrade installs the older image alongside the newest one.** The newer image is
  not removed (it may be in use by running containers), so `status.current` keeps
  reporting the newest local image. The applied version is in
  `status.components[].job` and `update history`. To make the older version the only
  one, remove the newer image explicitly after confirming nothing uses it.
- `apply` on an already-current version prints `[]` and exits 0 (idempotent).
- Keep at least ~1.1× the image size free on the **docker root** (`docker info`
  → `Docker Root Dir`), not necessarily `/`.
- After a driver update the component stays `awaiting-restart` until reboot; run
  `rivshub update apply --component rivs-driver` once after reboot to finalize.

## Troubleshooting

| Symptom | Action |
|---|---|
| `onlineAccess.eligible=false` | No Enrigin accelerator detected; online updates need a card. Offline: `rivshub update import <bundle.tar>` then apply. |
| `permission denied ... docker.sock` | Add the user to the `docker` group and re-login. |
| `rivs-driver has no version list` | External driver catalog unavailable; use `rivs-sdk`, or import an offline bundle. |
| Download stalls | The detached job keeps running: check `/tmp/rivshub-apply.{log,err,rc}` on the target. |
| Port 22 refused after reboot | Wait for the host; do not retry in a tight loop. |
