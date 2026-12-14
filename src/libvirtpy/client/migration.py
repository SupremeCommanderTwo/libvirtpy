"""Sans-I/O v3 migration handshake coordinator between source and target clients."""

import uuid
from collections.abc import Awaitable, Callable, Generator, Mapping, Sequence
from typing import Any, Literal, cast

from libvirtpy.client.operations.domain import lookup_domain
from libvirtpy.client.operations.domain_migration import (
    migrate_domain_begin3_params,
    migrate_domain_confirm3_params,
    migrate_domain_finish3_params,
    migrate_domain_perform3_params,
    migrate_domain_prepare3_params,
)
from libvirtpy.client.references import DomainRef
from libvirtpy.client.transport import Operation
from libvirtpy.client.types import MigrationFlags
from libvirtpy.rpc.protocol import types
from libvirtpy.rpc.typed_params import TypedValue
from libvirtpy.xml.domain import Domain

__all__ = [
    "MigrationParamValue",
    "MigrationPlan",
    "plan_migration",
    "run_migration_async",
    "run_migration_sync",
]

MigrationParamValue = TypedValue | Sequence[str]
MigrationPlan = Generator[
    tuple[Literal["source", "target"], Operation[Any]], Any, Domain | None
]


def run_migration_sync(
    source_run: Callable[[Operation[Any]], Any],
    target_run: Callable[[Operation[Any]], Any] | None,
    domain: DomainRef,
    *,
    dconn_uri: str | None = None,
    uri: str | None = None,
    params: Mapping[str, MigrationParamValue] | None = None,
    flags: int = 0,
) -> Domain | None:
    """Execute ``plan_migration`` using synchronous client runners.

    :param source_run: source client's ``_run`` callable.
    :param target_run: target client's ``_run`` callable, or ``None`` for P2P.
    :param domain: domain on source connection.
    :param dconn_uri: destination libvirt URI.
    :param uri: migration transport URI override.
    :param params: migration typed parameters.
    :param flags: ``MigrationFlags`` bitmask.
    :returns: destination ``Domain`` model, or ``None`` for peer-to-peer.
    """
    plan = plan_migration(
        domain,
        has_target=target_run is not None,
        dconn_uri=dconn_uri,
        uri=uri,
        params=params,
        flags=flags,
    )
    return _drive_sync(plan, source_run, target_run)


async def run_migration_async(
    source_run: Callable[[Operation[Any]], Awaitable[Any]],
    target_run: Callable[[Operation[Any]], Awaitable[Any]] | None,
    domain: DomainRef,
    *,
    dconn_uri: str | None = None,
    uri: str | None = None,
    params: Mapping[str, MigrationParamValue] | None = None,
    flags: int = 0,
) -> Domain | None:
    """Execute ``plan_migration`` using asynchronous client runners.

    :param source_run: source client's async ``_run`` callable.
    :param target_run: target client's async ``_run`` callable, or ``None`` for P2P.
    :param domain: domain on source connection.
    :param dconn_uri: destination libvirt URI.
    :param uri: migration transport URI override.
    :param params: migration typed parameters.
    :param flags: ``MigrationFlags`` bitmask.
    :returns: destination ``Domain`` model, or ``None`` for peer-to-peer.
    """
    plan = plan_migration(
        domain,
        has_target=target_run is not None,
        dconn_uri=dconn_uri,
        uri=uri,
        params=params,
        flags=flags,
    )
    return await _drive_async(plan, source_run, target_run)


