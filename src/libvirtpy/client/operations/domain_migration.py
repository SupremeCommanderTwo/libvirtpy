"""Operations that start and tune a migration of a domain."""

from collections.abc import Mapping, Sequence

from libvirtpy.client.operations._common import as_bytes, as_int, as_struct, on_domain
from libvirtpy.client.references import DomainRef
from libvirtpy.client.transport import Operation, Request
from libvirtpy.rpc.protocol import types
from libvirtpy.rpc.typed_params import TypedValue, to_wire, to_wire_many

__all__ = [
    "get_domain_migration_compression_cache",
    "get_domain_migration_max_downtime",
    "get_domain_migration_max_speed",
    "migrate_domain_begin3_params",
    "migrate_domain_confirm3_params",
    "migrate_domain_finish3_params",
    "migrate_domain_perform3_params",
    "migrate_domain_prepare3_params",
    "migrate_domain_prepare_tunnel3_params",
    "restore_domain_with_parameters",
    "save_domain_with_parameters",
    "set_domain_launch_security_state",
    "set_domain_migration_compression_cache",
    "set_domain_migration_max_downtime",
    "set_domain_migration_max_speed",
    "start_domain_migration_post_copy",
]


def get_domain_migration_max_speed(
    domain: DomainRef, *, flags: int = 0
) -> Operation[int]:
    """Return the bandwidth limit of the migration of a domain.

    :param domain: the domain.
    :param flags: ``virDomainMigrateMaxSpeedFlags``: 1 post-copy.
    :returns: the limit in MiB per second; 0 for none.
    """
    reply = yield from on_domain(domain, "domain_migrate_get_max_speed", flags=flags)
    return as_int(reply)


def set_domain_migration_max_speed(
    domain: DomainRef, bandwidth: int, *, flags: int = 0
) -> Operation[None]:
    """Limit the bandwidth of the migration of a domain.

    :param domain: the domain.
    :param bandwidth: MiB per second; 0 for no limit.
    :param flags: ``virDomainMigrateMaxSpeedFlags``: 1 post-copy.
    """
    yield from on_domain(
        domain, "domain_migrate_set_max_speed", bandwidth=bandwidth, flags=flags
    )


def get_domain_migration_max_downtime(
    domain: DomainRef, *, flags: int = 0
) -> Operation[int]:
    """Return the longest pause allowed at the end of a live migration.

    :param domain: the domain.
    :param flags: reserved, 0.
    :returns: the limit in milliseconds.
    """
    reply = yield from on_domain(domain, "domain_migrate_get_max_downtime", flags=flags)
    return as_int(reply)


def set_domain_migration_max_downtime(
    domain: DomainRef, downtime: int, *, flags: int = 0
) -> Operation[None]:
    """Set the longest pause allowed at the end of a live migration.

    :param domain: the domain.
    :param downtime: the limit in milliseconds.
    :param flags: reserved, 0.
    """
    yield from on_domain(
        domain, "domain_migrate_set_max_downtime", downtime=downtime, flags=flags
    )


def get_domain_migration_compression_cache(
    domain: DomainRef, *, flags: int = 0
) -> Operation[int]:
    """Return the size of the cache used to compress a migration.

    :param domain: the domain.
    :param flags: reserved, 0.
    :returns: the size in bytes.
    """
    reply = yield from on_domain(
        domain, "domain_migrate_get_compression_cache", flags=flags
    )
    return as_int(reply)


def set_domain_migration_compression_cache(
    domain: DomainRef, size: int, *, flags: int = 0
) -> Operation[None]:
    """Set the size of the cache used to compress a migration.

    :param domain: the domain.
    :param size: the size in bytes.
    :param flags: reserved, 0.
    """
    yield from on_domain(
        domain, "domain_migrate_set_compression_cache", cache_size=size, flags=flags
    )


def start_domain_migration_post_copy(
    domain: DomainRef, *, flags: int = 0
) -> Operation[None]:
    """Switch a running live migration to post-copy mode.

    :param domain: the domain.
    :param flags: reserved, 0.
    """
    yield from on_domain(domain, "domain_migrate_start_post_copy", flags=flags)


def save_domain_with_parameters(
    domain: DomainRef, parameters: dict[str, TypedValue], *, flags: int = 0
) -> Operation[None]:
    """Save a domain to a file, with the options of the parameter form.

    :param domain: the domain.
    :param parameters: ``file`` (required), ``dom_xml``, ``bandwidth``,
        ``parallel.connections``, ...
    :param flags: ``virDomainSaveRestoreFlags``.
    """
    yield from on_domain(
        domain, "domain_save_params", params=to_wire(parameters), flags=flags
    )


def restore_domain_with_parameters(
    parameters: dict[str, TypedValue], *, flags: int = 0
) -> Operation[None]:
    """Start a domain from a save file, with the options of the parameter form.

    :param parameters: ``file`` (required), ``dom_xml``, ``bandwidth``,
        ``parallel.connections``, ...
    :param flags: ``virDomainSaveRestoreFlags``.
    """
    yield Request(
        "domain_restore_params", {"params": to_wire(parameters), "flags": flags}
    )


def set_domain_launch_security_state(
    domain: DomainRef, parameters: dict[str, TypedValue], *, flags: int = 0
) -> Operation[None]:
    """Set the launch security state of a confidential guest (e.g. its secret).

    :param domain: the domain.
    :param parameters: ``sev-secret``, ``sev-secret-header``, ``sev-secret-set-
        address``.
    :param flags: reserved, 0.
    """
    yield from on_domain(
        domain,
        "domain_set_launch_security_state",
        params=to_wire(parameters),
        flags=flags,
    )


