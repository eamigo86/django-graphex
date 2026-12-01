"""Native output field compiler: Django model fields to GraphQL fields.

Implements the Django-aware layer on top of the base "compiler.py" thunk core:

- "_to_graphql_field(field, registry)": maps a single Django model field to a
  "{camelCase_key: GraphQLField}" dict.  Scalars come from "DJANGO_TO_GQL";
  relation fields become zero-arg lambda thunks resolved via the registry.

- "compile_output_fields(model, registry, **opts)": iterates the model's
  concrete fields and relation fields and returns the full
  "{str: GraphQLField}" dict suitable for passing to
  "GraphQLObjectType(fields=...)".

Design contracts:
- camelCase via dict KEY (GraphQLField has no out_name for output types).
- FK/M2M relations are zero-arg lambda thunks:
  "lambda t=cls: registry.get_compiled(t)". The default-arg idiom "t=cls" fixes
  the loop-variable capture footgun.
- Scalars come from "DJANGO_TO_GQL" (map from Django field class to GraphQL
  type).
- "GdxMeta" as "Annotated" OUTPUT-only metadata: not eager-instantiated.
- No imports of graphene. No mutation of "converter.py" dispatchers.
- "from_attributes=False" is enforced at the factory/registry level, not here.
"""

from __future__ import annotations

import base64
import logging
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ImproperlyConfigured
from graphql import (
    GraphQLBoolean,
    GraphQLField,
    GraphQLFloat,
    GraphQLID,
    GraphQLInt,
    GraphQLList,
    GraphQLNonNull,
    GraphQLResolveInfo,
    GraphQLString,
    get_named_type,
)

from django_graphex._strconv import to_camel_case as _to_camel_case
from django_graphex.core._flat_gfk_scope import (
    EFFECTIVE_GRANTS_EXT,
    FLAT_GFK_FALLBACK_EXT,
)
from django_graphex.core.compiler import mark_attr_read
from django_graphex.core.scalars import (
    GdxBigInt,
    GdxDate,
    GdxDateTime,
    GdxDecimal,
    GdxJSON,
    GdxTime,
    GdxUUID,
)

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

#: "GraphQLField.extensions" key marking a compiled field that publishes a model
#: column's NAME while serving something else as its value. Stamped by
#: "types._compile_declared_fields" as it emits a declared class attribute, read
#: by "publishes_column_value". It lives beside its reader, in the module that
#: owns the compiled output shape, so both projection axes reach it without
#: importing each other.
MASKED_COLUMN_EXT = "gdx_masked_column"


# ---------------------------------------------------------------------------
# camelCase conversion: single source of truth.
# ---------------------------------------------------------------------------
# ``_to_camel_case`` is the canonical ``_strconv.to_camel_case`` (aliased for the
# existing call sites in this module). It joins digit components the same way the
# INPUT path (``pydantic.alias_generators.to_camel``) does — ``phone_1`` ->
# ``phone1``, ``iso_8601_date`` -> ``iso8601Date`` — so OUTPUT and INPUT wire
# names stay byte-identical for the same model field. (A prior local regex
# ``_([a-z])`` uppercased only a letter after ``_``, leaving digit components
# with a stray underscore: ``phone_1`` stayed ``phone_1``, diverging from input.)


# ---------------------------------------------------------------------------
# Django field class → GraphQL scalar mapping
# ---------------------------------------------------------------------------
# Import Django models lazily to avoid Django-not-setup errors at import time.


def _build_django_to_gql() -> dict:
    """Build the mapping from Django field classes to graphql-core scalar types.

    Deferred to function call to allow Django settings to be configured before
    Django model classes are imported.
    """
    from django.db import models

    return {
        # String-like
        models.CharField: GraphQLString,
        models.TextField: GraphQLString,
        models.EmailField: GraphQLString,
        models.SlugField: GraphQLString,
        models.URLField: GraphQLString,
        models.FileField: GraphQLString,
        models.FilePathField: GraphQLString,
        models.IPAddressField: GraphQLString,
        models.GenericIPAddressField: GraphQLString,
        # Numeric
        models.IntegerField: GraphQLInt,
        models.SmallIntegerField: GraphQLInt,
        models.BigIntegerField: GdxBigInt,
        models.PositiveIntegerField: GraphQLInt,
        models.PositiveSmallIntegerField: GraphQLInt,
        models.PositiveBigIntegerField: GdxBigInt,
        models.AutoField: GraphQLID,
        models.BigAutoField: GraphQLID,
        models.SmallAutoField: GraphQLID,
        models.FloatField: GraphQLFloat,
        # Preserve DecimalField precision on the output wire using the same
        # Decimal scalar already used for generated input and filter values.
        models.DecimalField: GdxDecimal,
        models.DurationField: GraphQLFloat,
        # Boolean
        models.BooleanField: GraphQLBoolean,
        # Date/Time
        models.DateField: GdxDate,
        models.DateTimeField: GdxDateTime,
        models.TimeField: GdxTime,
        # Special
        models.UUIDField: GdxUUID,
        models.BinaryField: GraphQLString,
        # v2 RAW-JSON default: a model ``JSONField`` renders as the raw ``JSON``
        # scalar (structured passthrough), NOT the string-encoded ``JSONString``.
        models.JSONField: GdxJSON,
    }


# Module-level cache, populated on first use
_DJANGO_TO_GQL: dict | None = None


def _get_django_to_gql() -> dict:
    """Return the Django→GraphQL scalar mapping (lazy-built once)."""
    global _DJANGO_TO_GQL
    if _DJANGO_TO_GQL is None:
        _DJANGO_TO_GQL = _build_django_to_gql()
    return _DJANGO_TO_GQL


# ---------------------------------------------------------------------------
# Relation field detection
# ---------------------------------------------------------------------------


