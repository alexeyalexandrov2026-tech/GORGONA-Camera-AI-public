# GORGONA Windows window

This directory is a Windows-only Electron shell for the **existing** local
GORGONA dashboard. It does not own cameras, AI, recording, the database, or the
guardian. Closing the window leaves monitoring running. No dashboard HTML,
JavaScript, CSS, or cloud web application is copied or modified here.

## Plan and current state

1. **Baseline — inspected.** The development checkout has unrelated changes.
   Seven tracked dashboard assets matched the active installation byte for
   byte on 2026-09-30. Among the other tracked source/launcher files inspected,
   117 matched, 6 differed, and 5 were absent in the install (including the
   installer source, which is not meant to be installed). Resolve these
   differences before packaging a service upgrade. The existing installer is
   retained as a rollback source; the live database and configuration have not
   been changed for desktop work.
2. **Independent window — implemented in this directory.** It checks the
   loopback `/api/session` endpoint, loads only `127.0.0.1:8765`, displays a
   local offline screen on failure, and offers a fixed-path start action for
   the installed guardian. It has its own single-instance lock. IPC is accepted
   only from the offline screen. Renderer Node integration is disabled,
   isolation and sandbox are enabled, and navigation, windows, permissions,
   and network requests are restricted. Local-origin media `blob:` requests
   remain available for the existing live-view code.
3. **Window acceptance — next.** Verify five camera tiles, live and HD video,
   evidence, corrections, keyboard access, scaling, and service-loss recovery
   in the packaged window. The offline start action remains untested against
   the live guardian. Keep the browser dashboard available as a recovery route.
4. **Packaging — prepared, not released.** The pinned Windows Electron artifact
   was built and launched against the local service. Its ASAR contains only the
   window's seven source/manifest files. The Inno staging script now includes
   the package and verifies copied hashes. Installer syntax preprocessing
   passed; a combined installer has not been built or installed because the
   development Python tree differs from the active installation. Native and
   browser shortcuts are both defined. Fresh install, upgrade, uninstall, and
   rollback still need acceptance from a clean release snapshot.
5. **Release gate — later.** Compare exact staged and installed file hashes;
   test closure/reopen, guardian recovery, alerts and evidence continuity,
   camera FPS/frame age, CPU/GPU/RAM, and model provenance. Sign release
   artifacts and review bundled model redistribution terms before publication.

## Development checks

From the repository root:

```powershell
npm ci --prefix desktop
npm test --prefix desktop
npm start --prefix desktop
npm run package:win --prefix desktop
./scripts/build_installer.ps1 -SkipCompile
```

`npm run smoke:offline --prefix desktop` selects an unavailable loopback port
**only in development** so the offline screen can be checked without stopping
the monitor. A packaged app always uses the fixed pilot origin
`http://127.0.0.1:8765/`; port configuration is a packaging follow-up.

An installer build requires an explicit numeric version and refuses to
overwrite an existing output file: `./scripts/build_installer.ps1 -Version
1.0.1 -OutputDir C:\AICameraMonitor\build\desktop-preview`. This command is a
future release check; the current staged Python tree is not a clean release
snapshot.

Electron is pinned to 44.12.2 (raised from 44.5.0 in the 1.1.0 audit for GHSA advisories in Electron and undici). Its security settings follow the
[official checklist](https://www.electronjs.org/docs/latest/tutorial/security).
The desktop shell is packaged locally but not deployed.