def plan_migration(
    domain: DomainRef,
    *,
    has_target: bool,
    dconn_uri: str | None = None,
    uri: str | None = None,
    params: Mapping[str, MigrationParamValue] | None = None,
    flags: int = 0,
) -> MigrationPlan:
    """Drive the libvirt v3 extensible-params migration protocol without I/O.

    Yields ``("source" | "target", operation)`` pairs for the caller to run on
    the respective client and send back the result (or throw the error).

    :param domain: domain to migrate on the source connection.
    :param has_target: whether a destination client connection is available.
    :param dconn_uri: destination libvirt URI (required for peer-to-peer).
    :param uri: transport URI override for migration data.
    :param params: migration typed parameters.
    :param flags: ``MigrationFlags`` bitmask.
    :returns: destination ``Domain`` model, or ``None`` for peer-to-peer.
    :raises ValueError: if arguments are inconsistent with ``flags``.
    """
    base_params = _with_uri(params, uri)
    if flags & MigrationFlags.PEER2PEER:
        yield from _peer_to_peer_step(domain, dconn_uri, base_params, flags)
        return None

    if not has_target:
        raise ValueError(
            "target_client is required unless VIR_MIGRATE_PEER2PEER is set"
        )

    return (
        yield from _coordinated_v3(
            domain, dconn_uri=dconn_uri, base_params=base_params, flags=flags
        )
    )


def _drive_sync(
    plan: MigrationPlan,
    source_run: Callable[[Operation[Any]], Any],
    target_run: Callable[[Operation[Any]], Any] | None,
) -> Domain | None:
    """Synchronously step through ``plan`` routing calls to source or target.

    :param plan: sans-I/O migration plan generator.
    :param source_run: synchronous runner for source operations.
    :param target_run: synchronous runner for target operations.
    :returns: final value returned by ``plan``.
    """
    try:
        side, operation = next(plan)
        while True:
            runner = _pick_runner(side, source_run, target_run)
            error, reply = _call_step(runner, operation)
            if error is not None:
                side, operation = plan.throw(error)
            else:
                side, operation = plan.send(reply)
    except StopIteration as done:
        return cast(Domain | None, done.value)


def _call_step(
    runner: Callable[[Operation[Any]], Any],
    operation: Operation[Any],
) -> tuple[BaseException | None, Any]:
    """Execute one sync operation and capture any exception instead of advancing plan.

    :param runner: selected client's ``_run`` callable.
    :param operation: operation yielded by ``plan``.
    :returns: ``(error, None)`` on failure or ``(None, reply)`` on success.
    """
    try:
        return None, runner(operation)
    except BaseException as exc:
        return exc, None


async def _drive_async(
    plan: MigrationPlan,
    source_run: Callable[[Operation[Any]], Awaitable[Any]],
    target_run: Callable[[Operation[Any]], Awaitable[Any]] | None,
) -> Domain | None:
    """Asynchronously step through ``plan`` routing calls to source or target.

    :param plan: sans-I/O migration plan generator.
    :param source_run: async runner for source operations.
    :param target_run: async runner for target operations.
    :returns: final value returned by ``plan``.
    """
    try:
        side, operation = next(plan)
        while True:
            runner = _pick_runner(side, source_run, target_run)
            error, reply = await _await_step(runner, operation)
            if error is not None:
                side, operation = plan.throw(error)
            else:
                side, operation = plan.send(reply)
    except StopIteration as done:
        return cast(Domain | None, done.value)


async def _await_step(
    runner: Callable[[Operation[Any]], Awaitable[Any]],
    operation: Operation[Any],
) -> tuple[BaseException | None, Any]:
    """Execute one async operation and capture any exception without PEP 479 issues.

    :param runner: selected client's async ``_run`` callable.
    :param operation: operation yielded by ``plan``.
    :returns: ``(error, None)`` on failure or ``(None, reply)`` on success.
    """
    try:
        return None, await runner(operation)
    except BaseException as exc:
        return exc, None


def _pick_runner[RunnerT](
    side: Literal["source", "target"],
    source_run: RunnerT,
    target_run: RunnerT | None,
) -> RunnerT:
    """Choose the runner matching ``side``.

    :param side: ``"source"`` or ``"target"``.
    :param source_run: runner for the source client.
    :param target_run: runner for the target client.
    :returns: the chosen runner.
    """
    if side == "source":
        return source_run

    assert target_run is not None
    return target_run


