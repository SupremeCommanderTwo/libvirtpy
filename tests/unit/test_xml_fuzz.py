"""Seeded fuzzing & edge-path coverage for ``libvirtpy.xml`` parsers."""

import random
import time
from typing import Any

import pytest
from lxml import etree
from pydantic import ValidationError
from pydantic_xml import errors as xml_errors
from pydantic_xml.element.element import SearchMode
from pydantic_xml.element.native.lxml import XmlElement as LxmlXmlElement

from libvirtpy.errors import LibvirtPyError
from libvirtpy.xml._base import LibvirtXmlModel
from libvirtpy.xml._dispatch import ensure_built
from libvirtpy.xml._xml_element import StableXmlElement
from libvirtpy.xml.backup import Backup, Checkpoint
from libvirtpy.xml.capabilities import Capabilities, DomainCapabilities
from libvirtpy.xml.domain import Domain
from libvirtpy.xml.interface import HostInterface
from libvirtpy.xml.network import Network
from libvirtpy.xml.nodedev import Device
from libvirtpy.xml.nwfilter import Filter
from libvirtpy.xml.secret import Secret
from libvirtpy.xml.snapshot import Snapshot
from libvirtpy.xml.storage import Pool, Volume
from tests.unit.test_base import _AlphaVariant, _BetaVariant, _NodeContainer

SEEDS = [1, 2, 3]
ROUNDS = 120
TIME_LIMIT_SECONDS = 20
EXPECTED_XML_ERRORS = (
    ValidationError,
    xml_errors.ParsingError,
    etree.Error,
    ValueError,
    LibvirtPyError,
)

SAMPLE_DOCUMENTS: list[tuple[type[LibvirtXmlModel], bytes]] = [
    (
        Domain,
        b"<domain type='kvm'><name>vm</name><memory>1024</memory>"
        b"<devices><disk type='file' device='disk'><source file='/a'/>"
        b"<target dev='vda' bus='virtio'/></disk></devices></domain>",
    ),
    (Network, b"<network><name>default</name><forward mode='nat'/></network>"),
    (
        Pool,
        b"<pool type='dir'><name>default</name>"
        b"<target><path>/var/lib/libvirt/images</path></target></pool>",
    ),
    (
        Volume,
        b"<volume><name>disk.qcow2</name><capacity unit='GiB'>10</capacity></volume>",
    ),
    (Snapshot, b"<domainsnapshot><name>s1</name></domainsnapshot>"),
    (Checkpoint, b"<domaincheckpoint><name>c1</name></domaincheckpoint>"),
    (Backup, b"<domainbackup mode='push'/>"),
    (
        Capabilities,
        b"<capabilities><host><cpu><arch>x86_64</arch></cpu></host></capabilities>",
    ),
    (
        DomainCapabilities,
        b"<domainCapabilities><domain>kvm</domain></domainCapabilities>",
    ),
    (
        Secret,
        b"<secret ephemeral='no'>"
        b"<usage type='volume'><volume>/v</volume></usage></secret>",
    ),
    (
        Filter,
        b"<filter name='clean-traffic'><rule action='accept' direction='in'/></filter>",
    ),
    (HostInterface, b"<interface type='ethernet' name='eth0'/>"),
    (Device, b"<device><name>pci_0000_00_01_0</name></device>"),
]


def _mutate_xml(rng: random.Random, payload: bytes) -> bytes:
    buf = bytearray(payload)
    for _ in range(rng.randrange(1, 8)):
        if not buf:
            break

        pos = rng.randrange(len(buf))
        action = rng.choice(["flip", "drop", "insert", "splice", "junk_attr"])
        if action == "flip":
            buf[pos] = rng.randrange(256)
        elif action == "drop":
            del buf[pos]
        elif action == "insert":
            chunk = rng.choice(
                [b"<", b">", b"/", b"'", b'"', b"=", b"x", b"\x00", b"\xff"]
            )
            buf[pos:pos] = chunk
        elif action == "splice":
            end = min(len(buf), pos + rng.randrange(1, 10))
            buf[pos:end] = buf[pos:end][::-1]
        else:
            idx = payload.find(b">")
            if idx > 0 and idx <= len(buf):
                buf[idx:idx] = b" type='unknown_zzz' unknown='1'"

    return bytes(buf)


def _fuzz_one_payload(model_cls: type[LibvirtXmlModel], raw: bytes | str) -> None:
    try:
        model = model_cls.from_xml(raw)
    except EXPECTED_XML_ERRORS:
        return

    rebuilt = model.to_xml()
    assert isinstance(rebuilt, bytes)


@pytest.mark.parametrize("seed", SEEDS)
def test_mutated_xml_documents_only_raise_expected_errors(seed: int) -> None:
    rng = random.Random(seed)
    started = time.monotonic()

    for model_cls, sample in SAMPLE_DOCUMENTS:
        for _ in range(ROUNDS):
            mutated = _mutate_xml(rng, sample)
            _fuzz_one_payload(model_cls, mutated)

    assert time.monotonic() - started < TIME_LIMIT_SECONDS


@pytest.mark.parametrize("seed", SEEDS)
def test_random_xml_like_garbage_never_crashes_models(seed: int) -> None:
    rng = random.Random(seed)
    alphabet = "<>/'\"= :-\n\tabcdefghijklmnopqrstuvwxyz012345"

    for _ in range(ROUNDS):
        model_cls, _ = rng.choice(SAMPLE_DOCUMENTS)
        if rng.random() < 0.5:
            payload: bytes | str = rng.randbytes(rng.randrange(0, 128))
        else:
            payload = "".join(
                rng.choice(alphabet) for _ in range(rng.randrange(0, 128))
            )

        _fuzz_one_payload(model_cls, payload)


def test_stable_xml_element_ordered_search_and_non_remove_pop() -> None:
    raw = etree.fromstring("<root><a>1</a><b>2</b><a>3</a></root>")
    elem = StableXmlElement.from_native(raw)

    assert elem.find_element("a", SearchMode.ORDERED) is not None
    assert elem.pop_element("b", SearchMode.STRICT) is not None

    popped_keep = elem.pop_element("a", SearchMode.UNORDERED, remove=False)
    assert popped_keep is not None
    assert popped_keep.pop_text() == "3"

    assert elem.find_element("a", SearchMode.UNORDERED, look_behind=True) is not None
    assert elem.find_element("missing", SearchMode.UNORDERED, look_behind=True) is None


def test_node_container_accepts_non_stable_xml_element() -> None:
    # Exercises serializer dispatch fallback when plain XmlElement is passed.
    ensure_built(_NodeContainer, LibvirtXmlModel)
    serializer: Any = _NodeContainer.__xml_serializer__
    raw = LxmlXmlElement.from_native(
        etree.fromstring(
            "<container><node kind='beta'><count>9</count></node></container>"
        )
    )
    assert isinstance(_AlphaVariant, type) and isinstance(_BetaVariant, type)
    parsed = serializer.deserialize(
        raw, context=None, sourcemap={}, loc=(), empty_as_string=True
    )
    assert isinstance(parsed, _NodeContainer)
    assert parsed.nodes == [_BetaVariant(kind="beta", count=9)]
