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
TAGS_PATH = BASE_DIR / "config" / "demo_tags.json"
MAPPING_PATH = BASE_DIR / "config" / "project_mapping.json"
SCENARIOS_PATH = BASE_DIR / "scenarios" / "default_scenarios.json"
V2_TAGS_PATH = BASE_DIR / "config" / "tags.json"
V2_SCENARIOS_PATH = BASE_DIR / "scenarios" / "sgp_scenarios.json"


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

    async def test_affected_plugs_and_tags_published(self) -> None:
        val = self.engine.validate("ReplayTwoPoints", publish_focus=True)
        self.assertTrue(val.valid)
        self.assertEqual(
            val.affected_tags,
            [
                "Points.P101.Direction",
                "Points.P101.LockStatus",
                "Points.P205.Direction",
                "Points.P205.LockStatus",
            ],
        )
        self.assertEqual(
            [(p["equipment"], p["plug"], p["tagId"]) for p in val.affected_plugs],
            [
                ("P101", "Direction", "Points.P101.Direction"),
                ("P101", "LockStatus", "Points.P101.LockStatus"),
                ("P205", "Direction", "Points.P205.Direction"),
                ("P205", "LockStatus", "Points.P205.LockStatus"),
            ],
        )
        self.assertEqual(self.engine.focused_scenario, "ReplayTwoPoints")
        published_file = self.log_dir / "active_scenario_tags.json"
        self.assertTrue(published_file.exists())
        saved = json.loads(published_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["scenario"], "ReplayTwoPoints")
        self.assertEqual(saved["affectedTags"], val.affected_tags)

    async def test_pause_resume_and_restart_on_start(self) -> None:
        # Start a scenario slow enough to pause mid-run
        self.doc["scenarios"]["SlowPauseTest"] = [
            {"op": "setTag", "tag": "MotorRunning", "value": True},
            {"op": "wait", "durationMs": 400},
            {"op": "setTag", "tag": "MotorSpeed", "value": 500.0},
            {"op": "wait", "durationMs": 400},
            {"op": "setTag", "tag": "MotorSpeed", "value": 1000.0},
        ]
        val = await self.engine.start("SlowPauseTest", time_scale=1.0)
        self.assertTrue(val.valid)
        await asyncio.sleep(0.1)
        self.assertTrue(self.engine.pause())
        self.assertEqual(self.engine.status, "paused")
        # Wait longer than the remaining step delay — must NOT advance while paused!
        await asyncio.sleep(0.45)
        self.assertEqual(self.engine.status, "paused")
        self.assertEqual(self.store.get_value("MotorSpeed"), 0.0)

        # Resume and confirm it finishes cleanly
        self.assertTrue(self.engine.resume())
        self.assertEqual(self.engine.status, "running")
        assert self.engine._task is not None
        await self.engine._task
        self.assertEqual(self.engine.status, "passed")
        self.assertEqual(self.store.get_value("MotorSpeed"), 1000.0)

        # Start while paused -> cleanly restarts without error!
        await self.engine.start("SlowPauseTest", time_scale=1.0)
        await asyncio.sleep(0.1)
        self.assertTrue(self.engine.pause())
        val_restart = await self.engine.start("ReplayTwoPoints", time_scale=0.01, restart_if_running=True)
        self.assertTrue(val_restart.valid)
        assert self.engine._task is not None
        await self.engine._task
        self.assertEqual(self.engine.status, "passed")
        self.assertEqual(self.engine.active_scenario, "ReplayTwoPoints")

        # Stop while paused -> immediately exits to stopped
        await self.engine.start("SlowPauseTest", time_scale=1.0)
        await asyncio.sleep(0.1)
        self.assertTrue(self.engine.pause())
        self.engine.stop()
        assert self.engine._task is not None
        await asyncio.wait_for(self.engine._task, timeout=1.0)
        self.assertEqual(self.engine.status, "stopped")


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
                self.assertEqual(len(val["affectedPlugs"]), 4)

                # Separate Live Tags window endpoint serves HTML
                def _http_raw(url: str) -> tuple[int, bytes, str]:
                    with urllib.request.urlopen(url, timeout=10) as resp:
                        return resp.status, resp.read(), resp.headers.get("Content-Type", "")

                live_code, live_body, live_ct = await asyncio.to_thread(_http_raw, f"{base}/live-tags")
                self.assertEqual(live_code, 200)
                self.assertIn("text/html", live_ct)
                self.assertIn(b"Live Tags Monitor", live_body)

                # Published affected plugs/tags available via API
                aff_code, aff = await asyncio.to_thread(_http_req, f"{base}/api/scenarios/affected")
                self.assertEqual(aff_code, 200)
                self.assertEqual(aff["scenario"], "ReplayTwoPoints")
                self.assertEqual(len(aff["affectedTags"]), 4)

                # Export focused tags as standard OPC UA NodeSet2 XML
                xml_code, xml_bytes, xml_ct = await asyncio.to_thread(
                    _http_raw, f"{base}/api/tags/export?format=xml&scope=focused",
                )
                self.assertEqual(xml_code, 200)
                self.assertIn("application/xml", xml_ct)
                import xml.etree.ElementTree as ET
                xml_root = ET.fromstring(xml_bytes)
                ua_vars = xml_root.findall(".//{http://opcfoundation.org/UA/2011/03/UANodeSet.xsd}UAVariable")
                exported_ids = {v.attrib["NodeId"] for v in ua_vars}
                self.assertEqual(
                    exported_ids,
                    {
                        "ns=1;s=Points.P101.Direction",
                        "ns=1;s=Points.P101.LockStatus",
                        "ns=1;s=Points.P205.Direction",
                        "ns=1;s=Points.P205.LockStatus",
                    },
                )

                # Export focused tags as OPC UA client JSON
                json_code, exp_json = await asyncio.to_thread(
                    _http_req, f"{base}/api/tags/export?format=json&scope=focused",
                )
                self.assertEqual(json_code, 200)
                self.assertEqual(exp_json["nodeCount"], 4)
                self.assertEqual(exp_json["scope"], "focused")
                self.assertIn("P101.Direction", exp_json["nodes"][0]["plugs"])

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


