# Security

Product status: **GORGONA Security Core 1.0 — Hardened Pilot.** Nothing here claims a
certification, FIPS validation, ONVIF conformance or an availability figure; each control below
carries the status its evidence supports (IMPLEMENTED, TESTED, BLOCKED, PLANNED). Work proceeds in
phases: P0 durable security core (done in the repository, 26 September), P1 identity and audit,
P2 AI governance, P3 high assurance.

> The "Network exposure" and "Dashboard unauthenticated" statements below predate the Cloudflare
> Tunnel and 443 relay, the LAN HTTPS listener and device pairing. They are revised in P1; until
> then read them as history, and see "Known gaps" at the end.

## Threat model

1. **The camera is untrusted.** Treat all device inputs as untrusted.
2. **The local machine is shared.** Any local process could try to reach the dashboard.
3. **Secrets must never escape** into logs, the API, event records, screenshots, or git.

## Controls

### Network exposure
- The dashboard/API binds to **`127.0.0.1` by default** (`dashboard.host`). It is never bound to
  `0.0.0.0` implicitly.
- The camera is only ever contacted **on the LAN**. The vendor's P2P cloud (`smartmeye.com`,
  `ppyum.com`) found in the OEM client is **not used** and never contacted.
- No inbound port is opened, no UPnP, no port forwarding. For remote access, use a VPN
  (WireGuard/Tailscale) — never expose the camera or the dashboard to the internet.
- Optional bearer-token auth: set `GORGONA_DASHBOARD_TOKEN` in `config\.env`. Media endpoints accept
  it as `?token=` because `<img>`/`EventSource` cannot set headers.

### Hostile-input handling (camera)
- Connect / auth / read timeouts on every socket; no unbounded blocking read.
- `payload_len` is validated against the device's own maximum **before** allocating.
- Bad magic or an implausible length raises a typed error → clean reconnect, never a desync loop.
- Decoding happens in a **separate ffmpeg process**; a malformed stream cannot corrupt the monitor's
  memory, and a decoder crash is contained and restarted.
- Frame dimensions/queues are bounded (see ARCHITECTURE.md).

### Secrets
- Live only in `config\.env`, which is **gitignored** (verified: zero `.env` files tracked).
- Held as pydantic `SecretStr`; `model_dump()` excludes them, so `/api/config` cannot leak them.
- Every secret read registers itself with a **log redactor** that scrubs the literal value and
  `password=`/`token=`-style patterns from every log record, on every handler.
- The installer never packages `.env` (the build script hard-fails if one is present in the stage),
  and seeds it from `.env.example` only when absent.

### Process & filesystem
- All subprocesses are launched with **argument lists** — never `shell=True`, never string
  interpolation into a command line.
- The Windows toast provider writes a temp `.ps1` and executes it with `-File` (no shell
  interpolation); all dynamic text is XML-escaped.
- Evidence serving resolves the path and rejects anything outside the events directory
  (**path-traversal guard**), and only serves whitelisted evidence kinds.
- Retention deletes only inside the events directory, verified with a `parents` containment check.

### Storage safety
- The recorder checks free space before accepting new evidence. Outstanding writes and
  other applications can still consume the reserve. Cleanup processes closed events in
  severity and age order. Locked files or missing confirmations can keep usage above
  `storage.max_disk_gb`. Check free disk, pending copies and the storage alarm together.
  Age expiry also applies to events without media. Quota cleanup skips metadata-only rows.

## Event durability and alert delivery (P0)

**Local protection needs no cloud.** Capture, analysis, rules, events, evidence, the durable
queue, the security journal and the PC's alarm sound all run on the PC. With the Internet gone,
remote channels wait in the queue (OUTBOX ACCUMULATING) and local security goes on.

**Transactions** (storage/db.py, storage/delivery.py, storage/node.py):

| Step | One SQLite transaction |
|---|---|
| Accept | event row + its envelope and sequence number + cloud outbox + alert intent + journal `event.accepted` |
| Decide | intent decided (or why not: threat, cooldown, visit, quiet hours...) + one delivery per channel and phone + journal |
| Claim | lease (120 s) + attempt count + journal |
| Finish | outcome + failure category + journal |
| Retain | finished rows older than 90 days deleted + journal `retention` |

No network or file I/O happens inside a transaction.

**Delivery and its limits**

The global alerts switch pauses dispatch, including previously queued jobs and reports.
Expired deliveries fail before a new claim. An in-flight request may complete after the
deadline. Acknowledgement means provider acceptance. Delivery from memory is best effort.
- States: `queued`, then `sending`, then one of `provider_accepted`, retry (`queued`, category
  `retryable`, exponential backoff with jitter), `failed` (`permanent`: the provider refused;
  `expired`: past `alerts.delivery_ttl_h`, 24 h; `exhausted`), `quarantined` (undecodable), or
  `cancelled` (channel off, phone unsubscribed).
