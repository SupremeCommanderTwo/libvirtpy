"""Integration tests for client FD-passing operations over real UNIX & TCP sockets."""

import asyncio
import os
import socket
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from libvirtpy.client import AsyncLibvirtClient, LibvirtClient
from libvirtpy.client.transport import Handle
from libvirtpy.client.wire import WireTransport, unwrap_fd_reply
from libvirtpy.client.wire_aio import AsyncWireTransport
from libvirtpy.rpc import xdr
from libvirtpy.rpc._fds import close_fds, sendmsg_fds
from libvirtpy.rpc.errors import NotSupportedError
from libvirtpy.rpc.options import ConnectionOptions
from libvirtpy.rpc.protocol import procedures, types
from libvirtpy.rpc.session import ProtocolError
from libvirtpy.rpc.uri import parse_uri
from tests.helpers.unix_fd_server import HEADER, UnixFdTestServer, encode_reply_packet

VM_UUID = uuid.UUID("11111111-2222-3333-4444-555555555555").bytes
VM_DOM = types.NonnullDomain(name="fd-vm", uuid=VM_UUID, id=7)


class _UnixDomainDaemon:
    """Fake UNIX socket daemon implementing FD-passing procedures."""

    def __init__(self, sock_path: Path) -> None:
        self.received_payloads: list[bytes] = []
        self.associated: list[tuple[str, int]] = []
        self._server = UnixFdTestServer(sock_path, self._handle_packet)

    def _handle_packet(
        self,
        conn: socket.socket,
        header: types.VirNetMessageHeader,
        payload: bytes,
        passed_fds: list[int],
    ) -> None:
        proc = procedures.PROCEDURES[header.proc]
        if proc is procedures.AUTH_LIST:
            close_fds(passed_fds)
            conn.sendall(
                encode_reply_packet(
                    header.serial,
                    proc,
                    types.AuthListRet(types=[types.AuthType.NONE]),
                )
            )
            return

        if proc is procedures.DOMAIN_LOOKUP_BY_NAME:
            close_fds(passed_fds)
            conn.sendall(
                encode_reply_packet(
                    header.serial, proc, types.DomainLookupByNameRet(dom=VM_DOM)
                )
            )
            return

        if proc is procedures.DOMAIN_OPEN_GRAPHICS:
            try:
                for fd in passed_fds:
                    self.received_payloads.append(os.read(fd, 64))
            finally:
                close_fds(passed_fds)
            conn.sendall(encode_reply_packet(header.serial, proc))
            return

        if proc is procedures.DOMAIN_FD_ASSOCIATE:
            assert proc.args is not None
            args = xdr.decode(xdr.StructType(proc.args), payload)
            assert isinstance(args, types.DomainFdAssociateArgs)
            self.associated.append((args.name, len(passed_fds)))
            try:
                for fd in passed_fds:
                    self.received_payloads.append(os.read(fd, 64))
            finally:
                close_fds(passed_fds)
            conn.sendall(encode_reply_packet(header.serial, proc))
            return

        if proc is procedures.DOMAIN_OPEN_GRAPHICS_FD:
            close_fds(passed_fds)
            server_end, client_end = socket.socketpair(
                socket.AF_UNIX, socket.SOCK_STREAM
            )
            self._server.track_peer(server_end)
            client_fd = client_end.detach()
            try:
                server_end.sendall(b"rfb-banner")
                reply = encode_reply_packet(
                    header.serial,
                    proc,
                    packet_type=types.VirNetMessageType.REPLY_WITH_FDS,
                    fds_count=1,
                )
                sendmsg_fds(conn, reply, [client_fd])
            finally:
                os.close(client_fd)
            return

        close_fds(passed_fds)
        conn.sendall(encode_reply_packet(header.serial, proc))

    def close(self) -> None:
        self._server.close()


@pytest.fixture
def unix_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_UnixDomainDaemon]:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    sock_dir = tmp_path / "libvirt"
    sock_dir.mkdir()
    server = _UnixDomainDaemon(sock_dir / "virtqemud-sock")
    try:
        yield server
    finally:
        server.close()


