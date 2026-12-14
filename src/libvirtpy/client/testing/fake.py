"""The fake daemon: dispatch of requests to the actions of each area."""

from contextlib import suppress

from libvirtpy.client.testing._block import BlockActions
from libvirtpy.client.testing._common import (
    _PCI_DEVICE,
    Action,
    _check_against_protocol,
)
from libvirtpy.client.testing._domains import DomainActions
from libvirtpy.client.testing._migration import MigrationActions
from libvirtpy.client.testing._objects import ObjectActions
from libvirtpy.client.testing._storage import StorageActions
from libvirtpy.client.transport import Request
from libvirtpy.rpc.errors import (
    ErrorNumber,
    LibvirtError,
    NotSupportedError,
)
from libvirtpy.xml.nodedev import Device


class FakeLibvirt(
    DomainActions,
    BlockActions,
    MigrationActions,
    StorageActions,
    ObjectActions,
):
    """The fake daemon; also the sync ``Transport`` of a ``LibvirtClient``."""

    def __init__(self) -> None:
        """Create a daemon with no domains and one host device."""
        super().__init__()
        self.requests: list[Request] = []
        """Every request served, in order: handy to see what a client sent."""
        self._actions = self._build_actions()
        device = Device.from_xml(_PCI_DEVICE)
        self._devices[device.name] = device

    def call(self, request: Request) -> object:
        """Serve one request.

        :param request: the call to make.
        :returns: the reply.
        :raises LibvirtError: for the errors a real daemon would report.
        """
        self.requests.append(request)
        _check_against_protocol(request)
        action = self._actions.get(request.procedure)
        if action is None:
            raise NotSupportedError(
                f"the fake daemon does not know {request.procedure}",
                code=ErrorNumber.NO_SUPPORT,
            )
        self._current_fds = request.fds
        try:
            result = action(request.arguments)
        finally:
            self._current_fds = ()

        if request.procedure == "domain_open_graphics_fd" and not isinstance(
            result, int
        ):
            raise LibvirtError(
                "domain_open_graphics_fd failed to return fd",
                code=ErrorNumber.INTERNAL_ERROR,
            )
        return result

    def close(self) -> None:
        """Close the connection and any fake graphics sockets."""
        for sock in self._open_sockets:
            with suppress(OSError):
                sock.close()
        self._open_sockets.clear()

    def _build_actions(self) -> dict[str, Action]:
        return {
            **self._connection_actions(),
            **self._domain_actions(),
            **self._block_actions(),
            **self._migration_actions(),
            **self._snapshot_actions(),
            **self._network_actions(),
            **self._pool_actions(),
            **self._volume_actions(),
            **self._secret_actions(),
            **self._filter_actions(),
            **self._interface_actions(),
            **self._device_actions(),
        }
