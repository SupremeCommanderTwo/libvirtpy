"""An asyncio connection to one libvirt daemon socket.

A background task reads replies, so many calls may be in flight at once; each
caller awaits the future of its own serial.
"""

import asyncio
import contextlib
import socket
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol, TypeVar

from libvirtpy.rpc._fds import (
    close_fds,
    recvmsg_fds,
    require_unix_fd_support,
    sendmsg_fds,
    tail_after_sendmsg,
)
from libvirtpy.rpc.options import ConnectionOptions
from libvirtpy.rpc.procedure import Procedure
from libvirtpy.rpc.session import (
    CallTimeoutError,
    Completed,
    ConnectionLostError,
    ProtocolError,
    ServerEvent,
    Session,
    StreamEvent,
)

__all__ = ["AsyncRpc"]

RECEIVE_SIZE = 65536


class StreamSink(Protocol):
    """Where the data of an open stream is delivered."""

    serial: int

    def deliver(self, event: StreamEvent) -> None:
        """Receive what the connection read for the stream.

        :param event: the data, the end, or the error.
        """


OnResult = Callable[[Any], None]
EventListener = Callable[[ServerEvent], None]
SelfT = TypeVar("SelfT", bound="AsyncRpc")


class _AsyncChannel(Protocol):
    """Low-level async byte (and optional FD) transport behind ``AsyncRpc``."""

    @property
    def supports_fds(self) -> bool:
        """Whether ``SCM_RIGHTS`` file descriptor passing is supported."""

    async def read_with_fds(self) -> tuple[bytes, list[int]]:
        """Read bytes and any ancillary file descriptors."""

    async def write_with_fds(self, data: bytes, fds: Sequence[int] = ()) -> None:
        """Write ``data`` and optional file descriptors to the daemon.

        :param data: framed RPC packet bytes.
        :param fds: outbound file descriptors to pass with ``SCM_RIGHTS``.
        """

    async def close(self) -> None:
        """Close the underlying transport."""


class _StreamChannel:
    """``_AsyncChannel`` over an ``asyncio`` ``StreamReader`` / ``StreamWriter``."""

    supports_fds = False

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        on_close: Callable[[], Awaitable[None]] | None,
    ) -> None:
        """Wrap an asyncio stream pair.

        :param reader: incoming byte stream.
        :param writer: outgoing byte stream.
        :param on_close: optional cleanup coroutine (e.g. terminating ``ssh``).
        """
        self._reader = reader
        self._writer = writer
        self._on_close = on_close

    async def read_with_fds(self) -> tuple[bytes, list[int]]:
        """Read bytes from the stream; never returns FDs.

        :returns: ``(data, [])``.
        """
        return await self._reader.read(RECEIVE_SIZE), []

    async def write_with_fds(self, data: bytes, fds: Sequence[int] = ()) -> None:
        """Write bytes to the stream, rejecting FD-passing attempts.

        :param data: bytes to send.
        :param fds: must be empty on a stream channel.
        :raises NotSupportedError: if ``fds`` is non-empty.
        """
        if fds:
            require_unix_fd_support(False)

        self._writer.write(data)
        await self._writer.drain()

    async def close(self) -> None:
        """Close the writer and invoke ``on_close`` if present."""
        self._writer.close()
        with contextlib.suppress(OSError):
            await self._writer.wait_closed()

        if self._on_close is not None:
            await self._on_close()