- An unexpired job may retry after its lease expires. A crash after the provider accepted
  but before the result was written sends twice. The phone shows one notification (tag = event
  id), and the web push `Topic` lets the service replace a queued copy.
- "Provider accepted" never means a person saw it.

**Degraded modes.**
- The database cannot be written (disk full, locked, damaged): the camera pipeline still records
  evidence files and alerts from memory. `storage:events` or `alert:durability` turns DOWN and
  the failure is counted. Such an alert does not survive a restart.
- A locked database is waited out for 10 s (busy timeout); the loops then retry.

**Chronology.**
- Every event carries: schema version, node id, site id (`local-unenrolled` until P1 enrolment),
  a per-node sequence number assigned in its own transaction, boot id, monotonic receive time,
  the rules hash and the model file's SHA-256.
- Boots are recorded. A run that ended without a clean stop is journaled
  (`node.unclean_shutdown`), and so is a start earlier than the last moment the previous run was
  seen (`clock.rollback`).
- While running, the wall clock is compared with Windows' interrupt time, which is never
  adjusted and counts sleep. A clock set back more than 5 s or forward more than 2 min is
  journaled, shown on the health line and sent as a notice. Stored times are never rewritten.

**SQLite.**
- WAL; `synchronous=FULL`; busy timeout 10 s; default WAL auto-checkpoint.
- `PRAGMA quick_check` on every open, reported, never auto-repaired. No foreign keys declared.
- `EventStore.backup_to()` makes an online, integrity-checked copy.

**Journal.** `security_journal` is hash-linked and `verify()` detects a changed, deleted or
reordered record. Detecting a truncated tail needs an off-node checkpoint (P1). It is
tamper-evident, not immutable against an administrator of this PC.

## Security control matrix

| Control | Status | Evidence | Residual risk |
|---|---|---|---|
| Event and alert intent committed together | TESTED | tests/test_durable_delivery.py, tests/test_durable_core.py (failed transaction leaves nothing) | Power loss is not simulated by tests |
| Per-recipient delivery with leases, retry, jitter, TTL | TESTED | test_durable_core.py: crash before and after send, restart during retry, expiry | Duplicates possible (at least once) |
| Permanent provider refusals end at once | TESTED | test_durable_core.py (401/404 permanent, 429/503 retried) | Classification by HTTP status only |
| Quarantine of undecodable payloads | TESTED | test_durable_delivery.py | — |
| Database write failure still alerts | TESTED | test_durable_core.py (dispatcher and camera paths) | Memory-path alert lost on restart |
| Crash recovery (killed process) | TESTED | test_durable_core.py (subprocess `os._exit`) | — |
| Event sequence, boot and clock-change journal | TESTED | test_durable_core.py | Needs Windows 10+ for forward jumps |
| Hash-linked journal | TESTED | test_durable_delivery.py (change/delete/reorder/truncate) | No off-node anchor yet (P1) |
| Backup restores to a working store | TESTED | test_durable_core.py | No scheduled database backup yet (PLANNED) |
| Local alarm without Internet (PC sound) | IMPLEMENTED | test_durable_core.py (fake speaker) | Off until `alerts.sound.enabled`; volume is the owner's |
| Windows notifications | IMPLEMENTED | live 26 Sep 01:30–02:04: 3 of 3 accepted by Windows | Accepted is not seen; silent; Focus Assist can hide them |
| Web push only to Apple/Google/Mozilla hosts; strict SMTP TLS | TESTED | test_webpush.py, test_alert_channels.py | — |
| Disk encryption (BitLocker) | BLOCKED | owner decision, not configured | Stolen PC exposes evidence |
| Loopback requests get owner rights | GAP (P1) | `api/auth.py` `bootstrap()` | Any local process is owner |
| Node identity (mTLS, per-node keys) | PLANNED (P1) | bearer credential today | Stolen credential impersonates the node |

## Known residual risks

| Risk | Status |
|---|---|
| **Camera exposes telnet (23) and an ancient `mini_httpd` (80)** | Not used by GORGONA, but it is a real weakness of the device. Recommend putting the camera on an isolated VLAN/guest network with no internet access, and disabling telnet in its firmware if possible. |
| Camera protocol has no transport encryption | Inherent to the device. Mitigated by LAN-only use. |
| Dashboard unauthenticated by default | Acceptable because it is loopback-only; set `GORGONA_DASHBOARD_TOKEN` on a shared machine. |
| Model licence | YOLOv8n is AGPL-3.0 (Ultralytics) — review before redistributing. |

## Reporting

Security issues in this codebase: open an issue with reproduction steps. Do **not** include the
contents of `config\.env` or any camera credentials.

## Credential safety

Rotate previously disclosed credentials on the device before reconnecting it. Never include camera addresses, passwords, QR codes, recordings or session data in a public report. Use a private channel for incident details.
