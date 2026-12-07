"""Pydantic models that parse and generate libvirt XML.

The root of every document type is re-exported here; its parts live in the
package of the document (``libvirtpy.xml.domain``, ``libvirtpy.xml.network``, ...).
"""

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from libvirtpy.errors import LibvirtPyError
    from libvirtpy.xml._types import OnOff, PresenceFlag, SizeUnit, Uuid, YesNo
    from libvirtpy.xml.backup import Backup, Checkpoint
    from libvirtpy.xml.capabilities import (
        Capabilities,
        DomainCapabilities,
        StoragePoolCapabilities,
    )
    from libvirtpy.xml.domain import Domain
    from libvirtpy.xml.interface import HostInterface
    from libvirtpy.xml.network import Network, NetworkPort
    from libvirtpy.xml.nodedev import Device
    from libvirtpy.xml.nwfilter import Filter, FilterBinding
    from libvirtpy.xml.secret import Secret
    from libvirtpy.xml.snapshot import Snapshot
    from libvirtpy.xml.storage import Pool, Volume
    from libvirtpy.xml.sysinfo import Sysinfo

__all__ = [
    "Backup",
    "Capabilities",
    "Checkpoint",
    "Device",
    "Domain",
    "DomainCapabilities",
    "Filter",
    "FilterBinding",
    "HostInterface",
    "LibvirtPyError",
    "Network",
    "NetworkPort",
    "OnOff",
    "Pool",
    "PresenceFlag",
    "Secret",
    "SizeUnit",
    "Snapshot",
    "StoragePoolCapabilities",
    "Sysinfo",
    "Uuid",
    "Volume",
    "YesNo",
]

_EXPORTS: dict[str, tuple[str, str]] = {
    "Backup": ("libvirtpy.xml.backup", "Backup"),
    "Capabilities": ("libvirtpy.xml.capabilities", "Capabilities"),
    "Checkpoint": ("libvirtpy.xml.backup", "Checkpoint"),
    "Device": ("libvirtpy.xml.nodedev", "Device"),
    "Domain": ("libvirtpy.xml.domain", "Domain"),
    "DomainCapabilities": ("libvirtpy.xml.capabilities", "DomainCapabilities"),
    "Filter": ("libvirtpy.xml.nwfilter", "Filter"),
    "FilterBinding": ("libvirtpy.xml.nwfilter", "FilterBinding"),
    "HostInterface": ("libvirtpy.xml.interface", "HostInterface"),
    "LibvirtPyError": ("libvirtpy.errors", "LibvirtPyError"),
    "Network": ("libvirtpy.xml.network", "Network"),
    "NetworkPort": ("libvirtpy.xml.network", "NetworkPort"),
    "OnOff": ("libvirtpy.xml._types", "OnOff"),
    "Pool": ("libvirtpy.xml.storage", "Pool"),
    "PresenceFlag": ("libvirtpy.xml._types", "PresenceFlag"),
    "Secret": ("libvirtpy.xml.secret", "Secret"),
    "SizeUnit": ("libvirtpy.xml._types", "SizeUnit"),
    "Snapshot": ("libvirtpy.xml.snapshot", "Snapshot"),
    "StoragePoolCapabilities": (
        "libvirtpy.xml.capabilities",
        "StoragePoolCapabilities",
    ),
    "Sysinfo": ("libvirtpy.xml.sysinfo", "Sysinfo"),
    "Uuid": ("libvirtpy.xml._types", "Uuid"),
    "Volume": ("libvirtpy.xml.storage", "Volume"),
    "YesNo": ("libvirtpy.xml._types", "YesNo"),
}


def __getattr__(name: str) -> object:
    """Import a re-exported model or helper only when it is first accessed.

    :param name: the attribute name requested from ``libvirtpy.xml``.
    :returns: the exported object.
    :raises AttributeError: if ``name`` is not in ``__all__``.
    """
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    module_name, attribute_name = target
    value = getattr(importlib.import_module(module_name), attribute_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """List the public exports of ``libvirtpy.xml``.

    :returns: the sorted export names.
    """
    return list(__all__)