def _is_relation_field(field: Any) -> bool:
    """Return True if field is a Django relation (FK, M2M, O2O, etc.).

    Primary check: isinstance against Django's RelatedField / ForeignObjectRel.
    Fallback: field.is_relation attribute (covers exotic custom field types
    that subclass neither but still declare the standard is_relation sentinel).
    """
    from django.db.models.fields.related import ForeignObjectRel, RelatedField

    if isinstance(field, (RelatedField, ForeignObjectRel)):
        return True
    # Fallback: check for the is_relation attribute (all relation fields have it)
    return bool(getattr(field, "is_relation", False))


def _get_related_model(field: Any) -> type | None:
    """Return the related model class for a relation field, or None."""
    # FK, O2O: field.related_model
    related = getattr(field, "related_model", None)
    if related is not None:
        return related
    # Reverse relations: field.field.model
    rel_field = getattr(field, "field", None)
    if rel_field is not None:
        return getattr(rel_field, "model", None)
    return None


def _is_many_relation(field: Any) -> bool:
    """Return True if this is a to-many relation (M2M, reverse FK, GenericRelation).

    IMPORTANT: OneToOneRel (the reverse side of a forward OneToOneField)
    is a SUBCLASS of ManyToOneRel (issubclass(OneToOneRel, ManyToOneRel)
    is True), so a naive isinstance(field, ManyToOneRel) check would
    misclassify a reverse O2O as to-many and render it as a <Model>ListType
    container. graphene-django renders a reverse O2O as a SINGLE nullable Field
    (converter.convert_onetoone_field_to_djangomodel, registered on
    models.OneToOneRel), NOT a list container. We must therefore EXCLUDE
    OneToOneRel BEFORE the ManyToOneRel check so reverse O2O flows
    through the to-ONE relation arm of _to_graphql_field.

    DEFECT B: a GenericRelation (django.contrib.contenttypes) is a to-MANY
    relation rendered by graphene as the related model's <Model>ListType
    results/totalCount container (converter.convert_generic_relation_to_object_list
    -> _nested_list_object_field). It does NOT subclass any of the rel classes
    below (it is a forward ForeignObject descriptor), so it must be matched
    explicitly — otherwise it falls through to the to-ONE arm and renders as a
    SINGLE object instead of the list container.
    """
    from django.contrib.contenttypes.fields import GenericRelation
    from django.db.models import (
        ManyToManyField,
        ManyToManyRel,
        ManyToOneRel,
        OneToOneRel,
    )

    if isinstance(field, OneToOneRel):
        return False
    if isinstance(field, GenericRelation):
        return True
    return isinstance(field, (ManyToManyField, ManyToManyRel, ManyToOneRel))


# ---------------------------------------------------------------------------
# GenericForeignKey output (DEFECT B — basic GFK -> flat object)
# ---------------------------------------------------------------------------
# graphene-django renders a model's GenericForeignKey OUTPUT field as a flat
# ``GenericForeignKeyType`` (base_types.GenericForeignKeyType) with three fields:
# ``app_label: String``, ``id: ID``, ``model_name: String``. Its default_resolver
# reads ``instance._meta.app_label`` / ``instance.id`` / ``instance._meta.model.__name__``
# from the RESOLVED content object. The native flat type below mirrors that shape
# and resolver semantics byte-for-byte (camelCase keys ``appLabel``/``id``/``modelName``).
#
# NOTE (#8 / Track 2, OUT OF SCOPE here): when the owning type declares
# ``Meta.unions`` for this GFK, graphene emits a typed GraphQLUnion instead of
# the flat type. That union output path is a SEPARATE, larger defect and is NOT
# implemented here — this only handles the basic GFK -> flat object case.


def _is_generic_foreign_key(field: Any) -> bool:
    """Return True if field is a django.contrib.contenttypes GenericForeignKey."""
    from django.contrib.contenttypes.fields import GenericForeignKey

    return isinstance(field, GenericForeignKey)


# Module-level cache for the single shared flat GFK GraphQLObjectType.
_GFK_FLAT_TYPE: Any = None


def _gfk_flat_resolver(attr_name: str):
    """Build a resolver reading attr_name from the resolved content object.

    Mirrors base_types.resolver used by graphene's GenericForeignKeyType:
    app_label -> instance._meta.app_label, id -> instance.pk,
    model_name -> instance._meta.model.__name__. A null content object
    (unresolved / unregistered target) yields None for every sub-field.

    The id arm reads root.pk (the primary key WHATEVER its column name),
    not root.id: a model with a custom primary key (e.g. a slug PK) has no
    id attribute, so root.id raised AttributeError. root.pk is
    the pk on every model regardless of the pk field's name.
    """

    def _resolve(root: Any, _info: Any) -> Any:
        if root is None:
            return None
        if attr_name == "app_label":
            return root._meta.app_label
        if attr_name == "id":
            return root.pk
        if attr_name == "model_name":
            return root._meta.model.__name__
        return None  # pragma: no cover - defensive

    return _resolve


def _get_gfk_flat_type() -> Any:
    """Return the shared flat GenericForeignKeyType GraphQLObjectType (lazy).

    SDL parity: name GenericForeignKeyType, fields appLabel: String,
    id: ID, modelName: String — matching graphene's
    base_types.GenericForeignKeyType.
    """
    global _GFK_FLAT_TYPE
    if _GFK_FLAT_TYPE is None:
        from graphql import GraphQLObjectType

        from django_graphex.core.bridge import GdxPayload
        from django_graphex.core.ir import GdxMeta

        _GFK_FLAT_TYPE = GraphQLObjectType(
            name="GenericForeignKeyType",
            description=(" Auto generated Type for a model's GenericForeignKey field "),
            fields={
                "appLabel": GraphQLField(
                    GraphQLString, resolve=_gfk_flat_resolver("app_label")
                ),
                "id": GraphQLField(GraphQLID, resolve=_gfk_flat_resolver("id")),
                "modelName": GraphQLField(
                    GraphQLString, resolve=_gfk_flat_resolver("model_name")
                ),
            },
            # gdx bridge (D8 invariant): every native object type must carry
            # extensions['gdx'] or ``bridge.assert_gdx_bridge`` hard-fails when a
            # schema containing this type is built.
            extensions={
                "gdx": GdxPayload(GdxMeta(name="GenericForeignKeyType")),
                FLAT_GFK_FALLBACK_EXT: True,
            },
        )
    return _GFK_FLAT_TYPE


