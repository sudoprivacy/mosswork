"""Read enforced policy through the original owner's controller connection."""

from __future__ import annotations

import copy
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .cohost import PublishedCohostExecution
from .context import HostBinding, HostUnavailable
from .sdk import ControllerSdkConnection


@dataclass(frozen=True, repr=False, slots=True)
class ManagedEgressAdmission:
    """Use the deployed policy authority and the same SDK used for native effects."""

    binding: HostBinding
    connection: ControllerSdkConnection
    model_mount: str
    read_current_policy: Callable[[], Awaitable[dict[str, object]]]

    async def __call__(self, binding: HostBinding, _execution: PublishedCohostExecution) -> None:
        # CohostRuntimeHost checks the exact execution/channel around this read.
        if binding != self.binding:
            raise PermissionError("Egress policy belongs to another host binding")
        desired = copy.deepcopy(await self.read_current_policy())
        await self.connection.assert_egress_policy(self.model_mount, desired)
        if await self.read_current_policy() != desired:
            raise HostUnavailable("Egress policy changed during admission")
