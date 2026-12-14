"""A blocking connection to one libvirt daemon socket."""

import contextlib
import socket
import ssl
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future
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

__all__ = ["SocketStream", "Stream", "SyncRpc"]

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
SelfT = TypeVar("SelfT", bound="SyncRpc")


class Stream(Protocol):
    """A connected byte stream: a socket, a TLS socket, or an ``ssh`` process."""

    def send(self, data: bytes) -> None:
        """Send all of ``data``.

        :param data: the bytes.
        """

    def receive(self) -> bytes:
        """Wait for bytes.

        :returns: some bytes, or nothing if the other side closed.
        """

    def close(self) -> None:
        """Close the stream."""


class SocketStream:
    """A ``Stream`` over a connected socket (plain or TLS)."""

    def __init__(self, connection: socket.socket) -> None:
        """Wrap a socket.

        :param connection: a connected stream socket.
        """
        self._socket = connection

    @property
    def supports_fds(self) -> bool:
        """Whether this socket supports ``SCM_RIGHTS`` file descriptor passing."""
        return self._socket.family == socket.AF_UNIX and not isinstance(
            self._socket, ssl.SSLSocket
        )

    def send(self, data: bytes) -> None:
        """Send all of ``data``.

        :param data: the bytes.
        """
        self._socket.sendall(data)

    def send_with_fds(self, data: bytes, fds: Sequence[int]) -> None:
        """Send ``data`` along with file descriptors over a UNIX socket.

        :param data: the bytes.
        :param fds: file descriptors to pass.
        :raises NotSupportedError: if the socket is not a plain UNIX socket.
        """
        require_unix_fd_support(self.supports_fds)

        sent = sendmsg_fds(self._socket, data, fds)
        tail = tail_after_sendmsg(sent, data)
        if tail:
            self._socket.sendall(tail)

    def receive(self) -> bytes:
        """Wait for bytes.

        :returns: some bytes, or nothing if the other side closed.
        """
        return self._socket.recv(RECEIVE_SIZE)

    def receive_with_fds(self) -> tuple[bytes, list[int]]:
        """Wait for bytes and any ancillary file descriptors.

        :returns: ``(data, fds)``, with ``data`` empty when closed.
        """
        if not self.supports_fds:
            return self.receive(), []

        return recvmsg_fds(self._socket, RECEIVE_SIZE)

    def close(self) -> None:
        """Close the socket, waking a thread that waits to read from it."""
        with contextlib.suppress(OSError):
            self._socket.shutdown(socket.SHUT_RDWR)

        self._socket.close()


