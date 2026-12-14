"""Tests for v3 migration RPC operations and ``migrate_domain`` coordinator."""

import asyncio

import pytest

from libvirtpy.client import (
    AsyncFakeTransport,
    AsyncLibvirtClient,
    DomainState,
    FakeLibvirt,
    LibvirtClient,
    MigrationFlags,
)
from libvirtpy.client.transport import Request
from libvirtpy.rpc.errors import ErrorNumber, LibvirtError

DOMAIN_XML = "<domain type='kvm'><name>web1</name><memory>1024</memory></domain>"


class _FailingFake(FakeLibvirt):
    """FakeLibvirt that raises a LibvirtError on specified procedures."""

    def __init__(self, *fail_on: str) -> None:
        super().__init__()
        self._fail_on = set(fail_on)

    def call(self, request: Request) -> object:
        if request.procedure in self._fail_on:
            self.requests.append(request)
            raise LibvirtError(
                f"injected failure in {request.procedure}",
                code=ErrorNumber.OPERATION_FAILED,
            )
        return super().call(request)


def _procedures(fake: FakeLibvirt) -> list[str]:
    return [r.procedure for r in fake.requests]


def _setup_source() -> tuple[FakeLibvirt, LibvirtClient]:
    source_fake = FakeLibvirt()
    source = LibvirtClient(source_fake)
    vm = source.define_domain(DOMAIN_XML)
    source.start_domain(vm)
    return source_fake, source


def test_sync_coordinated_migration_happy_path() -> None:
    source_fake, source = _setup_source()
    target_fake = FakeLibvirt()
    target = LibvirtClient(target_fake)

    migrated = source.migrate_domain(
        "web1",
        target,
        uri="tcp://10.0.0.2:49152",
        params={"bandwidth": 100, "migrate_disks": ["vda", "vdb"]},
        flags=MigrationFlags.LIVE
        | MigrationFlags.PERSIST_DEST
        | MigrationFlags.UNDEFINE_SOURCE,
    )

    assert migrated is not None
    assert migrated.name == "web1"
    assert target.get_domain_state("web1") == DomainState.RUNNING
    assert source.list_domains() == []
    assert "domain_migrate_begin3_params" in _procedures(source_fake)
    assert "domain_migrate_perform3_params" in _procedures(source_fake)
    assert "domain_migrate_confirm3_params" in _procedures(source_fake)
    assert "domain_migrate_prepare3_params" in _procedures(target_fake)
    assert "domain_migrate_finish3_params" in _procedures(target_fake)


def test_async_coordinated_migration_happy_path_and_paused_flag() -> None:
    async def run() -> None:
        source_fake = FakeLibvirt()
        target_fake = FakeLibvirt()
        async with (
            AsyncLibvirtClient(AsyncFakeTransport(source_fake)) as source,
            AsyncLibvirtClient(AsyncFakeTransport(target_fake)) as target,
        ):
            vm = await source.define_domain(DOMAIN_XML)
            await source.start_domain(vm)

            migrated = await source.migrate_domain(
                vm,
                target,
                flags=MigrationFlags.LIVE | MigrationFlags.PAUSED,
            )

            assert migrated is not None
            assert migrated.name == "web1"
            assert await target.get_domain_state("web1") == DomainState.PAUSED
            assert await source.get_domain_state("web1") == DomainState.SHUTOFF

    asyncio.run(run())


@pytest.mark.parametrize(
    ("fail_side", "fail_proc"),
    [
        ("target", "domain_migrate_prepare3_params"),
        ("source", "domain_migrate_perform3_params"),
        ("target", "domain_migrate_finish3_params"),
    ],
)
def test_migration_rollback_calls_confirm3_cancelled(
    fail_side: str, fail_proc: str
) -> None:
    async def run() -> None:
        source_fake: FakeLibvirt = (
            _FailingFake(fail_proc) if fail_side == "source" else FakeLibvirt()
        )
        target_fake: FakeLibvirt = (
            _FailingFake(fail_proc) if fail_side == "target" else FakeLibvirt()
        )
        async with (
            AsyncLibvirtClient(AsyncFakeTransport(source_fake)) as source,
            AsyncLibvirtClient(AsyncFakeTransport(target_fake)) as target,
        ):
            vm = await source.define_domain(DOMAIN_XML)
            await source.start_domain(vm)

            with pytest.raises(LibvirtError, match=fail_proc):
                await source.migrate_domain(
                    vm,
                    target,
                    flags=MigrationFlags.LIVE | MigrationFlags.PERSIST_DEST,
                )

            assert await source.get_domain_state("web1") == DomainState.RUNNING
            assert await target.list_domains() == []

            confirm_reqs = [
                r
                for r in source_fake.requests
                if r.procedure == "domain_migrate_confirm3_params"
            ]
            assert len(confirm_reqs) == 1
            assert confirm_reqs[0].arguments["cancelled"] == 1

            if fail_proc == "domain_migrate_perform3_params":
                finish_reqs = [
                    r
                    for r in target_fake.requests
                    if r.procedure == "domain_migrate_finish3_params"
                ]
                assert len(finish_reqs) == 1
                assert finish_reqs[0].arguments["cancelled"] == 1

    asyncio.run(run())


