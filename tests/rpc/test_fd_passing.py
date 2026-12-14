"""Tests for UNIX ``SCM_RIGHTS`` file descriptor passing in RPC framing & transports."""

import asyncio
import errno
import os
import socket
from collections.abc import Iterator
from pathlib import Path

import pytest

from libvirtpy.rpc import aio as rpc_aio
from libvirtpy.rpc import sync as rpc_sync
from libvirtpy.rpc import xdr
from libvirtpy.rpc._fds import close_fds, recvmsg_fds, sendmsg_fds
from libvirtpy.rpc.aio import AsyncRpc
from libvirtpy.rpc.errors import LibvirtError, NotSupportedError
from libvirtpy.rpc.options import ConnectionOptions
from libvirtpy.rpc.protocol import procedures, types
from libvirtpy.rpc.session import ConnectionLostError, ProtocolError, Session
from libvirtpy.rpc.sync import SocketStream, SyncRpc
from tests.helpers.unix_fd_server import HEADER, UnixFdTestServer, encode_reply_packet

_reply_packet = encode_reply_packet


def test_session_call_with_fds_encodes_count_and_checks_limit() -> None:
    session = Session()
    args = types.DomainOpenGraphicsFdArgs(
        dom=types.NonnullDomain(name="vm", uuid=b"\x01" * 16, id=1),
        idx=0,
        flags=0,
    )
    serial, packet = session.call(procedures.DOMAIN_OPEN_GRAPHICS_FD, args, fds=2)

    body = packet[4:]
    decoder = xdr.Decoder(body)
    header = HEADER.decode(decoder)
    num_fds = xdr.UINT.decode(decoder)
    decoded_args = xdr.StructType(types.DomainOpenGraphicsFdArgs).decode(decoder)
    assert serial == header.serial
    assert header.type == types.VirNetMessageType.CALL_WITH_FDS
    assert num_fds == 2
    assert decoded_args == args
    assert decoder.remaining == 0

    with pytest.raises(ProtocolError, match="cannot pass 33 file descriptors"):
        session.call(procedures.DOMAIN_OPEN_GRAPHICS_FD, args, fds=33)


def test_session_feed_reply_with_fds_delivers_and_cleans_up_on_error() -> None:
    session = Session()
    args = types.DomainOpenGraphicsFdArgs(
        dom=types.NonnullDomain(name="vm", uuid=b"\x01" * 16, id=1),
        idx=0,
        flags=0,
    )
    serial, _ = session.call(procedures.DOMAIN_OPEN_GRAPHICS_FD, args, fds=0)
    r1, w1 = os.pipe()
    try:
        packet = _reply_packet(
            serial,
            procedures.DOMAIN_OPEN_GRAPHICS_FD,
            None,
            packet_type=types.VirNetMessageType.REPLY_WITH_FDS,
            fds_count=2,
        )
        # Normal completion with exact count.
        events = session.feed(packet, fds=(r1, w1))
        assert len(events) == 1
        assert events[0].fds == (r1, w1)
    finally:
        close_fds([r1, w1])

    # Mismatched FD count triggers ProtocolError and closes inbound FDs.
    session2 = Session()
    serial2, _ = session2.call(procedures.DOMAIN_OPEN_GRAPHICS_FD, args, fds=0)
    r2, w2 = os.pipe()
    try:
        bad_packet = _reply_packet(
            serial2,
            procedures.DOMAIN_OPEN_GRAPHICS_FD,
            None,
            packet_type=types.VirNetMessageType.REPLY_WITH_FDS,
            fds_count=2,
        )
        with pytest.raises(ProtocolError, match="expected 2 file descriptors, got 1"):
            session2.feed(bad_packet, fds=(r2,))
        assert _is_closed(r2)
    finally:
        close_fds([w2])


def test_session_abandon_and_drain_fds_close_unclaimed_fds() -> None:
    session = Session()
    args = types.DomainOpenGraphicsFdArgs(
        dom=types.NonnullDomain(name="vm", uuid=b"\x01" * 16, id=1),
        idx=0,
        flags=0,
    )
    serial, _ = session.call(procedures.DOMAIN_OPEN_GRAPHICS_FD, args, fds=0)
    r_fd, w_fd = os.pipe()
    try:
        session.abandon(serial)
        packet = _reply_packet(
            serial,
            procedures.DOMAIN_OPEN_GRAPHICS_FD,
            None,
            packet_type=types.VirNetMessageType.REPLY_WITH_FDS,
            fds_count=1,
        )
        events = session.feed(packet, fds=(r_fd,))
        assert events == []
        assert _is_closed(r_fd)

        r2, w2 = os.pipe()
        try:
            session.feed(b"", fds=(r2,))
            session.drain_fds()
            assert _is_closed(r2)
        finally:
            close_fds([w2])
    finally:
        close_fds([w_fd])


