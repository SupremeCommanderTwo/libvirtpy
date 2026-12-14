"""Tests for new FakeLibvirt handlers: blockcopy/pivot, IO tune, fstrim, pools, FDs."""

import asyncio
import os
import uuid
from collections.abc import Generator

import pytest

from libvirtpy.client import (
    AsyncFakeTransport,
    AsyncLibvirtClient,
    FakeLibvirt,
    LibvirtClient,
)
from libvirtpy.client._runner import run_sync
from libvirtpy.client.operations import _common as ops_common
from libvirtpy.client.references import (
    domain_lookup,
    host_interface_lookup,
    volume_lookup,
)
from libvirtpy.client.transport import Handle, Request
from libvirtpy.rpc.errors import LibvirtError
from libvirtpy.xml.backup import Checkpoint
from libvirtpy.xml.interface import HostInterface
from libvirtpy.xml.snapshot import Snapshot
from libvirtpy.xml.storage import Pool, Volume

DOMAIN_WITH_DISK = (
    "<domain type='kvm'>"
    "<name>storage-vm</name>"
    "<memory>1024</memory>"
    "<devices>"
    "<disk type='file' device='disk'>"
    "<driver name='qemu' type='qcow2'/>"
    "<source file='/var/lib/libvirt/images/src.qcow2'/>"
    "<target dev='vda' bus='virtio'/>"
    "</disk>"
    "<graphics type='spice' port='-1'/>"
    "</devices>"
    "</domain>"
)

DEST_DISK_XML = (
    "<disk type='file' device='disk'>"
    "<driver name='qemu' type='qcow2'/>"
    "<source file='/var/lib/libvirt/images/dst.qcow2'/>"
    "<target dev='vda' bus='virtio'/>"
    "</disk>"
)


def test_fake_block_copy_progress_and_pivot() -> None:
    fake = FakeLibvirt()
    with LibvirtClient(fake) as client:
        vm = client.define_domain(DOMAIN_WITH_DISK)
        client.start_domain(vm)

        client.copy_domain_block(vm, "vda", DEST_DISK_XML, {"bandwidth": 100})
        info = client.get_domain_block_job_info(vm, "vda")
        assert info.found == 1
        assert info.type == 2
        assert info.bandwidth == 100
        assert info.cur == info.end

        # Pivot with VIR_DOMAIN_BLOCK_JOB_ABORT_PIVOT (1 << 1).
        client.abort_domain_block_job(vm, "vda", flags=2)
        after = client.get_domain_block_job_info(vm, "vda")
        assert after.found == 0

        updated = client.lookup_domain("storage-vm")
        assert updated.devices is not None
        disk = updated.devices.disks[0]
        assert getattr(disk.source, "file", None) == "/var/lib/libvirt/images/dst.qcow2"


def test_fake_block_io_tune_and_fstrim_and_pool_sources() -> None:
    async def run() -> None:
        fake = FakeLibvirt()
        async with AsyncLibvirtClient(AsyncFakeTransport(fake)) as client:
            vm = await client.define_domain(DOMAIN_WITH_DISK)
            await client.start_domain(vm)

            await client.set_domain_block_io_tune(
                vm,
                "vda",
                {"total_bytes_sec": 10_000_000, "read_iops_sec": 500},
            )
            tune = await client.get_domain_block_io_tune(vm, "vda")
            assert tune == {"total_bytes_sec": 10_000_000, "read_iops_sec": 500}

            await client.trim_domain_filesystems(vm, "/mnt/data", minimum=4096)
            assert fake._fstrim_calls == [("storage-vm", "/mnt/data", 4096, 0)]

            netfs = await client.find_pool_sources("netfs")
            assert "<sources>" in netfs
            assert "nfs.example" in netfs

            with pytest.raises(LibvirtError):
                await client.set_domain_block_io_tune(
                    vm, "missing-disk", {"total_bytes_sec": 1}
                )

    asyncio.run(run())


def test_fake_fd_handlers_and_graphics_socketpair() -> None:
    fake = FakeLibvirt()
    with LibvirtClient(fake) as client:
        vm = client.define_domain(DOMAIN_WITH_DISK)
        client.start_domain(vm)

        r_fd, w_fd = os.pipe()
        try:
            client.open_domain_graphics(vm, 0, r_fd)
            client.associate_domain_fd(vm, "disk-fds", [r_fd])
            assert fake._associated_fds[("storage-vm", "disk-fds")] == 1
        finally:
            os.close(r_fd)
            os.close(w_fd)

        client_fd = client.open_domain_graphics_fd(vm, 0)
        try:
            assert fake._open_sockets
            fake._open_sockets[-1].sendall(b"ping")
            assert os.read(client_fd, 16) == b"ping"
        finally:
            os.close(client_fd)

        with_files = client.create_domain_xml_with_files(
            "<domain type='kvm'><name>transient-fd</name></domain>", ()
        )
        assert with_files.name == "transient-fd"

        defined = client.define_domain(
            "<domain type='kvm'><name>def-fd</name></domain>"
        )
        started = client.create_domain_with_files(defined, ())
        assert started.name == "def-fd"

        handle = run_sync(ops_common.one_handle(domain_lookup("storage-vm")), fake.call)
        with pytest.raises(LibvirtError, match="expected 1 fd"):
            fake.call(
                Request("domain_open_graphics", {"dom": handle, "idx": 0, "flags": 0})
            )