def test_p2p_and_validation_errors() -> None:
    async def run() -> None:
        source_fake = FakeLibvirt()
        async with AsyncLibvirtClient(AsyncFakeTransport(source_fake)) as source:
            vm = await source.define_domain(DOMAIN_XML)
            await source.start_domain(vm)

            with pytest.raises(ValueError, match="target_client is required"):
                await source.migrate_domain(vm)

            with pytest.raises(ValueError, match="dconn_uri is required"):
                await source.migrate_domain(
                    vm, flags=MigrationFlags.PEER2PEER | MigrationFlags.LIVE
                )

            result = await source.migrate_domain(
                vm,
                dconn_uri="qemu+tls://dest/system",
                params={"bandwidth": 250},
                flags=(
                    MigrationFlags.LIVE
                    | MigrationFlags.PEER2PEER
                    | MigrationFlags.TUNNELLED
                    | MigrationFlags.NON_SHARED_DISK
                    | MigrationFlags.UNDEFINE_SOURCE
                ),
            )
            assert result is None
            assert await source.list_domains() == []
            perform_req = next(
                r
                for r in source_fake.requests
                if r.procedure == "domain_migrate_perform3_params"
            )
            assert perform_req.arguments["dconnuri"] == "qemu+tls://dest/system"

    asyncio.run(run())


def test_individual_step_rpcs_including_prepare_tunnel3_params() -> None:
    _source_fake, source = _setup_source()
    target_fake = FakeLibvirt()
    target = LibvirtClient(target_fake)

    begin_ret = source.migrate_domain_begin3_params("web1", {"bandwidth": 50}, flags=1)
    assert begin_ret.cookie_out
    assert "<name>web1</name>" in begin_ret.xml

    tunnel_cookie = target.migrate_domain_prepare_tunnel3_params(
        {"destination_xml": begin_ret.xml}, begin_ret.cookie_out, flags=1
    )
    assert isinstance(tunnel_cookie, bytes) and tunnel_cookie


@pytest.mark.parametrize(
    ("fail_side", "fail_proc"),
    [
        ("target", "domain_migrate_prepare3_params"),
        ("source", "domain_migrate_perform3_params"),
        ("target", "domain_migrate_finish3_params"),
    ],
)
def test_sync_migration_rollback_and_double_failure_resilience(
    fail_side: str, fail_proc: str
) -> None:
    source_fake: FakeLibvirt = (
        _FailingFake(fail_proc, "domain_migrate_confirm3_params")
        if fail_side == "source"
        else _FailingFake("domain_migrate_confirm3_params")
    )
    target_fake: FakeLibvirt = (
        _FailingFake(fail_proc) if fail_side == "target" else FakeLibvirt()
    )
    source = LibvirtClient(source_fake)
    target = LibvirtClient(target_fake)

    vm = source.define_domain(DOMAIN_XML)
    source.start_domain(vm)

    with pytest.raises(LibvirtError, match=fail_proc):
        source.migrate_domain(vm, target, flags=MigrationFlags.LIVE)

    assert target.list_domains() == []

    # Also test double failure on _abort_finish + offline rename + zero UUID fallback.
    perform_fail_source = _FailingFake("domain_migrate_perform3_params")
    finish_fail_target = _FailingFake("domain_migrate_finish3_params")
    src2 = LibvirtClient(perform_fail_source)
    dst2 = LibvirtClient(finish_fail_target)
    vm2 = src2.define_domain(DOMAIN_XML)
    src2.start_domain(vm2)
    with pytest.raises(LibvirtError, match="domain_migrate_perform3_params"):
        src2.migrate_domain(vm2, dst2, flags=MigrationFlags.LIVE)

    # Offline migration + rename via destination_name + zero-UUID name fallback.
    offline_src = LibvirtClient(FakeLibvirt())
    offline_dst = LibvirtClient(FakeLibvirt())
    off_vm = offline_src.define_domain(DOMAIN_XML)
    renamed = offline_src.migrate_domain(
        off_vm,
        offline_dst,
        params={"destination_name": "web1-copy"},
        flags=MigrationFlags.OFFLINE | MigrationFlags.PERSIST_DEST,
    )
    assert renamed is not None
    assert renamed.name == "web1-copy"
    assert offline_dst.get_domain_state("web1-copy") == DomainState.SHUTOFF

    from libvirtpy.client.migration import _domain_ref
    from libvirtpy.rpc.protocol import types

    assert (
        _domain_ref(types.NonnullDomain(name="by-name", uuid=b"\x00" * 16, id=-1))
        == "by-name"
    )