def migrate_domain_begin3_params(
    domain: DomainRef,
    parameters: Mapping[str, TypedValue | Sequence[str]] | None = None,
    *,
    flags: int = 0,
) -> Operation[types.DomainMigrateBegin3ParamsRet]:
    """Run step 1 (``begin3_params``) of a v3 migration on the source host.

    :param domain: the domain to migrate.
    :param parameters: migration typed parameters (``bandwidth``,
        ``migrate_disks``, ``destination_xml``, ...).
    :param flags: ``MigrationFlags`` bitmask.
    :returns: the source cookie and domain XML for the destination.
    """
    reply = yield from on_domain(
        domain,
        "domain_migrate_begin3_params",
        params=to_wire_many(parameters),
        flags=flags,
    )
    return as_struct(reply, types.DomainMigrateBegin3ParamsRet)


def migrate_domain_prepare3_params(
    parameters: Mapping[str, TypedValue | Sequence[str]] | None = None,
    cookie_in: bytes = b"",
    *,
    flags: int = 0,
) -> Operation[types.DomainMigratePrepare3ParamsRet]:
    """Run step 2 (``prepare3_params``) of a v3 migration on the target host.

    :param parameters: migration typed parameters, usually carrying
        ``destination_xml`` from ``begin3_params``.
    :param cookie_in: opaque cookie returned by ``begin3_params``.
    :param flags: ``MigrationFlags`` bitmask.
    :returns: the target cookie and optional target ``uri_out``.
    """
    reply = yield Request(
        "domain_migrate_prepare3_params",
        {
            "params": to_wire_many(parameters),
            "cookie_in": cookie_in,
            "flags": flags,
        },
    )
    return as_struct(reply, types.DomainMigratePrepare3ParamsRet)


def migrate_domain_prepare_tunnel3_params(
    parameters: Mapping[str, TypedValue | Sequence[str]] | None = None,
    cookie_in: bytes = b"",
    *,
    flags: int = 0,
) -> Operation[bytes]:
    """Prepare a tunnelled v3 migration (``prepare_tunnel3_params``) on target.

    :param parameters: migration typed parameters.
    :param cookie_in: opaque cookie returned by ``begin3_params``.
    :param flags: ``MigrationFlags`` bitmask.
    :returns: the target ``cookie_out``.
    """
    reply = yield Request(
        "domain_migrate_prepare_tunnel3_params",
        {
            "params": to_wire_many(parameters),
            "cookie_in": cookie_in,
            "flags": flags,
        },
    )
    return as_bytes(reply)


def migrate_domain_perform3_params(
    domain: DomainRef,
    dconn_uri: str | None = None,
    parameters: Mapping[str, TypedValue | Sequence[str]] | None = None,
    cookie_in: bytes = b"",
    *,
    flags: int = 0,
) -> Operation[bytes]:
    """Run step 3 (``perform3_params``) of a v3 migration on the source host.

    In peer-to-peer mode (``MigrationFlags.PEER2PEER``), source drives the
    whole migration directly against ``dconn_uri``.

    :param domain: the domain to migrate.
    :param dconn_uri: destination libvirt URI (required for peer-to-peer).
    :param parameters: migration typed parameters (``migrate_uri``, ...).
    :param cookie_in: opaque cookie returned by ``prepare3_params``.
    :param flags: ``MigrationFlags`` bitmask.
    :returns: the source ``cookie_out``.
    """
    reply = yield from on_domain(
        domain,
        "domain_migrate_perform3_params",
        dconnuri=dconn_uri,
        params=to_wire_many(parameters),
        cookie_in=cookie_in,
        flags=flags,
    )
    return as_bytes(reply)


def migrate_domain_finish3_params(
    parameters: Mapping[str, TypedValue | Sequence[str]] | None = None,
    cookie_in: bytes = b"",
    *,
    flags: int = 0,
    cancelled: bool = False,
) -> Operation[types.DomainMigrateFinish3ParamsRet]:
    """Run step 4 (``finish3_params``) of a v3 migration on the target host.

    :param parameters: migration typed parameters.
    :param cookie_in: opaque cookie returned by ``perform3_params``.
    :param flags: ``MigrationFlags`` bitmask.
    :param cancelled: ``True`` to roll back a failed migration on target.
    :returns: the target domain handle struct and ``cookie_out``.
    """
    reply = yield Request(
        "domain_migrate_finish3_params",
        {
            "params": to_wire_many(parameters),
            "cookie_in": cookie_in,
            "flags": flags,
            "cancelled": int(cancelled),
        },
    )
    return as_struct(reply, types.DomainMigrateFinish3ParamsRet)


def migrate_domain_confirm3_params(
    domain: DomainRef,
    parameters: Mapping[str, TypedValue | Sequence[str]] | None = None,
    cookie_in: bytes = b"",
    *,
    flags: int = 0,
    cancelled: bool = False,
) -> Operation[None]:
    """Run step 5 (``confirm3_params``) of a v3 migration on the source host.

    :param domain: the migrated domain on the source host.
    :param parameters: migration typed parameters.
    :param cookie_in: opaque cookie returned by ``finish3_params``.
    :param flags: ``MigrationFlags`` bitmask.
    :param cancelled: ``True`` if the migration failed and source must recover.
    """
    yield from on_domain(
        domain,
        "domain_migrate_confirm3_params",
        params=to_wire_many(parameters),
        cookie_in=cookie_in,
        flags=flags,
        cancelled=int(cancelled),
    )