class _UnixChannel:
    """``_AsyncChannel`` over a non-blocking ``AF_UNIX`` socket with ``SCM_RIGHTS``."""

    supports_fds = True

    def __init__(self, sock: socket.socket) -> None:
        """Wrap a connected non-blocking UNIX socket.

        :param sock: connected ``AF_UNIX`` stream socket.
        """
        self._socket = sock
        self._write_lock = asyncio.Lock()
        self._waiters: set[asyncio.Future[None]] = set()
        self._closed = False

    async def read_with_fds(self) -> tuple[bytes, list[int]]:
        """Read bytes and ancillary FDs from the UNIX socket.

        :returns: ``(data, fds)``.
        """
        loop = asyncio.get_running_loop()
        while True:
            try:
                return recvmsg_fds(self._socket, RECEIVE_SIZE)
            except BlockingIOError:
                await self._wait_io(loop, read=True)

    async def write_with_fds(self, data: bytes, fds: Sequence[int] = ()) -> None:
        """Write ``data`` and optional ``fds`` atomically to the UNIX socket.

        :param data: bytes to send.
        :param fds: file descriptors to accompany the first ``sendmsg`` call.
        """
        loop = asyncio.get_running_loop()
        async with self._write_lock:
            if not fds:
                await loop.sock_sendall(self._socket, data)
                return

            sent = await self._sendmsg_blocking(loop, data, fds)
            tail = tail_after_sendmsg(sent, data)
            if tail:
                await loop.sock_sendall(self._socket, tail)

    async def close(self) -> None:
        """Close the UNIX socket and clear any registered loop callbacks."""
        if self._closed:
            return

        self._closed = True
        for waiter in list(self._waiters):
            if not waiter.done():
                waiter.set_exception(ConnectionLostError("the connection was closed"))

        self._waiters.clear()

        fd = self._socket.fileno()
        if fd >= 0:
            with contextlib.suppress(RuntimeError):
                loop = asyncio.get_running_loop()
                loop.remove_reader(fd)
                loop.remove_writer(fd)

        self._socket.close()

    async def _sendmsg_blocking(
        self, loop: asyncio.AbstractEventLoop, data: bytes, fds: Sequence[int]
    ) -> int:
        """Send ``data`` and ``fds`` once, waiting for writability if needed.

        :param loop: running asyncio event loop.
        :param data: bytes to send.
        :param fds: file descriptors to pass.
        :returns: bytes sent from ``data``.
        """
        while True:
            try:
                return sendmsg_fds(self._socket, data, fds)
            except BlockingIOError:
                await self._wait_io(loop, read=False)

    async def _wait_io(self, loop: asyncio.AbstractEventLoop, *, read: bool) -> None:
        """Wait until the socket is ready for reading or writing.

        :param loop: running asyncio event loop.
        :param read: ``True`` for readability, ``False`` for writability.
        """
        fd = self._socket.fileno()
        if self._closed or fd < 0:
            raise ConnectionLostError("the connection was closed")

        waiter: asyncio.Future[None] = loop.create_future()
        self._waiters.add(waiter)

        def wake() -> None:
            """Resolve ``waiter`` when the socket becomes ready."""
            if not waiter.done():
                waiter.set_result(None)

        if read:
            loop.add_reader(fd, wake)
        else:
            loop.add_writer(fd, wake)

        try:
            await waiter
        finally:
            self._waiters.discard(waiter)
            if not self._closed and self._socket.fileno() >= 0:
                if read:
                    loop.remove_reader(fd)
                else:
                    loop.remove_writer(fd)


