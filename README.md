# rivshub-release

An agent skill that upgrades or downgrades Enrigin RivsHub releases on a remote machine over SSH. It targets Enrigin accelerator machines (D10/D20, PCI vendor `1fbd`) with a Debian-family userland.

The skill checks the target first, installs the `rivshub` CLI if it is missing, resolves the requested release, applies it, and verifies the result. RivsHub registers a machine automatically when it detects an accelerator, so no account or activation code is needed.

## Components

| Component | What it is | Restart | sudo |
|---|---|---|---|
| `rivs-sdk` (default) | `all_in_one_*` docker image, 23–30 GB | none | no |
| `rivs-driver` | ECU kernel driver and `erml`/`ersmi` packages | reboot | yes |

## Requirements

- Controller: `python3`, `ssh`, and `sshpass` when using password authentication.
- Target: Debian, Ubuntu, UOS or Kylin; x86_64 or aarch64; an Enrigin accelerator; `curl`; `sudo` for non-root users; `docker` with the login user in the `docker` group for `rivs-sdk`.
- The target must reach `https://rivshub.enrigin.com.cn`.

Pass the SSH password through `RIVSHUB_SSH_PASSWORD` (preferred) or `--password-file`. Use `--identity` for key authentication. A sudo password is only needed when sudo is not passwordless and the user is not root.

## Usage

Plan first. This is read-only apart from installing the CLI when it is missing.

```bash
python3 scripts/rivshub_release.py \
  --host 192.0.2.10 --user ubuntu \
  --component rivs-sdk --version 1.0.5.2-v1 \
  --mode plan
```

Apply. A downgrade needs `--allow-downgrade`; any modifying action needs `--yes`.

```bash
python3 scripts/rivshub_release.py \
  --host 192.0.2.10 --user ubuntu \
  --component rivs-sdk --version 1.0.5.2-v1 \
  --mode apply --allow-downgrade --yes
```

Verify:

```bash
python3 scripts/rivshub_release.py \
  --host 192.0.2.10 --user ubuntu \
  --component rivs-sdk --version 1.0.5.2-v1 \
  --mode verify
```

`--mode all` runs check, install, plan, apply and verify. Use `--json-out report.json` for a machine-readable report.

The apply job runs detached on the target and is polled by the controller, so an SSH disconnect does not stop a long download.

## Install as an agent skill

Claude Code looks for skills under `~/.claude/skills`. Clone or copy this repository there:

```bash
git clone <this-repo> ~/.claude/skills/rivshub-release
```

The skill entry point is `SKILL.md`; the orchestrator is `scripts/rivshub_release.py`.

## Safety

- Show the plan before applying. Downgrades, driver updates and reboots need explicit user confirmation.
- The skill does not run the whole `rivshub` command with sudo. It only escalates for package installation and, when requested, reboot.
- It does not stop customer containers or processes. `--stop-workloads` is limited to ModelHub instances and must be requested by the user.
- Passwords come from environment variables, a password file or an SSH agent. They are not stored in the skill.

## Layout

```
SKILL.md                     skill instructions
scripts/rivshub_release.py   SSH orchestration, planning, apply, verification
references/rivshub-notes.md  RivsHub CLI semantics and observed behavior
```

## License

MIT. See `LICENSE`.