def test_sync_client_fd_operations_over_unix_socket(
    unix_daemon: _UnixDomainDaemon,
) -> None:
    transport = WireTransport(
        parse_uri("qemu:///session"),
        options=ConnectionOptions(keepalive_interval=None),
    )
    with LibvirtClient(transport) as client:
        r1, w1 = os.pipe()
        r2, w2 = os.pipe()
        try:
            os.write(w1, b"gfx-fd")
            os.close(w1)
            w1 = -1
            client.open_domain_graphics("fd-vm", 0, r1)

            os.write(w2, b"assoc-fd")
            os.close(w2)
            w2 = -1
            client.associate_domain_fd("fd-vm", "backing", [r2])

            assert unix_daemon.received_payloads == [b"gfx-fd", b"assoc-fd"]
            assert unix_daemon.associated == [("backing", 1)]

            gfx_fd = client.open_domain_graphics_fd("fd-vm", 0)
            try:
                assert os.read(gfx_fd, 32) == b"rfb-banner"
            finally:
                os.close(gfx_fd)
        finally:
            if w1 >= 0:
                os.close(w1)
            if w2 >= 0:
                os.close(w2)
            close_fds([r1, r2])


def test_async_client_fd_operations_over_unix_socket(
    unix_daemon: _UnixDomainDaemon,
) -> None:
    async def run() -> None:
        transport = AsyncWireTransport(
            parse_uri("qemu:///session"),
            options=ConnectionOptions(keepalive_interval=None),
        )
        async with AsyncLibvirtClient(transport) as client:
            r1, w1 = os.pipe()
            r2, w2 = os.pipe()
            try:
                os.write(w1, b"async-gfx")
                os.close(w1)
                w1 = -1
                await client.open_domain_graphics("fd-vm", 0, r1)

                os.write(w2, b"async-assoc")
                os.close(w2)
                w2 = -1
                await client.associate_domain_fd("fd-vm", "disks", [r2])

                assert unix_daemon.received_payloads == [b"async-gfx", b"async-assoc"]
                assert unix_daemon.associated == [("disks", 1)]

                gfx_fd = await client.open_domain_graphics_fd("fd-vm", 0)
                try:
                    assert os.read(gfx_fd, 32) == b"rfb-banner"
                finally:
                    os.close(gfx_fd)
            finally:
                if w1 >= 0:
                    os.close(w1)
                if w2 >= 0:
                    os.close(w2)
                close_fds([r1, r2])

    asyncio.run(run())


def test_async_client_rejects_fd_passing_over_tcp() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(2)
    port = server.getsockname()[1]
    stop = False

    def serve() -> None:
        server.settimeout(0.05)
        while not stop:
            try:
                conn, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(0.1)
                buf = bytearray()
                while not stop:
                    try:
                        chunk = conn.recv(4096)
                    except TimeoutError:
                        continue
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf.extend(chunk)
                    while len(buf) >= 4:
                        size = xdr.decode(xdr.UINT, bytes(buf[:4]))
                        if len(buf) < size:
                            break
                        pkt = bytes(buf[4:size])
                        del buf[:size]
                        decoder = xdr.Decoder(pkt)
                        header = HEADER.decode(decoder)
                        proc = procedures.PROCEDURES[header.proc]
                        res: Any = None
                        if proc is procedures.AUTH_LIST:
                            res = types.AuthListRet(types=[types.AuthType.NONE])
                        elif proc is procedures.DOMAIN_LOOKUP_BY_NAME:
                            res = types.DomainLookupByNameRet(dom=VM_DOM)
                        conn.sendall(encode_reply_packet(header.serial, proc, res))

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    async def run() -> None:
        target = parse_uri(f"qemu+tcp://127.0.0.1:{port}/system")
        transport = AsyncWireTransport(
            target, options=ConnectionOptions(keepalive_interval=None)
        )
        async with AsyncLibvirtClient(transport) as client:
            with pytest.raises(NotSupportedError, match="UNIX socket"):
                await client.open_domain_graphics_fd("fd-vm", 0)

    try:
        asyncio.run(run())
    finally:
        stop = True
        server.close()
        thread.join(timeout=1.0)


def test_unwrap_fd_reply_edge_cases() -> None:
    r1, w1 = os.pipe()
    r2, w2 = os.pipe()
    try:
        with pytest.raises(ProtocolError, match="expected 1 file descriptor, got 2"):
            unwrap_fd_reply(procedures.DOMAIN_OPEN_GRAPHICS_FD, None, (r1, w1))

        ret_struct = types.DomainCreateWithFilesRet(dom=VM_DOM)
        converted, fds = cast(
            tuple[Handle, tuple[int, ...]],
            unwrap_fd_reply(procedures.DOMAIN_CREATE_WITH_FILES, ret_struct, (r2,)),
        )
        assert converted.name == "fd-vm"
        assert fds == (r2,)
    finally:
        close_fds([r1, w1, r2, w2])