def test_fake_storage_objects_and_block_error_branches() -> None:
    fake = FakeLibvirt()
    with LibvirtClient(fake) as client:
        assert "images" in client.find_pool_sources("dir")
        assert "libvirt_vg" in client.find_pool_sources("logical")
        assert client.find_pool_sources("iscsi") == "<sources/>"
        with pytest.raises(LibvirtError, match="must not be empty"):
            client.find_pool_sources("")

        pool = client.create_pool(
            "<pool type='dir'><name>tmp-pool</name>"
            "<target><path>/tmp/pool</path></target></pool>"
        )
        with pytest.raises(LibvirtError, match="active"):
            client.delete_pool(pool)
        client.refresh_pool(pool)
        client.destroy_pool(pool)

        def_pool = client.define_pool(
            "<pool type='dir'><name>p2</name>"
            "<target><path>/tmp/p2</path></target></pool>"
        )
        with pytest.raises(LibvirtError, match="not active"):
            client.refresh_pool(def_pool)
        client.start_pool(def_pool)
        vol = client.create_pool_volume(
            def_pool, "<volume><name>v1</name><capacity>1024</capacity></volume>"
        )
        assert client.lookup_pool_volume(def_pool, vol.key or "/tmp/p2/v1").name == "v1"
        vol_h = run_sync(
            ops_common.one_handle(volume_lookup(Handle(name="p2"), Volume(name="v1"))),
            fake.call,
        )
        assert vol_h.name == "v1"
        with pytest.raises(LibvirtError):
            client.lookup_pool_volume(def_pool, "missing-vol")

        iface_xml = (
            "<interface type='ethernet' name='eth9'>"
            "<mac address='52:54:00:11:22:33'/></interface>"
        )
        iface = client.define_host_interface(iface_xml)
        assert iface.name == "eth9"
        mac_h = run_sync(
            ops_common.one_handle(host_interface_lookup("52:54:00:11:22:33")), fake.call
        )
        assert mac_h.name == "eth9"
        model_h = run_sync(
            ops_common.one_handle(
                host_interface_lookup(HostInterface.from_xml(iface_xml))
            ),
            fake.call,
        )
        assert model_h.name == "eth9"

        dev = client.create_node_device("<device><name>dev_custom</name></device>")
        assert client.lookup_node_device(dev.name).name == "dev_custom"
        client.destroy_node_device(dev)
        with pytest.raises(LibvirtError):
            client.lookup_node_device("dev_custom")

        sec_id = str(uuid.uuid4())
        client.define_secret(
            f"<secret ephemeral='no' private='yes'><uuid>{sec_id}</uuid></secret>"
        )
        with pytest.raises(LibvirtError, match="private"):
            client.get_secret_value(sec_id)

        sec_id2 = str(uuid.uuid4())
        client.define_secret(
            f"<secret ephemeral='no' private='no'><uuid>{sec_id2}</uuid></secret>"
        )
        with pytest.raises(LibvirtError, match="no value"):
            client.get_secret_value(sec_id2)

        vm = client.define_domain(DOMAIN_WITH_DISK)
        client.start_domain(vm)
        with pytest.raises(LibvirtError, match="no block job"):
            client.abort_domain_block_job(vm, "vda")
        client.copy_domain_block(vm, "vda", "<notdisk/>")
        with pytest.raises(LibvirtError, match="invalid destination disk XML"):
            client.abort_domain_block_job(vm, "vda", flags=2)


def test_operation_common_and_reference_type_guards() -> None:
    def _bogus(_req: Request) -> object:
        return object()

    with pytest.raises(TypeError, match="Handle"):
        run_sync(ops_common.one_handle(Request("connect_get_version")), _bogus)
    with pytest.raises(TypeError, match="Handles"):
        run_sync(ops_common.many_handles(Request("connect_get_version")), _bogus)
    with pytest.raises(TypeError, match="expected text"):
        ops_common.as_text(123)
    with pytest.raises(TypeError, match="expected a number"):
        ops_common.as_int("nope")
    with pytest.raises(TypeError, match="typed parameters"):
        ops_common.as_params([])
    with pytest.raises(TypeError, match="Pool"):
        ops_common.as_struct("bad", Pool)
    with pytest.raises(TypeError, match="expected a list"):
        ops_common.as_list("bad")
    with pytest.raises(TypeError, match="expected bytes"):
        ops_common.as_bytes("bad")
    with pytest.raises(TypeError, match="nparams"):
        ops_common.parameter_count(object())
    with pytest.raises(TypeError, match="params"):
        ops_common.parameters_of(object())

    def _not_a_handle() -> Generator[Request, object, object]:
        yield Request("connect_get_version")
        return "not-a-handle"

    with pytest.raises(TypeError, match="expected a Handle"):
        run_sync(ops_common.as_handle(_not_a_handle()), _bogus)

    fake = FakeLibvirt()
    fake.call(
        Request(
            "domain_define_xml_flags",
            {"xml": "<domain type='kvm'><name>vm</name></domain>", "flags": 0},
        )
    )
    with pytest.raises(TypeError, match="snapshot is found by name"):
        run_sync(
            ops_common.on_snapshot("vm", Snapshot(), "domain_snapshot_delete"),
            fake.call,
        )
    with pytest.raises(TypeError, match="checkpoint is found by name"):
        run_sync(
            ops_common.on_checkpoint("vm", Checkpoint(), "domain_checkpoint_delete"),
            fake.call,
        )
