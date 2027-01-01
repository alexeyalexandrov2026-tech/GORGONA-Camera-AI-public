# Installation and release checks

The source version is **1.2.12**. Check the version in `src/gorgona/version.py` against the exact installer and its publisher. A Git tag alone gives no evidence of a Windows release.

## Installed Windows application

1. Use a verified `GORGONA-Setup-<version>.exe` for Windows x64. Compare the SHA-256 against the independently approved release and verify the Authenticode signature using the agreed publisher profile before running it.
2. The default per-user directory is `%LOCALAPPDATA%\Programs\GORGONA`. The optional scheduled task starts the local monitor at user logon. Administrator approval is separate for optional firewall changes.
3. Open **GORGONA Camera Monitor** or **GORGONA Dashboard**. Both read `dashboard.port` from the installed configuration and use IPv4 loopback. The default is `http://127.0.0.1:8765/`. Add a camera only when authorized to contact that device. See [Quick start](QUICKSTART.md).
4. Check the configured streams, inference, saved recordings, recent errors and alert delivery independently. API availability alone does not demonstrate recording health.

From the installation directory, use the bundled interpreter and entry points.

```powershell
.\runtime\python.exe scripts\run_console.py validate
.\runtime\python.exe scripts\run_console.py status
.\runtime\python.exe scripts\run_console.py autostart-status
```

The corresponding commands `install-autostart` and `uninstall-autostart` change the logon task. `.\runtime\pythonw.exe scripts\run_service.py` launches the guardian. Invoking `probe-camera` contacts a real device.

### Live view and notifications without inbound access

Use Phone → Connect phone on the monitoring PC. Scan the five-minute QR, allow
notifications and compare the six digits before confirming at the PC. A test
is sent immediately. Use Test to retry or Remove to revoke. On iOS 16.4+
install the page from Safari to the Home Screen before opting in. Paste the
original link into the installed web app if the OS dropped the fragment.

Select Allow live view on the PC to grant read-only access to all current and
future cameras. Uncheck it for Push alone. Existing Push-only subscriptions
are never upgraded silently. Scan a new code once, approve the matching code,
then use «Смотреть камеры» on the phone. Switch cameras with the list. Stop
with «Завершить просмотр» or hide the page. Reopen the same browser profile
at https://gorgona-push.alexey-alexandrov2026.workers.dev/ to watch again.
Remove a lost device on the PC immediately. Treat local data backups as private.

The hosted PWA is a trusted code distributor. Restrict deployment access.
The gateway accepts only local owner approval with CSRF protection. Live mode
uses ephemeral P-256 ECDH, HKDF and AES-GCM. Each device gets a separate key.
Only push pairing uses the original symmetric invitation. Encrypted mailboxes
expire in five minutes. The gateway initiates an outbound WSS connection per
approved viewer. Keep TCP 443 available and the PC awake. The relay retains
role verifiers for up to 90 days between PC connections. Pair again if needed.
The gateway requires no inbound ports. It keeps dashboard credentials, camera
addresses and administrative controls local. The relay forwards encrypted
messages without storing the media. It can observe timing and traffic size.
With the updated PWA and PC 1.2.12 or later, **Phone → Allow history** grants
one live viewer read-only access to events, alerts, local MP4 event recordings
up to 64 MiB and the current protection mode and alert threshold. This covers
all configured cameras including future additions. History defaults to off,
including for existing viewers. **Revoke history** retains live view and Push.
Revocation stops future transfers and cannot recall previously received data.
Push-only subscriptions cannot receive this permission. The alerts tab lists
warning and higher events independently of notification delivery.
Up to eight live devices can be paired. One camera per viewer, up to five
frames per second, subject to latency, mobile data and provider quotas. After
30 minutes resume manually. An idle camera or a broken connection clears the
image. Push requires permission. Notifications use the existing Web Push path.

