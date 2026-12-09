# RivsHub online-update notes (observed 2026-12)

## Public surface

| Endpoint | Returns |
|---|---|
| `GET /download` | download page (desktop + CLI) |
| `GET /install.sh` | installer; `bash install.sh [desktop\|cli]` |
| `GET /api/public/downloads` | current stable release + desktop/cli artifacts (deb/rpm) |

`install.sh` pins a `release=rel_...` id, verifies size + SHA256 + package name +
architecture, then runs `apt-get install -y` (sudo if not root). It emits:

> 在线更新与服务镜像要求本机安装 Enrigin 加速卡，执行 `rivshub update check` 时自动登记，无需激活码。

So there is **no account**: the accelerator is the entitlement.

## CLI (rivshub-cli 1.0.2)

```
rivshub update status|register|check|download|apply|import|history|versions
rivshub update check --json                 # registers on first run
rivshub update versions rivs-sdk --json     # published versions + relation/blockers
rivshub update apply --component rivs-sdk --version V [--allow-downgrade] --json
rivshub update apply --component rivs-driver --version V [--allow-downgrade] [--stop-workloads] --json
```

- `check` returns `onlineAccess.eligible`, `device{deviceId,channel,distribution}`,
  `release{releaseId,notes}`, and `components[]` with `current/target/action/restart`.
- Registration state lives in `~/.config/RivsHub/update/{device.json,state.json}`.
- `state.json.catalogs["rivs-sdk"].manifest` is the full signed catalog: per version
  `install.kind=image`, `image.localName/imageId/size/repository`, `requires`, `compat`.
- `apply` uses the **user's** RivsHub data; do not run it as root unless the SSH user
  is root. Package steps (driver) prompt for sudo in a TTY.
- `apply` on an up-to-date component prints `[]`, exit 0.
- Driver deb install leaves `action=awaiting-restart`; reboot, then run
  `apply --component rivs-driver` again to finalize.

## `rivs-sdk` is a docker image

Example catalog (2026-12-09, channel stable/external, release `rel_mw51luh0f27de417`):

| Version | Image | Size | Requires |
|---|---|---|---|
| `1.0.6.0-v1` | `all_in_one_x86_image_riversyncle_1_0_6_0:v1` | 23.78 GB | `rivs-driver >= 1.0.6.0` |
| `1.0.5.2-v1` | `all_in_one_x86_image_riversyncle_1_0_5_2:v1` | 29.82 GB | — |
| `1.0.5.1-v1` | `all_in_one_x86_image_riversyncle_1_0_5_1:v1` | 29.47 GB | — |

`update apply` runs a docker pull (`rivs-sdk: pulling rivshub/all_in_one_... (27.77 GB)`),
then tags the image. The local SDK version is detected from the image, so copying an
image onto a machine is enough for it to count as installed.

Inside the image: `/opt/rivs/bin/rivsexec`, `/opt/rivs/history_version.json`,
`/opt/rivs/rivs_version` (a python version-report script). Smoke test:

```
docker run --rm --entrypoint bash <image> -lc \
  '/opt/rivs/bin/rivsexec --help 2>&1 | grep -q "Help Messages" && echo RIVS_SMOKE_OK'
```

## Driver catalog quirk

On two lab machines (Ubuntu 24.04, kernel 6.8.0-100, D10):

```
ignoring the rivs-driver version list: invalid version list: rivs-driver: bad downloads
```

`check` still reports `rivs-driver current=1.1.0.7 action=local-only`; `versions
rivs-driver` exits non-zero with "has no version list". The external stable release
apparently does not publish driver artifacts, so **online driver upgrade/downgrade is
unavailable** in this channel. Offline path: `rivshub update import <bundle.tar>`.

## Downgrade semantics (verified on a lab machine, 2026-12-09)

Real run: `1.0.6.0-v1 -> 1.0.5.2-v1` on a lab machine (Ubuntu 24.04, D10 ×2).

- The CLI pulls from OCI registry `rivshub.enrigin.com.cn/rivshub/...` using the
  device registration (no account). Shared layers are reused; the extra download was
  ~4 GB of the 27.8 GiB image, total pull wall time ≈ 34 min at ~12–20 MB/s.
- The 1.0.5.2 image landed with ID `sha256:228d05600893...`, exactly the catalog
  `imageId`, and `all_in_one_x86_image_riversyncle_1_0_5_2:v1`.
