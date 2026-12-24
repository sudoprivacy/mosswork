import importlib.metadata
import runpy
from pathlib import Path

import pytest

from octop.infra.utils import harness_compat


async def test_rejects_consistent_but_stale_workspace_packages(monkeypatch):
    script = Path(__file__).resolve().parents[3] / "docker/enterprise/verify_runtime.py"
    verify = runpy.run_path(str(script))["verify"]
    original = importlib.metadata.version

    def installed_version(package: str) -> str:
        if package == "mosswork" or package.startswith("moss-"):
            return "0.0.18"
        return original(package)

    monkeypatch.setattr(importlib.metadata, "version", installed_version)
    monkeypatch.setattr(harness_compat, "version", installed_version)
    with pytest.raises(RuntimeError, match=r"Unsupported moss-harness 0\.0\.18"):
        await verify()
