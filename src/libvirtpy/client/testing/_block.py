"""Domain block jobs, I/O tuning, and filesystem trim for FakeLibvirt."""

from libvirtpy.client.testing._common import (
    Action,
    Arguments,
    _Entry,
    _int,
    _text,
    _typed_params_map,
)
from libvirtpy.client.testing._state import FakeState, _FakeBlockJob
from libvirtpy.rpc import typed_params
from libvirtpy.rpc.errors import (
    ErrorNumber,
    LibvirtError,
    OperationInvalidError,
)
from libvirtpy.rpc.protocol import types
from libvirtpy.xml.domain import Domain
from libvirtpy.xml.domain.devices import Devices
from libvirtpy.xml.domain.devices.disk import Disk

_BLOCK_JOB_COPY_TYPE = 2
_BLOCK_JOB_ABORT_PIVOT = 1 << 1


class BlockActions(FakeState):
    """Domain block copy, job info, abort/pivot, block IO tune, and fstrim."""

    def _block_actions(self) -> dict[str, Action]:
        return {
            "domain_block_copy": self._block_copy,
            "domain_get_block_job_info": self._get_block_job_info,
            "domain_block_job_abort": self._abort_block_job,
            "domain_get_block_io_tune": self._get_block_io_tune,
            "domain_set_block_io_tune": self._set_block_io_tune,
            "domain_fstrim": self._fstrim,
        }

    def _find_disk(self, entry: _Entry[Domain], target: str) -> tuple[int, Disk]:
        disks = entry.model.devices.disks if entry.model.devices else []
        for idx, disk in enumerate(disks):
            target_dev = getattr(getattr(disk, "target", None), "dev", None)
            source = getattr(disk, "source", None)
            source_file = getattr(source, "file", None)
            source_dev = getattr(source, "dev", None)
            if target in (target_dev, source_file, source_dev):
                return idx, disk

        raise LibvirtError(f"disk {target} not found", code=ErrorNumber.INVALID_ARG)

    def _block_copy(self, arguments: Arguments) -> None:
        entry = self._require_running(arguments)
        path = _text(arguments, "path")
        destxml = _text(arguments, "destxml")
        self._find_disk(entry, path)

        params = _typed_params_map(arguments["params"])
        raw_bw = params.get("bandwidth", 0)
        bandwidth = raw_bw if isinstance(raw_bw, int) else 0
        self._block_jobs[(entry.model.name, path)] = _FakeBlockJob(
            path=path,
            dest_xml=destxml,
            job_type=_BLOCK_JOB_COPY_TYPE,
            bandwidth=bandwidth,
        )

    def _get_block_job_info(
        self, arguments: Arguments
    ) -> types.DomainGetBlockJobInfoRet:
        entry = self._domain(arguments)
        path = _text(arguments, "path")
        job = self._block_jobs.get((entry.model.name, path))
        if job is None:
            return types.DomainGetBlockJobInfoRet(
                found=0, type=0, bandwidth=0, cur=0, end=0
            )

        return types.DomainGetBlockJobInfoRet(
            found=1,
            type=job.job_type,
            bandwidth=job.bandwidth,
            cur=job.cur,
            end=job.end,
        )

    def _abort_block_job(self, arguments: Arguments) -> None:
        entry = self._domain(arguments)
        path = _text(arguments, "path")
        flags = _int(arguments, "flags")
        job = self._block_jobs.pop((entry.model.name, path), None)
        if job is None:
            raise OperationInvalidError(
                f"no block job for {path}", code=ErrorNumber.OPERATION_INVALID
            )

        if flags & _BLOCK_JOB_ABORT_PIVOT:
            self._pivot_disk(entry, path, job.dest_xml)

    def _pivot_disk(self, entry: _Entry[Domain], path: str, destxml: str) -> None:
        idx, old_disk = self._find_disk(entry, path)
        parsed = Devices.from_xml(f"<devices>{destxml}</devices>")
        if not parsed.disks:
            raise LibvirtError(
                "invalid destination disk XML", code=ErrorNumber.INVALID_ARG
            )

        new_disk = parsed.disks[0]
        if (
            getattr(new_disk, "target", None) is None
            and getattr(old_disk, "target", None) is not None
        ):
            new_disk.target = old_disk.target

        assert entry.model.devices is not None
        entry.model.devices.disks[idx] = new_disk

    def _get_block_io_tune(self, arguments: Arguments) -> types.DomainGetBlockIoTuneRet:
        entry = self._domain(arguments)
        disk = arguments["disk"]
        nparams = _int(arguments, "nparams")
        if disk is None:
            disks = entry.model.devices.disks if entry.model.devices else []
            return types.DomainGetBlockIoTuneRet(params=[], nparams=len(disks))

        if not isinstance(disk, str):
            raise TypeError(f"disk must be str or None, got {disk!r}")

        self._find_disk(entry, disk)
        tune = self._block_io_tune.get((entry.model.name, disk), {})
        wire = typed_params.to_wire(tune)
        if nparams == 0:
            return types.DomainGetBlockIoTuneRet(params=[], nparams=len(wire))

        return types.DomainGetBlockIoTuneRet(
            params=wire[:nparams], nparams=min(nparams, len(wire))
        )

    def _set_block_io_tune(self, arguments: Arguments) -> None:
        entry = self._domain(arguments)
        disk = _text(arguments, "disk")
        self._find_disk(entry, disk)
        updates = _typed_params_map(arguments["params"])
        current = self._block_io_tune.setdefault((entry.model.name, disk), {})
        current.update(updates)

    def _fstrim(self, arguments: Arguments) -> None:
        entry = self._require_running(arguments)
        mount_point = arguments["mount_point"]
        if mount_point is not None and not isinstance(mount_point, str):
            raise TypeError(f"mount_point must be str or None, got {mount_point!r}")

        minimum = _int(arguments, "minimum")
        flags = _int(arguments, "flags")
        self._fstrim_calls.append((entry.model.name, mount_point, minimum, flags))