def _with_uri(
    params: Mapping[str, MigrationParamValue] | None, uri: str | None
) -> dict[str, MigrationParamValue]:
    """Copy caller parameters and inject ``migrate_uri`` when given.

    :param params: optional migration parameter dictionary.
    :param uri: optional migration URI override.
    :returns: mutable copy of parameters.
    """
    copied = dict(params or {})
    if uri is not None:
        copied.setdefault("migrate_uri", uri)

    return copied


def _peer_to_peer_step(
    domain: DomainRef,
    dconn_uri: str | None,
    base_params: Mapping[str, MigrationParamValue],
    flags: int,
) -> Generator[tuple[Literal["source", "target"], Operation[Any]], Any]:
    """Execute a direct source-driven P2P migration.

    :param domain: domain on the source connection.
    :param dconn_uri: destination libvirt URI.
    :param base_params: migration parameters.
    :param flags: migration flags including ``PEER2PEER``.
    """
    if not dconn_uri:
        raise ValueError("dconn_uri is required when VIR_MIGRATE_PEER2PEER is set")

    op = migrate_domain_perform3_params(
        domain, dconn_uri, base_params, b"", flags=flags
    )
    yield ("source", op)


def _coordinated_v3(
    domain: DomainRef,
    *,
    dconn_uri: str | None,
    base_params: dict[str, MigrationParamValue],
    flags: int,
) -> MigrationPlan:
    """Execute the 5-step client-coordinated v3 migration handshake.

    :param domain: domain to migrate on the source host.
    :param dconn_uri: optional destination connection URI passed to ``perform3``.
    :param base_params: migration typed parameters.
    :param flags: ``MigrationFlags`` bitmask.
    :returns: the migrated domain on the target host.
    """
    begin_ret = yield from _begin_step(domain, base_params, flags)
    prepare_params = _prepare_params_from(base_params, begin_ret.xml)
    prepare_ret = yield from _prepare_with_rollback(
        domain, base_params, prepare_params, begin_ret.cookie_out, flags
    )

    perform_params = _perform_params_from(base_params, prepare_ret.uri_out)
    perform_cookie = yield from _perform_with_rollback(
        domain, dconn_uri, base_params, perform_params, prepare_ret.cookie_out, flags
    )

    finish_ret = yield from _finish_with_rollback(
        domain, base_params, perform_cookie, flags
    )
    yield from _confirm_step(
        domain, base_params, finish_ret.cookie_out, flags, cancelled=False
    )

    return (yield from _lookup_target_domain(finish_ret.dom))


def _prepare_params_from(
    base_params: Mapping[str, MigrationParamValue], begin_xml: str
) -> dict[str, MigrationParamValue]:
    """Populate ``destination_xml`` for ``prepare3_params`` if absent.

    :param base_params: base migration parameters.
    :param begin_xml: domain XML returned by ``begin3_params``.
    :returns: parameters for target ``prepare3_params``.
    """
    prepare_params = dict(base_params)
    if begin_xml and "destination_xml" not in prepare_params:
        prepare_params["destination_xml"] = begin_xml

    return prepare_params


def _perform_params_from(
    base_params: Mapping[str, MigrationParamValue], uri_out: str | None
) -> dict[str, MigrationParamValue]:
    """Populate ``migrate_uri`` from target ``prepare3_params`` if absent.

    :param base_params: base migration parameters.
    :param uri_out: transport URI suggested by target ``prepare3_params``.
    :returns: parameters for source ``perform3_params``.
    """
    perform_params = dict(base_params)
    if uri_out and "migrate_uri" not in perform_params:
        perform_params["migrate_uri"] = uri_out

    return perform_params


def _begin_step(
    domain: DomainRef,
    params: Mapping[str, MigrationParamValue],
    flags: int,
) -> Generator[
    tuple[Literal["source", "target"], Operation[Any]],
    Any,
    types.DomainMigrateBegin3ParamsRet,
]:
    """Yield source ``begin3_params`` step.

    :param domain: source domain reference.
    :param params: migration parameters.
    :param flags: migration flags.
    :returns: ``begin3_params`` result struct.
    """
    op = migrate_domain_begin3_params(domain, params, flags=flags)
    return cast(types.DomainMigrateBegin3ParamsRet, (yield ("source", op)))


