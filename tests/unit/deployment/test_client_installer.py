"""Both login downloads encode company origins using filename-safe Base64URL."""

import base64
import re

import pytest

from octop.infra.setup.desktop_release import installer_download_name


@pytest.mark.parametrize("extension", [".dmg", ".exe"])
def test_installer_name_limits_and_urlsafe_encoding(extension):
    assert installer_download_name("", extension) == f"mosswork-default{extension}"
    # The internationalized hosts exercise both substitutions in standard Base64.
    origins = ("https://aiwork.shanhaiopc.com/", "https://一.example", "https://ab侀a.example")
    tokens = []
    for origin in (*origins, "https://" + "a" * 160):
        name = installer_download_name(origin, extension)
        token = name.removeprefix("mosswork-").removesuffix(f".company{extension}")
        tokens.append(token)
        assert len(name) <= 245
        assert re.fullmatch(r"[A-Za-z0-9_-]+", token)
        assert base64.urlsafe_b64decode(token + "==").decode() == origin.rstrip("/")
    assert "_" in tokens[1] and "-" in tokens[2]
    with pytest.raises(ValueError, match="168-byte"):
        installer_download_name("https://" + "a" * 161, extension)
