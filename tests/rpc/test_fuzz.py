"""Hostile input: a daemon (or whoever answers on the socket) must not crash the client.

The inputs are random but seeded, so a failure is reproducible. Whatever bytes
arrive, the library may only raise its own errors (``LibvirtPyError``), never an
``IndexError``, ``struct.error``, ``MemoryError`` or the like, and must not hang.
"""

import contextlib
import errno
import os
import random
import time

import pytest

from libvirtpy.errors import LibvirtPyError
from libvirtpy.rpc import typed_params, xdr
from libvirtpy.rpc._fds import close_fds, tail_after_sendmsg
from libvirtpy.rpc.cpumap import from_cpumap, to_cpumap
from libvirtpy.rpc.errors import AuthFailedError
from libvirtpy.rpc.procedure import Procedure
from libvirtpy.rpc.protocol import procedures, types
from libvirtpy.rpc.sasl import (
    DigestMd5,
    SaslCredentials,
    Scram,
    parse_mechanisms,
    sasl_exchange,
)
from libvirtpy.rpc.session import ProtocolError, Session
from libvirtpy.rpc.uri import parse_uri

ROUNDS = 400
SEEDS = [1, 2, 3]
TIME_LIMIT_SECONDS = 20


def random_bytes(generator: random.Random, limit: int = 300) -> bytes:
    return generator.randbytes(generator.randrange(0, limit))


def mutate(generator: random.Random, data: bytes) -> bytes:
    """Flip, drop, insert or repeat bytes of a valid packet."""
    buffer = bytearray(data)
    for _ in range(generator.randrange(1, 6)):
        if not buffer:
            break
        position = generator.randrange(len(buffer))
        action = generator.choice(["flip", "drop", "insert", "truncate", "repeat"])
        if action == "flip":
            buffer[position] = generator.randrange(256)
        elif action == "drop":
            del buffer[position]
        elif action == "insert":
            buffer.insert(position, generator.randrange(256))
        elif action == "truncate":
            del buffer[position:]
        else:
            buffer[position:position] = buffer[position : position + 8]
    return bytes(buffer)


def reply_packet(serial: int, payload: bytes, *, error: bool = False) -> bytes:
    header = types.VirNetMessageHeader(
        prog=types.REMOTE_PROGRAM,
        vers=types.REMOTE_PROTOCOL_VERSION,
        proc=1,
        type=types.VirNetMessageType.REPLY,
        serial=serial,
        status=types.VirNetMessageStatus.ERROR
        if error
        else types.VirNetMessageStatus.OK,
    )
    body = xdr.encode(xdr.StructType(types.VirNetMessageHeader), header) + payload
    return (4 + len(body)).to_bytes(4, "big") + body


def struct_types() -> list[xdr.StructType]:
    return [
        xdr.StructType(struct)
        for procedure in procedures.PROCEDURES.values()
        for struct in (procedure.args, procedure.ret, procedure.message)
        if struct is not None
    ]


@pytest.mark.parametrize("seed", SEEDS)
def test_decoding_random_bytes_only_raises_our_errors(seed: int) -> None:
    generator = random.Random(seed)
    candidates = struct_types()
    started = time.monotonic()

    for _ in range(ROUNDS):
        data = random_bytes(generator)
        for candidate in generator.sample(candidates, 25):
            with contextlib.suppress(LibvirtPyError):
                xdr.decode(candidate, data)

    assert time.monotonic() - started < TIME_LIMIT_SECONDS


@pytest.mark.parametrize("seed", SEEDS)
def test_mutated_valid_values_only_raise_our_errors(seed: int) -> None:
    generator = random.Random(seed)
    error = types.Error(
        code=42, domain=10, message="boom", level=2, dom=None, str1=None,
        str2=None, str3=None, int1=1, int2=2, net=None,
    )  # fmt: skip
    valid = xdr.encode(xdr.StructType(types.Error), error)

    for _ in range(ROUNDS * 4):
        with contextlib.suppress(LibvirtPyError):
            xdr.decode(xdr.StructType(types.Error), mutate(generator, valid))


@pytest.mark.parametrize("seed", SEEDS)
def test_session_survives_garbage_after_a_call(seed: int) -> None:
    generator = random.Random(seed)
    procedure: Procedure[object, object] = procedures.CONNECT_GET_VERSION

    for _ in range(ROUNDS):
        session = Session()
        serial, _ = session.call(procedure)
        packet = reply_packet(serial, b"\x00\x00\x00\x01\x00\x00\x00\x02")
        data = (
            mutate(generator, packet)
            if generator.random() < 0.7
            else random_bytes(generator)
        )
        with contextlib.suppress(LibvirtPyError):
            session.feed(data)


