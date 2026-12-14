"""In-memory v3 migration RPC handlers for FakeLibvirt."""

from typing import Any
from uuid import UUID

from libvirtpy.client.testing._common import (
    Action,
    Arguments,
    _ensure_uuid,
    _Entry,
    _int,
    _key_of,
    _typed_params_map,
    _xml_of,
)
from libvirtpy.client.testing._state import FakeState
from libvirtpy.client.types import DomainState, MigrationFlags
from libvirtpy.rpc.errors import (
    ErrorNumber,
    LibvirtError,
    OperationInvalidError,
)
from libvirtpy.rpc.protocol import types
from libvirtpy.rpc.typed_params import TypedValue
from libvirtpy.xml.domain import Domain


class MigrationActions(FakeState):
    """Domain v3 migration RPCs (begin, prepare, perform, finish, confirm)."""

    def _migration_actions(self) -> dict[str, Action]:
        return {
            "domain_migrate_begin3_params": self._migrate_begin3_params,
            "domain_migrate_prepare3_params": self._migrate_prepare3_params,
            "domain_migrate_prepare_tunnel3_params": (
                self._migrate_prepare_tunnel3_params
            ),
            "domain_migrate_perform3_params": self._migrate_perform3_params,
            "domain_migrate_finish3_params": self._migrate_finish3_params,
            "domain_migrate_confirm3_params": self._migrate_confirm3_params,
        }

    def _next_migration_cookie(self, prefix: str) -> bytes:
        self._migration_seq += 1
        return f"fake-{prefix}-{self._migration_seq}".encode()

    def _migrate_begin3_params(
        self, arguments: Arguments
    ) -> types.DomainMigrateBegin3ParamsRet:
        entry = self._domain(arguments)
        flags = _int(arguments, "flags")
        if not entry.active and not (flags & MigrationFlags.OFFLINE):
            raise OperationInvalidError(
                "domain is not running", code=ErrorNumber.OPERATION_INVALID
            )

        cookie = self._next_migration_cookie("begin")
        self._migrations[cookie] = {
            "domain_key": _key_of(entry.model),
            "state": entry.state,
            "flags": flags,
            "stage": "begin",
        }
        return types.DomainMigrateBegin3ParamsRet(
            cookie_out=cookie, xml=_xml_of(entry.model)
        )

    def _migrate_prepare3_params(
        self, arguments: Arguments
    ) -> types.DomainMigratePrepare3ParamsRet:
        params = _typed_params_map(arguments["params"])
        flags = _int(arguments, "flags")
        model = _parse_destination_model(params)
        if _key_of(model) in self._domains:
            raise OperationInvalidError(
                f"domain {model.name} already exists", code=ErrorNumber.OPERATION_FAILED
            )

        cookie = self._next_migration_cookie("prepare")
        raw_uri = params.get("migrate_uri")
        uri_out = (
            raw_uri if isinstance(raw_uri, str) and raw_uri else "tcp://127.0.0.1:49152"
        )
        self._migrations[cookie] = {
            "model": model,
            "flags": flags,
            "params": params,
            "stage": "prepare",
        }
        return types.DomainMigratePrepare3ParamsRet(cookie_out=cookie, uri_out=uri_out)

    def _migrate_prepare_tunnel3_params(self, arguments: Arguments) -> bytes:
        params = _typed_params_map(arguments["params"])
        flags = _int(arguments, "flags")
        xml = params.get("destination_xml")
        model = Domain.from_xml(xml) if isinstance(xml, str) and xml else None
        if model is not None:
            _ensure_uuid(model)

        cookie = self._next_migration_cookie("prepare-tunnel")
        self._migrations[cookie] = {
            "model": model,
            "flags": flags,
            "params": params,
            "stage": "prepare",
        }
        return cookie

    def _migrate_perform3_params(self, arguments: Arguments) -> bytes:
        entry = self._domain(arguments)
        flags = _int(arguments, "flags")
        dconnuri = arguments["dconnuri"]
        if flags & MigrationFlags.PEER2PEER:
            if not isinstance(dconnuri, str) or not dconnuri:
                raise LibvirtError(
                    "dconnuri is required for P2P migration",
                    code=ErrorNumber.INVALID_ARG,
                )

            self._finish_source_migration(entry, flags)
            return self._next_migration_cookie("p2p")

        if entry.active and not (flags & MigrationFlags.OFFLINE):
            entry.state = DomainState.PAUSED

        return self._next_migration_cookie("perform")

    def _migrate_finish3_params(
        self, arguments: Arguments
    ) -> types.DomainMigrateFinish3ParamsRet:
        params = _typed_params_map(arguments["params"])
        flags = _int(arguments, "flags")
        cancelled = bool(_int(arguments, "cancelled"))
        record = self._pop_migration("prepare")
        if cancelled:
            return types.DomainMigrateFinish3ParamsRet(
                dom=types.NonnullDomain(name="", uuid=b"\x00" * 16, id=-1),
                cookie_out=self._next_migration_cookie("finish-cancelled"),
            )

        model = self._resolve_finish_model(record, params)
        persist = bool(flags & MigrationFlags.PERSIST_DEST)
        dest_entry = _Entry(model=model, transient=not persist)
        if not (flags & MigrationFlags.OFFLINE):
            self._run(dest_entry, paused=bool(flags & MigrationFlags.PAUSED))

        self._domains[_key_of(model)] = dest_entry
        uid = UUID(model.uuid).bytes if model.uuid else b"\x00" * 16
        dom_id = model.id if model.id is not None else -1
        return types.DomainMigrateFinish3ParamsRet(
            dom=types.NonnullDomain(name=model.name, uuid=uid, id=dom_id),
            cookie_out=self._next_migration_cookie("finish"),
        )

    def _resolve_finish_model(
        self, record: dict[str, Any] | None, params: dict[str, TypedValue]
    ) -> Domain:
        model = record.get("model") if record is not None else None
        if isinstance(model, Domain):
            return model

        xml = params.get("destination_xml")
        if not isinstance(xml, str) or not xml:
            raise OperationInvalidError(
                "no prepared migration", code=ErrorNumber.OPERATION_INVALID
            )

        parsed = Domain.from_xml(xml)
        _ensure_uuid(parsed)
        return parsed

    def _migrate_confirm3_params(self, arguments: Arguments) -> None:
        entry = self._domain(arguments)
        flags = _int(arguments, "flags")
        cancelled = bool(_int(arguments, "cancelled"))
        record = self._pop_migration("begin", _key_of(entry.model))
        if cancelled:
            if entry.active and record is not None:
                entry.state = record["state"]

            return

        self._finish_source_migration(entry, flags)

    def _finish_source_migration(self, entry: _Entry[Domain], flags: int) -> None:
        key = _key_of(entry.model)
        if entry.active and not (flags & MigrationFlags.OFFLINE):
            self._stop_domain(entry)

        if flags & MigrationFlags.UNDEFINE_SOURCE:
            self._domains.pop(key, None)

    def _pop_migration(
        self, stage: str, domain_key: str | None = None
    ) -> dict[str, Any] | None:
        for cookie in reversed(list(self._migrations)):
            record = self._migrations[cookie]
            if record.get("stage") != stage:
                continue

            if domain_key is not None and record.get("domain_key") != domain_key:
                continue

            return self._migrations.pop(cookie)

        return None


def _parse_destination_model(params: dict[str, TypedValue]) -> Domain:
    xml = params.get("destination_xml")
    if not isinstance(xml, str) or not xml:
        raise LibvirtError("missing destination_xml", code=ErrorNumber.INVALID_ARG)

    model = Domain.from_xml(xml)
    _ensure_uuid(model)
    dest_name = params.get("destination_name")
    if isinstance(dest_name, str) and dest_name:
        model.name = dest_name

    return model