class TestSchemaV2Support(unittest.IsolatedAsyncioTestCase):
    def test_v2_tags_json_counts_and_auto_mapping(self) -> None:
        raw = json.loads(V2_TAGS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(raw["schemaVersion"], 2)
        store = TagStore.from_json_file(V2_TAGS_PATH)
        summary = store.schema_summary()
        self.assertEqual(summary["schemaVersion"], 2)
        self.assertEqual(summary["equipmentCount"], raw["summary"]["equipmentCount"])
        self.assertEqual(summary["publishedPlugCount"], raw["summary"]["publishedPlugCount"])
        self.assertEqual(summary["unresolvedStatusCount"], raw["summary"]["unresolvedStatusCount"])
        self.assertEqual(summary["equipmentCount"], 96)
        self.assertEqual(summary["publishedPlugCount"], 334)
        self.assertEqual(summary["unresolvedStatusCount"], 322)

        # Verify each Point received 8 separate published plugs and each Signal received 1.
        mapping = store.merge_equipment_mapping(load_project_mapping(MAPPING_PATH))
        adv = mapping["equipment"]["ADV_01_ORY"]
        self.assertEqual(adv["type"], "Points")
        self.assertEqual(len(adv["plugs"]), 8)
        self.assertEqual(adv["plugs"]["PointPositionStatus"], "Points.ADV_01_ORY.PointPositionStatus")
        self.assertEqual(mapping["equipment"]["CEA_V1_P"]["plugs"]["SignalState"], "Signals.CEA_V1_P.SignalState")
        # Tracks have 0 explicit OPC UA paths — nothing fabricated
        self.assertEqual(mapping["equipment"]["VP_01"]["plugs"], {})

    def test_v2_auto_generates_plugs_and_substitutes_identifier_when_tags_omitted(self) -> None:
        v2_doc = {
            "schemaVersion": 2,
            "equipmentTypes": {
                "ElectricalSections": {
                    "ghilSymbol": "ElectricalSection",
                    "properties": [
                        {
                            "key": "ElectricalSectionStatus",
                            "dataType": "Int32",
                            "defaultValue": -1,
                            "opcUaRelativePath": "ABS_HT_[IDENTIFIER].AnonymousMessageFromWSICtoTS.GSC.iEqpState",
                            "clusterName": "TrackFMO",
                            "autoSubscription": True,
                        },
                        {
                            "key": "MovementAuthorizationStatus",
                            "dataType": "Int32",
                            "defaultValue": 2,
                            "opcUaRelativePath": "[IDENTIFIER]_AUM.ElectricalSection_TrainMovementRestriction_State.GSC.iEqpState",
                            "clusterName": "TrackFMO",
                            "autoSubscription": True,
                        },
                        {
                            "key": "WSICIdentifier",
                            "dataType": "String",
                            "defaultValue": "",
                            "opcUaRelativePath": None,
                            "clusterName": "",
                            "autoSubscription": False,
                        },
                    ],
                },
            },
            "equipment": {
                "ElectricalSections": [
                    {"name": "SE_NORTH", "systemDbId": "101", "attributes": {"name": "SE_NORTH"}},
                    {"name": "SE_SOUTH", "systemDbId": "102", "attributes": {"name": "SE_SOUTH"}},
                ],
            },
            # Explicitly override one plug to rw + custom initialValue while others are auto-generated
            "tags": [
                {
                    "id": "ElectricalSections.SE_NORTH.ElectricalSectionStatus",
                    "daItemId": "ElectricalSections.SE_NORTH.ElectricalSectionStatus",
                    "group": "ElectricalSections",
                    "equipment": "SE_NORTH",
                    "property": "ElectricalSectionStatus",
                    "dataType": "Int32",
                    "initialValue": 7,
                    "access": "rw",
                }
            ],
        }
        store = TagStore.from_dict(v2_doc)
        summary = store.schema_summary()
        self.assertEqual(summary["equipmentCount"], 2)
        self.assertEqual(summary["publishedPlugCount"], 4)  # 2 eq * 2 explicit-path props
        self.assertEqual(summary["unresolvedStatusCount"], 2)  # 2 eq * 1 null-path prop

        north_status = store.get_def("ElectricalSections.SE_NORTH.ElectricalSectionStatus")
        self.assertEqual(north_status.initial_value, 7)
        self.assertTrue(north_status.writable)
        self.assertEqual(
            north_status.opcua_relative_path,
            "ABS_HT_SE_NORTH.AnonymousMessageFromWSICtoTS.GSC.iEqpState",
        )
        self.assertTrue(north_status.auto_subscription)

        south_aum = store.get_def("ElectricalSections.SE_SOUTH.MovementAuthorizationStatus")
        self.assertEqual(south_aum.initial_value, 2)
        self.assertFalse(south_aum.writable)
        self.assertEqual(
            south_aum.opcua_relative_path,
            "SE_SOUTH_AUM.ElectricalSection_TrainMovementRestriction_State.GSC.iEqpState",
        )

    async def test_v2_sgp_scenarios_validate_and_pass(self) -> None:
        store = TagStore.from_json_file(V2_TAGS_PATH)
        mapping = store.merge_equipment_mapping(load_project_mapping(MAPPING_PATH))
        doc = load_scenario_file(V2_SCENARIOS_PATH)
        with tempfile.TemporaryDirectory() as td:
            engine = ScenarioEngine(store, mapping, doc, log_dir=Path(td), time_scale=0.01)
            for name in sorted(doc["scenarios"].keys()):
                val, status = await engine.run_to_completion(name)
                self.assertTrue(val.valid, f"{name} invalid: {[i.to_dict() for i in val.issues]}")
                self.assertEqual(status, "passed", f"{name} failed: {engine.last_error}")

    async def test_v2_opcua_hierarchy_export_and_schema_api(self) -> None:
        from simulator.opcua_export import export_opcua_client_json, export_opcua_nodeset_xml
        import xml.etree.ElementTree as ET

        store = TagStore.from_json_file(V2_TAGS_PATH)
        mapping = store.merge_equipment_mapping(load_project_mapping(MAPPING_PATH))
        doc = load_scenario_file(V2_SCENARIOS_PATH)

        with tempfile.TemporaryDirectory() as td:
            engine = ScenarioEngine(store, mapping, doc, log_dir=Path(td), time_scale=0.01)
            opc_port = 48441
            web_port = 18082
            endpoint = f"opc.tcp://127.0.0.1:{opc_port}/freeopcua/server/"
            ns_uri = "urn:opcua:hmi-simulator-v2-test"
            opc = OpcUaSimulatorServer(store, endpoint, "V2 Test Sim", "urn:opcua:v2test", ns_uri)
            await opc.init()
            web = SimulatorWebServer(
                "127.0.0.1", web_port, BASE_DIR / "web", store, engine, V2_SCENARIOS_PATH,
                endpoint, ns_uri, lambda: opc.ns_idx,
            )
            await opc.start()
            await web.start()
            try:
                base = f"http://127.0.0.1:{web_port}"
                code, schema = await asyncio.to_thread(_http_req, f"{base}/api/schema")
                self.assertEqual(code, 200)
                self.assertEqual(schema["schemaVersion"], 2)
                self.assertEqual(schema["publishedPlugCount"], 334)
                self.assertNotIn("unresolvedStatuses", schema)

                code, schema_full = await asyncio.to_thread(_http_req, f"{base}/api/schema?includeUnresolved=1&group=Tracks")
                self.assertEqual(code, 200)
                self.assertEqual(len(schema_full["unresolvedStatuses"]), 56)

                code, sig_tags = await asyncio.to_thread(_http_req, f"{base}/api/tags?group=Signals")
                self.assertEqual(code, 200)
                self.assertEqual(sig_tags["schemaVersion"], 2)
                self.assertEqual(sig_tags["totalTags"], 334)
                self.assertEqual(len(sig_tags["tags"]), 30)

                # Verify OPC UA hierarchy: Simulator -> Points -> ADV_01_ORY -> PointPositionStatus
                async with Client(url=endpoint) as client:
                    ns_idx = await client.get_namespace_index(ns_uri)
                    node = client.get_node(ua.NodeId("Points.ADV_01_ORY.PointPositionStatus", ns_idx))
                    self.assertEqual(await node.read_value(), 0)
                    desc = await node.read_description()
                    self.assertIn("pointDetectedPosition.GSC.iEqpState", desc.Text)

                    eq_folder = client.get_node(ua.NodeId("Equipment.Points.ADV_01_ORY", ns_idx))
                    children = await eq_folder.get_children()
                    self.assertEqual(len(children), 8)

                    # Read-only status plug rejects external HMI write
                    with self.assertRaises(ua.UaStatusCodeError):
                        await node.write_value(1, ua.VariantType.Int32)

                # Verify exports contain v2 metadata & Equipment folders
                val = engine.validate("SGP_MoveTwoPointsNormal")
                cjson = export_opcua_client_json(
                    store, endpoint, ns_uri, opc.ns_idx,
                    tag_ids=val.affected_tags, scenario_name="SGP_MoveTwoPointsNormal", affected_plugs=val.affected_plugs,
                )
                first_node = cjson["nodes"][0]
                self.assertIn("equipment", first_node)
                self.assertIn("opcUaRelativePath", first_node)

                xml_bytes = export_opcua_nodeset_xml(
                    store, endpoint, ns_uri, tag_ids=val.affected_tags, scenario_name="SGP_MoveTwoPointsNormal"
                )
                root = ET.fromstring(xml_bytes)
                node_ids = [el.attrib.get("NodeId", "") for el in root]
                self.assertTrue(any(n.startswith("ns=1;s=Equipment.Points.ADV_01_ORY") for n in node_ids))
            finally:
                await web.stop()
                await opc.stop()

    async def test_v2_custom_root_hierarchy_shared_and_mixed(self) -> None:
        from simulator.client_traffic_log import ClientTrafficLog
        from simulator.models import parse_opcua_root_path
        from simulator.opcua_export import export_opcua_client_json, export_opcua_nodeset_xml
        import xml.etree.ElementTree as ET

        # Unit checks for parse_opcua_root_path
        self.assertEqual(
            parse_opcua_root_path("Root/Objects/S2KListGroupServers/S2KServer/2561"),
            ("Objects", ("S2KListGroupServers", "S2KServer", "2561")),
        )
        self.assertEqual(
            parse_opcua_root_path("Objects\\S2KListGroupServers\\S2KServer\\2561\\"),
            ("Objects", ("S2KListGroupServers", "S2KServer", "2561")),
        )
        self.assertEqual(
            parse_opcua_root_path(""),
            ("Objects", ()),
        )

        # Two types share the same root prefix, one shares exact root, one has no root (fallback to Simulator/)
        doc = {
            "schemaVersion": 2,
            "equipmentTypes": {
                "Points": {
                    "Root": "Root/Objects/S2KListGroupServers/S2KServer/2561",
                    "ghilSymbol": "Point",
                    "properties": [
                        {
                            "key": "PointPositionStatus",
                            "dataType": "Int32",
                            "defaultValue": 0,
                            "opcUaRelativePath": "pointDetectedPosition.GSC.iEqpState",
                        },
                        {
                            "key": "PointControlModeStatus",
                            "dataType": "Int32",
                            "defaultValue": 2,
                            "opcUaRelativePath": "pointControlledBySystem.GSC.iEqpState",
                        },
                    ],
                },
                "Signals": {
                    "Root": "Root/Objects/S2KListGroupServers/S2KServer/2561",
                    "ghilSymbol": "Signal",
                    "properties": [
                        {
                            "key": "SignalState",
                            "dataType": "Int32",
                            "defaultValue": -1,
                            "opcUaRelativePath": "signalLogicalConsolidatedState.GSC.iEqpState",
                        }
                    ],
                },
                "Pedals": {
                    "root": "Root/Objects/S2KListGroupServers/S2KServer/3000",
                    "ghilSymbol": "Pedal",
                    "properties": [
                        {
                            "key": "PedalStatus",
                            "dataType": "Int32",
                            "defaultValue": 2,
                            "opcUaRelativePath": "Pedal_remote_inhibition.GSC.iEqpState",
                        }
                    ],
                },
                "Stations": {
                    "ghilSymbol": "Station",
                    "properties": [
                        {
                            "key": "StationName",
                            "dataType": "Int32",
                            "defaultValue": 7,
                            "opcUaRelativePath": "StationName",
                        }
                    ],
                },
            },
            "equipment": {
                "Points": [{"name": "P_101"}],
                "Signals": [{"name": "S_201"}],
                "Pedals": [{"name": "PED_1"}],
                "Stations": [{"name": "ST_1"}],
            },
            "tags": [],
        }

        store = TagStore.from_dict(doc, source_label="custom_root_test.json")
        summary = store.schema_summary()
        self.assertEqual(summary["countsByType"]["Points"]["root"], "Root/Objects/S2KListGroupServers/S2KServer/2561")
        self.assertEqual(summary["countsByType"]["Pedals"]["root"], "Root/Objects/S2KListGroupServers/S2KServer/3000")
        self.assertNotIn("root", summary["countsByType"]["Stations"])

        traffic = ClientTrafficLog()
        endpoint = "opc.tcp://127.0.0.1:48449/freeopcua/server/"
        ns_uri = "urn:opcua:root-hierarchy-test"
        opc = OpcUaSimulatorServer(store, endpoint, "Root Test Sim", "urn:opcua:roottest", ns_uri, traffic_log=traffic)
        await opc.init()
        await opc.start()
        try:
            async with Client(url=endpoint) as client:
                ns_idx = await client.get_namespace_index(ns_uri)
                # Shared S2KListGroupServers -> S2KServer -> 2561 contains BOTH P_101 and S_201
                folder_2561 = client.get_node(ua.NodeId("Root.S2KListGroupServers.S2KServer.2561", ns_idx))
                names_2561 = [(await c.read_browse_name()).Name for c in await folder_2561.get_children()]
                self.assertIn("P_101", names_2561)
                self.assertIn("S_201", names_2561)

                # Shared prefix S2KServer contains 2561 and 3000 without duplication
                folder_s2k = client.get_node(ua.NodeId("Root.S2KListGroupServers.S2KServer", ns_idx))
                names_s2k = [(await c.read_browse_name()).Name for c in await folder_s2k.get_children()]
                self.assertEqual(sorted(names_s2k), ["2561", "3000"])

                # TranslateBrowsePath from Objects resolves Root/Objects/S2KListGroupServers/S2KServer/2561/P_101/PointPositionStatus
                pt_node = client.get_node(ua.NodeId("Points.P_101.PointPositionStatus", ns_idx))
                self.assertEqual(await pt_node.read_value(), 0)

                # Fallback type (Stations, no Root) stays under Simulator/Stations/ST_1/StationName
                st_node = client.get_node(ua.NodeId("Stations.ST_1.StationName", ns_idx))
                self.assertEqual(await st_node.read_value(), 7)

            # Traffic log resolved full plugPath respecting Root!
            reads = traffic.query(op="Read")["entries"]
            pt_read = next(e for e in reads if (e["nodeId"] or "").endswith("Points.P_101.PointPositionStatus"))
            self.assertIn("S2KListGroupServers", pt_read["plugPath"])
            self.assertIn("S2KServer", pt_read["plugPath"])
            self.assertIn("2561", pt_read["plugPath"])
            self.assertIn("P_101", pt_read["plugPath"])
            self.assertIn("PointPositionStatus", pt_read["plugPath"])

            st_read = next(e for e in reads if (e["nodeId"] or "").endswith("Stations.ST_1.StationName"))
            self.assertIn("Simulator", st_read["plugPath"])
            self.assertNotIn("S2KListGroupServers", st_read["plugPath"])

            # Verify NodeSet2 XML & client JSON exports mirror Root
            cjson = export_opcua_client_json(store, endpoint, ns_uri, opc.ns_idx)
            pt_json = next(n for n in cjson["nodes"] if n["identifier"] == "Points.P_101.PointPositionStatus")
            self.assertEqual(pt_json["root"], "Root/Objects/S2KListGroupServers/S2KServer/2561")

            xml_bytes = export_opcua_nodeset_xml(store, endpoint, ns_uri)
            root_el = ET.fromstring(xml_bytes)
            nids = [el.attrib.get("NodeId", "") for el in root_el]
            self.assertIn("ns=1;s=Root.S2KListGroupServers", nids)
            self.assertIn("ns=1;s=Root.S2KListGroupServers.S2KServer", nids)
            self.assertIn("ns=1;s=Root.S2KListGroupServers.S2KServer.2561", nids)
            self.assertIn("ns=1;s=Root.S2KListGroupServers.S2KServer.3000", nids)
        finally:
            await opc.stop()


class TestSettingsAndExternalApi(unittest.IsolatedAsyncioTestCase):
    async def test_settings_imports_restart_and_external_execute_api(self) -> None:
        from simulator.runtime import SimulatorRuntime, apply_log_level

        with tempfile.TemporaryDirectory() as td:
            base_dir = Path(td)
            cfg_path = base_dir / "config.json"
            tags_path = base_dir / "tags.json"
            sc_path = base_dir / "scenarios.json"
            log_dir = base_dir / "logs"

            # Copy initial demo tags & default scenarios into isolated temp workspace
            tags_path.write_text(V2_TAGS_PATH.read_text(encoding="utf-8"), encoding="utf-8")
            sc_path.write_text(V2_SCENARIOS_PATH.read_text(encoding="utf-8"), encoding="utf-8")

            opc_port = 48442
            web_port = 18083
            endpoint = f"opc.tcp://127.0.0.1:{opc_port}/freeopcua/server/"
            ns_uri = "urn:opcua:hmi-simulator-settings-test"
            config = {
                "endpoint": endpoint,
                "server_name": "Settings Test Sim",
                "application_uri": "urn:opcua:settings-test",
                "namespace_uri": ns_uri,
                "web_host": "127.0.0.1",
                "web_port": web_port,
                "log_level": "INFO",
                "log_dir": "logs",
                "tags_file": "tags.json",
                "mapping_file": "missing_mapping.json",
                "scenarios_file": "scenarios.json",
                "time_scale": 0.01,
                "enable_opc_da_proxy_map": True,
            }
            cfg_path.write_text(json.dumps(config, indent=2), encoding="utf-8")

            store = TagStore.from_json_file(tags_path)
            mapping = store.merge_equipment_mapping({"equipment": {}, "routes": {}})
            sc_doc = load_scenario_file(sc_path)
            opc = OpcUaSimulatorServer(store, endpoint, config["server_name"], config["application_uri"], ns_uri)
            await opc.init()
            engine = ScenarioEngine(store, mapping, sc_doc, log_dir=log_dir, time_scale=0.01)
            runtime = SimulatorRuntime(
                config=config,
                config_path=cfg_path,
                base_dir=base_dir,
                tag_store=store,
                mapping=mapping,
                scenario_doc=sc_doc,
                opc_server=opc,
                engine=engine,
            )
            web = SimulatorWebServer(
                "127.0.0.1", web_port, BASE_DIR / "web", store, engine, sc_path,
                endpoint, ns_uri, lambda: runtime.opc_server.ns_idx, runtime=runtime,
            )
            runtime.web_server = web
            await opc.start()
            await web.start()

            try:
                base = f"http://127.0.0.1:{web_port}"

                # 1. Settings page HTML served
                def _get_text(url: str) -> tuple[int, str]:
                    with urllib.request.urlopen(url, timeout=10) as resp:
                        return resp.status, resp.read().decode("utf-8")

                code, html = await asyncio.to_thread(_get_text, f"{base}/settings")
                self.assertEqual(code, 200)
                self.assertIn("OPC UA Server Endpoint", html)

                # 2. Read & update settings (log_level, log_dir, invalid endpoint rejected)
                code, cur = await asyncio.to_thread(_http_req, f"{base}/api/settings")
                self.assertEqual(code, 200)
                self.assertEqual(cur["log_level"], "INFO")

                code, bad = await asyncio.to_thread(
                    _http_req, f"{base}/api/settings", "PUT", {"endpoint": "http://invalid:4840"}
                )
                self.assertEqual(code, 400)

                code, upd = await asyncio.to_thread(
                    _http_req, f"{base}/api/settings", "PUT",
                    {"log_level": "WARNING", "log_dir": "custom_logs", "time_scale": 0.02},
                )
                self.assertEqual(code, 200)
                self.assertFalse(upd["restartRequired"])
                self.assertEqual(upd["settings"]["log_level"], "WARNING")
                self.assertEqual(upd["settings"]["log_dir"], "custom_logs")
                persisted = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(persisted["log_level"], "WARNING")
                self.assertEqual(persisted["log_dir"], "custom_logs")
                apply_log_level("INFO")

                # 3. External API discovery + OpenAPI summary
                code, catalog = await asyncio.to_thread(_http_req, f"{base}/api/external/scenarios")
                self.assertEqual(code, 200)
                self.assertGreaterEqual(catalog["scenarioCount"], 4)

                code, spec = await asyncio.to_thread(_http_req, f"{base}/api/external/openapi")
                self.assertEqual(code, 200)
                self.assertIn("/api/external/execute", spec["paths"])

                # 4. External execute (sync wait:true) -> HTTP 200 + logs
                code, exec_res = await asyncio.to_thread(
                    _http_req, f"{base}/api/external/execute", "POST",
                    {"scenario": "SGP_MoveTwoPointsNormal", "wait": True, "timeScale": 0.01},
                )
                self.assertEqual(code, 200)
                self.assertEqual(exec_res["status"], "passed")
                self.assertTrue(exec_res["executionId"])
                self.assertGreater(len(exec_res["logs"]), 0)
                self.assertIsNotNone(exec_res["durationMs"])
                self.assertIn("custom_logs", exec_res["logFile"])

                # 5. External execute (async wait:false) -> HTTP 202 + pollUrl
                code, async_res = await asyncio.to_thread(
                    _http_req, f"{base}/api/external/execute", "POST",
                    {"scenario": "SGP_SignalAspectCycle", "wait": False, "timeScale": 0.01},
                )
                self.assertEqual(code, 202)
                poll_url = async_res["pollUrl"]
                for _ in range(30):
                    await asyncio.sleep(0.05)
                    pcode, polled = await asyncio.to_thread(_http_req, f"{base}{poll_url}")
                    self.assertEqual(pcode, 200)
                    if polled["status"] != "running":
                        break
                self.assertEqual(polled["status"], "passed")

                # 6. External execute unknown scenario -> HTTP 400
                code, bad_exec = await asyncio.to_thread(
                    _http_req, f"{base}/api/external/execute", "POST",
                    {"scenario": "DoesNotExist", "wait": True},
                )
                self.assertEqual(code, 400)
                self.assertEqual(bad_exec["status"], "failed")

                # 7. Import Plugs/Tags JSON (v2) with hot OPC UA restart
                imported_tags_doc = {
                    "schemaVersion": 2,
                    "equipmentTypes": {
                        "Signals": {
                            "ghilSymbol": "Signal",
                            "properties": [
                                {
                                    "key": "SignalState",
                                    "dataType": "Int32",
                                    "defaultValue": 5,
                                    "opcUaRelativePath": "signalLogicalConsolidatedState.GSC.iEqpState",
                                    "clusterName": "TrackFMO",
                                    "autoSubscription": True,
                                }
                            ],
                        }
                    },
                    "equipment": {
                        "Signals": [{"name": "IMPORTED_SIG_1", "systemDbId": "999", "attributes": {"name": "IMPORTED_SIG_1"}}]
                    },
                    "tags": [],
                }
                code, imp_t = await asyncio.to_thread(
                    _http_req, f"{base}/api/tags/import", "POST",
                    {"document": imported_tags_doc, "restartOpc": True},
                )
                self.assertEqual(code, 200)
                self.assertTrue(imp_t["restarted"])
                self.assertEqual(imp_t["schemaSummary"]["publishedPlugCount"], 1)

                # Verify imported plug is live on the restarted OPC UA server
                async with Client(url=endpoint) as client:
                    ns_idx = await client.get_namespace_index(ns_uri)
                    node = client.get_node(ua.NodeId("Signals.IMPORTED_SIG_1.SignalState", ns_idx))
                    self.assertEqual(await node.read_value(), 5)

                # 8. Import Scenarios JSON (merge) and execute the newly imported scenario via External API
                new_sc = {
                    "schemaVersion": 1,
                    "sequences": {},
                    "scenarios": {
                        "ExternalImportedTest": [
                            {"op": "setPlug", "equipment": "IMPORTED_SIG_1", "plug": "SignalState", "value": 9},
                            {"op": "assertTag", "tag": "Signals.IMPORTED_SIG_1.SignalState", "expected": 9},
                        ]
                    },
                }
                code, imp_s = await asyncio.to_thread(
                    _http_req, f"{base}/api/scenarios/import", "POST",
                    {"document": new_sc, "mode": "merge"},
                )
                self.assertEqual(code, 200)
                self.assertEqual(imp_s["importedScenarioCount"], 1)

                code, run_new = await asyncio.to_thread(
                    _http_req, f"{base}/api/external/execute", "POST",
                    {"scenario": "ExternalImportedTest", "wait": True},
                )
                self.assertEqual(code, 200)
                self.assertEqual(run_new["status"], "passed")

                # 9. Slow-motion speed (< 1.0): verify 0.5x -> timeScale=2.0 and speed<=0 rejected
                slow_sc = {
                    "schemaVersion": 1,
                    "sequences": {},
                    "scenarios": {
                        "SlowMoTest": [
                            {"op": "wait", "durationMs": 80},
                        ]
                    },
                }
                code, _ = await asyncio.to_thread(
                    _http_req, f"{base}/api/scenarios/import", "POST",
                    {"document": slow_sc, "mode": "merge"},
                )
                self.assertEqual(code, 200)

                code, bad_sp = await asyncio.to_thread(
                    _http_req, f"{base}/api/external/execute", "POST",
                    {"scenario": "SlowMoTest", "wait": True, "speed": 0},
                )
                self.assertEqual(code, 400)

                code, slow_res = await asyncio.to_thread(
                    _http_req, f"{base}/api/external/execute", "POST",
                    {"scenario": "SlowMoTest", "wait": True, "speed": 0.5},
                )
                self.assertEqual(code, 200)
                self.assertEqual(slow_res["status"], "passed")
                self.assertAlmostEqual(slow_res["timeScale"], 2.0, places=3)
                self.assertAlmostEqual(slow_res["speed"], 0.5, places=3)
                self.assertGreaterEqual(slow_res["durationMs"], 140)
            finally:
                await web.stop()
                await runtime.opc_server.stop()


class TestClientTrafficLogAndBadQuality(unittest.IsolatedAsyncioTestCase):
    async def test_client_id_logging_bad_quality_and_json_export(self) -> None:
        from simulator.client_traffic_log import ClientTrafficLog

        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td)
            store = TagStore.from_json_file(V2_TAGS_PATH)
            mapping = store.merge_equipment_mapping(load_project_mapping(MAPPING_PATH))
            doc = load_scenario_file(V2_SCENARIOS_PATH)
            traffic_log = ClientTrafficLog(log_dir=log_dir)

            opc_port = 48443
            web_port = 18084
            endpoint = f"opc.tcp://127.0.0.1:{opc_port}/freeopcua/server/"
            ns_uri = "urn:opcua:hmi-traffic-test"
            opc = OpcUaSimulatorServer(
                store, endpoint, "Traffic Test Sim", "urn:opcua:traffictest", ns_uri, traffic_log=traffic_log
            )
            await opc.init()
            engine = ScenarioEngine(store, mapping, doc, log_dir=log_dir, time_scale=0.01)
            web = SimulatorWebServer(
                "127.0.0.1", web_port, BASE_DIR / "web", store, engine, V2_SCENARIOS_PATH,
                endpoint, ns_uri, lambda: opc.ns_idx, traffic_log=traffic_log,
            )
            await opc.start()
            await web.start()

            try:
                # Connect two distinct clients with different session names
                c1 = Client(url=endpoint)
                c1.name = "HMI_Client_Alpha"
                c1.description = "HMI_Client_Alpha"
                c1.application_uri = "urn:hmi:alpha"
                async with c1:
                    ns_idx = await c1.get_namespace_index(ns_uri)
                    good_node = c1.get_node(ua.NodeId("Points.ADV_01_ORY.PointPositionStatus", ns_idx))
                    self.assertEqual(await good_node.read_value(), 0)

                    # Read standard server state node (i=2259) -> plugPath should resolve full hierarchy
                    srv_state = c1.get_node(ua.NodeId(2259))
                    await srv_state.read_value()

                    # TranslateBrowsePathsToNodeIds: existing simulator plug path
                    bp_ok = ua.BrowsePath()
                    bp_ok.StartingNode = ua.NodeId(ua.ObjectIds.ObjectsFolder)
                    bp_ok.RelativePath.Elements = [
                        ua.RelativePathElement(
                            ReferenceTypeId=ua.NodeId(ua.ObjectIds.Organizes),
                            IsInverse=False,
                            IncludeSubtypes=True,
                            TargetName=ua.QualifiedName("Simulator", ns_idx),
                        ),
                        ua.RelativePathElement(
                            ReferenceTypeId=ua.NodeId(ua.ObjectIds.HasComponent),
                            IsInverse=False,
                            IncludeSubtypes=True,
                            TargetName=ua.QualifiedName("Points", ns_idx),
                        ),
                        ua.RelativePathElement(
                            ReferenceTypeId=ua.NodeId(ua.ObjectIds.HasComponent),
                            IsInverse=False,
                            IncludeSubtypes=True,
                            TargetName=ua.QualifiedName("ADV_01_ORY", ns_idx),
                        ),
                        ua.RelativePathElement(
                            ReferenceTypeId=ua.NodeId(ua.ObjectIds.HasComponent),
                            IsInverse=False,
                            IncludeSubtypes=True,
                            TargetName=ua.QualifiedName("PointPositionStatus", ns_idx),
                        ),
                    ]
                    # TranslateBrowsePathsToNodeIds: missing HMI plug path
                    bp_missing = ua.BrowsePath()
                    bp_missing.StartingNode = ua.NodeId(ua.ObjectIds.ObjectsFolder)
                    bp_missing.RelativePath.Elements = [
                        ua.RelativePathElement(
                            ReferenceTypeId=ua.NodeId(ua.ObjectIds.Organizes),
                            IsInverse=False,
                            IncludeSubtypes=True,
                            TargetName=ua.QualifiedName("TI_B_835", ns_idx),
                        ),
                        ua.RelativePathElement(
                            ReferenceTypeId=ua.NodeId(ua.ObjectIds.Organizes),
                            IsInverse=False,
                            IncludeSubtypes=True,
                            TargetName=ua.QualifiedName("TrainIndicator", ns_idx),
                        ),
                        ua.RelativePathElement(
                            ReferenceTypeId=ua.NodeId(ua.ObjectIds.Organizes),
                            IsInverse=False,
                            IncludeSubtypes=True,
                            TargetName=ua.QualifiedName("TIBerth", ns_idx),
                        ),
                        ua.RelativePathElement(
                            ReferenceTypeId=ua.NodeId(ua.ObjectIds.HasComponent),
                            IsInverse=False,
                            IncludeSubtypes=True,
                            TargetName=ua.QualifiedName("bstrTrainIDList", ns_idx),
                        ),
                    ]
                    bp_results = await c1.uaclient.translate_browsepaths_to_nodeids([bp_ok, bp_missing])
                    self.assertTrue(bp_results[0].StatusCode.is_good())
                    self.assertTrue(bp_results[1].StatusCode.is_bad())

                    # Read unavailable/unknown tag -> server must reply BadNodeIdUnknown
                    missing_node = c1.get_node(ua.NodeId("Points.NO_SUCH_POINT.PointPositionStatus", ns_idx))
                    dv_missing = await missing_node.read_data_value(raise_on_bad_status=False)
                    self.assertTrue(dv_missing.StatusCode.is_bad())
                    self.assertEqual(dv_missing.StatusCode.name, "BadNodeIdUnknown")

                    # Attempt write on read-only tag -> BadNotWritable
                    with self.assertRaises(ua.UaStatusCodeError):
                        await good_node.write_value(1, ua.VariantType.Int32)

                c2 = Client(url=endpoint)
                c2.name = "HMI_Client_Beta"
                c2.description = "HMI_Client_Beta"
                c2.application_uri = "urn:hmi:beta"
                async with c2:
                    ns_idx = await c2.get_namespace_index(ns_uri)
                    sub = await c2.create_subscription(100, type("H", (), {"datachange_notification": lambda *a: None})())
                    missing_sub = c2.get_node(ua.NodeId("Signals.MISSING_SIG.SignalState", ns_idx))
                    with self.assertRaises(ua.uaerrors.BadNodeIdUnknown):
                        await sub.subscribe_data_change(missing_sub, queuesize=1)

                base = f"http://127.0.0.1:{web_port}"

                # 1. Live viewer HTML page served
                def _raw_get(url: str) -> tuple[int, dict[str, str], bytes]:
                    with urllib.request.urlopen(url, timeout=10) as resp:
                        return resp.status, dict(resp.headers), resp.read()

                code, _hdrs, html_bytes = await asyncio.to_thread(_raw_get, f"{base}/client-logs")
                self.assertEqual(code, 200)
                self.assertIn("OPC UA Client Traffic Log", html_bytes.decode("utf-8"))

                # 2. Query all traffic logs & verify both client IDs recorded
                code, all_logs = await asyncio.to_thread(_http_req, f"{base}/api/client-logs")
                self.assertEqual(code, 200)
                client_ids = [c["clientId"] for c in all_logs["clients"]]
                self.assertTrue(any("HMI_Client_Alpha" in cid for cid in client_ids), f"Missing Alpha in {client_ids}")
                self.assertTrue(any("HMI_Client_Beta" in cid for cid in client_ids), f"Missing Beta in {client_ids}")
                self.assertGreaterEqual(all_logs["stats"]["bad"], 2)
                self.assertGreaterEqual(all_logs["stats"]["unavailable"], 1)

                # Verify plugPath populated for i=2259, simulator tag, and TranslateBrowsePath (hit + missing)
                entries = all_logs["entries"]
                self.assertTrue(any(
                    e["op"] == "Read" and e["nodeId"] == "i=2259"
                    and e["plugPath"] == "<Organizes>0:Server<HasComponent>0:ServerStatus<HasComponent>0:State"
                    for e in entries
                ), f"Expected resolved plugPath for i=2259 in {[ (e['op'], e['nodeId'], e.get('plugPath')) for e in entries ]}")
                self.assertTrue(any(
                    e["op"] == "Read" and (e["nodeId"] or "").endswith("Points.ADV_01_ORY.PointPositionStatus")
                    and e["plugPath"] == f"<Organizes>{ns_idx}:Simulator<HasComponent>{ns_idx}:Points<HasComponent>{ns_idx}:ADV_01_ORY<HasComponent>{ns_idx}:PointPositionStatus"
                    for e in entries
                ))

                expected_missing_path = (
                    f"<Organizes>{ns_idx}:TI_B_835<Organizes>{ns_idx}:TrainIndicator"
                    f"<Organizes>{ns_idx}:TIBerth<HasComponent>{ns_idx}:bstrTrainIDList"
                )
                code, bp_search = await asyncio.to_thread(_http_req, f"{base}/api/client-logs?search=bstrTrainIDList")
                self.assertEqual(code, 200)
                self.assertTrue(any(
                    e["op"] == "TranslateBrowsePath"
                    and e["plugPath"] == expected_missing_path
                    and not e["tagAvailable"]
                    and e["isBadQuality"]
                    for e in bp_search["entries"]
                ), f"Expected missing TranslateBrowsePath in {bp_search['entries']}")

                # 3. Filter bad quality only and unavailable tags only
                code, unavail = await asyncio.to_thread(_http_req, f"{base}/api/client-logs?quality=unavailable")
                self.assertEqual(code, 200)
                self.assertTrue(any((e["nodeId"] or "").endswith("NO_SUCH_POINT.PointPositionStatus") and e["statusCode"] == "BadNodeIdUnknown" for e in unavail["entries"]))

                # 4. Filter by clientId for Alpha Read only
                alpha_id = next(cid for cid in client_ids if "HMI_Client_Alpha" in cid)
                from urllib.parse import quote
                code, alpha_reads = await asyncio.to_thread(
                    _http_req, f"{base}/api/client-logs?clientId={quote(alpha_id)}&op=Read"
                )
                self.assertEqual(code, 200)
                self.assertTrue(all(e["clientId"] == alpha_id and e["op"] == "Read" for e in alpha_reads["entries"]))
                self.assertTrue(any(e["quality"] == "Good" and e["value"] == 0 for e in alpha_reads["entries"]))
                self.assertTrue(any(e["quality"] == "Bad" and e["statusCode"] == "BadNodeIdUnknown" for e in alpha_reads["entries"]))

                # 5. Export downloadable JSON
                code, hdrs, export_bytes = await asyncio.to_thread(_raw_get, f"{base}/api/client-logs/export?quality=bad")
                self.assertEqual(code, 200)
                self.assertIn("attachment", hdrs.get("Content-Disposition", ""))
                exported = json.loads(export_bytes.decode("utf-8"))
                self.assertEqual(exported["format"], "opcua-client-traffic-log")
                self.assertGreaterEqual(len(exported["entries"]), 2)
                self.assertTrue(all(e["isBadQuality"] for e in exported["entries"]))

                # 6. Verify JSONL persistence on disk
                jsonl_file = log_dir / "opcua_client_traffic.jsonl"
                self.assertTrue(jsonl_file.exists())
                lines = [json.loads(line) for line in jsonl_file.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertGreaterEqual(len(lines), 4)

                # 7. Clear endpoint works
                code, cleared = await asyncio.to_thread(_http_req, f"{base}/api/client-logs/clear", "POST")
                self.assertEqual(code, 200)
                self.assertTrue(cleared["cleared"])
                code, after = await asyncio.to_thread(_http_req, f"{base}/api/client-logs")
                self.assertEqual(len(after["entries"]), 0)
            finally:
                await web.stop()
                await opc.stop()


class TestMultiServerAndRemoteClient(unittest.IsolatedAsyncioTestCase):
    async def test_dual_servers_remote_write_read_and_validation(self) -> None:
        from simulator.client_traffic_log import ClientTrafficLog

        with tempfile.TemporaryDirectory() as td:
            log_a = Path(td) / "a"
            log_b = Path(td) / "b"

            store_a = TagStore.from_json_file(TAGS_PATH)
            store_b = TagStore.from_json_file(TAGS_PATH)
            map_a = load_project_mapping(MAPPING_PATH)
            map_b = load_project_mapping(MAPPING_PATH)
            sc_b = load_scenario_file(SCENARIOS_PATH)

            ep_a = "opc.tcp://127.0.0.1:48445/freeopcua/server/"
            ep_b = "opc.tcp://127.0.0.1:48446/freeopcua/server/"
            ns_a = "urn:opcua:sim-a"
            ns_b = "urn:opcua:sim-b"

            traffic_b = ClientTrafficLog(log_dir=log_b)
            opc_a = OpcUaSimulatorServer(store_a, ep_a, "Sim A", "urn:opcua:sim-a", ns_a)
            opc_b = OpcUaSimulatorServer(store_b, ep_b, "Sim B", "urn:opcua:sim-b", ns_b, traffic_log=traffic_b)
            await opc_a.init()
            await opc_b.init()

            sc_a = {
                "schemaVersion": 1,
                "sequences": {},
                "scenarios": {
                    "CrossServerWriteRead": [
                        {
                            "op": "remoteWrite",
                            "server": "ServerB",
                            "nodeId": "Test.WritableCommand",
                            "dataType": "String",
                            "value": "FROM_SERVER_A",
                        },
                        {
                            "op": "remoteRead",
                            "server": "ServerB",
                            "nodeId": "Test.WritableCommand",
                            "storeAs": "cmdReadBack",
                        },
                    ],
                    "RemoteWriteReadOnlyFails": [
                        {
                            "op": "remoteWrite",
                            "server": "ServerB",
                            "nodeId": "Test.ReadOnlyStatus",
                            "dataType": "String",
                            "value": "SHOULD_FAIL",
                        }
                    ],
                    "InvalidRemoteProfile": [
                        {
                            "op": "remoteWrite",
                            "server": "DoesNotExist",
                            "nodeId": "Test.WritableCommand",
                            "dataType": "String",
                            "value": "NO",
                        }
                    ],
                    "InvalidRemoteType": [
                        {
                            "op": "remoteWrite",
                            "server": "ServerB",
                            "nodeId": "Test.WritableCommand",
                            "dataType": "Int32",
                            "value": "NOT_AN_INT",
                        }
                    ],
                },
            }

            remote_profiles = {
                "ServerB": {"endpoint": ep_b, "namespaceUri": ns_b, "timeoutSeconds": 5.0}
            }
            engine_a = ScenarioEngine(store_a, map_a, sc_a, log_dir=log_a, time_scale=0.01, remote_servers=remote_profiles)
            engine_b = ScenarioEngine(store_b, map_b, sc_b, log_dir=log_b, time_scale=0.01)

            web_a = SimulatorWebServer(
                "127.0.0.1", 18085, BASE_DIR / "web", store_a, engine_a, Path(td) / "a.json",
                ep_a, ns_a, lambda: opc_a.ns_idx,
            )
            await opc_a.start()
            await opc_b.start()
            await web_a.start()
            try:
                # 1. Both servers run independently and simultaneously; test connection API works
                code, conn = await asyncio.to_thread(
                    _http_req, "http://127.0.0.1:18085/api/remote-servers/test", "POST", {"server": "ServerB"}
                )
                self.assertEqual(code, 200)
                self.assertTrue(conn["ok"])
                self.assertIn(ns_b, conn["namespaces"])

                # 2. Pre-run validation rejects unknown remote server and type mismatch
                bad_srv = engine_a.validate("InvalidRemoteProfile")
                self.assertFalse(bad_srv.valid)
                self.assertEqual(bad_srv.issues[0].code, "INVALID_REMOTE_SERVER")

                bad_type = engine_a.validate("InvalidRemoteType")
                self.assertFalse(bad_type.valid)
                self.assertEqual(bad_type.issues[0].code, "TYPE_MISMATCH")

                # 3. Execute remoteWrite + remoteRead from Server A -> Server B
                val, status = await engine_a.run_to_completion("CrossServerWriteRead")
                self.assertTrue(val.valid)
                self.assertEqual(status, "passed", engine_a.last_error)
                await asyncio.sleep(0.3)
                self.assertEqual(store_b.get_value("Test.WritableCommand"), "FROM_SERVER_A")

                # 4. Server B's Client Traffic Log recorded Server A's remote Write!
                b_logs = traffic_b.query(op="Write")
                self.assertTrue(any(
                    e["value"] == "FROM_SERVER_A" and e["quality"] == "Good"
                    for e in b_logs["entries"]
                ), f"Expected FROM_SERVER_A write in Server B traffic log: {b_logs['entries']}")

                # 5. Writing to Server B's read-only tag fails cleanly & logs bad quality on Server B
                val_ro, status_ro = await engine_a.run_to_completion("RemoteWriteReadOnlyFails")
                self.assertTrue(val_ro.valid)
                self.assertEqual(status_ro, "failed")
                b_bad = traffic_b.query(quality="bad", op="Write")
                self.assertTrue(any(e["statusCode"] == "BadNotWritable" for e in b_bad["entries"]))
            finally:
                await web_a.stop()
                await opc_a.stop()
                await opc_b.stop()


class TestEndpointValidation(unittest.TestCase):
    def test_validate_opcua_endpoint(self) -> None:
        from simulator.remote_opc_client import _normalize_connect_url
        from simulator.runtime import validate_opcua_endpoint

        self.assertEqual(
            validate_opcua_endpoint("opc.tcp://10.108.254.193:4840/HMIHelperUA/server/"),
            "opc.tcp://10.108.254.193:4840/HMIHelperUA/server/",
        )
        self.assertEqual(
            validate_opcua_endpoint("opc.tcp://0.0.0.0:4840/freeopcua/server/"),
            "opc.tcp://0.0.0.0:4840/freeopcua/server/",
        )
        self.assertEqual(
            validate_opcua_endpoint("opc.tcp://[::1]:4840/freeopcua/server/"),
            "opc.tcp://[::1]:4840/freeopcua/server/",
        )
        self.assertEqual(
            _normalize_connect_url("opc.tcp://0.0.0.0:4841/freeopcua/server/"),
            "opc.tcp://127.0.0.1:4841/freeopcua/server/",
        )

        # Missing colon between IP and port (actual user bug report)
        with self.assertRaises(ValueError) as ctx:
            validate_opcua_endpoint("opc.tcp://10.108.254.1934840/HMIHelperUA/server/")
        self.assertIn("missing", str(ctx.exception).lower())
        self.assertIn(":", str(ctx.exception))

        # Remote client normalization also catches missing colon
        with self.assertRaises(ValueError):
            _normalize_connect_url("opc.tcp://10.108.254.1934840/HMIHelperUA/server/")

        for bad in (
            "",
            "http://127.0.0.1:4840/server/",
            "opc.tcp://:4840/server/",
            "opc.tcp://127.0.0.1:notaport/server/",
            "opc.tcp://127.0.0.1:0/server/",
            "opc.tcp://127.0.0.1:70000/server/",
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                validate_opcua_endpoint(bad)


if __name__ == "__main__":
    unittest.main()