def test_every_prefix_of_a_reply_is_either_incomplete_or_valid() -> None:
    session = Session()
    serial, _ = session.call(procedures.CONNECT_GET_VERSION)
    packet = reply_packet(serial, b"\x00\x00\x00\x00\x00\x00\x00\x07")

    for cut in range(len(packet)):
        probe = Session()
        probe.call(procedures.CONNECT_GET_VERSION)
        assert probe.feed(packet[:cut]) == []

    assert len(session.feed(packet)) == 1


def test_an_absurd_length_is_refused_before_it_is_buffered() -> None:
    session = Session()
    session.call(procedures.CONNECT_GET_VERSION)

    with pytest.raises(LibvirtPyError):
        session.feed((0xFFFFFFF0).to_bytes(4, "big"))


def test_a_reply_nobody_asked_for_is_an_error() -> None:
    session = Session()

    with pytest.raises(LibvirtPyError):
        session.feed(reply_packet(99, b""))


@pytest.mark.parametrize("seed", SEEDS)
def test_sasl_mechanisms_survive_hostile_challenges(seed: int) -> None:
    generator = random.Random(seed)
    credentials = SaslCredentials("user", "password")

    for _ in range(ROUNDS):
        for mechanism in (
            Scram(credentials, "sha256"),
            DigestMd5(credentials, "h"),
        ):
            mechanism.start()
            try:
                mechanism.step(random_bytes(generator, 200))
                mechanism.step(random_bytes(generator, 200))
            except LibvirtPyError:
                pass


@pytest.mark.parametrize("seed", SEEDS)
def test_mechanism_lists_and_uris_never_crash(seed: int) -> None:
    generator = random.Random(seed)
    alphabet = "abc:/@?&=%[]. ,-\x00é"

    for _ in range(ROUNDS * 2):
        text = "".join(
            generator.choice(alphabet) for _ in range(generator.randrange(40))
        )
        parse_mechanisms(text)
        with contextlib.suppress(ValueError, NotImplementedError):
            parse_uri(text)


def test_a_huge_scram_iteration_count_is_refused_not_computed() -> None:
    mechanism = Scram(SaslCredentials("u", "p"), "sha256", nonce="abc")
    mechanism.start()
    started = time.monotonic()

    with pytest.raises(LibvirtPyError, match="iteration"):
        mechanism.step(b"r=abcdef,s=c2FsdA==,i=2000000000")

    assert time.monotonic() - started < 1


@pytest.mark.parametrize("seed", SEEDS)
def test_mutated_replies_of_every_procedure_only_raise_our_errors(seed: int) -> None:
    from tests.helpers.synthetic_daemon import sample

    generator = random.Random(seed)

    for procedure in procedures.PROCEDURES.values():
        if procedure.ret is None:
            continue
        reply_type = xdr.StructType(procedure.ret)
        valid = xdr.encode(reply_type, sample(reply_type, procedure.name))
        for _ in range(12):
            with contextlib.suppress(LibvirtPyError):
                xdr.decode(reply_type, mutate(generator, valid))


