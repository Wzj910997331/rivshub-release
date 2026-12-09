#!/usr/bin/env python3
"""RivsHub release installer / upgrader / downgrader for Enrigin machines.

Drives `rivshub update` on a target machine over SSH. See SKILL.md for usage.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

SERVER = "https://rivshub.enrigin.com.cn"
INSTALL_SH_URL = f"{SERVER}/install.sh"
APPLY_LOG = "/tmp/rivshub-apply.log"
APPLY_ERR = "/tmp/rivshub-apply.err"
APPLY_RC = "/tmp/rivshub-apply.rc"
APPLY_PID = "/tmp/rivshub-apply.pid"

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_REBOOT_REQUIRED = 3
EXIT_PREFLIGHT = 4
EXIT_CONFIRM = 5
EXIT_TIMEOUT = 6


class SkillError(Exception):
    def __init__(self, message: str, code: int = EXIT_FAIL):
        super().__init__(message)
        self.code = code


class DownloadTimeout(SkillError):
    def __init__(self, message: str):
        super().__init__(message, EXIT_TIMEOUT)


# ---------------------------------------------------------------------------
# JSON / version helpers
# ---------------------------------------------------------------------------

def extract_json(text: str) -> Any:
    """Pull the first JSON value out of CLI output that may have warning prefixes."""
    dec = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch in "{[":
            try:
                value, _ = dec.raw_decode(text[i:])
                return value
            except json.JSONDecodeError:
                continue
    raise ValueError(f"no JSON found in output: {text[:300]!r}")


def version_key(version: str) -> Tuple[int, ...]:
    base = version.split("-", 1)[0]
    parts = []
    for piece in re.split(r"[._]", base):
        m = re.match(r"\d+", piece)
        parts.append(int(m.group(0)) if m else 0)
    return tuple(parts)


def compare_versions(a: str, b: str) -> int:
    ka, kb = version_key(a), version_key(b)
    width = max(len(ka), len(kb))
    ka += (0,) * (width - len(ka))
    kb += (0,) * (width - len(kb))
    return (ka > kb) - (ka < kb)


def satisfies(version: str, constraint: str) -> bool:
    """Very small subset of Debian version constraints: >=, >, <=, <, =, ==."""
    m = re.match(r"\s*(>=|<=|==|=|>|<)\s*(\S+)\s*$", constraint)
    if not m:
        return True
    op, want = m.groups()
    cmp = compare_versions(version, want)
    return {
        ">=": cmp >= 0,
        ">": cmp > 0,
        "<=": cmp <= 0,
        "<": cmp < 0,
        "=": cmp == 0,
        "==": cmp == 0,
    }[op]


def human_bytes(num: Optional[int]) -> str:
    if not num:
        return "unknown"
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    value = float(num)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{num} B"


# ---------------------------------------------------------------------------
# SSH transport
# ---------------------------------------------------------------------------

class Remote:
    def __init__(
        self,
        host: str,
        user: str,
        port: int = 22,
        password: Optional[str] = None,
        identity: Optional[str] = None,
    ):
        self.host = host
        self.user = user
        self.port = port
        self.password = password
        self.identity = identity
        if password and not shutil.which("sshpass"):
            raise SkillError("sshpass is required for password authentication on the controller")

    def _argv(self, tty: bool = False) -> List[str]:
        argv: List[str] = []
        if self.password:
            argv += ["sshpass", "-e"]
        argv += [
            "ssh",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=15",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=4",
            "-o", "LogLevel=ERROR",
            "-p", str(self.port),
        ]
        if not self.password and not self.identity:
            # Let agent/config keys work, but never hang waiting for a password prompt.
            argv += ["-o", "BatchMode=yes"]
        if tty:
            argv.append("-tt")
        if self.identity:
            argv += ["-i", self.identity]
        argv.append(f"{self.user}@{self.host}")
        return argv

    def _env(self) -> Dict[str, str]:
        # Only pass what ssh/sshpass need; never snapshot the full environment.
        keep = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SSH_AUTH_SOCK", "TERM")
        env = {k: os.environ[k] for k in keep if k in os.environ}
        env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
        if self.password:
            env["SSHPASS"] = self.password
        return env

    def run_script(self, script: str, timeout: int = 120) -> subprocess.CompletedProcess:
        argv = self._argv() + ["bash -s"]
        try:
            return subprocess.run(
                argv, input=script, capture_output=True, text=True,
                timeout=timeout, env=self._env(),
            )
        except subprocess.TimeoutExpired as exc:
            raise DownloadTimeout(f"remote command timed out after {timeout}s") from exc

    def run(self, command: str, timeout: int = 120) -> subprocess.CompletedProcess:
        return self.run_script("set -o pipefail\n" + command + "\n", timeout=timeout)

    def run_tty(self, command: str, secret: Optional[str], timeout: int,
                echo: bool = True) -> Tuple[int, str]:
        """Run a command on a pty, answering sudo/password prompts with `secret`."""
        argv = self._argv(tty=True) + ["bash -lc " + shlex.quote(command)]
        proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, env=self._env(), bufsize=0,
        )
        assert proc.stdin and proc.stdout
        output: List[str] = []
        sent = False
        deadline = time.time() + timeout
        prompt_re = re.compile(r"\[sudo\] password|sudo.*password|密码|Password:", re.I)
        while True:
            if time.time() > deadline:
                proc.kill()
                raise DownloadTimeout(f"tty command timed out after {timeout}s")
            chunk = proc.stdout.read1(4096) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)
            if not chunk:
                break
            text = chunk.decode("utf-8", "replace")
            output.append(text)
            if echo:
                sys.stderr.write(text)
                sys.stderr.flush()
            if secret and not sent and prompt_re.search(text):
                proc.stdin.write((secret + "\n").encode())
                proc.stdin.flush()
                sent = True
        rc = proc.wait()
        return rc, "".join(output)


# ---------------------------------------------------------------------------
# Planning model
# ---------------------------------------------------------------------------

@dataclass
class Preflight:
    raw: Dict[str, Any] = field(default_factory=dict)
    os_id: str = ""
    os_version: str = ""
    os_name: str = ""
    arch: str = ""
    kernel: str = ""
    accelerators: int = 0
    ecu_nodes: List[str] = field(default_factory=list)
    rivshub_path: str = ""
    rivshub_version: str = ""
    docker_path: str = ""
    docker_version: str = ""
    docker_root: str = ""
    docker_free: Optional[int] = None
    docker_accessible: bool = False
    is_root: bool = False
    sudo_passwordless: bool = False
    sudo_path: str = ""
    has_dpkg_apt: bool = False
    http_code: str = ""
    packages: Dict[str, str] = field(default_factory=dict)
    images: List[str] = field(default_factory=list)

    @property
    def os_supported(self) -> bool:
        if self.os_id in ("ubuntu", "debian", "uos", "kylin", "neokylin", "deepin"):
            return True
        # install.sh only needs a Debian-family userland (dpkg + apt-get).
        return self.has_dpkg_apt


@dataclass
class Plan:
    component: str
    current: Optional[str]
    target: str
    relation: str
    size: Optional[int]
    restart: str
    requires: Dict[str, str]
    blockers: List[str]
    notes: str
    image: Dict[str, Any] = field(default_factory=dict)
    local_version_meta: Dict[str, Any] = field(default_factory=dict)
    needs_downgrade_flag: bool = False
    free_bytes: Optional[int] = None
    warnings: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Skill runner
# ---------------------------------------------------------------------------

class RivsHubRelease:
    def __init__(self, remote: Remote, args: argparse.Namespace):
        self.r = remote
        self.args = args
        self.report: Dict[str, Any] = {
            "host": f"{remote.user}@{remote.host}",
            "component": args.component,
            "requestedVersion": args.version,
            "startedAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        self.pre: Optional[Preflight] = None
        self.check: Optional[Dict[str, Any]] = None
        self.plan: Optional[Plan] = None
        self.catalogs: Dict[str, Any] = {}

    # -- logging ------------------------------------------------------------

    def info(self, msg: str) -> None:
        print(msg, flush=True)

    def warn(self, msg: str) -> None:
        print(f"WARN: {msg}", file=sys.stderr, flush=True)

    def step(self, title: str) -> None:
        self.info("")
        self.info(f"== {title} ==")

    # -- 1. discovery -------------------------------------------------------

    def discover(self) -> Preflight:
        self.step("Environment discovery")
        script = r"""
