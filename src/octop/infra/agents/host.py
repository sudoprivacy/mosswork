"""Execution services shared by the standalone host and the dashboard worker."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from octop.infra.agents.experts.catalog import ExpertCatalog, default_library_root
from octop.infra.agents.plugins.manager import PluginManager
from octop.infra.agents.subagents.catalog import SubagentCatalog, default_package_root
from octop.infra.utils.paths import PathLayout

if TYPE_CHECKING:
    from octop.config import MossworkConfig
    from octop.infra.agents.manager import AgentManager
    from octop.infra.communication.bridge import CommunicationBridge
    from octop.infra.credentials.broker import CredentialBroker as CredentialBrokerT
    from octop.infra.credentials.service import CredentialService as CredentialServiceT
    from octop.infra.db.services import SharedServices
    from octop.infra.gateway.gateway import Gateway


class AgentHost:
    def __init__(self, home: Path | None, role: str) -> None:
        self.role = role
        self._home = home or PathLayout.from_env().root
        self.paths = PathLayout(self._home)
        self.config: MossworkConfig | None = None
        self.services: SharedServices | None = None
        self.expert_catalog: ExpertCatalog | None = None
        self.subagent_catalog: SubagentCatalog | None = None
        self.plugin_manager: PluginManager | None = None
        self.communication: CommunicationBridge | None = None
        self._credential_broker: CredentialBrokerT | None = None
        self.employee_resources: Any = None

    @property
    def credential_service(self) -> CredentialServiceT:
        """Per-request credential orchestration (stateless; reads the live bridge)."""
        from octop.infra.credentials.service import CredentialService  # noqa: PLC0415
        from octop.infra.credentials.vault import LocalEncryptedAdapter  # noqa: PLC0415

        services = self.services
        assert services is not None
        from octop.infra.credentials.declaration_guard import async_guard

        service = CredentialService(
            template_repo=services.credential_template_repo,
            credential_repo=services.credential_repo,
            binding_repo=services.credential_binding_repo,
            vault=LocalEncryptedAdapter(services.db, services.secret_repo),
            audit=services.audit_repo,
            bridge=self.communication,
        )
        service.guard_template = lambda key: async_guard(
            self.paths.skill_packages_dir, None, template=key
        )
        return service

    @property
    def credential_broker(self) -> CredentialBrokerT:
        """Process-singleton broker (holds oauth2 states and token caches)."""
        if self._credential_broker is None:
            from octop.infra.credentials.broker import CredentialBroker  # noqa: PLC0415
            from octop.infra.credentials.requirements import (  # noqa: PLC0415
                skill_requirement_info,
            )
            from octop.infra.credentials.vault import LocalEncryptedAdapter  # noqa: PLC0415

            services = self.services
            assert services is not None

            async def skill_metadata(agent_id: str, slug: str) -> Any:
                from octop.infra.skills.documents import agent_skill_document

                doc = await agent_skill_document(self, agent_id, slug)
                if not doc or not doc["enabled"]:
                    return None
                return doc.get("service_metadata", doc["frontmatter"])

            async def skill_digest(
                agent_id: str, slug: str, requirement_id: str | None
            ) -> tuple[str | None, str]:
                from octop.infra.utils.asyncio import offload

                meta = await skill_metadata(agent_id, slug)
                template_ref, digest, _reqs = await offload(
                    skill_requirement_info, meta, services.credential_template_repo, requirement_id
                )
                return template_ref, digest

            from octop.infra.connectors.service import ConnectorService
            from octop.infra.credentials.dialog import CredentialDialog

            connectors = ConnectorService(
                repo=services.repos.connector_repo,
                secret_repo=services.secret_repo,
                settings_repo=services.settings_repo,
                config=services.config,
                credential_store=self.credential_service,
            )

            self._credential_broker = CredentialBroker(
                template_repo=services.credential_template_repo,
                credential_repo=services.credential_repo,
                binding_repo=services.credential_binding_repo,
                vault=LocalEncryptedAdapter(services.db, services.secret_repo),
                audit=services.audit_repo,
                skill_digest=skill_digest,
                skill_metadata=skill_metadata,
                dialog=CredentialDialog(
                    services, self.credential_service, skill_metadata, connectors
                ),
                public_origin=self._public_origin(),
            )
        return self._credential_broker

    def _public_origin(self) -> str:
        import os  # noqa: PLC0415

        env_origin = os.environ.get("MOSSWORK_PUBLIC_ORIGIN", "").strip()
        if env_origin:
            return env_origin.rstrip("/")
        config = self.config
        if config is not None:
            if config.tls.enabled and config.tls.domains:
                return f"https://{config.tls.domains[0]}"
            return f"http://{config.bind_host}:{config.port}"
        return ""

    def load_runtime_catalogs(self) -> None:
        self.expert_catalog = ExpertCatalog(
            default_library_root(),
            extra_roots=[self.paths.expert_market_dir],
        )
        self.expert_catalog.refresh()
        self.subagent_catalog = SubagentCatalog(default_package_root())
        self.subagent_catalog.refresh()

        from octop.infra.agents.plugins.delivery import use_dependencies

        managed_plugins = self.paths.root / "plugin-releases" / "current"
        if self.role in {"worker", "acp"} and managed_plugins.is_symlink():
            release = managed_plugins.resolve(strict=True)
            use_dependencies(release)
            self.plugin_manager = PluginManager(
                plugins_dir=release / "plugins", config_path=release / "policy.json"
            )
        else:
            self.plugin_manager = PluginManager(
                plugins_dir=self.paths.plugins_dir,
                config_path=self.paths.config,
            )
            if self.role == "monolith":
                self.plugin_manager.seed_bundled()
        self.plugin_manager.load_installed(install_deps=self.role == "monolith")

    def wire_agent_services(self, registry: AgentManager, gateway: Gateway) -> None:
        assert self.services is not None
        registry.set_credential_broker(self.credential_broker)
        registry.set_team_processor(gateway.processor.teams)
        hitl_session_store = gateway.processor.hitl_coordinator.session_policies
        hitl_session_store.replace_repo(self.services.repos.thread_repo)
        registry.set_hitl_session_store(hitl_session_store)