def _compile_generic_foreign_key(field: Any) -> dict[str, GraphQLField]:
    """Compile a GenericForeignKey output field -> flat GenericForeignKeyType.

    The field resolver reads the GFK accessor (e.g. note.content_object) from
    the parent row; a null / unregistered-target content object renders as null
    (the field and all its sub-fields are nullable, matching graphene).

    Args:
        field: Django generic foreign key to expose on the owner type.

    Returns:
        The flat output field with a permission-aware target resolver.
    """
    field_name: str = field.name
    camel_name: str = _to_camel_case(field_name)

    def _gfk_resolver(
        root: Any, info: GraphQLResolveInfo | None, *, _name: str = field_name
    ) -> Any:
        """Resolve the target, redacting it when denied or hidden by its type.

        Args:
            root: Owner model or mapping containing the GFK accessor.
            info: Resolve info carrying the Registry and, in a pruned schema, the
                effective ACL, or None outside GraphQL execution.
            _name: The Python GFK accessor name.

        Returns:
            The permitted target model, or None when unavailable or denied.

        Raises:
            TypeError: If a registered target hook returns an invalid queryset.
        """
        from django_graphex.utils import gfk_target_is_visible, read_gfk_target

        target, scoped = read_gfk_target(root, _name)
        if target is None:
            return None
        extensions = getattr(getattr(info, "schema", None), "extensions", None) or {}
        granted = extensions.get(EFFECTIVE_GRANTS_EXT)
        if granted is not None:
            from django_graphex.core.perm_labels import required_perms_for

            if not required_perms_for(type(target), "retrieve") <= granted:
                return None
        if scoped or gfk_target_is_visible(target, info):
            return target
        return None

    _gfk_resolver._gqx_automatic_gfk = True  # type: ignore[attr-defined]

    return {
        camel_name: GraphQLField(
            type_=_get_gfk_flat_type(),
            resolve=_gfk_resolver,
        )
    }


# ---------------------------------------------------------------------------
# Choices fields -> GraphQLEnumType (S-enum-1)
# ---------------------------------------------------------------------------


def _compile_choices_enum_field(
    field: Any,
    graphene_registry: Any,
) -> GraphQLField | None:
    """Compile a choices field to a GraphQLField wrapping a GraphQLEnumType.

    Builds (or fetches the shared) enum via the graphene-free canonical builder
    converter.build_choices_enum_type, which memoizes the enum in the
    graphene_registry slot the native filter-input path also reads — so
    OUTPUT and FILTER-INPUT share ONE enum instance per (model, field).

    A MultiSelectField renders GraphQLList(enum) (mirroring the
    converter's DjangoListField(enum) branch); a plain choices field renders
    the enum directly. OUTPUT scalars are always nullable (graphene #1494
    parity), so the enum is NOT wrapped in GraphQLNonNull.

    Returns None when the field has no usable choices (caller falls through
    to the scalar mapping).
    """
    from django_graphex.converter import (  # noqa: PLC0415
        build_choices_enum_type,
        is_multiselect_field,
    )

    field_name: str = field.name if hasattr(field, "name") else field.attname

    enum_type = build_choices_enum_type(field, graphene_registry)
    if enum_type is None:
        return None

    gql_type: Any = GraphQLList(enum_type) if is_multiselect_field(field) else enum_type

    def _default_resolver(root: Any, _info: Any, *, _name: str = field_name) -> Any:
        if isinstance(root, dict):
            return root.get(_name)
        return getattr(root, _name, None)

    return GraphQLField(
        type_=gql_type, resolve=mark_attr_read(_default_resolver, field_name)
    )


# ---------------------------------------------------------------------------
# PostgreSQL ArrayField / RangeField output (audit rank 7)
# ---------------------------------------------------------------------------
# v1.x graphene rendered ``django.contrib.postgres.fields.ArrayField`` as a
# ``GraphQLList`` of the converted base field and a ``RangeField`` as a composite
# object. The native OUTPUT compiler previously had NO entry for either (the MRO
# walk over ``DJANGO_TO_GQL`` found nothing → ``{}`` → the field was silently
# DROPPED from the SDL — a real v1→v2 regression). This block restores native
# rendering for both.
#
# Dispatch is keyed on ``field.get_internal_type()`` (the same string-based seam
# the Pydantic schema builder in ``core/fields.py`` uses) rather than on
# ``isinstance`` against the real Django classes. This is deliberate: importing
# ``django.contrib.postgres.fields`` pulls in the psycopg adapter chain
# (``postgres.lookups`` → ``postgres.search`` → ``db.backends.postgresql``), so a
# top-level ``isinstance`` check would crash any install without psycopg — even
# when no Postgres field is in use. The internal-type string is stable across
# Django versions (``"ArrayField"`` for arrays; ``"IntegerRangeField"``,
# ``"BigIntegerRangeField"``, ``"DecimalRangeField"``, ``"DateRangeField"``,
# ``"DateTimeRangeField"`` for ranges — all end in ``"RangeField"``) and is
# computed by the field instance itself with no psycopg import required.

#: RangeField internal-type string → the GraphQL scalar of each bound (lower /
#: upper). Mirrors the element scalar Django uses for the range's base field.
_RANGE_INTERNAL_TO_BOUND: dict[str, Any] = {
    "IntegerRangeField": GraphQLInt,
    "BigIntegerRangeField": GraphQLInt,
    "DecimalRangeField": GraphQLFloat,
    "DateRangeField": GdxDate,
    "DateTimeRangeField": GdxDateTime,
}

#: Cache of the per-bound-type composite Range GraphQLObjectType, keyed by the
#: bound scalar's name so ``[Int]`` ranges and ``Date`` ranges get distinct,
#: reusable types.
_RANGE_COMPOSITE_TYPES: dict[str, Any] = {}