set +e
echo "uname=$(uname -s 2>/dev/null)"
echo "arch=$(uname -m 2>/dev/null)"
echo "kernel=$(uname -r 2>/dev/null)"
if [ -r /etc/os-release ]; then . /etc/os-release; fi
echo "os_id=${ID:-}"
echo "os_version=${VERSION_ID:-}"
echo "os_name=${PRETTY_NAME:-}"
echo "rivshub_path=$(command -v rivshub 2>/dev/null)"
echo "rivshub_version=$(rivshub --version 2>/dev/null | head -1)"
echo "docker_path=$(command -v docker 2>/dev/null)"
echo "docker_version=$(docker info --format '{{.ServerVersion}}' 2>/dev/null)"
echo "docker_root=$(docker info --format '{{.DockerRootDir}}' 2>/dev/null)"
echo "is_root=$([ "$(id -u)" = 0 ] && echo 1 || echo 0)"
echo "sudo_path=$(command -v sudo 2>/dev/null)"
echo "has_dpkg_apt=$([ -n "$(command -v dpkg 2>/dev/null)" ] && [ -n "$(command -v apt-get 2>/dev/null)" ] && echo 1 || echo 0)"
sudo -n true >/dev/null 2>&1 && echo "sudo_nopass=1" || echo "sudo_nopass=0"
echo "http_code=$(curl -sS -m 12 -o /dev/null -w '%{http_code}' https://rivshub.enrigin.com.cn/api/public/downloads 2>/dev/null)"
echo "accelerators=$(lspci -nn 2>/dev/null | grep -ci '1fbd:')"
echo "ecu_nodes=$(ls -1 /dev/ecu* 2>/dev/null | tr '\n' ',')"
echo "packages_begin"
dpkg-query -W -f='${Package}=${Version}\n' erml ersmi hlsmi rivshub-cli 2>/dev/null
echo "packages_end"
echo "images_begin"
docker images --format '{{.Repository}}:{{.Tag}}|{{.ID}}' 2>/dev/null | grep -i all_in_one
echo "images_end"
"""
        cp = self.r.run_script(script, timeout=90)
        lines = cp.stdout.splitlines()
        pre = Preflight()
        packages: Dict[str, str] = {}
        images: List[str] = []
        section = ""
        for line in lines:
            if line == "packages_begin":
                section = "packages"; continue
            if line == "packages_end":
                section = ""; continue
            if line == "images_begin":
                section = "images"; continue
            if line == "images_end":
                section = ""; continue
            if section == "packages" and "=" in line:
                name, ver = line.split("=", 1)
                packages[name] = ver
                continue
            if section == "images" and line.strip():
                images.append(line.strip())
                continue
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key == "uname" and value != "Linux":
                raise SkillError(f"target is not Linux ({value})", EXIT_PREFLIGHT)
            if key in {
                "os_id", "os_version", "os_name", "arch", "kernel",
                "rivshub_path", "rivshub_version", "docker_path",
                "docker_version", "docker_root", "http_code",
            }:
                setattr(pre, key, value)
            elif key == "accelerators":
                try:
                    pre.accelerators = int(value or 0)
                except ValueError:
                    pre.accelerators = 0
            elif key == "is_root":
                pre.is_root = value == "1"
            elif key == "sudo_path":
                pre.sudo_path = value
            elif key == "has_dpkg_apt":
                pre.has_dpkg_apt = value == "1"
            elif key == "sudo_nopass":
                pre.sudo_passwordless = value == "1"
            elif key == "ecu_nodes":
                pre.ecu_nodes = [x for x in value.split(",") if x]
        pre.packages = packages
        pre.images = images
        pre.docker_accessible = bool(pre.docker_version)
        if pre.docker_root:
            df = self.r.run(
                f"df -B1 --output=avail {shlex.quote(pre.docker_root)} 2>/dev/null | tail -1"
            )
            try:
                pre.docker_free = int(df.stdout.strip())
            except ValueError:
                pre.docker_free = None
        pre.raw = {
            "os": pre.os_name, "arch": pre.arch, "kernel": pre.kernel,
            "accelerators": pre.accelerators, "ecuNodes": pre.ecu_nodes,
            "rivshub": pre.rivshub_version or None,
            "docker": pre.docker_version or None, "dockerRoot": pre.docker_root,
            "dockerFree": pre.docker_free, "packages": pre.packages,
            "images": pre.images, "networkHttp": pre.http_code,
            "sudoPasswordless": pre.sudo_passwordless, "isRoot": pre.is_root,
            "sudoPath": pre.sudo_path, "debianFamily": pre.has_dpkg_apt,
        }
        self.pre = pre
        self.report["environment"] = pre.raw

        accel_note = pre.accelerators or len(pre.ecu_nodes)
        self.info(f"target      : {self.r.user}@{self.r.host}")
        self.info(f"os          : {pre.os_name or pre.os_id} {pre.os_version} ({pre.arch}, kernel {pre.kernel})")
        self.info(f"accelerator : {pre.accelerators} PCI device(s) 1fbd, {len(pre.ecu_nodes)} /dev/ecu node(s)")
        self.info(f"rivshub     : {pre.rivshub_version or 'NOT INSTALLED'}")
        self.info(f"docker      : {pre.docker_version or 'NOT FOUND'}  root={pre.docker_root or '-'}  free={human_bytes(pre.docker_free)}")
        for name, ver in sorted(pre.packages.items()):
            self.info(f"package     : {name} {ver}")
        for img in pre.images:
            self.info(f"image       : {img}")

        if not pre.os_supported:
            raise SkillError(
                f"unsupported OS '{pre.os_id} {pre.os_version}': rivshub install needs a "
                "Debian-family userland (dpkg + apt-get) or Ubuntu/Debian",
                EXIT_PREFLIGHT,
            )
        if pre.os_id not in ("ubuntu", "debian"):
            self.warn(
                f"OS '{pre.os_id} {pre.os_version}' is not Ubuntu/Debian; proceeding as a "
                "Debian-family system (dpkg + apt-get detected)"
            )
        if pre.arch not in ("x86_64", "aarch64"):
            raise SkillError(f"unsupported architecture {pre.arch}", EXIT_PREFLIGHT)
        if not accel_note:
            raise SkillError(
                "no Enrigin accelerator found (PCI vendor 1fbd / /dev/ecu*); "
                "online updates require a card — use an offline bundle via "
                "`rivshub update import <bundle.tar>`",
                EXIT_PREFLIGHT,
            )
        if pre.http_code != "200":
            raise SkillError(
                f"target cannot reach {SERVER} (HTTP {pre.http_code})", EXIT_PREFLIGHT
            )
        if self.args.component == "rivs-sdk":
            if not pre.docker_path:
                raise SkillError("docker is required for rivs-sdk but was not found", EXIT_PREFLIGHT)
            if not pre.docker_accessible:
                raise SkillError(
                    "cannot talk to the docker daemon as this user "
                    "(add the user to the docker group and re-login)", EXIT_PREFLIGHT
                )
        return pre

    # -- 2. rivshub CLI -----------------------------------------------------

    def ensure_rivshub(self) -> None:
        pre = self.pre
        assert pre
        if pre.rivshub_path:
            return
        if self.args.no_install:
            raise SkillError("rivshub is not installed and --no-install was given", EXIT_PREFLIGHT)
        self.step("Installing rivshub CLI")
        if not (pre.is_root or pre.sudo_passwordless or self.args.sudo_password):
            missing = "" if pre.sudo_path else " (sudo is not installed on the target)"
            raise SkillError(
                "rivshub is missing and installing it needs sudo; provide "
                "--sudo-password/RIVSHUB_SUDO_PASSWORD or configure passwordless sudo"
                + missing,
                EXIT_PREFLIGHT,
            )
        sudo_pw = self.args.sudo_password
        download = f"""
