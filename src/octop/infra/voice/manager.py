"""Resolve active voice providers and dispatch STT/TTS calls."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, TypedDict

from octop.infra.db.repos.settings import SettingsRepo
from octop.infra.db.repos.voice_providers import VoiceProviderRepo, VoiceProviderRow
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.utils.asyncio import offload
from octop.infra.voice import adapters
from octop.infra.voice.presets import VOICE_ENABLED_KEY, is_builtin_preset


class VoiceRoutes(TypedDict):
    stt: str
    tts: str
    enabled: bool


@dataclass(frozen=True)
class ResolvedVoiceProvider:
    name: str
    kind: str
    row: VoiceProviderRow | None


class VoiceManager:
    _KEY_STT = "active_stt_provider"
    _KEY_TTS = "active_tts_provider"
    _DEFAULT = "browser"

    def __init__(
        self, *, settings_repo: SettingsRepo, voice_provider_repo: VoiceProviderRepo
    ) -> None:
        self._settings = settings_repo
        self._repo = voice_provider_repo

    def routing(self) -> VoiceRoutes:
        values = self._settings.get_many((self._KEY_STT, self._KEY_TTS, VOICE_ENABLED_KEY))
        return {
            "stt": values.get(self._KEY_STT) or self._DEFAULT,
            "tts": values.get(self._KEY_TTS) or self._DEFAULT,
            "enabled": values.get(VOICE_ENABLED_KEY) != "0",
        }

    def get_active(self) -> dict[str, str]:
        routes = self.routing()
        return {"stt": routes["stt"], "tts": routes["tts"]}

    def set_active(
        self, *, stt: str | None = None, tts: str | None = None, enabled: bool | None = None
    ) -> VoiceRoutes:
        updates = {}
        if enabled and (stt is None or tts is None):
            current = self.routing()
            if stt is None:
                self._validate_provider_name(current["stt"], capability="stt")
            if tts is None:
                self._validate_provider_name(current["tts"], capability="tts")
        if stt is not None:
            self._validate_provider_name(stt, capability="stt")
            updates[self._KEY_STT] = stt
        if tts is not None:
            self._validate_provider_name(tts, capability="tts")
            updates[self._KEY_TTS] = tts
        if enabled is not None:
            updates[VOICE_ENABLED_KEY] = "1" if enabled else "0"
        if updates:
            self._settings.set_many(updates)
        return self.routing()

    def _validate_provider_name(self, name: str, *, capability: str) -> None:
        resolved = self.resolve(name)
        if resolved.kind == "edge" and capability == "stt":
            raise MossworkError.localized(ErrorCode.VOICE_CAPABILITY_MISMATCH)
        if name in {"browser", "edge"}:
            return
        row = resolved.row
        if row is None:
            raise MossworkError(ErrorCode.NOT_FOUND, f"voice provider {name!r} not found")
        if row.capability not in {"both", capability}:
            raise MossworkError(
                ErrorCode.VOICE_CAPABILITY_MISMATCH,
                f"provider {name!r} does not support {capability.upper()}",
            )
        if row.kind != resolved.kind or row.kind not in {"openai", "tencent", "mimo", "edge"}:
            raise MossworkError.localized(ErrorCode.VOICE_KIND_UNSUPPORTED)
        if adapters._missing_credentials(row, row.kind):
            raise MossworkError.localized(ErrorCode.VOICE_PROVIDER_DISABLED)

    def resolve(self, name: str) -> ResolvedVoiceProvider:
        row = self._repo.get_by_name(name)
        if row is not None and not row.enabled:
            raise MossworkError.localized(ErrorCode.VOICE_PROVIDER_DISABLED)
        if is_builtin_preset(name):
            return ResolvedVoiceProvider(name=name, kind=name, row=row)
        if row is None:
            raise MossworkError(ErrorCode.NOT_FOUND, f"voice provider {name!r} not found")
        return ResolvedVoiceProvider(name=row.name, kind=row.kind, row=row)

    def _route(self, capability: str, provider_name: str | None) -> ResolvedVoiceProvider:
        routes = self.routing()
        if not routes["enabled"]:
            raise MossworkError.localized(ErrorCode.VOICE_PROVIDER_DISABLED)
        name = provider_name or (routes["stt"] if capability == "stt" else routes["tts"])
        resolved = self.resolve(name)
        if resolved.row and resolved.row.capability not in {capability, "both"}:
            raise MossworkError.localized(ErrorCode.VOICE_CAPABILITY_MISMATCH)
        return resolved

    def media_type(self, provider_name: str | None) -> str:
        """HTTP content type of the synthesize() stream for the given provider."""
        kind = self._route("tts", provider_name).kind
        return "audio/wav" if kind == "mimo" else "audio/mpeg"

    async def transcribe(
        self,
        audio: bytes,
        *,
        mime: str,
        language: str = "zh-CN",
        provider_name: str | None = None,
    ) -> adapters.STTResult:
        resolved = await offload(self._route, "stt", provider_name)
        name = resolved.name
        kind = resolved.kind
        if kind == "browser":
            raise MossworkError(
                ErrorCode.VOICE_BROWSER_ONLY,
                "STT is handled by the browser Web Speech API",
                details={"provider": name},
            )
        row = resolved.row
        if kind == "openai":
            if row is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "OpenAI voice provider is not configured")
            return await adapters.transcribe_openai(row, audio, mime=mime, language=language)
        if kind == "tencent":
            if row is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "Tencent voice provider is not configured")
            return await adapters.transcribe_tencent(row, audio, mime=mime, language=language)
        if kind == "mimo":
            if row is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "Mimo voice provider is not configured")
            return await adapters.transcribe_mimo(row, audio, mime=mime, language=language)
        raise MossworkError(ErrorCode.VOICE_KIND_UNSUPPORTED, f"unsupported STT kind {kind!r}")

    async def synthesize(
        self,
        text: str,
        *,
        voice_id: str | None = None,
        speed: float = 1.0,
        provider_name: str | None = None,
    ) -> AsyncIterator[bytes]:
        resolved = await offload(self._route, "tts", provider_name)
        name = resolved.name
        kind = resolved.kind
        if kind == "browser":
            raise MossworkError(
                ErrorCode.VOICE_BROWSER_ONLY,
                "TTS is handled by the browser speechSynthesis API",
                details={"provider": name},
            )
        row = resolved.row
        if kind == "edge":
            source = row or VoiceProviderRow(
                id=0,
                name="edge",
                kind="edge",
                capability="tts",
                base_url=None,
                api_key=None,
                extra_json=None,
                note=None,
                enabled=1,
                created_at=0,
                updated_at=0,
            )
            async for chunk in adapters.synthesize_edge(
                source, text, voice_id=voice_id, speed=speed
            ):
                yield chunk
            return
        if kind == "openai":
            if row is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "OpenAI voice provider is not configured")
            async for chunk in adapters.synthesize_openai(
                row, text, voice_id=voice_id, speed=speed
            ):
                yield chunk
            return
        if kind == "tencent":
            if row is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "Tencent voice provider is not configured")
            async for chunk in adapters.synthesize_tencent(
                row, text, voice_id=voice_id, speed=speed
            ):
                yield chunk
            return
        if kind == "mimo":
            if row is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "Mimo voice provider is not configured")
            async for chunk in adapters.synthesize_mimo(row, text, voice_id=voice_id, speed=speed):
                yield chunk
            return
        raise MossworkError(ErrorCode.VOICE_KIND_UNSUPPORTED, f"unsupported TTS kind {kind!r}")

    async def test_provider(
        self, provider_id: int, *, mode: str, locale: str = "en"
    ) -> dict[str, Any]:
        row = self._repo.get(provider_id)
        if row is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "voice provider not found")
        if mode == "stt":
            return await adapters.test_stt(row, row.kind, locale=locale)
        return await adapters.test_tts(row, row.kind, locale=locale)

    async def test_configuration(
        self,
        *,
        name: str,
        kind: str,
        capability: str,
        base_url: str | None,
        api_key: str | None,
        extra_json: str | None,
        mode: str,
        locale: str = "en",
    ) -> dict[str, Any]:
        row = VoiceProviderRow(
            id=0,
            name=name,
            kind=kind,
            capability=capability,
            base_url=base_url,
            api_key=api_key,
            extra_json=extra_json,
            note=None,
            enabled=1,
            created_at=0,
            updated_at=0,
        )
        if mode == "stt":
            return await adapters.test_stt(row, kind, locale=locale)
        return await adapters.test_tts(row, kind, locale=locale)
