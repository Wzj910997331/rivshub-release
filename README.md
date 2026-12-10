# rivshub-release

An agent skill that upgrades or downgrades Enrigin RivsHub releases on a remote machine over SSH. It targets Enrigin accelerator machines (D10/D20, PCI vendor `1fbd`) with a Debian-family userland.

The skill checks the target first, installs the `rivshub` CLI if it is missing, resolves the requested release, applies it, and verifies the result. RivsHub registers a machine automatically when it detects an accelerator, so no account or activation code is needed.

## Components

| Component | What it is | Restart | sudo |
|---|---|---|---|
| `rivs-sdk` (default) | `all_in_one_*` docker image, 23–30 GB | none | no |
| `rivs-driver` | ECU kernel driver and `erml`/`ersmi` packages | catalog-dependent (1.0.6.0 reloads the module in place) | yes |

## Requirements

- Controller: `python3`, `ssh`, and `sshpass` when using password authentication.
- Target: Debian, Ubuntu, UOS or Kylin; x86_64 or aarch64; an Enrigin accelerator; `curl`; `sudo` for non-root users; `docker` with the login user in the `docker` group for `rivs-sdk`.
- The target must reach `https://rivshub.enrigin.com.cn` for online modes; `import` works fully offline.

Pass the SSH password through `RIVSHUB_SSH_PASSWORD` (preferred) or `--password-file`. Use `--identity` for key authentication. Driver installs need sudo: supply the password via `--sudo-password`/`RIVSHUB_SUDO_PASSWORD`, or let the skill prompt for it when run in a terminal. In a non-interactive run without a password it stops before applying instead of letting sudo hang on its prompt.

## Usage

Plan first. This is read-only apart from installing the CLI when it is missing. Omit `--version` to pick the newest published release that this machine can install (no blockers). The skill reads the live version list at run time and does not rely on the catalog's `recommended` flag, which can lag behind; if a newer release is blocked here it warns and uses the newest installable one.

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

Driver updates need sudo and `--allow-reboot` to acknowledge the catalog's restart policy. The 1.0.6.0 catalog installs in place, so no reboot happens unless `--reboot` is also given:

```bash
python3 scripts/rivshub_release.py \
  --host 192.0.2.10 --user ubuntu \
  --component rivs-driver --version 1.0.6.0 \
  --mode apply --allow-reboot --yes
```

`--mode all` runs check, install, plan, apply and verify. Use `--json-out report.json` for a machine-readable report.

The apply job runs detached on the target and is polled by the controller, so an SSH disconnect does not stop a long download.

## Offline machines

Customer machines often cannot reach `rivshub.enrigin.com.cn`. Build a bundle on any machine that has network, an Enrigin card and docker:

```bash
python3 scripts/rivshub_release.py --host local \
  --component rivs-sdk --version 1.0.5.2-v1 \
  --mode fetch --output ./offline
```

Copy the resulting `rivshub-update-*.tar` and `RivsHub-CLI_*.deb` to the offline machine, then:

```bash
python3 scripts/rivshub_release.py --host 192.0.2.10 --user ubuntu \
  --mode import --bundle-on-target /data/rivshub-update-rivs-sdk-1.0.5.2-v1-x86_64.tar \
  --yes --allow-downgrade
```

`import` installs the CLI from the bundled deb when needed, runs `rivshub update import` (signature, image ID, tags and layers are verified), applies the release and verifies it. No network access is used. Add `--bundle ./offline/<file>.tar` instead of `--bundle-on-target` to upload it from the controller.

With internet but no accelerator card, `--mode installer` downloads only the public CLI package:

```bash
python3 scripts/rivshub_release.py --host local --mode installer --output ./offline
```

`--host local` runs everything on the current machine without SSH. Every mode prints numbered phases and moving details (pull size, layers, `saving image`, `packing`, `uploading`, `installing image into docker`, elapsed time).

## Install as an agent skill

Claude Code looks for skills under `~/.claude/skills`. Clone or copy this repository there:

```bash
git clone <this-repo> ~/.claude/skills/rivshub-release
```

The skill entry point is `SKILL.md`; the orchestrator is `scripts/rivshub_release.py`.

## Safety

- Show the plan before applying. Downgrades, driver updates and reboots need explicit user confirmation.
- The skill does not run the whole `rivshub` command with sudo. It only escalates for package installation and, when requested, reboot. The driver installer's sudo prompt is answered from `--sudo-password`/`RIVSHUB_SUDO_PASSWORD` or, in a terminal, by prompting the operator.
- It does not stop customer containers or processes. `--stop-workloads` is limited to ModelHub instances and must be requested by the user.
- Passwords come from environment variables, a password file, an SSH agent, or an interactive prompt. They are not stored in the skill, put on a command line, or written to the report.

## Layout

```
SKILL.md                     skill instructions
scripts/rivshub_release.py   SSH orchestration, planning, apply, verification
references/rivshub-notes.md  RivsHub CLI semantics and observed behavior
```

## License

MIT. See `LICENSE`.
