"""Owner-only, operator-provisioned ACP conversations on a standalone server."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from octop.infra.db.repos.acp import AcpPlacement, Engine
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.market.host_skills import TemplateSkills
from octop.infra.native_host.nexus_chat import NexusProfile, nexus_chat
from octop.infra.native_host.operation_review import ToolReview, operation_review
from octop.infra.native_host.stdio import local_endpoint, stdio_chat
from octop.infra.users.expert_access import ExpertAccess

if TYPE_CHECKING:
    from octop.infra.agents.experts.catalog import ExpertCatalog
    from octop.infra.db.services import RepoBundle
    from octop.infra.native_host.chat import AcpChat


@dataclass(frozen=True, slots=True)
class NexusSelection:
    thread: str
    native_session: str
    reauthorize: Callable[[], Awaitable[None]]
    stop: asyncio.Event


@dataclass(frozen=True, slots=True)
class DashboardPrompt:
    owner: int
    text: str
    review: ToolReview | None = None
    selection: NexusSelection | None = None


def _validate_template(engine: Engine, template: str | None) -> None:
    if template is not None:
        from octop.infra.agents.experts.catalog import ExpertCatalog, default_library_root

        if engine != "sudocode":
            raise ValueError("This engine does not advertise SudoCode hostContext")
        catalog = ExpertCatalog(default_library_root())
        catalog.refresh()
        catalog.role_text(template)


def bind_acp_template(repos: RepoBundle, owner: int, agent: str, template: str) -> None:
    """Offline operator action. Keep placement, identity and all thread bindings."""
    row = repos.agent_repo.get(agent)
    placement = repos.acp_repo.placements().get(agent)
    if not placement or not row or row.user_id != owner:
        raise ValueError("No matching ACP agent")
    ExpertAccess(repos).assert_use(owner, agent)
    _validate_template(placement.engine, template)
    if row.template_name != template:
        repos.agent_repo.update_config(agent, template_name=template)


def register_acp_agent(
    repos: RepoBundle,
    owner: int,
    name: str,
    profile: Path,
    *,
    engine: Engine = "sudocode",
    transport: str = "stdio",
    template: str | None = None,
) -> str:
    """Offline only. Web settings and runner tools cannot authorize a host process."""
    profile = profile.resolve(strict=True)
    if not name.strip():
        raise ValueError("Require an agent name")
    if engine not in ("sudocode", "deepagent"):
        raise ValueError("Unknown ACP engine")
    _validate_template(engine, template)
    if transport == "nexus":
        binding = NexusProfile.read(profile, engine=engine).binding(profile)
        if not (profile / "egress-policy.json").is_file():
            raise ValueError("Require the current Nexus egress policy")
    elif transport == "stdio":
        local_endpoint(profile, engine)
        binding = None
    else:
        raise ValueError("Invalid ACP transport or profile")
    access = ExpertAccess(repos)
    access.assert_create(owner)
    user = repos.user_repo.get(owner)
    if not user or user.disabled:
        raise ValueError("Active owner required")
    return repos.agent_repo.create(
        agent_id=uuid.uuid4().hex,
        user_id=owner,
        name=name.strip(),
        template_name=template,
        execution_backend="managed",
        acp_placement=AcpPlacement(str(profile), binding, engine),
    )


class AcpChats:
    def __init__(self, repos: RepoBundle, root: Path, catalog: ExpertCatalog) -> None:
        self._catalog = catalog
        self._root = root
        self._active: dict[tuple[str, str], asyncio.Event] = {}
        self.rebind(repos)

    def rebind(self, repos: RepoBundle) -> None:
        if self._active:
            raise RuntimeError("Cannot rebind an active ACP session")
        placements = repos.acp_repo.placements()
        self._repos = repos
        self._store = repos.acp_repo
        self.placements = placements
        self._decisions: dict[tuple[int, str, str, str, str, bytes], str] = {}

    def cancel(self, agent: str, thread: str) -> None:
        if stop := self._active.get((agent, thread)):
            stop.set()

    @asynccontextmanager
    async def _session(
        self,
        agent: str,
        thread: str,
        owner: int,
        *,
        management: bool = False,
        selection: NexusSelection | None = None,
    ) -> AsyncIterator[tuple[AcpChat, str, Callable[[], Awaitable[None]], asyncio.Event]]:
        key = (agent, thread)
        if key in self._active:
            raise MossworkError.localized(ErrorCode.AGENT_BUSY)
        stop = self._active[key] = selection.stop if selection else asyncio.Event()
        try:
            original = await asyncio.to_thread(self._store.resolve, agent, thread, owner)
            if self.placements.get(agent) != original.placement:
                raise PermissionError("ACP placement changed")
            engine = original.placement.engine
            home = Path(original.placement.config_home)
            binding = original.placement.nexus_binding
            expected = original.session_id
            if selection and (
                not binding
                or not expected
                or selection.thread != thread
                or expected != selection.native_session
            ):
                raise PermissionError("Nexus session changed")
            if management and (engine != "sudocode" or not expected):
                raise PermissionError("An existing SudoCode session is required")

            def authorize() -> None:
                ExpertAccess(self._repos).assert_use(owner, agent)
                current = self._store.resolve(agent, thread, owner)
                if (
                    current.placement != original.placement
                    or current.session_id != expected
                    or current.template_name != original.template_name
                ):
                    raise PermissionError("Conversation changed")

            async def check_access() -> None:
                if selection:
                    await selection.reauthorize()
                await asyncio.to_thread(authorize)

            await check_access()

            directory = TemplateSkills(
                self._repos.resource_market_repo, self._root.parent, original.template_name
            )

            async def load_skill(name: str) -> str:
                await check_access()
                content = await asyncio.to_thread(directory.read, name)
                await check_access()
                return content

            async def context(skills_supported: bool) -> str:
                # The engine records only changed snapshots. An explicit empty role also
                # supersedes the last revision after unassignment on a resumed session.
                await check_access()
                empty = "Current shared skills: none. Earlier shared skill lists are superseded."
                if not original.template_name:
                    return "No active MossWork role. Earlier host roles are superseded.\n" + empty
                role = await asyncio.to_thread(self._catalog.role_text, original.template_name)
                skills = await asyncio.to_thread(directory.describe)
                if skills and not skills_supported:
                    raise PermissionError("SudoCode host skill support is required")
                await check_access()
                return (
                    "Current MossWork role (supersedes all earlier host roles):\n"
                    + role
                    + (skills or "\n\n" + empty)
                )

            async with AsyncExitStack() as stack:
                operations = None if management else operation_review(engine, owner, agent, binding)
                connection = (
                    stdio_chat(
                        home,
                        self._root / agent / "workspace",
                        expected,
                        engine=engine,
                        operations=operations,
                        context=context if engine == "sudocode" else None,
                        skill=load_skill if engine == "sudocode" else None,
                        require_context=engine == "sudocode" and bool(original.template_name),
                    )
                    if binding is None
                    else nexus_chat(
                        home,
                        binding,
                        expected,
                        check_access,
                        thread=thread,
                        engine=engine,
                        operations=operations,
                        context=context if engine == "sudocode" else None,
                        skill=load_skill if engine == "sudocode" else None,
                        require_context=engine == "sudocode" and bool(original.template_name),
                    )
                )
                chat, session = await stack.enter_async_context(connection)
                if expected is None:
                    await asyncio.to_thread(
                        self._store.bind,
                        agent,
                        thread,
                        owner,
                        session,
                        placement=original.placement,
                    )
                    expected = session
                await check_access()

                yield chat, session, check_access, stop
        finally:
            self._active.pop(key, None)

    async def memory(
        self,
        agent: str,
        owner: int,
        operation: dict[str, str],
        *,
        selection: NexusSelection | None = None,
    ) -> dict[str, Any]:
        thread = (
            selection.thread
            if selection
            else await asyncio.to_thread(self._store.memory_thread, agent, owner)
        )
        if not thread:
            return {"kind": "unbound"}
        try:
            async with self._session(
                agent, thread, owner, management=True, selection=selection
            ) as (chat, _, check, _):
                await check()
                result = await chat.memory(operation)
                await check()
                return result
        except MossworkError:
            raise
        except Exception:
            # Never retry an uncertain mutation or fall back to moss-memory.
            return {"kind": "unavailable"}

    async def stream(
        self, agent: str, thread: str, prompt: DashboardPrompt
    ) -> AsyncGenerator[dict[str, Any], None]:
        if type(prompt) is not DashboardPrompt or not prompt.text.strip():
            raise PermissionError("A private dashboard turn is required")
        owner = prompt.owner
        try:
            async with self._session(
                agent,
                thread,
                owner,
                selection=prompt.selection,
            ) as (chat, session, check_access, stop):

                async def review(
                    tool: str, details: str, choices: tuple[str, ...], request_scope: bytes
                ) -> str | None:
                    if prompt.review is None or stop.is_set() or not session:
                        return None
                    await check_access()
                    # Remember ordinary engine choices only in the original native conversation.
                    scope = (
                        owner,
                        agent,
                        thread,
                        session,
                        tool,
                        request_scope,
                    )
                    decision = self._decisions.get(scope)
                    if decision not in choices:
                        decision = await prompt.review(tool, details, choices)
                    if stop.is_set() or decision is None or decision not in choices:
                        return None
                    await check_access()
                    if stop.is_set():
                        return None
                    if decision in ("allow_always", "reject_always"):
                        if len(self._decisions) >= 4096 and scope not in self._decisions:
                            del self._decisions[next(iter(self._decisions))]
                        self._decisions[scope] = decision
                    return decision

                async with aclosing(chat.stream(prompt.text, stop, review)) as frames:
                    async for frame in frames:
                        yield frame
                if prompt.selection:
                    yield {"type": "acp_end", "reason": chat.stop_reason}
        except Exception:
            # No automatic retries after an uncertain send. Do not surface child
            # stderr, native errors, config paths or a new empty conversation.
            raise MossworkError(
                ErrorCode.INTERNAL_ERROR, "ACP connection or session unavailable."
            ) from None