class SyncRpc:
    """Calls procedures of one daemon; calls from several threads may overlap.

    A thread reads everything the daemon sends: replies wake the call that waits
    for them, events go to the listeners, and keepalive pings are answered even
    while no call is running.
    """

    def __init__(
        self, stream: Stream, options: ConnectionOptions | None = None
    ) -> None:
        """Wrap a connected stream and start reading it.

        :param stream: a stream to a libvirt daemon.
        :param options: the call timeout and the keepalive; the defaults if left out.
        """
        self._stream = stream
        self._options = options or ConnectionOptions()
        self._last_received = time.monotonic()
        self._stopped = threading.Event()

        self._session = Session()
        self._state = threading.Lock()
        self._send = threading.Lock()

        self._waiting: dict[int, tuple[Future[Completed], OnResult | None]] = {}
        self._listeners: dict[int, EventListener] = {}
        self._on_lost: list[Callable[[Exception], None]] = []
        self._failure: Exception | None = None
        self._streams: dict[int, StreamSink] = {}

        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        if self._options.keepalive_interval is not None:
            threading.Thread(target=self._keepalive_loop, daemon=True).start()

    @classmethod
    def connect_unix(
        cls: type[SelfT], path: Path | str, options: ConnectionOptions | None = None
    ) -> SelfT:
        """Connect to a daemon's UNIX socket.

        :param path: the socket file, e.g. ``/run/libvirt/virtqemud-sock``.
        :param options: the call timeout and the keepalive.
        :returns: the connection.
        :raises OSError: if the socket cannot be reached.
        """
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.connect(str(path))
        except OSError:
            connection.close()
            raise

        return cls(SocketStream(connection), options)

    def call(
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
        :param on_result: called with the result by the reading thread as soon as
            the reply arrives, before it handles anything the daemon sent after
            it; a subscription uses it to listen from the first event.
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
        if fds or return_fds:
            require_unix_fd_support(getattr(self._stream, "supports_fds", False))

        serial, packet, future = self._start_call(
            procedure, args, on_result, stream, fds
        )

        try:
            self._send_bytes(packet, fds)
        except Exception:
            self._abort_call(serial, stream)
            raise

        completed = self._wait(future, serial, procedure, stream)
        if completed.error is not None:
            close_fds(completed.fds)
            self._forget_stream(stream)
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
    ) -> tuple[int, bytes, Future[Completed]]:
        """Register a call in session state and build its outbound packet.

        :param procedure: procedure being invoked.
        :param args: XDR arguments struct or ``None``.
        :param on_result: optional callback fired in reader thread.
        :param stream: optional stream sink tied to this call.
        :param fds: outbound file descriptors.
        :returns: ``(serial, packet, future)``.
        """
        future: Future[Completed] = Future()
        with self._state:
            if self._failure is not None:
                raise self._failure

            serial, packet = self._session.call(
                procedure, args, stream=stream is not None, fds=len(fds)
            )
            self._waiting[serial] = (future, on_result)
            if stream is not None:
                stream.serial = serial
                self._streams[serial] = stream

        return serial, packet, future

    def _abort_call(self, serial: int, stream: StreamSink | None) -> None:
        """Remove a call whose send failed before waiting for a reply.

        :param serial: serial number assigned to the failed call.
        :param stream: optional stream registered for that serial.
        """
        with self._state:
            self._waiting.pop(serial, None)
            self._session.abandon(serial)

        self._forget_stream(stream)

    def send_stream_data(self, serial: int, data: bytes) -> None:
        """Send data on an open stream.

        :param serial: the stream.
        :param data: the bytes.
        """
        with self._state:
            packet = self._session.stream_data(serial, data)

        if packet:
            self._send_bytes(packet)

    def finish_stream(self, serial: int) -> None:
        """Tell the daemon that we have sent everything on a stream.

        :param serial: the stream.
        """
        with self._state:
            packet = self._session.stream_finish(serial)

        if packet:
            self._send_bytes(packet)

    def abort_stream(self, serial: int) -> None:
        """Give up on a stream.

        :param serial: the stream.
        """
        with self._state:
            packet = self._session.stream_abort(serial)
            self._streams.pop(serial, None)

        if packet:
            self._send_bytes(packet)

    @property
    def failure(self) -> Exception | None:
        """Why the connection ended.

        :returns: the error, or ``None`` while the connection is alive.
        """
        return self._failure

    def add_listener(self, callback_id: int, listener: EventListener) -> None:
        """Send the events of a subscription to ``listener``.

        :param callback_id: the id the daemon gave the subscription.
        :param listener: called in the reading thread with each ``ServerEvent``.
        """
        with self._state:
            self._listeners[callback_id] = listener

    def remove_listener(self, callback_id: int) -> None:
        """Stop sending the events of a subscription.

        :param callback_id: the id the daemon gave the subscription.
        """
        with self._state:
            self._listeners.pop(callback_id, None)

    def when_lost(self, callback: Callable[[Exception], None]) -> None:
        """Call ``callback`` when the connection ends.

        :param callback: called in the reading thread with the reason.
        """
        with self._state:
            lost = self._failure
            if lost is None:
                self._on_lost.append(callback)

        if lost is not None:
            callback(lost)

    def close(self) -> None:
        """Close the connection; waiting calls and subscriptions end."""
        self._stream.close()
        self._fail(ConnectionLostError("the connection was closed"))
        if threading.current_thread() is not self._reader:
            self._reader.join(timeout=5)

    def __enter__(self: SelfT) -> SelfT:
        """Use the connection in a ``with`` block.

        :returns: the connection.
        """
        return self

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the connection when the ``with`` block ends.

        :param exception_type: the exception class, if the block raised.
        :param exception: the exception, if the block raised.
        :param traceback: its traceback, if the block raised.
        """
        self.close()

    def _keepalive_loop(self) -> None:
        """Ping the daemon when it is silent, and give up on one that stays silent."""
        interval = self._options.keepalive_interval
        limit = self._options.dead_after
        assert interval is not None and limit is not None

        while not self._stopped.wait(interval / 2):
            if not self._keepalive_tick(interval, limit):
                return

    def _keepalive_tick(self, interval: float, limit: float) -> bool:
        """Check silence window and send a ping if needed.

        :param interval: seconds of silence before sending a ping.
        :param limit: seconds of silence after which connection is dropped.
        :returns: ``True`` to keep running, ``False`` if connection failed.
        """
        silent_for = time.monotonic() - self._last_received
        try:
            with self._state:
                packet = self._session.check_keepalive(silent_for, interval, limit)

            if packet is not None:
                self._send_bytes(packet)
        except ConnectionLostError as error:
            self._fail(error)
            return False

        return True

    def _wait(
        self,
        future: Future[Completed],
        serial: int,
        procedure: Procedure[Any, Any],
        stream: StreamSink | None,
    ) -> Completed:
        """Wait for the reply of a call, for at most the call timeout.

        :param future: completed by the reading thread.
        :param serial: the call.
        :param procedure: the procedure, for the message.
        :param stream: the stream the call opens, if any.
        :returns: the outcome.
        :raises CallTimeoutError: if no reply came in time.
        """
        timeout = self._options.call_timeout
        try:
            return future.result(timeout)
        except TimeoutError:
            if future.done():
                return future.result()

            self._abandon_timed_out(serial, stream)
            raise CallTimeoutError(
                f"no reply to {procedure.name} within {timeout} seconds"
            ) from None

    def _abandon_timed_out(self, serial: int, stream: StreamSink | None) -> None:
        """Clean up waiting state for a timed-out call.

        :param serial: serial number of the timed-out call.
        :param stream: optional stream registered for that serial.
        """
        with self._state:
            self._waiting.pop(serial, None)
            self._session.abandon(serial)

        self._forget_stream(stream)

    def _read_loop(self) -> None:
        """Read from the daemon until the connection ends."""
        while self._read_step():
            pass

    def _read_step(self) -> bool:
        """Read one chunk from the daemon and handle any decoded packets.

        :returns: ``True`` to keep reading, ``False`` on EOF or error.
        """
        chunk = self._read_chunk()
        if chunk is None:
            return False

        data, fds = chunk
        if not data:
            close_fds(fds)
            self._fail(ConnectionLostError("the daemon closed the connection"))
            return False

        self._last_received = time.monotonic()
        return self._dispatch_chunk(data, fds)

    def _read_chunk(self) -> tuple[bytes, list[int]] | None:
        """Receive bytes and optional FDs from the stream, failing on I/O error.

        :returns: ``(data, fds)``, or ``None`` if reading failed.
        """
        try:
            if isinstance(self._stream, SocketStream):
                return self._stream.receive_with_fds()

            return self._stream.receive(), []
        except (OSError, ValueError) as error:
            self._fail(ConnectionLostError(f"the connection broke: {error}"))
            return None

    def _dispatch_chunk(self, data: bytes, fds: list[int]) -> bool:
        """Feed one received chunk to the session, recording errors on failure.

        :param data: raw received bytes.
        :param fds: inbound file descriptors accompanying ``data``.
        :returns: ``True`` if handled cleanly, ``False`` on protocol/OS error.
        """
        try:
            self._handle(data, fds)
        except (ProtocolError, OSError) as error:
            self._fail(error)
            return False

        return True

    def _handle(self, data: bytes, fds: Sequence[int] = ()) -> None:
        """Process received bytes: finish calls, deliver events, answer pings.

        :param data: bytes from the daemon.
        :param fds: file descriptors received alongside ``data``.
        """
        with self._state:
            completed = self._session.feed(data, fds)
            events = self._session.take_events()
            stream_events = self._session.take_stream_events()
            pending = self._session.take_outgoing()

            ready = [(self._waiting.pop(item.serial), item) for item in completed]
            listeners = dict(self._listeners)
            sinks = dict(self._streams)
            self._forget_finished(stream_events)

        if pending:
            self._send_bytes(pending)

        for (future, on_result), item in ready:
            if on_result is not None and item.error is None:
                on_result(item.result)

            future.set_result(item)

        for event in events:
            self._deliver(listeners, event)

        for stream_event in stream_events:
            sink = sinks.get(stream_event.serial)
            if sink is not None:
                sink.deliver(stream_event)

    def _deliver(self, listeners: dict[int, EventListener], event: ServerEvent) -> None:
        """Give an event to the listener of its subscription.

        :param listeners: the listeners by subscription id.
        :param event: the event.
        """
        callback_id = getattr(event.message, "callback_id", None)
        listener = listeners.get(callback_id) if callback_id is not None else None
        if listener is not None:
            listener(event)

    def _forget_finished(self, events: list[StreamEvent]) -> None:
        """Stop expecting data for the streams that ended.

        Call with the state lock held.

        :param events: the stream events just decoded.
        """
        for event in events:
            if event.kind in ("closed", "error"):
                self._streams.pop(event.serial, None)

    def _forget_stream(self, stream: StreamSink | None) -> None:
        """Stop expecting data for a stream whose call failed.

        :param stream: the stream, or ``None``.
        """
        if stream is not None:
            with self._state:
                self._streams.pop(stream.serial, None)

    def _send_bytes(self, data: bytes, fds: Sequence[int] = ()) -> None:
        """Send bytes (and optional FDs), one sender at a time.

        :param data: what to send.
        :param fds: file descriptors to accompany ``data``.
        :raises ConnectionLostError: if the connection is gone.
        """
        try:
            with self._send:
                if fds:
                    assert isinstance(self._stream, SocketStream)
                    self._stream.send_with_fds(data, fds)
                else:
                    self._stream.send(data)
        except OSError as error:
            raise ConnectionLostError(f"cannot send: {error}") from error

    def _fail(self, error: Exception) -> None:
        """End the connection: fail the waiting calls and tell the subscriptions.

        :param error: why it ended.
        """
        drained = self._drain_on_failure(error)
        if drained is None:
            return

        waiting, lost, sinks = drained
        for serial, sink in sinks:
            sink.deliver(StreamEvent(serial, "error", error=error))

        for future, _ in waiting:
            future.set_exception(error)

        for callback in lost:
            callback(error)

    def _drain_on_failure(
        self, error: Exception
    ) -> (
        tuple[
            list[tuple[Future[Completed], OnResult | None]],
            list[Callable[[Exception], None]],
            list[tuple[int, StreamSink]],
        ]
        | None
    ):
        """Record connection failure and clear pending callbacks under the lock.

        :param error: failure reason.
        :returns: cleared waiters, listeners, and stream sinks, or ``None`` if
            already failed.
        """
        with self._state:
            if self._failure is not None:
                return None

            return self._record_failure_locked(error)

    def _record_failure_locked(
        self, error: Exception
    ) -> tuple[
        list[tuple[Future[Completed], OnResult | None]],
        list[Callable[[Exception], None]],
        list[tuple[int, StreamSink]],
    ]:
        """Store ``error`` and pop pending waiters/listeners while locked.

        :param error: failure reason.
        :returns: ``(waiting, lost_callbacks, stream_sinks)``.
        """
        self._failure = error
        self._stopped.set()
        self._session.drain_fds()

        waiting = list(self._waiting.values())
        self._waiting.clear()

        lost = list(self._on_lost)
        self._on_lost.clear()

        sinks = list(self._streams.items())
        self._streams.clear()
        return waiting, lost, sinks