def _is_array_field(field: Any) -> bool:
    """Return True for a PostgreSQL ArrayField (psycopg-free detection)."""
    return field.get_internal_type() == "ArrayField"


def _is_range_field(field: Any) -> bool:
    """Return True for any PostgreSQL *RangeField (psycopg-free detection).

    Matches the abstract RangeField and every concrete subtype
    (IntegerRangeField, DateTimeRangeField, …): all report an internal
    type ending in "RangeField".
    """
    return field.get_internal_type().endswith("RangeField")


def _inner_output_type(
    field: Any,
    registry: Any,
    graphene_registry: Any,
) -> Any | None:
    """Resolve the GraphQL OUTPUT type for an ArrayField's base_field.

    Threads the base field through the SAME mapping rules the top-level scalar
    path uses, so an array's element type stays consistent with a standalone
    field of the same class:

    * a nested ArrayField recurses → GraphQLList(GraphQLList(inner))
      ([[Inner]]);
    * a base field with choices becomes the shared GraphQLEnumType via
      the canonical build_choices_enum_type builder ([Enum]);
    * any other base field maps through DJANGO_TO_GQL (CharField →
      String → [String]; IntegerField → Int → [Int]).

    Returns None when the base field type is unknown (the caller then drops
    the whole array, matching the scalar path's "skip unknown" behaviour).
    """
    if _is_array_field(field):
        nested = _inner_output_type(field.base_field, registry, graphene_registry)
        return None if nested is None else GraphQLList(nested)

    # Choices base field → shared enum ([Enum]). Only when the base field is
    # bound to a model (Django's ArrayField.contribute_to_class binds the base
    # field's ``model``/``name`` to the owning array field), so the canonical
    # enum name can be derived.
    if (
        graphene_registry is not None
        and getattr(field, "choices", None)
        and getattr(field, "model", None) is not None
    ):
        from django_graphex.converter import build_choices_enum_type  # noqa: PLC0415

        enum_type = build_choices_enum_type(field, graphene_registry)
        if enum_type is not None:
            return enum_type

    django_to_gql = _get_django_to_gql()
    for klass in type(field).__mro__:
        if klass in django_to_gql:
            return django_to_gql[klass]
    return None


def _compile_array_field(
    field: Any,
    registry: Any,
    graphene_registry: Any,
) -> dict[str, GraphQLField]:
    """Compile a PostgreSQL ArrayField → GraphQLList(<inner>).

    A nested array yields [[Inner]] (the inner type recurses). The list and
    its element are nullable, matching the OUTPUT nullability convention used by
    every other native scalar/relation field (#1494 parity — only the primary
    key is non-null on output). When the base field type is unknown the field is
    dropped (empty dict), mirroring the scalar fall-through.
    """
    field_name: str = field.name if hasattr(field, "name") else field.attname
    camel_name: str = _to_camel_case(field_name)

    inner = _inner_output_type(field.base_field, registry, graphene_registry)
    if inner is None:
        return {}

    def _default_resolver(root: Any, _info: Any, *, _name: str = field_name) -> Any:
        if isinstance(root, dict):
            return root.get(_name)
        return getattr(root, _name, None)

    return {
        camel_name: GraphQLField(
            type_=GraphQLList(inner),
            resolve=mark_attr_read(_default_resolver, field_name),
        )
    }


def _get_range_composite_type(bound_scalar: Any) -> Any:
    """Return the shared composite Range GraphQLObjectType for a bound scalar.

    DESIGN CHOICE (audit rank 7): a PostgreSQL RangeField renders as a
    composite OUTPUT object { lower, upper } typed by the range's element
    scalar (e.g. an IntegerRangeField → { lower: Int, upper: Int },
    a DateTimeRangeField → { lower: DateTime, upper: DateTime }). This
    was chosen over a flat serialized string because it is the simplest FAITHFUL
    representation of a range: both endpoints stay individually typed and
    queryable, and a psycopg Range object exposes .lower / .upper
    directly, so the default resolver needs no parsing. Both bounds are nullable
    (a range may be unbounded on either side, and OUTPUT scalars follow the
    #1494 always-nullable rule). The type is memoized per bound scalar so all
    Int ranges share one IntRange type, all Date ranges share one
    DateRange type, etc.
    """
    key = bound_scalar.name
    cached = _RANGE_COMPOSITE_TYPES.get(key)
    if cached is not None:
        return cached

    from graphql import GraphQLObjectType  # noqa: PLC0415

    from django_graphex.core.bridge import GdxPayload  # noqa: PLC0415
    from django_graphex.core.ir import GdxMeta  # noqa: PLC0415

    def _bound_resolver(attr: str):
        def _resolve(root: Any, _info: Any) -> Any:
            if root is None:
                return None
            value = (
                root.get(attr) if isinstance(root, dict) else getattr(root, attr, None)
            )
            # A DecimalRangeField bound is a Decimal, which the declared Float
            # scalar cannot serialize; deliver the (possibly rounded) float. A
            # non-finite Decimal is left alone so the scalar still rejects it.
            if isinstance(value, Decimal) and value.is_finite():
                return float(value)
            return value

        return _resolve

    name = f"{key}Range"
    composite = GraphQLObjectType(
        name=name,
        description=" Auto generated composite Type for a model's RangeField ",
        fields={
            "lower": GraphQLField(bound_scalar, resolve=_bound_resolver("lower")),
            "upper": GraphQLField(bound_scalar, resolve=_bound_resolver("upper")),
        },
        # gdx bridge (D8 invariant): every native object type must carry
        # extensions['gdx'] or ``bridge.assert_gdx_bridge`` hard-fails when a
        # schema containing this composite type is built.
        extensions={"gdx": GdxPayload(GdxMeta(name=name))},
    )
    _RANGE_COMPOSITE_TYPES[key] = composite
    return composite


