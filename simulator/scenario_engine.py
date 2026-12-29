"""Safe async scenario execution engine (SIM-01, SIM-02, SIM-03, SIM-04, SIM-05)."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import uuid
from pathlib import Path
from typing import Any

from .models import LogEntry, utc_now_iso, values_equal
from .remote_opc_client import RemoteOpcClientManager, resolve_remote_target
from .scenario_validator import (
    ScenarioValidator,
    ValidationResult,
    extract_scenario_steps,
    format_safe_template,
)
from .tag_store import TagStore

LOGGER = logging.getLogger("opcua_sim.engine")
MAX_EXECUTION_HISTORY = 100


class ScenarioFailedError(RuntimeError):
    """Raised when an assertion, wait timeout, or route check fails during execution."""


class ScenarioEngine:
    """Executes validated JSON scenarios safely against a TagStore with zero eval/exec."""

    def __init__(
        self,
        tag_store: TagStore,
        mapping: dict[str, Any],
        scenario_doc: dict[str, Any],
        log_dir: Path | None = None,
        time_scale: float = 1.0,
        remote_servers: dict[str, Any] | None = None,
        remote_client: RemoteOpcClientManager | None = None,
    ) -> None:
        self.tag_store = tag_store
        self.mapping = mapping
        self.scenario_doc = scenario_doc
        self.log_dir = log_dir
        self.time_scale = max(0.01, float(time_scale))
        self.remote_servers: dict[str, Any] = dict(remote_servers or {})
        self.remote_client = remote_client or RemoteOpcClientManager()

        self.status: str = "idle"  # idle | running | paused | passed | failed | stopped
        self.active_scenario: str | None = None
        self.active_execution_id: str | None = None
        self.focused_scenario: str | None = None
        self.affected_tags: list[str] = []
        self.affected_plugs: list[dict[str, Any]] = []
        self.last_error: str | None = None
        self.logs: list[LogEntry] = []
        self._stop_event = asyncio.Event()
        self._pause_event = asyncio.Event()
        self._pause_event.set()  # set == running (not paused)
        self._task: asyncio.Task[None] | None = None
        self._log_file: Path | None = None
        self._executions: dict[str, dict[str, Any]] = {}
        self._execution_order: list[str] = []
        self._execution_tasks: dict[str, asyncio.Task[None]] = {}

    def reload(
        self,
        tag_store: TagStore | None = None,
        mapping: dict[str, Any] | None = None,
        scenario_doc: dict[str, Any] | None = None,
        log_dir: Path | None = None,
        remote_servers: dict[str, Any] | None = None,
    ) -> None:
        if tag_store is not None:
            self.tag_store = tag_store
        if mapping is not None:
            self.mapping = mapping
        if scenario_doc is not None:
            self.scenario_doc = scenario_doc
        if log_dir is not None:
            self.log_dir = log_dir
        if remote_servers is not None:
            self.remote_servers = dict(remote_servers)

    def set_focus(self, scenario_name: str, affected_tags: list[str], affected_plugs: list[dict[str, Any]]) -> None:
        """Publish affected tags/plugs as the active Live Tags focus set."""
        self.focused_scenario = scenario_name
        self.affected_tags = list(affected_tags)
        self.affected_plugs = list(affected_plugs)
        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            out_file = self.log_dir / "active_scenario_tags.json"
            with out_file.open("w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "updatedAt": utc_now_iso(),
                        "scenario": self.focused_scenario,
                        "affectedTags": self.affected_tags,
                        "affectedPlugs": self.affected_plugs,
                    },
                    fh,
                    indent=2,
                )

    def clear_focus(self) -> None:
        self.focused_scenario = None
        self.affected_tags = []
        self.affected_plugs = []

    def validate(
        self,
        scenario_name: str,
        args: dict[str, Any] | None = None,
        *,
        publish_focus: bool = False,
    ) -> ValidationResult:
        validator = ScenarioValidator(
            self.tag_store,
            self.mapping,
            self.scenario_doc,
            remote_servers=self.remote_servers,
        )
        result = validator.validate_scenario(scenario_name, args)
        if publish_focus:
            self.set_focus(scenario_name, result.affected_tags, result.affected_plugs)
        return result

    def _record(
        self,
        scenario: str,
        sequence: str,
        step: int | None,
        op: str,
        message: str,
        *,
        tag: str | None = None,
        value: Any = None,
        previous_value: Any = None,
        status: str = "ok",
    ) -> None:
        entry = LogEntry(
            timestamp=utc_now_iso(),
            scenario=scenario,
            sequence=sequence,
            step=step,
            op=op,
            tag=tag,
            value=value,
            previous_value=previous_value,
            status=status,
            message=message,
        )
        self.logs.append(entry)
        if self.active_execution_id and self.active_execution_id in self._executions:
            self._executions[self.active_execution_id]["_logs"].append(entry.to_dict())
        if self._log_file is not None:
            with self._log_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry.to_dict()) + "\n")
        LOGGER.info("[%s] %s (%s step=%s) %s", status.upper(), scenario, sequence, step, message)

    def _open_log_file(self, scenario_name: str) -> None:
        if self.log_dir is None:
            self._log_file = None
            return
        self.log_dir.mkdir(parents=True, exist_ok=True)
        stamp = utc_now_iso().replace(":", "").replace("-", "").replace(".", "_")
        safe_name = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in scenario_name)
        self._log_file = self.log_dir / f"{stamp}_{safe_name}.jsonl"

    async def _wait_if_paused(self) -> None:
        """Suspend execution while paused; cancel immediately if stopped."""
        while not self._pause_event.is_set():
            if self._stop_event.is_set():
                raise asyncio.CancelledError("Scenario stopped")
            pause_task = asyncio.create_task(self._pause_event.wait())
            stop_task = asyncio.create_task(self._stop_event.wait())
            done, pending = await asyncio.wait(
                {pause_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            if self._stop_event.is_set():
                raise asyncio.CancelledError("Scenario stopped")
        if self._stop_event.is_set():
            raise asyncio.CancelledError("Scenario stopped")

    async def _sleep_ms(self, duration_ms: int) -> None:
        if duration_ms <= 0:
            await self._wait_if_paused()
            return
        remaining = (duration_ms / 1000.0) * self.time_scale
        loop = asyncio.get_running_loop()
        chunk = 0.05  # check pause/stop smoothly every 50 ms
        while remaining > 0:
            await self._wait_if_paused()
            slice_sec = min(remaining, chunk)
            t0 = loop.time()
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=slice_sec)
                raise asyncio.CancelledError("Scenario stopped")
            except asyncio.TimeoutError:
                elapsed = loop.time() - t0
                if self._pause_event.is_set():
                    remaining = max(0.0, remaining - elapsed)

    def state_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "activeScenario": self.active_scenario,
            "activeExecutionId": self.active_execution_id,
            "focusedScenario": self.focused_scenario,
            "affectedTags": list(self.affected_tags),
            "affectedPlugs": list(self.affected_plugs),
            "paused": self.status == "paused",
            "lastError": self.last_error,
            "logCount": len(self.logs),
            "logFile": str(self._log_file) if self._log_file else None,
            "logDir": str(self.log_dir) if self.log_dir else None,
            "timeScale": self.time_scale,
            "speed": round(1.0 / self.time_scale, 4) if self.time_scale > 0 else 1.0,
        }

    def _register_execution(
        self,
        exec_id: str,
        scenario_name: str,
        args: dict[str, Any],
        validation: ValidationResult,
        *,
        status: str,
        error: str | None = None,
    ) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "executionId": exec_id,
            "scenario": scenario_name,
            "args": dict(args),
            "status": status,
            "startedAt": utc_now_iso(),
            "finishedAt": utc_now_iso() if status != "running" else None,
            "durationMs": 0 if status != "running" else None,
            "error": error,
            "logFile": str(self._log_file) if self._log_file else None,
            "affectedTags": list(validation.affected_tags),
            "affectedPlugs": list(validation.affected_plugs),
            "validation": validation.to_dict(),
            "_startMonotonic": time.monotonic(),
            "_logs": [],
        }
        self._executions[exec_id] = rec
        self._execution_order.append(exec_id)
        while len(self._execution_order) > MAX_EXECUTION_HISTORY:
            old_id = self._execution_order.pop(0)
            self._executions.pop(old_id, None)
            self._execution_tasks.pop(old_id, None)
        return rec

    def _finish_execution(self, exec_id: str, status: str, error: str | None = None) -> None:
        rec = self._executions.get(exec_id)
        if rec is None:
            return
        rec["status"] = status
        rec["error"] = error
        rec["finishedAt"] = utc_now_iso()
        start_m = rec.get("_startMonotonic")
        if start_m is not None:
            rec["durationMs"] = int(round((time.monotonic() - start_m) * 1000))
        rec["logFile"] = str(self._log_file) if self._log_file else rec.get("logFile")

    @staticmethod
    def _public_execution(rec: dict[str, Any], *, include_logs: bool = True, include_preview: bool = False) -> dict[str, Any]:
        out = {
            "executionId": rec["executionId"],
            "scenario": rec["scenario"],
            "args": rec["args"],
            "status": rec["status"],
            "startedAt": rec["startedAt"],
            "finishedAt": rec["finishedAt"],
            "durationMs": rec["durationMs"],
            "error": rec["error"],
            "logFile": rec["logFile"],
            "affectedTags": rec["affectedTags"],
            "affectedPlugs": rec["affectedPlugs"],
        }
        val = rec.get("validation") or {}
        if include_preview:
            out["validation"] = val
        else:
            out["validation"] = {
                "valid": val.get("valid", False),
                "issueCount": val.get("issueCount", 0),
                "issues": val.get("issues", []),
                "totalEstimatedDelayMs": val.get("totalEstimatedDelayMs", 0),
            }
        if include_logs:
            out["logs"] = list(rec.get("_logs") or [])
        return out

    def get_execution(self, exec_id: str, *, include_logs: bool = True, include_preview: bool = False) -> dict[str, Any] | None:
        rec = self._executions.get(exec_id)
        if rec is None:
            return None
        return self._public_execution(rec, include_logs=include_logs, include_preview=include_preview)

    def list_executions(self, limit: int = 25) -> list[dict[str, Any]]:
        ids = list(reversed(self._execution_order[-max(1, limit):]))
        return [
            self._public_execution(self._executions[eid], include_logs=False, include_preview=False)
            for eid in ids
            if eid in self._executions
        ]

    async def wait_for_execution(
        self,
        exec_id: str,
        *,
        timeout_seconds: float = 60.0,
        stop_on_timeout: bool = False,
    ) -> tuple[bool, dict[str, Any] | None]:
        """Wait for a launched execution to finish. Returns (timed_out, execution_dict)."""
        task = self._execution_tasks.get(exec_id)
        timed_out = False
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=max(0.1, float(timeout_seconds)))
            except asyncio.TimeoutError:
                timed_out = True
                if stop_on_timeout and self.active_execution_id == exec_id:
                    self.stop()
                    try:
                        await asyncio.wait_for(task, timeout=2.0)
                    except (asyncio.CancelledError, asyncio.TimeoutError):
                        pass
        return timed_out, self.get_execution(exec_id, include_logs=True, include_preview=False)

    def clear_logs(self) -> None:
        self.logs.clear()

    def pause(self) -> bool:
        """Pause a running scenario. Returns True if state transitioned to paused."""
        if self._task is not None and not self._task.done() and self._pause_event.is_set():
            self._pause_event.clear()
            self.status = "paused"
            self._record(
                self.active_scenario or "(system)",
                "system",
                None,
                "pause",
                f"Scenario '{self.active_scenario}' paused",
                status="warn",
            )
            return True
        return False

    def resume(self) -> bool:
        """Resume a paused scenario. Returns True if state transitioned back to running."""
        if self._task is not None and not self._task.done() and not self._pause_event.is_set():
            self.status = "running"
            self._pause_event.set()
            self._record(
                self.active_scenario or "(system)",
                "system",
                None,
                "resume",
                f"Scenario '{self.active_scenario}' resumed",
                status="info",
            )
            return True
        return False

    def reset(self) -> None:
        """Reset all simulated tags to configured initial values (SIM-01)."""
        if self._task is not None and not self._task.done():
            self._stop_event.set()
            self._pause_event.set()
        self.tag_store.reset_all()
        self.status = "idle"
        self.last_error = None
        self._record(
            self.active_scenario or "(system)",
            "system",
            None,
            "reset",
            "All tags reset to configured initial values",
            status="reset",
        )

    def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._stop_event.set()
            self._pause_event.set()
            self.status = "stopped"

    async def start(
        self,
        scenario_name: str,
        args: dict[str, Any] | None = None,
        *,
        reset_first: bool = True,
        time_scale: float | None = None,
        restart_if_running: bool = False,
    ) -> ValidationResult:
        """Validate and launch a scenario asynchronously. Returns validation result immediately."""
        if self._task is not None and not self._task.done():
            if not restart_if_running:
                raise RuntimeError(f"Scenario {self.active_scenario!r} is already running")
            prev_task = self._task
            self._stop_event.set()
            self._pause_event.set()
            try:
                await asyncio.wait_for(prev_task, timeout=2.0)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                prev_task.cancel()

        exec_id = uuid.uuid4().hex[:12]
        validation = self.validate(scenario_name, args, publish_focus=True)
        if not validation.valid:
            self.status = "failed"
            self.active_execution_id = exec_id
            self.last_error = validation.issues[0].message if validation.issues else "Validation failed"
            self._register_execution(
                exec_id, scenario_name, args or {}, validation, status="failed", error=self.last_error
            )
            self._record(
                scenario_name,
                "validator",
                validation.issues[0].step_index if validation.issues else None,
                "validate",
                f"Pre-run validation failed with {len(validation.issues)} issue(s): {self.last_error}",
                status="error",
            )
            return validation

        if time_scale is not None:
            self.time_scale = max(0.01, float(time_scale))

        self._stop_event = asyncio.Event()
        self._pause_event = asyncio.Event()
        self._pause_event.set()
        self.active_scenario = scenario_name
        self.active_execution_id = exec_id
        self.last_error = None
        self.status = "running"
        self._open_log_file(scenario_name)
        self._register_execution(exec_id, scenario_name, args or {}, validation, status="running")

        if reset_first:
            self.tag_store.reset_all()
            self._record(scenario_name, "system", None, "reset", "Reset tags to configured initial values", status="reset")

        task = asyncio.create_task(self._execute_scenario(exec_id, scenario_name, args or {}))
        self._task = task
        self._execution_tasks[exec_id] = task
        return validation

    async def run_to_completion(
        self,
        scenario_name: str,
        args: dict[str, Any] | None = None,
        *,
        reset_first: bool = True,
        time_scale: float | None = None,
    ) -> tuple[ValidationResult, str]:
        validation = await self.start(scenario_name, args, reset_first=reset_first, time_scale=time_scale)
        if not validation.valid:
            return validation, "failed"
        assert self._task is not None
        await self._task
        return validation, self.status

    async def _execute_scenario(self, exec_id: str, scenario_name: str, args: dict[str, Any]) -> None:
        try:
            self._record(scenario_name, f"scenario:{scenario_name}", None, "start", f"Scenario '{scenario_name}' started", status="info")
            entry = self.scenario_doc["scenarios"][scenario_name]
            steps, _ = extract_scenario_steps(entry)
            await self._run_steps(scenario_name, f"scenario:{scenario_name}", steps, dict(args))
            self.status = "passed"
            self._record(scenario_name, f"scenario:{scenario_name}", None, "complete", f"Scenario '{scenario_name}' passed", status="ok")
            self._finish_execution(exec_id, "passed")
        except asyncio.CancelledError:
            self.status = "stopped"
            self._record(scenario_name, f"scenario:{scenario_name}", None, "stop", f"Scenario '{scenario_name}' stopped", status="stopped")
            self._finish_execution(exec_id, "stopped", "Scenario stopped")
        except ScenarioFailedError as exc:
            self.status = "failed"
            self.last_error = str(exc)
            self._record(scenario_name, f"scenario:{scenario_name}", None, "fail", str(exc), status="error")
            self._finish_execution(exec_id, "failed", str(exc))
        except Exception as exc:
            self.status = "failed"
            self.last_error = str(exc)
            LOGGER.exception("Unexpected error executing scenario %s", scenario_name)
            self._record(scenario_name, f"scenario:{scenario_name}", None, "error", f"Unexpected error: {exc}", status="error")
            self._finish_execution(exec_id, "failed", str(exc))

    async def _run_steps(
        self,
        scenario_name: str,
        source: str,
        steps: list[dict[str, Any]],
        env: dict[str, Any],
    ) -> None:
        for idx, step in enumerate(steps, start=1):
            await self._wait_if_paused()

            op = step["op"]

            if op == "getTag":
                tag_id = self._resolve_str(step, "tag", "tagParam", env)
                val = self.tag_store.get_value(tag_id)
                store_as = step.get("storeAs")
                if store_as:
                    env[str(store_as)] = val
                self._record(scenario_name, source, idx, op, f"GetTag {tag_id} = {val!r}", tag=tag_id, value=val)

            elif op == "setTag":
                tag_id = self._resolve_str(step, "tag", "tagParam", env)
                val = self._resolve_val(step, "value", "valueParam", env)
                prev, new_val = self.tag_store.set_value(tag_id, val, source="sim")
                self._record(scenario_name, source, idx, op, f"SetTag {tag_id} = {new_val!r}", tag=tag_id, value=new_val, previous_value=prev)

            elif op == "setTags":
                values = {str(k): v for k, v in step["values"].items()}
                results = self.tag_store.set_many(values, source="sim")
                for tag_id, prev, new_val in results:
                    self._record(scenario_name, source, idx, op, f"SetTags {tag_id} = {new_val!r}", tag=tag_id, value=new_val, previous_value=prev)

            elif op == "setPlug":
                eq_id = self._resolve_str(step, "equipment", "equipmentParam", env)
                plug_name = self._resolve_str(step, "plug", "plugParam", env)
                val = self._resolve_val(step, "value", "valueParam", env)
                tag_id = str(self.mapping["equipment"][eq_id]["plugs"][plug_name])
                prev, new_val = self.tag_store.set_value(tag_id, val, source="sim")
                self._record(
                    scenario_name, source, idx, op,
                    f"SetPlug {eq_id}.{plug_name} ({tag_id}) = {new_val!r}",
                    tag=tag_id, value=new_val, previous_value=prev,
                )

            elif op == "wait":
                ms = self._resolve_int(step, "durationMs", "durationMsParam", env)
                self._record(scenario_name, source, idx, op, f"Wait {ms} ms", value=ms, status="info")
                await self._sleep_ms(ms)

            elif op == "waitUntil":
                tag_id = self._resolve_str(step, "tag", "tagParam", env)
                expected = self._resolve_val(step, "expected", "expectedParam", env)
                timeout_ms = self._resolve_int(step, "timeoutMs", "timeoutMsParam", env)
                poll_ms = int(step.get("pollMs", 100))
                tdef = self.tag_store.get_def(tag_id)
                remaining_sec = (timeout_ms / 1000.0) * self.time_scale
                while True:
                    await self._wait_if_paused()
                    actual = self.tag_store.get_value(tag_id)
                    if values_equal(actual, expected, tdef.data_type):
                        self._record(
                            scenario_name, source, idx, op,
                            f"WaitUntil matched {tag_id} == {expected!r}",
                            tag=tag_id, value=actual,
                        )
                        break
                    if remaining_sec <= 0:
                        raise ScenarioFailedError(
                            f"WaitUntil timeout after {timeout_ms} ms on {tag_id}: expected {expected!r}, actual {actual!r}"
                        )
                    await self._sleep_ms(poll_ms)
                    remaining_sec -= (poll_ms / 1000.0) * self.time_scale

            elif op == "rampTag":
                tag_id = self._resolve_str(step, "tag", "tagParam", env)
                target = float(self._resolve_val(step, "target", "targetParam", env))
                duration_ms = self._resolve_int(step, "durationMs", "durationMsParam", env)
                interval_ms = self._resolve_int(step, "intervalMs", "intervalMsParam", env)
                tdef = self.tag_store.get_def(tag_id)
                start_val = float(self.tag_store.get_value(tag_id))

                if duration_ms <= 0:
                    coerced = int(round(target)) if tdef.data_type in ("Int32", "Int64") else round(target, 4)
                    prev, new_val = self.tag_store.set_value(tag_id, coerced, source="sim")
                    self._record(scenario_name, source, idx, op, f"RampTag {tag_id} = {new_val!r}", tag=tag_id, value=new_val, previous_value=prev)
                    continue

                steps_count = max(1, math.ceil(duration_ms / interval_ms))
                step_delay_ms = duration_ms / steps_count
                for s in range(1, steps_count + 1):
                    await self._sleep_ms(int(round(step_delay_ms)))
                    frac = s / steps_count
                    val = start_val + (target - start_val) * frac
                    coerced = int(round(val)) if tdef.data_type in ("Int32", "Int64") else round(val, 4)
                    prev, new_val = self.tag_store.set_value(tag_id, coerced, source="sim")
                    self._record(
                        scenario_name, source, idx, op,
                        f"RampTag {tag_id} ({s}/{steps_count}) = {new_val!r}",
                        tag=tag_id, value=new_val, previous_value=prev,
                    )

            elif op == "repeat":
                count = self._resolve_int(step, "count", "countParam", env)
                nested = step["steps"]
                for i in range(1, count + 1):
                    self._record(scenario_name, source, idx, op, f"Repeat iteration {i}/{count}", value=i, status="info")
                    await self._run_steps(scenario_name, f"{source}#repeat[{i}/{count}]", nested, dict(env))

            elif op == "assertTag":
                tag_id = self._resolve_str(step, "tag", "tagParam", env)
                expected = self._resolve_val(step, "expected", "expectedParam", env)
                tdef = self.tag_store.get_def(tag_id)
                actual = self.tag_store.get_value(tag_id)
                if not values_equal(actual, expected, tdef.data_type):
                    msg = f"AssertTag failed on {tag_id}: expected {expected!r}, actual {actual!r}"
                    self._record(scenario_name, source, idx, op, msg, tag=tag_id, value=actual, status="error")
                    raise ScenarioFailedError(msg)
                self._record(scenario_name, source, idx, op, f"AssertTag passed: {tag_id} == {expected!r}", tag=tag_id, value=actual)

            elif op == "log":
                msg = format_safe_template(str(step["message"]), env)
                self._record(scenario_name, source, idx, op, msg, status="info")

            elif op == "setRoute":
                route_id = self._resolve_str(step, "routeId", "routeIdParam", env)
                route = self.mapping.get("routes", {}).get(route_id)
                if not isinstance(route, dict) or not route.get("trackSetValues") or not route.get("sourceSignalTag"):
                    msg = f"Set Route failed: invalid mapping for {route_id}"
                    self._record(scenario_name, source, idx, op, msg, status="error")
                    raise ScenarioFailedError(msg)

                track_map = {str(k): v for k, v in route["trackSetValues"].items()}
                results = self.tag_store.set_many(track_map, source="sim")
                for t_id, prev, new_val in results:
                    self._record(scenario_name, source, idx, "setTags", f"SetRoute[{route_id}] {t_id} = {new_val!r}", tag=t_id, value=new_val, previous_value=prev)

                for t_id, expected in track_map.items():
                    tdef = self.tag_store.get_def(t_id)
                    actual = self.tag_store.get_value(t_id)
                    if not values_equal(actual, expected, tdef.data_type):
                        msg = f"SetRoute[{route_id}] AssertTag failed on {t_id}: expected {expected!r}, actual {actual!r}"
                        self._record(scenario_name, source, idx, "assertTag", msg, tag=t_id, value=actual, status="error")
                        raise ScenarioFailedError(msg)
                    self._record(scenario_name, source, idx, "assertTag", f"SetRoute[{route_id}] verified {t_id} == {expected!r}", tag=t_id, value=actual)

                sig_tag = str(route["sourceSignalTag"])
                sig_aspect = route.get("sourceSignalAspect", "Green")
                prev, new_val = self.tag_store.set_value(sig_tag, sig_aspect, source="sim")
                self._record(scenario_name, source, idx, "setTag", f"SetRoute[{route_id}] {sig_tag} = {new_val!r}", tag=sig_tag, value=new_val, previous_value=prev)

                route_state_tag = route.get("routeStateTag")
                if route_state_tag:
                    prev_rs, new_rs = self.tag_store.set_value(str(route_state_tag), "Set", source="sim")
                    self._record(scenario_name, source, idx, "setTag", f"SetRoute[{route_id}] {route_state_tag} = {new_rs!r}", tag=str(route_state_tag), value=new_rs, previous_value=prev_rs)

                self._record(scenario_name, source, idx, "log", f"Set Route completed: {route_id}", status="info")

            elif op == "remoteWrite":
                server_name = self._resolve_str(step, "server", "serverParam", env) if (step.get("server") or step.get("serverParam")) else ""
                endpoint = self._resolve_str(step, "endpoint", "endpointParam", env) if (step.get("endpoint") or step.get("endpointParam")) else ""
                node_id = self._resolve_str(step, "nodeId", "nodeIdParam", env)
                val = self._resolve_val(step, "value", "valueParam", env)
                dt = str(step.get("dataType") or "auto")
                try:
                    resolved_ep, resolved_ns, timeout_s = resolve_remote_target(
                        self.remote_servers,
                        server_name=server_name,
                        endpoint=endpoint,
                        namespace_uri=str(step.get("namespaceUri") or ""),
                    )
                    res = await self.remote_client.write_node(
                        resolved_ep,
                        node_id,
                        val,
                        dt,
                        namespace_uri=resolved_ns,
                        timeout_seconds=timeout_s,
                    )
                except Exception as exc:
                    msg = f"RemoteWrite failed ({server_name or endpoint} | {node_id} = {val!r}): {exc}"
                    self._record(scenario_name, source, idx, op, msg, tag=node_id, value=val, status="error")
                    raise ScenarioFailedError(msg) from exc
                self._record(
                    scenario_name, source, idx, op,
                    f"RemoteWrite {server_name or resolved_ep} | {res['nodeId']} = {res['value']!r} (Good)",
                    tag=res["nodeId"], value=res["value"], status="ok",
                )

            elif op == "remoteRead":
                server_name = self._resolve_str(step, "server", "serverParam", env) if (step.get("server") or step.get("serverParam")) else ""
                endpoint = self._resolve_str(step, "endpoint", "endpointParam", env) if (step.get("endpoint") or step.get("endpointParam")) else ""
                node_id = self._resolve_str(step, "nodeId", "nodeIdParam", env)
                store_as = str(step.get("storeAs") or "")
                try:
                    resolved_ep, resolved_ns, timeout_s = resolve_remote_target(
                        self.remote_servers,
                        server_name=server_name,
                        endpoint=endpoint,
                        namespace_uri=str(step.get("namespaceUri") or ""),
                    )
                    res = await self.remote_client.read_node(
                        resolved_ep,
                        node_id,
                        namespace_uri=resolved_ns,
                        timeout_seconds=timeout_s,
                    )
                except Exception as exc:
                    msg = f"RemoteRead failed ({server_name or endpoint} | {node_id}): {exc}"
                    self._record(scenario_name, source, idx, op, msg, tag=node_id, status="error")
                    raise ScenarioFailedError(msg) from exc
                if res.get("isBadQuality"):
                    msg = f"RemoteRead bad quality ({server_name or resolved_ep} | {res['nodeId']}): {res['statusCode']}"
                    self._record(scenario_name, source, idx, op, msg, tag=res["nodeId"], status="error")
                    raise ScenarioFailedError(msg)
                if store_as:
                    env[store_as] = res["value"]
                self._record(
                    scenario_name, source, idx, op,
                    f"RemoteRead {server_name or resolved_ep} | {res['nodeId']} -> {res['value']!r} ({res['statusCode']})",
                    tag=res["nodeId"], value=res["value"], status="ok",
                )

            elif op == "call":
                seq_name = str(step["sequence"])
                seq_def = self.scenario_doc["sequences"][seq_name]
                child_env = dict(step.get("args", {}))
                self._record(scenario_name, source, idx, op, f"Call sequence {seq_name}({child_env})", status="info")
                await self._run_steps(scenario_name, f"sequence:{seq_name}", seq_def["steps"], child_env)

    @staticmethod
    def _resolve_str(step: dict[str, Any], key: str, param_key: str, env: dict[str, Any]) -> str:
        if param_key in step and step[param_key] not in (None, ""):
            return str(env[step[param_key]])
        return str(step[key])

    @staticmethod
    def _resolve_int(step: dict[str, Any], key: str, param_key: str, env: dict[str, Any]) -> int:
        if param_key in step and step[param_key] not in (None, ""):
            return int(env[step[param_key]])
        return int(step[key])

    @staticmethod
    def _resolve_val(step: dict[str, Any], key: str, param_key: str, env: dict[str, Any]) -> Any:
        if param_key in step and step[param_key] not in (None, ""):
            return env[step[param_key]]
        return step[key]