set -e
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
curl -fsSL --retry 3 --connect-timeout 20 -o /tmp/rivshub-install.sh {INSTALL_SH_URL}
"""
        dl = self.r.run_script(download, timeout=120)
        if dl.returncode != 0:
            raise SkillError(
                "failed to download the rivshub installer:\n" + (dl.stderr or dl.stdout)[-3000:],
                EXIT_PREFLIGHT,
            )
        env_prefix = "DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a "
        if pre.is_root:
            cp = self.r.run_script(env_prefix + "bash /tmp/rivshub-install.sh cli", timeout=420)
            rc, out = cp.returncode, (cp.stderr or cp.stdout)
        elif pre.sudo_passwordless:
            cp = self.r.run_script(env_prefix + "sudo -n bash /tmp/rivshub-install.sh cli", timeout=420)
            rc, out = cp.returncode, (cp.stderr or cp.stdout)
        else:
            # Answer the sudo prompt on a pty instead of piping the password to sudo.
            rc, out = self.r.run_tty(
                env_prefix + "sudo bash /tmp/rivshub-install.sh cli", sudo_pw, 420
            )
        if rc != 0:
            raise SkillError(
                "rivshub CLI installation failed:\n" + (out or "")[-3000:],
                EXIT_PREFLIGHT,
            )
        verify = self.r.run("command -v rivshub && rivshub --version", timeout=30)
        if verify.returncode != 0:
            raise SkillError("rivshub installation did not produce a working CLI", EXIT_PREFLIGHT)
        pre.rivshub_path = verify.stdout.splitlines()[0].strip()
        pre.rivshub_version = verify.stdout.splitlines()[-1].strip()
        self.info(f"installed rivshub {pre.rivshub_version} at {pre.rivshub_path}")

    # -- 3. registration / check -------------------------------------------

    def run_check(self) -> Dict[str, Any]:
        self.step("Registration and release check")
        cp = self.r.run("rivshub update check --json", timeout=240)
        combined = (cp.stdout or "") + "\n" + (cp.stderr or "")
        try:
            data = extract_json(combined)
        except ValueError:
            raise SkillError(
                "`rivshub update check --json` returned no JSON:\n" + combined[-3000:]
            )
        if not isinstance(data, dict):
            raise SkillError(f"unexpected check output: {data!r}")
        self.check = data
        self.report["check"] = {
            "activated": data.get("activated"),
            "revoked": data.get("revoked"),
            "deviceId": (data.get("device") or {}).get("deviceId"),
            "channel": (data.get("device") or {}).get("channel"),
            "releaseId": (data.get("release") or {}).get("releaseId"),
            "checkedAt": data.get("checkedAt"),
        }
        online = data.get("onlineAccess") or {}
        if data.get("revoked"):
            raise SkillError("this machine's device registration is revoked", EXIT_PREFLIGHT)
        if data.get("activated") is not True:
            raise SkillError(
                "device could not be activated for online updates (no eligible accelerator?)",
                EXIT_PREFLIGHT,
            )
        if online.get("eligible") is False:
            raise SkillError(
                "onlineAccess.eligible=false: online updates are not available on this machine",
                EXIT_PREFLIGHT,
            )
        device = data.get("device") or {}
        self.info(f"device      : {device.get('deviceId')} channel={device.get('channel')} (auto-registered)")
        release = data.get("release") or {}
        self.info(f"release     : {release.get('releaseId')} {release.get('notes', '')}")
        self.load_state_catalogs()
        return data

    def load_state_catalogs(self) -> None:
        """Read the richer catalog (image ids, requires, sizes) from rivshub state."""
        cp = self.r.run(
            "cat ~/.config/RivsHub/update/state.json 2>/dev/null || true", timeout=60
        )
        try:
            state = extract_json(cp.stdout)
        except ValueError:
            self.catalogs = {}
            return
        catalogs = state.get("catalogs") or {}
        parsed: Dict[str, Any] = {}
        for name, entry in catalogs.items():
            manifest = entry.get("manifest") if isinstance(entry, dict) else None
            if isinstance(manifest, str):
                try:
                    manifest = json.loads(manifest)
                except json.JSONDecodeError:
                    continue
            if isinstance(manifest, dict):
                parsed[name] = manifest
        self.catalogs = parsed

    # -- 4. plan ------------------------------------------------------------

    def _component_entry(self) -> Optional[Dict[str, Any]]:
        assert self.check
        for comp in self.check.get("components") or []:
            if comp.get("id") == self.args.component:
                return comp
        return None

    def _version_list(self) -> List[Dict[str, Any]]:
        comp = self._component_entry()
        if comp and comp.get("versions"):
            return comp["versions"]
        cp = self.r.run(
            f"rivshub update versions {shlex.quote(self.args.component)} --json", timeout=120
        )
        if cp.returncode != 0 or "no version list" in (cp.stdout + cp.stderr):
            lines = [
                line.strip() for line in (cp.stderr + "\n" + cp.stdout).splitlines()
                if line.strip()
            ]
            interesting = [
                line for line in lines
                if "version list" in line.lower() or "bad downloads" in line.lower()
            ]
            detail = interesting[0] if interesting else (lines[0] if lines else "")
            raise SkillError(
                f"{self.args.component} has no installable version list on this machine"
                + (f": {detail}" if detail else "")
                + "\n(the external channel may not publish this component; use rivs-sdk "
                  "or an offline bundle)"
            )
        try:
            data = extract_json(cp.stdout)
        except ValueError:
            raise SkillError("could not parse `rivshub update versions` output")
        if not isinstance(data, list):
            raise SkillError(f"unexpected versions output: {data!r}")
        return data

    def _catalog_meta(self, version: str) -> Dict[str, Any]:
        manifest = self.catalogs.get(self.args.component) or {}
        for entry in manifest.get("versions") or []:
            comp = entry.get("component") or {}
            if comp.get("version") == version:
                return comp
        return {}

    def build_plan(self) -> Plan:
        self.step("Resolving release")
        assert self.check
        comp = self._component_entry()
        if comp is None:
            raise SkillError(f"component {self.args.component} is unknown to this release")
        current = comp.get("current")
        versions = self._version_list()
        if not versions:
            raise SkillError("version catalog is empty")

        requested = self.args.version
        if requested:
            exact = [v for v in versions if v.get("version") == requested]
            if not exact:
                base = [v for v in versions
                        if v.get("version", "").split("-")[0] == requested.split("-")[0]]
                if len(base) == 1:
                    exact = base
            if not exact:
                available = ", ".join(v.get("version", "?") for v in versions)
                raise SkillError(
                    f"version {requested} is not published for {self.args.component}; "
                    f"available: {available}"
                )
            chosen = exact[0]
        else:
            chosen = next((v for v in versions if v.get("recommended")), None)
            if chosen is None:
                chosen = max(versions, key=lambda v: version_key(v.get("version", "0")))
        target = chosen["version"]
        meta = self._catalog_meta(target)

        relation = chosen.get("relation")
        if not relation:
            relation = (
                "current" if current == target else
                ("upgrade" if current and compare_versions(target, current) > 0 else "downgrade")
            )
        if relation == "installed":
            # The image is already present locally; treat it as available.
            relation = "current"
        direction = compare_versions(target, current) if current else 1
        if current and direction < 0 and relation not in ("current", "downgrade"):
            relation = "downgrade"

        blockers = chosen.get("blockers") or []
        requires = meta.get("requires") or {}
        compat = meta.get("compat") or {}
        image = meta.get("image") or {}
        install = meta.get("install") or {}
        restart = install.get("restart") or comp.get("restart") or "none"

        size = image.get("size")
        if size is None:
            downloads = meta.get("downloads") or []
            if downloads:
                size = sum(int(d.get("size") or 0) for d in downloads)
        free = self.pre.docker_free if self.args.component == "rivs-sdk" else None

        warnings: List[str] = []
        if blockers:
            raise SkillError(
                f"{target} cannot be installed on this machine: " + "; ".join(map(str, blockers))
            )
        arch = compat.get("arch")
        if arch and self.pre.arch not in arch:
            raise SkillError(
                f"{target} does not support architecture {self.pre.arch} (supported: {', '.join(arch)})"
            )
        current_map = {c.get("id"): c.get("current") for c in self.check.get("components") or []}
        local_driver = current_map.get("rivs-driver") or self.pre.packages.get("erml")
        for dep, constraint in requires.items():
            have = current_map.get(dep)
            if not have:
                raise SkillError(f"{target} requires {dep} {constraint}, but {dep} is not installed")
            if not satisfies(have, constraint):
                raise SkillError(f"{target} requires {dep} {constraint}; this machine has {have}")
        if size and free is not None and free < size * 1.1:
            raise SkillError(
                f"insufficient space on docker root {self.pre.docker_root}: "
                f"need ~{human_bytes(int(size * 1.1))}, have {human_bytes(free)}"
            )
        if self.args.component == "rivs-driver" and restart in ("reboot", "system"):
            warnings.append("driver update requires a reboot; the component stays awaiting-restart until then")
        if relation == "downgrade" and not self.args.allow_downgrade:
            warnings.append(
                f"{target} is older than the installed {current}; apply will refuse "
                "without --allow-downgrade"
            )

        plan = Plan(
            component=self.args.component,
            current=current,
            target=target,
            relation=relation,
            size=size,
            restart=restart,
            requires=requires,
            blockers=blockers,
            notes=chosen.get("notes") or "",
            image=image,
            local_version_meta=meta,
            needs_downgrade_flag=(relation == "downgrade"),
            free_bytes=free,
            warnings=warnings,
        )
        self.plan = plan
        self.report["plan"] = {
            "component": plan.component,
            "current": plan.current,
            "target": plan.target,
            "relation": plan.relation,
            "size": plan.size,
            "sizeHuman": human_bytes(plan.size),
            "restart": plan.restart,
            "requires": plan.requires,
            "image": {
                "localName": plan.image.get("localName"),
                "imageId": plan.image.get("imageId"),
                "repository": plan.image.get("repository"),
            } if plan.image else {},
            "warnings": plan.warnings,
        }

        self.info(f"component   : {plan.component}")
        self.info(f"installed   : {plan.current or 'not installed'}")
        self.info(f"target      : {plan.target}  ({plan.relation})")
        if plan.relation == "current":
            self.info("download    : not needed (already present locally)")
        elif plan.size:
            self.info(f"download    : {human_bytes(plan.size)}")
        if plan.requires:
            self.info(f"requires    : " + ", ".join(f"{k} {v}" for k, v in plan.requires.items()))
        self.info(f"restart     : {plan.restart}")
        if plan.image:
            self.info(f"image       : {plan.image.get('localName')}  {plan.image.get('imageId')}")
        for w in plan.warnings:
            self.warn(w)
        return plan

    # -- 5. apply -----------------------------------------------------------

    def _apply_command(self) -> str:
        assert self.plan
        parts = [
            "rivshub", "update", "apply",
            "--component", self.plan.component,
            "--version", self.plan.target,
            "--json",
        ]
        if self.args.allow_downgrade or self.plan.needs_downgrade_flag:
            parts.append("--allow-downgrade")
        if self.args.component == "rivs-driver" and self.args.stop_workloads:
            parts.append("--stop-workloads")
        return " ".join(shlex.quote(p) for p in parts)

    def apply(self) -> Dict[str, Any]:
        assert self.plan and self.pre
        if not self.args.yes:
            raise SkillError(
                "refusing to modify the machine without --yes (run --mode plan first, "
                "show it to the user, then apply)",
                EXIT_CONFIRM,
            )
        if self.plan.relation == "current":
            self.info("target version is already installed; apply is a no-op")
            self.report["apply"] = {"skipped": True, "reason": "already current"}
            return {"skipped": True}
        if self.plan.relation == "downgrade" and not self.args.allow_downgrade:
            raise SkillError("downgrade requires --allow-downgrade", EXIT_CONFIRM)
        if self.args.component == "rivs-driver" and not self.args.allow_reboot:
            raise SkillError(
                "driver updates need a reboot; re-run with --allow-reboot "
                "(nothing is rebooted automatically)",
                EXIT_CONFIRM,
            )

        self.step("Applying release")
        cmd = self._apply_command()
        self.info(f"command     : {cmd}")
        use_tty = (
            self.args.component == "rivs-driver"
            and not self.pre.is_root
            and not self.pre.sudo_passwordless
        )
        if use_tty:
            rc, out = self.r.run_tty(cmd, self.args.sudo_password, self.args.timeout)
            self.report["apply"] = {"rc": rc, "outputTail": out[-4000:]}
            if rc != 0:
                raise SkillError(f"apply failed (rc={rc}):\n{out[-3000:]}")
            return {"rc": rc}

        inner = f"{cmd}; echo $? > {APPLY_RC}"
        script = f"""