def _compile_range_field(field: Any) -> dict[str, GraphQLField]:
    """Compile a PostgreSQL *RangeField → composite { lower, upper } object.

    See _get_range_composite_type for the shape rationale. An unknown range
    subtype absent from _RANGE_INTERNAL_TO_BOUND falls back to a String bound,
    so the field is still rendered rather than dropped.
    """
    field_name: str = field.name if hasattr(field, "name") else field.attname
    camel_name: str = _to_camel_case(field_name)

    bound_scalar = _RANGE_INTERNAL_TO_BOUND.get(
        field.get_internal_type(), GraphQLString
    )
    composite = _get_range_composite_type(bound_scalar)

    def _default_resolver(root: Any, _info: Any, *, _name: str = field_name) -> Any:
        if isinstance(root, dict):
            return root.get(_name)
        return getattr(root, _name, None)

    return {
        camel_name: GraphQLField(
            type_=composite,
            resolve=mark_attr_read(_default_resolver, field_name),
        )
    }


# ---------------------------------------------------------------------------
# Single field compiler
# ---------------------------------------------------------------------------


class _ForwardRelationResolver:
    """Resolve a forward to-one relation, scoped by the target's "get_queryset".

    The target type may be a lazy reference when the field is built, so whether
    the read is plain is decided against the resolved target on first use and
    then fixed (a "get_queryset" override added later is not seen, like other
    plan snapshots). A plain read is exactly the "dict_or_getattr_none" read the
    speedups executor may do natively, so it carries that marker.

    Attributes:
        _gqx_automatic_fk: Read by the optimizer to recognise this resolver.
    """

    _gqx_automatic_fk = True

    def __init__(self, name: str, target_gql: Any) -> None:
        """Store the relation name and the compiled target type.

        Args:
            name: The Python attribute of the relation.
            target_gql: The compiled target object type.
        """
        self._name = name
        self._target_gql = target_gql
        self._plain: bool | None = None

    def _is_plain(self) -> bool:
        """Report whether the target has no "get_queryset" override, once.

        Returns:
            True when the relation is a plain attribute read.
        """
        if self._plain is None:
            from django_graphex.core.compat import _gdx_graphene_type
            from django_graphex.utils import has_object_type_queryset_override

            target_type = _gdx_graphene_type(self._target_gql)
            self._plain = not has_object_type_queryset_override(target_type)
        return self._plain

    @property
    def __graphql_speedups__(self) -> tuple[str, str, str] | None:
        """Declare the plain read to graphql-core-speedups, or nothing.

        Returns:
            The "attr" marker for a plain read, else None (unmarked).
        """
        if self._is_plain():
            return ("attr", self._name, "dict_or_getattr_none")
        return None

    def __call__(self, root: Any, _info: Any) -> Any:
        """Return the related object visible under the target's scope.

        Args:
            root: The parent model instance (or dict).
            _info: The GraphQL resolve info.

        Returns:
            The related object, or None when absent or out of scope.
        """
        name = self._name
        if isinstance(root, dict):
            return root.get(name)
        if self._is_plain():
            return getattr(root, name, None)
        from django_graphex.utils import apply_object_type_get_queryset

        scoped_name = f"_gqx_scoped_{name}"
        sentinel = object()
        prefetched = getattr(root, scoped_name, sentinel)
        if prefetched is not sentinel:
            return prefetched

        related = getattr(root, name, None)
        if related is None:
            return None
        from django_graphex.core.compat import _gdx_graphene_type

        target_type = _gdx_graphene_type(self._target_gql)
        alias = getattr(getattr(root, "_state", None), "db", None)
        queryset = related.__class__._default_manager.db_manager(alias).filter(
            pk=related.pk
        )
        queryset = apply_object_type_get_queryset(queryset, target_type, _info)
        return related if queryset.exists() else None


