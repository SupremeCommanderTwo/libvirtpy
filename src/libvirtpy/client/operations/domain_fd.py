"""Domain operations that pass or receive UNIX file descriptors (``SCM_RIGHTS``)."""

from collections.abc import Sequence

from libvirtpy.client.operations._common import (
    as_int,
    as_xml,
    fetch_model,
    one_handle,
)
from libvirtpy.client.references import DomainRef, domain_lookup
from libvirtpy.client.transport import Operation, Request
from libvirtpy.xml.domain import Domain

__all__ = [
    "associate_domain_fd",
    "create_domain_with_files",
    "create_domain_xml_with_files",
    "open_domain_graphics",
    "open_domain_graphics_fd",
]


def open_domain_graphics(
    domain: DomainRef, index: int, fd: int, *, flags: int = 0
) -> Operation[None]:
    """Attach a client-created socket pair file descriptor to a domain's graphics.

    :param domain: the running domain.
    :param index: index of the graphics device (0 for the first one).
    :param fd: connected socket file descriptor to hand over to the graphics server.
    :param flags: ``virDomainOpenGraphicsFlags`` (e.g. 1 skipauth).
    """
    handle = yield from one_handle(domain_lookup(domain))
    yield Request(
        "domain_open_graphics",
        {"dom": handle, "idx": index, "flags": flags},
        fds=(fd,),
    )


def open_domain_graphics_fd(
    domain: DomainRef, index: int, *, flags: int = 0
) -> Operation[int]:
    """Open a graphics connection and return the daemon-created socket descriptor.

    :param domain: the running domain.
    :param index: index of the graphics device (0 for the first one).
    :param flags: ``virDomainOpenGraphicsFlags`` (e.g. 1 skipauth).
    :returns: an open file descriptor owned by the caller (close it when done).
    """
    handle = yield from one_handle(domain_lookup(domain))
    reply = yield Request(
        "domain_open_graphics_fd",
        {"dom": handle, "idx": index, "flags": flags},
        receive_fds=True,
    )
    return as_int(reply)


def associate_domain_fd(
    domain: DomainRef, name: str, fds: Sequence[int], *, flags: int = 0
) -> Operation[None]:
    """Associate opened file descriptors with a domain under a symbolic name.

    :param domain: the domain.
    :param name: FD group name referenced by the domain's XML configuration.
    :param fds: non-empty sequence of open file descriptors to pass.
    :param flags: ``virDomainFDAssociateFlags``.
    :raises ValueError: if ``fds`` is empty.
    """
    passed = tuple(fds)
    if not passed:
        raise ValueError("fds must contain at least one file descriptor")

    handle = yield from one_handle(domain_lookup(domain))
    yield Request(
        "domain_fd_associate",
        {"dom": handle, "name": name, "flags": flags},
        fds=passed,
    )


def create_domain_with_files(
    domain: DomainRef, fds: Sequence[int], *, flags: int = 0
) -> Operation[Domain]:
    """Start a defined domain while passing pre-opened file descriptors.

    :param domain: the domain to start.
    :param fds: open file descriptors handed to the guest processes.
    :param flags: ``virDomainCreateFlags``.
    :returns: the running domain.
    """
    handle = yield from one_handle(domain_lookup(domain))
    created = yield from one_handle(
        Request(
            "domain_create_with_files",
            {"dom": handle, "flags": flags},
            fds=tuple(fds),
        )
    )
    return (yield from fetch_model("domain_get_xml_desc", created, Domain))


def create_domain_xml_with_files(
    domain: Domain | str, fds: Sequence[int], *, flags: int = 0
) -> Operation[Domain]:
    """Start a transient domain while passing pre-opened file descriptors.

    :param domain: the configuration, as a model or XML text.
    :param fds: open file descriptors handed to the guest processes.
    :param flags: ``virDomainCreateFlags``.
    :returns: the running domain.
    """
    xml = as_xml(domain)
    created = yield from one_handle(
        Request(
            "domain_create_xml_with_files",
            {"xml_desc": xml, "flags": flags},
            fds=tuple(fds),
        )
    )
    return (yield from fetch_model("domain_get_xml_desc", created, Domain))
