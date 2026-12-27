#!/usr/bin/env python3
"""
Plant Simulator OPC UA Server (using asyncua 3.x).

Exposes simulated industrial sensors, motors, tanks, alarms/events,
and control methods over OPC UA TCP with readable string NodeIds.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import random
import signal
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from asyncua import Server, ua
from asyncua.common.methods import uamethod
from asyncua.common.node import Node

LOGGER = logging.getLogger("opcua_server")
DEFAULT_CONFIG_PATH = Path(__file__).parent / "config.json"


def load_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def make_output_arg(name: str, datatype_id: ua.NodeId, description: str) -> ua.Argument:
    return ua.Argument(
        Name=name,
        DataType=datatype_id,
        ValueRank=-1,
        Description=ua.LocalizedText(description),
    )


@dataclass
class MotorNodes:
    name: str
    running: Node
    speed_rpm: Node
    target_speed_rpm: Node
    current_amps: Node
    bearing_temp: Node
    fault: Node
    runtime_hours: Node
    speed_state: float = 0.0
    bearing_temp_state: float = 24.0
    runtime_hours_state: float = 0.0
    prev_running: bool = False
    prev_fault: bool = False


@dataclass
class TankNodes:
    name: str
    level_pct: Node
    inlet_valve_open: Node
    outlet_valve_open: Node
    flow_rate_lpm: Node
    fluid_temp: Node
    level_state: float = 55.0
    fluid_temp_state: float = 22.0


@dataclass
class ServerContext:
    server: Server
    ns_idx: int
    config: dict[str, Any]
    event_gen: Any
    temperature: Node
    temperature_setpoint: Node
    humidity: Node
    pressure: Node
    cycle_count: Node
    sim_time_sec: Node
    motors: dict[str, MotorNodes] = field(default_factory=dict)
    tanks: dict[str, TankNodes] = field(default_factory=dict)
    cycle: int = 0
    elapsed_sec: float = 0.0
    high_temp_alarm_active: bool = False


async def add_obj(parent: Node, ns_idx: int, node_id_str: str, browse_name: str) -> Node:
    return await parent.add_object_with_id(
        ua.NodeId(node_id_str, ns_idx),
        ua.QualifiedName(browse_name, ns_idx),
    )


async def add_var(
    parent: Node,
    ns_idx: int,
    node_id_str: str,
    browse_name: str,
    initial_value: Any,
    variant_type: ua.VariantType,
    description: str,
    writable: bool = False,
) -> Node:
    """Create a variable node with a stable string NodeId and description."""
    node = await parent.add_variable_with_id(
        ua.NodeId(node_id_str, ns_idx),
        ua.QualifiedName(browse_name, ns_idx),
        ua.Variant(initial_value, variant_type),
    )
    await node.write_attribute(
        ua.AttributeIds.Description,
        ua.DataValue(ua.Variant(ua.LocalizedText(description), ua.VariantType.LocalizedText)),
    )
    if writable:
        await node.set_writable()
    return node


async def build_motor(
    motors_folder: Node,
    ns_idx: int,
    name: str,
    ambient_temp: float,
    initial_running: bool,
    initial_target_rpm: float,
) -> MotorNodes:
    motor_folder = await add_obj(motors_folder, ns_idx, f"Motors.{name}", name)

    running = await add_var(
        motor_folder, ns_idx, f"Motors.{name}.Running", "Running",
        initial_running, ua.VariantType.Boolean,
        f"{name} run command / state", writable=True,
    )
    target_speed_rpm = await add_var(
        motor_folder, ns_idx, f"Motors.{name}.TargetSpeedRPM", "TargetSpeedRPM",
        initial_target_rpm, ua.VariantType.Double,
        f"{name} target speed setpoint (RPM)", writable=True,
    )
    speed_rpm = await add_var(
        motor_folder, ns_idx, f"Motors.{name}.SpeedRPM", "SpeedRPM",
        initial_target_rpm if initial_running else 0.0, ua.VariantType.Double,
        f"{name} measured shaft speed (RPM)",
    )
    current_amps = await add_var(
        motor_folder, ns_idx, f"Motors.{name}.CurrentAmps", "CurrentAmps",
        0.0, ua.VariantType.Double,
        f"{name} electrical current draw (A)",
    )
    bearing_temp = await add_var(
        motor_folder, ns_idx, f"Motors.{name}.BearingTemp", "BearingTemp",
        ambient_temp, ua.VariantType.Double,
        f"{name} bearing temperature (deg C)",
    )
    fault = await add_var(
        motor_folder, ns_idx, f"Motors.{name}.Fault", "Fault",
        False, ua.VariantType.Boolean,
        f"{name} active fault status", writable=True,
    )
    runtime_hours = await add_var(
        motor_folder, ns_idx, f"Motors.{name}.RuntimeHours", "RuntimeHours",
        0.0, ua.VariantType.Double,
        f"{name} accumulated runtime (hours)",
    )

    motor = MotorNodes(
        name=name,
        running=running,
        speed_rpm=speed_rpm,
        target_speed_rpm=target_speed_rpm,
        current_amps=current_amps,
        bearing_temp=bearing_temp,
        fault=fault,
        runtime_hours=runtime_hours,
        speed_state=initial_target_rpm if initial_running else 0.0,
        bearing_temp_state=ambient_temp,
        prev_running=initial_running,
    )

    @uamethod
    async def reset_fault(_parent: ua.NodeId) -> str:
        await motor.fault.write_value(False)
        if motor.bearing_temp_state > ambient_temp + 10.0:
            motor.bearing_temp_state = ambient_temp + 5.0
            await motor.bearing_temp.write_value(round(motor.bearing_temp_state, 2))
        LOGGER.info("Method ResetFault executed for %s", name)
        return f"{name} fault cleared"

    await motor_folder.add_method_with_id(
        ua.NodeId(f"Motors.{name}.ResetFault", ns_idx),
        ua.QualifiedName("ResetFault", ns_idx),
        reset_fault,
        [],
        [make_output_arg("Result", ua.NodeIds.String, "Status message")],
    )

    return motor


async def build_tank(
    tanks_folder: Node,
    ns_idx: int,
    name: str,
    initial_level: float,
    ambient_temp: float,
) -> TankNodes:
    tank_folder = await add_obj(tanks_folder, ns_idx, f"Tanks.{name}", name)

    level_pct = await add_var(
        tank_folder, ns_idx, f"Tanks.{name}.LevelPercent", "LevelPercent",
        initial_level, ua.VariantType.Double,
        f"{name} fill level (%)",
    )
    inlet_valve_open = await add_var(
        tank_folder, ns_idx, f"Tanks.{name}.InletValveOpen", "InletValveOpen",
        True, ua.VariantType.Boolean,
        f"{name} inlet valve open command", writable=True,
    )
    outlet_valve_open = await add_var(
        tank_folder, ns_idx, f"Tanks.{name}.OutletValveOpen", "OutletValveOpen",
        False, ua.VariantType.Boolean,
        f"{name} outlet valve open command", writable=True,
    )
    flow_rate_lpm = await add_var(
        tank_folder, ns_idx, f"Tanks.{name}.FlowRateLPM", "FlowRateLPM",
        0.0, ua.VariantType.Double,
        f"{name} net flow rate (L/min)",
    )
    fluid_temp = await add_var(
        tank_folder, ns_idx, f"Tanks.{name}.FluidTemp", "FluidTemp",
        ambient_temp - 2.0, ua.VariantType.Double,
        f"{name} fluid temperature (deg C)",
    )
    return TankNodes(
        name=name,
        level_pct=level_pct,
        inlet_valve_open=inlet_valve_open,
        outlet_valve_open=outlet_valve_open,
        flow_rate_lpm=flow_rate_lpm,
        fluid_temp=fluid_temp,
        level_state=initial_level,
        fluid_temp_state=ambient_temp - 2.0,
    )


async def emit_event(ctx: ServerContext, message: str, severity: int = 200) -> None:
    try:
        ctx.event_gen.event.Message = ua.LocalizedText(message)
        ctx.event_gen.event.Severity = ua.UInt16(severity)
        await ctx.event_gen.trigger(message=message)
    except Exception:
        LOGGER.exception("Failed to emit OPC UA event: %s", message)


async def build_server(config: dict[str, Any]) -> ServerContext:
    server = Server()
    await server.init()

    server.set_endpoint(config["endpoint"])
    server.set_server_name(config["server_name"])
    await server.set_application_uri(config["application_uri"])
    # Allow anonymous connections for easy testing with any OPC UA client
    server.set_security_policy([ua.SecurityPolicyType.NoSecurity])

    ns_idx = await server.register_namespace(config["namespace_uri"])
    sim_cfg = config.get("simulation", {})
    ambient_temp = float(sim_cfg.get("ambient_temperature_c", 24.0))
    base_humidity = float(sim_cfg.get("base_humidity_pct", 48.0))
    base_pressure = float(sim_cfg.get("base_pressure_bar", 1.013))
    initial_tank_level = float(sim_cfg.get("initial_tank_level_pct", 55.0))

    objects = server.nodes.objects
    root_folder = await add_obj(objects, ns_idx, "PlantSimulator", "PlantSimulator")

    # Environment sensors
    env_folder = await add_obj(root_folder, ns_idx, "Environment", "Environment")
    temperature = await add_var(
        env_folder, ns_idx, "Environment.Temperature", "Temperature",
        ambient_temp, ua.VariantType.Double,
        "Ambient temperature (deg C)",
    )
    temperature_setpoint = await add_var(
        env_folder, ns_idx, "Environment.TemperatureSetpoint", "TemperatureSetpoint",
        ambient_temp, ua.VariantType.Double,
        "Target ambient temperature setpoint (deg C)", writable=True,
    )
    humidity = await add_var(
        env_folder, ns_idx, "Environment.Humidity", "Humidity",
        base_humidity, ua.VariantType.Double,
        "Relative humidity (%)",
    )
    pressure = await add_var(
        env_folder, ns_idx, "Environment.Pressure", "Pressure",
        base_pressure, ua.VariantType.Double,
        "Barometric pressure (bar)",
    )

    # Motors
    motors_folder = await add_obj(root_folder, ns_idx, "Motors", "Motors")
    motor1 = await build_motor(motors_folder, ns_idx, "Motor1", ambient_temp, True, 1450.0)
    motor2 = await build_motor(motors_folder, ns_idx, "Motor2", ambient_temp, False, 1200.0)

    # Tanks
    tanks_folder = await add_obj(root_folder, ns_idx, "Tanks", "Tanks")
    tank1 = await build_tank(tanks_folder, ns_idx, "Tank1", initial_tank_level, ambient_temp)

    # Controls & diagnostics
    controls_folder = await add_obj(root_folder, ns_idx, "Controls", "Controls")
    cycle_count = await add_var(
        controls_folder, ns_idx, "Controls.CycleCount", "CycleCount",
        0, ua.VariantType.Int64,
        "Number of completed simulation update cycles",
    )
    sim_time_sec = await add_var(
        controls_folder, ns_idx, "Controls.SimulationTimeSec", "SimulationTimeSec",
        0.0, ua.VariantType.Double,
        "Total elapsed simulation time (seconds)",
    )

    # Custom event type for operational alerts (Severity is inherited from BaseEventType)
    plant_event_type = await server.create_custom_event_type(
        ns_idx,
        "PlantEvent",
        ua.NodeIds.BaseEventType,
    )
    event_gen = await server.get_event_generator(plant_event_type.nodeid, root_folder.nodeid)
    event_gen.event.SourceName = "PlantSimulator"

    ctx = ServerContext(
        server=server,
        ns_idx=ns_idx,
        config=config,
        event_gen=event_gen,
        temperature=temperature,
        temperature_setpoint=temperature_setpoint,
        humidity=humidity,
        pressure=pressure,
        cycle_count=cycle_count,
        sim_time_sec=sim_time_sec,
        motors={"Motor1": motor1, "Motor2": motor2},
        tanks={"Tank1": tank1},
    )

    @uamethod
    async def emergency_stop(_parent: ua.NodeId) -> str:
        for motor in ctx.motors.values():
            await motor.running.write_value(False)
        for tank in ctx.tanks.values():
            await tank.inlet_valve_open.write_value(False)
        msg = "EmergencyStop executed: all motors stopped and inlet valves closed"
        LOGGER.warning(msg)
        await emit_event(ctx, msg, severity=800)
        return msg

    @uamethod
    async def start_all(_parent: ua.NodeId) -> str:
        started: list[str] = []
        skipped: list[str] = []
        for name, motor in ctx.motors.items():
            if await motor.fault.read_value():
                skipped.append(name)
            else:
                await motor.running.write_value(True)
                started.append(name)
        msg = f"Started: {started or 'none'}; Skipped (faulted): {skipped or 'none'}"
        LOGGER.info("StartAll executed: %s", msg)
        await emit_event(ctx, msg, severity=200)
        return msg

    @uamethod
    async def reset_simulation(_parent: ua.NodeId) -> str:
        ctx.cycle = 0
        ctx.elapsed_sec = 0.0
        ctx.high_temp_alarm_active = False
        await ctx.cycle_count.write_value(0)
        await ctx.sim_time_sec.write_value(0.0)
        await ctx.temperature_setpoint.write_value(ambient_temp)

        for name, motor in ctx.motors.items():
            is_m1 = name == "Motor1"
            await motor.running.write_value(is_m1)
            await motor.fault.write_value(False)
            await motor.target_speed_rpm.write_value(1450.0 if is_m1 else 1200.0)
            motor.speed_state = 1450.0 if is_m1 else 0.0
            motor.bearing_temp_state = ambient_temp
            motor.runtime_hours_state = 0.0
            motor.prev_running = is_m1
            motor.prev_fault = False
            await motor.speed_rpm.write_value(round(motor.speed_state, 2))
            await motor.bearing_temp.write_value(round(motor.bearing_temp_state, 2))
            await motor.runtime_hours.write_value(0.0)

        for tank in ctx.tanks.values():
            tank.level_state = initial_tank_level
            tank.fluid_temp_state = ambient_temp - 2.0
            await tank.inlet_valve_open.write_value(True)
            await tank.outlet_valve_open.write_value(False)
            await tank.level_pct.write_value(round(tank.level_state, 2))
            await tank.fluid_temp.write_value(round(tank.fluid_temp_state, 2))

        msg = "Simulation reset to initial defaults"
        LOGGER.info(msg)
        await emit_event(ctx, msg, severity=150)
        return msg

    result_arg = [make_output_arg("Result", ua.NodeIds.String, "Status message")]
    await controls_folder.add_method_with_id(
        ua.NodeId("Controls.EmergencyStop", ns_idx),
        ua.QualifiedName("EmergencyStop", ns_idx),
        emergency_stop,
        [],
        result_arg,
    )
    await controls_folder.add_method_with_id(
        ua.NodeId("Controls.StartAll", ns_idx),
        ua.QualifiedName("StartAll", ns_idx),
        start_all,
        [],
        result_arg,
    )
    await controls_folder.add_method_with_id(
        ua.NodeId("Controls.ResetSimulation", ns_idx),
        ua.QualifiedName("ResetSimulation", ns_idx),
        reset_simulation,
        [],
        result_arg,
    )

    return ctx


async def simulation_step(ctx: ServerContext, dt: float) -> None:
    sim_cfg = ctx.config.get("simulation", {})
    base_humidity = float(sim_cfg.get("base_humidity_pct", 48.0))
    base_pressure = float(sim_cfg.get("base_pressure_bar", 1.013))
    fault_temp = float(sim_cfg.get("motor_bearing_fault_temp_c", 85.0))

    ctx.cycle += 1
    ctx.elapsed_sec += dt
    t = ctx.elapsed_sec

    # Environment simulation anchored to writable TemperatureSetpoint
    setpoint = float(await ctx.temperature_setpoint.read_value())
    temp_val = setpoint + 1.8 * math.sin(t / 15.0) + random.uniform(-0.15, 0.15)
    humidity_val = min(100.0, max(0.0, base_humidity + 4.0 * math.cos(t / 25.0) + random.uniform(-0.3, 0.3)))
    pressure_val = base_pressure + 0.008 * math.sin(t / 40.0) + random.uniform(-0.001, 0.001)

    await ctx.temperature.write_value(round(temp_val, 2))
    await ctx.humidity.write_value(round(humidity_val, 2))
    await ctx.pressure.write_value(round(pressure_val, 4))

    if temp_val > setpoint + 15.0 and not ctx.high_temp_alarm_active:
        ctx.high_temp_alarm_active = True
        await emit_event(ctx, f"High ambient temperature: {temp_val:.2f} C", severity=700)
    elif temp_val <= setpoint + 12.0 and ctx.high_temp_alarm_active:
        ctx.high_temp_alarm_active = False

    # Motors simulation
    for name, motor in ctx.motors.items():
        running = bool(await motor.running.read_value())
        fault = bool(await motor.fault.read_value())
        target_rpm = max(0.0, min(3600.0, float(await motor.target_speed_rpm.read_value())))

        if running and fault:
            running = False
            await motor.running.write_value(False)

        if running != motor.prev_running:
            state_str = "started" if running else "stopped"
            await emit_event(ctx, f"{name} {state_str}", severity=200)
            motor.prev_running = running

        if fault and not motor.prev_fault:
            await emit_event(ctx, f"{name} entered FAULT state", severity=900)
        motor.prev_fault = fault

        desired_rpm = target_rpm if running else 0.0
        max_delta = 180.0 * dt  # smooth ramp rate (RPM/s)
        diff = desired_rpm - motor.speed_state
        if abs(diff) <= max_delta:
            motor.speed_state = desired_rpm
        else:
            motor.speed_state += math.copysign(max_delta, diff)

        measured_rpm = max(0.0, motor.speed_state + (random.uniform(-4.0, 4.0) if running else 0.0))
        load_ratio = motor.speed_state / 1800.0
        current = 0.0 if motor.speed_state < 1.0 else (2.5 + 14.0 * load_ratio + random.uniform(-0.25, 0.25))

        target_bearing_temp = temp_val + (34.0 * load_ratio if running else 0.0)
        motor.bearing_temp_state += (target_bearing_temp - motor.bearing_temp_state) * min(1.0, 0.08 * dt)
        motor.bearing_temp_state += random.uniform(-0.08, 0.08)

        if motor.bearing_temp_state >= fault_temp and not fault:
            await motor.fault.write_value(True)
            await motor.running.write_value(False)
            await emit_event(
                ctx,
                f"{name} over-temperature fault ({motor.bearing_temp_state:.1f} C)",
                severity=950,
            )

        if running:
            motor.runtime_hours_state += dt / 3600.0

        await motor.speed_rpm.write_value(round(measured_rpm, 2))
        await motor.current_amps.write_value(round(max(0.0, current), 2))
        await motor.bearing_temp.write_value(round(motor.bearing_temp_state, 2))
        await motor.runtime_hours.write_value(round(motor.runtime_hours_state, 5))

    # Tank simulation
    for tank in ctx.tanks.values():
        inlet = bool(await tank.inlet_valve_open.read_value())
        outlet = bool(await tank.outlet_valve_open.read_value())

        inflow_lpm = 42.0 if inlet and tank.level_state < 100.0 else 0.0
        outflow_lpm = 28.0 if outlet and tank.level_state > 0.0 else 0.0
        net_flow = inflow_lpm - outflow_lpm

        # Map L/min to %/sec for visible test movement (1000 L tank scaled x10)
        tank.level_state = max(0.0, min(100.0, tank.level_state + (net_flow / 30.0) * dt))
        if tank.level_state >= 99.5 and inlet:
            await tank.inlet_valve_open.write_value(False)
            await emit_event(ctx, f"{tank.name} high-level interlock closed inlet valve", severity=500)
        elif tank.level_state <= 0.5 and outlet:
            await tank.outlet_valve_open.write_value(False)
            await emit_event(ctx, f"{tank.name} low-level interlock closed outlet valve", severity=500)

        target_fluid = temp_val - 2.0 + 0.03 * tank.level_state
        tank.fluid_temp_state += (target_fluid - tank.fluid_temp_state) * min(1.0, 0.04 * dt)

        await tank.level_pct.write_value(round(tank.level_state, 2))
        await tank.flow_rate_lpm.write_value(round(net_flow + random.uniform(-0.2, 0.2), 2))
        await tank.fluid_temp.write_value(round(tank.fluid_temp_state, 2))

    await ctx.cycle_count.write_value(ctx.cycle)
    await ctx.sim_time_sec.write_value(round(ctx.elapsed_sec, 2))


async def run_server(config: dict[str, Any]) -> None:
    ctx = await build_server(config)
    interval = max(0.1, float(config.get("update_interval_sec", 1.0)))

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    async with ctx.server:
        LOGGER.info("============================================================")
        LOGGER.info("OPC UA Server started")
        LOGGER.info("Endpoint  : %s", config["endpoint"])
        LOGGER.info("Namespace : %s (ns=%d)", config["namespace_uri"], ctx.ns_idx)
        LOGGER.info("Update    : %.2fs", interval)
        LOGGER.info("Sample NodeIds:")
        LOGGER.info("  ns=%d;s=Environment.Temperature", ctx.ns_idx)
        LOGGER.info("  ns=%d;s=Motors.Motor1.Running (writable)", ctx.ns_idx)
        LOGGER.info("  ns=%d;s=Motors.Motor1.SpeedRPM", ctx.ns_idx)
        LOGGER.info("  ns=%d;s=Tanks.Tank1.LevelPercent", ctx.ns_idx)
        LOGGER.info("  ns=%d;s=Controls.EmergencyStop (method)", ctx.ns_idx)
        LOGGER.info("============================================================")

        while not stop_event.is_set():
            await simulation_step(ctx, interval)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    LOGGER.info("OPC UA Server stopped cleanly.")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Simulated Plant OPC UA Server")
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to JSON config file (default: {DEFAULT_CONFIG_PATH.name})",
    )
    parser.add_argument(
        "--endpoint",
        type=str,
        default=None,
        help="Override endpoint URL from config (e.g. opc.tcp://127.0.0.1:4840/freeopcua/server/)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=None,
        help="Override simulation update interval in seconds",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    if args.log_level != "DEBUG":
        logging.getLogger("asyncua").setLevel(logging.WARNING)

    config = load_config(args.config)
    if args.endpoint:
        config["endpoint"] = args.endpoint
    if args.interval is not None:
        config["update_interval_sec"] = args.interval

    try:
        asyncio.run(run_server(config))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