def _to_graphql_field(
    field: Any,
    registry: Any,
    graphene_registry: Any = None,
) -> dict[str, GraphQLField]:
    """Map a single Django model field to a {camelCase_key: GraphQLField} dict.

    Returns a single-entry dict (keyed by camelCase field name) or an empty dict
    if the field cannot be mapped (unknown type, generic FK, etc.).

    Args:
        field: A Django model field instance.
        registry: An object with get_compiled(model_cls) → GraphQLObjectType.
        graphene_registry: The graphene Registry whose enum slot is SHARED
            with the native filter-input path (register_enum /
            get_type_for_enum). A choices field compiles to the SAME
            GraphQLEnumType instance both paths resolve. May be None for
            callers that never reach a choices field (the enum branch falls back
            to the scalar mapping when no shared registry is available).

    Returns:
        A dict {camel_name: GraphQLField} (one entry) or {} if skipped.
    """
    field_name: str = field.name if hasattr(field, "name") else field.attname
    camel_name: str = _to_camel_case(field_name)

    # --- Choices fields -> GraphQLEnumType (S-enum-1) -------------------------
    # A field with ``.choices`` renders as a real ``GraphQLEnumType`` (graphene
    # parity), NOT a scalar. The enum is built by the GRAPHENE-FREE canonical
    # builder ``converter.build_choices_enum_type`` and memoized in the SHARED
    # graphene ``Registry`` slot, so the native filter-input path
    # (``filtering.native_schema._choices_enum``) resolves the SAME instance for
    # one ``(model, field)``. A ``MultiSelectField`` (django-multiselectfield)
    # wraps the enum in ``GraphQLList`` to mirror the converter's
    # ``DjangoListField(enum)`` branch.
    if graphene_registry is not None and getattr(field, "choices", None):
        enum_field = _compile_choices_enum_field(field, graphene_registry)
        if enum_field is not None:
            return {camel_name: enum_field}

    # --- GenericForeignKey (DEFECT B) -----------------------------------------
    # A GFK has ``is_relation == True`` but NO fixed ``related_model`` (it is
    # polymorphic), so it would otherwise fall through ``_is_relation_field`` ->
    # ``_get_related_model() is None`` -> ``{}`` (silently dropped). Render it as
    # the flat ``GenericForeignKeyType`` BEFORE the relation arm. (The
    # unions -> GraphQLUnion variant is #8 / Track 2, out of scope.)
    if _is_generic_foreign_key(field):
        return _compile_generic_foreign_key(field)

    # --- PostgreSQL ArrayField / RangeField (audit rank 7) --------------------
    # These have no ``DJANGO_TO_GQL`` entry (the MRO walk would find nothing and
    # the field would be silently dropped — a v1→v2 regression). Render them
    # natively here, BEFORE the scalar fall-through: an ``ArrayField`` becomes a
    # ``GraphQLList`` of its (recursively resolved) element type, and a
    # ``*RangeField`` becomes a composite ``{ lower, upper }`` object. Detection
    # is by ``get_internal_type()`` so no psycopg import is triggered.
    if _is_array_field(field):
        return _compile_array_field(field, registry, graphene_registry)
    if _is_range_field(field):
        return _compile_range_field(field)

    # --- Relation fields ------------------------------------------------------
    if _is_relation_field(field):
        related_cls = _get_related_model(field)
        if related_cls is None:
            return {}

        # To-MANY relations (M2M / reverse FK / reverse M2M) are NOT compiled
        # here. graphene-django renders a to-many relation as the related model's
        # auto-derived ``<Model>ListType`` results/totalCount CONTAINER (NOT a
        # plain ``[Node]`` list) — see converter.convert_field_to_list_or_connection
        # / convert_many_rel_to_djangomodel -> _nested_list_object_field. That
        # container needs the graphene ``Registry`` (get_or_create_list_object_type),
        # which is not available to this compiler (it only has get_compiled). The
        # to-many container fields are therefore injected by
        # ``types._compile_relation_list_fields`` inside the output thunk, which
        # reuses the SAME native list-container builder the root compiler uses.
        # Returning ``{}`` here avoids emitting a divergent ``[Node]`` field.
        if _is_many_relation(field):
            return {}

        # To-ONE relation (FK / O2O): a zero-arg lambda thunk resolved via the
        # registry. graphene-django renders the OUTPUT FK field ALWAYS NULLABLE —
        # ``Field(_type, required=is_required(field) and input_flag == 'create')``
        # with ``input_flag is None`` for output makes ``required`` always False
        # (converter.convert_field_to_djangomodel). Native MUST match: do NOT
        # wrap the FK output in ``GraphQLNonNull``, even when the DB column is
        # NOT NULL. (This mirrors the model-scalar #1494 OUTPUT nullability rule;
        # input/filter FK nullability is owned by the input/filter path.)
        # Audit rank 6: a to-ONE relation whose target model is NOT registered
        # must NOT silently emit ``GraphQLString`` (a wire type mismatch — a
        # String standing in for an object type — that only surfaced at query
        # time). Partial registration is a LEGITIMATE use case (graphene-faithful
        # "drop-when-unregistered": a model may be exposed while some FK targets
        # are not), so we SKIP the field with a logged warning instead of
        # emitting a String or failing the whole build. The field simply does
        # not appear on the output type; the relation is never typed as a String.
        resolved_type = registry.get_compiled(related_cls)
        if resolved_type is None:
            _owner = getattr(getattr(field, "model", None), "__name__", "<model>")
            logger.warning(
                "Dropping to-one relation %r on %r: target model %r is not "
                "registered. Register a DjangoObjectType for %r to expose this "
                "relation (it was previously emitted as a silent GraphQLString).",
                field_name,
                _owner,
                related_cls.__name__,
                related_cls.__name__,
            )
            return {}

        # The to-one output remains nullable. A scoped prefetch stores the visible
        # destination under a dedicated attribute so an unrelated select_related
        # or caller-populated relation cache cannot substitute an unscoped row.
        gql_field = GraphQLField(
            type_=resolved_type,
            resolve=_ForwardRelationResolver(field_name, resolved_type),
        )
        return {camel_name: gql_field}

    # --- PostgreSQL HStoreField (audit: was silently DROPPED on OUTPUT) -------
    # ``HStoreField`` subclasses the BASE ``models.Field`` (NOT ``JSONField``),
    # so the MRO walk below finds nothing and the field would be dropped — while
    # the INPUT path DOES map it (fields.py ``"HStoreField": dict``). Restore
    # input/output symmetry by rendering it as the RAW ``JSON`` scalar here.
    # Detection is by ``get_internal_type()`` so no psycopg import is triggered.
    if field.get_internal_type() == "HStoreField":

        def _hstore_resolver(root: Any, _info: Any, *, _name: str = field_name) -> Any:
            if isinstance(root, dict):
                return root.get(_name)
            return getattr(root, _name, None)

        return {
            camel_name: GraphQLField(
                type_=GdxJSON, resolve=mark_attr_read(_hstore_resolver, field_name)
            )
        }

    # --- DurationField (audit B7: every populated read returned null) ---------
    # The SDL scalar stays ``Float`` (graphene-django parity, see the
    # DJANGO_TO_GQL comment above), but the column value is a ``timedelta``, and
    # ``Float`` cannot serialize one — a populated row yielded ``null`` plus a
    # "Float cannot represent non numeric value" field error. Resolve through
    # ``total_seconds()`` so the Float surface actually carries the value; the
    # INPUT side maps ``timedelta`` to the SAME ``Float`` (seconds), which
    # pydantic coerces straight back, so the round-trip closes.
    if field.get_internal_type() == "DurationField":

        def _duration_resolver(
            root: Any, _info: Any, *, _name: str = field_name
        ) -> Any:
            value = (
                root.get(_name)
                if isinstance(root, dict)
                else getattr(root, _name, None)
            )
            return value.total_seconds() if isinstance(value, timedelta) else value

        return {
            camel_name: GraphQLField(type_=GraphQLFloat, resolve=_duration_resolver)
        }

    # ``BinaryField`` has the same shape of defect as ``DurationField`` above:
    # the SDL surface is ``String`` (graphene parity), but the column yields
    # ``bytes`` (or a ``memoryview`` on some backends), which ``String`` cannot
    # serialize — every populated read answered ``null`` plus a field error.
    # Encoding is ALWAYS base64, never "UTF-8 when it happens to decode": a
    # column holding arbitrary bytes would otherwise change representation the
    # moment one byte stopped being valid UTF-8, leaving the client no way to
    # tell which of the two it received. Base64 also matches what the
    # subscription payload encoder already sends for the same column.
    if field.get_internal_type() == "BinaryField":

        def _binary_resolver(root: Any, _info: Any, *, _name: str = field_name) -> Any:
            value = (
                root.get(_name)
                if isinstance(root, dict)
                else getattr(root, _name, None)
            )
            if value is None or isinstance(value, str):
                return value
            if isinstance(value, memoryview):
                value = value.tobytes()
            if isinstance(value, (bytes, bytearray)):
                return base64.b64encode(bytes(value)).decode("ascii")
            return value

        return {camel_name: GraphQLField(type_=GraphQLString, resolve=_binary_resolver)}

    # --- Scalar fields: map via DJANGO_TO_GQL --------------------------------
    django_to_gql = _get_django_to_gql()
    gql_scalar = None

    # Walk the MRO to find the most specific mapping
    for klass in type(field).__mro__:
        if klass in django_to_gql:
            gql_scalar = django_to_gql[klass]
            break

    if gql_scalar is None:
        # Unknown field type — skip gracefully
        return {}

    # Nullability (#1494 parity): graphene-django renders OUTPUT model-scalar
    # fields as ALWAYS NULLABLE (converter passes
    # ``required=is_required(field) and input_flag == 'create'`` — output's
    # input_flag is None, so required is always False). Native MUST match: do
    # NOT reflect the DB NOT NULL constraint on output. The ONLY non-null
    # OUTPUT scalar is the primary key, which graphene renders ``id: ID!``.
    # NOTE: this is OUTPUT-only; INPUT / filter-input nullability is owned by
    # the input compiler / filtering builder and is unchanged.
    is_pk = getattr(field, "primary_key", False)

    if is_pk:
        gql_type: Any = GraphQLNonNull(gql_scalar)
    else:
        gql_type = gql_scalar

    def _default_resolver(  # type: ignore[no-redef]
        root: Any,
        _info: Any,
        *,
        _name: str = field_name,
    ) -> Any:
        if isinstance(root, dict):
            return root.get(_name)
        return getattr(root, _name, None)

    gql_field = GraphQLField(
        type_=gql_type,
        resolve=mark_attr_read(_default_resolver, field_name),
    )
    return {camel_name: gql_field}