def _prepare_step(
    params: Mapping[str, MigrationParamValue],
    cookie_in: bytes,
    flags: int,
) -> Generator[
    tuple[Literal["source", "target"], Operation[Any]],
    Any,
    types.DomainMigratePrepare3ParamsRet,
]:
    """Yield target ``prepare3_params`` step.

    :param params: prepare parameters including ``destination_xml``.
    :param cookie_in: cookie from ``begin3_params``.
    :param flags: migration flags.
    :returns: ``prepare3_params`` result struct.
    """
    op = migrate_domain_prepare3_params(params, cookie_in, flags=flags)
    return cast(types.DomainMigratePrepare3ParamsRet, (yield ("target", op)))


def _perform_step(
    domain: DomainRef,
    dconn_uri: str | None,
    params: Mapping[str, MigrationParamValue],
    cookie_in: bytes,
    flags: int,
) -> Generator[tuple[Literal["source", "target"], Operation[Any]], Any, bytes]:
    """Yield source ``perform3_params`` step.

    :param domain: source domain reference.
    :param dconn_uri: optional destination URI.
    :param params: perform parameters including ``migrate_uri``.
    :param cookie_in: cookie from ``prepare3_params``.
    :param flags: migration flags.
    :returns: source ``cookie_out``.
    """
    op = migrate_domain_perform3_params(
        domain, dconn_uri, params, cookie_in, flags=flags
    )
    return cast(bytes, (yield ("source", op)))


def _finish_step(
    params: Mapping[str, MigrationParamValue],
    cookie_in: bytes,
    flags: int,
    *,
    cancelled: bool,
) -> Generator[
    tuple[Literal["source", "target"], Operation[Any]],
    Any,
    types.DomainMigrateFinish3ParamsRet,
]:
    """Yield target ``finish3_params`` step.

    :param params: migration parameters.
    :param cookie_in: cookie from ``perform3_params`` or ``prepare3_params``.
    :param flags: migration flags.
    :param cancelled: whether target should roll back.
    :returns: ``finish3_params`` result struct.
    """
    op = migrate_domain_finish3_params(
        params, cookie_in, flags=flags, cancelled=cancelled
    )
    return cast(types.DomainMigrateFinish3ParamsRet, (yield ("target", op)))


def _confirm_step(
    domain: DomainRef,
    params: Mapping[str, MigrationParamValue],
    cookie_in: bytes,
    flags: int,
    *,
    cancelled: bool,
) -> Generator[tuple[Literal["source", "target"], Operation[Any]], Any]:
    """Yield source ``confirm3_params`` step.

    :param domain: source domain reference.
    :param params: migration parameters.
    :param cookie_in: cookie from ``finish3_params`` or earlier step.
    :param flags: migration flags.
    :param cancelled: whether source should recover from failed migration.
    """
    op = migrate_domain_confirm3_params(
        domain, params, cookie_in, flags=flags, cancelled=cancelled
    )
    yield ("source", op)


def _lookup_target_domain(
    dom: types.NonnullDomain,
) -> Generator[tuple[Literal["source", "target"], Operation[Any]], Any, Domain]:
    """Fetch the migrated ``Domain`` XML model from the target connection.

    :param dom: handle struct returned by ``finish3_params``.
    :returns: migrated ``Domain`` model.
    """
    target_ref = _domain_ref(dom)
    return cast(Domain, (yield ("target", lookup_domain(target_ref))))


def _prepare_with_rollback(
    domain: DomainRef,
    base_params: Mapping[str, MigrationParamValue],
    prepare_params: Mapping[str, MigrationParamValue],
    begin_cookie: bytes,
    flags: int,
) -> Generator[
    tuple[Literal["source", "target"], Operation[Any]],
    Any,
    types.DomainMigratePrepare3ParamsRet,
]:
    """Run ``prepare3_params`` on target; confirm cancelled on failure.

    :param domain: source domain reference.
    :param base_params: common migration parameters.
    :param prepare_params: parameters including ``destination_xml``.
    :param begin_cookie: cookie from ``begin3_params``.
    :param flags: migration flags.
    :returns: reply from ``prepare3_params``.
    """
    try:
        return (yield from _prepare_step(prepare_params, begin_cookie, flags))
    except BaseException:
        yield from _abort_confirm(domain, base_params, begin_cookie, flags)
        raise