set +e
rm -f {APPLY_LOG} {APPLY_ERR} {APPLY_RC} {APPLY_PID}
setsid nohup bash -c {shlex.quote(inner)} > {APPLY_LOG} 2> {APPLY_ERR} < /dev/null &
echo $! > {APPLY_PID}
echo STARTED
"""
        cp = self.r.run_script(script, timeout=60)
        if "STARTED" not in cp.stdout:
            raise SkillError("could not start the apply job:\n" + (cp.stderr or cp.stdout)[-2000:])
        return self._poll_apply()

    def _poll_apply(self) -> Dict[str, Any]:
        assert self.plan
        deadline = time.time() + self.args.timeout
        last_tail = ""
        last_tick = 0.0
        start = time.time()
        while True:
            probe = f"""
if [ -f {APPLY_RC} ]; then echo "RC=$(cat {APPLY_RC})"; else echo "RC=RUNNING"; fi
echo "PID=$(cat {APPLY_PID} 2>/dev/null)"
echo "FREE=$(df -B1 --output=avail {shlex.quote(self.pre.docker_root or '/')} 2>/dev/null | tail -1)"
echo "TAIL_BEGIN"
tail -n 2 {APPLY_ERR} 2>/dev/null
echo "TAIL_END"
"""
            cp = self.r.run_script(probe, timeout=30)
            text = cp.stdout
            rc = None
            pid = ""
            free = None
            tail = ""
            if "TAIL_BEGIN" in text and "TAIL_END" in text:
                head, _, rest = text.partition("TAIL_BEGIN")
                tail = rest.split("TAIL_END", 1)[0].strip()
                for line in head.splitlines():
                    if line.startswith("RC="):
                        val = line[3:].strip()
                        rc = None if val == "RUNNING" else int(val)
                    elif line.startswith("PID="):
                        pid = line[4:].strip()
                    elif line.startswith("FREE="):
                        try:
                            free = int(line[5:].strip())
                        except ValueError:
                            free = None
            elapsed = int(time.time() - start)
            if tail and tail != last_tail:
                for line in tail.splitlines()[-2:]:
                    self.info(f"[{elapsed:5d}s] {line}")
                last_tail = tail
            elif time.time() - last_tick > 30:
                self.info(f"[{elapsed:5d}s] running (pid {pid}, free {human_bytes(free)})")
            last_tick = time.time()

            if rc is not None:
                log = self.r.run(f"cat {APPLY_LOG} 2>/dev/null || true", timeout=60).stdout
                err = self.r.run(f"tail -n 80 {APPLY_ERR} 2>/dev/null || true", timeout=60).stdout
                result: Dict[str, Any] = {"rc": rc, "stdout": log[-4000:], "stderrTail": err[-4000:]}
                self.report["apply"] = result
                if rc != 0:
                    raise SkillError(
                        f"apply failed (rc={rc}). Last output:\n{(err or log)[-3000:]}"
                    )
                try:
                    parsed = extract_json(log)
                    self.info(f"result      : {json.dumps(parsed, ensure_ascii=False)[:500]}")
                except ValueError:
                    pass
                return result
            if time.time() > deadline:
                raise DownloadTimeout(
                    f"apply is still running after {self.args.timeout}s on the target "
                    f"(pid {pid}); it keeps running detached. Progress: {APPLY_ERR}"
                )
            time.sleep(self.args.poll_interval)

    # -- 6. verify ----------------------------------------------------------

    def verify(self) -> Dict[str, Any]:
        self.step("Verification")
        status_cp = self.r.run("rivshub update status --json", timeout=120)
        try:
            status = extract_json(status_cp.stdout + "\n" + status_cp.stderr)
        except ValueError:
            raise SkillError("could not parse `rivshub update status --json`")
        comp = next((c for c in status.get("components") or []
                     if c.get("id") == self.args.component), None)
        if comp is None:
            raise SkillError(f"component {self.args.component} missing from status")
        current = comp.get("current")
        action = comp.get("action")
        target = self.plan.target if self.plan else self.args.version
        if not target:
            raise SkillError("no target version to verify")

        history: List[Dict[str, Any]] = []
        hist_cp = self.r.run("rivshub update history --json", timeout=60)
        try:
            parsed_hist = extract_json(hist_cp.stdout)
            if isinstance(parsed_hist, list):
                history = parsed_hist
        except ValueError:
            pass
        job = comp.get("job") or {}
        job_ok = job.get("state") == "done" and job.get("version") == target
        history_ok = any(
            h.get("component") == self.args.component
            and h.get("to") == target
            and h.get("result") == "success"
            for h in history
        )
        status_matches = current == target
        # An SDK "downgrade" installs the older image alongside the newest one, so
        # status.current keeps reporting the newest local image. The applied result is
        # recorded in job/history and, above all, in the docker image itself.
        installed_target = status_matches or job_ok or history_ok
        result: Dict[str, Any] = {
            "component": self.args.component,
            "current": current,
            "target": target,
            "action": action,
            "jobState": job.get("state"),
            "jobVersion": job.get("version"),
            "historySuccess": history_ok,
            "versionMatches": installed_target,
        }
        self.info(f"status      : current(newest local)={current} target={target} action={action}")
        if current and target and current != target:
            self.info(f"job/history : {job.get('state')}/{job.get('version')} "
                      f"historySuccess={history_ok}")

        if self.args.component == "rivs-sdk":
            result.update(self._verify_image(target))
            result["imageVerified"] = True
        else:
            result.update(self._verify_driver(current, action))
        self.report["verify"] = result

        if self.args.component == "rivs-sdk":
            if not installed_target and not result.get("imageVerified"):
                raise SkillError(
                    f"verification failed: {target} is neither reported installed nor "
                    f"present as an image (status current={current})"
                )
        elif not status_matches and action != "awaiting-restart":
            raise SkillError(
                f"verification failed: expected {target}, machine reports {current} ({action})"
            )
        return result

    def _image_meta(self, version: str) -> Dict[str, Any]:
        meta = self._catalog_meta(version)
        return meta.get("image") or {}

    def _verify_image(self, version: str) -> Dict[str, Any]:
        img = self._image_meta(version)
        local = img.get("localName") or (
            "all_in_one_x86_image_riversyncle_" + version.split("-")[0].replace(".", "_") + ":v1"
        )
        expected_id = img.get("imageId")
        inspect = self.r.run(
            f"docker image inspect {shlex.quote(local)} "
            "--format '{{.Id}}|{{json .RepoTags}}|{{.Size}}'", timeout=60
        )
        if inspect.returncode != 0:
            raise SkillError(
                f"docker image {local} is not present after apply:\n{inspect.stderr[-2000:]}"
            )
        image_id, tags, size = (inspect.stdout.strip().split("|", 2) + ["", "", ""])[:3]
        id_ok = (image_id == expected_id) if expected_id else True
        self.info(f"image       : {local} id={image_id[:19]}... tags={tags}")
        self.info(f"image id    : {'matches published catalog' if id_ok else 'MISMATCH'}")

        result: Dict[str, Any] = {
            "image": local,
            "imageId": image_id,
            "expectedImageId": expected_id,
            "imageIdMatches": id_ok,
            "repoTags": tags,
        }
        if not id_ok:
            raise SkillError(
                f"local image id {image_id} does not match published {expected_id}"
            )
        if not self.args.skip_smoke_test:
            smoke = self.r.run(
                "docker run --rm --entrypoint bash " + shlex.quote(local) +
                " -lc 'test -x /opt/rivs/bin/rivsexec && "
                "/opt/rivs/bin/rivsexec --help 2>&1 | grep -q \"Help Messages\" "
                "&& echo RIVS_SMOKE_OK'",
                timeout=180,
            )
            smoke_ok = "RIVS_SMOKE_OK" in smoke.stdout
            self.info(f"smoke       : {'OK (rivsexec present and responding)' if smoke_ok else 'FAILED'}")
            result["smokeTest"] = smoke_ok
            if not smoke_ok:
                raise SkillError(
                    "smoke test failed inside the image:\n"
                    + (smoke.stdout + smoke.stderr)[-2000:]
                )
        return result

    def _verify_driver(self, current: Optional[str], action: Optional[str]) -> Dict[str, Any]:
        result: Dict[str, Any] = {"awaitingReboot": action == "awaiting-restart"}
        ersmi = self.r.run("ersmi -q -d DRIVER 2>&1 | head -40", timeout=60)
        result["ersmi"] = ersmi.stdout.strip()[:1000]
        modinfo = self.r.run("modinfo enrigin 2>/dev/null | grep -E '^(version|filename):'", timeout=30)
        result["modinfo"] = modinfo.stdout.strip()[:500]
        devices = self.r.run("ls -1 /dev/ecu* 2>/dev/null | head -20", timeout=20)
        result["devices"] = devices.stdout.split()
        self.info(f"driver      : ersmi says {result['ersmi'].splitlines()[-1] if result['ersmi'] else 'n/a'}")
        if action == "awaiting-restart":
            self.warn("driver is installed but awaiting a reboot; reboot then run "
                      "`rivshub update apply --component rivs-driver --json` to finalize")
        if self.args.reboot and action == "awaiting-restart":
            result["rebooted"] = self._reboot_and_wait()
            if result["rebooted"]:
                self.info("finalizing driver update after reboot")
                fin = self.r.run(
                    "rivshub update apply --component rivs-driver --json", timeout=600
                )
                result["finalizeRc"] = fin.returncode
                result["finalizeOutput"] = (fin.stdout + fin.stderr)[-1000:]
                status2 = self.r.run("rivshub update status --json", timeout=120)
                try:
                    st2 = extract_json(status2.stdout + "\n" + status2.stderr)
                    comp2 = next((c for c in st2.get("components") or []
                                  if c.get("id") == "rivs-driver"), None)
                    if comp2:
                        result["currentAfterReboot"] = comp2.get("current")
                        result["awaitingReboot"] = comp2.get("action") == "awaiting-restart"
                except ValueError:
                    pass
        return result

    def _reboot_and_wait(self, timeout: int = 900) -> bool:
        assert self.pre
        boot_id = self.r.run("cat /proc/sys/kernel/random/boot_id 2>/dev/null", timeout=20).stdout.strip()
        if not (self.pre.is_root or self.pre.sudo_passwordless or self.args.sudo_password):
            raise SkillError("reboot requested but no sudo credentials are available")
        self.warn("rebooting the target now")
        if self.pre.is_root:
            self.r.run_script(
                "nohup bash -c 'sleep 2; systemctl reboot' >/dev/null 2>&1 & echo ok",
                timeout=30,
            )
        else:
            # Interactive sudo over a pty; the ssh session ends when the host reboots.
            try:
                self.r.run_tty("sudo systemctl reboot", self.args.sudo_password, 60, echo=False)
            except Exception:
                pass
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(10)
            cp = self.r.run("cat /proc/sys/kernel/random/boot_id 2>/dev/null", timeout=10)
            new_id = cp.stdout.strip()
            if cp.returncode == 0 and new_id and new_id != boot_id:
                time.sleep(15)
                self.info("target is back online after reboot")
                return True
        raise SkillError("target did not come back after reboot", EXIT_TIMEOUT)

    # -- orchestration ------------------------------------------------------

    def run(self, mode: str) -> int:
        verify_result: Dict[str, Any] = {}
        try:
            self.discover()
            self.ensure_rivshub()
            self.run_check()
            self.build_plan()
            if mode in ("apply", "all"):
                self.apply()
            if mode in ("verify", "all"):
                verify_result = self.verify()
            self.report["finishedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            if verify_result.get("awaitingReboot"):
                self.report["ok"] = False
                self.report["rebootRequired"] = True
                self.info("")
                self.info(
                    f"RESULT: REBOOT REQUIRED — {self.plan.component} {self.plan.target} is "
                    "installed but needs a reboot; re-run --mode verify after rebooting"
                )
                return EXIT_REBOOT_REQUIRED
            self.report["ok"] = True
            self.info("")
            if mode == "verify":
                self.info(
                    f"RESULT: OK — {self.plan.component} {self.plan.target} verified "
                    f"(newest local image/version: {self.plan.current})"
                )
            elif mode == "plan":
                self.info(
                    f"RESULT: PLAN OK — {self.plan.component} {self.plan.current} -> "
                    f"{self.plan.target} ({self.plan.relation})"
                )
            else:
                self.info(
                    f"RESULT: OK — {self.plan.component} {self.plan.current} -> "
                    f"{self.plan.target}"
                )
            return EXIT_OK
        except SkillError as exc:
            self.report["ok"] = False
            self.report["error"] = str(exc)
            print(f"ERROR: {exc}", file=sys.stderr)
            return exc.code
        finally:
            if self.args.json_out:
                with open(self.args.json_out, "w", encoding="utf-8") as fh:
                    json.dump(self.report, fh, ensure_ascii=False, indent=2)
                print(f"report written to {self.args.json_out}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Upgrade/downgrade an Enrigin machine via RivsHub, over SSH.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Example: %(prog)s --host 192.0.2.10 --user ubuntu "
               "--component rivs-sdk --version 1.0.5.2-v1 --mode plan",
    )
    p.add_argument("--host", required=True, help="target IP/hostname")
    p.add_argument("--user", default=os.environ.get("USER", "root"), help="SSH user")
    p.add_argument("--port", type=int, default=22)
    p.add_argument("--identity", help="SSH private key")
    p.add_argument("--password", help="SSH password (prefer RIVSHUB_SSH_PASSWORD)")
    p.add_argument("--sudo-password", help="sudo password (prefer RIVSHUB_SUDO_PASSWORD)")
    p.add_argument("--component", default="rivs-sdk", choices=["rivs-sdk", "rivs-driver"])
    p.add_argument("--version", help="target release version, e.g. 1.0.5.2-v1 (default: recommended)")
    p.add_argument("--mode", default="plan", choices=["plan", "apply", "verify", "all"])
    p.add_argument("--allow-downgrade", action="store_true", help="permit installing an older version")
    p.add_argument("--allow-reboot", action="store_true", help="acknowledge that a driver update needs a reboot")
    p.add_argument("--reboot", action="store_true", help="actually reboot the target and wait for it")
    p.add_argument("--stop-workloads", action="store_true", help="let rivshub stop ModelHub instances for a driver update")
    p.add_argument("--yes", action="store_true", help="confirm the modifying action")
    p.add_argument("--no-install", action="store_true", help="never install the rivshub CLI")
    p.add_argument("--skip-smoke-test", action="store_true")
    p.add_argument("--timeout", type=int, default=7200, help="apply timeout in seconds (default 2h)")
    p.add_argument("--poll-interval", type=int, default=10)
    p.add_argument("--json-out", help="write a machine-readable report to this path")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    password = args.password or os.environ.get("RIVSHUB_SSH_PASSWORD")
    sudo_password = args.sudo_password or os.environ.get("RIVSHUB_SUDO_PASSWORD")
    args.sudo_password = sudo_password
    try:
        remote = Remote(args.host, args.user, args.port, password, args.identity)
    except SkillError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return exc.code
    runner = RivsHubRelease(remote, args)
    return runner.run(args.mode)


if __name__ == "__main__":
    sys.exit(main())
