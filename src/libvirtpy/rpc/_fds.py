"""Helpers for passing file descriptors over UNIX sockets (``SCM_RIGHTS``)."""

import array
import contextlib
import os
import socket
from collections.abc import Iterable, Sequence

from libvirtpy.rpc.errors import ErrorNumber, NotSupportedError
from libvirtpy.rpc.protocol import types

__all__ = [
    "close_fds",
    "recvmsg_fds",
    "require_unix_fd_support",
    "sendmsg_fds",
    "tail_after_sendmsg",
]

_FD_ITEM_SIZE = array.array("i").itemsize
_CMSG_SPACE = socket.CMSG_SPACE(types.VIR_NET_MESSAGE_NUM_FDS_MAX * _FD_ITEM_SIZE)
_MSG_CMSG_CLOEXEC = getattr(socket, "MSG_CMSG_CLOEXEC", 0)


def require_unix_fd_support(supported: bool) -> None:
    """Ensure the transport carries ``SCM_RIGHTS`` file descriptors.

    :param supported: whether the underlying transport supports FDs.
    :raises NotSupportedError: if ``supported`` is false.
    """
    if not supported:
        raise NotSupportedError(
            "file descriptor passing requires a UNIX socket",
            code=ErrorNumber.NO_SUPPORT,
        )


def tail_after_sendmsg(sent: int, data: bytes) -> bytes:
    """Validate ``sendmsg_fds`` progress and return unsent trailing bytes.

    :param sent: byte count returned by ``sendmsg``.
    :param data: original message bytes.
    :returns: remaining unsent bytes (empty when all bytes were written).
    :raises OSError: if the peer closed before any byte was written.
    """
    if sent == 0:
        raise BrokenPipeError("the daemon closed the connection")

    if sent < len(data):
        return data[sent:]

    return b""


def close_fds(fds: Iterable[int]) -> None:
    """Close every file descriptor in ``fds``, ignoring already-closed ones.

    :param fds: file descriptors to close.
    """
    for fd in fds:
        with contextlib.suppress(OSError):
            os.close(fd)


def sendmsg_fds(sock: socket.socket, data: bytes, fds: Sequence[int]) -> int:
    """Send ``data`` along with ancillary ``fds`` over a connected UNIX socket.

    :param sock: connected ``AF_UNIX`` stream socket.
    :param data: message bytes to accompany the descriptors.
    :param fds: file descriptors to send.
    :returns: number of bytes from ``data`` written.
    """
    packed = array.array("i", fds)
    return sock.sendmsg([data], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, packed)])


def recvmsg_fds(sock: socket.socket, size: int) -> tuple[bytes, list[int]]:
    """Receive up to ``size`` bytes and any ``SCM_RIGHTS`` file descriptors.

    :param sock: connected ``AF_UNIX`` stream socket.
    :param size: maximum payload bytes to read.
    :returns: ``(data, fds)`` received from the socket.
    """
    data, ancillary, _flags, _address = sock.recvmsg(
        size, _CMSG_SPACE, _MSG_CMSG_CLOEXEC
    )
    fds: list[int] = []
    for level, cmsg_type, cmsg_data in ancillary:
        if level != socket.SOL_SOCKET or cmsg_type != socket.SCM_RIGHTS:
            continue

        arr = array.array("i")
        usable = len(cmsg_data) - (len(cmsg_data) % _FD_ITEM_SIZE)
        arr.frombytes(cmsg_data[:usable])
        fds.extend(arr)

    if _MSG_CMSG_CLOEXEC == 0:
        for fd in fds:
            with contextlib.suppress(OSError):
                os.set_inheritable(fd, False)

    return data, fds
