from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import uuid
import copy
import yaml
from dataclasses import dataclass, field
from pathlib import Path

from app.runtime.config_defaults import LOG_LEVEL, PLUGIN_DEFAULTS
from app.runtime.plugin_contract import ContractError
from app.runtime.plugin_rpc import RpcClient
from app.runtime.plugin_store import ActiveRelease
from app.utils.log_sanitizer import sanitize_log_text
from app.utils.logger import configure_named_file_logger, feature_runtime_log_path
from app.utils.logger import (
    LogSession,
    configure_feature_session_logger,
    current_log_session,
)
from telepiplex_plugin_sdk.diagnostics import (
    render_machine_event,
    sanitize_diagnostic_value,
)


_FEATURE_LOG_LEVEL = re.compile(
    r"^\[[^\]\r\n]+\]\s+\[(?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL)\]\s+"
    r"\[[^\]\r\n]+\](?:\s|$)"
)
_FEATURE_LOG_READ_CHUNK_BYTES = 64 * 1024
_FEATURE_LOG_MAX_PARSED_LINE_BYTES = 1024 * 1024


class SupervisorError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)


@dataclass(frozen=True)
class PluginHealth:
    plugin_id: str
    state: str
    active_tasks: int
    restart_count: int
    last_error: str = ""


@dataclass(frozen=True)
class DrainResult:
    plugin_id: str
    state: str
    active_tasks: int
    interrupted_task_ids: tuple[str, ...] = ()


@dataclass
class PluginProcess:
    instance_id: str
    plugin_id: str
    release: ActiveRelease
    shadow: bool
    socket_path: Path
    argv: tuple[str, ...]
    startup_token: str = ""
    state: str = "starting"
    restart_count: int = 0
    last_error: str = ""
    logs: list[str] = field(default_factory=list)
    child: object = None
    client: RpcClient | None = None
    monitor_task: asyncio.Task | None = None
    resume_task: asyncio.Task | None = None
    log_tasks: list[asyncio.Task] = field(default_factory=list)
    desired_stop: bool = False
    last_diagnostic_sequence: int = 0
    config: dict | None = None
    config_path: Path | None = None

    @property
    def pid(self) -> int | None:
        return self.child.pid if self.child is not None else None


class RoutedPluginClient:
    """Stable route handle that follows a process across token rotation."""

    def __init__(self, process: PluginProcess):
        self.process = process

    async def request(self, *args, **kwargs):
        client = self.process.client
        if client is None:
            raise ContractError("unavailable", "Feature RPC client is unavailable")
        return await client.request(*args, **kwargs)


