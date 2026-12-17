from __future__ import annotations

import asyncio
import os
import re
import shutil
import sys
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from app.runtime.config_defaults import PLUGIN_DEFAULTS
from app.runtime.capability_router import CapabilityRouter, RoutingError
from app.runtime.central_config import CentralConfigError
from app.runtime.event_journal import EventJournal
from app.runtime.plugin_artifact import ArtifactError, verify_tpx
from app.runtime.plugin_catalog import CatalogError, ResolvedArtifact
from app.runtime.plugin_contract import HOST_API_VERSION
from app.runtime.plugin_store import ActiveRelease, PluginStore, StagedRelease, StoreError
from app.runtime.plugin_supervisor import (
    PluginProcess,
    PluginSupervisor,
    RoutedPluginClient,
    SupervisorError,
)


class PluginOperationError(RuntimeError):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.details = dict(details or {})


@dataclass(frozen=True)
class PluginOperationResult:
    state: str
    plugin_id: str
    version: str
    message: str
    details: dict = field(default_factory=dict)


@dataclass(frozen=True)
class CatalogSnapshot:
    installed: dict[str, str]
    data: dict | None
    refresh_error: CatalogError | None
    plugin_ids: tuple[str, ...]


class PluginManager:
    def __init__(
        self,
        *,
        store: PluginStore,
        supervisor: PluginSupervisor,
        router: CapabilityRouter,
        journal: EventJournal,
        interaction_coordinator=None,
        venv_installer=None,
        artifact_resolver=None,
        broker=None,
        host_api_version: str = HOST_API_VERSION,
        install_timeout: float = PLUGIN_DEFAULTS["install_timeout"],
        drain_timeout: float = PLUGIN_DEFAULTS["drain_timeout"],
        stabilize_seconds: float = PLUGIN_DEFAULTS["stabilize_seconds"],
    ):
        self.store = store
        self.supervisor = supervisor
        self.router = router
        self.journal = journal
        self.interaction_coordinator = interaction_coordinator
        self.broker = broker
        self.host_api_version = str(host_api_version)
        self.install_timeout = float(install_timeout)
        self.drain_timeout = float(drain_timeout)
        self.stabilize_seconds = max(0, float(stabilize_seconds))
        self._venv_installer = venv_installer or self._install_private_venv
        self._artifact_resolver = artifact_resolver
        self._lifecycle_lock = asyncio.Lock()
        # Last config known to back the running process. This intentionally
        # differs from config.yaml while an operator is testing a manual edit.
        self._active_configs: dict[str, dict] = {}
        self._migration_status = {'blockers': [], 'notices': []}
        self._raw_search_timeouts = None
        self.central_config_enabled = getattr(store, "central_config", None) is not None
        if self.central_config_enabled and broker is not None:
            broker.config_reader = self._read_live_config
            broker.config_writer = self._write_live_config

    def _semantic_plan(self):
        from app.runtime.config_semantics_migration import MigrationContext, load_builtin_contracts
        active = {item.plugin_id: self.store.active(item.plugin_id) for item in self.store.list_installed() if item.active}
        context = MigrationContext(builtin=load_builtin_contracts(), installed={
            key: (self.store.config_defaults(release), self.store.config_schema(release)) for key, release in active.items()
        }, caption_cwd=str(active['caption'].path) if 'caption' in active else None,
            caption_home=os.environ.get('HOME') if 'caption' in active else None)
        return self.store.central_config.preflight(context)

    def migration_status(self):
        return deepcopy(self._migration_status)

    def preview_semantic_migration(self):
        plan=self._semantic_plan()
        return {'source_version':plan.source_version,'target_version':plan.target_version,
                'blockers':list(plan.blockers),'notices':list(plan.notices)}

    def _note_plan(self, plan):
        self._migration_status = {'source_version': plan.source_version, 'target_version': 3,
                                  'notices': list(plan.notices), 'blockers': list(plan.blockers)}

    def bootstrap_semantics(self):
        central = self.store.central_config
        central.read()  # Invalid YAML remains a fatal bootstrap error.
        try:
            central.migrate_legacy(self.store.root)
            plan = self._semantic_plan()
            self._note_plan(plan)
            if not plan.blockers and plan.changed_paths:
                central.commit_semantics(plan)
            self._raw_search_timeouts = self._timeout_fields(central.read())
        except (CentralConfigError, StoreError) as exc:
            self._migration_status['blockers'] = exc.details.get('config_error_paths') or [exc.code]

    async def retry_semantic_migration(self):
        async with self._lifecycle_lock:
            central = self.store.central_config
            self._check_raw_timeouts(central.read())
            central.migrate_legacy(self.store.root)
            plan = self._semantic_plan()
            self._note_plan(plan)
            if not plan.blockers and plan.changed_paths:
                await self._central_transaction(plan)
            return self.migration_status()

    @staticmethod
    def _timeout_fields(document):
        from app.runtime.config_projection import ADAPTERS
        metadata = document.get('features', {}).get('search', {}).get('metadata', {})
        return {k: section['timeout'] for k in ADAPTERS if isinstance(metadata, dict)
                and isinstance(section := metadata.get(k), dict) and 'timeout' in section}

    def _check_raw_timeouts(self, document):
        if self._raw_search_timeouts is None or document.get('config_version') != 2:
            return
        from app.runtime.config_projection import timeout_bounds
        low, high = timeout_bounds(False)
        for key, value in self._timeout_fields(document).items():
            if value != self._raw_search_timeouts.get(key) and (type(value) not in (int, float) or not low <= value <= high):
                raise PluginOperationError('invalid_config', 'New timeout requires upgraded Search and v3 configuration',
                                           {'config_error_paths': [f'features.search.metadata.{key}.timeout']})

    def _check_central_release(self, release):
        if (self.central_config_enabled and release.plugin_id == "download"
                and getattr(release.manifest, "config_write_mode", "") != "host_rpc_v1"):
            raise PluginOperationError("config_upgrade_required",
                "Upgrade Download to a release supporting Host configuration writes")

    def _candidate_document(self, change=None):
        """Rebase owned fields on the latest YAML, including migration deletions."""
        document = self.store.central_config.read()
        if change is None:
            return document
        missing = object()
        for path in change.changed_paths:
            value = change.after
            for part in path:
                value = value.get(part, missing) if isinstance(value, dict) else missing
            parent = document
            for part in path[:-1]:
                if not isinstance(parent.get(part), dict):
                    parent[part] = {}
                parent = parent[part]
            if value is missing:
                parent.pop(path[-1], None)
            else:
                parent[path[-1]] = deepcopy(value)
        return document

    def _check_launch_config(self, release, launched, *, document=None):
        if release.plugin_id == 'search':
            self._check_raw_timeouts(document if document is not None else self.store.central_config.read())
        effective = self.store.project_config(release, document=document)
        if effective != launched:
            raise PluginOperationError("config_conflict",
                "Configuration changed while Feature was starting; retry the operation")

    async def _start_candidate(self, release, config=None):
        self._check_central_release(release)
        if self.central_config_enabled:
            if config is None:
                config = self.store.read_config(release)
            return await self.supervisor.start(release, shadow=True, config=config)
        return await self.supervisor.start(release, shadow=True)

    def _read_live_config(self, identity):
        if not identity.active:
            instances = getattr(self.supervisor, "_instances", {})
            process = instances.get(getattr(identity, "instance_id", ""))
            if process is None or process.config is None:
                raise PluginOperationError("config_unavailable", "Feature configuration snapshot is unavailable")
            return deepcopy(process.config)
        release = self.store.active(identity.plugin_id)
        if release is None:
            raise PluginOperationError("not_installed", "Feature is not installed")
        return self.store.read_config(release)

    def _write_live_config(self, identity, patch, expected):
        # Deliberately synchronous: no lifecycle lock and no await between the
        # authenticated authority check, compare, durable write, and cache update.
        allowed = {"auth_mode", "access_token", "refresh_token", "save_directories",
                   "minimum_video_size_mib"}
        if (not identity.active or identity.plugin_id != "download"
                or not isinstance(patch, dict) or not set(patch).issubset(allowed)
                or not isinstance(expected, dict) or set(expected) != set(patch)):
            raise PluginOperationError("config_write_forbidden", "Configuration write is not authorized")
        release = self.store.active("download")
        if release is None:
            raise PluginOperationError("not_installed", "Feature is not installed")
        self._check_central_release(release)
        central = self.store.central_config
        change = self.store.prepare_config_change("download", patch, baseline=expected)
        current = self.store.project_config(release, document=change.before)
        if any(current.get(key) != value for key, value in expected.items()):
            raise PluginOperationError("config_conflict", "Configuration changed; read it again")
        candidate = self.store.project_config(release, document=change.after)
        self.store.validate_config(release, candidate)
        document = central.commit(change)
        latest = self.store.project_config(release, document=document)
        process = self.supervisor.process("download")
        # Only the patch is known to be live. An unrelated operator edit on
        # disk must still be picked up by the next coordinated reload.
        active = deepcopy(process.config) if process and process.config is not None else deepcopy(latest)
        for key in patch:
            if key in latest:
                active[key] = deepcopy(latest[key])
            else:
                active.pop(key, None)
        self._active_configs["download"] = active
        if process is not None:
            # Automatic process restart rewrites its isolated snapshot from this
            # value; never revive credentials from the original startup snapshot.
            process.config = deepcopy(active)
        return latest

    async def configure_patch(self, plugin_id, patch, *, should_cancel=None, source_process=None):
        if not self.central_config_enabled:
            def merge(base, delta):
                for key, value in delta.items():
                    if isinstance(value, dict) and isinstance(base.get(key), dict):
                        merge(base[key], value)
                    else:
                        base[key] = deepcopy(value)
                return base
            return await self.configure(plugin_id, merge(self.config(plugin_id)["config"], patch),
                                        should_cancel=should_cancel)
        async with self._lifecycle_lock:
            release = self.store.active(str(plugin_id))
            if release is None:
                raise PluginOperationError("not_installed", "Feature is not installed")
            try:
                process = self.supervisor.process(str(plugin_id))
                if source_process is not None and process is not source_process:
                    raise PluginOperationError('config_conflict', 'Configuration editor instance is no longer active')
                change = self.store.prepare_config_change(str(plugin_id), patch, baseline=getattr(process, 'config', None))
                switched = await self._central_transaction(change, should_cancel=should_cancel)
            except Exception as exc:
                raise self._operation_error(exc, "config_reload_failed") from None
            return PluginOperationResult("active" if plugin_id in switched else "configured",
                plugin_id, release.version, "Feature configuration saved",
                {"restarted": plugin_id in switched, "affected_plugins": switched})

    def _check_expected_shared(self, expected, *, document=None):
        if not isinstance(expected, dict):
            raise PluginOperationError("invalid_config", "Expected shared configuration must be a mapping")
        current = self.store.central_config.read() if document is None else document
        from app.runtime.config_projection import shared_view
        logical = shared_view(current, include_categories='category_folder' in expected)
        missing = object()
        conflicts = []
        def compare(draft, actual, path=("shared",)):
            for key, value in draft.items():
                if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", key):
                    raise PluginOperationError("invalid_config", "Invalid expected configuration field")
                field_path = (*path, key)
                latest = actual.get(key, missing) if isinstance(actual, dict) else missing
                if isinstance(value, dict) and value:
                    compare(value, latest, field_path)
                elif latest != value:
                    conflicts.append(".".join(field_path))
        compare(expected, logical)
        if conflicts:
            raise PluginOperationError("config_conflict", "Shared configuration changed while the draft was open",
                                       {"config_error_paths": conflicts})

    async def configure_shared(self, patch, *, should_cancel=None, expected=None):
        async with self._lifecycle_lock:
            try:
                if expected is not None:
                    self._check_expected_shared(expected)
                change = self.store.central_config.prepare_document_patch({"shared": patch})
                if expected is not None:
                    # Tie the draft comparison to the same read used by CAS,
                    # including manual file edits between the two reads.
                    self._check_expected_shared(expected, document=change.before)
                switched = await self._central_transaction(change, should_cancel=should_cancel)
            except Exception as exc:
                raise self._operation_error(exc, "config_reload_failed") from None
            return PluginOperationResult("configured", "shared", "", "Shared configuration saved",
                                         {"affected_plugins": switched})

    async def save_setting(self, draft, value=None, *, reset=False):
        from app.runtime.config_settings import RECOVERY
        save = self.save_repairs if draft.target in RECOVERY else self.save_settings
        return await save([(draft, value, reset)])

    async def save_search_parameters(self, entries):
        return await self.save_settings(entries, search_parameters=True)

    async def save_settings(self, entries, *, search_parameters=False):
        from app.runtime.config_settings import prepare_settings
        entries = tuple(entries)
        async with self._lifecycle_lock:
            change = prepare_settings(self, entries, search_parameters=search_parameters)
            changed = bool(change.changed_paths)
            switched = await self._central_transaction(change) if changed else []
        return PluginOperationResult("configured", "search" if search_parameters else "host", "",
                                     "Configuration saved" if changed else "Configuration unchanged",
                                     {"affected_plugins": switched, "changed": changed,
                                      "restart_host": changed and entries[0][0].target == "runtime"})

    async def save_repairs(self, entries):
        from app.runtime.config_settings import prepare_repair
        async with self._lifecycle_lock:
            change = prepare_repair(self, entries)
            switched = await self._central_transaction(change)
        return PluginOperationResult('configured','host','','Repairs saved',{'affected_plugins':switched})

    async def save_directory(self, draft, value=None, *, reset=False):
        from app.runtime.directory_settings import prepare_directory
        from app.runtime.config_settings import contract_for
        from app.runtime.config_projection import ProjectionContract, project_feature_config
        from app.runtime.plugin_store import _validate
        async with self._lifecycle_lock:
            change = prepare_directory(self.store.central_config.read(), draft, value,reset=reset)
            for plugin_id in change.affected_plugins:
                # The coordinated transaction validates installed releases. An
                # absent consumer must be able to load its first snapshot too.
                if self.store.active(plugin_id) is None:
                    defaults, schema = contract_for(self, plugin_id)
                    snapshot = project_feature_config(plugin_id, defaults, document=change.after,
                                                      contract=ProjectionContract(schema))
                    _validate(schema, snapshot, flat_search=plugin_id == 'search' and change.after.get('config_version') == 3)
            switched = await self._central_transaction(change)
        return PluginOperationResult('configured','shared','','Directory settings saved',{'affected_plugins':switched})

    async def reload_all_configs(self):
        async with self._lifecycle_lock:
            try:
                return await self._central_transaction(None)
            except Exception as exc:
                raise self._operation_error(exc, "config_reload_failed") from None

    def _recovery_reload_peers(self, document):
        from app.runtime.config_projection import shared_snapshot_changed
        peers = set()
        for item in self.store.list_installed():
            if not item.active:
                continue
            process = self.supervisor.process(item.plugin_id)
            if process is None:
                continue
            release = self.store.active(item.plugin_id)
            if shared_snapshot_changed(item.plugin_id, document, process.config, self.store.config_defaults(release)):
                peers.add(item.plugin_id)
        return peers

    def _has_live_route(self, release, process):
        if (process is None or process.state != "healthy" or process.client is None
                or process.shadow or getattr(process, "desired_stop", False)
                or process.release.manifest != release.manifest
                or self.supervisor.process(release.plugin_id) is not process):
            return False
        route = self.router.plugin_route(release.plugin_id)
        return (route is not None and route.manifest == release.manifest
                and (route.client is process.client
                     or isinstance(route.client, RoutedPluginClient) and route.client.process is process))

    async def _central_transaction(self, change, *, should_cancel=None, only=None):
        central = self.store.central_config
        document = change.after if change is not None else central.read()
        affected = set(change.affected_plugins) if change is not None else only
        if only is not None:
            affected = set(only) | self._recovery_reload_peers(document)
        releases = {item.plugin_id: self.store.active(item.plugin_id)
                    for item in self.store.list_installed()
                    if item.active and (affected is None or item.plugin_id in affected)}
        releases = {key: value for key, value in releases.items() if value is not None}
        configs = {}
        if 'search' in releases:
            self._check_raw_timeouts(document)
        for key, release in releases.items():
            configs[key] = self.store.validate_config(release,
                self.store.project_config(release, document=document))
            if release.enabled:
                self._check_central_release(release)
        def check_cancel():
            if should_cancel is not None and should_cancel():
                raise PluginOperationError("config_cancelled", "Feature configuration change was cancelled")
        old = {key: self.supervisor.process(key) for key in releases}
        reused = set()
        candidates = {}
        drained = []
        switched = []
        committed = False
        old_configs = {}
        try:
            check_cancel()
            for key, release in releases.items():
                if not release.enabled:
                    continue
                if (self._has_live_route(release, old[key])
                        and old[key].config == configs[key]
                        and (await self.supervisor.health(old[key])).state == "healthy"):
                    reused.add(key)
                    continue
                if old[key] is not None:
                    drained.append(key)
                    health = await self.supervisor.drain(old[key], timeout=self.drain_timeout)
                    if health.active_tasks:
                        raise PluginOperationError("drain_timeout", "Feature still has active work")
            # Draining may complete a token refresh. Rebase snapshots on the
            # latest unrelated fields, retaining the original commit comparison.
            document = self._candidate_document(change)
            for key, release in releases.items():
                configs[key] = self.store.validate_config(release,
                    self.store.project_config(release, document=document))
            for key, release in releases.items():
                if not release.enabled or key in reused:
                    continue
                check_cancel()
                candidates[key] = await self._start_candidate(release, configs[key])
                check_cancel()
            # Launch and drain in order. Health probes are read-only and all
            # routes stay on the previous generation until every probe settles.
            checks = await asyncio.gather(
                *(self._verify_stable(process) for process in candidates.values()),
                return_exceptions=True,
            )
            for check in checks:
                if isinstance(check, BaseException):
                    raise check
            check_cancel()
            # Validate route replacements before writing any authoritative field.
            for key, process in candidates.items():
                self.router.prepare_activation(key, releases[key].manifest, self._route_client(process))
            check_cancel()
            document = self._candidate_document(change)
            if only is not None and self._recovery_reload_peers(document) - releases.keys():
                raise PluginOperationError('config_conflict', 'Additional shared configuration changed during reload')
            for key, release in releases.items():
                if key in candidates:
                    self._check_launch_config(release, configs[key], document=document)
                elif key in reused:
                    # A live token write may have advanced the active snapshot
                    # during startup. Reject any other drift before switching.
                    if not self._has_live_route(release, old[key]):
                        raise PluginOperationError("config_conflict", "Feature runtime changed during reload")
                    self._check_launch_config(release, old[key].config, document=document)
                else:
                    self.store.validate_config(release, self.store.project_config(release, document=document))
            if change is not None:
                document = central.commit(change)
                committed = True
            # No await: consumers and routing switch as one event-loop transaction.
            for key, process in candidates.items():
                old_configs[key] = deepcopy(self._active_configs.get(key))
                self.router.activate(key, releases[key].manifest, self._route_client(process))
                switched.append(key)
                self.supervisor.promote(process)
                self.journal.set_subscriptions(key, releases[key].manifest.subscribes)
                self._active_configs[key] = self.store.project_config(releases[key], document=document)
                process.config = deepcopy(self._active_configs[key])
        except BaseException as exc:
            recovery_errors = []
            for key, value in old_configs.items():
                if value is None:
                    self._active_configs.pop(key, None)
                else:
                    self._active_configs[key] = value
            if committed:
                try:
                    central.rollback(change)
                except Exception:
                    recovery_errors.append("config")
            for key in reversed(switched):
                try:
                    if old[key] is not None:
                        self.router.activate(key, releases[key].manifest, self._route_client(old[key]))
                        # Drained processes must resume before Supervisor permits
                        # them to regain active instance authority.
                        await self.supervisor.resume(old[key])
                        self.supervisor.promote(old[key])
                    else:
                        self.router.deactivate(key)
                except Exception:
                    recovery_errors.append(f"route:{key}")
            for process in candidates.values():
                await self._safe_stop(process)
            for key in drained:
                try:
                    await self.supervisor.resume(old[key])
                except Exception:
                    recovery_errors.append(f"process:{key}")
            if recovery_errors:
                raise PluginOperationError("config_rollback_failed",
                    "Feature configuration rollback was incomplete",
                    {"failed_steps": recovery_errors,
                     "original_code": getattr(exc, "code", "config_reload_failed")}) from None
            raise
        for key in candidates:
            if old[key] is not None:
                await self._safe_stop(old[key])
        if 'search' in releases:
            self._raw_search_timeouts = self._timeout_fields(document)
        return sorted(candidates)

    async def install(self, reference: str | Path, expected_sha256: str = "") -> PluginOperationResult:
        async with self._lifecycle_lock:
            artifact_path, pinned_sha256 = await self._resolve_artifact(reference)
            verified = await asyncio.to_thread(
                self._verify, artifact_path, expected_sha256 or pinned_sha256
            )
            if self.store.active(verified.manifest.plugin_id) is not None:
                raise PluginOperationError(
                    "already_installed",
                    f"Feature is already installed: {verified.manifest.plugin_id}",
                )
            release = await self._prepare_release(verified)
            active, _, _ = await self._activate_release(release, None, None)
            return self._result("active", active, "Feature installed and active")

    async def update(self, reference: str | Path, expected_sha256: str = "") -> PluginOperationResult:
        async with self._lifecycle_lock:
            artifact_path, pinned_sha256 = await self._resolve_artifact(reference)
            verified = await asyncio.to_thread(
                self._verify, artifact_path, expected_sha256 or pinned_sha256
            )
            old_release = self.store.active(verified.manifest.plugin_id)
            if old_release is None:
                raise PluginOperationError("not_installed", "Feature is not installed")
            if old_release.version == verified.manifest.version:
                raise PluginOperationError("same_version", "Feature version is already active")
            release = await self._prepare_release(
                verified,
                refresh_example=False,
            )
            old_process = self.supervisor.process(old_release.plugin_id)
            active, added_keys, removed_keys = await self._activate_release(
                release,
                old_release,
                old_process,
                migrate_config=True,
            )
            return self._result(
                "active",
                active,
                "Feature updated",
                extra_details={
                    "config_added_keys": added_keys,
                    "config_removed_keys": removed_keys,
                },
            )

    async def rollback(self, plugin_id: str) -> PluginOperationResult:
        async with self._lifecycle_lock:
            current = self.store.active(plugin_id)
            if current is None or not current.previous_version:
                raise PluginOperationError("rollback_unavailable", "No rollback release is recorded")
            target = self.store.release(plugin_id, current.previous_version)
            if target is None:
                raise PluginOperationError("rollback_unavailable", "Rollback release is missing")
            self._check_central_release(target)
            try:
                rollback_config = self.store.read_config(target) if self.central_config_enabled else await asyncio.to_thread(
                    self.store.read_rollback_config, current)
                if rollback_config is None:
                    current_config = await asyncio.to_thread(
                        self.store.read_config,
                        current,
                    )
                    rollback_config = await asyncio.to_thread(
                        self.store.validate_config,
                        target,
                        current_config,
                    )
            except (StoreError, CentralConfigError) as exc:
                raise PluginOperationError(
                    "config_migration_required",
                    exc.message if exc.code == 'config_migration_required' else "Rollback config must be migrated manually",
                    getattr(exc, "details", None),
                ) from None
            old_process = self.supervisor.process(plugin_id)
            active, _, _ = await self._activate_release(
                target,
                current,
                old_process,
                replacement_config=rollback_config,
            )
            return self._result("active", active, "Feature rolled back")

    async def disable(self, plugin_id: str) -> PluginOperationResult:
        async with self._lifecycle_lock:
            release = self.store.active(plugin_id)
            if release is None:
                raise PluginOperationError("not_installed", "Feature is not installed")
            process = self.supervisor.process(plugin_id)
            if process is not None:
                drained = await self.supervisor.drain(process, timeout=self.drain_timeout)
                if drained.active_tasks:
                    await self.supervisor.resume(process)
                    raise PluginOperationError(
                        "drain_timeout",
                        "Feature still has active work; disable was cancelled",
                        {"active_task_ids": list(drained.interrupted_task_ids)},
                    )
            self.router.deactivate(plugin_id)
            self.journal.set_subscriptions(plugin_id, [])
            disabled = self.store.set_enabled(plugin_id, False)
            if process is not None:
                await self.supervisor.stop(process)
            return self._result("disabled", disabled, "Feature disabled")

    async def enable(self, plugin_id: str) -> PluginOperationResult:
        async with self._lifecycle_lock:
            return await self._enable_locked(plugin_id)

    async def _enable_locked(self, plugin_id):
        release = self.store.active(plugin_id)
        if release is None:
            raise PluginOperationError("not_installed", "Feature is not installed")
        if release.enabled and self.supervisor.process(plugin_id) is not None:
            return self._result("active", release, "Feature is already active")
        process = None
        try:
            launch_config = self.store.read_config(release) if self.central_config_enabled else None
            process = await self._start_candidate(release, launch_config)
            if self.central_config_enabled:
                await self._verify_stable(process)
            prepared = self.router.prepare_activation(
                plugin_id,
                release.manifest,
                self._route_client(process),
            )
            if self.central_config_enabled:
                self._check_launch_config(release, launch_config)
            enabled = self.store.set_active(
                release,
                previous_version=release.previous_version,
                enabled=True,
            )
            self.router.commit(prepared)
            self.supervisor.promote(process)
            if not self.central_config_enabled:
                await self._verify_stable(process)
            self.journal.set_subscriptions(plugin_id, release.manifest.subscribes)
            self.assert_active_consistency(enabled)
            await asyncio.to_thread(
                self.store.write_config_example,
                enabled,
            )
            self._remember_active_config(enabled)
            return self._result("active", enabled, "Feature enabled")
        except asyncio.CancelledError:
            if process is not None:
                if self.supervisor.process(plugin_id) is process:
                    self.router.deactivate(plugin_id)
                    self.journal.set_subscriptions(plugin_id, [])
                await self._safe_stop(process)
            raise
        except Exception as exc:
            self.router.deactivate(plugin_id)
            self.store.set_enabled(plugin_id, False)
            if process is not None:
                await self._safe_stop(process)
            raise self._operation_error(exc, "enable_failed") from None

    async def remove(self, plugin_id: str) -> PluginOperationResult:
        async with self._lifecycle_lock:
            release = self.store.active(plugin_id)
            if release is None:
                raise PluginOperationError("not_installed", "Feature is not installed")
            dependents = self.router.dependents(plugin_id)
            if dependents:
                raise PluginOperationError(
                    "required_by_plugin",
                    f"Feature is required by: {', '.join(dependents)}",
                    {"dependents": list(dependents)},
                )
            process = self.supervisor.process(plugin_id)
            if process is not None:
                drained = await self.supervisor.drain(process, timeout=self.drain_timeout)
                if drained.active_tasks:
                    await self.supervisor.resume(process)
                    raise PluginOperationError(
                        "drain_timeout",
                        "Feature still has active work; removal was cancelled",
                        {"active_task_ids": list(drained.interrupted_task_ids)},
                    )
            self.router.deactivate(plugin_id)
            self.journal.set_subscriptions(plugin_id, [])
            if process is not None:
                await self.supervisor.stop(process)
            await asyncio.to_thread(self.store.remove_plugin, plugin_id)
            self._active_configs.pop(plugin_id, None)
            return PluginOperationResult(
                state="removed",
                plugin_id=plugin_id,
                version=release.version,
                message="Feature removed",
            )

    async def restore_active(self) -> list[PluginOperationResult]:
        async with self._lifecycle_lock:
            return await self._restore_locked()

    async def _restore_locked(self):
        async def restore_one(release):
            try:
                return await self._enable_locked(release.plugin_id)
            except PluginOperationError as exc:
                self.store.set_enabled(release.plugin_id, True)
                return PluginOperationResult(
                    state="quarantined", plugin_id=release.plugin_id,
                    version=release.version, message=str(exc), details={"code": exc.code},
                )

        results = []
        pending = {
            item.plugin_id: self.store.active(item.plugin_id)
            for item in self.store.list_installed()
            if item.active
        }
        pending = {
            plugin_id: release
            for plugin_id, release in pending.items()
            if release is not None and release.enabled
        }
        while pending:
            available = set(self.router.snapshot.capabilities)
            ready = [
                plugin_id for plugin_id, release in pending.items()
                if set(release.manifest.requires).issubset(available)
            ]
            if not ready:
                for plugin_id, release in sorted(pending.items()):
                    missing = sorted(set(release.manifest.requires) - available)
                    results.append(PluginOperationResult(
                        state="quarantined", plugin_id=plugin_id,
                        version=release.version,
                        message=f"missing required capabilities: {', '.join(missing)}",
                        details={"code": "missing_capability", "missing": missing},
                    ))
                break
            # Each wave sees only providers from preceding waves. In central
            # mode every await for stabilization precedes route preparation.
            # The prepare/commit/promotion sequence itself contains no await.
            ready.sort()
            width = 2 if self.central_config_enabled else 1
            for offset in range(0, len(ready), width):
                batch = ready[offset:offset + width]
                async with asyncio.TaskGroup() as group:
                    tasks = [group.create_task(restore_one(pending.pop(key))) for key in batch]
                results.extend(task.result() for task in tasks)
        return results

    async def start(self) -> list[PluginOperationResult]:
        if self.broker is not None:
            await self.broker.start()
        return await self.restore_active()

    async def catalog_snapshot(self) -> CatalogSnapshot:
        """Share one refresh and installed-version view within a discovery request."""
        resolver = self._artifact_resolver
        refresh_data = getattr(resolver, "refresh_data", None)
        refresh = getattr(resolver, "refresh", None)
        data = None
        error = None
        try:
            if callable(refresh_data):
                data = await refresh_data()
            elif callable(refresh):
                await refresh()
        except CatalogError as exc:
            # Only installation discovery may fall back to a validated cache.
            error = exc
        inventory = self.store.list_installed()
        installed = {item.plugin_id: item.version for item in inventory if item.active}
        return CatalogSnapshot(installed, data, error, tuple(sorted({item.plugin_id for item in inventory})))

    def overview_statuses(self, snapshot):
        rows = []
        for key in snapshot.plugin_ids:
            version = snapshot.installed.get(key)
            if version is None:
                rows.append({"plugin_id": key, "state": "absent"})
                continue
            process = self.supervisor.process(key)
            if process is not None:
                state = process.state
            else:
                release = self.store.active(key)
                state = self.router.plugin_status(key)["state"] if release and release.enabled else "disabled"
            rows.append({"plugin_id": key, "version": version, "state": state})
        return rows

    async def available_updates(self, *, snapshot: CatalogSnapshot | None = None):
        discover = getattr(self._artifact_resolver, "available_updates", None)
        if not callable(discover):
            return []
        snapshot = snapshot or await self.catalog_snapshot()
        if snapshot.refresh_error is not None:
            raise snapshot.refresh_error
        if not snapshot.installed:
            return []
        kwargs = {"catalog_data": snapshot.data} if snapshot.data is not None else {}
        return await discover(snapshot.installed, self.host_api_version, **kwargs)

    async def available_plugins(self, *, snapshot: CatalogSnapshot | None = None):
        discover = getattr(self._artifact_resolver, "available_plugins", None)
        if not callable(discover):
            return []
        snapshot = snapshot or await self.catalog_snapshot()
        kwargs = {"catalog_data": snapshot.data} if snapshot.data is not None else {}
        available_capabilities = set(self.router.snapshot.capabilities)
        return await discover(
            set(snapshot.installed),
            self.host_api_version,
            available_capabilities=available_capabilities,
            **kwargs,
        )

    def status(self, plugin_id: str) -> dict:
        release = self.store.active(plugin_id)
        if release is None:
            return {"plugin_id": plugin_id, "state": "absent"}
        process = self.supervisor.process(plugin_id)
        route_status = self.router.plugin_status(plugin_id)
        pending, dead = self.journal.delivery_counts(plugin_id)
        return {
            "plugin_id": plugin_id,
            "version": release.version,
            "previous_version": release.previous_version,
            "enabled": release.enabled,
            "state": process.state if process is not None else (
                route_status["state"] if release.enabled else "disabled"
            ),
            "source_commit": release.manifest.source.commit,
            "provides": [item.name for item in release.manifest.provides],
            "requires": list(release.manifest.requires),
            "missing_capabilities": route_status.get("missing_capabilities", []),
            "pending_events": pending,
            "dead_letter_events": dead,
        }

    def doctor(self) -> list[dict]:
        return [self.status(plugin_id) for plugin_id in sorted({
            item.plugin_id for item in self.store.list_installed()
        })]

    def config(self, plugin_id: str) -> dict:
        release = self.store.active(str(plugin_id))
        if release is None:
            raise PluginOperationError("not_installed", "Feature is not installed")
        try:
            return {
                "plugin_id": release.plugin_id,
                "version": release.version,
                "schema": self.store.config_schema(release),
                "config": self.store.read_config(release),
            }
        except (StoreError, CentralConfigError) as exc:
            raise self._operation_error(exc, "invalid_config") from None

    def config_state(self, plugin_id: str) -> dict:
        plugin_id = str(plugin_id)
        release = self.store.active(plugin_id)
        if release is None:
            return {
                "plugin_id": plugin_id,
                "state": "not_installed",
                "configurable": False,
                "command": "",
                "error_code": "not_installed",
            }
        try:
            schema = self.store.config_schema(release)
        except (StoreError, CentralConfigError):
            return {
                "plugin_id": plugin_id,
                "version": release.version,
                "state": "invalid_schema",
                "configurable": False,
                "command": "",
                "error_code": "invalid_schema",
            }
        command = str(schema.get("x-telepiplex-config-command") or "").strip()
        try:
            self.store.read_config(release)
        except (StoreError, CentralConfigError):
            return {
                "plugin_id": plugin_id,
                "version": release.version,
                "state": "invalid_config",
                "configurable": False,
                "command": command,
                "error_code": "invalid_config",
            }
        route = self.router.plugin_route(plugin_id)
        if route is None:
            status = self.router.plugin_status(plugin_id)
            return {
                "plugin_id": plugin_id,
                "version": release.version,
                "state": "route_unavailable",
                "configurable": False,
                "command": command,
                "error_code": (
                    "missing_capability"
                    if status.get("missing_capabilities")
                    else "route_unavailable"
                ),
                "missing_capabilities": list(
                    status.get("missing_capabilities") or []
                ),
            }
        declared = {
            str(getattr(item, "name", ""))
            for item in getattr(route.manifest, "commands", ())
        }
        if command and (
            not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", command)
            or (command not in declared and command != "config")
        ):
            return {
                "plugin_id": plugin_id,
                "version": release.version,
                "state": "invalid_declaration",
                "configurable": False,
                "command": command,
                "error_code": "invalid_config_command",
            }
        return {
            "plugin_id": plugin_id,
            "version": release.version,
            "state": "configurable" if command else "not_configurable",
            "configurable": bool(command),
            "command": command,
            "error_code": "" if command else "not_configurable",
        }

    def assert_active_consistency(self, release: ActiveRelease):
        active = self.store.active(release.plugin_id)
        process = self.supervisor.process(release.plugin_id)
        route = self.router.plugin_route(release.plugin_id)
        expected = (
            release.version,
            release.manifest.source.commit,
        )
        actual_active = (
            getattr(active, "version", ""),
            getattr(getattr(active, "manifest", None), "source", None).commit
            if active is not None else "",
        )
        actual_process = (
            getattr(getattr(process, "release", None), "version", ""),
            getattr(
                getattr(getattr(process, "release", None), "manifest", None),
                "source",
                None,
            ).commit if process is not None else "",
        )
        actual_route = (
            getattr(getattr(route, "manifest", None), "version", ""),
            getattr(getattr(getattr(route, "manifest", None), "source", None), "commit", ""),
        )
        route_process = getattr(getattr(route, "client", None), "process", None)
        client_version = getattr(getattr(route, "client", None), "version", "")
        route_client_matches = (
            route_process is process
            if route_process is not None
            else client_version in {"", release.version}
        )
        try:
            self.store.config_schema(release)
        except StoreError as exc:
            raise PluginOperationError(
                "activation_inconsistent",
                "active Feature schema is unreadable",
            ) from exc
        if (
            actual_active != expected
            or actual_process != expected
            or actual_route != expected
            or not route_client_matches
            or getattr(process, "state", "") != "healthy"
        ):
            raise PluginOperationError(
                "activation_inconsistent",
                "Feature store, process, route, manifest, or schema is inconsistent",
            )

    async def configure(
        self,
        plugin_id: str,
        value: dict,
        *,
        should_cancel=None,
    ) -> PluginOperationResult:
        if self.central_config_enabled:
            return await self.configure_patch(plugin_id, value, should_cancel=should_cancel)
        async with self._lifecycle_lock:
            def raise_if_cancelled():
                if should_cancel is not None and should_cancel():
                    raise PluginOperationError(
                        "config_cancelled",
                        "Feature configuration change was cancelled",
                    )

            release = self.store.active(str(plugin_id))
            if release is None:
                raise PluginOperationError("not_installed", "Feature is not installed")
            try:
                validated = self.store.validate_config(release, value)
                disk_config = self.store.read_config(release)
            except StoreError as exc:
                raise self._operation_error(exc, "invalid_config") from None

            old_process = self.supervisor.process(release.plugin_id)
            previous = deepcopy(
                self._active_configs.get(release.plugin_id, disk_config)
                if old_process is not None
                else disk_config
            )
            if old_process is None:
                try:
                    raise_if_cancelled()
                    await asyncio.to_thread(
                        self.store.write_config,
                        release,
                        validated,
                    )
                    raise_if_cancelled()
                except PluginOperationError as exc:
                    if exc.code == "config_cancelled":
                        try:
                            await asyncio.to_thread(
                                self.store.write_config,
                                release,
                                previous,
                            )
                        except Exception as restore_exc:
                            raise PluginOperationError(
                                "config_rollback_failed",
                                type(restore_exc).__name__,
                            ) from None
                    raise
                except StoreError as exc:
                    raise self._operation_error(exc, "config_write_failed") from None
                self._active_configs[release.plugin_id] = deepcopy(validated)
                return PluginOperationResult(
                    state="configured",
                    plugin_id=release.plugin_id,
                    version=release.version,
                    message="Feature configuration saved",
                    details={
                        "source_commit": release.manifest.source.commit,
                        "restarted": False,
                    },
                )

            new_process = None
            route_committed = False
            old_drained = False
            config_written = False
            try:
                raise_if_cancelled()
                drained = await self.supervisor.drain(
                    old_process,
                    timeout=self.drain_timeout,
                )
                old_drained = True
                if drained.active_tasks:
                    await self.supervisor.resume(old_process)
                    old_drained = False
                    raise PluginOperationError(
                        "drain_timeout",
                        "Feature still has active work; configuration was not changed",
                        {"active_task_ids": list(drained.interrupted_task_ids)},
                    )

                raise_if_cancelled()
                await asyncio.to_thread(
                    self.store.write_config,
                    release,
                    validated,
                )
                config_written = True
                raise_if_cancelled()
                new_process = await self.supervisor.start(release, shadow=True)
                raise_if_cancelled()
                prepared = self.router.prepare_activation(
                    release.plugin_id,
                    release.manifest,
                    self._route_client(new_process),
                )
                self.router.commit(prepared)
                route_committed = True
                raise_if_cancelled()
                self.supervisor.promote(new_process)
                await self._verify_stable(new_process)
                self.assert_active_consistency(release)
                raise_if_cancelled()
                await self.supervisor.stop(old_process)
                self._active_configs[release.plugin_id] = deepcopy(validated)
                return PluginOperationResult(
                    state="active",
                    plugin_id=release.plugin_id,
                    version=release.version,
                    message="Feature configuration saved and reloaded",
                    details={
                        "source_commit": release.manifest.source.commit,
                        "restarted": True,
                    },
                )
            except Exception as exc:
                recovery_errors = []
                if new_process is not None:
                    await self._safe_stop(new_process)
                if config_written:
                    try:
                        await asyncio.to_thread(
                            self.store.write_config,
                            release,
                            previous,
                        )
                    except Exception as restore_exc:
                        recovery_errors.append(type(restore_exc).__name__)
                if route_committed:
                    try:
                        self.router.activate(
                            release.plugin_id,
                            release.manifest,
                            self._route_client(old_process),
                        )
                    except Exception as route_exc:
                        recovery_errors.append(type(route_exc).__name__)
                if old_drained:
                    try:
                        await self.supervisor.resume(old_process)
                        if route_committed:
                            self.supervisor.promote(old_process)
                    except Exception as resume_exc:
                        recovery_errors.append(type(resume_exc).__name__)
                cancelled = (
                    isinstance(exc, PluginOperationError)
                    and exc.code == "config_cancelled"
                ) or (
                    should_cancel is not None and should_cancel()
                )
                if cancelled and recovery_errors:
                    raise PluginOperationError(
                        "config_rollback_failed",
                        "Feature configuration rollback could not be verified",
                        {"recovery_errors": recovery_errors},
                    ) from None
                raise self._operation_error(exc, "config_reload_failed") from None

    async def reload_config(self, plugin_id: str) -> PluginOperationResult:
        """Validate YAML and reconcile changed or unavailable active Features."""
        if self.central_config_enabled:
            release = self.store.active(plugin_id)
            if release is None:
                raise PluginOperationError("not_installed", "Feature is not installed")
            if self._migration_status['blockers']:
                async with self._lifecycle_lock:
                    switched = await self._central_transaction(None, only={plugin_id})
            else:
                switched = await self.reload_all_configs()
            return self._result("active", release, "Feature configuration reloaded",
                                extra_details={"affected_plugins": switched})
        view = self.config(plugin_id)
        return await self.configure(plugin_id, view["config"])

    async def close(self):
        await self.supervisor.close_all()
        if self.broker is not None:
            await self.broker.close()
            projection_lifecycle = getattr(
                self.broker,
                "projection_lifecycle",
                None,
            )
            if hasattr(projection_lifecycle, "drain"):
                await projection_lifecycle.drain(timeout=self.drain_timeout)
            else:
                drains = []
                for sink in (
                    getattr(self.broker, "operation_sink", None),
                    getattr(self.broker, "milestone_sink", None),
                ):
                    if hasattr(sink, "drain"):
                        drains.append(sink.drain(timeout=self.drain_timeout))
                if drains:
                    await asyncio.gather(*drains, return_exceptions=True)
        self.journal.close()
        if self.interaction_coordinator is not None:
            self.interaction_coordinator.close()

    async def _resolve_artifact(self, reference: str | Path) -> tuple[Path, str]:
        if self._artifact_resolver is None:
            return Path(reference), ""
        try:
            resolved = await self._artifact_resolver.resolve(reference)
        except CatalogError as exc:
            raise PluginOperationError(exc.code, self._sanitize(str(exc))) from None
        if not isinstance(resolved, ResolvedArtifact):
            raise PluginOperationError("resolver_failed", "Artifact resolver returned an invalid result")
        return resolved.path, resolved.expected_sha256

    def _verify(self, artifact_path: Path, expected_sha256: str):
        try:
            verified = verify_tpx(artifact_path, expected_sha256)
        except ArtifactError as exc:
            raise PluginOperationError(exc.code, self._sanitize(str(exc))) from None
        if not verified.manifest.supports_host(self.host_api_version):
            raise PluginOperationError(
                "incompatible_host",
                f"Feature requires host API {verified.manifest.host_api}; current is {self.host_api_version}",
            )
        return verified

    async def _prepare_release(
        self,
        verified,
        *,
        refresh_example: bool = True,
    ) -> ActiveRelease:
        staged = None
        try:
            # Validate against the live route table before creating a release or
            # installing its environment. Activation prepares again with the real
            # client; this placeholder is never committed or called.
            self.router.prepare_activation(verified.manifest.plugin_id,
                                           verified.manifest, object())
            reusable = await asyncio.to_thread(self.store.reusable_release, verified)
            if reusable is not None:
                return reusable
            staged = await asyncio.to_thread(self.store.stage, verified)
            await self._venv_installer(staged)
            return await asyncio.to_thread(
                self.store.commit,
                staged,
                refresh_example=refresh_example,
            )
        except Exception as exc:
            if staged is not None and staged.path.exists():
                await asyncio.to_thread(self.store.discard, staged)
            raise self._operation_error(exc, "install_failed") from None

    async def _activate_release(
        self,
        release: ActiveRelease,
        old_release: ActiveRelease | None,
        old_process: PluginProcess | None,
        *,
        migrate_config: bool = False,
        replacement_config: dict | None = None,
    ) -> tuple[ActiveRelease, list[str], list[str]]:
        if self.central_config_enabled:
            return await self._activate_central_release(release, old_release, old_process,
                migrate_config=migrate_config, replacement_config=replacement_config)
        new_process = None
        route_committed = False
        old_drained = False
        previous_config = None
        added_keys: list[str] = []
        removed_keys: list[str] = []
        try:
            if migrate_config and replacement_config is not None:
                raise PluginOperationError(
                    "invalid_activation",
                    "Only one config transition may be requested",
                )
            if migrate_config and old_release is not None:
                previous_config, _, added_keys, removed_keys = await asyncio.to_thread(
                    self.store.migrate_config,
                    release,
                )
            elif replacement_config is not None and old_release is not None:
                previous_config = await asyncio.to_thread(
                    self.store.read_config,
                    old_release,
                )
                await asyncio.to_thread(
                    self.store.write_config,
                    release,
                    replacement_config,
                )
            new_process = await self.supervisor.start(release, shadow=True)
            prepared = self.router.prepare_activation(
                release.plugin_id,
                release.manifest,
                self._route_client(new_process),
            )
            if old_process is not None:
                drained = await self.supervisor.drain(old_process, timeout=self.drain_timeout)
                old_drained = True
                if drained.active_tasks:
                    raise PluginOperationError(
                        "drain_timeout",
                        "Feature still has active work; update was cancelled",
                        {"active_task_ids": list(drained.interrupted_task_ids)},
                    )
            active = self.store.set_active(
                release,
                previous_version=old_release.version if old_release else None,
                enabled=True,
            )
            self.router.commit(prepared)
            route_committed = True
            self.supervisor.promote(new_process)
            await self._verify_stable(new_process)
            self.journal.set_subscriptions(release.plugin_id, release.manifest.subscribes)
            self.assert_active_consistency(active)
            await asyncio.to_thread(
                self.store.write_config_example,
                active,
            )
            if previous_config is not None:
                await asyncio.to_thread(
                    self.store.write_rollback_config,
                    active,
                    previous_config,
                )
            self._remember_active_config(active)
            if old_process is not None:
                await self.supervisor.stop(old_process)
            return active, added_keys, removed_keys
        except Exception as exc:
            rollback_errors: list[str] = []
            if route_committed:
                try:
                    if old_release is not None and old_process is not None:
                        self.router.activate(
                            old_release.plugin_id,
                            old_release.manifest,
                            self._route_client(old_process),
                        )
                    else:
                        self.router.deactivate(release.plugin_id)
                except Exception:
                    rollback_errors.append("route")
            if old_release is not None:
                if previous_config is not None:
                    try:
                        await asyncio.to_thread(
                            self.store.write_config,
                            old_release,
                            previous_config,
                        )
                    except Exception:
                        rollback_errors.append("config")
                try:
                    self.store.set_active(
                        old_release,
                        previous_version=old_release.previous_version,
                        enabled=old_release.enabled,
                    )
                except Exception:
                    rollback_errors.append("active-state")
                if old_process is not None:
                    try:
                        self.supervisor.promote(old_process)
                        if old_drained:
                            await self.supervisor.resume(old_process)
                    except Exception:
                        rollback_errors.append("process")
                try:
                    await asyncio.to_thread(
                        self.store.write_config_example,
                        old_release,
                    )
                except Exception:
                    rollback_errors.append("config-example")
                try:
                    self.journal.set_subscriptions(
                        old_release.plugin_id,
                        old_release.manifest.subscribes,
                    )
                except Exception:
                    rollback_errors.append("subscriptions")
                if previous_config is not None:
                    try:
                        self._remember_active_config(old_release)
                    except Exception:
                        rollback_errors.append("active-config")
            else:
                try:
                    self.store.clear_active(release.plugin_id)
                except Exception:
                    rollback_errors.append("active-state")
            if new_process is not None:
                try:
                    await self.supervisor.stop(new_process)
                except Exception:
                    rollback_errors.append("new-process")
            if rollback_errors:
                original = self._operation_error(exc, "activation_failed")
                raise PluginOperationError(
                    "activation_rollback_failed",
                    "Feature activation failed and rollback was incomplete",
                    {
                        "original_code": original.code,
                        "failed_steps": rollback_errors,
                    },
                ) from None
            raise self._operation_error(exc, "activation_failed") from None

    async def _activate_central_release(self, release, old_release, old_process, *,
                                        migrate_config=False, replacement_config=None):
        self._check_central_release(release)
        central = self.store.central_config
        new_process = None
        drained = False
        change = None
        committed = False
        switched = False
        added, removed = [], []
        try:
            if old_release is not None and release.plugin_id == 'caption':
                self.store.check_archive_switch('caption', release.version, self.store.config_defaults(release), central.read())
            if old_process is not None:
                drained = True
                health = await self.supervisor.drain(old_process, timeout=self.drain_timeout)
                if health.active_tasks:
                    raise PluginOperationError("drain_timeout", "Feature still has active work")
            # Drain can refresh credentials. Prepare only after it finishes.
            if migrate_config:
                before, config, added, removed = self.store.migrate_config(release)
                baseline = self.store.project_config(release)
                change = central.prepare_migration(release.plugin_id, baseline, config)
            else:
                config = self.store.read_config(release)
                if replacement_config is not None:
                    # Rollbacks validate the latest document rather than replaying
                    # a historical token/settings snapshot.
                    config = self.store.validate_config(release, config)
            new_process = await self._start_candidate(release, config)
            await self._verify_stable(new_process)
            prepared = self.router.prepare_activation(release.plugin_id, release.manifest,
                                                       self._route_client(new_process))
            self._check_launch_config(release, config, document=self._candidate_document(change))
            if change is not None:
                central.commit(change)
                committed = True
            active = self.store.set_active(release,
                previous_version=old_release.version if old_release else None, enabled=True)
            self.router.commit(prepared)
            switched = True
            self.supervisor.promote(new_process)
            self.journal.set_subscriptions(release.plugin_id, release.manifest.subscribes)
            self.assert_active_consistency(active)
            self._remember_active_config(active)
        except Exception as exc:
            recovery = []
            if committed:
                try:
                    central.rollback(change)
                except Exception:
                    recovery.append("config")
            try:
                if old_release is not None:
                    self.store.set_active(old_release, previous_version=old_release.previous_version,
                                          enabled=old_release.enabled)
                    if switched and old_process is not None:
                        self.router.activate(old_release.plugin_id, old_release.manifest,
                                             self._route_client(old_process))
                        if drained:
                            await self.supervisor.resume(old_process)
                        self.supervisor.promote(old_process)
                    elif drained and old_process is not None:
                        await self.supervisor.resume(old_process)
                else:
                    self.store.clear_active(release.plugin_id)
                    if switched:
                        self.router.deactivate(release.plugin_id)
            except Exception:
                recovery.append("old-release")
            if new_process is not None:
                await self._safe_stop(new_process)
            if recovery:
                raise PluginOperationError("activation_rollback_failed", "Activation rollback was incomplete",
                                           {"failed_steps": recovery}) from None
            raise self._operation_error(exc, "activation_failed") from None
        if old_process is not None:
            await self._safe_stop(old_process)
        return active, added, removed

    def _remember_active_config(self, release: ActiveRelease):
        if self.central_config_enabled and release.plugin_id == 'search':
            self._raw_search_timeouts = self._timeout_fields(self.store.central_config.read())
        if self.central_config_enabled:
            process = self.supervisor.process(release.plugin_id)
            if process is not None:
                self._active_configs[release.plugin_id] = deepcopy(process.config)
                return
        self._active_configs[release.plugin_id] = deepcopy(
            self.store.read_config(release)
        )

    async def _verify_stable(self, process: PluginProcess):
        if self.stabilize_seconds:
            await asyncio.sleep(self.stabilize_seconds)
        health = await self.supervisor.health(process)
        if health.state != "healthy":
            raise PluginOperationError(
                "stabilization_failed",
                self._sanitize(health.last_error or f"Feature health is {health.state}"),
            )

    @staticmethod
    def _route_client(process):
        return (
            RoutedPluginClient(process)
            if isinstance(process, PluginProcess)
            else process.client
        )

    async def _safe_stop(self, process):
        try:
            await self.supervisor.stop(process)
        except Exception:
            pass

    async def _install_private_venv(self, staged: StagedRelease):
        venv_path = staged.path / "venv"
        await self._run_install_command(
            [sys.executable, "-m", "venv", str(venv_path)],
            staged.path,
        )
        plugin_wheel = staged.path / "plugin.whl"
        install_wheel = staged.path / (
            f"telepiplex_{staged.plugin_id.replace('-', '_')}-{staged.version}-py3-none-any.whl"
        )
        shutil.copy2(plugin_wheel, install_wheel)
        try:
            await self._run_install_command([
                str(venv_path / "bin/pip"),
                "install",
                "--no-index",
                "--find-links",
                str(staged.path / "wheelhouse"),
                str(install_wheel),
            ], staged.path)
        finally:
            install_wheel.unlink(missing_ok=True)

    async def _run_install_command(self, argv: list[str], cwd: Path):
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=self.install_timeout
            )
        except TimeoutError:
            process.kill()
            await process.wait()
            raise PluginOperationError("install_timeout", "Feature installation timed out")
        if process.returncode != 0:
            detail = (stderr or stdout).decode("utf-8", errors="replace")[-1000:]
            raise PluginOperationError("install_failed", self._sanitize(detail))

    @staticmethod
    def _result(
        state: str,
        release: ActiveRelease,
        message: str,
        *,
        extra_details: dict | None = None,
    ) -> PluginOperationResult:
        details = {
            "source_commit": release.manifest.source.commit,
            "previous_version": release.previous_version,
        }
        details.update(extra_details or {})
        return PluginOperationResult(
            state=state,
            plugin_id=release.plugin_id,
            version=release.version,
            message=message,
            details=details,
        )

    def _operation_error(self, exc: Exception, fallback_code: str) -> PluginOperationError:
        if isinstance(exc, PluginOperationError):
            return exc
        if isinstance(exc, (ArtifactError, StoreError, RoutingError, SupervisorError, CentralConfigError)):
            return PluginOperationError(
                exc.code,
                self._sanitize(str(exc)),
                getattr(exc, "details", None),
            )
        return PluginOperationError(fallback_code, type(exc).__name__)

    @staticmethod
    def _sanitize(value: str) -> str:
        return re.sub(
            r"(?i)(token|secret|password|api[_-]?key)\s*[=:]\s*\S+",
            r"\1=***redacted***",
            str(value),
        )[:1000]
