from typing import Literal

import pytest
from pydantic import ValidationError
from pydantic_xml import attr, element

import libvirtpy.xml as xml_package
from libvirtpy.xml._base import LibvirtXmlModel


class Item(LibvirtXmlModel, tag="item"):
    name: str = element(tag="name")
    label: str | None = attr(name="label", default=None)
    parts: list[str] = element(tag="part", default_factory=list)


def test_none_attribute_is_left_out() -> None:
    assert Item(name="a").to_xml() == b"<item><name>a</name></item>"


def test_empty_attribute_is_kept() -> None:
    assert Item(name="a", label="").to_xml() == b'<item label=""><name>a</name></item>'


def test_children_are_found_in_any_order() -> None:
    item = Item.from_xml("<item><part>1</part><name>a</name><part>2</part></item>")

    assert item.name == "a"
    assert item.parts == ["1", "2"]


def test_unknown_children_and_attributes_are_ignored() -> None:
    item = Item.from_xml("<item extra='x'><future/><name>a</name></item>")

    assert item.name == "a"


def test_assignment_is_validated() -> None:
    item = Item(name="a")

    with pytest.raises(ValidationError):
        item.parts = "not a list"  # type: ignore[assignment]  # wrong on purpose


class Inventory(LibvirtXmlModel, tag="inventory"):
    # Declared in the opposite order of the document below, on purpose.
    disks: list[str] = element(tag="disk", default_factory=list)
    controllers: list[str] = element(tag="controller", default_factory=list)


def test_same_tag_siblings_keep_their_order_when_other_tags_are_read_first() -> None:
    xml = (
        "<inventory><controller>c0</controller><controller>c1</controller>"
        "<controller>c2</controller><disk>d0</disk><disk>d1</disk></inventory>"
    )

    inventory = Inventory.from_xml(xml)

    assert inventory.controllers == ["c0", "c1", "c2"]
    assert inventory.disks == ["d0", "d1"]


def test_interleaved_same_tag_siblings_keep_their_order() -> None:
    xml = (
        "<inventory><controller>c0</controller><disk>d0</disk>"
        "<controller>c1</controller><disk>d1</disk><controller>c2</controller>"
        "</inventory>"
    )

    inventory = Inventory.from_xml(xml)

    assert inventory.controllers == ["c0", "c1", "c2"]
    assert inventory.disks == ["d0", "d1"]


class _AlphaVariant(LibvirtXmlModel, tag="node"):
    kind: Literal["alpha"] | None = attr(name="kind", default=None)
    value: str = element(tag="value")


class _BetaVariant(LibvirtXmlModel, tag="node"):
    kind: Literal["beta"] = attr(name="kind")
    count: int = element(tag="count")


class _NodeContainer(LibvirtXmlModel, tag="container"):
    nodes: list[_AlphaVariant | _BetaVariant] = element(
        tag="node", default_factory=list
    )


def test_xml_package_lazy_exports_and_dir() -> None:
    assert "Domain" in dir(xml_package)
    assert xml_package.Secret.__name__ == "Secret"

    with pytest.raises(AttributeError):
        _ = xml_package.DoesNotExist


def test_deferred_model_serializes_nested_submodels_without_prior_parse() -> None:
    container = _NodeContainer(
        nodes=[
            _AlphaVariant(value="one"),
            _BetaVariant(kind="beta", count=2),
        ]
    )

    serialized = container.to_xml()

    assert serialized == (
        b"<container><node><value>one</value></node>"
        b'<node kind="beta"><count>2</count></node></container>'
    )


def test_discriminated_union_dispatch_handles_optional_and_unknown_values() -> None:
    parsed = _NodeContainer.from_xml(
        "<container><node><value>implicit</value></node>"
        "<node kind='beta'><count>3</count></node></container>"
    )

    assert parsed.nodes == [
        _AlphaVariant(kind=None, value="implicit"),
        _BetaVariant(kind="beta", count=3),
    ]

    with pytest.raises(ValidationError):
        _NodeContainer.from_xml("<container><node kind='gamma'/></container>")


class _OtherTagVariant(LibvirtXmlModel, tag="other"):
    value: str = element(tag="value")


class _AmbiguousFirst(LibvirtXmlModel, tag="ambig"):
    kind: str = attr(name="kind")
    a: str = element(tag="a")


class _AmbiguousSecond(LibvirtXmlModel, tag="ambig"):
    kind: str = attr(name="kind")
    b: str = element(tag="b")


class _MixedUnionContainer(LibvirtXmlModel, tag="mixed"):
    multi_tag: _AlphaVariant | _OtherTagVariant | None = None
    ambiguous: _AmbiguousFirst | _AmbiguousSecond | None = None


def test_union_dispatch_falls_back_when_variants_lack_unique_literal_attr() -> None:
    parsed = _MixedUnionContainer.from_xml(
        "<mixed><other><value>ok</value></other>"
        "<ambig kind='x'><b>hi</b></ambig></mixed>"
    )

    assert parsed.multi_tag == _OtherTagVariant(value="ok")
    assert parsed.ambiguous == _AmbiguousSecond(kind="x", b="hi")
    assert _MixedUnionContainer.from_xml("<mixed/>") == _MixedUnionContainer()
