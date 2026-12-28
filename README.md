# Scripted OPC UA / DA Simulator for HMI Testing

A cross-platform Python OPC UA simulator with a **safe JSON scenario engine**, **pre-run validator & execution preview**, **no-code browser step editor**, **OPC DA item-ID mapping export**, and **acceptance test suite** — built with `asyncua 3.x` and zero frontend build dependencies.

## Features vs Requirements

| Req ID | Coverage |
|---|---|
| **OPC-01** | Configurable `asyncua 3.x` OPC UA server (`opc.tcp://0.0.0.0:4840/freeopcua/server/`), browseable `Simulator/<Group>/<Tag>`, read, subscribe, writes accepted on `rw` tags and rejected with `BadNotWritable` on `ro` tags |
| **OPC-02** | Shared in-memory `TagStore` + 1-to-1 OPC UA ↔ OPC DA item mapping (`daItemId`) exported via `GET /api/da-map` and `logs/opc_da_proxy_map.json` for a Windows COM UA Proxy for DA Client ([OPC UA Part 8, Annex A.4](https://reference.opcfoundation.org/specs/OPC-10000-8/a-4)) |
| **OPC-03** | Declarative `config/tags.json` (id, `daItemId`, group, dataType, initialValue, `ro`/`rw` access, unit, enumValues) and `config/project_mapping.json` (equipment → plug → tag & route definitions) |
| **SIM-01** | Reusable JSON scenarios with Start, Stop, and Reset; each run resets all tags to configured initial values |
| **SIM-02** | Pre-run validation reports unknown tags/incompatible values; every applied change is recorded with timestamp, scenario, sequence/step, op, tag, value, previous value, and status (UI + `logs/*.jsonl`) |
| **SIM-03** | Safe step allowlist implementing all 9 functions: `getTag`, `setTag`, `setTags`, `wait`, `waitUntil`, `rampTag`, `repeat`, `assertTag`, `log` (no `eval`/`exec`) |
| **SIM-04** | Parameterized composite sequences including `SetRoute(routeId)` with route lookup, validation before mutation, `setTags`, `assertTag`, signal aspect update, and logging |
| **SIM-05** | Standalone Python scenario runner (`scenario_runner.py`) supporting `setPlug`, `wait` (ms), and parameterized `call` against a live simulator API or local `TagStore` |
| **SIM-06** | Single `schemaVersion: 1` JSON file (`scenarios/default_scenarios.json`) holding both reusable `sequences` and `scenarios` |
| **SIM-07** | Zero-dependency browser **No-Code Step Editor** (`http://127.0.0.1:8080`) to create, edit, reorder, duplicate, delete, and save scenarios and reusable sequences |
| **SIM-08** | Full expansion pre-run validator catching unknown sequences, missing/unexpected/bad params, unknown equipment/plugs/tags, incompatible types/enums, invalid delays, and **recursive/cyclic calls**, plus flattened execution preview |
| **RS-01..RS-10** | 10 illustrative railway signalling scenarios (route cancel/reject, track occupancy, point fault, signal aspects, level crossing, TD movement, alarm lifecycle, comm loss, ARS) |
| **TR-01..TR-10** | 10 illustrative train-specific scenarios (scheduled/unscheduled entry, arrival/dwell/departure, hold/release, delay/recovery, platform reassignment, turnback, partial suppression, composition update, reporting loss/recovery) |
| **AT-01 / AT-02** | Automated tests in `tests/test_acceptance.py` verifying OPC UA `rw`/`ro` behavior, subscriptions, AT-02 motor replay sequence & repeatability, validation rules, and REST API |

## Project Structure

```text
opc-ua-server/
├── config.json                     # Endpoint, web host/port, file paths, time scale
├── config/
│   ├── tags.json                   # 63 configurable tags with OPC DA item IDs
│   └── project_mapping.json        # Equipment/plug mappings & route definitions
├── scenarios/
│   └── default_scenarios.json      # schemaVersion: 1 sequences & 24 scenarios
├── simulator/
│   ├── models.py                   # TagDef, ValidationIssue, PreviewStep, LogEntry, strict type checks
│   ├── tag_store.py                # Thread-safe shared TagStore
│   ├── da_adapter.py               # OPC UA-to-DA proxy mapping exporter (Part 8 Annex A.4)
│   ├── scenario_validator.py       # Pre-run validator, cycle detection, preview builder
│   ├── scenario_engine.py          # Safe async executor & JSONL logger
│   ├── opc_server.py               # asyncua 3.x server with ro/rw enforcement
│   └── web_server.py               # asyncio HTTP REST API & static UI server
├── web/
│   └── index.html                  # No-code step editor, tags, run log, OPC DA map
├── server.py                       # Unified entrypoint (OPC UA + Web Editor)
├── scenario_runner.py              # Standalone CLI runner (--list, --validate, --run)
├── test_client.py                  # OPC UA smoke test client
└── tests/
    └── test_acceptance.py          # Automated acceptance test suite (unittest)
```

## Quick Start

### 1. Setup

**Windows (PowerShell):**
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

**macOS / Linux:**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Run the Simulator + No-Code Step Editor

```bash
python server.py
```

- **OPC UA Endpoint:** `opc.tcp://0.0.0.0:4840/freeopcua/server/` (namespace `urn:opcua:hmi-simulator`, security `None`, anonymous)
- **No-Code Step Editor:** `http://127.0.0.1:8080`
- **Live Tags Window (separate pop-out):** `http://127.0.0.1:8080/live-tags` (auto-focuses on affected plugs/tags published by the active scenario, highlights value changes, and exports focused or all tags)
- **OPC UA Mapping / Export APIs:**
  - `GET /api/scenarios/affected` — published affected plugs & tags for the focused scenario
  - `GET /api/tags/export?format=xml&scope=focused` — standard OPC UA NodeSet2 XML for OPC UA client applications (`format=xml|json`, `scope=focused|all`)
  - `GET /api/da-map` — OPC UA-to-DA item mapping manifest (also written to `logs/opc_da_proxy_map.json`)
- **Scenario Controls:** **Start** and **Stop** are always enabled (clicking **Start** while running/paused cleanly restarts from initial values), plus **Pause / Resume** (freezes active delays and `waitUntil` timeouts accurately).

CLI options: `--config`, `--endpoint`, `--web-host`, `--web-port`, `--no-web`, `--time-scale`, `--log-level`.

### 3. Run Scenarios via CLI (`scenario_runner.py`)

```bash
# List all scenarios and reusable sequences
python scenario_runner.py --list

# Validate, publish affected plugs/tags, and export focused tags as OPC UA NodeSet2 XML
python scenario_runner.py --validate ReplayTwoPoints --export-opcua logs/replay_two_points.xml

# Run against a live running simulator (publishes focus to Live Tags window)
python scenario_runner.py --api http://127.0.0.1:8080 --run ReplayTwoPoints

# Control a running scenario on the live simulator
python scenario_runner.py --api http://127.0.0.1:8080 --pause
python scenario_runner.py --api http://127.0.0.1:8080 --resume
python scenario_runner.py --api http://127.0.0.1:8080 --stop

# Run AT-02 motor replay at 10x speed against the live simulator
python scenario_runner.py --api http://127.0.0.1:8080 --run AT02_MotorReplay --time-scale 0.1
```

### 4. Run Acceptance Tests & Smoke Client

```bash
# Full automated acceptance suite (OPC UA, SIM-01..08, RS/TR scenarios, AT-01, AT-02, Web API)
python -m unittest discover -s tests -v

# Quick OPC UA client smoke test (while server.py is running)
python test_client.py
```

## OPC DA Compatibility Note (OPC-02)

Classic **OPC DA** uses Windows COM/DCOM and cannot run natively on Linux or macOS. To connect an OPC DA HMI to this simulator:

1. Run `server.py` (on Windows, Linux, or macOS).
2. On the Windows host serving the HMI, configure an OPC UA-to-DA proxy/wrapper per **OPC UA Part 8, Annex A.4** pointing at this server's OPC UA endpoint.
3. Import the deterministic `daItemId` ↔ `opcuaNodeId` table from `logs/opc_da_proxy_map.json` (or `GET /api/da-map`) so both interfaces read/write the exact same underlying tags.

## Supported Scenario Operations (Safe Allowlist)

Scenario JSON files (`schemaVersion: 1`) never execute arbitrary Python. Allowed `op` values:

`getTag`, `setTag`, `setTags`, `setPlug`, `wait`, `waitUntil`, `rampTag`, `repeat`, `assertTag`, `log`, `call`, `setRoute`.

> All railway signalling and train scenarios use fictional equipment IDs on an isolated HMI test bench and are for HMI verification only.
