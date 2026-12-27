#!/usr/bin/env python3
"""
Quick OPC UA client smoke test for the HMI Test Simulator (asyncua 3.x).

Verifies:
  - Browsing the Simulator address space
  - Reading initial values
  - Subscribing to live data changes
  - Writing to a writable tag succeeds
  - Writing to a read-only tag is rejected (BadNotWritable)
"""

from __future__ import annotations

import argparse
import asyncio
import logging

from asyncua import Client, ua

LOGGER = logging.getLogger("opcua_client")
NAMESPACE_URI = "urn:opcua:hmi-simulator"


class SubHandler:
    def datachange_notification(self, node, val, _data) -> None:
        LOGGER.info("DataChange | %s = %r", node.nodeid.Identifier, val)


async def run_smoke(endpoint: str) -> None:
    async with Client(url=endpoint) as client:
        ns_idx = await client.get_namespace_index(NAMESPACE_URI)
        LOGGER.info("Connected to %s (ns=%d)", endpoint, ns_idx)

        root = client.get_node(ua.NodeId("Simulator", ns_idx))
        groups = await root.get_children()
        LOGGER.info("Groups under Simulator: %d", len(groups))

        rw_node = client.get_node(ua.NodeId("Test.WritableCommand", ns_idx))
        ro_node = client.get_node(ua.NodeId("Test.ReadOnlyStatus", ns_idx))

        sub = await client.create_subscription(200, SubHandler())
        await sub.subscribe_data_change(rw_node)
        await sub.subscribe_data_change(ro_node)

        LOGGER.info("Initial RW=%r, RO=%r", await rw_node.read_value(), await ro_node.read_value())

        # Write to writable tag -> must succeed
        await rw_node.write_value("HMI_TEST_CMD", ua.VariantType.String)
        await asyncio.sleep(0.3)
        LOGGER.info("Updated RW=%r", await rw_node.read_value())

        # Write to read-only tag -> must be rejected
        try:
            await ro_node.write_value("SHOULD_FAIL", ua.VariantType.String)
            raise AssertionError("Expected write to read-only tag to be rejected!")
        except ua.UaStatusCodeError as exc:
            LOGGER.info("Read-only write rejected as expected: %s", exc)

        # Reset back via OPC UA method
        controls = client.get_node(ua.NodeId("Controls", ns_idx))
        res = await controls.call_method(ua.NodeId("Controls.ResetAll", ns_idx))
        LOGGER.info("ResetAll returned: %s", res)

        await asyncio.sleep(0.3)
        await sub.delete()


def main() -> None:
    parser = argparse.ArgumentParser(description="OPC UA smoke test client")
    parser.add_argument("--endpoint", default="opc.tcp://127.0.0.1:4840/freeopcua/server/")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    logging.getLogger("asyncua").setLevel(logging.WARNING)
    asyncio.run(run_smoke(args.endpoint))


if __name__ == "__main__":
    main()