To reproduce the relay use the pinned Wrangler in cloud/package-lock.json,
run npm ci from cloud, then run ../node_modules/.bin/wrangler deploy from
cloud/push in the publisher account. Use a separate origin for forks and
update ORIGIN in src/gorgona/api/phone_pair.py and the WSS host in public/_headers before packaging. The mailbox
uses SQLite-backed Durable Objects with a five-minute expiry and per-IP rate
limiting. Check provider quotas before scaling. Existing subscriptions can
receive messages from the PC without polling this service.

### Maintenance and recovery

Stop a foreground console with Ctrl+C and wait until finalization completes. For a supported background installation, use the cooperative installation lifecycle from the **verified installation directory**. Setup uses it automatically. For authorized manual maintenance, run `.\runtime\python.exe src\gorgona\service\lifecycle.py prepare .` and check the exit code, process ownership and closed recordings before changing files. On failure stop the maintenance procedure. Never terminate processes selected by partial command line.

After completing maintenance, run `.\runtime\python.exe src\gorgona\service\lifecycle.py finish .`. A previous running monitor must publish a fresh worker heartbeat. A failed restart retains the intent in `.gorgona-install-resume.json` in the configured data directory. Keep the journal and any `.gorgona-install-backup` folder. If program files are incomplete, recover the consistent prior set with the service stopped before retrying `finish`. Do not start another update over a retained backup. Check live evidence after recovery.

`scripts/upgrade_legacy_windows.ps1` targets the historical **1.0.5** package only. For that exact transition, `-Mode Inspect` is read-only. For an interrupted `installing` or `recovery-required` journal, independently check the setup log and installed files first. `-Mode Recover` restores owned startup settings without launching setup again. It refuses an active installer or unfinished backup. Verify the installed version and monitoring separately. Other legacy installations without cooperative shutdown require a separately reviewed maintenance plan.

Windows uninstall retains `config` and `data` by design. Protect these as sensitive operator data.

## Source checkout and offline demonstration

Git contains source and configuration examples. Obtain Python 3.12 x64, FFmpeg and FFprobe separately, and use an isolated development environment. Run from the checkout root.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-runtime.lock
.\.venv\Scripts\python.exe scripts\run_console.py --config config\gorgona.demo.yaml validate
.\.venv\Scripts\python.exe scripts\run_console.py --config config\gorgona.demo.yaml run
```

For an installed application substitute `.\runtime\python.exe` for the virtual environment interpreter. The demo uses one synthetic camera, a read-only local dashboard at `http://127.0.0.1:8766/` and `data/demo`. Network sensing, cloud sync, outbound alerts, plate OCR downloads and camera network connections are disabled. The loader blocks a conflicting live data directory or port. Never point the demo at the monitoring database.

A checkout excludes ONNX weights and `models/sprites/person.png` and `car.png`. Without the sprites the corresponding crossings are absent. Without reviewed detector weights the synthetic stream alone cannot validate AI. Use the matching model registry and approved components for an inference test. Keep pytest and development tools in a separate test environment.

## Building a Windows package

Use a clean, reviewed commit and an unused `build/stage` location. Match the core version, Desktop package version and Git commit. Install build tools separately. The staging helper needs a trusted `py -3.12` (or pass `-BuildPython` with the absolute path to a separate, trusted CPython 3.12 executable), Git and an approved inventory before executing any supplied interpreter. Run the Desktop tests and package the same commit via `npm run package:win` in `desktop`. The default CA signing profile requires the authorized certificate in the user certificate store, `signtool.exe` on PATH, `GORGONA_SIGNER_SHA1` and an approved HTTPS `GORGONA_TIMESTAMP_URL`. Signing contacts the selected timestamp service.

Include the pinned FFmpeg source as `third_party/ffmpeg/source/FFmpeg.tar.gz`,
the build recipes as `recipes.tar.gz` and their provenance and hashes in `sources.json`.
Document any uncertainty in the recipe revision. Include both human model licenses
and their README from this commit. Validate the actual bundled FFmpeg RTSP demuxer
and test a connection, decode, disconnect and reconnect before field acceptance.

