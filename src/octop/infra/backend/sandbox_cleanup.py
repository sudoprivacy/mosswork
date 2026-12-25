"""Reclaim idle Docker sandboxes left by replaced Compose monoliths."""

import logging
import re
import socket
from contextlib import closing
from typing import Any

from docker.client import DockerClient
from docker.errors import DockerException, NotFound
from requests.exceptions import RequestException

logger = logging.getLogger(__name__)
SITE = "mosswork.sandbox.compose"
OWNER = "mosswork.sandbox.owner"
_owner: dict[str, str] = {}


def owner_labels() -> dict[str, str]:
    return _owner.copy()


def _reclaim(client: Any, child: Any, site: str, current: str) -> None:
    labels = child.labels
    old = labels.get(OWNER, "")
    policy = labels.get("mosswork.isolation.policy", "")
    init = labels.get("mosswork.sandbox.init") == "1"
    if (
        labels.get(SITE) != site
        or old == current
        or not re.fullmatch("[0-9a-f]{64}", old)
        or not re.fullmatch("[0-9a-f]{64}", policy)
        or child.name != f"mosswork_private_{policy[:24]}" + ("_init" if init else "")
        or not labels.get("mosswork.agent.id")
        or "org.mosswork.node" in labels
    ):
        return
    try:
        previous = client.containers.get(old)
    except NotFound:
        pass
    else:
        if previous.status != "exited":
            return

    child.reload()
    if child.status == "running":
        if init or child.attrs["Config"]["Cmd"] != ["sleep", "infinity"]:
            return
        processes = child.top(ps_args="-eo pid,comm").get("Processes") or []
        if len(processes) != 1 or processes[0][-1] != "sleep":
            logger.warning("Skipping busy sandbox %s", child.name)
            return
        child.stop(timeout=1)
        child.reload()
    if child.status in {"created", "exited"}:
        child.remove(v=False, force=False)
        logger.info("Removed obsolete sandbox %s", child.name)


def prepare_monolith_sandboxes() -> None:
    """Tag new containers and sweep only the same Compose service and replica."""
    _owner.clear()
    hostname = socket.gethostname()
    if not re.fullmatch("[0-9a-f]{12,64}", hostname):
        return
    try:
        with closing(DockerClient.from_env(timeout=5)) as client:
            parent = client.containers.get(hostname)
            labels = parent.labels
            scope = [
                labels.get(f"com.docker.compose.{key}", "")
                for key in ("project", "service", "container-number")
            ]
            if (
                not all(scope)
                or labels.get("com.docker.compose.oneoff") != "False"
                or not parent.id.startswith(hostname)
                or parent.status != "running"
            ):
                return
            site = "/".join(scope)
            _owner.update({SITE: site, OWNER: parent.id})
            for child in client.containers.list(all=True, filters={"label": f"{SITE}={site}"}):
                try:
                    _reclaim(client, child, site, parent.id)
                except (DockerException, RequestException):
                    logger.warning("Cannot reclaim sandbox %s", child.id, exc_info=True)
    except (DockerException, RequestException):
        logger.warning("Could not check previous Compose sandboxes", exc_info=True)