class PluginSupervisor:
    def __init__(
        self,
        *,
        startup_timeout: float = PLUGIN_DEFAULTS["startup_timeout"],
        restart_limit: int = PLUGIN_DEFAULTS["restart_limit"],
        restart_backoff: float = 1,
        max_log_lines: int = 200,
        runtime_root: Path = Path(PLUGIN_DEFAULTS["runtime_root"]),
        broker=None,
        log_level: str = LOG_LEVEL,
        restart_listener=None,
        log_session: LogSession | None = None,
    ):
        self.startup_timeout = float(startup_timeout)
        self.restart_limit = max(0, int(restart_limit))
        self.restart_backoff = max(0, float(restart_backoff))
        self.max_log_lines = max(1, int(max_log_lines))
        self.runtime_root = Path(runtime_root).resolve()
        self.runtime_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.broker = broker
        self.log_level = str(log_level or LOG_LEVEL)
        self.restart_listener = restart_listener
        self.log_session = log_session or current_log_session()
        self._active: dict[str, PluginProcess] = {}
        self._instances: dict[str, PluginProcess] = {}

    async def start(self, release: ActiveRelease, *, shadow: bool = False, config: dict | None = None) -> PluginProcess:
        if not shadow and release.plugin_id in self._active:
            raise SupervisorError("already_running", f"Feature is already running: {release.plugin_id}")
        instance_id = (
            f"{release.plugin_id}@{release.version}-{uuid.uuid4().hex[:8]}"
            if shadow or config is not None else release.plugin_id
        )
        socket_name = hashlib.sha256(instance_id.encode("utf-8")).hexdigest()[:16]
        socket_path = self.runtime_root / f"{socket_name}.sock"
        executable = release.path / "venv/bin/python"
        argv = (str(executable), "-m", "telepiplex_plugin_sdk.runner")
        process = PluginProcess(
            instance_id=instance_id,
            plugin_id=release.plugin_id,
            release=release,
            shadow=bool(shadow),
            socket_path=socket_path,
            argv=argv,
            config=copy.deepcopy(config),
            config_path=(self.runtime_root / f"{socket_name}.yaml") if config is not None else None,
        )
        self._instances[instance_id] = process
        try:
            await self._launch_once(process)
        except asyncio.CancelledError:
            await self._terminate_child(process)
            self._instances.pop(instance_id, None)
            raise
        except Exception as exc:
            await self._terminate_child(process)
            self._instances.pop(instance_id, None)
            raise SupervisorError("startup_failed", self._safe_error(exc)) from None
        if not shadow:
            self._active[release.plugin_id] = process
        self._log_feature_event(
            process,
            "feature_runtime_started",
            instance_id=process.instance_id,
            shadow=process.shadow,
            version=process.release.version,
            runtime_log=self._runtime_log_path(process),
        )
        process.monitor_task = asyncio.create_task(self._monitor(process, process.child))
        return process

    def promote(self, process: PluginProcess):
        if process.state != "healthy":
            raise SupervisorError("not_healthy", "only a healthy shadow process can be promoted")
        previous = self._active.get(process.plugin_id)
        if self.broker is not None:
            if previous is not None and previous is not process:
                self.broker.set_active(previous.startup_token, False)
            self.broker.set_active(process.startup_token, True)
        process.shadow = False
        self._active[process.plugin_id] = process

    def process(self, plugin_id: str) -> PluginProcess | None:
        return self._active.get(str(plugin_id))

    def _resolve(self, target: str | PluginProcess) -> PluginProcess:
        if isinstance(target, PluginProcess):
            return target
        process = self.process(str(target))
        if process is None:
            raise SupervisorError("not_running", f"Feature is not running: {target}")
        return process

    async def _launch_once(self, process: PluginProcess):
        executable = Path(process.argv[0])
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise SupervisorError("invalid_runtime", f"Feature Python is not executable: {executable}")
        process.socket_path.unlink(missing_ok=True)
        self._revoke_token(process)
        process.startup_token = secrets.token_urlsafe(32)
        if self.broker is not None:
            self.broker.register(
                process.plugin_id,
                process.startup_token,
                process.release.manifest,
                instance_id=process.instance_id,
                active=(not process.shadow and self._active.get(process.plugin_id, process) is process),
            )
        process.state = "starting"
        process.last_diagnostic_sequence = 0
        environment = {
            key: value
            for key, value in os.environ.items()
            if key in {"PATH", "LANG", "LC_ALL", "TZ", "HOME"}
        }
        environment.update({
            "PYTHONUNBUFFERED": "1",
            "TPX_PLUGIN_ID": process.plugin_id,
            "TPX_PLUGIN_VERSION": process.release.version,
            "TPX_ENTRY_POINT": process.release.manifest.entry_point,
            "TPX_SOCKET_PATH": str(process.socket_path),
            "TPX_CONFIG_PATH": str(process.config_path or process.release.path.parent.parent / "config.yaml"),
            "TPX_STATE_PATH": str(process.release.path.parent.parent / "state"),
            "TPX_STARTUP_TOKEN": process.startup_token,
            "TPX_HOST_SOCKET_PATH": str(
                self.broker.socket_path
                if self.broker is not None
                else self.runtime_root / "host.sock"
            ),
            "TPX_LOG_LEVEL": self.log_level,
            "TPX_RUNTIME_LOG_PATH": str(self._runtime_log_path(process)),
            "TPX_LOG_SESSION_ID": (
                self.log_session.session_id if self.log_session is not None else ""
            ),
            "TPX_INSTANCE_ID": process.instance_id,
        })
        if process.config_path is not None:
            fd = os.open(process.config_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                os.fchmod(handle.fileno(), 0o600)
                yaml.safe_dump(process.config, handle, allow_unicode=True, sort_keys=False)
            environment["TPX_CONFIG_MODE"] = "central"
        process.child = await asyncio.create_subprocess_exec(
            *process.argv,
            cwd=str(process.release.path),
            env=environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        child = process.child
        process.log_tasks = []
        for stream, label in (
            (child.stdout, "stdout"),
            (child.stderr, "stderr"),
        ):
            task = asyncio.create_task(
                self._capture_logs(process, stream, label),
                name=f"feature-log:{process.instance_id}:{label}",
            )
            task.add_done_callback(
                lambda completed, captured_child=child, captured_label=label:
                self._log_capture_finished(
                    process,
                    captured_child,
                    captured_label,
                    completed,
                )
            )
            process.log_tasks.append(task)
        process.client = RpcClient(process.socket_path, process.startup_token)

        loop = asyncio.get_running_loop()
        deadline_at = loop.time() + self.startup_timeout
        last_error = "socket not ready"
        while loop.time() < deadline_at:
            if process.child.returncode is not None:
                raise SupervisorError(
                    "process_exited",
                    f"Feature exited during startup with code {process.child.returncode}",
                )
            if process.socket_path.exists():
                remaining = max(0.01, deadline_at - loop.time())
                try:
                    handshake = await process.client.request(
                        "handshake",
                        {},
                        deadline=min(0.25, remaining),
                    )
                    if (
                        handshake.get("plugin_id") != process.plugin_id
                        or handshake.get("version") != process.release.version
                    ):
                        raise SupervisorError("identity_mismatch", "Feature handshake identity mismatch")
                    process.state = "healthy"
                    process.last_error = ""
                    return
                except ContractError as exc:
                    last_error = f"{exc.code}: {exc}"
            await asyncio.sleep(0.01)
        raise SupervisorError("startup_timeout", last_error)

    async def _capture_logs(self, process: PluginProcess, stream, label: str):
        async for line in self._iter_stream_lines(stream):
            raw_text = line.decode("utf-8", errors="replace").rstrip().replace(
                process.startup_token,
                "***redacted***",
            )
            feature_logger = self._feature_logger(process)
            diagnostic_event = None
            if raw_text.startswith("@tpx-event-v1 "):
                try:
                    candidate = json.loads(raw_text.removeprefix("@tpx-event-v1 "))
                    if isinstance(candidate, dict) and candidate.get("schema_version") == "1.0":
                        diagnostic_event = candidate
                except (json.JSONDecodeError, TypeError, ValueError):
                    diagnostic_event = None
            if diagnostic_event is not None:
                existing_paths = list(
                    (diagnostic_event.get("privacy") or {}).get("redacted_paths") or []
                )
                event_without_privacy = dict(diagnostic_event)
                event_without_privacy.pop("privacy", None)
                diagnostic_event, newly_redacted = sanitize_diagnostic_value(
                    event_without_privacy
                )
                redacted_paths = sorted(set(existing_paths + newly_redacted))
                diagnostic_event["privacy"] = {
                    "redacted_paths": redacted_paths,
                    "redaction_count": len(redacted_paths),
                    "sanitized": True,
                }
                text = "@tpx-event-v1 " + render_machine_event(diagnostic_event)
                process.logs.append(f"{label}: {text}")
                if len(process.logs) > self.max_log_lines:
                    del process.logs[:-self.max_log_lines]
                producer_sequence = int(
                    (diagnostic_event.get("sequence") or {}).get("producer") or 0
                )
                expected_sequence = process.last_diagnostic_sequence + 1
                if producer_sequence > expected_sequence:
                    feature_logger.warning(
                        "Feature 诊断事件序号出现缺口",
                        extra={
                            "event_name": "diagnostics.event_gap",
                            "diagnostic_component": process.plugin_id,
                            "diagnostic_runtime": {
                                "plugin_id": process.plugin_id,
                                "plugin_version": process.release.version,
                                "instance_id": process.instance_id,
                                "pid": process.pid,
                            },
                            "diagnostic_fields": {
                                "stage": "diagnostics_transport",
                                "status": "gap_detected",
                                "input": {
                                    "expected_sequence": expected_sequence,
                                    "received_sequence": producer_sequence,
                                },
                            },
                        },
                    )
                process.last_diagnostic_sequence = max(
                    process.last_diagnostic_sequence,
                    producer_sequence,
                )
                feature_logger.log(
                    logging.getLevelName(str(diagnostic_event.get("level") or "INFO")),
                    str((diagnostic_event.get("event") or {}).get("message") or "Feature event"),
                    extra={"diagnostic_event": diagnostic_event},
                )
                continue
            text = sanitize_log_text(raw_text)
            process.logs.append(f"{label}: {text}")
            if len(process.logs) > self.max_log_lines:
                del process.logs[:-self.max_log_lines]
            feature_logger.log(
                self._captured_log_level(text, label),
                text,
                extra={
                    "event_name": "feature.process_output",
                    "diagnostic_component": process.plugin_id,
                    "diagnostic_runtime": {
                        "plugin_id": process.plugin_id,
                        "plugin_version": process.release.version,
                        "instance_id": process.instance_id,
                        "pid": process.pid,
                    },
                    "diagnostic_fields": {
                        "stage": "process_output",
                        "status": "observed",
                        "output": {"stream": label},
                    },
                },
            )

    async def _iter_stream_lines(self, stream):
        buffer = bytearray()
        oversize_hash = None
        oversize_bytes = 0
        while True:
            chunk = await stream.read(_FEATURE_LOG_READ_CHUNK_BYTES)
            if not chunk:
                break
            pending = chunk
            while pending:
                newline = pending.find(b"\n")
                if oversize_hash is not None:
                    if newline < 0:
                        oversize_hash.update(pending)
                        oversize_bytes += len(pending)
                        pending = b""
                        continue
                    oversize_hash.update(pending[:newline])
                    oversize_bytes += newline
                    yield self._oversize_line(oversize_bytes, oversize_hash)
                    oversize_hash = None
                    oversize_bytes = 0
                    pending = pending[newline + 1:]
                    continue
                if newline < 0:
                    buffer.extend(pending)
                    pending = b""
                    if len(buffer) > _FEATURE_LOG_MAX_PARSED_LINE_BYTES:
                        oversize_hash = hashlib.sha256()
                        oversize_hash.update(buffer)
                        oversize_bytes = len(buffer)
                        buffer.clear()
                    continue
                buffer.extend(pending[:newline])
                if len(buffer) > _FEATURE_LOG_MAX_PARSED_LINE_BYTES:
                    digest = hashlib.sha256(buffer)
                    yield self._oversize_line(len(buffer), digest)
                else:
                    yield bytes(buffer)
                buffer.clear()
                pending = pending[newline + 1:]
        if oversize_hash is not None:
            yield self._oversize_line(oversize_bytes, oversize_hash)
        elif buffer:
            yield bytes(buffer)

    @staticmethod
    def _oversize_line(byte_count: int, digest) -> bytes:
        return (
            "Feature output line omitted "
            f"bytes={int(byte_count)} sha256={digest.hexdigest()}"
        ).encode("utf-8")

    def _log_capture_finished(
        self,
        process: PluginProcess,
        child,
        label: str,
        task: asyncio.Task,
    ) -> None:
        if task.cancelled() or process.desired_stop or process.child is not child:
            return
        if child.returncode is not None:
            return
        try:
            error = task.exception()
        except asyncio.CancelledError:
            return
        process.last_error = (
            f"Feature {label} capture stopped"
            + (f": {type(error).__name__}" if error is not None else "")
        )
        self._log_feature_event(
            process,
            "feature_log_capture_stopped",
            level=logging.ERROR,
            stream=label,
            error=process.last_error,
        )
        try:
            child.terminate()
        except ProcessLookupError:
            pass

    @staticmethod
    def _captured_log_level(text: str, label: str) -> int:
        match = _FEATURE_LOG_LEVEL.match(text)
        if match is not None:
            return logging.getLevelName(match.group("level"))
        return logging.WARNING if label == "stderr" else logging.INFO

    async def _monitor(self, process: PluginProcess, child):
        return_code = await child.wait()
        await asyncio.gather(*process.log_tasks, return_exceptions=True)
        if process.desired_stop or process.child is not child:
            return
        process.last_error = f"Feature exited unexpectedly with code {return_code}"
        process.state = "failed"
        self._log_feature_event(
            process,
            "feature_runtime_exited",
            level=logging.ERROR,
            return_code=return_code,
        )
        self._revoke_token(process)
        await self._restart(process)

    async def _restart(self, process: PluginProcess):
        while not process.desired_stop and process.restart_count < self.restart_limit:
            process.restart_count += 1
            self._log_feature_event(
                process,
                "feature_runtime_restart_scheduled",
                restart_count=process.restart_count,
            )
            await asyncio.sleep(self.restart_backoff * (2 ** (process.restart_count - 1)))
            try:
                await self._launch_once(process)
            except Exception as exc:
                process.last_error = self._safe_error(exc)
                self._log_feature_event(
                    process,
                    "feature_runtime_restart_failed",
                    level=logging.ERROR,
                    restart_count=process.restart_count,
                    error=process.last_error,
                )
                await self._terminate_child(process)
                continue
            self._log_feature_event(
                process,
                "feature_runtime_restarted",
                restart_count=process.restart_count,
            )
            process.monitor_task = asyncio.create_task(self._monitor(process, process.child))
            if self.restart_listener is not None:
                try:
                    result = self.restart_listener(process)
                    if asyncio.iscoroutine(result):
                        await result
                except Exception as exc:
                    self._log_feature_event(
                        process,
                        "feature_runtime_restart_reconcile_failed",
                        level=logging.ERROR,
                        restart_count=process.restart_count,
                        error=self._safe_error(exc),
                    )
            return
        process.state = "quarantined"
        self._log_feature_event(
            process,
            "feature_runtime_quarantined",
            level=logging.ERROR,
            restart_count=process.restart_count,
            error=process.last_error,
        )

    async def health(self, target: str | PluginProcess) -> PluginHealth:
        process = self._resolve(target)
        if process.state in {"quarantined", "failed", "stopped"} or process.client is None:
            return PluginHealth(
                process.plugin_id,
                process.state,
                0,
                process.restart_count,
                process.last_error,
            )
        try:
            result = await process.client.request("health", {}, deadline=1)
        except ContractError as exc:
            process.last_error = self._safe_error(exc)
            return PluginHealth(
                process.plugin_id,
                "failed",
                0,
                process.restart_count,
                process.last_error,
            )
        return PluginHealth(
            process.plugin_id,
            str(result.get("state") or process.state),
            int(result.get("active_tasks") or 0),
            process.restart_count,
            process.last_error,
        )

    @staticmethod
    async def _cancel_pending_resume(process):
        task = process.resume_task
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        process.resume_task = None

    async def _resume_legacy(self, process, client):
        # Pre-2.7 SDKs reject resume while a background job is finishing.
        delay = 0.1
        while process.state == "draining" and not process.desired_stop and process.client is client:
            await asyncio.sleep(delay)
            if process.client is not client or process.desired_stop or process.state != "draining":
                return
            try:
                response = await client.request("resume", {}, deadline=2)
            except ContractError as exc:
                if exc.code != "busy":
                    process.last_error = self._safe_error(exc)
                    return
                delay = min(5.0, delay * 2)
                continue
            if process.client is client and not process.desired_stop:
                process.state = str(response.get("state") or "healthy")
            return

    async def drain(self, target: str | PluginProcess, timeout: float) -> DrainResult:
        process = self._resolve(target)
        await self._cancel_pending_resume(process)
        if process.client is None:
            raise SupervisorError("unavailable", "Feature RPC client is unavailable")
        loop = asyncio.get_running_loop()
        deadline_at = loop.time() + float(timeout)
        try:
            result = await process.client.request("drain", {}, deadline=float(timeout))
        except ContractError as exc:
            raise SupervisorError(exc.code, self._safe_error(exc)) from None
        process.state = "draining"
        active_tasks = int(result.get("active_tasks") or 0)
        while active_tasks and loop.time() < deadline_at:
            await asyncio.sleep(min(0.05, max(0, deadline_at - loop.time())))
            remaining = deadline_at - loop.time()
            if remaining <= 0:
                break
            try:
                health = await process.client.request(
                    "health",
                    {},
                    deadline=min(1, remaining),
                )
            except ContractError:
                break
            active_tasks = int(health.get("active_tasks") or 0)
        return DrainResult(
            plugin_id=process.plugin_id,
            state=str(result.get("state") or "draining"),
            active_tasks=active_tasks,
            interrupted_task_ids=(
                tuple(str(value) for value in result.get("interrupted_task_ids") or [])
                if active_tasks else ()
            ),
        )

    async def resume(self, target: str | PluginProcess) -> PluginHealth:
        process = self._resolve(target)
        if process.client is None:
            raise SupervisorError("unavailable", "Feature RPC client is unavailable")
        await self._cancel_pending_resume(process)
        try:
            result = await process.client.request("resume", {}, deadline=2)
        except ContractError as exc:
            if exc.code == "busy" and process.state == "draining" and not process.desired_stop:
                process.resume_task = asyncio.create_task(self._resume_legacy(process, process.client))
                return await self.health(process)
            raise SupervisorError(exc.code, self._safe_error(exc)) from None
        process.state = str(result.get("state") or "healthy")
        return PluginHealth(
            process.plugin_id,
            process.state,
            int(result.get("active_tasks") or 0),
            process.restart_count,
            process.last_error,
        )

    async def stop(self, target: str | PluginProcess, timeout: float = 10):
        process = self._resolve(target)
        process.desired_stop = True
        await self._cancel_pending_resume(process)
        self._revoke_token(process)
        if process.client is not None and process.child is not None and process.child.returncode is None:
            try:
                await process.client.request("shutdown", {}, deadline=min(float(timeout), 2))
            except ContractError:
                pass
        if process.child is not None and process.child.returncode is None:
            try:
                await asyncio.wait_for(process.child.wait(), timeout=float(timeout))
            except TimeoutError:
                process.child.terminate()
                try:
                    await asyncio.wait_for(process.child.wait(), timeout=1)
                except TimeoutError:
                    process.child.kill()
                    await process.child.wait()
        await asyncio.gather(*process.log_tasks, return_exceptions=True)
        process.socket_path.unlink(missing_ok=True)
        if process.config_path is not None:
            process.config_path.unlink(missing_ok=True)
        self._revoke_token(process)
        process.state = "stopped"
        self._log_feature_event(
            process,
            "feature_runtime_stopped",
            instance_id=process.instance_id,
        )
        if self._active.get(process.plugin_id) is process:
            self._active.pop(process.plugin_id, None)
        self._instances.pop(process.instance_id, None)
        monitor = process.monitor_task
        if monitor is not None and monitor is not asyncio.current_task() and not monitor.done():
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)

    async def _terminate_child(self, process: PluginProcess):
        self._revoke_token(process)
        child = process.child
        if child is not None and child.returncode is None:
            child.terminate()
            try:
                await asyncio.wait_for(child.wait(), timeout=1)
            except TimeoutError:
                child.kill()
                await child.wait()
        await asyncio.gather(*process.log_tasks, return_exceptions=True)
        process.socket_path.unlink(missing_ok=True)
        if process.config_path is not None:
            process.config_path.unlink(missing_ok=True)
        self._revoke_token(process)

    def _revoke_token(self, process: PluginProcess):
        if self.broker is not None and process.startup_token:
            self.broker.unregister(process.startup_token)

    @staticmethod
    def _plugin_root(process: PluginProcess) -> Path:
        return process.release.path.parent.parent

    def _runtime_log_path(self, process: PluginProcess) -> Path:
        if self.log_session is not None:
            return self.log_session.feature_paths(process.plugin_id)[0]
        return feature_runtime_log_path(self._plugin_root(process))

    def _feature_logger(self, process: PluginProcess) -> logging.Logger:
        if self.log_session is not None:
            return configure_feature_session_logger(
                f"telepiplex.feature.{process.plugin_id}",
                plugin_id=process.plugin_id,
                session=self.log_session,
                level=self.log_level,
                propagate=True,
            )
        return configure_named_file_logger(
            f"telepiplex.feature.{process.plugin_id}",
            log_path=self._runtime_log_path(process),
            level=self.log_level,
            propagate=True,
        )

    def _log_feature_event(
        self,
        process: PluginProcess,
        event: str,
        *,
        level: int = logging.INFO,
        **fields,
    ):
        logger = self._feature_logger(process)
        items = [
            f"plugin_id={sanitize_log_text(process.plugin_id)}",
            f"event={sanitize_log_text(event)}",
        ]
        for key, value in fields.items():
            items.append(f"{key}={sanitize_log_text(value)}")
        logger.log(level, " ".join(items))

    async def close_all(self):
        for process in list(self._instances.values()):
            try:
                await self.stop(process)
            except SupervisorError:
                await self._terminate_child(process)
        self._active.clear()
        self._instances.clear()

    @staticmethod
    def _safe_error(exc: Exception) -> str:
        if isinstance(exc, (SupervisorError, ContractError)):
            return f"{exc.code}: {exc}"
        return type(exc).__name__
