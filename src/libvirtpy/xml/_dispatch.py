"""Lazy model building and O(1) union dispatch for ``LibvirtXmlModel``.

Models set ``defer_build=True`` so importing ``libvirtpy.xml`` does not compile
every Pydantic schema and XML serializer up front. Before parsing or serializing,
``ensure_built`` builds the root model and all submodels reachable from it.

Plain unions (``Disk``, ``Controller``, ``Address``, ...) are wrapped with a
peek-ahead dispatcher when all variants share one tag and are uniquely selected
by a ``Literal`` attribute, avoiding ``pydantic_xml``'s per-variant element
subtree snapshots on every parse.
"""

import threading
import typing
from typing import Any, Literal, get_args, get_origin

from pydantic_xml.element.element import SearchMode, XmlElementReader, XmlElementWriter
from pydantic_xml.fields import extract_field_xml_entity_info
from pydantic_xml.serializers.factories import homogeneous, model, union, wrapper
from pydantic_xml.serializers.serializer import Serializer
from pydantic_xml.typedefs import EntityLocation, Location

from libvirtpy.xml._xml_element import StableXmlElement

__all__ = ["ensure_built", "optimize_serializer"]

_BUILD_LOCK = threading.RLock()
_BUILT_MODELS: set[type[Any]] = set()
_OPTIMIZED_SERIALIZERS: set[int] = set()


class _DiscriminatedUnionSerializer(Serializer):
    """Wrap a union serializer to pick the matching variant from one attribute."""

    def __init__(
        self,
        inner: union.ModelSerializer,
        element_name: str,
        attribute_name: str,
        mapping: dict[str | None, model.ModelProxySerializer],
    ) -> None:
        """Store the precomputed attribute-to-variant lookup table.

        :param inner: the original union serializer (used for serialize and fallback).
        :param element_name: the shared XML tag of every union variant.
        :param attribute_name: the XML attribute that chooses the variant.
        :param mapping: attribute value (or ``None`` if optional) to proxy serializer.
        """
        self._inner = inner
        self._element_name = element_name
        self._attribute_name = attribute_name
        self._mapping = mapping

    def serialize(
        self,
        element: XmlElementWriter,
        value: Any,
        encoded: Any,
        *,
        skip_empty: bool = False,
        exclude_none: bool = False,
        exclude_unset: bool = False,
    ) -> XmlElementWriter | None:
        """Delegate serialization to the wrapped union serializer.

        :param element: parent element to append into.
        :param value: model instance to serialize.
        :param encoded: pre-encoded dictionary from Pydantic.
        :param skip_empty: skip empty elements and attributes.
        :param exclude_none: omit ``None`` fields.
        :param exclude_unset: omit unset fields.
        :returns: the written child element, or ``None``.
        """
        return self._inner.serialize(
            element,
            value,
            encoded,
            skip_empty=skip_empty,
            exclude_none=exclude_none,
            exclude_unset=exclude_unset,
        )

    def deserialize(
        self,
        element: XmlElementReader | None,
        *,
        context: dict[str, Any] | None,
        sourcemap: dict[Location, int],
        loc: Location,
        empty_as_string: bool,
    ) -> Any:
        """Pick the variant by peeking the discriminator attribute without snapshotting.

        :param element: parent element to read from.
        :param context: validation context forwarded to Pydantic.
        :param sourcemap: location-to-line map for error reporting.
        :param loc: current validation path.
        :param empty_as_string: read empty elements as ``""`` instead of ``None``.
        :returns: the parsed variant model, or ``None`` if no matching child exists.
        """
        if self._inner._computed or element is None:
            return None

        if isinstance(element, StableXmlElement):
            target = self._peek_target(element)
            if target is not None:
                return target.deserialize(
                    element,
                    context=context,
                    sourcemap=sourcemap,
                    loc=loc,
                    empty_as_string=empty_as_string,
                )

        return self._inner.deserialize(
            element,
            context=context,
            sourcemap=sourcemap,
            loc=loc,
            empty_as_string=empty_as_string,
        )

    def _peek_target(self, element: StableXmlElement) -> Serializer | None:
        """Look up the matching variant serializer via attribute peek.

        :param element: parent element supporting ``peek_element_attribute``.
        :returns: matching variant serializer, or ``None`` if absent/unmapped.
        """
        found, value = element.peek_element_attribute(
            self._element_name, self._attribute_name
        )
        if not found:
            return None

        return self._mapping.get(value)


def ensure_built(root_model: type[Any], base_class: type[Any]) -> None:
    """Build ``root_model`` and every reachable submodel once, thread-safely.

    :param root_model: the model class about to parse or serialize.
    :param base_class: ``LibvirtXmlModel`` base class used to identify submodels.
    """
    if root_model in _BUILT_MODELS and root_model.__xml_serializer__ is not None:
        return

    with _BUILD_LOCK:
        _build_hierarchy(root_model, base_class)


