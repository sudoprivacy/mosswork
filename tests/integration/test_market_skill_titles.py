from __future__ import annotations

import re

from tests.support.app import mosswork_client
from tests.support.auth import auth_header, bootstrap_admin, create_agent, seed_openai_provider


async def test_all_bundled_market_skills_keep_chinese_titles_after_install(
    tmp_mosswork_home, full_skillhub_snapshot
):
    async with mosswork_client(tmp_mosswork_home, patch_llm=False) as (client, _):
        await bootstrap_admin(client, tmp_mosswork_home)
        auth = await auth_header(client)
        zh = {**auth, "Accept-Language": "zh-CN"}
        en = {**auth, "Accept-Language": "en"}
        await seed_openai_provider(client, auth)
        agent = await create_agent(client, auth)

        resources = {}
        offset = 0
        while True:
            response = await client.get(
                "/api/market/resources", headers=zh, params={"offset": offset}
            )
            response.raise_for_status()
            page = response.json()
            if not page:
                break
            for resource in page:
                if resource["kind"] == "skill":
                    resources[resource["resource_id"]] = resource
            offset += len(page)

        verified = set()
        offset = 0
        while offset is not None:
            response = await client.get(
                "/api/skill-packages/market", headers=zh, params={"offset": offset, "limit": 30}
            )
            response.raise_for_status()
            page = response.json()
            # Install in English so reading an existing package in Chinese must
            # resolve its release independently of the installing user's locale.
            mounted = {}
            for card in page["items"]:
                rid = card["resource_id"]
                assert rid not in verified
                resource = resources[rid]
                slug, title = resource["slug"], resource["name"]
                assert card["name"] == title and re.search(r"[\u3400-\u9fff]", title), rid
                route = f"/api/skill-packages/market/{card['version_id']}"
                installed = await client.post(route + "/install", headers=en, json={"name": rid})
                installed.raise_for_status()
                package = installed.json()["package"]["id"]
                listing = await client.get(f"/api/skill-packages/{package}/skills", headers=zh)
                listing.raise_for_status()
                assert next(s["name"] for s in listing.json() if s["slug"] == slug) == title, rid
                mounted[package] = (slug, title)
                verified.add(rid)
                if rid == "skillhub-skill-04-text-to-image":
                    for headers, expected in [(en, "04 Text To Image"), (zh, title)]:
                        detail = await client.get(route, headers=headers)
                        detail.raise_for_status()
                        assert detail.json()["name"] == expected
                        detail = await client.get(
                            f"/api/skill-packages/{package}/skills/{slug}", headers=headers
                        )
                        detail.raise_for_status()
                        assert detail.json()["name"] == expected
            mount = await client.put(
                f"/api/agents/{agent}/skill-packages",
                headers=zh,
                json={"package_ids": list(mounted)},
            )
            mount.raise_for_status()
            listed = await client.get(f"/api/agents/{agent}/skills", headers=zh)
            listed.raise_for_status()
            choices = {
                (s["package_id"], s["slug"]): s["name"]
                for s in listed.json()
                if s["kind"] == "package" and s["enabled"]
            }
            for package, (slug, title) in mounted.items():
                assert choices[package, slug] == title
            offset = page["next_offset"]
        assert len(verified) >= 2657
        assert verified == set(resources)
