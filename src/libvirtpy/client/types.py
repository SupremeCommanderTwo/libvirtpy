"""Plain result types of the client that are not XML models."""

from dataclasses import dataclass
from enum import IntEnum, IntFlag

from libvirtpy.rpc.typed_params import TypedValue

__all__ = ["DomainInfo", "DomainState", "JobStats", "MigrationFlags", "VcpuStatus"]


class MigrationFlags(IntFlag):
    """Flags for ``migrate_domain`` and ``migrate_domain_*3_params``."""

    LIVE = 1 << 0
    PEER2PEER = 1 << 1
    TUNNELLED = 1 << 2
    PERSIST_DEST = 1 << 3
    UNDEFINE_SOURCE = 1 << 4
    PAUSED = 1 << 5
    NON_SHARED_DISK = 1 << 6
    NON_SHARED_INC = 1 << 7
    CHANGE_PROTECTION = 1 << 8
    UNSAFE = 1 << 9
    OFFLINE = 1 << 10
    COMPRESSED = 1 << 11
    ABORT_ON_ERROR = 1 << 12
    AUTO_CONVERGE = 1 << 13
    RDMA_PIN_ALL = 1 << 14
    POSTCOPY = 1 << 15
    TLS = 1 << 16
    PARALLEL = 1 << 17
    NON_SHARED_SYNCHRONOUS_WRITES = 1 << 18
    POSTCOPY_RESUME = 1 << 19
    ZEROCOPY = 1 << 20


class DomainState(IntEnum):
    """The run state of a domain (``virDomainState``)."""

    NOSTATE = 0
    RUNNING = 1
    BLOCKED = 2
    PAUSED = 3
    SHUTDOWN = 4
    SHUTOFF = 5
    CRASHED = 6
    PMSUSPENDED = 7


@dataclass(frozen=True)
class DomainInfo:
    """Run time numbers of a domain (``virDomainInfo``)."""

    state: DomainState
    max_memory_kib: int
    memory_kib: int
    vcpus: int
    cpu_time_ns: int


@dataclass(frozen=True)
class JobStats:
    """The progress of a long-running job of a domain (``virDomainGetJobStats``)."""

    type: int
    """``virDomainJobType``: 0 none, 1 bounded, 2 unbounded, 3 completed, 4 failed,
    5 cancelled."""
    parameters: dict[str, TypedValue]
    """The statistics by name, e.g. ``time_elapsed`` or ``data_total``."""


@dataclass(frozen=True)
class VcpuStatus:
    """One virtual CPU of a running domain (``virDomainGetVcpus``)."""

    number: int
    """The vCPU number inside the domain."""
    state: int
    """``virVcpuState``: 0 offline, 1 running, 2 blocked."""
    cpu_time_ns: int
    """CPU time used, in nanoseconds."""
    running_on: int
    """The host CPU it runs on; negative if not running."""
    pinned_to: list[int]
    """The host CPUs it may run on."""
