from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace

import pytest
from tests.unit.users.test_employee_resources import resources as resources

from octop.infra.db.repos.source_publication import SourceConflict
from octop.infra.errors import MossworkError
from octop.infra.skills.skill_package_store import SkillPackageStore
from octop.infra.users.employee_resources import EmployeeResources
from octop.infra.users.source_publication import SourcePublication
from octop.infra.users.source_publication_objects import SourceObjects
from octop.infra.utils.paths import PathLayout


class Bucket:
    def __init__(self):
        self.data = {}

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch, ChecksumSHA256):
        import base64
        import hashlib

        from botocore.exceptions import ClientError

        assert IfNoneMatch == "*"
        assert base64.b64decode(ChecksumSHA256) == hashlib.sha256(Body).digest()
        if Key in self.data:
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject")
        self.data[Key] = Body

    def get_object(self, *, Bucket, Key):
        data = self.data[Key]
        return {"Body": BytesIO(data), "ContentLength": len(data)}


async def test_legacy_committed_cache_seeds_new_store_with_a_failed_draft(
    resources, tmp_path, monkeypatch
):
    monkeypatch.delenv("MOSSWORK_SOURCE_S3_BUCKET", raising=False)
    env = resources
    legacy = env.service.publication = SourcePublication(env.service)
    await legacy.refresh()
    head = legacy.repo.head(env.admin)
    legacy.repo.begin(env.admin)
    legacy.repo.fail(env.admin)
    writer = SourcePublication(env.service, executor=("a", "boot"), shared=True)
    await writer.refresh()
    reader = EmployeeResources(
        SimpleNamespace(services=replace(env.services, paths=PathLayout(tmp_path / "cold")))
    )
    reader.publication = SourcePublication(reader, shared=True)
    assert (await reader.publication.current())[0] == head["manifest_sha256"]
    assert writer.repo.head(env.admin)["generation"] == head["generation"]
    assert writer.repo.head(env.admin)["failed"]
    await reader.drain()


async def test_source_on_second_worker_read_from_empty_control_volume(
    resources, tmp_path, monkeypatch
):
    env = resources
    repo = env.services.execution_repo
    repo.configure_topology({"worker-a": "http://a", "worker-b": "http://b"})
    repo.register("worker-b", "boot", "worker")
    env.services.skill_package_repo.delete(env.extra.split(":")[1])
    with env.pool.transaction() as conn:
        conn.execute(
            "INSERT INTO execution_placements(agent_id,instance_id,user_id,node_id,version,state) "
            "SELECT agent_id,id,user_id,'worker-b',1,'active' FROM agents WHERE agent_id='source'"
        )
    monkeypatch.setenv("MOSSWORK_SOURCE_S3_BUCKET", "test")
    bucket = Bucket()
    monkeypatch.setattr(SourceObjects, "client", bucket)
    icon = b"\x89PNG\r\n\x1a\n" + bytes(32)
    await env.agents["source"].workspace.aupload_many([("avatar.png", icon)])
    writer = env.service.publication = SourcePublication(
        env.service, executor=("worker-b", "boot"), shared=True
    )
    store = SkillPackageStore(
        repo=env.services.skill_package_repo, root=env.services.paths.skill_packages_dir
    )
    async with writer.mutation():
        package = store.create(name="B package", created_by=str(env.admin), description="")
        store.write_skill(package.id, "slides", [("SKILL.md", b"# Slides")])
    first_head = writer.repo.head(env.admin)
    from octop.infra.users.source_publication import SourceSaveRejected

    with pytest.raises(SourceSaveRejected):
        async with writer.mutation():
            raise SourceSaveRejected(before_write=True)
    assert writer.repo.head(env.admin) == first_head
    with pytest.raises(SourceSaveRejected):
        async with writer.mutation():
            raise SourceSaveRejected(before_write=False)
    dirty = writer.repo.head(env.admin)
    assert dirty["failed"] and not dirty["editing"]
    with pytest.raises(SourceSaveRejected):
        async with writer.mutation():
            raise SourceSaveRejected(before_write=True)
    assert writer.repo.head(env.admin) == dirty
    other_services = replace(env.services, paths=PathLayout(tmp_path / "control"))
    reader = EmployeeResources(SimpleNamespace(services=other_services))
    reader.publication = SourcePublication(reader, shared=True)
    assert reader.publication.root != writer.root
    published = await reader.publication.current()
    assert f"package:{package.id}:slides" in {
        item["id"] for item in published[1]["catalog"]["skills"]
    }
    assert published[0] == first_head["manifest_sha256"]
    assert await reader.display_avatar(published[1]["definitions"]["source"]) == (icon, "image/png")
    pdf = next(skill for skill in published[1]["catalog"]["skills"] if skill["slug"] == "pdf")
    assert dict(await reader.files(pdf))["script.py"] == b"print('PDF')"

    with monkeypatch.context() as offline:

        def unavailable(*args):
            raise OSError("bucket offline")

        offline.setattr(writer.objects, "upload", unavailable)
        with pytest.raises(OSError, match="bucket offline"):
            async with writer.mutation():
                await env.agents["source"].workspace.aupload_many(
                    [("SOUL.md", b"unpublished draft")]
                )
    assert writer.repo.head(env.admin)["manifest_sha256"] == first_head["manifest_sha256"]

    with pytest.raises(SourceConflict, match="executor_fenced"):
        async with writer.mutation():
            with env.pool.transaction() as conn:
                conn.execute(
                    "UPDATE execution_placements SET state='frozen' WHERE agent_id='source'"
                )
    assert writer.repo.head(env.admin)["manifest_sha256"] == first_head["manifest_sha256"]
    assert (await reader.publication.current())[0] == published[0]

    digest = pdf["_published_files"][0]["sha256"]
    (reader.publication.root / digest).chmod(0o600)
    (reader.publication.root / digest).unlink()
    bucket.data["source/sha256/" + digest] = b"wrong bytes"
    reader.publication = SourcePublication(reader, shared=True)
    with pytest.raises(MossworkError, match="resource_snapshot_unavailable"):
        await reader.publication.current()
    await reader.drain()