def _build_hierarchy(root_model: type[Any], base_class: type[Any]) -> None:
    """Rebuild unbuilt models in dependency order and optimize serializers.

    :param root_model: root model class.
    :param base_class: ``LibvirtXmlModel`` base class.
    """
    if root_model in _BUILT_MODELS and root_model.__xml_serializer__ is not None:
        return

    ordered: list[type[Any]] = []
    _collect_models(root_model, base_class, set(), ordered)

    for candidate in ordered:
        _build_single_model(candidate)


def _build_single_model(candidate: type[Any]) -> None:
    """Ensure ``candidate`` has a built, optimized XML serializer.

    :param candidate: model class to rebuild if incomplete.
    """
    if candidate.__xml_serializer__ is None or not candidate.__pydantic_complete__:
        candidate.model_rebuild()

    if candidate.__xml_serializer__ is not None:
        optimize_serializer(candidate.__xml_serializer__)
        _BUILT_MODELS.add(candidate)


def optimize_serializer(serializer: Serializer | None) -> None:
    """Replace unambiguous union serializers on ``serializer`` with direct dispatchers.

    :param serializer: a model's ``__xml_serializer__``, or ``None`` if not built.
    """
    if serializer is None or id(serializer) in _OPTIMIZED_SERIALIZERS:
        return

    _OPTIMIZED_SERIALIZERS.add(id(serializer))

    if isinstance(serializer, model.ModelSerializer):
        for field_name, child in list(serializer._field_serializers.items()):
            replacement = _wrap_if_union(child)
            if replacement is not None:
                serializer._field_serializers[field_name] = replacement
            else:
                optimize_serializer(child)

        return

    if isinstance(serializer, model.RootModelSerializer):
        root = serializer._root_serializer
        replacement = _wrap_if_union(root)
        if replacement is not None:
            serializer._root_serializer = replacement
        else:
            optimize_serializer(root)

        return

    if isinstance(
        serializer,
        (homogeneous.ElementSerializer, wrapper.ElementPathSerializer),
    ):
        inner = serializer._inner_serializer
        replacement = _wrap_if_union(inner)
        if replacement is not None:
            serializer._inner_serializer = replacement
        else:
            optimize_serializer(inner)


def _collect_models(
    cls: type[Any],
    base_class: type[Any],
    seen: set[type[Any]],
    ordered: list[type[Any]],
) -> None:
    """Collect ``cls`` and its reachable submodels in post-order.

    :param cls: current model class being visited.
    :param base_class: ``LibvirtXmlModel`` base class used to identify submodels.
    :param seen: set of already visited model classes to break cycles.
    :param ordered: output list receiving classes after their submodels.
    """
    if cls in seen:
        return

    seen.add(cls)

    for field_info in cls.model_fields.values():
        for submodel in _submodels(field_info.annotation, base_class):
            _collect_models(submodel, base_class, seen, ordered)

    ordered.append(cls)


def _submodels(annotation: object, base_class: type[Any]) -> list[type[Any]]:
    """Return every ``base_class`` subclass directly referenced by ``annotation``.

    :param annotation: field annotation to inspect (unions, lists, ``Annotated``).
    :param base_class: ``LibvirtXmlModel`` base class used to identify submodels.
    :returns: the referenced model classes.
    """
    found: list[type[Any]] = []
    stack: list[object] = [annotation]

    while stack:
        current = stack.pop()
        if isinstance(current, type) and issubclass(current, base_class):
            found.append(current)
            continue

        origin = get_origin(current)
        if origin is typing.Annotated:
            stack.append(get_args(current)[0])
        elif origin is not None:
            stack.extend(get_args(current))

    return found


def _wrap_if_union(serializer: Serializer) -> Serializer | None:
    """Wrap ``serializer`` with an attribute dispatcher if it is a qualifying union.

    :param serializer: a field or element serializer to inspect.
    :returns: the dispatcher wrapper, or ``None`` if not applicable.
    """
    if not isinstance(serializer, union.ModelSerializer):
        return None

    dispatch = _build_dispatch(serializer._inner_serializers)
    if dispatch is None:
        return None

    element_name, attribute_name, mapping = dispatch
    return _DiscriminatedUnionSerializer(
        serializer, element_name, attribute_name, mapping
    )