# ---------------------------------------------------------------------------
# Full model field compiler
# ---------------------------------------------------------------------------


def compile_output_fields(
    model: type,
    registry: Any,
    *,
    only_fields: list[str] | tuple[str, ...] | None = None,
    exclude_fields: list[str] | tuple[str, ...] | None = None,
    include_fields: list[str] | tuple[str, ...] | None = None,
    graphene_registry: Any = None,
) -> dict[str, GraphQLField]:
    """Compile all output fields for a Django model.

    Iterates model "_meta.get_fields()" (non-private, concrete and relation
    fields) and calls "_to_graphql_field" for each. The result is a flat
    "{camelCase_name: GraphQLField}" dict suitable for "GraphQLObjectType".

    Args:
        model: Django model class.
        registry: Object with a "get_compiled(model_cls)" method.
        only_fields: If provided, only include fields in this list.
        exclude_fields: If provided, exclude fields in this list.
        include_fields: If provided, FORCE-include these fields even when they
            would be skipped by "only_fields" / "exclude_fields" (issue #65).
            "include_fields" does NOT restrict the output (use "only_fields" for
            that); it overrides the skip filters for the named fields, mirroring
            "converter.construct_fields" on the graphene path.
        graphene_registry: The graphene "Registry" whose enum slot is SHARED with
            the native filter-input path. Threaded into "_to_graphql_field" so a
            choices field compiles to the SAME "GraphQLEnumType" instance both
            paths resolve (S-enum-1). When None, choices fields fall back to the
            scalar mapping.

    Returns:
        Dict of "{camelCase_name: GraphQLField}".

    Raises:
        ImproperlyConfigured: Django metadata enumeration fails for the model.
    """
    fields: dict[str, GraphQLField] = {}

    # get_fields() returns concrete + relation fields, parents included.
    # Parents must be included: for a multi-table-inherited child every
    # inherited column (its pk included) lives on the parent, so excluding them
    # produced a type missing even "id". An abstract base contributes its fields
    # to the child directly, so nothing is duplicated there either — get_fields
    # cannot return two entries under one name.
    try:
        all_fields = model._meta.get_fields()
    except Exception as exc:
        model_label = getattr(model._meta, "label", model.__name__)
        raise ImproperlyConfigured(
            f"Failed to enumerate fields for model {model_label}"
        ) from exc

    for field in all_fields:
        # Skip reverse relations (they are auto-created by Django for O2O/FK targets)
        # unless explicitly in only_fields
        field_name = getattr(field, "name", getattr(field, "attname", None))
        if field_name is None:
            continue

        # The implicit parent link of a multi-table-inherited child ("<parent>_ptr")
        # is Django's join plumbing, not data: the child now exposes every
        # inherited column directly, so the link would only offer a redundant hop
        # back to a copy of the same row.
        if getattr(getattr(field, "remote_field", None), "parent_link", False):
            continue

        # ``include_fields`` force-includes a field even when only/exclude would
        # skip it (issue #65). Mirrors ``converter.construct_fields`` on the
        # graphene path: a force-included field bypasses BOTH skip filters.
        _force_included = include_fields is not None and field_name in include_fields

        # Apply only_fields filter
        if (
            not _force_included
            and only_fields is not None
            and field_name not in only_fields
        ):
            continue

        # Apply exclude_fields filter
        if (
            not _force_included
            and exclude_fields is not None
            and field_name in exclude_fields
        ):
            continue

        # Skip auto-created reverse relations unless explicitly requested.
        #
        # NOTE on reverse O2O (#1581): a reverse ``OneToOneField`` is an
        # auto-created ``OneToOneRel`` (to-ONE) that is ALSO skipped here. Unlike
        # to-MANY reverse relations (reverse FK / reverse M2M) — which are
        # re-injected as ``<Model>ListType`` containers by
        # ``types._compile_relation_list_fields`` — a reverse O2O has no
        # compensating injection in THIS compiler, because rendering it
        # graphene-faithfully requires the PER-TYPE registry (graphene drops the
        # field when the target model is not registered in that registry, see
        # ``converter.convert_onetoone_field_to_djangomodel``). This compiler only
        # sees the SHARED output registry, so reverse-O2O injection is delegated
        # to ``types._compile_reverse_o2o_fields`` inside the output thunk, which
        # has the per-type registry and mirrors graphene exactly.
        if getattr(field, "auto_created", False) and not getattr(
            field, "concrete", True
        ):
            if only_fields is None or field_name not in (only_fields or []):
                continue

        field_map = _to_graphql_field(field, registry, graphene_registry)
        fields.update(field_map)

    return fields