def _perform_with_rollback(
    domain: DomainRef,
    dconn_uri: str | None,
    base_params: Mapping[str, MigrationParamValue],
    perform_params: Mapping[str, MigrationParamValue],
    prepare_cookie: bytes,
    flags: int,
) -> Generator[tuple[Literal["source", "target"], Operation[Any]], Any, bytes]:
    """Run ``perform3_params`` on source; finish and confirm cancelled on failure.

    :param domain: source domain reference.
    :param dconn_uri: optional destination URI.
    :param base_params: common migration parameters.
    :param perform_params: parameters including ``migrate_uri``.
    :param prepare_cookie: cookie from ``prepare3_params``.
    :param flags: migration flags.
    :returns: cookie from ``perform3_params``.
    """
    try:
        return (
            yield from _perform_step(
                domain, dconn_uri, perform_params, prepare_cookie, flags
            )
        )
    except BaseException:
        finish_cookie = yield from _abort_finish(base_params, prepare_cookie, flags)
        rollback_cookie = finish_cookie or prepare_cookie
        yield from _abort_confirm(domain, base_params, rollback_cookie, flags)
        raise


def _finish_with_rollback(
    domain: DomainRef,
    base_params: Mapping[str, MigrationParamValue],
    perform_cookie: bytes,
    flags: int,
) -> Generator[
    tuple[Literal["source", "target"], Operation[Any]],
    Any,
    types.DomainMigrateFinish3ParamsRet,
]:
    """Run ``finish3_params`` on target; confirm cancelled on failure.

    :param domain: source domain reference.
    :param base_params: common migration parameters.
    :param perform_cookie: cookie from ``perform3_params``.
    :param flags: migration flags.
    :returns: reply from ``finish3_params``.
    """
    try:
        return (
            yield from _finish_step(base_params, perform_cookie, flags, cancelled=False)
        )
    except BaseException:
        yield from _abort_confirm(domain, base_params, perform_cookie, flags)
        raise


def _abort_finish(
    base_params: Mapping[str, MigrationParamValue],
    cookie: bytes,
    flags: int,
) -> Generator[tuple[Literal["source", "target"], Operation[Any]], Any, bytes]:
    """Best-effort ``finish3_params(..., cancelled=True)`` on target.

    :param base_params: common migration parameters.
    :param cookie: cookie from ``prepare3_params``.
    :param flags: migration flags.
    :returns: returned cookie or empty bytes if abort fails.
    """
    try:
        ret = yield from _finish_step(base_params, cookie, flags, cancelled=True)
        return ret.cookie_out
    except Exception:
        return b""


def _abort_confirm(
    domain: DomainRef,
    base_params: Mapping[str, MigrationParamValue],
    cookie: bytes,
    flags: int,
) -> Generator[tuple[Literal["source", "target"], Operation[Any]], Any]:
    """Best-effort ``confirm3_params(..., cancelled=True)`` on source.

    :param domain: source domain reference.
    :param base_params: common migration parameters.
    :param cookie: last available migration cookie.
    :param flags: migration flags.
    """
    try:
        yield from _confirm_step(domain, base_params, cookie, flags, cancelled=True)
    except Exception:
        return


def _domain_ref(dom: types.NonnullDomain) -> str:
    """Choose UUID or name to look up a finished target domain.

    :param dom: handle struct returned by ``finish3_params``.
    :returns: UUID string when populated, else domain name.
    """
    if len(dom.uuid) == 16 and dom.uuid != b"\x00" * 16:
        return str(uuid.UUID(bytes=dom.uuid))

    return dom.name