Review a standalone UTF-8 inventory JSON. Its fields are `schema_version` (1), `version`, `commit` and `files`. Each key in `files` is the exact slash-separated installation path under `runtime/`, `models/`, `third_party/` or `desktop/`. Each value must specify `size` in bytes, lowercase `sha256`, `license` and `source`. Verify the inventory digest through an independent approval channel. Include all DLLs, launchers, licenses and the signed Desktop files. Match the model registry by size, digest, stage and license. Registry schema 1 requires unique IDs and documented roles, approvers and evaluations. The configured YOLOv8n and YOLO11s detectors must be active with role `detector`, and YOLO11s batch must be active with role `detector-batch`. The release runtime must match `requirements-runtime.lock` exactly, including any bundled pip. With today's lock, exclude pip from the release interpreter. A missing or extra file stops staging.

The commercial build additionally requires `scope` equal to `commercial-distribution`, `status` equal to `approved`, a timezone-aware ISO 8601 `approved_at`, a named `approved_by` and a `rights_review` reference. These are release evidence fields. Their presence cannot establish distribution rights. Obtain the approved digest separately and keep sensitive information out of the inventory, which ships with the product. A field-test inventory is ineligible.

For the default profile use a CA-issued code-signing certificate with its private key accessible through the current user's Windows certificate store. Confirm the publisher and public trust on a clean machine. Keep signing keys out of the repository and CI. The compiler signs the embedded uninstaller and Setup using the same signer and HTTPS RFC 3161 service. The builder checks the Desktop and Setup signatures and timestamps. On an isolated machine verify the installed Desktop and uninstaller with `signtool verify /pa /all /tw`, compare their signer thumbprints with the approved publisher and reject any warning.

Run `scripts/verify_windows_release.ps1 -Setup $installer -Sha256 $approvedHash -SignerThumbprint $publisher` with the independently approved installer digest and leaf certificate thumbprint on a clean Windows VM with the Windows SDK. After installation, repeat with `-InstalledRoot $installDir -ManifestSha256 $approvedManifestHash` using the independently approved SHA-256 of `source/manifest.json` to require both the signed Desktop and uninstaller. This read-only check uses Windows trust policy. A machine with custom trusted roots cannot independently establish public trust.

### Direct customer distribution with a pinned publisher

The alternative self-signed profile keeps the customer AppId, gateway, models,
startup, upgrade and uninstaller. PowerShell 7.4+ on Windows is required for
verification. Use a dedicated non-exportable RSA code signing certificate in
CurrentUser/My. Keep the private key on the build machine. Obtain both the
thumbprint and the SHA-256 of the DER certificate independently of the package.

For Desktop packaging set `GORGONA_SIGNER_SHA1` to the certificate thumbprint,
`GORGONA_SELF_SIGNED_SHA256` to its SHA-256 and leave `GORGONA_TIMESTAMP_URL`
unset. Sign Desktop before reviewing the final inventory. Supply the same
`-SignerThumbprint` and `-SelfSignedSha256` to build_installer.ps1 together
with the approved commercial inventory, its pinned hash, Inno confirmation
and explicit version. Omit the timestamp argument for this profile. Never
combine it with test modes. Setup signs both its own image and uninstaller.

For verification add `-SelfSignedSha256` to the verify_windows_release.ps1
commands above. The verifier checks CMS, signed PE content, code signing EKU,
validity period and publisher pin without installing certificates. A valid
result in this mode establishes integrity under the pin, not public trust
or a timestamp. Windows may warn or block installation under local policy.
Do not disable protections or install a trusted root. Obtain a fresh signed
package before the certificate expires. Reissue under a new authenticated
pin if the key is lost or the signing machine changes.

