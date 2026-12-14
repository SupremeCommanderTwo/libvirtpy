"""Shared minimal AF_UNIX SCM_RIGHTS RPC server for FD-passing tests."""

import socket
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from libvirtpy.rpc import xdr
from libvirtpy.rpc._fds import close_fds, recvmsg_fds
from libvirtpy.rpc.protocol import types

HEADER = xdr.StructType(types.VirNetMessageHeader)

type FdDispatch = Callable[
    [socket.socket, types.VirNetMessageHeader, bytes, list[int]], None
]


def encode_reply_packet(
    serial: int,
    procedure: Any,
    result: Any = None,
    *,
    packet_type: types.VirNetMessageType = types.VirNetMessageType.REPLY,
    fds_count: int | None = None,
) -> bytes:
    """Encode a framed libvirt reply packet (optionally ``REPLY_WITH_FDS``)."""
    header = types.VirNetMessageHeader(
        prog=types.REMOTE_PROGRAM,
        vers=types.REMOTE_PROTOCOL_VERSION,
        proc=procedure.number,
        type=packet_type,
        serial=serial,
        status=types.VirNetMessageStatus.OK,
    )
    body = xdr.encode(HEADER, header)
    if fds_count is not None:
        body += xdr.encode(xdr.UINT, fds_count)

    if procedure.ret is not None and result is not None:
        body += xdr.encode(xdr.StructType(procedure.ret), result)

    return xdr.encode(xdr.UINT, len(body) + 4) + body


class UnixFdTestServer:
    """Threaded AF_UNIX RPC test server that extracts ``CALL_WITH_FDS`` FDs."""

    def __init__(self, sock_path: Path, dispatch: FdDispatch) -> None:
        self.sock_path = sock_path
        self._dispatch = dispatch
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(sock_path))
        self._sock.listen(4)
        self._stop = False
        self._peers: list[socket.socket] = []
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def track_peer(self, sock: socket.socket) -> socket.socket:
        """Keep a socketpair endpoint open until ``close()``."""
        self._peers.append(sock)
        return sock

    def close(self) -> None:
        """Stop the server thread and close listening and peer sockets."""
        self._stop = True
        self._sock.close()
        self._thread.join(timeout=1.0)
        for peer in self._peers:
            peer.close()

    def _accept_loop(self) -> None:
        self._sock.settimeout(0.05)
        while not self._stop:
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break

            threading.Thread(
                target=self._serve_client, args=(conn,), daemon=True
            ).start()

    def _serve_client(self, conn: socket.socket) -> None:
        buf = bytearray()
        inbound_fds: list[int] = []
        with conn:
            conn.settimeout(0.2)
            while not self._stop:
                chunk, fds = self._read_chunk(conn)
                if not chunk:
                    close_fds(fds)
                    break

                buf.extend(chunk)
                inbound_fds.extend(fds)
                self._drain_packets(conn, buf, inbound_fds)

        close_fds(inbound_fds)

    def _read_chunk(self, conn: socket.socket) -> tuple[bytes, list[int]]:
        while not self._stop:
            try:
                return recvmsg_fds(conn, 65536)
            except TimeoutError:
                continue
            except OSError:
                return b"", []

        return b"", []

    def _drain_packets(
        self, conn: socket.socket, buf: bytearray, inbound_fds: list[int]
    ) -> None:
        while len(buf) >= 4:
            length = xdr.decode(xdr.UINT, bytes(buf[:4]))
            if len(buf) < length:
                break

            packet = bytes(buf[4:length])
            del buf[:length]
            decoder = xdr.Decoder(packet)
            header = HEADER.decode(decoder)
            passed: list[int] = []
            if header.type == types.VirNetMessageType.CALL_WITH_FDS:
                count = xdr.UINT.decode(decoder)
                passed = inbound_fds[:count]
                del inbound_fds[:count]

            payload = packet[len(packet) - decoder.remaining :]
            self._dispatch(conn, header, payload, passed)
