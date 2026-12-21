"""External backup objects are reachable, verified and deduplicated."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from octop.infra.backup.source_store import export_objects, import_objects
from octop.infra.users.source_publication_objects import SourceObjects


def test_shared_file_and_employee_assets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOSSWORK_SOURCE_S3_BUCKET", "test")
    chunk = b"example"
    digest = hashlib.sha256(chunk).hexdigest()
    file = {"sha256": digest, "size": len(chunk), "chunks": [digest]}
    avatar = b"image"
    avatar_digest = hashlib.sha256(avatar).hexdigest()
    head = json.dumps({"avatar": {"sha256": avatar_digest, "media_type": "image/png"}}).encode()
    key = hashlib.sha256(head).hexdigest()
    data = {key: head, digest: chunk, avatar_digest: avatar}
    objects = MagicMock(side_effect=lambda name, _: data[name])
    uploads = MagicMock()
    monkeypatch.setattr(SourceObjects, "download", objects)
    monkeypatch.setattr(SourceObjects, "upload", uploads)
    db = MagicMock()
    result = db.connect.return_value.__enter__.return_value.execute.return_value
    result.fetchone.return_value = ('{"worker-a":"http://worker-a"}',)
    result.fetchall.side_effect = [
        [(key,)],
        [(json.dumps({"dir": None, "skill": file}),), (json.dumps([file]),)],
        [(key,)],
        [],
    ]
    root = tmp_path / "objects"
    assert export_objects(root, db) == "s3"
    assert objects.call_count == 3
    assert {path.name: path.read_bytes() for path in root.iterdir()} == data
    import_objects(root, db)
    assert uploads.call_count == 3
    (root / digest).write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="invalid external"):
        import_objects(root, db)
    assert uploads.call_count == 3
    objects.side_effect = OSError("missing")
    with pytest.raises(OSError, match="missing"):
        export_objects(tmp_path / "again", db)


def test_invalid_assembled_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOSSWORK_SOURCE_S3_BUCKET", raising=False)
    monkeypatch.setattr(SourceObjects, "download", MagicMock(return_value=b"payload"))
    db = MagicMock()
    result = db.connect.return_value.__enter__.return_value.execute.return_value
    result.fetchone.return_value = ('{"worker-a":"http://worker-a"}',)
    result.fetchall.side_effect = [
        [],
        [(json.dumps([{"sha256": "a" * 64, "size": 7, "chunks": ["b" * 64]}]),)],
    ]
    with pytest.raises(ValueError, match="invalid shared file"):
        export_objects(tmp_path / "objects", db)
