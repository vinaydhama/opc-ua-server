# Plant Simulator OPC UA Server

A cross-platform Python OPC UA server built with [`asyncua`](https://github.com/FreeOpcUa/opcua-asyncio) that simulates industrial environment sensors, motors, a fluid tank with valve interlocks, operational events, and callable control methods.

## Files

- `server.py` — Main OPC UA server and simulation loop
- `config.json` — Endpoint, namespace, update interval, and simulation defaults
- `test_client.py` — Companion client to browse nodes, read/write values, subscribe to live updates/events, and call methods
- `requirements.txt` — Python dependency (`asyncua`)

## Quick Start

### 1. Set up the virtual environment

```bash
cd opc-ua-server
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Start the server

```bash
python server.py
```

Default endpoint: `opc.tcp://0.0.0.0:4840/freeopcua/server/`  
Namespace URI: `urn:opcua:plant-simulator` (typically `ns=2`)

Useful CLI overrides:

```bash
python server.py --endpoint opc.tcp://127.0.0.1:4841/freeopcua/server/ --interval 0.5 --log-level INFO
```

### 3. Run the test client (in another terminal)

```bash
source .venv/bin/activate
python test_client.py
```

## Address Space & Node Reference

All custom nodes live under `Objects/PlantSimulator` with deterministic string NodeIds (`ns=2;s=...`).

### Environment

| NodeId (`s=...`) | Type | Access | Description |
|---|---|---|---|
| `Environment.Temperature` | Double | Read | Ambient temperature (°C), oscillates around `TemperatureSetpoint` |
| `Environment.TemperatureSetpoint` | Double | Read/Write | Base target ambient temperature (°C) |
| `Environment.Humidity` | Double | Read | Relative humidity (%) |
| `Environment.Pressure` | Double | Read | Barometric pressure (bar) |

### Motors (`Motor1`, `Motor2`)

Replace `<M>` with `Motor1` or `Motor2`.

| NodeId (`s=...`) | Type | Access | Description |
|---|---|---|---|
| `Motors.<M>.Running` | Boolean | Read/Write | Run command / state (starts/stops motor) |
| `Motors.<M>.TargetSpeedRPM` | Double | Read/Write | Target speed setpoint (0–3600 RPM) |
| `Motors.<M>.SpeedRPM` | Double | Read | Measured shaft speed (ramps smoothly) |
| `Motors.<M>.CurrentAmps` | Double | Read | Simulated electrical current draw (A) |
| `Motors.<M>.BearingTemp` | Double | Read | Bearing temperature (°C); triggers fault above configured threshold |
| `Motors.<M>.Fault` | Boolean | Read/Write | Active fault status (forces motor off when `true`) |
| `Motors.<M>.RuntimeHours` | Double | Read | Accumulated runtime (hours) |
| `Motors.<M>.ResetFault` | Method | Call | Clears active fault and cools bearing temperature |

### Tanks (`Tank1`)

| NodeId (`s=...`) | Type | Access | Description |
|---|---|---|---|
| `Tanks.Tank1.LevelPercent` | Double | Read | Tank fill level (%) |
| `Tanks.Tank1.InletValveOpen` | Boolean | Read/Write | Inlet valve command (auto-closes at ≥99.5%) |
| `Tanks.Tank1.OutletValveOpen` | Boolean | Read/Write | Outlet valve command (auto-closes at ≤0.5%) |
| `Tanks.Tank1.FlowRateLPM` | Double | Read | Net flow rate (L/min) |
| `Tanks.Tank1.FluidTemp` | Double | Read | Fluid temperature (°C) |

### Controls & Events

| NodeId (`s=...`) | Type | Access | Description |
|---|---|---|---|
| `Controls.CycleCount` | Int64 | Read | Completed simulation cycles |
| `Controls.SimulationTimeSec` | Double | Read | Total elapsed simulation time (s) |
| `Controls.EmergencyStop` | Method | Call | Stops all motors and closes all inlet valves |
| `Controls.StartAll` | Method | Call | Starts all non-faulted motors |
| `Controls.ResetSimulation` | Method | Call | Resets counters, motors, and tank to initial defaults |

Custom `PlantEvent` events are emitted on `PlantSimulator` for motor start/stop, faults, high temperature, valve interlocks, and control method calls.

## Connecting External Clients

You can connect with **UaExpert**, **Prosys OPC UA Browser**, **Node-RED (`node-red-contrib-opcua`)**, **Ignition**, or any OPC UA client using:

- **Endpoint URL:** `opc.tcp://<server-host>:4840/freeopcua/server/`
- **Security Policy:** `None`
- **Authentication:** Anonymous

> **Note:** Classic **OPC DA** (COM/DCOM) is Windows-only and not included here. If you later need to expose these tags to legacy OPC DA clients, deploy an OPC UA–to–OPC DA wrapper/bridge on a Windows host pointing at this server's endpoint.
