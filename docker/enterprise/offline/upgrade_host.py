"""Run a fixed upgrade operation with this host's signed installation material."""

import json
import os
import sys
from pathlib import Path

from provisioning import config, material, require
from render import pg_connection


def main():
    action, site, bundle, source, batch, roles = sys.argv[1:]
    settings = config(Path("/installed.env"))
    require(settings["SITE_ID"] == site, "Wrong upgrade site")
    os.environ["MOSSWORK_WORKER_URLS"] = json.dumps(
        {name: f"http://{node['ip']}:{node['port']}" for name, node in settings["WORKERS"].items()}
    )
    # Credentials never cross host boundaries or appear on the command line.
    for target in roles.split(","):
        value = material(settings, target)
        for purpose, field in (("business", "db"), ("communication", "im_db")):
            if field in value or purpose + "_pg" in value:
                env, _ = pg_connection(settings, value, Path("/run/secrets"), purpose)
                os.environ.update(env)
    args = [action, "--site", site, "--batch", batch]
    if action == "validate":
        return
    if action in ("preflight", "volumes", "dump"):
        script = "upgrade_database.py"
        if action == "dump":
            args[0] = "backup"
        args.extend(["--output", "/backup"])
    else:
        script = "upgrade_sync.py"
        args.extend(
            [
                "--roles",
                roles,
                "--bundle",
                bundle,
                "--source",
                source,
                "--workers",
                ",".join(sorted(settings["WORKERS"])),
                "--pg-mode",
                settings["PG_MODE"],
            ]
        )
    os.execv(sys.executable, [sys.executable, "-u", str(Path(__file__).with_name(script)), *args])


if __name__ == "__main__":
    main()