def _is_closed(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError as exc:
        return exc.errno == errno.EBADF
    return False


def test_sendmsg_and_recvmsg_fds_roundtrip() -> None:
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    r_pipe, w_pipe = os.pipe()
    try:
        os.write(w_pipe, b"hello-fd")
        os.close(w_pipe)
        w_pipe = -1

        sendmsg_fds(left, b"pkt", [r_pipe])
        data, received = recvmsg_fds(right, 64)
        assert data == b"pkt"
        assert len(received) == 1
        try:
            assert os.read(received[0], 16) == b"hello-fd"
        finally:
            close_fds(received)
    finally:
        if w_pipe >= 0:
            os.close(w_pipe)
        os.close(r_pipe)
        left.close()
        right.close()


class _UnixFdEchoServer:
    """Minimal UNIX socket libvirt echo server built on ``UnixFdTestServer``."""

    def __init__(self, sock_path: Path) -> None:
        self.received_data: list[bytes] = []
        self._server = UnixFdTestServer(sock_path, self._dispatch)
        self.sock_path = sock_path

    def _dispatch(
        self,
        conn: socket.socket,
        header: types.VirNetMessageHeader,
        _payload: bytes,
        passed_fds: list[int],
    ) -> None:
        if header.proc == procedures.DOMAIN_OPEN_GRAPHICS.number:
            try:
                for fd in passed_fds:
                    self.received_data.append(os.read(fd, 64))
            finally:
                close_fds(passed_fds)

            conn.sendall(
                encode_reply_packet(header.serial, procedures.DOMAIN_OPEN_GRAPHICS)
            )
            return

        if header.proc == procedures.DOMAIN_OPEN_GRAPHICS_FD.number:
            close_fds(passed_fds)
            a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            self._server.track_peer(a)
            b_fd = b.detach()
            try:
                a.sendall(b"spice-ready")
                reply = encode_reply_packet(
                    header.serial,
                    procedures.DOMAIN_OPEN_GRAPHICS_FD,
                    packet_type=types.VirNetMessageType.REPLY_WITH_FDS,
                    fds_count=1,
                )
                sendmsg_fds(conn, reply, [b_fd])
            finally:
                os.close(b_fd)
            return

        close_fds(passed_fds)
        conn.sendall(
            encode_reply_packet(header.serial, procedures.PROCEDURES[header.proc])
        )

    def close(self) -> None:
        self._server.close()


@pytest.fixture
def unix_fd_server(tmp_path: Path) -> Iterator[_UnixFdEchoServer]:
    server = _UnixFdEchoServer(tmp_path / "fd-test.sock")
    try:
        yield server
    finally:
        server.close()


def test_sync_rpc_fd_passing_over_unix_socket(
    unix_fd_server: _UnixFdEchoServer,
) -> None:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(str(unix_fd_server.sock_path))
    stream = SocketStream(sock)
    rpc = SyncRpc(stream, ConnectionOptions(keepalive_interval=None))
    r_pipe, w_pipe = os.pipe()
    try:
        os.write(w_pipe, b"from-sync-client")
        os.close(w_pipe)
        w_pipe = -1

        dom = types.NonnullDomain(name="vm", uuid=b"\x01" * 16, id=1)
        rpc.call(
            procedures.DOMAIN_OPEN_GRAPHICS,
            types.DomainOpenGraphicsArgs(dom=dom, idx=0, flags=0),
            fds=(r_pipe,),
        )
        assert unix_fd_server.received_data == [b"from-sync-client"]

        result, fds = rpc.call(
            procedures.DOMAIN_OPEN_GRAPHICS_FD,
            types.DomainOpenGraphicsFdArgs(dom=dom, idx=0, flags=0),
            return_fds=True,
        )
        assert result is None
        assert len(fds) == 1
        try:
            assert os.read(fds[0], 32) == b"spice-ready"
        finally:
            close_fds(fds)
    finally:
        if w_pipe >= 0:
            os.close(w_pipe)
        os.close(r_pipe)
        rpc.close()


def test_async_rpc_fd_passing_over_unix_socket(
    unix_fd_server: _UnixFdEchoServer,
) -> None:
    async def run() -> None:
        rpc = await AsyncRpc.connect_unix(
            unix_fd_server.sock_path, ConnectionOptions(keepalive_interval=None)
        )
        r_pipe, w_pipe = os.pipe()
        try:
            os.write(w_pipe, b"from-async-client")
            os.close(w_pipe)
            w_pipe = -1

            dom = types.NonnullDomain(name="vm", uuid=b"\x01" * 16, id=1)
            await rpc.call(
                procedures.DOMAIN_OPEN_GRAPHICS,
                types.DomainOpenGraphicsArgs(dom=dom, idx=0, flags=0),
                fds=(r_pipe,),
            )
            assert unix_fd_server.received_data == [b"from-async-client"]

            result, fds = await rpc.call(
                procedures.DOMAIN_OPEN_GRAPHICS_FD,
                types.DomainOpenGraphicsFdArgs(dom=dom, idx=0, flags=0),
                return_fds=True,
            )
            assert result is None
            assert len(fds) == 1
            try:
                assert os.read(fds[0], 32) == b"spice-ready"
            finally:
                close_fds(fds)
        finally:
            if w_pipe >= 0:
                os.close(w_pipe)
            os.close(r_pipe)
            await rpc.close()

    asyncio.run(run())


def test_non_unix_rpc_rejects_fd_passing() -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    client_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client_sock.connect(listener.getsockname())
    accepted, _ = listener.accept()
    listener.close()

    tcp_stream = SocketStream(client_sock)
    rpc = SyncRpc(tcp_stream, ConnectionOptions(keepalive_interval=None))
    r_fd, w_fd = os.pipe()
    try:
        dom = types.NonnullDomain(name="vm", uuid=b"\x01" * 16, id=1)
        with pytest.raises(NotSupportedError, match="UNIX socket"):
            rpc.call(
                procedures.DOMAIN_OPEN_GRAPHICS,
                types.DomainOpenGraphicsArgs(dom=dom, idx=0, flags=0),
                fds=(r_fd,),
            )
        with pytest.raises(NotSupportedError, match="UNIX socket"):
            rpc.call(
                procedures.DOMAIN_OPEN_GRAPHICS_FD,
                types.DomainOpenGraphicsFdArgs(dom=dom, idx=0, flags=0),
                return_fds=True,
            )
    finally:
        close_fds([r_fd, w_fd])
        rpc.close()
        accepted.close()


def test_sync_and_async_rpc_error_or_unused_fds_close_received_fds(
    tmp_path: Path,
) -> None:
    def dispatch(
        conn: socket.socket,
        header: types.VirNetMessageHeader,
        _payload: bytes,
        passed_fds: list[int],
    ) -> None:
        close_fds(passed_fds)
        a, b = os.pipe()
        os.close(a)
        proc = procedures.PROCEDURES[header.proc]
        if proc is procedures.DOMAIN_OPEN_GRAPHICS_FD:
            reply = _reply_packet(
                header.serial,
                proc,
                types.Error(
                    code=1,
                    domain=1,
                    message="denied",
                    level=2,
                    dom=None,
                    str1=None,
                    str2=None,
                    str3=None,
                    int1=0,
                    int2=0,
                    net=None,
                ),
                packet_type=types.VirNetMessageType.REPLY_WITH_FDS,
                fds_count=1,
            )
            # Build error-status header manually via xdr
            err_hdr = types.VirNetMessageHeader(
                prog=types.REMOTE_PROGRAM,
                vers=types.REMOTE_PROTOCOL_VERSION,
                proc=proc.number,
                type=types.VirNetMessageType.REPLY_WITH_FDS,
                serial=header.serial,
                status=types.VirNetMessageStatus.ERROR,
            )
            err_obj = types.Error(
                code=1,
                domain=1,
                message="denied",
                level=2,
                dom=None,
                str1=None,
                str2=None,
                str3=None,
                int1=0,
                int2=0,
                net=None,
            )
            body = (
                xdr.encode(HEADER, err_hdr)
                + xdr.encode(xdr.UINT, 1)
                + xdr.encode(xdr.StructType(types.Error), err_obj)
            )
            reply = xdr.encode(xdr.UINT, len(body) + 4) + body
            sendmsg_fds(conn, reply, [b])
            os.close(b)
            return

        # DOMAIN_OPEN_GRAPHICS with return_fds=False but server still sends 1 FD.
        ok_reply = _reply_packet(
            header.serial,
            proc,
            None,
            packet_type=types.VirNetMessageType.REPLY_WITH_FDS,
            fds_count=1,
        )
        sendmsg_fds(conn, ok_reply, [b])
        os.close(b)

    server = UnixFdTestServer(tmp_path / "fd-cleanup.sock", dispatch)
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(str(server.sock_path))
        dom = types.NonnullDomain(name="vm", uuid=b"\x01" * 16, id=1)
        with SyncRpc(
            SocketStream(sock), ConnectionOptions(keepalive_interval=None)
        ) as rpc:
            # Unused returned FD is closed cleanly.
            rpc.call(
                procedures.DOMAIN_OPEN_GRAPHICS,
                types.DomainOpenGraphicsArgs(dom=dom, idx=0, flags=0),
                return_fds=False,
            )
            # Server error closes attached FD and raises LibvirtError.
            with pytest.raises(LibvirtError, match="denied"):
                rpc.call(
                    procedures.DOMAIN_OPEN_GRAPHICS_FD,
                    types.DomainOpenGraphicsFdArgs(dom=dom, idx=0, flags=0),
                    return_fds=True,
                )

        async def run_async() -> None:
            rpc = await AsyncRpc.connect_unix(
                server.sock_path, ConnectionOptions(keepalive_interval=None)
            )
            try:
                await rpc.call(
                    procedures.DOMAIN_OPEN_GRAPHICS,
                    types.DomainOpenGraphicsArgs(dom=dom, idx=0, flags=0),
                    return_fds=False,
                )
                with pytest.raises(LibvirtError, match="denied"):
                    await rpc.call(
                        procedures.DOMAIN_OPEN_GRAPHICS_FD,
                        types.DomainOpenGraphicsFdArgs(dom=dom, idx=0, flags=0),
                        return_fds=True,
                    )
            finally:
                await rpc.close()

        asyncio.run(run_async())
    finally:
        server.close()


def test_partial_sendmsg_blocking_and_closed_channel_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    r_fd, w_fd = os.pipe()
    calls = 0

    def fake_sendmsg(_sock: socket.socket, _data: bytes, _fds: object) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            return 2
        raise BlockingIOError

    try:
        monkeypatch.setattr(rpc_sync, "sendmsg_fds", fake_sendmsg)
        stream = SocketStream(left)
        stream.send_with_fds(b"abcdef", [r_fd])
        assert right.recv(16) == b"cdef"
    finally:
        close_fds([r_fd, w_fd])
        left.close()
        right.close()

    async def run_async_channel() -> None:
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        a.setblocking(False)
        attempts = 0

        def partial_after_block(
            _sock: socket.socket, _data: bytes, _fds: object
        ) -> int:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise BlockingIOError
            return 2

        try:
            monkeypatch.setattr(rpc_aio, "sendmsg_fds", partial_after_block)
            channel = rpc_aio._UnixChannel(a)
            p_r, p_w = os.pipe()
            try:
                await channel.write_with_fds(b"123456", [p_r])
                assert b.recv(16) == b"3456"
                await channel.close()
                await channel.close()
                with pytest.raises(ConnectionLostError):
                    await channel._wait_io(asyncio.get_running_loop(), read=True)
            finally:
                close_fds([p_r, p_w])
        finally:
            a.close()
            b.close()

    asyncio.run(run_async_channel())

    # Verify _StreamChannel rejects FDs directly as well.
    async def run_stream_channel() -> None:
        class _DummyWriter:
            def write(self, _d: bytes) -> None:
                pass

            async def drain(self) -> None:
                pass

            def close(self) -> None:
                pass

            async def wait_closed(self) -> None:
                pass

        sc = rpc_aio._StreamChannel(asyncio.StreamReader(), _DummyWriter(), None)  # type: ignore[arg-type]
        with pytest.raises(NotSupportedError, match="UNIX socket"):
            await sc.write_with_fds(b"x", [1])

    asyncio.run(run_stream_channel())


def test_unix_channel_close_wakes_pending_waiters() -> None:
    async def run() -> None:
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        a.setblocking(False)
        channel = rpc_aio._UnixChannel(a)
        try:
            task = asyncio.create_task(channel.read_with_fds())
            await asyncio.sleep(0.02)
            await channel.close()
            with pytest.raises(ConnectionLostError, match="closed"):
                await asyncio.wait_for(task, 1.0)
        finally:
            await channel.close()
            b.close()

    asyncio.run(run())