For staging alone, pass approved values in the indicated environment variables.

```powershell
$inputs = @{
    Version = '1.2.12'
    BinaryRoot = $env:GORGONA_BINARY_ROOT
    Inventory = $env:GORGONA_RELEASE_INVENTORY
    InventorySha256 = $env:GORGONA_INVENTORY_SHA256
}
.\scripts\build_installer.ps1 @inputs -SkipCompile
```

For a separate compile from a clean stage, omit `-SkipCompile`. Use exactly one of `-RcTestMode` or `-LifecycleTestMode` for isolated test builds. For production, first confirm Inno Setup distribution rights, then pass `-InnoLicenseConfirmed -SignerThumbprint $env:GORGONA_SIGNER_SHA1 -TimestampUrl $env:GORGONA_TIMESTAMP_URL`. Only a verified signed installer reaches the final output path. Never distribute an intermediate signing candidate. Test installation, rollback, reboot and uninstall in a disposable Windows environment before distribution.

## Resuming historical media import

Use `scripts/migrate_legacy_google_drive.py --help` for paths and limits. Freeze the legacy tree before starting. Keep the local events tree separate and the data directory with its receipt database outside the source. Preview without `--execute`. A preview always starts at the beginning and writes no progress.

During an authorized transfer, exit 3 means the batch limit was reached. Repeat with the same paths, Drive account and media filter. If one file exceeds the limit, review its size before increasing `--max-bytes`. Exit 2 requires checking arguments, time limits and monitoring health before continuing. If the source changes mid-pass, freeze it again and use `--restart-pass` once to revisit earlier paths. This preserves receipts. Every execution pass checks Drive before reusing an existing receipt. File and byte limits include those checks.

After completing the import, replace `--execute` with `--verify-only` and keep the same paths and filter. Run through all batches until exit 0. This mode checks the receipt and remote metadata, then streams each eligible file back and compares it byte for byte with the frozen source. It has a separate local cursor, performs no uploads and leaves source files intact. It requires the existing receipt database and may refresh the OAuth token. Keep both the token and database outside the legacy tree. If verification fails, retain the source, investigate the failed transfer and restart verification with `--restart-pass` after correcting the problem.

The tool only covers legacy files absent from the local events tree. Check local duplicates, filters and excluded files separately before making any retention decision.

### Windows validation and interrupted upgrades

Use a disposable Windows account on a dedicated test machine. RC and lifecycle builds
require their own default directory under the current user's local Programs folder.
They have separate Desktop shortcuts and Electron profiles. The lifecycle build
still exercises real Windows startup integration. Keep it off a production machine.

Setup compares the original nested program files, including SHA-256 digests, with
the preserved directory before restart and rollback. If verification fails, retain
the entire installation, backup and setup log. Do not start monitoring or delete
the backup until recovery has been verified. The historical 1.0.5 cold upgrade
helper also blocks automatic restart while setup is active, recovery markers
remain or required files are missing. Its pinned installer cannot deploy 1.1.0.

### Automated Windows lifecycle check

The manual `windows-lifecycle.yml` job runs only for the repository owner on main.
It uses disposable GitHub-hosted Windows Server 2022 and 2025 VMs. The maintainer
stages both validation packages in an unpublished draft and supplies a short-lived
Actions secret `VM_VALIDATION_ECED00D` mapping the two version strings to private
GitHub asset download URLs as JSON. Never put the links in workflow inputs or logs.
Review the pinned executable hashes and source revisions before changing versions.
Remove the temporary secret and staging draft after the run.

The scenario installs the baseline, checks the live gateway, forces a late file
write failure, checks rollback and service recovery, upgrades in place, then
uninstalls. It verifies the immutable payload, configuration, startup registration
and a recording marker. The validation identity is separate from the customer
identity. This scenario cannot establish publisher trust, physical device behavior,
power failure recovery or delivery to a handset.
