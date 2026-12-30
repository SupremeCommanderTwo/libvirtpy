# Changelog

All notable changes to libvirtpy are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [0.3.1] - 2026-12-30

### Security

- The screenshot and volume download example now accepts only a filename in
  the current directory and creates the output file exclusively. This prevents
  path traversal, overwriting existing files, and writing through symlinks.
- `libvirtpy.rpc` now compares the DIGEST-MD5 server proof (`rspauth`) in
  constant time using `hmac.compare_digest`.

## [0.3.0] - 2026-12-14

### Added

- `libvirtpy.rpc` & `libvirtpy.client`: UNIX domain socket `SCM_RIGHTS` file
  descriptor passing (`CALL_WITH_FDS` / `REPLY_WITH_FDS`, max 32 FDs, explicit
  `NotSupportedError` on non-UNIX transports, FD cleanup on error/cancel/close)
  plus `open_domain_graphics`, `open_domain_graphics_fd`, `associate_domain_fd`,
  `create_domain_with_files`, and `create_domain_xml_with_files` on
  `LibvirtClient`, `AsyncLibvirtClient`, and `DomainProxy`.
- `libvirtpy.client`: cross-host live migration via `MigrationFlags`, the v3
  extensible-parameter operations (`migrate_domain_begin3_params`,
  `migrate_domain_prepare3_params`, `migrate_domain_prepare_tunnel3_params`,
  `migrate_domain_perform3_params`, `migrate_domain_finish3_params`,
  `migrate_domain_confirm3_params`), `typed_params.to_wire_many` for
  multi-value parameters (`migrate_disks`), and the `migrate_domain`
  coordinator (5-step handshake with `cancelled=True` rollback plus
  `PEER2PEER` mode).
- `libvirtpy.client.testing`: extended `FakeLibvirt` and `AsyncFakeTransport`
  with `domain_block_copy`, `domain_get_block_job_info`, `domain_block_job_abort`
  (with pivot), `domain_get_block_io_tune`, `domain_set_block_io_tune`,
  `domain_fstrim`, `connect_find_storage_pool_sources`, FD-passing handlers
  (`socketpair` graphics endpoint), and all v3 migration RPCs.
- Seeded XML parser fuzzing (`tests/unit/test_xml_fuzz.py`) and expanded RPC
  `REPLY_WITH_FDS`, `typed_params`, and `cpumap` fuzzing (`tests/rpc/test_fuzz.py`),
  raising total test coverage to 98.53%.

### Changed

- Deduplicated FD validation and reply helpers across `rpc/_fds.py`,
  `rpc/sync.py`, `rpc/aio.py`, `client/wire.py`, and `client/wire_aio.py`;
  moved migration execution loops into `client/migration.py`; split
  `client/testing/_domains.py` into `_domains.py`, `_block.py`, and
  `_migration.py`; and consolidated `AF_UNIX` test servers into
  `tests/helpers/unix_fd_server.py`.
- Enforced blank lines after compound blocks, no inline conditionals in call
  arguments, maximum compound-block length (`14` lines), and maximum nesting
  depth (`3`) in `tests/tools/test_code_layout.py` and `docs/development.md`.

### Fixed

- `libvirtpy.rpc.sasl`: bounded `sasl_exchange` step count and rejected extra
  challenges after `Scram.step` / `DigestMd5.step` authentication completes.
- `libvirtpy.rpc.aio`: `_UnixChannel.close()` now fails active `_wait_io`
  waiters with `ConnectionLostError` and skips post-close callback removal.
- `libvirtpy.rpc.stream`: `RemoteStream._finish` and `AsyncRemoteStream.close`
  now enforce a single monotonic total deadline instead of resetting per frame.

### Documentation

- `docs/reference/client.rst`: documented `MigrationFlags`.

## [0.2.0] - 2026-12-07

### Performance

- `libvirtpy.xml`: lazy top-level package exports (`__getattr__`) so importing one
  document package does not load all others (e.g. `Secret` drops from ~614 ms to ~66 ms).