class AsyncRpc:
    """Calls procedures of one daemon; calls may overlap."""

    def __init__(
        self,
        reader: asyncio.StreamReader | None = None,
        writer: asyncio.StreamWriter | None = None,
        on_close: Callable[[], Awaitable[None]] | None = None,
        options: ConnectionOptions | None = None,
        *,
        _channel: _AsyncChannel | None = None,
    ) -> None:
        """Wrap a connected stream pair (or channel) and start reading.

        :param reader: the receiving side (when ``_channel`` is omitted).
        :param writer: the sending side (when ``_channel`` is omitted).
        :param on_close: awaited when the connection closes, e.g. to end the
            ``ssh`` process behind the streams.
        :param options: the call timeout and the keepalive; the defaults if left out.
        :param _channel: internal channel override (e.g. ``_UnixChannel`` for FDs).
        """
        if _channel is None:
            if reader is None or writer is None:
                raise ValueError("reader and writer are required")

            _channel = _StreamChannel(reader, writer, on_close)

        self._options = options or ConnectionOptions()
        self._last_received = time.monotonic()
        self._channel: _AsyncChannel = _channel

        self._session = Session()
        self._waiting: dict[int, asyncio.Future[Completed]] = {}
        self._on_result: dict[int, OnResult] = {}

        self._listeners: dict[int, EventListener] = {}
        self._on_lost: list[Callable[[Exception], None]] = []
        self._failure: Exception | None = None
        self._streams: dict[int, StreamSink] = {}

        loop = asyncio.get_running_loop()
        self._reading = loop.create_task(self._read_loop())
        self._watching: asyncio.Task[None] | None = None
        if self._options.keepalive_interval is not None:
            self._watching = loop.create_task(self._keepalive_loop())

    @classmethod
    async def connect_unix(
        cls: type[SelfT], path: Path | str, options: ConnectionOptions | None = None
    ) -> SelfT:
        """Connect to a daemon's UNIX socket.

        :param path: the socket file, e.g. ``/run/libvirt/virtqemud-sock``.
        :param options: the call timeout and the keepalive.
        :returns: the connection.
        :raises OSError: if the socket cannot be reached.
        """
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.setblocking(False)
        loop = asyncio.get_running_loop()
        try:
            await loop.sock_connect(sock, str(path))
        except BaseException:
            sock.close()
            raise

        return cls(_channel=_UnixChannel(sock), options=options)

    async def call(
        self,
        procedure: Procedure[Any, Any],
        args: Any = None,
        *,
        on_result: OnResult | None = None,
        stream: StreamSink | None = None,
        fds: Sequence[int] = (),
        return_fds: bool = False,
    ) -> Any:
        """Call a procedure and wait for its reply.

        :param procedure: the procedure.
        :param args: its arguments struct, or ``None`` if it has none.
        :param on_result: called with the result as soon as the reply is read,
            before anything the daemon sent after it is handled; a subscription
            uses it to listen from the first event.
        :param stream: for a call that opens a data stream: where its data goes.
            The call's serial becomes ``stream.serial`` before it is sent.
        :param fds: outbound file descriptors to pass via ``SCM_RIGHTS``.
        :param return_fds: when ``True``, return ``(result, fds)`` from the reply.
        :returns: the return struct (or ``(result, fds)`` when ``return_fds`` is set),
            or ``None`` if the procedure returns nothing.
        :raises LibvirtError: if the daemon reports an error.
        :raises ConnectionLostError: if the connection ended.
        :raises CallTimeoutError: if there was no reply within the call timeout.
        :raises NotSupportedError: if FDs are used on a non-UNIX transport.
        """
        if self._failure is not None:
            raise self._failure

        if fds or return_fds:
            require_unix_fd_support(self._channel.supports_fds)

        serial, packet, future = self._start_call(
            procedure, args, on_result, stream, fds
        )

        try:
            await self._channel.write_with_fds(packet, fds)
        except BaseException:
            self._abort_call(serial, stream)
            raise

        completed = await self._wait(future, serial, procedure, stream)
        if completed.error is not None:
            close_fds(completed.fds)
            if stream is not None:
                self._streams.pop(stream.serial, None)

            raise completed.error

        if not return_fds:
            close_fds(completed.fds)
            return completed.result

        return completed.result, completed.fds

    def _start_call(
        self,
        procedure: Procedure[Any, Any],
        args: Any,
        on_result: OnResult | None,
        stream: StreamSink | None,
        fds: Sequence[int],
    ) -> tuple[int, bytes, asyncio.Future[Completed]]:
        """Register an async call and build its encoded outbound packet.

        :param procedure: procedure being invoked.
        :param args: XDR arguments struct or ``None``.
        :param on_result: optional callback invoked before other post-reply work.
        :param stream: optional stream sink tied to this call.
        :param fds: outbound file descriptors.
        :returns: ``(serial, packet, future)``.
        """
        serial, packet = self._session.call(
            procedure, args, stream=stream is not None, fds=len(fds)
        )
        if stream is not None:
            stream.serial = serial
            self._streams[serial] = stream

        future: asyncio.Future[Completed] = asyncio.get_running_loop().create_future()
        self._waiting[serial] = future
        if on_result is not None:
            self._on_result[serial] = on_result

        return serial, packet, future

    def _abort_call(self, serial: int, stream: StreamSink | None) -> None:
        """Abandon an async call whose write raised before waiting.

        :param serial: call serial number.
        :param stream: optional stream sink registered for ``serial``.
        """
        self._waiting.pop(serial, None)
        self._on_result.pop(serial, None)
        self._session.abandon(serial)
        if stream is not None:
            self._streams.pop(serial, None)

    async def send_stream_data(self, serial: int, data: bytes) -> None:
        """Send data on an open stream.

        :param serial: the stream.
        :param data: the bytes.
        """
        await self._write(self._session.stream_data(serial, data))

    async def finish_stream(self, serial: int) -> None:
        """Tell the daemon that we have sent everything on a stream.

        :param serial: the stream.
        """
        await self._write(self._session.stream_finish(serial))

    async def abort_stream(self, serial: int) -> None:
        """Give up on a stream.

        :param serial: the stream.
        """
        packet = self._session.stream_abort(serial)
        self._streams.pop(serial, None)
        await self._write(packet)

    @property
    def failure(self) -> Exception | None:
        """Why the connection ended.

        :returns: the error, or ``None`` while the connection is alive.
        """
        return self._failure

    def add_listener(self, callback_id: int, listener: EventListener) -> None:
        """Send the events of a subscription to ``listener``.

        :param callback_id: the id the daemon gave the subscription.
        :param listener: called with each ``ServerEvent``, in the event loop.
        """
        self._listeners[callback_id] = listener

    def remove_listener(self, callback_id: int) -> None:
        """Stop sending the events of a subscription.

        :param callback_id: the id the daemon gave the subscription.
        """
        self._listeners.pop(callback_id, None)

    def when_lost(self, callback: Callable[[Exception], None]) -> None:
        """Call ``callback`` when the connection ends.

        :param callback: called with the reason, in the event loop.
        """
        if self._failure is not None:
            callback(self._failure)
            return

        self._on_lost.append(callback)

    async def close(self) -> None:
        """Close the connection and stop reading."""
        self._reading.cancel()
        if self._watching is not None:
            self._watching.cancel()

        await self._channel.close()
        self._fail_waiting(ConnectionLostError("the connection was closed"))

    async def __aenter__(self: SelfT) -> SelfT:
        """Use the connection in an ``async with`` block.

        :returns: the connection.
        """
        return self

    async def __aexit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the connection when the block ends.

        :param exception_type: the exception class, if the block raised.
        :param exception: the exception, if the block raised.
        :param traceback: its traceback, if the block raised.
        """
        await self.close()

    async def _wait(
        self,
        future: asyncio.Future[Completed],
        serial: int,
        procedure: Procedure[Any, Any],
        stream: StreamSink | None,
    ) -> Completed:
        """Wait for the reply of a call, for at most the call timeout.

        A call that is cancelled or times out is abandoned: its late reply is dropped
        instead of being taken for a protocol error.

        :param future: completed by the reading task.
        :param serial: the call.
        :param procedure: the procedure, for the message.
        :param stream: the stream the call opens, if any.
        :returns: the outcome.
        :raises CallTimeoutError: if no reply came in time.
        """
        timeout = self._options.call_timeout
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout)
        except (TimeoutError, asyncio.CancelledError) as error:
            self._abandon_waiter(future, serial, stream)
            if isinstance(error, asyncio.CancelledError):
                raise

            raise CallTimeoutError(
                f"no reply to {procedure.name} within {timeout} seconds"
            ) from None

    def _abandon_waiter(
        self,
        future: asyncio.Future[Completed],
        serial: int,
        stream: StreamSink | None,
    ) -> None:
        """Abandon an awaited call after timeout or task cancellation.

        :param future: awaited reply future.
        :param serial: serial number of the call.
        :param stream: optional stream registered for ``serial``.
        """
        self._abort_call(serial, stream)
        future.cancel()

    async def _keepalive_loop(self) -> None:
        """Ping the daemon when it is silent, and give up on one that stays silent."""
        interval = self._options.keepalive_interval
        limit = self._options.dead_after
        assert interval is not None and limit is not None

        while True:
            await asyncio.sleep(interval / 2)
            if not await self._keepalive_tick(interval, limit):
                return

    async def _keepalive_tick(self, interval: float, limit: float) -> bool:
        """Check silence threshold and send a keepalive ping if due.

        :param interval: silence threshold before pinging.
        :param limit: silence limit before dropping connection.
        :returns: ``True`` to continue loop, ``False`` if connection failed.
        """
        silent_for = time.monotonic() - self._last_received
        try:
            packet = self._session.check_keepalive(silent_for, interval, limit)
            if packet is not None:
                await self._write(packet)
        except ConnectionLostError as error:
            self._fail_waiting(error)
            await self._channel.close()
            return False
        except OSError as error:
            self._fail_waiting(ConnectionLostError(f"cannot send: {error}"))
            return False

        return True

    async def _read_loop(self) -> None:
        """Feed received bytes to the session and wake the callers."""
        try:
            while await self._read_once():
                pass
        except (ProtocolError, OSError) as error:
            self._fail_waiting(error)

    async def _read_once(self) -> bool:
        """Read one chunk, update session state, and dispatch outputs.

        :returns: ``True`` while connection remains open.
        :raises ConnectionLostError: if daemon closes the socket cleanly.
        """
        data, fds = await self._channel.read_with_fds()
        if not data:
            close_fds(fds)
            raise ConnectionLostError("the daemon closed the connection")

        self._last_received = time.monotonic()
        self._deliver(self._session.feed(data, fds))
        self._dispatch_events(self._session.take_events())
        self._dispatch_stream(self._session.take_stream_events())

        await self._send_pending()
        return True

    def _deliver(self, completed: list[Completed]) -> None:
        """Hand finished calls to the callers waiting for them.

        :param completed: the outcomes, from the session.
        """
        for item in completed:
            future = self._waiting.pop(item.serial, None)
            on_result = self._on_result.pop(item.serial, None)
            if on_result is not None and item.error is None:
                on_result(item.result)

            if future is not None and not future.done():
                future.set_result(item)

    async def _write(self, packet: bytes) -> None:
        """Send a packet, if there is one.

        :param packet: the bytes; empty means nothing to send.
        """
        if packet:
            await self._channel.write_with_fds(packet)

    def _dispatch_stream(self, events: list[StreamEvent]) -> None:
        """Give each stream event to its stream.

        :param events: what the session decoded for the open streams.
        """
        for event in events:
            sink = self._streams.get(event.serial)
            if event.kind in ("closed", "error"):
                self._streams.pop(event.serial, None)

            if sink is not None:
                sink.deliver(event)

    def _dispatch_events(self, events: list[ServerEvent]) -> None:
        """Give each event to the listener of its subscription.

        :param events: the events the session decoded.
        """
        for event in events:
            callback_id = getattr(event.message, "callback_id", None)
            listener = (
                self._listeners.get(callback_id) if callback_id is not None else None
            )
            if listener is not None:
                listener(event)

    async def _send_pending(self) -> None:
        """Send what the session queued by itself (keepalive pongs)."""
        pending = self._session.take_outgoing()
        if pending:
            await self._channel.write_with_fds(pending)

    def _fail_waiting(self, error: Exception) -> None:
        """Make every waiting call fail.

        :param error: the reason.
        """
        if self._failure is None:
            self._failure = error

        self._session.drain_fds()
        for future in self._waiting.values():
            if not future.done():
                future.set_exception(error)

        self._waiting.clear()
        self._on_result.clear()

        sinks, self._streams = self._streams, {}
        for serial, sink in sinks.items():
            sink.deliver(StreamEvent(serial, "error", error=error))

        lost, self._on_lost = self._on_lost, []
        for callback in lost:
            callback(error)