- `apply` stdout records the job:
  `{"component":"rivs-sdk","version":"1.0.5.2-v1","kind":"image","state":"done",
    "registry":"rivshub.enrigin.com.cn"}`.
- **`status.current` still reports `1.0.6.0-v1`** because the newer image remains
  locally. The catalog marks 1.0.5.2 `relation=installed`; `job` and
  `update history` record `to=1.0.5.2-v1, result=success`.
- Verify an SDK install by the image: `docker image inspect <localName>` `.Id` equals
  the published `imageId`, plus the `rivsexec` smoke test. Do not require
  `status.current == target`.

## Environment signals

- Accelerator: PCI vendor `1fbd` (e.g. D10 `1fbd:0001`), nodes `/dev/ecu*`, kernel
  module `enrigin`.
- Installed driver also visible as `erml`/`ersmi` (1.1.0.7).
- Docker access is required for `rivs-sdk`; user must be in the `docker` group.
- `check --json` warnings go to stderr; JSON is on stdout, but be tolerant of a
  warning prefix when combining streams.

## Offline bundle (verified 2026-12-09)

`rivshub update import <tar|tar.gz>` (executor `importBundleUnlocked`) requires:

- one top-level `rivshub-update-*` directory;
- `bundle.json`:
  ```json
  {"format":1,"kind":"catalog","releaseId":"catalog","component":"rivs-sdk",
   "components":["rivs-sdk"],"version":"1.0.5.2-v1",
   "images":{"rivs-sdk":"images/rivs-sdk"}}
  ```
- `catalog.json` = the **raw** `state.json → catalogs["rivs-sdk"]` envelope
  `{manifest, signature, keyId}`. Note: `manifest` is a **JSON string**, not an
  object, and the signature is over that string — never re-serialize it.
- `images/<component>/` = the extracted `docker save` tree. Import checks:
  image config blob == catalog `imageId`, `manifest.json[0].RepoTags.join() ==
  localName` (here: `all_in_one_x86_image_riversyncle_1_0_5_2:v1`), and the layer
  list == signed `diffIds` (109 layers for 1.0.5.2).
- `files/<artifact.path>` for deb/run components (driver), verified by sha256.

Docker 29 with the containerd image store writes an OCI layout (`blobs/sha256/*`,
`index.json`, `oci-layout`) **plus** a Docker `manifest.json` whose `Config` is
`blobs/sha256/<imageId>`. That still satisfies the checks above.

Measured on a lab machine: image 27.80 GiB → `docker save | tar -x` 1m20s, plain `tar -cf`
≈4 min total for the whole fetch (the `.tar` was 29,850,941,440 bytes, only ~342 KB
more than the extracted tree), sha256 verified. Single-threaded `tar -czf` ran at
~1 GiB/min (≈25 min for this image) while the layers are already compressed, so
image bundles are produced as plain `.tar`.

Round-trip test (same machine): `docker rmi` the 1.0.5.2 image, then
`--mode import --bundle-on-target … --yes --allow-downgrade`:
`verifying and loading the bundle` → `installing image into docker` → done in ~25 s
(import streams the tar into `docker load`, no network); apply returned `[]` while
`docker image inspect` showed ID `sha256:228d0560…`, matching the catalog, and
`update history` recorded success. `status.current` stayed at 1.0.6.0 because that
image is still local — the verify logic already accounts for this.

Progress lines from rivshub (`update download`/`apply`):
`<comp>: pulling <repo> (X.XX GB)`, `<comp>: <layer>: Pull complete|Download complete|
Already exists`, `<comp>: <pct>%`, `extracting <file>`, `<id>: loading image (X GB)`,
`<comp>: installing <ver>`, `<comp>: updated to <ver>`.

`rivshub update versions --json` labels an image that is present locally but not
active as `relation: "installed"` (1.0.5.2 after import). The skill treats that as
"needs apply" and classifies upgrade/downgrade from the version comparison; only
`relation: "current"` skips apply.

Public packages (cardless machines): `GET https://rivshub.enrigin.com.cn/api/public/
downloads` returns `{releaseId, packages:[{component:"cli"|"desktop", version,
arch:"x86_64", filename, sha256, size, url}]}`. Download, verify sha256 and size,
rename to the canonical `<filename>`; the CLI deb is `RivsHub-CLI_1.0.2_amd64.deb`
(x86_64→amd64, aarch64→arm64).