- `libvirtpy.xml`: enabled `defer_build=True` on `LibvirtXmlModel` with thread-safe
  on-demand recursive model building (`ensure_built`), cutting `import libvirtpy.xml` to
  ~1.4 ms, `Domain` import to ~219 ms, and `import libvirtpy.client` from ~698 ms to
  ~383 ms.
- `libvirtpy.xml`: added O(1) attribute-peek union dispatch (`_dispatch.py`) and lighter
  `StableXmlElement.from_native` tree conversion, cutting `Domain.from_xml` on sample
  XML by ~8.8x (and `pytest -m corpus` from ~35 s to ~14 s).

### Fixed

- `.github/workflows/ci.yml`, `pyproject.toml`, `docs/conf.py`: aligned the default
  branch name from `master` to `main`.
- `tools/gen_protocol.py`: added the repository root to `sys.path` when executed as a
  script so `python tools/gen_protocol.py` works directly as documented.
- `tools/gen_typed_params.py`: fixed module docstring output path (`rpc/protocol/typed_hints.py`).

### Documentation

- `docs/development.md`: updated coverage gating, corpus round-trip status,
  `gen_exports.py --extra` notes, deselected markers, Sphinx `-W` flag, and lazy
  model/dispatch internals.

## [0.1.0] - 2026-11-25

### Added

- `libvirtpy.xml`: typed pydantic models for every libvirt XML document (domain,
  network, network port, storage pool and volume, snapshot, checkpoint, backup,
  secret, network filter and binding, host device, host interface, sysinfo, and the
  capabilities documents). They round-trip all 10,728 files of libvirt 12.9.0's test
  corpus and validate against its RelaxNG schemas.
- `libvirtpy.rpc`: the libvirt wire protocol in pure Python (XDR codec, sans-I/O
  session, synchronous and `asyncio` connections), over UNIX sockets, SSH, TLS and TCP,
  with SASL (SCRAM-SHA-256/1, DIGEST-MD5, PLAIN), events and data streams.
- `libvirtpy.client`: about 280 operations as `LibvirtClient` and `AsyncLibvirtClient`
  (one implementation, two generated clients), references by id, name, UUID or model,
  per-object proxies, and the in-memory `FakeLibvirt` daemon for tests.
- Documentation (Sphinx, Read the Docs), runnable examples against a fake daemon and
  against a real libvirt, and `tools/setup_test_vps.sh` to prepare a remote test host.

### Robustness

- Client keepalive (`keepalive_interval`, `keepalive_count`) detects a dead daemon, an
  optional per-call `timeout` raises `CallTimeoutError` and leaves the connection
  usable, and event subscriptions keep at most `max_events` events (the oldest are
  dropped and counted in `dropped`).
- Fuzz tests of the XDR decoder, the session, SASL and URI parsing; hostile SCRAM
  and DIGEST-MD5 messages are rejected with `AuthFailedError`.

- Optional automatic reconnect (`open(..., reconnect=True)`): a lost connection is
  opened again with backoff; event subscriptions are registered again and
  `subscription.reconnects` counts it.

### Quality

- Stricter lint (`RUF`, `PERF`, `ARG`, `PIE`), a coverage gate (95%, currently 98%), tests
  that run every generated client method and proxy against the real protocol
  structures, and the fake daemon split into one module per area.

### Fixed

- `qemu+ssh://`: the remote command is quoted, so the remote shell runs the whole
  `virt-ssh-helper` / `nc -U` script.
- SASL: the daemon's comma-separated mechanism list is parsed.
- TLS: a `pkipath` without `cacert.pem` is an error instead of falling back to the
  system CAs; `~` and `$VARIABLES` in `pkipath` are expanded.

### Verified

- Against a real `qemu:///system`: read-only and write tests (throwaway objects only).
- Against a real remote libvirt 12 server: SSH, TLS and TLS with a SASL login.

### Licence

- LGPL-2.1-or-later. The generated protocol code in `libvirtpy.rpc.protocol` is derived
  from libvirt's `.x` files (see `NOTICE`).
