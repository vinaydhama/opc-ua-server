#!/usr/bin/env python3
"""
Automated acceptance tests covering OPC-01..03, SIM-01..08,
RS-01..10, TR-01..10, AT-01, AT-02, and the Web Editor REST API.

Run with:
    .venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from asyncua import Client, ua

from simulator.da_adapter import export_da_proxy_map
from simulator.opc_server import OpcUaSimulatorServer
from simulator.scenario_engine import ScenarioEngine
from simulator.scenario_validator import load_scenario_file
from simulator.tag_store import TagStore, load_project_mapping
from simulator.web_server import SimulatorWebServer

BASE_DIR = Path(__file__).resolve().parent.parent
TAGS_PATH = BASE_DIR / "config" / "tags.json"
MAPPING_PATH = BASE_DIR / "config" / "project_mapping.json"
SCENARIOS_PATH = BASE_DIR / "scenarios" / "default_scenarios.json"


def _http_req(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestScenarioValidationAndEngine(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.store = TagStore.from_json_file(TAGS_PATH)
        self.mapping = load_project_mapping(MAPPING_PATH)
        self.doc = load_scenario_file(SCENARIOS_PATH)
        self.tmp = tempfile.TemporaryDirectory()
        self.log_dir = Path(self.tmp.name)
        self.engine = ScenarioEngine(self.store, self.mapping, self.doc, log_dir=self.log_dir, time_scale=0.01)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    async def test_all_builtin_scenarios_validate_and_pass(self) -> None:
        names = sorted(self.doc["scenarios"].keys())
        self.assertGreaterEqual(len(names), 24)
        for name in names:
            val, status = await self.engine.run_to_completion(name, reset_first=True, time_scale=0.01)
            self.assertTrue(val.valid, f"{name} failed validation: {[i.to_dict() for i in val.issues]}")
            self.assertEqual(status, "passed", f"{name} failed execution: {self.engine.last_error}")

    async def test_sim06_replay_two_points_preview_and_execution(self) -> None:
        val, status = await self.engine.run_to_completion("ReplayTwoPoints", reset_first=True, time_scale=0.01)
        self.assertTrue(val.valid)
        self.assertEqual(status, "passed")
        self.assertEqual(len(val.preview), 6)
        self.assertEqual(val.preview[0].resolved_tag, "Points.P101.Direction")
        self.assertEqual(val.preview[2].resolved_tag, "Points.P101.LockStatus")
        self.assertEqual(val.preview[3].resolved_tag, "Points.P205.Direction")
        self.assertEqual(val.preview[5].resolved_tag, "Points.P205.LockStatus")
        self.assertEqual(self.store.get_value("Points.P101.Direction"), "Normal")
        self.assertEqual(self.store.get_value("Points.P101.LockStatus"), "Locked")
        self.assertEqual(self.store.get_value("Points.P205.Direction"), "Normal")
        self.assertEqual(self.store.get_value("Points.P205.LockStatus"), "Locked")

    async def test_sim04_set_route_valid_and_invalid(self) -> None:
        # Valid route R101 leaves R102 / T103 unchanged
        val, status = await self.engine.run_to_completion("SIM04_SetRoute_R101", reset_first=True, time_scale=0.01)
        self.assertTrue(val.valid)
        self.assertEqual(status, "passed")
        self.assertEqual(self.store.get_value("Tracks.T101.RouteState"), "RouteSet")
        self.assertEqual(self.store.get_value("Tracks.T102.RouteState"), "RouteSet")
        self.assertEqual(self.store.get_value("Signals.S101.Aspect"), "Green")
        self.assertEqual(self.store.get_value("Routes.R101.State"), "Set")
        self.assertEqual(self.store.get_value("Tracks.T103.RouteState"), "Clear")
        self.assertEqual(self.store.get_value("Routes.R102.State"), "Idle")

        # Invalid route fails BEFORE changing any tags
        self.doc["scenarios"]["BadRoute"] = [{"op": "setRoute", "routeId": "R999"}]
        self.store.set_value("Signals.S101.Aspect", "Red")
        bad_val, bad_status = await self.engine.run_to_completion("BadRoute", reset_first=False, time_scale=0.01)
        self.assertFalse(bad_val.valid)
        self.assertEqual(bad_status, "failed")
        self.assertEqual(bad_val.issues[0].code, "INVALID_ROUTE")
        self.assertEqual(self.store.get_value("Signals.S101.Aspect"), "Red")

    async def test_sim08_validation_rejects_bad_definitions(self) -> None:
        bad_doc = {
            "schemaVersion": 1,
            "sequences": {
                "SelfRec": {"parameters": {}, "steps": [{"op": "call", "sequence": "SelfRec", "args": {}}]},
                "LoopA": {"parameters": {}, "steps": [{"op": "call", "sequence": "LoopB", "args": {}}]},
                "LoopB": {"parameters": {}, "steps": [{"op": "call", "sequence": "LoopA", "args": {}}]},
                "NeedParam": {"parameters": {"point": "equipmentId", "delayMs": "integer"}, "steps": []},
            },
            "scenarios": {
                "RecursiveSelf": [{"op": "call", "sequence": "SelfRec", "args": {}}],
                "RecursiveCycle": [{"op": "call", "sequence": "LoopA", "args": {}}],
                "UnknownSeq": [{"op": "call", "sequence": "NoSuchSeq", "args": {}}],
                "MissingParam": [{"op": "call", "sequence": "NeedParam", "args": {"point": "P101"}}],
                "UnknownPlug": [{"op": "setPlug", "equipment": "P101", "plug": "NoSuchPlug", "value": "x"}],
                "BadTag": [{"op": "setTag", "tag": "DoesNotExist", "value": 1}],
                "BadType": [{"op": "setTag", "tag": "MotorSpeed", "value": "fast"}],
                "BadBool": [{"op": "setTag", "tag": "MotorSpeed", "value": True}],
                "BadEnum": [{"op": "setTag", "tag": "Signals.S101.Aspect", "value": "Purple"}],
                "BadDelay": [{"op": "wait", "durationMs": -10}],
                "BadOp": [{"op": "execPython", "code": "import os"}],
            },
        }
        eng = ScenarioEngine(self.store, self.mapping, bad_doc)
        expected_codes = {
            "RecursiveSelf": "RECURSIVE_CALL",
            "RecursiveCycle": "RECURSIVE_CALL",
            "UnknownSeq": "UNKNOWN_SEQUENCE",
            "MissingParam": "MISSING_PARAM",
            "UnknownPlug": "UNKNOWN_PLUG",
            "BadTag": "UNKNOWN_TAG",
            "BadType": "INCOMPATIBLE_VALUE",
            "BadBool": "INCOMPATIBLE_VALUE",
            "BadEnum": "INCOMPATIBLE_VALUE",
            "BadDelay": "INVALID_DELAY",
            "BadOp": "UNSUPPORTED_OP",
        }
        for name, code in expected_codes.items():
            res = eng.validate(name)
            self.assertFalse(res.valid, f"{name} should be invalid")
            codes = {i.code for i in res.issues}
            self.assertIn(code, codes, f"{name}: expected {code}, got {codes}")

    async def test_sim03_assert_failure_and_wait_until_timeout(self) -> None:
        self.doc["scenarios"]["FailAssert"] = [
            {"op": "setTag", "tag": "MotorSpeed", "value": 100.0},
            {"op": "assertTag", "tag": "MotorSpeed", "expected": 200.0},
        ]
        _, st1 = await self.engine.run_to_completion("FailAssert", time_scale=0.01)
        self.assertEqual(st1, "failed")
        self.assertIn("expected 200.0", self.engine.last_error or "")

        self.doc["scenarios"]["FailTimeout"] = [
            {"op": "waitUntil", "tag": "MotorRunning", "expected": True, "timeoutMs": 150, "pollMs": 30},
        ]
        _, st2 = await self.engine.run_to_completion("FailTimeout", time_scale=1.0)
        self.assertEqual(st2, "failed")
        self.assertIn("timeout", (self.engine.last_error or "").lower())

    async def test_at02_motor_replay_and_repeatability(self) -> None:
        def extract_transitions(logs):
            return [
                (e.tag, e.value)
                for e in logs
                if e.op in ("setTag", "setTags") and e.tag in ("MotorRunning", "MotorSpeed")
            ]

        expected_seq = [
            ("MotorRunning", True),
            ("MotorSpeed", 750.0),
            ("MotorSpeed", 1200.0),
            ("MotorRunning", False),
            ("MotorSpeed", 0.0),
        ]

        # Run 1
        self.engine.clear_logs()
        val1, st1 = await self.engine.run_to_completion("AT02_MotorReplay", reset_first=True, time_scale=0.01)
        self.assertTrue(val1.valid)
        self.assertEqual(st1, "passed")
        seq1 = extract_transitions(self.engine.logs)
        self.assertEqual(seq1, expected_seq)

        # Reset & Run 2 -> must produce identical sequence
        self.engine.reset()
        self.engine.clear_logs()
        val2, st2 = await self.engine.run_to_completion("AT02_MotorReplay", reset_first=True, time_scale=0.01)
        self.assertTrue(val2.valid)
        self.assertEqual(st2, "passed")
        seq2 = extract_transitions(self.engine.logs)
        self.assertEqual(seq2, expected_seq)


class TestOpcUaAndWebIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_at01_opcua_and_web_api(self) -> None:
        store = TagStore.from_json_file(TAGS_PATH)
        mapping = load_project_mapping(MAPPING_PATH)
        doc = load_scenario_file(SCENARIOS_PATH)

        opc_endpoint = "opc.tcp://127.0.0.1:4846/hmi-sim-test/"
        ns_uri = "urn:opcua:hmi-simulator"
        opc = OpcUaSimulatorServer(store, opc_endpoint, "Test Sim", "urn:opcua:test", ns_uri)
        await opc.init()

        with tempfile.TemporaryDirectory() as tmp:
            engine = ScenarioEngine(store, mapping, doc, log_dir=Path(tmp), time_scale=0.01)
            web = SimulatorWebServer(
                "127.0.0.1", 18086, BASE_DIR / "web", store, engine,
                Path(tmp) / "scenarios.json", opc_endpoint, ns_uri, lambda: opc.ns_idx,
            )
            await opc.start()
            await web.start()
            try:
                # 1. AT-01 over real OPC UA Client
                async with Client(opc_endpoint) as client:
                    ns = await client.get_namespace_index(ns_uri)
                    rw_node = client.get_node(ua.NodeId("Test.WritableCommand", ns))
                    ro_node = client.get_node(ua.NodeId("Test.ReadOnlyStatus", ns))
                    speed_node = client.get_node(ua.NodeId("MotorSpeed", ns))

                    self.assertEqual(await rw_node.read_value(), "IDLE")
                    self.assertEqual(await ro_node.read_value(), "READY")

                    # Writable tag write succeeds & syncs to TagStore
                    await rw_node.write_value("START_TEST", ua.VariantType.String)
                    await asyncio.sleep(0.3)
                    self.assertEqual(store.get_value("Test.WritableCommand"), "START_TEST")

                    # Read-only tag write MUST be rejected
                    with self.assertRaises(ua.UaStatusCodeError):
                        await ro_node.write_value("FORBIDDEN", ua.VariantType.String)

                    # Subscribe and verify simulator updates push to OPC UA client
                    received = []
                    class Handler:
                        def datachange_notification(self, node, val, _data):
                            received.append((node.nodeid.Identifier, val))
                    sub = await client.create_subscription(100, Handler())
                    await sub.subscribe_data_change(speed_node)
                    store.set_value("MotorSpeed", 750.0, source="sim")
                    await asyncio.sleep(0.3)
                    self.assertEqual(await speed_node.read_value(), 750.0)
                    self.assertTrue(any(tag == "MotorSpeed" and val == 750.0 for tag, val in received))
                    await sub.delete()

                # 2. OPC DA proxy map matches all tags
                da_map = export_da_proxy_map(store, opc_endpoint, ns_uri, opc.ns_idx)
                self.assertEqual(len(da_map["items"]), len(store.list_defs()))

                # 3. Web Editor REST API
                base = "http://127.0.0.1:18086"
                code, st = await asyncio.to_thread(_http_req, f"{base}/api/status")
                self.assertEqual(code, 200)
                self.assertEqual(st["namespaceIndex"], opc.ns_idx)

                code, _ = await asyncio.to_thread(
                    _http_req, f"{base}/api/tags/write", "POST",
                    {"tagId": "Test.ReadOnlyStatus", "value": "NOPE", "enforceWritable": True},
                )
                self.assertEqual(code, 403)

                code, val = await asyncio.to_thread(
                    _http_req, f"{base}/api/scenarios/validate", "POST",
                    {"scenario": "ReplayTwoPoints"},
                )
                self.assertEqual(code, 200)
                self.assertTrue(val["valid"])
                self.assertEqual(len(val["preview"]), 6)

                code, start_res = await asyncio.to_thread(
                    _http_req, f"{base}/api/scenarios/start", "POST",
                    {"scenario": "AT02_MotorReplay", "timeScale": 0.01},
                )
                self.assertEqual(code, 200)
                self.assertTrue(start_res["validation"]["valid"])

                for _ in range(40):
                    await asyncio.sleep(0.1)
                    _, st = await asyncio.to_thread(_http_req, f"{base}/api/status")
                    if st["engine"]["status"] != "running":
                        break
                self.assertEqual(st["engine"]["status"], "passed")
                self.assertEqual(store.get_value("MotorRunning"), False)
                self.assertEqual(store.get_value("MotorSpeed"), 0.0)
            finally:
                await web.stop()
                await opc.stop()


if __name__ == "__main__":
    unittest.main()