def _serves_its_own_value(gql_field: Any) -> bool:
    """Report whether a compiled field hands out the value it was derived from.

    A field is either absent (the compiler emitted nothing under that name, so
    there is nothing to hand out) or present and possibly STAMPED: the declared
    class attribute that publishes a column's name over a resolver of its own
    carries "MASKED_COLUMN_EXT", written by the compiler as it picked that
    resolver. Reading the stamp is what keeps this from guessing at a resolver
    it cannot read.

    Args:
        gql_field: The compiled field found under the wire name, or "None" when
            the type publishes no such field.

    Returns:
        True when the field serves the value of whatever it was compiled from.
    """
    if gql_field is None:
        return False
    return not (getattr(gql_field, "extensions", None) or {}).get(MASKED_COLUMN_EXT)


def publishes_column_value(node_type: Any, field: Any) -> bool:
    """Report whether a compiled type hands out the VALUE a model column holds.

    The one predicate the ordering and filtering projection guards share.
    "Meta.only_fields" / "Meta.exclude_fields" are a security boundary, so both
    axes need the same answer to the same question, and the question is about
    the VALUE on the row -- not about a name in the SDL, which a declaration can
    publish over a resolver that serves something else.

    What it computes, exactly three rules against the COMPILED field map of the
    type it is handed:

    - A column whose field the type publishes unstamped is published. Absence
      and a masked stamp are the same answer, so a projection that dropped the
      column, a compiler rule that dropped its relation, and a declaration that
      masked it all read alike.
    - A forward relation owns the column holding the TARGET's key, so it is
      published only when the relation field itself is published AND the type
      that relation resolves to publishes the referenced field in turn. The
      recursion follows the compiled field's own type, never a registry, so it
      describes the schema the caller is holding.
    - A multi-table-inheritance parent link is followed to the key it points at
      and asked of the SAME type: the compiler drops the link as plumbing while
      publishing the inherited key, and the two hold one value per row.

    Nothing here re-reads "Meta". The compiled type IS the SDL, so an answer
    cannot drift from what the schema serves, and a filter the compiler grows
    later is inherited rather than mirrored.

    What it does NOT answer, deliberately:

    - Whether a relation may be TRAVERSED. A field owning no column -- a reverse
      relation, a many-to-many, a generic foreign key -- has no value to publish
      here and answers False; that is not a statement about joining through it.
    - Whether a resolver returns the column after all. A body no build-time
      analysis can read is treated as a mask, so a "resolve_<name>" that happens
      to return the real column costs its column. The one exception is the
      compiler-visible same-name source shortcut, which is not stamped because
      the resolver provably reads that very attribute.
    - Which type serves the model. The caller names it. Under
      "PERMISSION_SCOPED_SCHEMA" that means naming the type from the SERVING
      schema: the pruned clone publishes less, and only the clone can say so.
      The cost is that no answer may be memoized on the model or on the
      declaring class -- it belongs to one compiled type -- and that a caller
      holding only a model has nothing to ask.

    Fails CLOSED at every unknown: a caller with no compiled field map, a
    relation resolving to something with no fields of its own (a union, a
    scalar), or a field carrying no column all answer False.

    Args:
        node_type: The compiled type serving the model's rows, taken from the
            schema that will serve the request, or any object carrying no field
            map (which fails closed).
        field: The model field to ask about, as "model._meta" holds it.

    Returns:
        True when the type publishes the value of the column that field owns.
    """
    fields = getattr(node_type, "fields", None)
    if not isinstance(fields, dict) or not getattr(field, "concrete", False):
        return False

    # A concrete field with a DIFFERENT target field is a forward relation: its
    # column stores the target's key, so the target field is what has to be
    # published. A field pointing at ITSELF -- a one-to-one relation to "self"
    # declared as the primary key, which Django's system checks accept -- is its
    # own column, and the walk has to stop here: sending its question to the
    # target type sends it straight back, and the recursion runs until the
    # interpreter raises. No other model shape reaches this clause, so it is
    # pinned by a fixture of its own (tests.models.SelfKeyedNode); deleting it
    # leaves the whole suite green and the schema build dead on that model.
    #
    # ponytail: an identity check, not a cycle detector. A LONGER cycle through
    # several models cannot be built -- each hop's target must already exist to
    # be pointed at -- so a visited-set would cost every call to guard a shape
    # Django cannot express.
    target = getattr(field, "target_field", None)
    if target is None or target is field:
        return _serves_its_own_value(fields.get(_to_camel_case(field.name)))

    if getattr(getattr(field, "remote_field", None), "parent_link", False):
        return publishes_column_value(node_type, target)

    relation = fields.get(_to_camel_case(field.name))
    if not _serves_its_own_value(relation):
        return False
    return publishes_column_value(get_named_type(relation.type), target)
