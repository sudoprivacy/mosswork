"""Automatic publication of isolated source drafts into immutable objects.

HTTP mutations and source tools share a gate. In a cluster each Worker captures
its own drafts. Readers use the last complete generation while owners prepare
its replacement. Database edits invalidate the head through triggers.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext, suppress
from contextvars import ContextVar
from typing import Any

from octop.infra.db.repos.source_objects import SourceObjectRepo
from octop.infra.db.repos.source_publication import SourceConflict
from octop.infra.db.repos.source_shards import SourceShardRepo
from octop.infra.skills.presentation import SKILL_DISPLAY_METADATA_VERSION
from octop.infra.users.capabilities import capability_records
from octop.infra.users.expert_access import denied
from octop.infra.users.source_publication_objects import SourceObjects
from octop.infra.utils.immutable_files import read_object, store_object

logger = logging.getLogger(__name__)
_draft: ContextVar[bool] = ContextVar("mosswork_source_draft", default=False)
_FORMAT = "mosswork.source-resources.v3"


class SourceSaveRejected(Exception):
    def __init__(self, *, before_write: bool) -> None:
        self.before_write = before_write


class SourcePublication:
    def __init__(
        self, resources: Any, *, executor: tuple[str, str] | None = None, shared: bool = False
    ) -> None:
        self.resources = resources
        self.executor = executor
        self.repo = resources.services.source_publication_repo
        self.root = resources.services.paths.root / "company-runtime-skills"
        self.objects = SourceObjects(self.root, SourceObjectRepo(self.repo.db)) if shared else None
        self.shards = SourceShardRepo(self.repo.db) if shared else None
        self._lock = asyncio.Lock()
        self._cached: tuple[str, dict[str, Any]] | None = None
        self._shared_head: str | None = None
        self._checked_skill_names_head: str | None = None
        self._task: asyncio.Task[None] | None = None

    async def _source(self) -> int | None:
        policy = await self.resources._read(self.resources.access.repo.source)
        user = policy["source_user_id"]
        owner = (
            await self.resources._read(self.resources.services.user_repo.get, user)
            if user
            else None
        )
        return int(user) if owner and not owner.disabled and owner.role == "admin" else None

    async def current(self) -> tuple[str, dict[str, Any]] | None:
        if _draft.get() and self.shards is None:
            return None
        user = await self._source()
        if user is None:
            return None
        head = await self.resources._read(self.repo.head, user)
        if head is None:
            raise denied("resource_publication_pending", 409)
        # A draft is not a revocation. Readers keep using the last committed
        # immutable snapshot while its replacement is built. Assignment,
        # source ownership and enabled-state checks still use the live database.
        digest = head["manifest_sha256"]
        if not digest:
            raise denied("resource_publication_pending", 409)
        if self._cached is None or self._cached[0] != digest:
            try:
                if self.objects is None:
                    raw = await self.resources._read(
                        read_object, self.root, digest, limit=32 * 1024 * 1024
                    )
                else:
                    raw = await self.resources._read(self.objects.read, digest, 32 * 1024 * 1024)
                value = json.loads(raw)
                if (
                    value.get("format")
                    not in {_FORMAT, "mosswork.source-resources.v1", "mosswork.source-resources.v2"}
                    or value.get("source_user_id") != user
                ):
                    raise ValueError("source_manifest_invalid")
                if self.objects is not None:
                    for asset, limit in self._assets(value).items():
                        await self.resources._read(self.objects.read, asset, limit)
            except (OSError, ValueError) as exc:
                raise denied("resource_snapshot_unavailable", 503) from exc
            # Company capabilities are application definitions, not mutable
            # expert drafts. Older committed snapshots must expose them even
            # while a failed source save correctly prevents republication.
            known = {record["id"] for record in value["catalog"]["skills"]}
            value["catalog"]["skills"].extend(
                record for record in capability_records() if record["id"] not in known
            )
            self._cached = digest, value
        return self._cached

    @staticmethod
    def _assets(value: dict[str, Any]) -> dict[str, int]:
        from octop.infra.agents.experts.avatar import MAX_AVATAR_BYTES

        assets = {
            item["sha256"]: min(item["size"], 64 * 1024 * 1024)
            for skill in value["catalog"]["skills"]
            for item in skill.get("_published_files", ())
        }
        for definition in value["definitions"].values():
            if avatar := definition.get("avatar"):
                assets[avatar["sha256"]] = MAX_AVATAR_BYTES
        return assets

    def _seed_legacy_head(self, user: int, digest: str) -> None:
        assert self.objects is not None
        if self.objects.repo.contains(digest):
            self._shared_head = digest
            return
        try:
            value = json.loads(read_object(self.root, digest, limit=32 * 1024**2))
            if value["source_user_id"] != user:
                raise SourceConflict("resource_source_changed")
            for asset, limit in self._assets(value).items():
                self.objects.upload(asset, limit)
            self.objects.upload(digest, 32 * 1024**2)
        except FileNotFoundError:
            return
        self._shared_head = digest

    async def capture(self, user: int) -> dict[str, Any]:
        catalog = await self.resources._catalog()
        definitions = {}
        total = count = 0
        for expert in catalog["experts"]:
            if not expert["available"]:
                raise denied("resource_source_unavailable", 409)
            definitions[expert["agent_id"]] = await self.resources._definition(expert["agent_id"])
        for skill in catalog["skills"]:
            entries = []
            for name, data in sorted(await self.resources._files(skill)):
                total += len(data)
                count += 1
                if total > self.resources.max_bundle_bytes or count > 20000:
                    raise denied("expert_skills_too_large")
                digest = await self.resources._read(store_object, self.root, data)
                entries.append({"path": name, "sha256": digest, "size": len(data)})
            skill["_published_files"] = entries
        # Defaults are authorization data and are always read fresh, not frozen.
        catalog["defaults"] = []
        return {
            "format": _FORMAT,
            "skill_display_metadata": SKILL_DISPLAY_METADATA_VERSION,
            "source_user_id": user,
            "catalog": catalog,
            "definitions": definitions,
        }

    @staticmethod
    def encode(value: dict[str, Any]) -> bytes:
        raw = json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode()
        if len(raw) > 32 * 1024 * 1024:
            raise denied("resource_manifest_too_large", 409)
        return raw

    async def _publish(self, user: int) -> None:
        wait_updates = getattr(self.resources.registry, "wait_source_updates", None)
        if wait_updates is not None:
            await wait_updates(user)
        head = await self.resources._read(self.repo.head, user)
        assert head is not None
        value = await self.capture(user)
        raw = self.encode(value)
        # A source-side process may still be finishing a write; never freeze a
        # mixed manifest. Retrying a normal save can publish the coherent draft.
        if raw != self.encode(await self.capture(user)):
            raise denied("resource_source_changed", 409)
        digest = await self.resources._read(store_object, self.root, raw)
        await self.resources._read(
            self.repo.publish,
            user,
            generation=head["generation"],
            revision=head["dirty_revision"],
            digest=digest,
            executor=self.executor,
        )
        self._cached = digest, value

    async def _distributed_round(self, user: int) -> None:
        from octop.infra.users.source_publication_shards import NodeCapture, merge

        assert self.executor and self.objects and self.shards
        read = self.resources._read
        for agent in await read(self.repo.unplaced_experts, user):
            await read(self.resources.services.execution_repo.route_agent, user, agent)
        plan = await read(self.shards.plan, user, self.executor)
        if not plan or self.executor[0] not in plan["nodes"]:
            return
        receipts = await read(self.shards.receipts, plan)
        node = self.executor[0]
        if node not in receipts:
            wait_updates = getattr(self.resources.registry, "wait_source_updates", None)
            if wait_updates is not None:
                await wait_updates(user)
            part = await NodeCapture(self).capture(plan, node)
            raw = self.encode(part)
            if raw != self.encode(await NodeCapture(self).capture(plan, node)):
                raise SourceConflict("resource_source_changed")
            local_records = [
                skill for package in part["packages"].values() for skill in package.values()
            ]
            for entry in part["experts"].values():
                local_records.extend(entry["skills"].values())
            assets = self._assets(
                {
                    "catalog": {"skills": local_records},
                    "definitions": {
                        key: entry["definition"] for key, entry in part["experts"].items()
                    },
                }
            )
            for asset, limit in assets.items():
                await read(self.objects.upload, asset, limit)
            digest = await read(store_object, self.root, raw)
            await read(self.objects.upload, digest, 32 * 1024**2)
            await read(self.shards.stage, plan, self.executor, digest)
            receipts = await read(self.shards.receipts, plan)
        if receipts.keys() != plan["nodes"].keys():
            return
        parts = {
            key: json.loads(await read(self.objects.read, digest, 32 * 1024**2))
            for key, digest in receipts.items()
        }
        value, owners = merge(plan, parts, self.resources.max_bundle_bytes)
        for skill in value["catalog"]["skills"]:
            if skill["kind"] == "capability":
                entries = []
                for name, data in await self.resources._files(skill):
                    digest = await read(store_object, self.root, data)
                    await read(self.objects.upload, digest, len(data))
                    entries.append({"path": name, "size": len(data), "sha256": digest})
                skill["_published_files"] = entries
        digest = await read(store_object, self.root, self.encode(value))
        await read(self.objects.upload, digest, 32 * 1024**2)
        await read(self.shards.commit, plan, self.executor, receipts, owners, digest)

    @asynccontextmanager
    async def _distributed_edit(self, user: int | None) -> AsyncIterator[None]:
        if not self.executor or not self.shards:
            raise denied("resource_source_unavailable", 409)
        read = self.resources._read
        cutoff = None
        if user is not None:
            cutoff = await read(self.shards.edit, user, self.executor)
        token = _draft.set(True)
        try:
            yield
            selected = await self._source()

            def local_creations() -> tuple[tuple[str, int], ...]:
                services = self.resources.services
                return tuple(
                    (row.id, row.pk)
                    for row in services.skill_package_repo.list_all()
                    if cutoff is not None
                    and row.pk > cutoff
                    and row.created_by == str(user)
                    and (services.paths.skill_packages_dir / row.id / "skills").is_dir()
                )

            created = await read(local_creations) if cutoff is not None and user == selected else ()
        except BaseException as exc:
            if user is not None:
                await read(
                    self.shards.end_edit,
                    user,
                    self.executor,
                    False,
                    before_write=isinstance(exc, SourceSaveRejected) and exc.before_write,
                )
            raise
        finally:
            _draft.reset(token)
        if selected != user and user is not None:
            await read(self.shards.end_edit, user, self.executor, False)
        if selected is None:
            return
        if selected != user:
            await read(self.shards.edit, selected, self.executor)
        try:
            revision = await read(self.shards.end_edit, selected, self.executor, True, created)
        except SourceConflict:
            await read(self.shards.end_edit, selected, self.executor, False)
            raise
        deadline = asyncio.get_running_loop().time() + 30
        while True:
            try:
                await self._distributed_round(selected)
            except SourceConflict:
                head = await read(self.repo.head, selected)
                if not head or head["published_revision"] != revision:
                    raise
            head = await read(self.repo.head, selected)
            if head and head["published_revision"] == revision:
                return
            if not head or head["dirty_revision"] != revision:
                raise SourceConflict("resource_source_changed")
            if asyncio.get_running_loop().time() >= deadline:
                raise denied("resource_publication_pending", 409)
            await asyncio.sleep(0.25)

    @asynccontextmanager
    async def mutation(self) -> AsyncIterator[None]:
        if _draft.get():
            yield
            return
        shards = getattr(self.resources.registry, "runtime_shards", None)
        async with self._lock, shards.activity(None) if shards is not None else nullcontext():
            user = await self._source()
            if self.shards is not None:
                async with self._distributed_edit(user):
                    yield
                return
            touched: set[int] = set()
            revision = None
            if user is not None:
                head = await self.resources._read(self.repo.begin, user)
                revision = head["dirty_revision"]
                touched.add(user)
            token = _draft.set(True)
            try:
                yield
                selected = await self._source()
                if selected is not None:
                    if selected != user:
                        await self.resources._read(self.repo.begin, selected)
                        touched.add(selected)
                    await self._publish(selected)
                    touched.discard(selected)
            except SourceSaveRejected as exc:
                if exc.before_write and user is not None and revision is not None:
                    await self.resources._read(self.repo.reject_before_write, user, revision)
                    touched.discard(user)
                raise
            finally:
                _draft.reset(token)
                for source in touched:
                    await self.resources._read(self.repo.fail, source)

    async def tool(self, agent_id: str, request: Any, handler: Any) -> Any:
        user = await self._source()
        row = await self.resources._read(self.resources.services.agent_repo.get, agent_id)
        if user is None or row is None or row.user_id != user:
            return await handler(request)
        async with self.mutation():
            return await handler(request)

    async def refresh(self) -> None:
        user = await self._source()
        if user is None:
            return
        head = await self.resources._read(self.repo.head, user)
        if (
            self.objects
            and not self.objects.bucket
            and head
            and (digest := head["manifest_sha256"])
            and digest != self._shared_head
        ):
            await self.resources._read(self._seed_legacy_head, user, digest)
        if head and (head["editing"] or head["failed"]):
            return  # A crashed/failed save needs an explicit successful save.
        if self.shards is not None:
            # Older worker snapshots dropped skill labels. Queue a new distributed
            # capture while readers can continue to use the committed generation.
            if (
                self.executor
                and head
                and (digest := head["manifest_sha256"])
                and head["published_revision"] == head["dirty_revision"]
                and digest != self._checked_skill_names_head
            ):
                current = await self.current()
                if (
                    current
                    and current[1].get("skill_display_metadata") != SKILL_DISPLAY_METADATA_VERSION
                ):
                    await self.resources._read(self.repo.refresh_if_clean, user, digest)
                self._checked_skill_names_head = digest
            if self.executor and (not head or head["published_revision"] != head["dirty_revision"]):
                async with self._lock:
                    await self._distributed_round(user)
            return
        current = await self.current() if head and head["manifest_sha256"] else None
        if (
            head is None
            or head["published_revision"] != head["dirty_revision"]
            or (
                current is not None
                and (
                    current[1]["format"] != _FORMAT
                    or current[1].get("skill_display_metadata") != SKILL_DISPLAY_METADATA_VERSION
                )
            )
        ):
            async with self.mutation():
                pass

    async def start(self) -> None:
        user = await self._source()
        head = await self.resources._read(self.repo.head, user) if user else None
        if head and head["editing"] and self.objects is None:
            await self.resources._read(self.repo.fail, user)
        if self.objects is None:
            await self.refresh()
        self._task = asyncio.create_task(self._refresh_loop(), name="resource-publication")

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(2)
            try:
                await self.refresh()
            except Exception:
                logger.exception("source publication failed; previous manifest retained")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        async with self._lock:
            pass

    async def capture_employee(self, user: int, source_id: str | None) -> Any:
        current = await self.current()
        if current is None:
            return None
        digest, value = current
        state = await self.resources._read(self.resources.state, user)
        policy = await self.resources._read(self.resources.access.repo.source)
        defaults = await self.resources._read(self.resources.repo.defaults)
        catalog = value["catalog"]
        records = {x["id"]: x for x in catalog["skills"]}
        captured = {}
        definition = None
        if source_id is not None:
            expert = next((x for x in catalog["experts"] if x["agent_id"] == source_id), None)
            if not expert or not expert["available"] or source_id not in state["expert_ids"]:
                raise denied("resource_source_unavailable", 409)
            definition = value["definitions"][source_id]
            for identity in set(defaults + state["skill_ids"] + expert["skill_ids"]):
                if identity not in records:
                    raise denied("resource_source_unavailable", 409)
                captured[identity] = await self.resources.files(records[identity])
        # Defaults can change without modifying source files.
        content = hashlib.sha256(
            json.dumps([digest, defaults], sort_keys=True).encode()
        ).hexdigest()
        return {
            "revision": f"{state['revision']}:{policy['revision']}:{state['membership_revision']}:{content}",
            "content_revision": content,
            "definition": copy.deepcopy(definition),
            "records": records,
            "files": captured,
        }