def _build_dispatch(
    proxies: tuple[model.ModelProxySerializer, ...],
) -> tuple[str, str, dict[str | None, model.ModelProxySerializer]] | None:
    """Find an unambiguous discriminator attribute shared by all union variants.

    :param proxies: the variant proxy serializers in the union.
    :returns: ``(element_name, attribute_name, mapping)``, or ``None``.
    """
    if not proxies:
        return None

    element_names = {proxy.element_name for proxy in proxies}
    search_modes = {proxy._search_mode for proxy in proxies}
    if len(element_names) != 1 or search_modes != {SearchMode.UNORDERED}:
        return None

    element_name = next(iter(element_names))
    common = _common_plain_attributes(proxies)
    for field_name in sorted(common):
        result = _mapping_for_attribute(proxies, field_name)
        if result is not None:
            attribute_name, mapping = result
            return element_name, attribute_name, mapping

    return None


def _common_plain_attributes(
    proxies: tuple[model.ModelProxySerializer, ...],
) -> set[str]:
    """Return attribute field names shared by every variant without a namespace.

    :param proxies: the variant proxy serializers in the union.
    :returns: Python field names present as plain attributes on every variant.
    """
    sets: list[set[str]] = []
    for proxy in proxies:
        names: set[str] = set()
        for field_name, field_info in proxy.model.model_fields.items():
            entity = extract_field_xml_entity_info(field_info)
            if (
                entity is not None
                and entity.location == EntityLocation.ATTRIBUTE
                and entity.ns is None
            ):
                names.add(field_name)

        sets.append(names)

    return set.intersection(*sets)


def _mapping_for_attribute(
    proxies: tuple[model.ModelProxySerializer, ...],
    field_name: str,
) -> tuple[str, dict[str | None, model.ModelProxySerializer]] | None:
    """Build a unique value-to-variant mapping for ``field_name``, if possible.

    :param proxies: the variant proxy serializers in the union.
    :param field_name: candidate attribute field name shared by all variants.
    :returns: ``(xml_attribute_name, mapping)``, or ``None`` if ambiguous.
    """
    attribute_name: str | None = None
    mapping: dict[str | None, model.ModelProxySerializer] = {}

    for proxy in proxies:
        parsed = _proxy_attribute_values(proxy, field_name)
        if parsed is None:
            return None

        xml_name, values, allows_none = parsed
        if attribute_name is None:
            attribute_name = xml_name
        elif attribute_name != xml_name:
            return None

        if not _register_variant_values(mapping, values, allows_none, proxy):
            return None

    if attribute_name is None:
        return None

    return attribute_name, mapping


def _proxy_attribute_values(
    proxy: model.ModelProxySerializer, field_name: str
) -> tuple[str, list[str], bool] | None:
    """Extract XML attribute name and literal values from one variant model.

    :param proxy: variant proxy serializer.
    :param field_name: field name shared by variants.
    :returns: ``(xml_name, values, allows_none)`` or ``None`` if unusable.
    """
    field_info = proxy.model.model_fields[field_name]
    entity = extract_field_xml_entity_info(field_info)
    if entity is None:
        return None

    parsed = _literal_values(field_info.annotation)
    if parsed is None:
        return None

    values, allows_none = parsed
    return entity.path or field_name, values, allows_none


def _register_variant_values(
    mapping: dict[str | None, model.ModelProxySerializer],
    values: list[str],
    allows_none: bool,
    proxy: model.ModelProxySerializer,
) -> bool:
    """Insert ``proxy`` keys into ``mapping``, returning ``False`` on conflict.

    :param mapping: accumulated value-to-proxy map.
    :param values: literal string keys for ``proxy``.
    :param allows_none: whether ``None`` also selects ``proxy``.
    :param proxy: variant proxy serializer.
    :returns: ``True`` if all keys were unique.
    """
    for value in values:
        if value in mapping:
            return False

        mapping[value] = proxy

    if allows_none:
        if None in mapping:
            return False

        mapping[None] = proxy

    return True


def _literal_values(annotation: object) -> tuple[list[str], bool] | None:
    """Extract allowed ``str`` literal values and whether ``None`` is accepted.

    :param annotation: the attribute's type annotation.
    :returns: ``(values, allows_none)``, or ``None`` if not string literals.
    """
    direct = _literal_strings(annotation)
    if direct is not None:
        return direct, False

    values: list[str] = []
    allows_none = False
    for arm in get_args(annotation):
        if arm is type(None):
            allows_none = True
            continue

        arm_values = _literal_strings(arm)
        if arm_values is None:
            return None

        values.extend(arm_values)

    return (values, allows_none) if values else None


def _literal_strings(annotation: object) -> list[str] | None:
    """Return string values from a ``Literal[...]`` annotation, else ``None``.

    :param annotation: type annotation or union arm.
    :returns: list of literal strings or ``None``.
    """
    if get_origin(annotation) is not Literal:
        return None

    args = get_args(annotation)
    if not all(isinstance(v, str) for v in args):
        return None

    return [v for v in args if isinstance(v, str)]
