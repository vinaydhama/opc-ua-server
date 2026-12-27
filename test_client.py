#!/usr/bin/env python3
"""
Test OPC UA client for Plant Simulator OPC UA Server (asyncua 3.x).

Connects to the server, browses PlantSimulator nodes, reads initial values,
subscribes to live data changes and events, writes a control command,
and invokes server methods.
"""

from __future__ import annotations

import argparse
import asyncio
import logging

from asyncua import Client, ua

LOGGER = logging.getLogger("opcua_client")
NAMESPACE_URI = "urn:opcua:plant-simulator"


class SubscriptionHandler:
    def datachange_notification(self, node, val, data) -> None:
        LOGGER.info("DataChange | %s = %s", node.nodeid.Identifier, val)

    def event_notification(self, event) -> None:
        msg = event.Message.Text if getattr(event, "Message", None) else event
        sev = getattr(event, "Severity", "?")
        LOGGER.info("Event      | [sev=%s] %s", sev, msg)


async def browse_tree(node, indent: int = 0) -> None:
    browse_name = (await node.read_browse_name()).Name
    node_class = await node.read_node_class()
    prefix = "  " * indent
    if node_class == ua.NodeClass.Variable:
        val = await node.read_value()
        print(f"{prefix}- {browse_name} ({node.nodeid.to_string()}) = {val}")
    elif node_class == ua.NodeClass.Method:
        print(f"{prefix}* {browse_name}() ({node.nodeid.to_string()})")
    else:
        print(f"{prefix}+ {browse_name} ({node.nodeid.to_string()})")
    for child in await node.get_children():
        child_class = await child.read_node_class()
        if child_class in (ua.NodeClass.Object, ua.NodeClass.Variable, ua.NodeClass.Method):
            await browse_tree(child, indent + 1)


async def run_test(endpoint: str, listen_sec: float) -> None:
    async with Client(url=endpoint) as client:
        ns_idx = await client.get_namespace_index(NAMESPACE_URI)
        LOGGER.info("Connected to %s (namespace index=%d)", endpoint, ns_idx)

        root_nid = ua.NodeId("PlantSimulator", ns_idx)
        root = client.get_node(root_nid)
        print("\n=== Browsing PlantSimulator ===")
        await browse_tree(root)
        print()

        # Subscribe to data changes & events
        handler = SubscriptionHandler()
        sub = await client.create_subscription(500, handler)
        watched_ids = [
            "Environment.Temperature",
            "Motors.Motor1.SpeedRPM",
            "Motors.Motor2.SpeedRPM",
            "Tanks.Tank1.LevelPercent",
            "Controls.CycleCount",
        ]
        for nid in watched_ids:
            await sub.subscribe_data_change(client.get_node(ua.NodeId(nid, ns_idx)))

        await sub.subscribe_events(root_nid, (ua.NodeIds.BaseEventType,))

        # Write test: start Motor2 and raise its target speed
        m2_running = client.get_node(ua.NodeId("Motors.Motor2.Running", ns_idx))
        m2_target = client.get_node(ua.NodeId("Motors.Motor2.TargetSpeedRPM", ns_idx))
        LOGGER.info("Setting Motor2 TargetSpeedRPM=900 and Running=True")
        await m2_target.write_value(900.0, ua.VariantType.Double)
        await m2_running.write_value(True, ua.VariantType.Boolean)

        LOGGER.info("Listening for %.1fs...", listen_sec)
        await asyncio.sleep(listen_sec)

        # Invoke EmergencyStop method and confirm motors stop
        controls = client.get_node(ua.NodeId("Controls", ns_idx))
        estop_nid = ua.NodeId("Controls.EmergencyStop", ns_idx)
        result = await controls.call_method(estop_nid)
        LOGGER.info("EmergencyStop returned: %s", result)

        await asyncio.sleep(1.0)
        m1_running = await client.get_node(ua.NodeId("Motors.Motor1.Running", ns_idx)).read_value()
        m2_running_val = await m2_running.read_value()
        LOGGER.info("Post-EStop status | Motor1.Running=%s, Motor2.Running=%s", m1_running, m2_running_val)

        # Reset simulation back to defaults
        reset_nid = ua.NodeId("Controls.ResetSimulation", ns_idx)
        reset_result = await controls.call_method(reset_nid)
        LOGGER.info("ResetSimulation returned: %s", reset_result)

        await asyncio.sleep(0.5)
        await sub.delete()


def main() -> None:
    parser = argparse.ArgumentParser(description="Test client for Plant Simulator OPC UA Server")
    parser.add_argument(
        "--endpoint",
        default="opc.tcp://127.0.0.1:4840/freeopcua/server/",
        help="OPC UA server endpoint URL",
    )
    parser.add_argument(
        "--listen-sec",
        type=float,
        default=4.0,
        help="Seconds to listen for subscription updates",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger("asyncua").setLevel(logging.WARNING)
    asyncio.run(run_test(args.endpoint, args.listen_sec))


if __name__ == "__main__":
    main()
