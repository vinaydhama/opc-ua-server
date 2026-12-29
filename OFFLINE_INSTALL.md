# Offline Deployment Guide (Windows x64)

This bundle (`opc-ua-server-offline-win-x64.zip`) contains everything required to run the **OPC UA / DA HMI Test Simulator** on an air-gapped Windows machine with **no internet access**:

- **Bundled Python 3.12.10 x64 runtime** (`runtime\python\`) with all dependencies pre-installed in `runtime\python\Lib\site-packages\`:
  - `asyncua 3.0.1`, `cryptography 51.0.1`, `cffi 2.1.1`, `aiosqlite 0.22.1`, `anyio 4.16.0`, `idna 3.22`, `pycparser 3.12`, `python-dateutil 4.0.0`, `pytz 2026.6`, `sortedcontainers 2.4.0`, `typing_extensions 4.16.0`, `tzdata 2026.6`
- **Offline Wheelhouse** (`wheelhouse\`) with `.whl` files for **Python 3.11, 3.12, and 3.13 (Windows x64)** and pinned `requirements-offline.txt` (in case you prefer installing into an existing local Python `.venv`).

## Option A — Instant Run (Zero Install, No Admin, No Python Needed)

1. Extract the zip to a folder (e.g. `C:\Tools\opc-ua-server`).
2. Double-click **`start_server.bat`**.
3. Open:
   - **No-Code Step Editor:** `http://127.0.0.1:8080`
   - **Live Tags Window:** `http://127.0.0.1:8080/live-tags`
   - **Settings & External API:** `http://127.0.0.1:8080/settings`
   - **OPC UA Client URL:** `opc.tcp://127.0.0.1:4840/freeopcua/server/` *(Security: `None`, Auth: `Anonymous` — do **not** use `0.0.0.0` in the client)*

## Option B — Guided Offline Installer (`install_offline.bat`)

Double-click **`install_offline.bat`** to:
- Choose **[1] Portable Offline Setup** (uses bundled `runtime\python\`) or **[2] Virtual Environment Offline Setup** (installs from `wheelhouse\` into `.venv` using your existing Python 3.11–3.13).
- Optionally copy the app to a target directory (e.g. `C:\Tools\opc-ua-server`).
- Verify that every required Python module imports offline.
- Optionally create a Desktop shortcut (`OPC UA HMI Simulator.lnk`).
- Optionally add a Windows Firewall rule for inbound **TCP port `4840`** (run as Administrator if remote PCs need to connect).

Silent CLI flags supported by `install_offline.bat`:
```bat
install_offline.bat /portable /dir "C:\Tools\opc-ua-server" /shortcut /silent
install_offline.bat /venv /dir "C:\Tools\opc-ua-server" /firewall /silent
```

## Updating Tags or Scenarios Offline

- Open **`http://127.0.0.1:8080/settings`** to import your full `tags.json` (`schemaVersion: 2` or `1`) and Scenario JSON files directly through the browser (supports files up to 25 MB and hot-restarts the OPC UA server).
- Or replace `config\tags.json` directly on disk and restart `start_server.bat`.

## Verifying the Bundle Integrity (Optional)

```powershell
Get-FileHash .\opc-ua-server-offline-win-x64.zip -Algorithm SHA256
```
Compare with the value in `opc-ua-server-offline-win-x64.zip.sha256`.