def _is_fd_closed(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError as exc:
        return exc.errno == errno.EBADF

    return False


def _reply_with_fds_packet(
    serial: int,
    declared_count: int,
    payload: bytes,
    *,
    error: bool = False,
) -> bytes:
    status = types.VirNetMessageStatus.ERROR if error else types.VirNetMessageStatus.OK
    header = types.VirNetMessageHeader(
        prog=types.REMOTE_PROGRAM,
        vers=types.REMOTE_PROTOCOL_VERSION,
        proc=procedures.DOMAIN_OPEN_GRAPHICS_FD.number,
        type=types.VirNetMessageType.REPLY_WITH_FDS,
        serial=serial,
        status=status,
    )
    body = (
        xdr.encode(xdr.StructType(types.VirNetMessageHeader), header)
        + xdr.encode(xdr.UINT, declared_count)
        + payload
    )
    return (4 + len(body)).to_bytes(4, "big") + body


@pytest.mark.parametrize("seed", SEEDS)
def test_hostile_reply_with_fds_never_leaks_fds(seed: int) -> None:
    generator = random.Random(seed)
    args = types.DomainOpenGraphicsFdArgs(
        dom=types.NonnullDomain(name="vm", uuid=b"\x01" * 16, id=1),
        idx=0,
        flags=0,
    )

    for _ in range(120):
        session = Session()
        serial, _ = session.call(procedures.DOMAIN_OPEN_GRAPHICS_FD, args, fds=0)
        provided_count = generator.randrange(0, 4)
        fds = [os.open(os.devnull, os.O_RDONLY) for _ in range(provided_count)]

        declared_count = generator.choice([0, 1, 2, 3, 5, 32, 33, 0x7FFFFFFF])
        is_error = generator.random() < 0.25
        packet = _reply_with_fds_packet(
            serial,
            declared_count,
            random_bytes(generator, 48),
            error=is_error,
        )
        if generator.random() < 0.35:
            packet = mutate(generator, packet)

        try:
            events = session.feed(packet, fds=fds)
            for event in events:
                if event.error is None:
                    close_fds(event.fds)
        except LibvirtPyError:
            pass
        finally:
            session.drain_fds()

        for fd in fds:
            assert _is_fd_closed(fd), f"FD {fd} leaked during REPLY_WITH_FDS fuzz"


@pytest.mark.parametrize("seed", SEEDS)
def test_typed_params_and_cpumap_fuzzing(seed: int) -> None:
    generator = random.Random(seed)
    known_names = ["bandwidth", "migrate_disks", "hard_limit", "weight", "unknown_k"]

    for _ in range(200):
        raw_params: dict[str, object] = {}
        for _ in range(generator.randrange(0, 6)):
            key = generator.choice(known_names)
            raw_params[key] = generator.choice(
                [True, False, 0, -5, 42, 1.5, "abc", ["vda", "vdb"], object()]
            )

        with contextlib.suppress(TypeError):
            wire = typed_params.to_wire_many(raw_params)  # type: ignore[arg-type]
            decoded = typed_params.from_wire(wire)
            assert isinstance(decoded, dict)

        cpus = [generator.randrange(-2, 64) for _ in range(generator.randrange(0, 10))]
        if any(c < 0 for c in cpus):
            with pytest.raises(ValueError, match="not negative"):
                to_cpumap(cpus)
        else:
            assert from_cpumap(to_cpumap(cpus)) == sorted(set(cpus))


def test_tail_after_sendmsg_and_excess_fds_guard() -> None:
    with pytest.raises(BrokenPipeError):
        tail_after_sendmsg(0, b"payload")

    assert tail_after_sendmsg(3, b"payload") == b"load"
    assert tail_after_sendmsg(7, b"payload") == b""

    session = Session()
    args = types.DomainOpenGraphicsFdArgs(
        dom=types.NonnullDomain(name="vm", uuid=b"\x01" * 16, id=1),
        idx=0,
        flags=0,
    )
    serial, _ = session.call(procedures.DOMAIN_OPEN_GRAPHICS_FD, args, fds=0)
    r_fd, w_fd = os.pipe()
    try:
        bad = _reply_with_fds_packet(serial, 33, b"")
        with pytest.raises(ProtocolError, match="maximum 32"):
            session.feed(bad, fds=(r_fd,))
        assert _is_fd_closed(r_fd)
    finally:
        close_fds([w_fd])


def test_sasl_exchange_refuses_repeated_incomplete_steps() -> None:
    import base64
    import hashlib
    import hmac

    creds = SaslCredentials("user", "password")
    steps = sasl_exchange(creds, "host")
    proc, _ = next(steps)
    assert proc is procedures.AUTH_SASL_INIT

    proc, start_args = steps.send(types.AuthSaslInitRet(mechlist="SCRAM-SHA-256"))
    assert proc is procedures.AUTH_SASL_START
    assert isinstance(start_args, types.AuthSaslStartArgs)

    client_first_text = bytes(b & 0xFF for b in start_args.data).decode()
    bare = client_first_text.removeprefix("n,,")
    client_nonce = dict(p.split("=", 1) for p in bare.split(","))["r"]

    salt = b"fixed-salt"
    nonce = client_nonce + "server"
    server_first = f"r={nonce},s={base64.b64encode(salt).decode()},i=4096"
    salted = hashlib.pbkdf2_hmac("sha256", b"password", salt, 4096)
    without_proof = f"c=biws,r={nonce}"
    auth_msg = f"{bare},{server_first},{without_proof}".encode()
    server_key = hmac.new(salted, b"Server Key", "sha256").digest()
    server_sig = base64.b64encode(
        hmac.new(server_key, auth_msg, "sha256").digest()
    ).decode()
    server_final = f"v={server_sig}".encode()

    proc, _ = steps.send(
        types.AuthSaslStartRet(
            complete=0,
            nil=0,
            data=[b if b < 128 else b - 256 for b in server_first.encode()],
        )
    )
    assert proc is procedures.AUTH_SASL_STEP

    proc, _ = steps.send(
        types.AuthSaslStepRet(
            complete=0, nil=0, data=[b if b < 128 else b - 256 for b in server_final]
        )
    )
    assert proc is procedures.AUTH_SASL_STEP

    with pytest.raises(AuthFailedError, match="too many authentication steps"):
        steps.send(
            types.AuthSaslStepRet(
                complete=0,
                nil=0,
                data=[b if b < 128 else b - 256 for b in server_final],
            )
        )

    mech = Scram(creds, "sha256", nonce=client_nonce)
    mech.start()
    mech.step(server_first.encode())
    mech.step(server_final)
    with pytest.raises(AuthFailedError, match="after authentication finished"):
        mech.step(server_final)

    digest = DigestMd5(creds, "host", cnonce="abc")
    digest._expected_rspauth = "0" * 32
    digest._stage = 1
    digest.step(b"rspauth=" + b"0" * 32)
    with pytest.raises(AuthFailedError, match="after authentication finished"):
        digest.step(b"rspauth=" + b"0" * 32)
