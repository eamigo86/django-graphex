"""Utility functions for Django-GraphQL integration."""

from __future__ import annotations

import dataclasses
import inspect
import logging
import re
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from decimal import Decimal
from numbers import Number
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import connections
from django.db.models import (
    NOT_PROVIDED,
    IntegerField,
    Manager,
    ManyToManyRel,
    ManyToOneRel,
    Model,
    Prefetch,
    QuerySet,
    Subquery,
    UUIDField,
)
from django.db.models.base import ModelBase
from django.db.models.constants import LOOKUP_SEP
from graphql import (
    GraphQLError,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLUnionType,
    get_named_type,
    is_type_sub_type_of,
)
from graphql.execution.values import get_argument_values
from graphql.language.ast import (
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    InlineFragmentNode,
    NamedTypeNode,
    SelectionSetNode,
)
from text_unidecode import unidecode

from ._directives_eval import is_selection_skipped
from ._execution_state import ExecutionStates
from ._strconv import to_snake_case
from .errors import ErrorType
from .settings import graphql_api_settings

# Bound parameters per IN query when the database reports no limit, and the
# room kept for the other parameters a scoped queryset carries.
_DEFAULT_IN_PARAMS = 5000
_RESERVED_PARAMS = 100

if TYPE_CHECKING:
    from django.db.models import Field
    from graphql import GraphQLResolveInfo, GraphQLType


def _pk_preparation_failed_for_id(
    error: ValueError | TypeError | ValidationError, pk_field: Any, raw_id: Any
) -> bool:
    """Identify a conversion failure for the ID passed to this PK lookup.

    An unrelated queryset error can have the same exception class, and a custom
    queryset can prepare another value for the same primary key. Match both the
    field instance and the original positional argument in the preparation frame,
    regardless of the custom method's parameter name.

    Args:
        error: The exception raised by the lookup.
        pk_field: The model primary-key field used by that lookup.
        raw_id: The original lookup argument.

    Returns:
        Whether this lookup's primary-key preparation raised the exception.
    """
    traceback = error.__traceback__
    missing = object()
    while traceback is not None:
        frame = traceback.tb_frame
        if (
            frame.f_code.co_name in {"get_prep_value", "to_python"}
            and frame.f_code.co_argcount >= 2
            and frame.f_locals.get("self") is pk_field
            and frame.f_locals.get(frame.f_code.co_varnames[1], missing) is raw_id
        ):
            return True
        traceback = traceback.tb_next
    return False


def _get_by_pk_or_none(queryset: QuerySet, raw_id: Any) -> Model | None:
    """Look up an ID while distinguishing malformed from missing primary keys.

    The original queryset lookup performs primary-key preparation exactly once;
    no precheck changes custom field coercion or custom queryset arguments.

    Args:
        queryset: The already scoped queryset to search.
        raw_id: The original ID supplied by the caller.

    Returns:
        The matching model, or None for a well-formed missing ID.

    Raises:
        GraphQLError: If this ID fails the model primary key's preparation.
        ValueError: If an unrelated queryset operation raises it.
        TypeError: If an unrelated queryset operation raises it.
        ValidationError: If an unrelated queryset operation raises it.
    """
    try:
        return queryset.get(pk=raw_id)
    except queryset.model.DoesNotExist:
        return None
    except (ValueError, TypeError, ValidationError) as error:
        pk_field = queryset.model._meta.pk
        if not _pk_preparation_failed_for_id(error, pk_field, raw_id):
            raise
        if isinstance(pk_field, IntegerField):
            message = "Invalid ID: expected an integer."
        elif isinstance(pk_field, UUIDField):
            message = "Invalid ID: expected a UUID."
        else:
            message = "The ID format is invalid."
        raise GraphQLError(message, extensions={"code": "INVALID_ID"}) from None


# ``django.contrib.contenttypes.fields`` imports the ``ContentType`` MODEL at
# module top, so importing it eagerly here would touch the model registry during
# Django app-population and raise ``AppRegistryNotReady`` whenever
# ``django_graphex`` is listed in ``INSTALLED_APPS``. The contenttypes classes
# are only ever needed for ``isinstance`` checks at QUERY time (long after
# ``django.setup()``), so the import is deferred and the resolved classes cached
# once in a process-global tuple. ``_gfk_field_types()`` returns
# ``(GenericForeignKey, GenericRel, GenericRelation)``; the named accessors below
# index into that cached tuple so every hot-path ``isinstance`` site pays only a
# single attribute/None check after the one-time import.
_GFK_FIELD_TYPES: tuple[type, type, type] | None = None


def _gfk_field_types() -> tuple[type, type, type]:
    """Return (GenericForeignKey, GenericRel, GenericRelation), importing once.

    The contenttypes field classes are imported lazily (not at module top) so
    that importing django_graphex never loads the ContentType model
    before the app registry is ready. The resolved tuple is cached process-wide,
    so repeated calls on the optimizer hot path cost one global lookup.

    Returns:
        The three Django generic-relation field classes used by the optimizer's
        isinstance checks.
    """
    global _GFK_FIELD_TYPES
    if _GFK_FIELD_TYPES is None:
        from django.contrib.contenttypes.fields import (
            GenericForeignKey,
            GenericRel,
            GenericRelation,
        )

        _GFK_FIELD_TYPES = (GenericForeignKey, GenericRel, GenericRelation)
    return _GFK_FIELD_TYPES


def _generic_foreign_key_type() -> type:
    """Return the cached GenericForeignKey class (lazy import)."""
    return _gfk_field_types()[0]


def _generic_rel_type() -> type:
    """Return the cached GenericRel class (lazy import)."""
    return _gfk_field_types()[1]


def _generic_relation_type() -> type:
    """Return the cached GenericRelation class (lazy import)."""
    return _gfk_field_types()[2]


@dataclasses.dataclass
class PrefetchPlan:
    """Column narrowing plan for a single direct prefetch branch.

    Attributes:
        only_cols: The list of attname/dotted paths to pass to ".only()".
        child_select: The list of forward-FK heads to pass to
            ".select_related()" on the child queryset (closes GAP-1 N+1).
        child_annotations: Annotation expressions to inject via ".annotate()"
            on the child queryset (phase-d AnnotatedField support).
        child_aliases: Alias expressions to inject via ".alias()" BEFORE
            ".annotate()" on the child queryset.
        generic_buckets: For a GFK exposed as a "DjangoUnionType" (Track-2), a
            "{member_model: narrowed_queryset}" map describing one
            per-content-type narrowing for the GenericPrefetch emission.
            Empty for every non-GFK-union plan, so existing call sites are
            byte-identical.
        gfk_field: The owning "GenericForeignKey" field for a Track-2
            GFK-union plan. Carried through to emission so the content-type
            de-duplication can mirror Django's own keying (calling
            "get_for_model" with "for_concrete_model=gfk_field.for_concrete_model").
            None for every non-GFK-union plan.
    """

    only_cols: list[str]
    child_select: list[str]
    child_annotations: dict = dataclasses.field(default_factory=dict)
    child_aliases: dict = dataclasses.field(default_factory=dict)
    generic_buckets: dict = dataclasses.field(default_factory=dict)
    gfk_field: Any = None


def is_valid_django_model(model: Any) -> bool:
    """Return whether "model" is a Django model class.

    Args:
        model: The object to test.

    Returns:
        valid: True if "model" is a subclass of "django.db.models.Model".
    """
    return inspect.isclass(model) and issubclass(model, Model)


def maybe_queryset(value: Any) -> Any:
    """Return a queryset for a manager, or the value unchanged.

    Args:
        value: A model manager or any other value.

    Returns:
        result: "value.get_queryset()" when "value" is a "Manager", else
            "value" unchanged.
    """
    if isinstance(value, Manager):
        value = value.get_queryset()
    return value


def to_const(string: str) -> str:
    """Convert a label to an uppercase GraphQL enum constant name.

    Args:
        string: The human-readable label (e.g. a model choice display).

    Returns:
        An uppercase, underscore-separated constant safe for an enum name.
    """
    return re.sub(r"[\W|^]+", "_", unidecode(string)).upper()


def not_found_error(model: type[Model], pk: Any) -> list:
    """Return a one-entry "ErrorType" list for a missing object.

    Centralizes the "object not found" mutation error so its wording stays
    consistent across types and mutations.

    Args:
        model: The Django model that was looked up.
        pk: The primary key that did not match a row.

    Returns:
        A single-element list of "ErrorType" with the "id" field set.
    """
    return [
        ErrorType(
            field="id",
            messages=["{} with id {} does not exist.".format(model.__name__, pk)],
        )
    ]


def get_reverse_fields(model: type[Model]) -> Iterator[tuple[str, Any]]:
    """Yield the reverse relation fields of a Django model.

    Args:
        model: The Django model class to inspect.

    Yields:
        Pairs of the field name and its reverse relation descriptor.
    """
    reverse_fields = {
        f.name: f for f in model._meta.get_fields() if f.auto_created and not f.concrete
    }

    for name, field in reverse_fields.items():
        # Django =>1.9 uses 'rel', django <1.9 uses 'related'
        related = getattr(field, "rel", None) or getattr(field, "related", None)
        if isinstance(related, ManyToOneRel):
            yield (name, related)
        elif isinstance(related, ManyToManyRel) and not related.symmetrical:
            yield (name, related)


def to_kebab_case(name: str) -> str:
    """Convert a name to kebab-case format.

    Args:
        name: The name to convert.

    Returns:
        The kebab-cased name.
    """
    s1 = re.sub("(.)([A-Z][a-z]+)", r"\1-\2", name.title().replace(" ", ""))
    return re.sub("([a-z0-9])([A-Z])", r"\1-\2", s1).lower()


def get_related_model(field: Field) -> type[Model]:
    """Return the related model of a Django relation field.

    Args:
        field: The Django relation field to inspect.

    Returns:
        The related Django model class.
    """
    return field.remote_field.model


def get_model_fields(model: type[Model]) -> list[tuple[str, Any]]:
    """Return all fields of a Django model, including reverse fields.

    Args:
        model: The Django model class to inspect.

    Returns:
        A list of "(name, field)" pairs for every local and reverse field.
    """
    private_fields = model._meta.private_fields

    all_fields_list = (
        list(model._meta.fields)
        + list(model._meta.local_many_to_many)
        + list(private_fields)
        + list(model._meta.fields_map.values())
    )

    # Make sure we don't duplicate local fields with "reverse" version
    # and get the real reverse django related_name
    reverse_fields = list(get_reverse_fields(model))
    exclude_fields = [field[1] for field in reverse_fields]

    local_fields = [
        (field.name, field) for field in all_fields_list if field not in exclude_fields
    ]

    all_fields = local_fields + reverse_fields

    return all_fields


def _keep_clean_value(value: Any) -> bool:
    """Keep nonempty values and meaningful numeric or boolean zero.

    Args:
        value: A recursively cleaned response value.

    Returns:
        Whether the value should remain in its parent container.
    """
    return (
        bool(value)
        or value is False
        or (isinstance(value, (Number, Decimal)) and value == 0)
    )


def clean_dict(d: Any) -> Any:
    """Remove null, empty strings and empty containers from nested data.

    Numeric zero and false are retained at every nesting level. New mappings
    and lists are returned, leaving the input unchanged.

    Args:
        d: The value to clean, typically a dict or list.

    Returns:
        The value with empty entries removed at every nesting level.
    """
    if not isinstance(d, (dict, list)):
        return d
    if isinstance(d, list):
        return [v for v in (clean_dict(v) for v in d) if _keep_clean_value(v)]
    return OrderedDict(
        [
            (k, v)
            for k, v in ((k, clean_dict(v)) for k, v in list(d.items()))
            if _keep_clean_value(v)
        ]
    )


def get_type(_type: GraphQLType) -> GraphQLType:
    """Return the base type from GraphQL list/non-null wrappers.

    Args:
        _type: The GraphQL type, possibly wrapped.

    Returns:
        The unwrapped underlying GraphQL type.
    """
    if isinstance(_type, (GraphQLList, GraphQLNonNull)):
        return get_type(_type.of_type)
    return _type


def get_fields(info: GraphQLResolveInfo) -> Iterator[str]:
    """Extract the requested field names from the GraphQL query info.

    Args:
        info: The GraphQL resolve info for the current field.

    Yields:
        The name of each selected field, expanding fragment spreads.
    """
    fragments = info.fragments
    field_nodes = info.field_nodes[0].selection_set.selections

    for field_ast in field_nodes:
        field_name = field_ast.name.value
        if isinstance(field_ast, FragmentSpreadNode):
            for field in fragments[field_name].selection_set.selections:
                yield field.name.value
            continue

        yield field_name


def is_required(field: Field) -> bool:
    """Check whether a Django field is required.

    Args:
        field: The Django field to inspect.

    Returns:
        True if the field is required, False otherwise.
    """
    try:
        blank = getattr(field, "blank", getattr(field, "field", None))
        default = getattr(field, "default", getattr(field, "field", None))

        if blank is None:
            blank = True
        elif not isinstance(blank, bool):
            blank = getattr(blank, "blank", True)

        if default is None:
            default = NOT_PROVIDED
        elif default != NOT_PROVIDED:
            default = getattr(default, "default", default)

    except AttributeError:
        return False

    return not blank and default == NOT_PROVIDED


def _get_queryset(klass: Any) -> QuerySet:
    """Return a fresh QuerySet from a Model, Manager, or QuerySet.

    An already-built queryset is CLONED (".all()") instead of returned verbatim.
    A "Meta.queryset" is evaluated once at class-definition time and bound as
    the resolver base for the whole process; handing that exact instance back
    let the first request fill its "_result_cache" and every later request
    replay it, so rows created afterwards stayed invisible until a restart.
    The clone is the single choke point that keeps every binding site fresh.

    Args:
        klass: A Django model, manager, or queryset.

    Returns:
        A queryset derived from "klass", never the caller's own instance.

    Raises:
        ValueError: If "klass" is not a valid type.
    """
    if isinstance(klass, QuerySet):
        return klass.all()
    elif isinstance(klass, Manager):
        manager = klass
    elif isinstance(klass, ModelBase):
        manager = klass._default_manager
    else:
        if isinstance(klass, type):
            klass__name = klass.__name__
        else:
            klass__name = klass.__class__.__name__
        raise ValueError(
            "Object is of type '{}', but must be a Django Model, "
            "Manager, or QuerySet".format(klass__name)
        )
    return manager.all()


def _get_custom_resolver(info: GraphQLResolveInfo) -> Any | None:
    """Get the custom user-defined resolver for the query, if any.

    This resolver must return a QuerySet instance to be successfully resolved.

    Args:
        info: The GraphQL resolve info for the current field.

    Returns:
        The custom resolver callable, or None if none is defined.
    """
    from django_graphex.core.compat import _gdx_graphene_type

    parent = info.parent_type
    # The source class is recovered from
    # ``parent.extensions['gdx']._meta.graphene_type`` (the DjangoObjectType /
    # root ObjectType carried at native compile time). ``_gdx_graphene_type``
    # returns None when none is present, so a root with no custom resolver
    # resolves uniformly.
    parent_graphene_type = _gdx_graphene_type(parent)
    if parent_graphene_type is None:
        return None
    custom_resolver_name = f"resolve_{to_snake_case(info.field_name)}"
    if hasattr(parent_graphene_type, custom_resolver_name):
        return getattr(parent_graphene_type, custom_resolver_name)
    return None


def _get_field_optimize_hook(gql_type: Any, graphql_field_name: str) -> Any | None:
    """Resolve the optimize_<snake_field> hook on the PARENT source class, or None.

    The hook is looked up on gql_type.graphene_type — the level-local parent
    type resolved inside _walk_filtered_prefetches.  Do NOT use
    info.parent_type; the walker is multi-level and gql_type tracks the
    correct parent type at each level.

    Args:
        gql_type: The GraphQL object type at the current walker position.
        graphql_field_name: The raw GraphQL field name (camelCase or snake_case)
            used to derive optimize_<snake_field>.

    Returns:
        The callable (staticmethod / classmethod / function) or None when not
        declared.
    """
    if gql_type is None:
        return None
    # The source class is carried on ``extensions['gdx']._meta.graphene_type``.
    # Reading the raw attribute returns None for nested types (they have no
    # direct ``graphene_type``) so ``_gdx_graphene_type`` is required — otherwise
    # every nested ``optimize_<field>`` hook is silently inert.
    from django_graphex.core.compat import _gdx_graphene_type

    parent = _gdx_graphene_type(gql_type)
    if parent is None:
        return None
    hook_name = f"optimize_{to_snake_case(graphql_field_name)}"
    return getattr(parent, hook_name, None)


def _apply_field_hook(
    qs: QuerySet,
    hook: Any | None,
    info: Any,
    *,
    filter_value: Any,
    is_window: bool,
) -> QuerySet:
    """Apply an optimize_<field> hook as a post-processor on a child QuerySet.

    qs MUST already be a QuerySet (callers wrap bare strings first).
    Returns a QuerySet — either the hook's result or the original qs on
    guard failures.

    Behaviour:
    - If hook is None: no-op, returns qs unchanged.
    - If hook returns a QuerySet: returns it.
    - If hook returns a non-QuerySet: emits WARNING, returns original qs (AC10).
    - If hook raises: the exception ALWAYS propagates from this helper (AC9).
      SAFE_MODE is NOT handled here — it is a COARSE boundary owned by
      queryset_factory (see OPTIMIZER_SAFE_MODE try/except there).  When
      OPTIMIZER_SAFE_MODE=True the propagated exception is caught by that
      boundary, degrading the WHOLE resolve to the un-optimized base queryset.
      When OPTIMIZER_SAFE_MODE=False (default) the exception propagates to
      the caller.  Catching here would produce per-field SAFE_MODE isolation,
      which the Phase E spec explicitly forbids as a deliverable.

    Args:
        qs: The optimizer-built child queryset.
        hook: The resolved callable or None.
        info: The GraphQL resolve info (forwarded to the hook).
        filter_value: The filter input for this field, or None.
        is_window: True only on the window path; False on all plain paths.

    Returns:
        The (possibly hook-modified) queryset.
    """
    if hook is None:
        return qs
    _logger = logging.getLogger("django_graphex.utils")
    # NOTE: a raising hook is NOT caught here. The exception propagates to the
    # queryset_factory OPTIMIZER_SAFE_MODE boundary, which degrades the whole
    # resolve coarsely (AC9). A non-QuerySet RETURN is a separate guard (AC10)
    # that always degrades to the unmodified qs regardless of SAFE_MODE.
    result = hook(qs, info, filter_value=filter_value, is_window=is_window)
    if not isinstance(result, QuerySet):
        _logger.warning(
            "optimize hook returned a non-QuerySet value (%r); "
            "ignoring hook result and using unmodified queryset.",
            type(result).__name__,
        )
        return qs
    return result


def _apply_plain_hook(
    model: Any,
    item: Any,
    hook_map: dict,
    info: Any,
) -> Any:
    """Apply an unfiltered-plain hook from *hook_map* to *item* (str or Prefetch).

    Used for SITE-A (top-level unfiltered prefetches) and SITE-B (re-rooted
    children in _merge_filtered_prefetches).

    If the item has no entry in *hook_map* the item is returned unchanged.
    If the item is a bare string, it is wrapped into a Prefetch with the
    model's default manager queryset before the hook is applied (ADR-E4).

    Args:
        model: The Django model class (used for _default_manager.all() when
            wrapping a bare-string item).
        item: A bare ORM lookup string or an existing Prefetch object.
        hook_map: A {orm_lookup -> (graphene_type, hook_callable)} map.
        info: The GraphQL resolve info forwarded to the hook.

    Returns:
        The (possibly hook-modified) item — always a Prefetch when a hook
        fires, otherwise the original item unchanged.
    """
    lookup = item if isinstance(item, str) else item.prefetch_through
    entry = hook_map.get(lookup)
    if entry is None:
        return item
    _graphene_type, hook = entry
    # Wrap bare string into a Prefetch so the hook always receives a QuerySet.
    if isinstance(item, str):
        # Resolve the child model via the lookup path. ``_leaf_model`` indexes
        # relations by ORM ACCESSOR ("<model>_set" for a reverse FK with no
        # ``related_name``), which ``_meta.get_field`` does not know about.
        # An unresolvable segment leaves the lookup untouched — substituting
        # the OWNER model here built a Prefetch whose queryset had the wrong
        # model and blew up at query time.
        try:
            child_model = _leaf_model(model, lookup)
        except Exception:  # noqa: BLE001 — unresolvable segment: skip the hook
            return item
        pf = Prefetch(lookup, queryset=child_model._default_manager.all())
    else:
        pf = item
    hooked_qs = _apply_field_hook(
        pf.queryset, hook, info, filter_value=None, is_window=False
    )
    return Prefetch(pf.prefetch_through, queryset=hooked_qs)


def get_Object_or_None(klass: Any, *args: Any, **kwargs: Any) -> Model | None:
    """Use get() to return an object, or None if it does not exist.

    The "klass" may be a Model, Manager, or QuerySet object. All other passed
    arguments and keyword arguments are used in the get() query. Like with
    get(), a MultipleObjectsReturned error is raised if more than one object
    is found.

    A lookup value the field cannot even parse is reported as "does not
    exist" rather than propagating: Django raises "ValueError" for an
    unparseable integer pk and "ValidationError" for a malformed UUID one, and
    both escaped every caller as a raw Django message instead of the mutation
    error envelope. A value no row can hold matches no row, so the answer is
    the same as for a pk that is merely absent.

    Args:
        klass: A Django model, manager, or queryset.
        *args: When given, the first value selects the database alias.
        **kwargs: The lookup arguments for the get() query.

    Returns:
        The matched object, or None if it does not exist or the lookup value
        cannot be coerced to the field's type.
    """
    queryset = _get_queryset(klass)
    try:
        if args:
            return queryset.using(args[0]).get(**kwargs)
        else:
            return queryset.get(*args, **kwargs)
    except (queryset.model.DoesNotExist, ValueError, TypeError, ValidationError):
        return None


def present_values(
    queryset: QuerySet, model_field: Any, values: Sequence[Any]
) -> set[Any]:
    """Find which requested key values exist in a queryset, in few queries.

    A value the field cannot parse matches no row, like an absent key. The
    lookups are sent in chunks below the database's bound-parameter limit (one
    query per chunk), so a very long id list never fails with "too many SQL
    variables". If a batched lookup is rejected (for example an integer beyond
    the database range), its values are checked one at a time so only that
    value is reported missing. A key the database returns in another letter case
    (a case-insensitive collation) still matches the requested value.

    Args:
        queryset: Rows to look in.
        model_field: Model field holding the key.
        values: Requested key values, as supplied by the client.

    Returns:
        The subset of the requested values that a row holds.
    """
    by_coerced: dict[Any, list[Any]] = {}
    for value in values:
        try:
            by_coerced.setdefault(model_field.to_python(value), []).append(value)
        except (ValueError, TypeError, ValidationError):
            continue
    by_folded: dict[str, list[Any]] = {}
    for key, originals in by_coerced.items():
        if isinstance(key, str):
            by_folded.setdefault(key.casefold(), []).extend(originals)
    name = model_field.name
    limit = connections[queryset.db].features.max_query_params
    size = max((limit or _DEFAULT_IN_PARAMS) - _RESERVED_PARAMS, 1)
    keys = list(by_coerced)
    found: set[Any] = set()
    for start in range(0, len(keys), size):
        chunk = keys[start : start + size]
        try:
            found.update(
                queryset.filter(**{f"{name}__in": chunk}).values_list(name, flat=True)
            )
        except (ValueError, TypeError, ValidationError, OverflowError):
            for coerced in chunk:
                try:
                    if queryset.filter(**{name: coerced}).exists():
                        found.add(coerced)
                except (ValueError, TypeError, ValidationError, OverflowError):
                    continue
    present: set[Any] = set()
    for key in found:
        originals = by_coerced.get(key)
        if originals is None and isinstance(key, str):
            originals = by_folded.get(key.casefold())
        present.update(originals or ())
    return present


def get_extra_filters(root: Model, model: type[Model]) -> dict[str, Any]:
    """Build the filter that scopes "model" rows to their parent "root".

    Exactly ONE relation may do the scoping. Every relation pointing back at
    the parent used to be collected into the same mapping, and a mapping is
    applied as a conjunction: a child with two foreign keys to the same parent
    (the ordinary "created_by" / "updated_by" audit pair, or a foreign key
    alongside a many-to-many) was then scoped to the rows matching BOTH, which
    is the empty set for any parent that is not on both sides of every row.
    Nested lists silently resolved to "[]" with no error.

    Which of several relations is meant cannot be guessed, so an ambiguous
    child is refused instead. Name the nested field after the relation
    accessor (or its "related_name") so the resolver reads that relation
    directly, or declare the accessor explicitly on the field.

    Args:
        root: The parent model instance to filter against.
        model: The Django model class being filtered.

    Returns:
        A mapping of the single relation field name to the "root" instance, or
        an empty mapping when "model" has no relation to the parent.

    Raises:
        ImproperlyConfigured: If "model" has more than one relation back to the
            parent model, so the scoping relation is ambiguous.
    """
    relations = [
        field
        for field in model._meta.get_fields()
        if field.is_relation and field.related_model == root._meta.model
    ]
    if not relations:
        return {}
    if len(relations) > 1:
        names = ", ".join(sorted(field.name for field in relations))
        raise ImproperlyConfigured(
            f"{model.__name__} has more than one relation back to "
            f"{root._meta.model.__name__} ({names}), so django-graphex cannot "
            "tell which one scopes this nested list. Name the field after the "
            "relation accessor (or its related_name) so it resolves through "
            "that relation, or pass the accessor explicitly."
        )

    return {relations[0].name: root}


def get_related_fields(model: type[Model]) -> dict[str, Any]:
    """Return the relation fields of a Django model.

    Args:
        model: The Django model class to inspect.

    Returns:
        A mapping of field name to field for each non-generic relation.
    """
    _gfk, _generic_rel, _ = _gfk_field_types()
    return {
        field.name: field
        for field in model._meta.get_fields()
        if field.is_relation and not isinstance(field, (_gfk, _generic_rel))
    }


def find_field(field: Any, fields_dict: dict[str, Any]) -> Any:
    """Find a field in a fields dictionary by its name or snake_case name.

    Args:
        field: The GraphQL field node whose name is looked up.
        fields_dict: The mapping of field names to fields.

    Returns:
        The matched field, or None if not found.
    """
    temp = fields_dict.get(
        field.name.value, fields_dict.get(to_snake_case(field.name.value), None)
    )

    return temp


def _inline_fragment_applies(
    inline_fragment_node: Any,
    *,
    current_type_name: str | None = None,
    current_model: type[Model] | None = None,
    current_graphene_type: Any = None,
) -> bool:
    """Decide whether to descend into an inline fragment's selection set.

    GAP-5 defensive guard (a subset of future Track-2 union/interface routing).
    The optimizer walkers used to descend through InlineFragmentNode
    TRANSPARENTLY, ignoring type_condition.  Because find_field matches
    by name only, a fragment targeting a DIFFERENT concrete type than the one
    being walked would mis-attribute its fields against the current model's
    relation map.  This helper closes that hole while staying behaviour
    preserving for every other case.

    Decision table:

    - type_condition is None -> True (bare inline fragment; descend).
    - condition name == current type's GraphQL name / source class __name__ /
      model __name__ -> True (same type; descend).
    - current source class declares an INTERFACE whose name matches the
      condition -> True (forward-compat, best-effort).
    - condition names a DIFFERENT concrete type AND a reliable GraphQL-type-name
      identity is available -> False (SKIP; the fix).
    - current type CANNOT be reliably determined at the call site -> True
      (preserve today's transparent-descent behaviour; never make it worse).

    Forward-compat scope (best-effort, interfaces ONLY): the "current type
    contains/implements the condition" branch recognises only Interface
    membership (via _meta.interfaces).  Union
    membership is NOT detected here — a Union member type carries no back-pointer
    to its unions (only the Union exposes _meta.types), so walking a concrete
    member and meeting ... on <Union> will SKIP, not descend. The dedicated
    GFK-union bucket collector handles valid union wrappers separately; this
    generic predicate does not infer union membership. Django multi-table-
    inheritance parent/child names are likewise not recognised, and no
    automatic GraphQL subtyping is inferred from Django inheritance.

    Reliability rule (critical): type_condition.name.value is a GraphQL TYPE
    name (e.g. AccountType), which normally does NOT equal the Django model
    class name (e.g. Account).  A model-name match can therefore only
    CONFIRM "same type" (descend); it can never be the SOLE basis for a SKIP,
    or every legitimate ... on <Model>Type fragment would be dropped.  We
    only skip when a GraphQL-type-name identity (current_type_name or the
    source class's _meta.name / __name__) is present and the condition
    does not match any accepted name.

    Args:
        inline_fragment_node: The InlineFragmentNode being considered.
        current_type_name: The GraphQL type name of the type being walked, if
            known (e.g. graphene_type._meta.name or the GraphQLObjectType
            name).
        current_model: The Django model being walked, if known (enables a
            best-effort POSITIVE match against the model class __name__).
        current_graphene_type: The source class being walked, if known
            (enables GraphQL-name + __name__ match plus best-effort
            interface lookup).

    Returns:
        True to descend into the inline fragment's selection set, False to skip.
    """
    type_condition = getattr(inline_fragment_node, "type_condition", None)
    if type_condition is None:
        # Bare inline fragment: always applies to the enclosing type.
        return True

    condition_name = getattr(getattr(type_condition, "name", None), "value", None)
    if not condition_name:
        # Malformed / unexpected node shape — preserve transparent descent.
        return True  # pragma: no cover

    # accepted_names: any name that identifies the current type.
    # have_gql_identity: True only when a GraphQL-type-name identity exists.  A
    # SKIP requires this — model name alone is not reliable enough to skip.
    accepted_names: set[str] = set()
    have_gql_identity = False

    if current_type_name:
        accepted_names.add(current_type_name)
        have_gql_identity = True

    graphene_type = current_graphene_type
    meta = getattr(graphene_type, "_meta", None) if graphene_type is not None else None
    if meta is not None:
        gql_name = getattr(meta, "name", None)
        if gql_name:
            accepted_names.add(gql_name)
            have_gql_identity = True
    if graphene_type is not None:
        gt_name = getattr(graphene_type, "__name__", None)
        if gt_name:
            accepted_names.add(gt_name)
            have_gql_identity = True
        # Forward-compat (best-effort, INTERFACES ONLY): if the source class
        # declares interfaces whose name matches the condition, the fragment
        # applies.  Union/abstract-parent membership is intentionally NOT handled
        # here (see the docstring "Forward-compat scope" note).
        for iface in getattr(meta, "interfaces", None) or ():
            iface_meta = getattr(iface, "_meta", None)
            iface_name = getattr(iface_meta, "name", None) or getattr(
                iface, "__name__", None
            )
            if iface_name:
                accepted_names.add(iface_name)

    model = current_model
    if model is None and meta is not None:
        model = getattr(meta, "model", None)
    if model is not None:
        model_name = getattr(model, "__name__", None)
        if model_name:
            accepted_names.add(model_name)

    if condition_name in accepted_names:
        # Same type (or interface/model match) -> descend.
        return True

    if not have_gql_identity:
        # No reliable GraphQL-type-name identity -> a non-match is inconclusive
        # (the GraphQL type name usually differs from the model name).
        # Preserve today's transparent-descent behaviour; never make it worse.
        return True

    # A reliable GraphQL-type-name identity exists and the condition matches no
    # accepted name -> the fragment targets a DIFFERENT concrete type. SKIP.
    return False


def _resolve_fragment_target(
    node: Any,
    union_gql: Any,
    schema: Any,
) -> tuple[type[Model], Any, Any] | None:
    """Resolve a ... on ConcreteType inline fragment to its Django model.

    The RESOLVE half of the two-stage Track-2 GFK-union routing (the FILTER half
    is _inline_fragment_applies).  Maps the fragment's type_condition
    GraphQL name (e.g. AccountType) to the member model via the ONLY reliable
    bridge: schema.get_type(name).graphene_type._meta.model.  The GraphQL
    type name (AccountType) is NOT the model name (Account), so a direct
    string comparison would be wrong — the schema lookup is mandatory.

    CORRECTNESS PRIORITY: returns None on ANY miss and NEVER falls back to a
    parent/owner model.  A wrong model -> wrong .only() columns -> a Django
    FieldError at queryset evaluation under OPTIMIZE_ONLY_FIELDS (a
    DATA-SHAPE bug, not a missed optimisation).  The caller skips a None
    bucket (it degrades to full-load) rather than mis-attribute.

    Interfaces by design: if the condition names a DjangoInterfaceType,
    schema.get_type yields a GraphQLInterfaceType whose
    graphene_type._meta.model is None -> this resolver returns None.
    Interfaces are NEVER routed through GenericPrefetch in the MVP (ADR-7); the
    resolver is purpose-built for union members only.

    Args:
        node: The InlineFragmentNode carrying the type_condition.
        union_gql: The union GraphQLUnionType the fragment lives under
            (accepted for symmetry / future validation; not dereferenced here).
        schema: The GraphQLSchema (from info.schema) used to look up the
            condition's type.  None -> None (degrade, never crash).

    Returns:
        (member_model, member_gql, member_graphene_type) when the fragment
        resolves cleanly to a single Django model, else None.
    """
    type_condition = getattr(node, "type_condition", None)
    name = getattr(getattr(type_condition, "name", None), "value", None)
    if not name or schema is None:
        return None

    gql = schema.get_type(name)
    # The source class is recovered from
    # ``gql.extensions['gdx']._meta.graphene_type`` (set on every nested
    # DjangoObjectType at native compile time). ``_gdx_graphene_type`` returns it
    # so the member model resolves — without this the GFK-union bucket would
    # silently degrade to full-load (N+1).
    from django_graphex.core.compat import _gdx_graphene_type

    graphene_type = _gdx_graphene_type(gql) if gql is not None else None
    model = getattr(getattr(graphene_type, "_meta", None), "model", None)
    if gql is None or graphene_type is None or model is None:
        # Unknown type, source class without a model, or an interface.
        return None

    # CONSISTENCY BY CONSTRUCTION: the three returned values all derive from the
    # single ``gql`` object resolved above — ``graphene_type`` is ``gql``'s own
    # source class and ``model`` is that source class's own ``_meta.model``.
    # Divergence between them is therefore structurally impossible, so no runtime
    # cross-check is needed here.  The caller (``_collect_gfk_union_buckets``) is
    # what restricts routing to genuine union members, via ``_inline_fragment_applies``.
    return (model, gql, graphene_type)


def _gql_source_class(gql_type: Any) -> Any:
    """Return the source class a compiled GraphQLObjectType was built from.

    A natively compiled type NEVER carries a plain graphene_type attribute:
    the source class lives under extensions['gdx']._meta.graphene_type,
    which is what _gdx_graphene_type reads.  Reading the attribute directly
    silently yields None, and every consumer that needs _meta.interfaces
    (the inline-fragment guard) is then inert.

    Args:
        gql_type: The GraphQLObjectType to resolve, or None.

    Returns:
        The source class, or None when it cannot be resolved.
    """
    if gql_type is None:
        return None
    from django_graphex.core.compat import _gdx_graphene_type  # noqa: PLC0415

    return _gdx_graphene_type(gql_type)


def _inner_object_type(gql_type: Any, field_name: str) -> Any:
    """Resolve the object type wrapped by field_name on gql_type.

    Used for transparent wrapper descent: a DjangoListObjectType container
    exposes the row type under results, and selections written inside that
    field belong to the ROW type, not to the container.

    Args:
        gql_type: The GraphQLObjectType owning the field, or None.
        field_name: The GraphQL field name to look through.

    Returns:
        The wrapped GraphQLObjectType, or None when it cannot be resolved.
    """
    if gql_type is None:
        return None
    field_def = getattr(gql_type, "fields", {}).get(field_name)
    if field_def is None:
        return None
    inner = get_named_type(field_def.type)
    return inner if isinstance(inner, GraphQLObjectType) else None


# GraphQL/relay plumbing leaf names that never map to a model column and must not
# mark a model as "computed" when deciding `.only()` narrowing.
_PLUMBING_FIELDS = frozenset(
    {
        "__typename",
        "totalcount",
        "count",
        "pageinfo",
        "page_info",
        "cursor",
        "startcursor",
        "endcursor",
        "hasnextpage",
        "haspreviouspage",
        "edges",
        "node",
    }
)


def _relation_optimization(field: Any) -> tuple[str, str] | None:
    """Classify a Django relation field for queryset optimization.

    The "orm_name" is the path component to feed "select_related" /
    "prefetch_related" (the reverse accessor for reverse relations).

    Args:
        field: The Django field to classify.

    Returns:
        A "(select, orm_name)" pair for forward FK or one-to-one, a
        "(prefetch, orm_name)" pair for many-to-many or reverse FK, or None
        for non-relations and generic relations.
    """
    _gfk, _generic_rel, _ = _gfk_field_types()
    if isinstance(field, _gfk):
        return ("prefetch", field.name)
    if isinstance(field, _generic_rel):
        return None
    if not getattr(field, "is_relation", False):
        return None

    is_reverse = getattr(field, "auto_created", False) and not getattr(
        field, "concrete", False
    )
    if is_reverse:
        get_accessor = getattr(field, "get_accessor_name", None)
        orm_name = get_accessor() if callable(get_accessor) else field.name
    else:
        orm_name = field.name

    if field.many_to_many or field.one_to_many:
        return ("prefetch", orm_name)
    if field.many_to_one or field.one_to_one:
        return ("select", orm_name)
    return None  # pragma: no cover


def _relation_field_map(
    model: type[Model],
    _cache: dict[tuple[int, str], Any] | None = None,
) -> dict[str, Any]:
    """Map relation names (with snake and accessor aliases) to their fields.

    Args:
        model: The Django model class to inspect.
        _cache: Optional request-scoped memoization dict shared across all
            walker calls within a single _apply_optimizations invocation.
            When provided, repeated calls for the same model return the cached
            result without re-calling _meta.get_fields().  None disables
            caching (backwards-compatible default).

    Returns:
        A mapping of every GraphQL-facing relation name and alias to its
        field.
    """
    if _cache is not None:
        key = (id(model), "rel")
        cached = _cache.get(key)
        if cached is not None:
            return cached

    result = {}
    for field in model._meta.get_fields():
        if _relation_optimization(field) is None:
            continue
        names = {field.name, to_snake_case(field.name)}
        get_accessor = getattr(field, "get_accessor_name", None)
        if callable(get_accessor):
            try:
                names.add(get_accessor())
            except Exception:  # nosec B110 - accessor may be unavailable ; pragma: no cover
                pass
        for name in names:
            result.setdefault(name, field)

    if _cache is not None:
        _cache[(id(model), "rel")] = result
    return result


def _concrete_field_map(
    model: type[Model],
    _cache: dict[tuple[int, str], Any] | None = None,
) -> dict[str, str]:
    """Map concrete non-relation field names and snake aliases to attnames.

    Args:
        model: The Django model class to inspect.
        _cache: Optional request-scoped memoization dict shared across all
            walker calls within a single _apply_optimizations invocation.
            When provided, repeated calls for the same model return the cached
            result without re-calling _meta.get_fields().  None disables
            caching (backwards-compatible default).

    Returns:
        A mapping of each concrete field name and snake alias to its attname.
    """
    if _cache is not None:
        key = (id(model), "con")
        cached = _cache.get(key)
        if cached is not None:
            return cached

    result = {}
    for field in model._meta.get_fields():
        if getattr(field, "is_relation", False):
            continue
        if not getattr(field, "concrete", False):
            continue  # pragma: no cover
        result.setdefault(field.name, field.attname)
        result.setdefault(to_snake_case(field.name), field.attname)

    if _cache is not None:
        _cache[(id(model), "con")] = result
    return result


#: Optimizer work state, one entry per operation execution. Unlike the directive
#: output budget this one is NOT shared across the items of a batch: each item is
#: a separate operation with its own selection to plan.
_EXECUTION_WORK = ExecutionStates()

#: Key of the shared work state inside a root field's field-map cache.
_WORK_KEY = (0, "work")


def _request_work(info: GraphQLResolveInfo) -> dict[str, Any]:
    """Return the optimizer work state shared by one whole execution.

    The state lives in a module table keyed by the graphql-core executor of the
    execution, so it lasts exactly as long as the execution and does not depend
    on what kind of context the application passes (a dict, None or a mock all
    work). The events of a subscription share their stream's executor, so the
    entry also tracks the current event's root response path (never the root
    value) and restarts per event. An
    info without an executor uses a bounded table keyed by the identity of the
    variable values and root value.

    Args:
        info: Resolve information of any root field of the execution.

    Returns:
        State with the per-walker expansion counters under "used" and the
        "exhausted" flag set once any walker ran out of budget.
    """
    with _EXECUTION_WORK.lock:
        return _EXECUTION_WORK.get(info, lambda: {"used": {}, "exhausted": False})  # type: ignore[no-any-return]


def _within_work_budget(
    cache: dict[tuple[int, str], Any] | None, walker: str, model: type[Model] | None
) -> bool:
    """Charge one selection-context expansion against the optimizer budget.

    Memoizing a walker by selection context cannot help when a fragment is
    reached through DISTINCT relation paths: every path is another ORM lookup,
    so the lookups the document describes are exponential in its size. Each
    walker therefore counts its expansions in the request-wide work state and
    stops planning once "OPTIMIZER_WORK_BUDGET" is spent. The first walker to
    run dry flags the state as exhausted; the caller then discards the whole
    plan of that root field, because walkers that stopped at different points
    would otherwise leave an inconsistent partial plan.

    Args:
        cache: Field-map cache created per root field, carrying the shared
            work state. None (a walker called outside the optimizer) means
            unbounded.
        walker: Name of the walker being charged; each has its own counter.
        model: Model at the expansion, used only for the debug message.

    Returns:
        Whether the walker may expand this context.
    """
    limit = graphql_api_settings.OPTIMIZER_WORK_BUDGET
    if cache is None or limit is None:
        return True
    state = cache.setdefault(_WORK_KEY, {"used": {}, "exhausted": False})
    used = state["used"].get(walker, 0) + 1
    state["used"][walker] = used
    if used == limit + 1:
        state["exhausted"] = True
        logging.getLogger("django_graphex.utils").debug(
            "OPTIMIZER_WORK_BUDGET (%d) exhausted in %s at %s; the root field "
            "is resolved without the optimizer plan.",
            limit,
            walker,
            model.__name__ if model is not None else "?",
        )
    return used <= limit


def recursive_params(
    selection_set: SelectionSetNode,
    fragments: dict[str, Any],
    available_related_fields: dict[str, Any],
    select_related: list[str],
    prefetch_related: list[str],
    _prefix: str = "",
    current_type_name: str | None = None,
    current_model: type[Model] | None = None,
    variable_values: dict[str, Any] | None = None,
    _fmap_cache: dict[tuple[int, str], Any] | None = None,
    _seen: set[tuple[int, str, str | None, type[Model] | None]] | None = None,
) -> tuple[list[str], list[str]]:
    """Walk a GraphQL selection set building nested select/prefetch paths.

    The "available_related_fields" argument is the relation map of the current
    model (name to field). Forward FK or one-to-one relations become dotted
    "select_related" paths; many-to-many or reverse relations become
    "prefetch_related" paths. The walk descends into related models (building
    "a__b" paths) and is transparent to wrapper fields (such as "results"),
    fragments and inline fragments.

    Args:
        selection_set: The GraphQL selection set to walk.
        fragments: The fragment definitions keyed by name.
        available_related_fields: The relation map of the current model.
        select_related: The accumulated select_related paths, mutated in place.
        prefetch_related: The accumulated prefetch_related paths, mutated in
            place.
        _prefix: The dotted ORM path prefix for the current model.
        current_type_name: GraphQL type name of the type being walked, if known
            (GAP-5 inline-fragment guard). "None" preserves transparent
            descent.
        current_model: Django model being walked, if known (GAP-5 best-effort
            inline-fragment guard by model class name).
        variable_values: Bound GraphQL variable values ("info.variable_values"
            at execution time, an empty dict or None during validation/static
            analysis). Used to evaluate the @skip and @include directives.
            When None an empty dict is used (conservative: never skip).
        _fmap_cache: Optional request-scoped memoization dict created by
            "_apply_optimizations" and threaded through all walker calls so
            each (model, map-kind) pair is computed at most once per optimizer
            run. None disables caching (backwards-compatible default).
        _seen: Selection contexts already expanded in this traversal.

    Returns:
        The mutated "(select_related, prefetch_related)" pair.
    """
    if _seen is None:
        _seen = set()
    context = (id(selection_set), _prefix, current_type_name, current_model)
    if context in _seen:
        return select_related, prefetch_related
    if not _within_work_budget(_fmap_cache, "recursive_params", current_model):
        return select_related, prefetch_related
    _seen.add(context)
    _vars: dict[str, Any] = variable_values or {}
    for field in selection_set.selections:
        # Honor @skip / @include — skip the entire subtree when the directive
        # resolves to "not selected".  Unresolvable variable conditions default
        # to "include" (conservative, never over-optimise by dropping a fetch).
        if is_selection_skipped(field, _vars):
            continue

        if isinstance(field, FragmentSpreadNode):
            fragment = fragments.get(field.name.value) if fragments else None
            if fragment is not None:
                recursive_params(
                    fragment.selection_set,
                    fragments,
                    available_related_fields,
                    select_related,
                    prefetch_related,
                    _prefix,
                    current_type_name=current_type_name,
                    current_model=current_model,
                    variable_values=variable_values,
                    _fmap_cache=_fmap_cache,
                    _seen=_seen,
                )
            continue

        if isinstance(field, InlineFragmentNode):
            # GAP-5 guard: skip inline fragments targeting a different concrete
            # type than the one being walked.  Unknown current type -> descend.
            if not _inline_fragment_applies(
                field,
                current_type_name=current_type_name,
                current_model=current_model,
            ):
                continue
            recursive_params(
                field.selection_set,
                fragments,
                available_related_fields,
                select_related,
                prefetch_related,
                _prefix,
                current_type_name=current_type_name,
                current_model=current_model,
                variable_values=variable_values,
                _fmap_cache=_fmap_cache,
                _seen=_seen,
            )
            continue

        name = field.name.value
        related_field = available_related_fields.get(
            name, available_related_fields.get(to_snake_case(name), None)
        )
        sub_selection = getattr(field, "selection_set", None)

        if related_field is not None:
            optimization = _relation_optimization(related_field)
            if optimization is None:
                continue  # pragma: no cover
            kind, orm_name = optimization
            path = _prefix + orm_name
            target = select_related if kind == "select" else prefetch_related
            if path not in target:
                target.append(path)
            if sub_selection is not None and not isinstance(
                related_field, _generic_foreign_key_type()
            ):
                related_model = get_related_model(related_field)
                recursive_params(
                    sub_selection,
                    fragments,
                    _relation_field_map(related_model, _fmap_cache),
                    select_related,
                    prefetch_related,
                    path + LOOKUP_SEP,
                    # Descending into a related model: reset the type identity.
                    # The GraphQL type name is not available at this walker, so
                    # carry the child model for best-effort model-name matching.
                    current_type_name=None,
                    current_model=related_model,
                    variable_values=variable_values,
                    _fmap_cache=_fmap_cache,
                    _seen=_seen,
                )
        elif sub_selection is not None:
            # Wrapper field (e.g. `results`) or unknown object: stay on the same
            # model and prefix so nested relations are still discovered.
            recursive_params(
                sub_selection,
                fragments,
                available_related_fields,
                select_related,
                prefetch_related,
                _prefix,
                current_type_name=current_type_name,
                current_model=current_model,
                variable_values=variable_values,
                _fmap_cache=_fmap_cache,
                _seen=_seen,
            )

    return select_related, prefetch_related


def _collect_only_fields(
    model: type[Model],
    selection_set: SelectionSetNode,
    fragments: dict[str, Any],
    _prefix: str = "",
    _only: set[str] | None = None,
    annotated_names: set[str] | None = None,
    current_type_name: str | None = None,
    variable_values: dict[str, Any] | None = None,
    _fmap_cache: dict[tuple[int, str], Any] | None = None,
    current_gql_type: Any = None,
    _seen: set[tuple[int, type[Model], str, str | None, int]] | None = None,
) -> list[str]:
    """Collect a safe ".only()" field set across the select_related span.

    Always keeps the pk (per model in the span), forward FK attnames and
    "Meta.ordering" columns. A model that selects a computed or unknown leaf
    is loaded in full (not narrowed) so properties keep working. Prefetched
    branches are not narrowed.

    INVARIANT: this walker and "_collect_only_fields_is_full_load" MUST make
    identical @skip / @include decisions — change them together. Both accept
    the same "variable_values" parameter and thread it through every recursive
    call (fragment spread, inline fragment, wrapper field) so a directive
    bound to the same variables is honored identically by both walkers.

    Args:
        model: The Django model class at the current span position.
        selection_set: The GraphQL selection set to walk.
        fragments: The fragment definitions keyed by name.
        _prefix: The dotted ORM path prefix for the current model.
        _only: The accumulating set of dotted only paths.
        annotated_names: snake_case field names of AnnotatedFields on the model's
            GraphQL output type.  These leaves must NOT be added to .only()
            and must NOT trigger model_full=True.
        current_type_name: GraphQL type name of the type being walked, if known
            (GAP-5 inline-fragment guard).  None falls back to model-name
            matching and otherwise preserves transparent descent.
        variable_values: The currently bound GraphQL variables, used to resolve
            @skip / @include on each selection. None falls back to
            the conservative "never skip" policy (same as passing {}).
        _fmap_cache: Optional request-scoped memoization dict (see
            _relation_field_map).
        current_gql_type: The GraphQLObjectType being walked, if known.
            Two things depend on it that a bare type NAME cannot supply: the
            source class (_meta.interfaces, without which the guard cannot
            recognise an ... on <Interface> condition) and the wrapper
            descent (a DjangoListObjectType container's results field
            re-points the identity at the inner ROW type).  Passing the
            container alone made every fragment inside results be judged
            against the container, so its columns were dropped from the
            .only() projection and reloaded one query per row.
        _seen: Selection contexts already expanded in this projection.

    Returns:
        A sorted list of dotted "only" paths.
    """
    if _only is None:
        _only = set()
    if _seen is None:
        _seen = set()
    context = (
        id(selection_set),
        model,
        _prefix,
        current_type_name,
        id(current_gql_type),
    )
    if context in _seen:
        return sorted(_only)
    if not _within_work_budget(_fmap_cache, "only_fields", model):
        return sorted(_only)
    _seen.add(context)

    current_graphene_type = _gql_source_class(current_gql_type)
    rel_map = _relation_field_map(model, _fmap_cache)
    concrete_map = _concrete_field_map(model, _fmap_cache)
    concrete_attnames = {field.attname for field in model._meta.concrete_fields}

    # Always-on columns for this model so select_related joins/ordering survive.
    _only.add(_prefix + model._meta.pk.attname)
    for term in model._meta.ordering or []:
        if not isinstance(term, str):
            continue
        column = term.lstrip("-+").split(LOOKUP_SEP)[0]
        if column in concrete_attnames:
            _only.add(_prefix + column)

    _vars: dict[str, Any] = variable_values or {}
    model_full = False
    pending = []
    for field in selection_set.selections:
        # Honor @skip / @include — exclude the field from the .only() projection
        # when the directive resolves to "not selected".
        # INVARIANT: this MUST match the same check in
        # _collect_only_fields_is_full_load — these two walkers MUST make
        # identical skip decisions; change them together.
        if is_selection_skipped(field, _vars):
            continue

        if isinstance(field, FragmentSpreadNode):
            fragment = fragments.get(field.name.value) if fragments else None
            if fragment is not None:
                _collect_only_fields(
                    model,
                    fragment.selection_set,
                    fragments,
                    _prefix,
                    _only,
                    annotated_names=annotated_names,
                    current_type_name=current_type_name,
                    variable_values=variable_values,
                    _fmap_cache=_fmap_cache,
                    current_gql_type=current_gql_type,
                    _seen=_seen,
                )
            continue
        if isinstance(field, InlineFragmentNode):
            # GAP-5 guard: skip foreign-typed inline fragments.
            if not _inline_fragment_applies(
                field,
                current_type_name=current_type_name,
                current_model=model,
                current_graphene_type=current_graphene_type,
            ):
                continue
            _collect_only_fields(
                model,
                field.selection_set,
                fragments,
                _prefix,
                _only,
                annotated_names=annotated_names,
                current_type_name=current_type_name,
                variable_values=variable_values,
                _fmap_cache=_fmap_cache,
                current_gql_type=current_gql_type,
                _seen=_seen,
            )
            continue

        name = field.name.value
        snake = to_snake_case(name)
        sub_selection = getattr(field, "selection_set", None)

        related_field = rel_map.get(name, rel_map.get(snake, None))
        if related_field is not None:
            optimization = _relation_optimization(related_field)
            if optimization is None:
                continue  # pragma: no cover
            kind, orm_name = optimization
            if isinstance(related_field, _generic_foreign_key_type()):
                # GFK needs the two concrete LOCAL columns on the parent row so
                # Django can run the prefetch_related second query without
                # re-loading: the content-type id and object id.  Resolve
                # attnames via model meta (ct_field stores the field NAME, e.g.
                # "content_type"; its attname is "content_type_id").
                _only.add(
                    _prefix + model._meta.get_field(related_field.ct_field).attname
                )
                _only.add(
                    _prefix + model._meta.get_field(related_field.fk_field).attname
                )
                continue
            if kind == "select":
                # Forward FK / O2O: keep the local join key on this model.
                if getattr(related_field, "concrete", False) and getattr(
                    related_field, "attname", None
                ):
                    _only.add(_prefix + related_field.attname)
                if sub_selection is not None:
                    _collect_only_fields(
                        get_related_model(related_field),
                        sub_selection,
                        fragments,
                        _prefix + orm_name + LOOKUP_SEP,
                        _only,
                        annotated_names=annotated_names,
                        # Descending into a related model: GraphQL type name is
                        # not resolved here; the child model carries the guard.
                        current_type_name=None,
                        variable_values=variable_values,
                        _fmap_cache=_fmap_cache,
                        current_gql_type=None,
                        _seen=_seen,
                    )
            # prefetch branches use separate querysets -> not narrowed here.
            # A reverse FK prefetch joins on the column the child FK targets
            # (the pk unless the FK has to_field); without it each parent row
            # would lazily load that column. A generic relation has no ".field".
            _target = getattr(
                getattr(related_field, "field", None), "target_field", None
            )
            if getattr(related_field, "one_to_many", False) and _target is not None:
                _only.add(_prefix + _target.attname)
            continue

        concrete_attname = concrete_map.get(name, concrete_map.get(snake, None))
        if concrete_attname is not None:
            pending.append(_prefix + concrete_attname)
            continue

        if name.lower() in _PLUMBING_FIELDS or snake in _PLUMBING_FIELDS:
            continue

        if sub_selection is not None:
            # Wrapper field (e.g. `results`, or a renamed results field).  The
            # identity moves to the wrapped ROW type when it can be resolved:
            # fragments inside ``results`` are written against the row type, not
            # against the list container.
            inner_gql = _inner_object_type(current_gql_type, name)
            _collect_only_fields(
                model,
                sub_selection,
                fragments,
                _prefix,
                _only,
                annotated_names=annotated_names,
                current_type_name=(
                    inner_gql.name if inner_gql is not None else current_type_name
                ),
                variable_values=variable_values,
                _fmap_cache=_fmap_cache,
                current_gql_type=inner_gql or current_gql_type,
                _seen=_seen,
            )
            continue

        # AnnotatedField leaf: not a concrete column, not full-load.
        if annotated_names and (name in annotated_names or snake in annotated_names):
            continue

        # Unknown leaf -> computed/property/custom-named field.
        model_full = True

    if model_full:
        for attname in concrete_attnames:
            _only.add(_prefix + attname)
    else:
        _only.update(pending)

    return sorted(_only)


def _collect_only_fields_is_full_load(
    model: type[Model],
    selection_set: Any,
    fragments: dict[str, Any],
    annotated_names: set[str] | None = None,
    current_type_name: str | None = None,
    variable_values: dict[str, Any] | None = None,
    _fmap_cache: dict[tuple[int, str], Any] | None = None,
    current_gql_type: Any = None,
    _seen: set[tuple[int, type[Model], str | None, int]] | None = None,
) -> bool:
    """Return True when _collect_only_fields would trigger the full-load path.

    Detects the case where the selection contains an unknown/computed leaf that
    sets model_full=True in _collect_only_fields.  Used by
    _compute_child_only to decide whether to skip .only() for a prefetch
    branch without needing to compare result sets.

    This is a private helper and MUST NOT be used outside this module.

    INVARIANT: this walker and _collect_only_fields MUST make identical
    @skip / @include decisions — change them together. Both accept the same
    variable_values parameter and thread it through every recursive call
    (fragment spread, inline fragment, wrapper field) so a directive bound to
    the same variables is honored identically by both walkers; otherwise they
    could disagree on whether an unknown leaf is even in scope.

    Args:
        model: The Django model class at the current span position.
        selection_set: The GraphQL selection set to walk.
        fragments: The fragment definitions keyed by name.
        annotated_names: snake_case field names of AnnotatedFields on the model's
            GraphQL output type.  These leaves do NOT trigger full-load.
        current_type_name: GraphQL type name of the type being walked, if known.
            Required for the GAP-5 inline-fragment guard to SKIP a foreign-typed
            fragment (model name alone can never trigger a SKIP).  Threaded so
            this full-load detector and _collect_only_fields agree on whether
            a foreign fragment is in scope; otherwise the two walkers disagree
            and a foreign fragment could silently veto .only() narrowing.
        variable_values: The currently bound GraphQL variables, used to resolve
            @skip / @include on each selection exactly like the sibling
            _collect_only_fields walker. None falls back to the
            conservative "never skip" policy (same as passing {}).
        _fmap_cache: Optional request-scoped memoization dict (see
            _relation_field_map).
        current_gql_type: The GraphQLObjectType being walked, if known.
            Supplies the source class (_meta.interfaces) and the wrapper
            descent to the inner ROW type, exactly as in
            _collect_only_fields; threaded for the same walkers-must-agree
            reason as current_type_name.
        _seen: Selection contexts already checked for a full-load leaf.

    Returns:
        True if any unknown leaf would trigger full-load for model.
    """
    if _seen is None:
        _seen = set()
    context = (id(selection_set), model, current_type_name, id(current_gql_type))
    if context in _seen:
        return False
    _seen.add(context)
    current_graphene_type = _gql_source_class(current_gql_type)
    rel_map = _relation_field_map(model, _fmap_cache)
    concrete_map = _concrete_field_map(model, _fmap_cache)
    _vars: dict[str, Any] = variable_values or {}

    for field in selection_set.selections:
        # Honor @skip / @include — mirrors _collect_only_fields exactly so the
        # two walkers never disagree on which selections are in scope.
        if is_selection_skipped(field, _vars):
            continue

        if isinstance(field, FragmentSpreadNode):
            fragment = fragments.get(field.name.value) if fragments else None
            if fragment is not None:
                if _collect_only_fields_is_full_load(
                    model,
                    fragment.selection_set,
                    fragments,
                    annotated_names=annotated_names,
                    current_type_name=current_type_name,
                    variable_values=variable_values,
                    _fmap_cache=_fmap_cache,
                    current_gql_type=current_gql_type,
                    _seen=_seen,
                ):
                    return True
            continue
        if isinstance(field, InlineFragmentNode):
            # GAP-5 guard: a foreign-typed inline fragment must not influence the
            # full-load decision for the current model.  The GraphQL type name is
            # REQUIRED for the guard to SKIP (model alone is inert), and it MUST
            # agree with ``_collect_only_fields`` so the full-load detector and
            # the column collector never disagree on foreign-fragment scope.
            if not _inline_fragment_applies(
                field,
                current_type_name=current_type_name,
                current_model=model,
                current_graphene_type=current_graphene_type,
            ):
                continue
            if _collect_only_fields_is_full_load(
                model,
                field.selection_set,
                fragments,
                annotated_names=annotated_names,
                current_type_name=current_type_name,
                variable_values=variable_values,
                _fmap_cache=_fmap_cache,
                current_gql_type=current_gql_type,
                _seen=_seen,
            ):
                return True
            continue

        name = field.name.value
        snake = to_snake_case(name)
        sub_selection = getattr(field, "selection_set", None)

        related_field = rel_map.get(name, rel_map.get(snake, None))
        if related_field is not None:
            continue  # relations don't trigger full-load

        if concrete_map.get(name, concrete_map.get(snake, None)) is not None:
            continue  # known concrete field

        if name.lower() in _PLUMBING_FIELDS or snake in _PLUMBING_FIELDS:
            continue

        if sub_selection is not None:
            # Wrapper field — recurse but it doesn't trigger full-load by itself.
            # The identity follows the wrapped ROW type, mirroring
            # ``_collect_only_fields`` so the two walkers never disagree.
            inner_gql = _inner_object_type(current_gql_type, name)
            if _collect_only_fields_is_full_load(
                model,
                sub_selection,
                fragments,
                annotated_names=annotated_names,
                current_type_name=(
                    inner_gql.name if inner_gql is not None else current_type_name
                ),
                variable_values=variable_values,
                _fmap_cache=_fmap_cache,
                current_gql_type=inner_gql or current_gql_type,
                _seen=_seen,
            ):
                return True
            continue

        # AnnotatedField leaf: not a concrete column, not full-load.
        if annotated_names and (name in annotated_names or snake in annotated_names):
            continue

        # Unknown leaf -> triggers model_full=True.
        return True

    return False


# --------------------------------------------------------------------------- #
# Phase B helpers — prefetch branch column narrowing                           #
# --------------------------------------------------------------------------- #


def _leaf_model(
    model: type[Model],
    lookup: str,
    fmap_cache: "dict[tuple[int, str], Any] | None" = None,
) -> type[Model]:
    """Walk a dotted ORM lookup through ALL relation kinds and return the leaf model.

    Unlike _collect_only_fields, which only traverses select_related segments,
    this helper traverses PREFETCH relations too (reverse FK, M2M, GenericRelation)
    so that a dotted top_plain lookup like posts__tags resolves to Tag.

    GFK-target fields are never passed here (they are skipped in
    _collect_prefetch_only_sets before any call to this function).

    Args:
        model: The root model class.
        lookup: A dotted ORM path, e.g. "posts" or "posts__tags".
        fmap_cache: Optional request-scoped memoization dict (see
            _relation_field_map).  Threading it prevents redundant
            _meta.get_fields() calls across the .only()-narrowing pass (#66).

    Returns:
        The Django model class at the end of the lookup chain.
    """
    current = model
    for segment in lookup.split(LOOKUP_SEP):
        rel_map = _relation_field_map(current, fmap_cache)
        field = rel_map.get(segment) or rel_map.get(to_snake_case(segment))
        current = get_related_model(field)
    return current


def _compute_child_only(
    child: type[Model],
    related_field: Any,
    sub_selection: Any,
    fragments: dict[str, Any],
    child_gql_type: Any = None,
    child_graphene_type: Any = None,
    fmap_cache: "dict[tuple[int, str], Any] | None" = None,
) -> PrefetchPlan | None:
    """Compute the .only() column plan for a single prefetch child queryset.

    Reuses _collect_only_fields as the single source of truth for requested
    and mandatory columns.  A full-load signal (unknown/computed leaf) is
    detected and returned as None — the caller leaves the lookup as a bare
    string (full load).

    Also self-collects any AnnotatedField annotations declared on the child's
    source class (phase-d).  When an annotation is present, the plan is returned
    even if OPTIMIZE_ONLY_FIELDS is off (annotate-only mode, empty only_cols).

    The returned PrefetchPlan.child_select list contains the forward-FK head
    paths that MUST accompany the .only() call to avoid re-introducing N+1
    (GAP-1).

    Args:
        child: The child model class.
        related_field: The Django relation field object (ManyToOneRel,
            ManyToManyField, GenericRelation, etc.).
        sub_selection: The GraphQL SelectionSetNode for the child sub-selection.
        fragments: Fragment definitions keyed by name.
        child_gql_type: The GraphQLObjectType for the child (optional).  When
            provided, enables AnnotatedField self-collection on the child.
        child_graphene_type: The source class for the child (optional).
        fmap_cache: Optional request-scoped memoization dict (see
            _relation_field_map).  Threading it prevents redundant
            _meta.get_fields() calls from the .only()-narrowing pass (#66).

    Returns:
        A PrefetchPlan with the column and select_related lists, or None
        to signal a full-load branch.
    """
    if sub_selection is None:
        return None

    # --- Phase-d: self-collect child AnnotatedField annotations ---------------
    child_annotations: dict = {}
    child_aliases: dict = {}
    child_ann_names: set = set()
    if (
        graphql_api_settings.OPTIMIZE_ANNOTATED_FIELDS
        and child_gql_type is not None
        and child_graphene_type is not None
        and getattr(child_graphene_type, "_meta", None) is not None
    ):
        # We need a minimal info-like object that supplies .fragments.
        # NOTE: cannot use `class Foo: fragments = fragments` because Python
        # class bodies do not inherit enclosing-scope names when the class
        # attribute has the same name as the outer variable.
        _frags = fragments or {}

        class _FakeInfo:
            pass

        _FakeInfo.fragments = _frags

        _walk_annotated_fields(
            child_gql_type,
            child_graphene_type,
            sub_selection,
            _FakeInfo(),
            child_annotations,
            child_aliases,
            child_ann_names,
            _fmap_cache=fmap_cache,
        )

    # --- OPTIMIZE_ONLY_FIELDS path --------------------------------------------
    optimize_only = graphql_api_settings.OPTIMIZE_ONLY_FIELDS

    if not optimize_only:
        # .only() narrowing is disabled.  Return a plan only if there are
        # annotations to inject (annotate-only mode, no column narrowing).
        if child_annotations or child_aliases:
            return PrefetchPlan(
                only_cols=[],
                child_select=[],
                child_annotations=child_annotations,
                child_aliases=child_aliases,
            )
        return None

    # Resolve the child's GraphQL type name ONCE so both the full-load detector
    # and the column collector share the SAME GAP-5 inline-fragment identity.
    # Threading it into the full-load detector (below) is what keeps the two
    # walkers in agreement: without it, a foreign ``... on Other`` fragment is
    # descended-into by the full-load detector (signalling full load) while
    # ``_collect_only_fields`` skips it — disagreement that can silently veto
    # legitimate ``.only()`` narrowing.
    child_type_name = None
    if child_graphene_type is not None:
        child_type_name = getattr(
            getattr(child_graphene_type, "_meta", None), "name", None
        ) or getattr(child_graphene_type, "__name__", None)

    # Full-load detection: if the sub-selection contains an unknown/computed
    # leaf (e.g. a @property), mirror the root model_full contract and return
    # None (caller leaves the lookup as a bare string -> full load; no FieldError).
    # AnnotatedField leaves are NOT unknown — pass child_ann_names so they are skipped.
    if _collect_only_fields_is_full_load(
        child,
        sub_selection,
        fragments,
        annotated_names=child_ann_names,
        current_type_name=child_type_name,
        _fmap_cache=fmap_cache,
        current_gql_type=child_gql_type,
    ):
        # Even on full-load, if we have annotations, return a plan without .only().
        # S3 GUARD: This annotate-only fallback (empty only_cols) masks a missing
        # child_ann_names forward: if child_ann_names were not threaded above, the
        # AnnotatedField leaf would be treated as an unknown computed leaf, triggering
        # is_full_load=True and landing here — annotations would still resolve
        # correctly, but .only() narrowing on a mixed concrete+annotated child would
        # be silently lost (body and other unselected columns would be fetched).
        # Any future refactor that removes child_ann_names threading (lines above)
        # must re-verify the S1 test (TestMixedConcreteAnnotatedChildOnlyNarrowing)
        # which specifically guards this path.
        if child_annotations or child_aliases:
            return PrefetchPlan(
                only_cols=[],
                child_select=[],
                child_annotations=child_annotations,
                child_aliases=child_aliases,
            )
        return None

    # Collect the raw only-set via the existing helper (handles ordering, pk,
    # fragment spreads, inline fragments).  Thread the child's GraphQL type name
    # (computed above) so the GAP-5 inline-fragment guard can skip foreign-typed
    # fragments — the SAME identity the full-load detector already used.
    raw_cols = _collect_only_fields(
        child,
        sub_selection,
        fragments,
        annotated_names=child_ann_names,
        current_type_name=child_type_name,
        _fmap_cache=fmap_cache,
        current_gql_type=child_gql_type,
    )

    # Split raw_cols into dotted FK heads (-> child_select) and flat attnames
    # (-> only_cols).  _collect_only_fields emits dotted paths like
    # ``category__id`` for select_related descents; those heads become
    # child_select entries so the forward FK is select_related on the child
    # queryset (GAP-1 fix).
    only_cols: list[str] = list(raw_cols)  # keep dotted paths for .only()
    child_select: list[str] = []
    for col in raw_cols:
        if LOOKUP_SEP in col:
            # Extract the head up to the last separator.  e.g. "a__b__col" -> "a__b".
            head = LOOKUP_SEP.join(col.split(LOOKUP_SEP)[:-1])
            if head not in child_select:
                child_select.append(head)

    # Always-keep structural columns (§4.1) — these may already be present from
    # _collect_only_fields, but we guarantee them unconditionally.
    pk_attname = child._meta.pk.attname
    if pk_attname not in only_cols:
        only_cols.append(pk_attname)

    concrete_attnames = {f.attname for f in child._meta.concrete_fields}
    for term in child._meta.ordering or []:
        if not isinstance(term, str):
            continue
        column = term.lstrip("-+").split(LOOKUP_SEP)[0]
        if column in concrete_attnames and column not in only_cols:
            only_cols.append(column)

    # Per-relation-kind dispatch (GAP-2): add structural join columns.
    _gfk_cls = _generic_foreign_key_type()
    if isinstance(related_field, _generic_relation_type()):
        # Discover the child GFK matching this GenericRelation's ct/fk fields.
        ct_field_name = related_field.content_type_field_name  # e.g. "content_type"
        fk_field_name = related_field.object_id_field_name  # e.g. "object_id"
        # Disambiguate among multiple GFKs on the child: pick the one whose
        # ct_field and fk_field match the GenericRelation's referenced fields.
        gfk = None
        for f in child._meta.get_fields():
            if isinstance(f, _gfk_cls):
                if f.ct_field == ct_field_name and f.fk_field == fk_field_name:
                    gfk = f
                    break
        if gfk is None:
            # Fallback: try to find any GFK (single-GFK case).
            for f in child._meta.get_fields():
                if isinstance(f, _gfk_cls):
                    gfk = f
                    break
        if gfk is None:
            # No GFK found -> full-load fallback.
            return None
        ct_attname = child._meta.get_field(gfk.ct_field).attname
        fk_attname = child._meta.get_field(gfk.fk_field).attname
        if ct_attname not in only_cols:
            only_cols.append(ct_attname)
        if fk_attname not in only_cols:
            only_cols.append(fk_attname)

    elif getattr(related_field, "many_to_many", False):
        # Forward ManyToManyField + reverse ManyToManyRel: Django handles the
        # through-table join; only pk + ordering are needed structurally.
        pass  # already added pk + ordering above

    elif getattr(related_field, "one_to_many", False):
        # Reverse FK (ManyToOneRel): add the FK-back attname on the child.
        fk_field = getattr(related_field, "field", None)
        if fk_field is None:
            return None
        fk_attname = fk_field.attname
        if fk_attname not in only_cols:
            only_cols.append(fk_attname)

    return PrefetchPlan(
        only_cols=only_cols,
        child_select=child_select,
        child_annotations=child_annotations,
        child_aliases=child_aliases,
    )


def _collect_gfk_union_buckets(
    gfk_field: Any,
    name: str,
    snake: str,
    sub_selection: Any,
    fragments: dict[str, Any],
    gql_type: Any,
    schema: Any,
) -> PrefetchPlan | None:
    """Build a per-member generic_buckets plan for a union-typed GFK field.

    Implements ADR-4c.  Returns a PrefetchPlan whose generic_buckets maps
    member_model -> per-member PrefetchPlan (each carrying its own narrowed
    .only() columns), or None to DEGRADE to today's full-load bare-string
    prefetch.  None is returned at every guard so that a non-union GFK, a
    missing schema, Django < 5.0, or any unresolved fragment never changes
    behaviour from the shipped full-load path.

    The version gate lives HERE (not at emission): on Django < 5.0 we return
    None so no bucket plan is built and GenericPrefetch is never imported.

    Args:
        gfk_field: The GenericForeignKey field object.
        name: The GraphQL field name as selected.
        snake: The snake_cased field name (for gql_type.fields lookup).
        sub_selection: The GraphQL SelectionSetNode for the GFK field.
        fragments: Fragment definitions keyed by name.
        gql_type: The GraphQLObjectType of the owner at this position.
        schema: The GraphQLSchema for fragment-target resolution.

    Returns:
        A PrefetchPlan with populated generic_buckets, or None.
    """
    # GUARD 1: without the owner GraphQL type we cannot find the field's union.
    if gql_type is None or sub_selection is None:
        return None

    # GUARD 2: the field must be typed as a GraphQL Union (the companion union).
    field_def = gql_type.fields.get(name) or gql_type.fields.get(snake)
    if field_def is None:
        return None
    sub_gql = get_named_type(field_def.type)
    if not isinstance(sub_gql, GraphQLUnionType):
        return None  # no companion union -> full-load unchanged

    # GUARD 3: no schema -> cannot resolve fragment targets -> degrade.
    if schema is None:
        return None

    # GenericPrefetch (and per-CT narrowing) requires Django 5.0+.
    # Floor is >=5.2, so this path is always reachable.
    buckets: dict[type[Model], PrefetchPlan] = {}
    # Visit each named fragment at most once, including cycles in a malformed
    # internal AST. A public GraphQL request is validated before reaching here.
    visited_names: set[str] = set()
    pending = list(reversed(sub_selection.selections))
    while pending:
        node = pending.pop()
        frag = node
        if isinstance(frag, FragmentSpreadNode):
            fragment_name = frag.name.value
            if fragment_name in visited_names:
                continue
            visited_names.add(fragment_name)
            frag = (fragments or {}).get(fragment_name)
            if frag is None:
                continue
        elif not isinstance(frag, InlineFragmentNode):
            continue
        # FILTER first (the shipped boolean guard), then RESOLVE.  At a union we
        # pass NO current identity, so the guard descends every typed fragment;
        # the RESOLVE step is what restricts each bucket to a real member model.
        # The FILTER stage is kept for symmetry / forward-compat with future
        # identity-aware routing, but with no identity passed the guard is
        # ALWAYS True here, so this skip is structurally unreachable at a union.
        if not _inline_fragment_applies(frag):
            continue  # pragma: no cover
        condition = getattr(getattr(frag, "type_condition", None), "name", None)
        condition_name = getattr(condition, "value", None)
        if condition_name is None or condition_name == sub_gql.name:
            # A bare fragment or a fragment on the union itself only groups
            # member selections. It has no model, so inspect its contents
            # rather than trying to create a queryset for the wrapper.
            selection_set = getattr(frag, "selection_set", None)
            if selection_set is not None:
                pending.extend(reversed(selection_set.selections))
            continue
        target = _resolve_fragment_target(frag, sub_gql, schema)
        if target is None:
            # Unresolvable / interface / foreign type -> SKIP this bucket.  It
            # stays full-load; never mis-attribute the parent's columns.
            continue
        member_model, member_gql, member_graphene = target
        if member_gql not in sub_gql.types:
            # Never attribute a foreign concrete type's fields to this union.
            continue
        member_plan = _compute_child_only(
            member_model,
            gfk_field,
            frag.selection_set,
            fragments,
            child_gql_type=member_gql,
            child_graphene_type=member_graphene,
        )
        if member_plan is None:
            # A full-load member (computed/unknown leaf) -> skip; full-load.
            continue
        if member_model in buckets:
            # Two fragments over the same member model (e.g. split selections):
            # merge their narrowed columns so neither loses a column.
            existing = buckets[member_model]
            for col in member_plan.only_cols:
                if col not in existing.only_cols:
                    existing.only_cols.append(col)
            for sel in member_plan.child_select:
                if sel not in existing.child_select:
                    existing.child_select.append(sel)
            existing.child_annotations.update(member_plan.child_annotations)
            existing.child_aliases.update(member_plan.child_aliases)
        else:
            buckets[member_model] = member_plan

    if not buckets:
        return None  # no resolvable member -> full-load (degrade)

    return PrefetchPlan(
        only_cols=[],
        child_select=[],
        generic_buckets=buckets,
        gfk_field=gfk_field,
    )


def _collect_prefetch_only_sets(
    model: type[Model],
    selection_set: Any,
    fragments: dict[str, Any],
    _prefix: str = "",
    _out: dict[str, PrefetchPlan] | None = None,
    gql_type: Any = None,
    promoted_lookups: "frozenset[str] | None" = None,
    schema: Any = None,
    fmap_cache: "dict[tuple[int, str], Any] | None" = None,
    _memo: dict[tuple[int, type[Model], str, int], dict[str, PrefetchPlan]]
    | None = None,
) -> dict[str, PrefetchPlan]:
    """Map each direct prefetch lookup to its child column plan.

    Walks the GraphQL selection set mirroring recursive_params structure
    (handles fragments, inline fragments, wrapper fields).  For each field:

    - GFK-target (isinstance(field, GenericForeignKey)) → skip (stays full-load
      bare string).  **This check runs BEFORE** any get_related_model call
      (GAP-3 ordering invariant).
    - kind == "select" → recurse with dotted prefix (discover nested prefetches
      under a select_related path).  If the path is in promoted_lookups (it was
      promoted from select to prefetch due to an AnnotatedField child), also build a
      PrefetchPlan for the path itself so the annotation is injected on the child qs.
    - kind == "prefetch" → call _compute_child_only; omit if None (full-load).

    Args:
        model: The Django model class at the current position.
        selection_set: The GraphQL SelectionSetNode to walk.
        fragments: Fragment definitions keyed by name.
        _prefix: Dotted ORM path prefix accumulated during descent.
        _out: The accumulating map mutated in place.
        gql_type: The GraphQLObjectType at the current position (optional).
            Enables child AnnotatedField collection when provided.
        promoted_lookups: Set of ORM lookup paths that were promoted from
            select_related to prefetch_related by the AnnotatedField promotion
            pass.  These paths need a PrefetchPlan even though their Django
            relation kind is "select".
        schema: The GraphQLSchema (from info.schema), threaded ONLY for
            the GFK-union routing branch so a ... on ConcreteType fragment
            can be resolved to its member model.  None (the default) keeps
            every non-GFK-union path byte-identical: the GFK branch degrades to
            today's full-load continue whenever schema is None.
        fmap_cache: Optional request-scoped memoization dict (see
            _relation_field_map).  Threading it prevents redundant
            _meta.get_fields() calls from the .only()-narrowing pass (#66).
        _memo: Per-traversal plan effects keyed by selection, model, type,
            and relation path. Cached effects are reapplied in encounter order.

    Returns:
        The completed {dotted_lookup: PrefetchPlan} dict.
    """
    if _out is None:
        _out = {}
    if _memo is None:
        _memo = {}
    context = (id(selection_set), model, _prefix, id(gql_type))
    if context in _memo:
        _merge_prefetch_plans(_out, _memo[context])
        return _out
    if not _within_work_budget(fmap_cache, "prefetch_only", model):
        return _out
    # The context's effect is independent of entries already in the caller's
    # map. Keep it local so a repeated spread can merge the same plans again.
    target_out = _out
    _out = {}
    _memo[context] = _out

    # The child's source class for AnnotatedField self-collection lives on
    # ``child_gql.extensions['gdx']._meta.graphene_type``. ``_gdx_graphene_type``
    # reads it; without this the select->prefetch promotion + child-annotation
    # injection never fires for nested types.
    from django_graphex.core.compat import _gdx_graphene_type

    rel_map = _relation_field_map(model, fmap_cache)

    # NOTE: @skip/@include guard is intentionally absent here.
    # _collect_prefetch_only_sets only narrows the `.only()` column sets for
    # lookups already chosen by recursive_params (which DOES honour the guard).
    # Any stray only_map entries produced here for skipped relations are never
    # consumed — the prefetch lookup itself was excluded upstream.  Adding the
    # guard would require threading variable_values through the signature (a
    # non-trivial API change); the existing conservative behaviour is safe.
    # See: verify-report obs #1383 WARNING-1 / _collect_prefetch_only_sets note.
    for field in selection_set.selections:
        if isinstance(field, FragmentSpreadNode):
            fragment = fragments.get(field.name.value) if fragments else None
            if fragment is not None:
                _collect_prefetch_only_sets(
                    model,
                    fragment.selection_set,
                    fragments,
                    _prefix,
                    _out,
                    gql_type=gql_type,
                    promoted_lookups=promoted_lookups,
                    schema=schema,
                    fmap_cache=fmap_cache,
                    _memo=_memo,
                )
            continue
        if isinstance(field, InlineFragmentNode):
            # GAP-5 guard: skip inline fragments targeting a different concrete
            # type than the model being walked.  Thread the FULL GraphQL identity
            # (type name + source class); passing only ``current_model`` leaves
            # the guard INERT (a model name alone can never trigger a SKIP).
            # The source class MUST be read via ``_gql_source_class``: a natively
            # compiled type has no ``graphene_type`` attribute, so the direct
            # ``getattr`` always yielded None and the interface branch of the
            # guard never fired — every ``... on <Interface>`` fragment was
            # skipped and the relations it selected lost their column plan.
            if not _inline_fragment_applies(
                field,
                current_type_name=(
                    getattr(gql_type, "name", None) if gql_type is not None else None
                ),
                current_model=model,
                current_graphene_type=_gql_source_class(gql_type),
            ):
                continue
            _collect_prefetch_only_sets(
                model,
                field.selection_set,
                fragments,
                _prefix,
                _out,
                gql_type=gql_type,
                promoted_lookups=promoted_lookups,
                schema=schema,
                fmap_cache=fmap_cache,
                _memo=_memo,
            )
            continue

        name = field.name.value
        snake = to_snake_case(name)
        sub_selection = getattr(field, "selection_set", None)

        related_field = rel_map.get(name, rel_map.get(snake, None))
        if related_field is None:
            # Concrete leaf, plumbing field, or wrapper field.
            if sub_selection is not None and name.lower() not in _PLUMBING_FIELDS:
                # Transparent wrapper field (e.g. "results"): resolve the inner
                # GraphQL type so child AnnotatedField detection works through the wrapper.
                inner_gql = None
                if gql_type is not None:
                    field_def = gql_type.fields.get(name)
                    if field_def is not None:
                        inner_gql_candidate = get_named_type(field_def.type)
                        if isinstance(inner_gql_candidate, GraphQLObjectType):
                            inner_gql = inner_gql_candidate
                _collect_prefetch_only_sets(
                    model,
                    sub_selection,
                    fragments,
                    _prefix,
                    _out,
                    gql_type=inner_gql or gql_type,
                    promoted_lookups=promoted_lookups,
                    schema=schema,
                    fmap_cache=fmap_cache,
                    _memo=_memo,
                )
            continue

        # GAP-3 ordering invariant: GFK-target check MUST come FIRST, BEFORE any
        # get_related_model / _leaf_model call (GFK.remote_field is None ->
        # AttributeError if passed to get_related_model).
        if isinstance(related_field, _generic_foreign_key_type()):
            # Track-2: when this GFK is exposed as a ``DjangoUnionType`` AND the
            # selection picks concrete members via ``... on MemberType``, build a
            # per-content-type GenericPrefetch bucket plan (Django 5.0+ only).
            # Any miss along the way DEGRADES to today's full-load bare string.
            plan = _collect_gfk_union_buckets(
                related_field,
                name,
                snake,
                sub_selection,
                fragments,
                gql_type,
                schema,
            )
            if plan is not None:
                # Key with the dotted ``_prefix`` for symmetry with every other
                # store in this walker (``lookup = _prefix + orm_name``) and with
                # the prefetch_related entry ``_narrow_plain_prefetch`` looks up.
                # For a top-level GFK (MVP scope, ``_prefix == ''``) this is
                # byte-identical; for a future nested GFK it stays consistent
                # rather than silently degrading to full-load.
                _out[_prefix + related_field.name] = plan
            continue  # GFK stays out of the plain-prefetch flow either way

        optimization = _relation_optimization(related_field)
        if optimization is None:
            continue
        kind, orm_name = optimization
        lookup = _prefix + orm_name

        if kind == "select":
            # Descend into the select_related span to discover any nested
            # prefetch lookups under it (their dotted lookup carries the prefix).
            child_model = get_related_model(related_field)
            # Resolve the child's GraphQL type for AnnotatedField detection.
            child_gql = None
            child_graphene_for_plan = None
            if gql_type is not None:
                field_def = gql_type.fields.get(name) or gql_type.fields.get(snake)
                if field_def is not None:
                    child_gql_candidate = get_named_type(field_def.type)
                    if isinstance(child_gql_candidate, GraphQLObjectType):
                        child_gql = child_gql_candidate
                        child_graphene_for_plan = _gdx_graphene_type(child_gql)
            if sub_selection is not None:
                _collect_prefetch_only_sets(
                    child_model,
                    sub_selection,
                    fragments,
                    lookup + LOOKUP_SEP,
                    _out,
                    gql_type=child_gql,
                    promoted_lookups=promoted_lookups,
                    schema=schema,
                    fmap_cache=fmap_cache,
                    _memo=_memo,
                )
            # If this path was promoted to prefetch by the AnnotatedField promotion
            # pass, also build a PrefetchPlan for it so child annotations are injected.
            if (
                promoted_lookups
                and lookup in promoted_lookups
                and sub_selection is not None
            ):
                plan = _compute_child_only(
                    child_model,
                    related_field,
                    sub_selection,
                    fragments,
                    child_gql_type=child_gql,
                    child_graphene_type=child_graphene_for_plan,
                    fmap_cache=fmap_cache,
                )
                # An empty plan records a full load (see the prefetch branch).
                _merge_prefetch_plans(
                    _out, {lookup: plan or PrefetchPlan(only_cols=[], child_select=[])}
                )
            continue

        # kind == "prefetch": reverse FK / forward M2M / reverse M2M / GenericRelation
        child_model = get_related_model(related_field)
        # Resolve the child's GraphQL type for AnnotatedField self-collection.
        child_gql = None
        child_graphene = None
        if gql_type is not None:
            field_def = gql_type.fields.get(name) or gql_type.fields.get(snake)
            if field_def is not None:
                child_gql_candidate = get_named_type(field_def.type)
                if isinstance(child_gql_candidate, GraphQLObjectType):
                    child_gql = child_gql_candidate
                    child_graphene = _gdx_graphene_type(child_gql)
        plan = _compute_child_only(
            child_model,
            related_field,
            sub_selection,
            fragments,
            child_gql_type=child_gql,
            child_graphene_type=child_graphene,
            fmap_cache=fmap_cache,
        )
        # No plan means this selection needs every column. Record that as an
        # empty plan: it absorbs a narrower plan of another selection of the
        # same relation, and on its own it still emits the bare lookup.
        _merge_prefetch_plans(
            _out, {lookup: plan or PrefetchPlan(only_cols=[], child_select=[])}
        )

    _merge_prefetch_plans(target_out, _out)
    return target_out


def _merge_prefetch_plans(
    target: dict[str, PrefetchPlan], plans: dict[str, PrefetchPlan]
) -> None:
    """Merge "plans" into "target", unioning two plans for one lookup.

    Every selection of one relation (aliases, fragments) is served by the same
    prefetch, so its queryset must load each column any of them reads.

    Args:
        target: The {lookup: PrefetchPlan} map, updated in place.
        plans: The plans to merge into "target".
    """
    for lookup, plan in plans.items():
        prior = target.get(lookup)
        if (
            prior is None
            or prior is plan
            or prior.generic_buckets
            or plan.generic_buckets
        ):
            target[lookup] = plan
            continue
        target[lookup] = PrefetchPlan(
            # An empty column list loads every column, so it absorbs the other.
            only_cols=(
                list(dict.fromkeys(prior.only_cols + plan.only_cols))
                if prior.only_cols and plan.only_cols
                else []
            ),
            child_select=list(dict.fromkeys(prior.child_select + plan.child_select)),
            child_annotations={**prior.child_annotations, **plan.child_annotations},
            child_aliases={**prior.child_aliases, **plan.child_aliases},
        )


def _build_member_queryset(member_model: type[Model], plan: PrefetchPlan) -> QuerySet:
    """Build one narrowed queryset for a single GFK-union member bucket.

    Mirrors the queryset assembly in _narrow_plain_prefetch (select_related →
    alias → annotate → only), applied to the MEMBER model's default manager.

    Args:
        member_model: The concrete member model class for this content type.
        plan: The per-member PrefetchPlan (its generic_buckets is empty).

    Returns:
        The narrowed QuerySet for this member.
    """
    qs = member_model._default_manager.all()
    if plan.child_select:
        qs = qs.select_related(*plan.child_select)
    if plan.child_aliases:
        qs = qs.alias(**plan.child_aliases)
    if plan.child_annotations:
        qs = qs.annotate(**plan.child_annotations)
    if plan.only_cols:
        qs = qs.only(*plan.only_cols)
    return qs


def _content_type_or_none(model: type[Model], *, for_concrete_model: bool) -> Any:
    """Return model's ContentType, or None if it cannot be resolved.

    A member model whose ContentType cannot be looked up (e.g. abstract or
    otherwise malformed) yields None so the caller drops that bucket and
    degrades it to full-load, rather than crashing the whole resolve.
    """
    from django.contrib.contenttypes.models import ContentType

    try:
        return ContentType.objects.get_for_model(
            model, for_concrete_model=for_concrete_model
        )
    except Exception:  # noqa: BLE001 — degrade: a member with no resolvable CT.
        logging.getLogger("django_graphex.utils").debug(
            "GFK-union member %r has no resolvable ContentType; bucket dropped.",
            getattr(model, "__name__", model),
        )
        return None


def _build_generic_prefetch(
    lookup: str,
    buckets: dict[type[Model], PrefetchPlan],
    gfk_field: Any = None,
):
    """Assemble a GenericPrefetch from per-member narrowed buckets (Django 5.0+).

    Implements the ADR-4c/ADR-5 emission with the critique-#1 content-type
    de-duplication: Django's GenericForeignKey.get_prefetch_querysets keys
    each queryset by get_content_type(model=qs.query.model,
    for_concrete_model=self.for_concrete_model) and RAISES ValueError on a
    duplicate content type.  Two members over the SAME concrete table (proxy
    models / shared table) would collide, so we group buckets by content-type pk,
    MERGE their .only() columns within a group, and emit exactly one queryset
    per distinct content type.

    The de-dup MUST key by the SAME content type Django matches on — i.e. with
    the GFK's own for_concrete_model (which DEFAULTS to True,
    django/contrib/contenttypes/fields.py).  Keying by False while Django
    matches by True would let two PROXY members of one concrete table slip
    through as distinct here, then collide inside Django -> the exact ValueError
    this de-dup exists to prevent.

    The GenericPrefetch import is LAZY and LOCAL — this function is only ever
    reached on Django 5.0+ (the bucket plan is built only there), so < 5.0 never
    imports it.

    Args:
        lookup: The GFK relation-name string (arg 1 of GenericPrefetch).
        buckets: {member_model: per-member PrefetchPlan} to emit.
        gfk_field: The owning GenericForeignKey (carries the
            for_concrete_model flag Django keys on).  None falls back to
            Django's default of True, mirroring the GFK constructor default.

    Returns:
        A GenericPrefetch instance, or None if no usable bucket remains
        (caller degrades to the bare full-load string).
    """
    from django.contrib.contenttypes.prefetch import GenericPrefetch

    # Mirror Django's matching key: GenericForeignKey.for_concrete_model defaults
    # to True (fields.py).  Keying the de-dup by anything else lets proxy members
    # of one table escape collapse here and collide inside Django.
    for_concrete_model = getattr(gfk_field, "for_concrete_model", True)

    # Group member models by their ContentType pk so two members over one table
    # collapse to a single queryset (Django forbids two qs for one content type).
    by_ct: dict[int, tuple[type[Model], PrefetchPlan]] = {}
    for member_model, plan in buckets.items():
        ct = _content_type_or_none(member_model, for_concrete_model=for_concrete_model)
        if ct is None:
            continue
        if ct.pk not in by_ct:
            by_ct[ct.pk] = (member_model, plan)
        else:
            # Same content type already present: merge narrowed columns so neither
            # member loses a column.  If the two require DIVERGENT narrowing on one
            # table, the union of .only() columns is the safe superset (the per-row
            # .only() paradox is out of MVP scope).
            _existing_model, existing_plan = by_ct[ct.pk]
            for col in plan.only_cols:
                if col not in existing_plan.only_cols:
                    existing_plan.only_cols.append(col)
            for sel in plan.child_select:
                if sel not in existing_plan.child_select:
                    existing_plan.child_select.append(sel)
            existing_plan.child_annotations.update(plan.child_annotations)
            existing_plan.child_aliases.update(plan.child_aliases)

    querysets = [
        _build_member_queryset(member_model, plan)
        for (member_model, plan) in by_ct.values()
    ]
    if not querysets:
        return None
    return GenericPrefetch(lookup, querysets)


def _narrow_plain_prefetch(
    model: type[Model],
    lookup: str,
    only_map: dict[str, PrefetchPlan],
    fmap_cache: "dict[tuple[int, str], Any] | None" = None,
) -> str | Prefetch:
    """Convert a plain-string prefetch lookup to a narrowed Prefetch if a plan exists.

    Args:
        model: The root model class (used to resolve the leaf model for dotted
            lookups via _leaf_model).
        lookup: The plain-string prefetch lookup (may be dotted).
        only_map: The {lookup: PrefetchPlan} map from
            _collect_prefetch_only_sets.
        fmap_cache: Optional request-scoped memoization dict (see
            _relation_field_map).  Threading it prevents redundant
            _meta.get_fields() calls inside _leaf_model (#66).

    Returns:
        The bare lookup string when no plan exists (full load), or a
        Prefetch(lookup, queryset=...) with .only() (and optionally
        .select_related()) applied.
    """
    if lookup not in only_map:
        return lookup

    plan = only_map[lookup]

    # Track-2: a GFK exposed as a union carries per-content-type member buckets.
    # Emit a single ``GenericPrefetch(lookup, [one narrowed qs per distinct CT])``
    # instead of a plain ``Prefetch``.  This branch is only ever reached on Django
    # 5.0+ (the bucket plan is built ONLY there — see _collect_gfk_union_buckets);
    # the import stays lazy and local so < 5.0 never imports it.
    if plan.generic_buckets:
        gp = _build_generic_prefetch(lookup, plan.generic_buckets, plan.gfk_field)
        # Defensive: if assembly degraded (no usable bucket), fall back to the
        # bare full-load string rather than emitting an empty GenericPrefetch.
        return gp if gp is not None else lookup

    child = _leaf_model(model, lookup, fmap_cache)
    qs = child._default_manager.all()
    if plan.child_select:
        qs = qs.select_related(*plan.child_select)
    # Phase-d: apply annotations before .only() (alias first, then annotate).
    if plan.child_aliases:
        qs = qs.alias(**plan.child_aliases)
    if plan.child_annotations:
        qs = qs.annotate(**plan.child_annotations)
    # .only() is conditional: may be empty in annotate-only mode.
    if plan.only_cols:
        qs = qs.only(*plan.only_cols)
    # Emit a Prefetch when annotations or column-narrowing is present.
    if plan.child_annotations or plan.child_aliases or plan.only_cols:
        return Prefetch(lookup, queryset=qs)
    return lookup


def _nested_list_field_instance(field_def: Any) -> Any | None:
    """Recover the DjangoNestedListObjectField behind a GraphQL field.

    Args:
        field_def: The GraphQL field definition to inspect.

    Returns:
        The DjangoNestedListObjectField instance, or None if the field is not
        backed by one.
    """
    resolve = getattr(field_def, "resolve", None)
    func = getattr(resolve, "func", None)  # functools.partial -> bound method
    inst = getattr(func, "__self__", None)
    from .fields import DjangoNestedListObjectField

    if isinstance(inst, DjangoNestedListObjectField):
        return inst
    return None


def _resolve_results_paginator(
    results_field_def: Any,
) -> Any | None:
    """Defensively resolve the paginator instance from a results field definition.

    Implements the G2 fail-loud guard (ADR-3 step 4): every attribute lookup is
    guarded so that a custom resolver (whose bound object is NOT a
    GenericPaginationField) returns None instead of raising
    AttributeError.  A bare attribute access would crash the whole query
    with a 500 when OPTIMIZER_SAFE_MODE is False (the default).

    Args:
        results_field_def: The GraphQL field definition for the results
            sub-field of a DjangoNestedListObjectField.

    Returns:
        The BaseDjangoGraphqlPagination instance, or None if the
        resolver is custom / not the default GenericPaginationField shape.
    """
    from .paginations.pagination import BaseDjangoGraphqlPagination

    resolve_fn = getattr(results_field_def, "resolve", None)
    # Partial form: resolve is partial(GenericPaginationField.list_resolver, …);
    # the field (carrying paginator_instance) is func.__self__.
    func = getattr(resolve_fn, "func", None)  # functools.partial → bound method
    bound = getattr(func, "__self__", None)  # the GenericPaginationField, or None
    paginator = getattr(bound, "paginator_instance", None)
    # Native closure form: NativePaginationField.wrap_resolve returns a PLAIN
    # closure (not a partial) with ``paginator_instance`` set directly on it.
    # Read it off the resolve callable itself so the window optimizer can recover
    # the paginator.
    if paginator is None:
        paginator = getattr(resolve_fn, "paginator_instance", None)
    if not isinstance(paginator, BaseDjangoGraphqlPagination):
        return None
    return paginator


def _walk_window_params(
    inst: Any,
    field: Any,
    sub_gql: GraphQLObjectType | None,
    info: GraphQLResolveInfo,
) -> tuple[Any, Any, Any, Any] | None:
    """Extract window-slice parameters from a DjangoNestedListObjectField AST node.

    Descends one level into the selection set to find the results sub-field,
    extracts pagination kwargs via get_argument_values, resolves the paginator
    via the G2 fail-loud guard, and calls prefetch_window_slice.

    Wired into the live _walk_filtered_prefetches path in C3.

    Args:
        inst: The DjangoNestedListObjectField instance.
        field: The FieldNode for the nested list field in the AST.
        sub_gql: The GraphQLObjectType for the nested list type, or None.
        info: The GraphQL resolve info.

    Returns:
        (slice_tuple, related_field, results_field_node, paginator) when
        the window path is viable, or None to signal a fallback to
        build_prefetch.
    """
    if sub_gql is None or field.selection_set is None:
        return None

    # Locate the ``results`` sub-field name on the nested list type.
    results_name = getattr(
        getattr(inst.type, "_meta", None), "results_field_name", None
    )
    if results_name is None:
        return None

    # Descend into the selection set to find the results FieldNode.
    results_field_node = None
    for sel in field.selection_set.selections:
        node_name = getattr(getattr(sel, "name", None), "value", None)
        if node_name is not None and (
            node_name == results_name or to_snake_case(node_name) == results_name
        ):
            results_field_node = sel
            break

    if results_field_node is None:
        # Client did not select the results sub-field → fall back.
        return None

    # Get the GraphQL field definition for the results sub-field.
    results_field_def = sub_gql.fields.get(results_name) or sub_gql.fields.get(
        results_field_node.name.value
    )
    if results_field_def is None:
        return None

    # G2 fail-loud guard: resolve paginator defensively.
    paginator = _resolve_results_paginator(results_field_def)
    if paginator is None:
        return None

    # Extract pagination kwargs from the results sub-field's arguments.
    page_args = get_argument_values(
        results_field_def, results_field_node, info.variable_values or {}
    )
    slice_tuple = paginator.prefetch_window_slice(**page_args)

    # Resolve the relation field on the parent model.
    # inst.accessor is the name used for the reverse FK.
    # We need the ManyToOneRel (or other relation) from the parent model.
    # The parent model is not available here; the caller provides it via
    # related_field when calling build_window_prefetch.
    return (slice_tuple, results_field_node, page_args, paginator)


def _selects_total_count(
    field: Any, sub_gql: GraphQLObjectType | None, info: GraphQLResolveInfo
) -> bool:
    """Tell whether a nested list selection asks for "totalCount".

    Looks through aliases, inline fragments and named fragments. Conservative:
    an unreadable selection counts as selecting it, so the counts are kept.

    Args:
        field: The FieldNode of the nested list.
        sub_gql: The GraphQL type of the nested list wrapper.
        info: The GraphQL resolve info.

    Returns:
        False only when the selection is readable and lacks "totalCount".
    """
    if sub_gql is None or getattr(field, "selection_set", None) is None:
        return True
    return any(
        node.name.value in ("totalCount", "total_count")
        for node in _iter_unique_promotion_fields(
            field.selection_set,
            sub_gql,
            info.schema,
            info.fragments,
            info.variable_values,
        )
    )


def _walk_filtered_prefetches(
    gql_type: GraphQLObjectType | None,
    model: type[Model] | None,
    selection_set: SelectionSetNode,
    prefix: str,
    info: GraphQLResolveInfo,
    out: list[Any],
    seen: dict[str, set[tuple[bool, str, str]]],
    hook_map: dict | None = None,
    _fmap_cache: dict[tuple[int, str], Any] | None = None,
    _seen: set[tuple[int, int, type[Model] | None, str]] | None = None,
    source_alias: str | None = None,
    _declined: set[tuple[str, tuple[bool, str, str]]] | None = None,
) -> None:
    """Collect filtered Prefetch objects for nested list fields with filters.

    Args:
        gql_type: The GraphQL object type at the current position.
        model: The Django model class at the current position, if known.
        selection_set: The GraphQL selection set to walk.
        prefix: The dotted ORM lookup prefix for the current position.
        info: The GraphQL resolve info for the current field.
        out: The accumulating list of Prefetch objects, mutated in place.
        seen: A map of lookup to the set of row-set signatures requested at
            that lookup, mutated in place. Selections may share one Prefetch
            only when they all carry the same signature.
        hook_map: A {orm_lookup -> (graphene_type, hook_callable)} map for
            unfiltered nested lists, mutated in place (Phase E AC2b).
        _fmap_cache: Optional request-scoped memoization dict (see
            _relation_field_map).
        _seen: Selection contexts already expanded for these bound variables.
        source_alias: Database alias of the source queryset for M2M prefetches.
        _declined: The (lookup, row set) pairs whose window prefetch a
            selection declined; every selection of that row set then takes
            the plain path.
    """
    if _seen is None:
        _seen = set()
    if _declined is None:
        _declined = set()
    context = (id(selection_set), id(gql_type), model, prefix)
    if context in _seen:
        return
    if not _within_work_budget(_fmap_cache, "filtered_prefetches", model):
        return
    _seen.add(context)
    relation_map = _relation_field_map(model, _fmap_cache) if model is not None else {}
    # Pre-warm the concrete-field cache entry so the .only()-narrowing pass
    # (_collect_only_fields_is_full_load / _collect_only_fields) can reuse it
    # without an extra _meta.get_fields() call (#66(b)).
    if model is not None and _fmap_cache is not None:
        _concrete_field_map(model, _fmap_cache)
    _vars: dict[str, Any] = info.variable_values or {}

    for field in selection_set.selections:
        # Honor @skip / @include — skip the entire subtree when the directive
        # resolves to "not selected".  Mirrors the guard in recursive_params
        # (utils.py ~line 1015).  Unresolvable variable conditions default to
        # "include" (conservative: never over-optimise by dropping a fetch).
        if is_selection_skipped(field, _vars):
            continue

        if isinstance(field, FragmentSpreadNode):
            fragment = info.fragments.get(field.name.value) if info.fragments else None
            if fragment is not None:  # pragma: no branch
                _walk_filtered_prefetches(
                    gql_type,
                    model,
                    fragment.selection_set,
                    prefix,
                    info,
                    out,
                    seen,
                    hook_map=hook_map,
                    _fmap_cache=_fmap_cache,
                    _seen=_seen,
                    _declined=_declined,
                    source_alias=source_alias,
                )
            continue
        if isinstance(field, InlineFragmentNode):
            # GAP-5 guard: skip foreign-typed inline fragments.  Identity comes
            # from the current model, the GraphQL object type name and its source
            # class — the last one resolved via ``_gql_source_class`` because a
            # natively compiled type carries no ``graphene_type`` attribute.
            if not _inline_fragment_applies(
                field,
                current_type_name=(
                    getattr(gql_type, "name", None) if gql_type is not None else None
                ),
                current_model=model,
                current_graphene_type=_gql_source_class(gql_type),
            ):
                continue
            _walk_filtered_prefetches(
                gql_type,
                model,
                field.selection_set,
                prefix,
                info,
                out,
                seen,
                hook_map=hook_map,
                _fmap_cache=_fmap_cache,
                _seen=_seen,
                _declined=_declined,
                source_alias=source_alias,
            )
            continue

        name = field.name.value
        field_def = gql_type.fields.get(name) if gql_type is not None else None
        if field_def is None:
            continue
        sub_gql = get_named_type(field_def.type)
        sub_gql = sub_gql if isinstance(sub_gql, GraphQLObjectType) else None

        inst = _nested_list_field_instance(field_def)
        if inst is not None:
            lookup = prefix + inst.accessor
            args = get_argument_values(field_def, field, info.variable_values or {})
            filter_value = args.get("filter")

            # Phase E: resolve hook for this field from the level-local parent type.
            hook = _get_field_optimize_hook(gql_type, name)

            # C3: attempt window-slice path (fires for both filtered and unfiltered
            # nested lists when the paginator and relation support it).
            window_params = _walk_window_params(inst, field, sub_gql, info)

            # Record the row set THIS selection needs.  Two selections at the
            # same lookup (aliases, fragments) can share one prefetch cache
            # only when their filter AND their window slice match; otherwise
            # whichever cache we build would serve wrong rows to the others.
            row_set = (
                bool(filter_value),
                repr(filter_value),
                repr(window_params[0] if window_params is not None else None),
            )
            seen.setdefault(lookup, set()).add(row_set)

            if window_params is not None:
                slice_tuple, results_field_node, _page_args, _paginator = window_params
                # Resolve the related_field from the parent model's relation map.
                related_field = relation_map.get(
                    inst.accessor,
                    relation_map.get(to_snake_case(inst.accessor)),
                )
                sub_selection = getattr(results_field_node, "selection_set", None)

                # Phase-d §7 CRITICAL: sub_gql is the DjangoListObjectType WRAPPER
                # GraphQL type.  The results_field_node.selection_set is the INNER
                # row selection.  If we pass the wrapper to build_window_prefetch
                # → _compute_child_only → _walk_annotated_fields, the walker looks up
                # AnnotatedFields on the wrapper's _meta.fields where they do NOT exist
                # (they live on the INNER row type, e.g. _WinAnnPostType).
                # Resolve the INNER row GraphQLObjectType via the wrapper's "results"
                # field_def, then pass the inner type to build_window_prefetch.
                inner_gql = None
                inner_graphene = None
                if sub_gql is not None:
                    results_name = (
                        getattr(
                            getattr(inst.type, "_meta", None),
                            "results_field_name",
                            None,
                        )
                        or "results"
                    )
                    _res_field_def = sub_gql.fields.get(results_name)
                    if _res_field_def is not None:
                        _inner_candidate = get_named_type(_res_field_def.type)
                        if isinstance(_inner_candidate, GraphQLObjectType):
                            inner_gql = _inner_candidate
                            # The row source class is recovered from
                            # ``inner_gql.extensions['gdx']._meta.graphene_type``.
                            # ``_gdx_graphene_type`` reads it so child
                            # AnnotatedField self-collection and GAP-5
                            # .only()-narrowing identity work on the window path
                            # (graceful None when absent).
                            from django_graphex.core.compat import (
                                _gdx_graphene_type,
                            )

                            inner_graphene = _gdx_graphene_type(inner_gql)

                # A twin with the same row set (an alias, a fragment) shares
                # ONE window prefetch, so that prefetch must load the columns
                # of every twin: build it from the union of their row
                # selections and let it replace the twin's. It keeps the window
                # counts when any twin selects "totalCount". When one twin
                # cannot use a window (a computed field needs every column),
                # none of them does: they all share the plain prefetch.
                twin_at = next(
                    (
                        i
                        for i, prior in enumerate(out)
                        if prior.prefetch_through == lookup
                        and getattr(prior, "_gqx_row_set", None) == row_set
                    ),
                    None,
                )
                if twin_at is not None:
                    twin_rows = out[twin_at]._gqx_row_selection
                    sub_selection = (
                        None
                        if twin_rows is None or sub_selection is None
                        else SelectionSetNode(
                            selections=(
                                *twin_rows.selections,
                                *sub_selection.selections,
                            )
                        )
                    )

                # Phase E (AC1): pass hook + info into build_window_prefetch so the
                # hook is applied on the filter-applied base qs before pre-check 7.
                pf = None
                if (lookup, row_set) not in _declined:
                    pf = inst.build_window_prefetch(
                        lookup,
                        filter_value,
                        slice_tuple,
                        related_field,
                        sub_selection,
                        info.fragments or {},
                        child_gql_type=inner_gql,
                        child_graphene_type=inner_graphene,
                        hook=hook,
                        info=info,
                        with_total=_selects_total_count(field, sub_gql, info)
                        or (
                            twin_at is not None
                            and bool(getattr(out[twin_at], "_gqx_cnt_attr", None))
                        ),
                    )
                if pf is not None:
                    # Tag the parent model+lookup so list_resolver can distinguish
                    # a window-sliced empty cache from a zero-child empty cache.
                    pf._gqx_row_set = row_set
                    pf._gqx_row_selection = sub_selection
                    if twin_at is None:
                        out.append(pf)
                    else:
                        out[twin_at] = pf
                    if field.selection_set and sub_gql is not None:  # pragma: no branch
                        # #57: thread _fmap_cache through window-slice descent so
                        # _relation_field_map/_concrete_field_map are memoized at
                        # this level too (previously omitted → fresh get_fields call
                        # per nested level).
                        _walk_filtered_prefetches(
                            sub_gql,
                            inst.type._meta.model,
                            field.selection_set,
                            lookup + LOOKUP_SEP,
                            info,
                            out,
                            seen,
                            hook_map=hook_map,
                            _fmap_cache=_fmap_cache,
                            _seen=_seen,
                            _declined=_declined,
                            source_alias=source_alias,
                        )
                    continue
                # Window path declined (pre-checks failed) → fall through to plain path.
                # The hook will be re-applied below on whichever plain path is taken.
                # is_window=False on the plain fallback (FINAL path taken).
                # Every twin of this row set follows it: drop the window prefetch
                # an earlier twin built, and let no later twin build one.
                _declined.add((lookup, row_set))
                if twin_at is not None:
                    del out[twin_at]

            # A destination scope also needs a dedicated prefetch when the
            # client supplied no filter. Keeping it in to_attr prevents an
            # unrelated unscoped relation cache from becoming an output path.
            scope_destination = inst._scopes_destination(model)
            scoped_item = scope_destination and has_object_type_queryset_override(
                getattr(inst.type._meta, "baseType", None)
            )
            if filter_value or scoped_item:
                relation = relation_map.get(
                    inst.accessor, relation_map.get(to_snake_case(inst.accessor))
                )
                m2m_alias = (
                    source_alias
                    if inst.automatic_relation
                    and getattr(relation, "many_to_many", False)
                    else None
                )
                pf = inst.build_prefetch(
                    lookup,
                    filter_value,
                    info,
                    scope_reverse_fk=scope_destination,
                    source_alias=m2m_alias,
                )
                # Phase E (AC2): apply hook on filtered-plain Prefetch queryset.
                if hook is not None:
                    pf = Prefetch(
                        lookup,
                        queryset=_apply_field_hook(
                            pf.queryset,
                            hook,
                            info,
                            filter_value=filter_value,
                            is_window=False,
                        ),
                        to_attr=pf.to_attr,
                    )
                out.append(pf)
            else:
                # Phase E (AC2b): unfiltered path — record lookup in hook_map.
                if hook is not None and hook_map is not None:
                    hook_map[lookup] = (gql_type, hook)

            if field.selection_set and sub_gql is not None:  # pragma: no branch
                # #57: thread _fmap_cache through plain nested-list descent so
                # _relation_field_map/_concrete_field_map are memoized at this
                # level too (previously omitted → fresh get_fields call per level).
                _walk_filtered_prefetches(
                    sub_gql,
                    inst.type._meta.model,
                    field.selection_set,
                    lookup + LOOKUP_SEP,
                    info,
                    out,
                    seen,
                    hook_map=hook_map,
                    _fmap_cache=_fmap_cache,
                    _seen=_seen,
                    _declined=_declined,
                    source_alias=source_alias,
                )
            continue

        related_field = relation_map.get(name, relation_map.get(to_snake_case(name)))
        if related_field is not None and field.selection_set and sub_gql is not None:
            optimization = _relation_optimization(related_field)
            if optimization is not None and not isinstance(
                related_field, _generic_foreign_key_type()
            ):  # pragma: no branch
                _walk_filtered_prefetches(
                    sub_gql,
                    get_related_model(related_field),
                    field.selection_set,
                    prefix + optimization[1] + LOOKUP_SEP,
                    info,
                    out,
                    seen,
                    hook_map=hook_map,
                    _fmap_cache=_fmap_cache,
                    _seen=_seen,
                    _declined=_declined,
                    source_alias=source_alias,
                )
            continue

        if field.selection_set and sub_gql is not None:
            # Wrapper field (results / pageInfo): same model and prefix.
            _walk_filtered_prefetches(
                sub_gql,
                model,
                field.selection_set,
                prefix,
                info,
                out,
                seen,
                hook_map=hook_map,
                _fmap_cache=_fmap_cache,
                _seen=_seen,
                _declined=_declined,
                source_alias=source_alias,
            )


def _walk_annotated_fields(
    gql_type: GraphQLObjectType,
    graphene_type: Any,
    selection_set: Any,
    info: Any,
    annotations: dict,
    aliases: dict,
    names: set,
    _fmap_cache: dict[tuple[int, str], Any] | None = None,
    _memo: dict[tuple[int, int, int], tuple[dict, dict, set]] | None = None,
) -> None:
    """Walk a GraphQL selection set and collect AnnotatedField declarations.

    Handles FragmentSpread, InlineFragment, wrapper-field descent (DjangoListObjectType
    results wrapper), and plain FieldNode.  Does NOT descend into relation
    sub-selections — those are handled by the child-annotation path (§6).

    Args:
        gql_type: The GraphQLObjectType at the current position.
        graphene_type: The matching source class (has _meta.fields).
        selection_set: The GraphQL SelectionSetNode to walk.
        info: The GraphQL resolve info (for fragments).
        annotations: Accumulator dict for {ann_key: expression}.
        aliases: Accumulator dict for {alias_key: expression}.
        names: Accumulator set of snake_case field names of selected AnnotatedFields.
        _fmap_cache: Optional request-scoped memoization dict (see
            _relation_field_map).
        _memo: Per-traversal annotation, alias, and name effects by selection
            and GraphQL/source type. Cached writes replay in encounter order.
    """
    # Lazy import avoids the fields <-> utils circular import.
    from .fields import AnnotatedField  # noqa: PLC0415

    if selection_set is None:
        return
    if _memo is None:
        _memo = {}
    context = (id(selection_set), id(gql_type), id(graphene_type))
    if context in _memo:
        cached_annotations, cached_aliases, cached_names = _memo[context]
        annotations.update(cached_annotations)
        aliases.update(cached_aliases)
        names.update(cached_names)
        return
    target_annotations, target_aliases, target_names = annotations, aliases, names
    annotations, aliases, names = {}, {}, set()
    _memo[context] = (annotations, aliases, names)

    rel_map = (
        _relation_field_map(
            getattr(getattr(graphene_type, "_meta", None), "model", None) or object,
            _fmap_cache,
        )
        if getattr(graphene_type, "_meta", None)
        and getattr(graphene_type._meta, "model", None)
        else {}
    )

    for field in selection_set.selections:
        if isinstance(field, FragmentSpreadNode):
            fragment = info.fragments.get(field.name.value) if info.fragments else None
            if fragment is not None:
                _walk_annotated_fields(
                    gql_type,
                    graphene_type,
                    fragment.selection_set,
                    info,
                    annotations,
                    aliases,
                    names,
                    _fmap_cache=_fmap_cache,
                    _memo=_memo,
                )
            continue
        if isinstance(field, InlineFragmentNode):
            # GAP-5 guard: skip foreign-typed inline fragments so a fragment for
            # a different concrete type cannot collect its AnnotatedFields here.
            if not _inline_fragment_applies(
                field,
                current_type_name=(
                    getattr(gql_type, "name", None) if gql_type is not None else None
                ),
                current_graphene_type=graphene_type,
            ):
                continue
            _walk_annotated_fields(
                gql_type,
                graphene_type,
                field.selection_set,
                info,
                annotations,
                aliases,
                names,
                _fmap_cache=_fmap_cache,
                _memo=_memo,
            )
            continue

        name = field.name.value
        snake = to_snake_case(name)

        # Look up the field instance on the current source class.
        meta_fields = (
            getattr(getattr(graphene_type, "_meta", None), "fields", None) or {}
        )
        inst = meta_fields.get(name) or meta_fields.get(snake)

        if isinstance(inst, AnnotatedField):
            # This field is an AnnotatedField and is selected — collect it.
            ann_key = inst.annotation_name(name)
            annotations[ann_key] = AnnotatedField.resolve_expression(inst.expression)
            for k, v in inst.aliases.items():
                aliases[k] = AnnotatedField.resolve_expression(v)
            names.add(snake)
            continue

        # Not an AnnotatedField.  Check if it's a wrapper field (e.g. "results")
        # and descend into the inner type if so.
        sub_selection = getattr(field, "selection_set", None)
        if sub_selection is None:
            continue

        # Skip plumbing fields and relation sub-fields (relations go to the child path).
        if name.lower() in _PLUMBING_FIELDS or snake in _PLUMBING_FIELDS:
            continue

        is_relation = (name in rel_map) or (snake in rel_map)
        if is_relation:
            # Relation sub-selection: child annotations handled by prefetch path.
            continue

        # Potential wrapper field (e.g. `results`).  Try to resolve the inner type.
        field_def = gql_type.fields.get(name) if gql_type is not None else None
        if field_def is None:
            continue
        sub_gql = get_named_type(field_def.type)
        sub_gql = sub_gql if isinstance(sub_gql, GraphQLObjectType) else None
        # Use ``_gdx_graphene_type`` so wrapper descent (e.g.
        # DjangoListObjectType ``results`` -> inner row type) recovers the inner
        # row's source class from ``extensions['gdx']._meta.graphene_type``.
        from django_graphex.core.compat import _gdx_graphene_type

        sub_graphene = _gdx_graphene_type(sub_gql) if sub_gql is not None else None
        if (
            sub_gql is not None
            and sub_graphene is not None
            and getattr(sub_graphene, "_meta", None) is not None
        ):
            _walk_annotated_fields(
                sub_gql,
                sub_graphene,
                sub_selection,
                info,
                annotations,
                aliases,
                names,
                _fmap_cache=_fmap_cache,
                _memo=_memo,
            )

    target_annotations.update(annotations)
    target_aliases.update(aliases)
    target_names.update(names)


def _collect_annotated_fields(
    info: Any,
    _fmap_cache: dict[tuple[int, str], Any] | None = None,
    root_selection_set: SelectionSetNode | None = None,
) -> tuple[dict, dict, set]:
    """Collect AnnotatedField annotations for selected fields on the return type.

    Returns a 3-tuple (annotations, aliases, annotated_names) where:
    - annotations: {ann_key: expression} to pass to .annotate().
    - aliases: {alias_key: expression} to pass to .alias().
    - annotated_names: snake_case field names of selected AnnotatedFields
      (used by .only() logic to skip these leaves).

    Args:
        info: The GraphQL resolve info for the current field.
        _fmap_cache: Optional request-scoped memoization dict (see
            _relation_field_map).
        root_selection_set: The merged root selection, if already computed.

    Returns:
        A 3-tuple of (annotations dict, aliases dict, annotated_names set).
    """
    return_type = get_named_type(info.return_type)
    if root_selection_set is None:
        root_selection_set = _root_selection_set(info.field_nodes)
    if root_selection_set is None or not isinstance(return_type, GraphQLObjectType):
        return {}, {}, set()
    # The source class is recovered from
    # ``return_type.extensions['gdx']._meta.graphene_type``. ``_gdx_graphene_type``
    # reads it — the raw attribute is None for nested types, so without this
    # helper no AnnotatedField annotations would ever be collected.
    from django_graphex.core.compat import _gdx_graphene_type

    graphene_type = _gdx_graphene_type(return_type)
    if graphene_type is None or getattr(graphene_type, "_meta", None) is None:
        return {}, {}, set()

    annotations: dict = {}
    aliases: dict = {}
    names: set = set()
    _walk_annotated_fields(
        return_type,
        graphene_type,
        root_selection_set,
        info,
        annotations,
        aliases,
        names,
        _fmap_cache=_fmap_cache,
    )
    return annotations, aliases, names


def build_filtered_prefetches(
    info: GraphQLResolveInfo,
    _fmap_cache: dict[tuple[int, str], Any] | None = None,
    root_selection_set: SelectionSetNode | None = None,
    source_alias: str | None = None,
) -> tuple[list[Any], dict, set[str]]:
    """Build filtered Prefetch objects for the nested list fields in the query.

    A nested list field carrying filter arguments is fetched in a single
    filtered Prefetch for all parents (instead of one query per parent). This
    walks the GraphQL return type and the selection AST together to map each
    filtered nested list to its dotted ORM lookup.

    Also collects a "hook_map" of "{orm_lookup -> (graphene_type, hook)}" for
    unfiltered nested lists that declare an "optimize_<field>" hook
    (Phase E AC2b).

    Args:
        info: The GraphQL resolve info for the current field.
        _fmap_cache: Optional request-scoped memoization dict (see
            "_relation_field_map").
        root_selection_set: The merged root selection, if already computed.
        source_alias: Database alias of the source queryset for M2M prefetches.

    Returns:
        result: A 3-tuple of the list of filtered Prefetch objects (one per
            uniquely filtered nested list lookup), the "hook_map" for
            unfiltered nested lists with optimize hooks, and the set of
            lookups whose selections disagree while at least one of them
            applies a filter -- for those, no prefetch cache may exist at all.
    """
    return_type = get_named_type(info.return_type)
    if root_selection_set is None:
        root_selection_set = _root_selection_set(info.field_nodes)
    if root_selection_set is None or not isinstance(return_type, GraphQLObjectType):
        return [], {}, set()

    # The source class is carried on ``extensions['gdx']._meta``.
    # ``_gdx_meta`` reads it, so the root model is recovered — without it ``model``
    # is None and the walker never finds nested list fields (window-prefetch never
    # fires).
    from django_graphex.core.compat import _gdx_meta

    try:
        model = getattr(_gdx_meta(return_type), "model", None)
    except AttributeError:
        model = None

    out: list[Any] = []
    seen: dict[str, set[tuple[bool, str, str]]] = {}
    hook_map: dict = {}
    _walk_filtered_prefetches(
        return_type,
        model,
        root_selection_set,
        "",
        info,
        out,
        seen,
        hook_map=hook_map,
        _fmap_cache=_fmap_cache,
        source_alias=source_alias,
    )
    # Keep one Prefetch per lookup, and only where every selection at that
    # lookup asked for the SAME row set. When they disagree the prefetch is
    # dropped and each selection resolves per parent, which is correct for
    # every one of them.
    filtered: list[Any] = []
    kept: set[str] = set()
    for pf in out:
        through = pf.prefetch_through
        if len(seen.get(through, ())) != 1 or through in kept:
            continue
        kept.add(through)
        filtered.append(pf)
    # A disagreement that involves a filter also poisons the PLAIN prefetch:
    # an unfiltered cache would serve unfiltered rows to the filtered
    # selection. Report those lookups so the caller strips them too.
    unsafe = {
        lookup
        for lookup, signatures in seen.items()
        if len(signatures) > 1 and any(has_filter for has_filter, _, _ in signatures)
    }
    return filtered, hook_map, unsafe


def _merge_filtered_prefetches(
    prefetch_related: list[str],
    filtered_prefetches: list[Any],
    hook_map: dict | None = None,
    info: Any = None,
) -> tuple[list[str], list[Any]]:
    """Re-root prefetches under a filtered Prefetch into its own queryset.

    Django forbids the same lookup appearing with two different querysets, so a
    plain prefetch ("posts__comments") cannot sit beside a filtered
    Prefetch("posts", ...). Re-root every prefetch (plain string or filtered
    Prefetch) that lives under a filtered lookup into that filtered Prefetch's
    queryset, which also optimizes the deeper level.

    Phase E SITE B: when hook_map is provided, unfiltered plain children
    that are re-rooted here have their optimize_<field> hook applied
    (ADR-E6).  Their stripped path is used as the Prefetch lookup while the
    absolute path is used to index hook_map.

    Args:
        prefetch_related: The accumulated plain prefetch lookup strings.
        filtered_prefetches: The filtered Prefetch objects for nested lists.
        hook_map: A {orm_lookup -> (graphene_type, hook_callable)} map
            from build_filtered_prefetches (Phase E AC2b SITE B).
        info: The GraphQL resolve info, forwarded to the hook (Phase E).

    Returns:
        The top-level (plain prefetch strings, filtered Prefetch objects) to
        apply directly; deeper ones are nested into their parent's queryset.
    """
    if not filtered_prefetches:
        return prefetch_related, filtered_prefetches

    throughs = [pf.prefetch_through for pf in filtered_prefetches]
    by_through = {pf.prefetch_through for pf in filtered_prefetches}

    def nearest(path: str) -> str | None:
        best = None
        for through in throughs:
            if path != through and path.startswith(through + LOOKUP_SEP):
                if best is None or len(through) > len(best):
                    best = through
        return best

    def strip(path: str, ancestor: str) -> str:
        return path[len(ancestor) + len(LOOKUP_SEP) :]

    plain_children: dict[str, list[str]] = {}
    top_plain: list[str] = []
    # Track the absolute lookup for each (ancestor, stripped_path) pair so
    # SITE B can reconstruct the hook_map key.
    plain_children_abs: dict[str, list[str]] = {}
    for path in prefetch_related:
        if path in by_through:
            continue  # the filtered Prefetch supersedes the plain lookup
        ancestor = nearest(path)
        if ancestor is None:
            top_plain.append(path)
        else:
            stripped = strip(path, ancestor)
            plain_children.setdefault(ancestor, []).append(stripped)
            plain_children_abs.setdefault(ancestor, []).append(path)

    filtered_children: dict[str, list[Any]] = {}
    top_filtered: list[Any] = []
    for pf in filtered_prefetches:
        ancestor = nearest(pf.prefetch_through)
        if ancestor is None:
            top_filtered.append(pf)
        else:
            filtered_children.setdefault(ancestor, []).append(pf)

    # Materialize bottom-up so a parent captures already-finalized children.
    for pf in sorted(
        filtered_prefetches,
        key=lambda p: p.prefetch_through.count(LOOKUP_SEP),
        reverse=True,
    ):
        stripped_children = list(plain_children.get(pf.prefetch_through, []))
        abs_children = list(plain_children_abs.get(pf.prefetch_through, []))

        # The model for the filtered ancestor's queryset (= child model for
        # re-rooted children).
        ancestor_model = pf.queryset.model if hasattr(pf.queryset, "model") else None

        children: list[Any] = []
        for stripped_child, abs_lookup in zip(stripped_children, abs_children):
            # Phase E SITE B: apply hook for re-rooted unfiltered plain children.
            # abs_lookup is the ABSOLUTE path (hook_map key).
            # stripped_child is the path RELATIVE to the ancestor (Prefetch lookup).
            # The child model is resolved from the ANCESTOR queryset model.
            if hook_map and abs_lookup in hook_map:
                _graphene_type, hook = hook_map[abs_lookup]
                # Resolve the child model from the ancestor model using the
                # stripped path (relative to the ancestor). ``_leaf_model``
                # indexes relations by ORM ACCESSOR, so a reverse FK declared
                # without a ``related_name`` resolves instead of falling back
                # to the OWNER model and producing a broken Prefetch.
                child_model = None
                if ancestor_model is not None:
                    try:
                        child_model = _leaf_model(ancestor_model, stripped_child)
                    except Exception:  # noqa: BLE001 — unresolvable: skip the hook
                        child_model = None
                if child_model is not None:
                    child_qs = child_model._default_manager.all()
                    hooked_qs = _apply_field_hook(
                        child_qs, hook, info, filter_value=None, is_window=False
                    )
                    children.append(Prefetch(stripped_child, queryset=hooked_qs))
                else:
                    children.append(stripped_child)
            else:
                children.append(stripped_child)

        for child in filtered_children.get(pf.prefetch_through, []):
            # "to_attr" MUST survive the re-root: it is what marks a window
            # prefetch as already sliced. Dropping it put the page into the
            # ordinary prefetch cache, where the resolver sliced it a second
            # time and reported the page size as the total.
            stripped = strip(child.prefetch_through, pf.prefetch_through)
            if hasattr(child, "querysets"):
                # A generic prefetch carries one queryset per content type.
                children.append(
                    type(child)(stripped, child.querysets, to_attr=child.to_attr)
                )
                continue
            children.append(
                Prefetch(stripped, queryset=child.queryset, to_attr=child.to_attr)
            )
        if children:
            pf.queryset = pf.queryset.prefetch_related(*children)

    return top_plain, top_filtered


def _prefetch_through(lookup: Any) -> str:
    """Return the relation path a prefetch lookup traverses.

    Args:
        lookup: A prefetch lookup: a dotted string or a "Prefetch" object.

    Returns:
        The dotted relation path, identical for the string and "Prefetch"
        spellings of the same lookup.
    """
    return getattr(lookup, "prefetch_through", lookup)


def _drop_superseded_prefetches(base: QuerySet, incoming: list[Any]) -> QuerySet:
    """Strip prefetch lookups from "base" that the optimizer is about to redo.

    A "get_queryset" hook (or a "Meta.queryset") may already prefetch a relation
    the optimizer derives for itself. Appending both left two lookups on the
    same path, and Django refuses that outright with "'<lookup>' lookup was
    already seen with a different queryset" — the whole field then resolved to
    null. The documented contract is that the optimizer REPLACES a manual
    prefetch of the same relation, so the manual one is dropped here, at the
    single point where the derived lookups are attached.

    A lookup the optimizer is not touching is left alone, and a queryset with
    no manual prefetches is returned unchanged (no clone).

    Args:
        base: The queryset the derived prefetches are about to be applied to.
        incoming: The derived lookups (strings and/or "Prefetch" objects).

    Returns:
        The queryset with the superseded manual lookups removed.
    """
    existing = getattr(base, "_prefetch_related_lookups", ())
    if not existing or not incoming:
        return base

    superseded = {_prefetch_through(lookup) for lookup in incoming}
    kept = [
        lookup for lookup in existing if _prefetch_through(lookup) not in superseded
    ]
    if len(kept) == len(existing):
        return base

    # ``prefetch_related(None)`` is Django's own way to clear the list; the
    # survivors are then re-attached in their original order.
    base = base.prefetch_related(None)
    return base.prefetch_related(*kept) if kept else base


def _promotion_fragment_applies(
    condition_node: NamedTypeNode | None,
    current_type: GraphQLObjectType | None,
    schema: GraphQLSchema,
) -> bool:
    """Check a promotion fragment condition against the actual schema type.

    Args:
        condition_node: The fragment's optional type condition.
        current_type: The object type whose fields are being walked.
        schema: The schema containing both type definitions.

    Returns:
        Whether this fragment can select fields on the current object.
    """
    if condition_node is None:
        return True
    if current_type is None:
        return False
    condition = schema.get_type(condition_node.name.value)
    return condition is not None and is_type_sub_type_of(
        schema, current_type, condition
    )


def _iter_promotion_fields(
    selection_set: SelectionSetNode | None,
    current_type: GraphQLObjectType | None,
    schema: GraphQLSchema,
    fragments: dict[str, FragmentDefinitionNode] | None,
    variable_values: dict[str, Any] | None,
    active_fragments: frozenset[str] = frozenset(),
) -> Iterator[FieldNode]:
    """Yield promotion-relevant fields through applicable fragment wrappers.

    Args:
        selection_set: The selections at the current GraphQL type level.
        current_type: The object type at that level, if resolved.
        schema: The schema used to check fragment type applicability.
        fragments: Named fragment definitions in this operation.
        variable_values: Bound values for include and skip directives.
        active_fragments: Named fragments on this recursion path only.

    Yields:
        Selected field nodes with schema names, independent of response aliases.
    """
    if selection_set is None:
        return
    for node in selection_set.selections:
        if is_selection_skipped(node, variable_values):
            continue
        if isinstance(node, FragmentSpreadNode):
            name = node.name.value
            if name in active_fragments:
                continue
            fragment = (fragments or {}).get(name)
            if fragment is not None and _promotion_fragment_applies(
                fragment.type_condition, current_type, schema
            ):
                yield from _iter_promotion_fields(
                    fragment.selection_set,
                    current_type,
                    schema,
                    fragments,
                    variable_values,
                    active_fragments | {name},
                )
        elif isinstance(node, InlineFragmentNode):
            if _promotion_fragment_applies(node.type_condition, current_type, schema):
                yield from _iter_promotion_fields(
                    node.selection_set,
                    current_type,
                    schema,
                    fragments,
                    variable_values,
                    active_fragments,
                )
        else:
            yield node


def _iter_unique_promotion_fields(
    selection_set: SelectionSetNode | None,
    current_type: GraphQLObjectType | None,
    schema: GraphQLSchema,
    fragments: dict[str, FragmentDefinitionNode] | None,
    variable_values: dict[str, Any] | None,
    active_fragments: frozenset[str] = frozenset(),
    _seen: set[tuple[int, int]] | None = None,
) -> Iterator[FieldNode]:
    """Yield each promotion field context once for set-like planning.

    The duplicate-preserving field iterator remains available to callers that
    need one node per spread occurrence. Promotion planning only needs each
    reachable field node once for a given GraphQL type.

    Args:
        selection_set: The selections at the current GraphQL type level.
        current_type: The resolved object type at that level, if available.
        schema: The schema used to check fragment applicability.
        fragments: Named fragment definitions in this operation.
        variable_values: Bound include and skip directive values.
        active_fragments: Named fragments on the current recursion path.
        _seen: Selection and GraphQL type contexts already expanded.

    Yields:
        Applicable field nodes without duplicate fragment expansion.
    """
    if selection_set is None:
        return
    if _seen is None:
        _seen = set()
    context = (id(selection_set), id(current_type))
    if context in _seen:
        return
    _seen.add(context)
    for node in selection_set.selections:
        if is_selection_skipped(node, variable_values):
            continue
        if isinstance(node, FragmentSpreadNode):
            name = node.name.value
            if name in active_fragments:
                continue
            fragment = (fragments or {}).get(name)
            if fragment is not None and _promotion_fragment_applies(
                fragment.type_condition, current_type, schema
            ):
                yield from _iter_unique_promotion_fields(
                    fragment.selection_set,
                    current_type,
                    schema,
                    fragments,
                    variable_values,
                    active_fragments | {name},
                    _seen,
                )
        elif isinstance(node, InlineFragmentNode):
            if _promotion_fragment_applies(node.type_condition, current_type, schema):
                yield from _iter_unique_promotion_fields(
                    node.selection_set,
                    current_type,
                    schema,
                    fragments,
                    variable_values,
                    active_fragments,
                    _seen,
                )
        else:
            yield node


def _root_selection_set(field_nodes: Sequence[FieldNode]) -> SelectionSetNode | None:
    """Combine executable selections for one merged GraphQL response field.

    Args:
        field_nodes: AST nodes grouped by graphql-core under one response key.

    Returns:
        The single original selection set, a merged set in encounter order, or
        None when no node has a selection set.
    """
    selection_sets = [node.selection_set for node in field_nodes if node.selection_set]
    if not selection_sets:
        return None
    if len(selection_sets) == 1:
        return selection_sets[0]
    return SelectionSetNode(
        selections=tuple(
            selection
            for selection_set in selection_sets
            for selection in selection_set.selections
        )
    )


def _gfk_registry(info: GraphQLResolveInfo | None) -> Any:
    """Return the request schema's model Registry.

    Args:
        info: Resolve info, or None outside GraphQL execution.

    Returns:
        The Registry bound to the executing schema, or None when unavailable.
    """
    extensions = getattr(getattr(info, "schema", None), "extensions", None) or {}
    return getattr(extensions.get("gdx_registry"), "graphene", None)


def _scoped_gfk_queryset(
    model: type[Model], output_type: Any, info: GraphQLResolveInfo, alias: str | None
) -> QuerySet:
    """Apply a GenericForeignKey target type's row scope to its model.

    Args:
        model: Concrete target model.
        output_type: Registered output type whose hook scopes the rows.
        info: Current request's resolve information.
        alias: Database alias to read the target from.

    Returns:
        The scoped target queryset.

    Raises:
        TypeError: If the hook returns a queryset for another model.
    """
    queryset = model._default_manager.db_manager(alias).all()
    scoped = apply_object_type_get_queryset(queryset, output_type, info)
    if scoped.model._meta.concrete_model is not model._meta.concrete_model:
        raise TypeError(
            f"{output_type.__name__}.get_queryset returned a queryset for "
            f"{scoped.model.__name__}, expected {model.__name__}."
        )
    return scoped


def scope_to_output_type(
    queryset: QuerySet, info: GraphQLResolveInfo | None
) -> QuerySet:
    """Restrict a write target queryset to its registered output type's scope.

    A generated update or delete resolves its row through the mutation host.
    When the request schema's registered output type for the same model also
    overrides "get_queryset", the row must be visible there too, so a row hidden
    on reads cannot be edited or deleted by id. The result is the intersection
    of the host scope and the output scope, in one query. A model without a
    registered output type, or whose type keeps the default hook, is returned
    unchanged and costs nothing.

    Args:
        queryset: The host-scoped queryset the target row is resolved from.
        info: Current request's resolve information.

    Returns:
        The queryset limited to rows the output type also exposes.
    """
    registry = _gfk_registry(info)
    if registry is None or info is None:
        return queryset
    model = queryset.model
    output_type = registry.get_type_for_model(model) or registry.get_type_for_model(
        model._meta.concrete_model
    )
    if not has_object_type_queryset_override(output_type):
        return queryset
    scoped = _scoped_gfk_queryset(model, output_type, info, queryset.db)
    return queryset.filter(pk__in=Subquery(scoped.values("pk")))


def gfk_target_is_visible(target: Any, info: GraphQLResolveInfo | None) -> bool:
    """Report whether a GenericForeignKey target passes its type's row scope.

    A target whose model has no registered output type, or whose type keeps the
    default no-op hook, is visible without a database query.

    Args:
        target: The resolved target object.
        info: Current request's resolve information.

    Returns:
        False only when the registered type's get_queryset excludes the row.
    """
    registry = _gfk_registry(info)
    if registry is None or info is None or not isinstance(target, Model):
        return True
    model = type(target)
    output_type = registry.get_type_for_model(model) or registry.get_type_for_model(
        model._meta.concrete_model
    )
    if not has_object_type_queryset_override(output_type):
        return True
    scoped = _scoped_gfk_queryset(model, output_type, info, target._state.db)
    return (
        model._default_manager.db_manager(scoped.db)
        .filter(pk=target.pk, pk__in=Subquery(scoped.values("pk")))
        .exists()
    )


def read_gfk_target(root: Any, name: str) -> tuple[Any, bool]:
    """Read a GenericForeignKey target from its owner.

    Args:
        root: Owner model or mapping.
        name: GenericForeignKey accessor name.

    Returns:
        The target and whether it came from the row-scoped prefetch, which
        already applied the target type's get_queryset.
    """
    if isinstance(root, dict):
        return root.get(name), False
    sentinel = object()
    scoped = getattr(root, f"_gqx_scoped_{name}", sentinel)
    if scoped is not sentinel:
        return scoped, True
    return getattr(root, name, None), False


class _LazyScopedQuerySet(QuerySet):
    """Placeholder queryset that runs a target type's hook only when filtered.

    Django's generic prefetch filters one queryset per content type that some
    owner points to and never touches the others, so the hook of an unreferenced
    type is never called. The planning code only needs its model and database.
    """

    _gqx_build: Callable[[], QuerySet]

    def _clone(self) -> _LazyScopedQuerySet:
        """Copy the placeholder together with its scope builder.

        Returns:
            The cloned placeholder.
        """
        clone = super()._clone()
        clone._gqx_build = self._gqx_build
        return clone

    def filter(self, *args: Any, **kwargs: Any) -> QuerySet:
        """Build the scoped queryset now and narrow it by the given lookups.

        Args:
            *args: Positional lookups.
            **kwargs: Keyword lookups.

        Returns:
            The scoped, filtered queryset.
        """
        return self._gqx_build().filter(*args, **kwargs)


def _scoped_gfk_prefetch(
    relation: Any,
    path: str,
    info: GraphQLResolveInfo,
    alias: str,
    members: set[type[Model]] | None,
) -> Prefetch | None:
    """Plan one batched, row-scoped read of a GenericForeignKey's targets.

    Every registered output type that overrides get_queryset scopes its own
    content type; other content types load unscoped through Django's default.
    A type's hook runs only when an owner on the page points to its content
    type, so a hook for an unrelated type neither costs a call nor fails the
    page.

    Args:
        relation: The GenericForeignKey field.
        path: ORM path of the field from the root model.
        info: Current request's resolve information.
        alias: Database alias of the parent queryset.
        members: Models a typed union can return, or None for a flat field.

    Returns:
        A generic prefetch storing the visible target under a dedicated
        attribute, or None when no type scopes (or the scopes cannot be batched).
    """
    from django.contrib.contenttypes.prefetch import GenericPrefetch

    registry = _gfk_registry(info)
    if registry is None:
        return None
    querysets: list[QuerySet] = []
    seen: set[Any] = set()
    for output_type in registry.output_types():
        if not has_object_type_queryset_override(output_type):
            continue
        model = output_type._meta.model
        if members is not None and model not in members:
            continue
        content_type = _content_type_or_none(
            model, for_concrete_model=relation.for_concrete_model
        )
        if content_type is None:
            continue
        # Django filters each queryset by key and forbids two per content type,
        # so a duplicated scope resolves per row instead.
        if content_type.pk in seen:
            return None
        seen.add(content_type.pk)

        def build(model: type[Model] = model, output_type: Any = output_type) -> Any:
            """Run the type's hook for a content type that is present.

            Args:
                model: Target model.
                output_type: Registered output type scoping the model.

            Returns:
                The scoped queryset; a sliced scope becomes a pk subquery,
                since Django cannot filter a sliced queryset by key.
            """
            scoped = _scoped_gfk_queryset(model, output_type, info, alias)
            if scoped.query.is_sliced:
                return model._default_manager.db_manager(alias).filter(
                    pk__in=Subquery(scoped.values("pk"))
                )
            return scoped

        placeholder = _LazyScopedQuerySet(model=model, using=alias)
        placeholder._gqx_build = build
        querysets.append(placeholder)
    if not querysets:
        return None
    return GenericPrefetch(path, querysets, to_attr=f"_gqx_scoped_{relation.name}")


def _scoped_fk_prefetches(
    gql_type: GraphQLObjectType | None,
    model: type[Model],
    selection_set: SelectionSetNode | None,
    info: GraphQLResolveInfo,
    *,
    alias: str,
    prefix: str = "",
    found: dict[str, Prefetch] | None = None,
    visited: set[tuple[int, int, str]] | None = None,
    _fmap_cache: dict[tuple[int, str], Any] | None = None,
) -> dict[str, Prefetch]:
    """Plan batched scoped to-one reads for selected automatic relation fields.

    Args:
        gql_type: GraphQL type containing the selected fields.
        model: Django model represented at this selection level.
        selection_set: Selected fields, including applicable fragments.
        info: Current request's resolve information.
        alias: Database alias of the parent queryset.
        prefix: ORM path to the current model.
        found: Prefetches already planned for this request.
        visited: Selection contexts already traversed.
        _fmap_cache: Request-local Django field map cache.

    Returns:
        Prefetches keyed by ORM path, each storing a scoped to-one target.
    """
    from django.db.models import ForeignKey, OneToOneRel

    from .core.compat import _gdx_graphene_type

    if found is None:
        found = {}
    if visited is None:
        visited = set()
    if gql_type is None or selection_set is None:
        return found
    key = (id(gql_type), id(selection_set), prefix)
    if key in visited:
        return found
    if not _within_work_budget(_fmap_cache, "scoped_fk", model):
        return found
    visited.add(key)
    relations = _relation_field_map(model, _fmap_cache)
    for node in _iter_unique_promotion_fields(
        selection_set,
        gql_type,
        info.schema,
        info.fragments,
        info.variable_values,
    ):
        field_def = gql_type.fields.get(node.name.value)
        if field_def is None or node.selection_set is None:
            continue
        relation = relations.get(node.name.value)
        if relation is None:
            relation = relations.get(to_snake_case(node.name.value))
        if isinstance(relation, _generic_foreign_key_type()):
            if getattr(field_def.resolve, "_gqx_automatic_gfk", False):
                gfk_type = get_named_type(field_def.type)
                members = (
                    {
                        _gdx_graphene_type(member)._meta.model
                        for member in gfk_type.types
                    }
                    if isinstance(gfk_type, GraphQLUnionType)
                    else None
                )
                gfk_prefetch = _scoped_gfk_prefetch(
                    relation, prefix + relation.name, info, alias, members
                )
                if gfk_prefetch is not None:
                    found.setdefault(prefix + relation.name, gfk_prefetch)
            continue
        child = get_named_type(field_def.type)
        if not isinstance(child, GraphQLObjectType):
            continue
        next_model = model
        next_prefix = prefix
        if relation is not None:
            optimization = _relation_optimization(relation)
            if optimization is not None:
                _, accessor = optimization
                next_model = relation.related_model
                if next_model is None:
                    continue
                path = prefix + accessor
                next_prefix = path + LOOKUP_SEP
                if (
                    isinstance(relation, ForeignKey)
                    and getattr(field_def.resolve, "_gqx_automatic_fk", False)
                ) or (
                    isinstance(relation, OneToOneRel)
                    and getattr(field_def.resolve, "_gqx_automatic_reverse_o2o", False)
                ):
                    target_type = _gdx_graphene_type(child)
                    if has_object_type_queryset_override(target_type):
                        queryset = next_model._default_manager.db_manager(alias).all()
                        queryset = apply_object_type_get_queryset(
                            queryset, target_type, info
                        )
                        found.setdefault(
                            path,
                            Prefetch(
                                path,
                                queryset=queryset,
                                to_attr=f"_gqx_scoped_{accessor}",
                            ),
                        )
        _scoped_fk_prefetches(
            child,
            next_model,
            node.selection_set,
            info,
            alias=alias,
            prefix=next_prefix,
            found=found,
            visited=visited,
            _fmap_cache=_fmap_cache,
        )
    return found


def _apply_optimizations(
    base: QuerySet,
    model: type[Model],
    info: GraphQLResolveInfo,
    kwargs: dict[str, Any],
    custom_used: bool,
) -> QuerySet:
    """Apply select_related, prefetch_related and .only() to *base*.

    This helper is extracted from queryset_factory so that the optional
    OPTIMIZER_SAFE_MODE try/except boundary can wrap the entire block in
    one place without duplication.

    Args:
        base: The starting queryset.
        model: The Django model class for base.
        info: The GraphQL resolve info for the current field.
        kwargs: The resolver arguments, used to seed relation joins.
        custom_used: Whether a custom resolver already supplied base.

    Returns:
        The optimized queryset (may be the same object or a new one).
    """
    # Request-scoped field-map cache — one dict per optimizer invocation,
    # threaded through all walkers so each (model, map-kind) pair calls
    # _meta.get_fields() at most once regardless of how many call-sites
    # inspect the same model's field map.
    _fmap_cache: dict[tuple[int, str], Any] = {_WORK_KEY: _request_work(info)}

    # GraphQL types expose the source class on
    # ``extensions['gdx']._meta.graphene_type``. ``_gdx_graphene_type`` reads it
    # so the GAP-5 root identity and the AnnotatedField select->prefetch
    # promotion detection both fire.
    from django_graphex.core.compat import _gdx_graphene_type

    relation_map = _relation_field_map(model, _fmap_cache)
    select_related: list[str] = []
    prefetch_related: list[str] = []

    # Filter kwargs that traverse relations (e.g. ``author__name``) also seed
    # the joins so filtering does not trigger extra queries.
    for key in kwargs.keys():
        head = key.split(LOOKUP_SEP, 1)[0]
        related_field = relation_map.get(
            head, relation_map.get(to_snake_case(head), None)
        )
        if related_field is not None:
            optimization = _relation_optimization(related_field)
            if optimization is not None:  # pragma: no branch
                kind, orm_name = optimization
                target = select_related if kind == "select" else prefetch_related
                if orm_name not in target:
                    target.append(orm_name)

    # GAP-5: resolve the root GraphQL type name so the inline-fragment guard can
    # skip fragments targeting a different concrete type.
    #
    # The name is a valid row identity ONLY for a FLAT object return (the rows
    # ARE the named type).  A DjangoListObjectType WRAPPER return exposes a
    # ``results`` field whose INNER type is the real row type; the wrapper name
    # would then wrongly reject a legitimate ``... on <ItemType>`` fragment
    # placed inside ``results``.  So we trust the name only when the named type
    # is NOT a list wrapper.  Otherwise leave it None -> model-only identity ->
    # the guard never skips (preserving today's transparent descent).
    root_type_name: str | None = None
    _root_named = get_named_type(info.return_type)
    if isinstance(_root_named, GraphQLObjectType):
        _root_graphene = _gdx_graphene_type(_root_named)
        _root_meta = (
            getattr(_root_graphene, "_meta", None)
            if _root_graphene is not None
            else None
        )
        # Detect the list wrapper via its CONFIGURED results field name, not a
        # hardcoded "results" literal.  A DjangoListObjectType may set a custom
        # ``Meta.results_field_name`` (e.g. "items"); its ``_meta`` carries that
        # name (defaults to "results"), while a flat DjangoObjectType leaves it
        # None.  Mirrors utils.py:1759 / utils.py:1915-1918.  If we mis-classify
        # a custom-named wrapper as a flat type, its wrapper GraphQL name leaks
        # into the row selection and wrongly skips a legitimate
        # ``... on <ItemType>`` fragment inside the results field (silent N+1).
        _results_name = (
            getattr(_root_meta, "results_field_name", None)
            if _root_meta is not None
            else None
        )
        _root_fields = getattr(_root_named, "fields", {})
        _is_list_wrapper = (
            _results_name is not None and _results_name in _root_fields
        ) or ("results" in _root_fields)
        if (
            not _is_list_wrapper
            and _root_meta is not None
            and getattr(_root_meta, "model", None) is model
        ):
            root_type_name = getattr(_root_meta, "name", None)

    fields_asts = info.field_nodes
    root_selection_set = _root_selection_set(fields_asts)
    if root_selection_set is not None:
        recursive_params(
            root_selection_set,
            info.fragments,
            relation_map,
            select_related,
            prefetch_related,
            current_type_name=root_type_name,
            current_model=model,
            variable_values=info.variable_values or {},
            _fmap_cache=_fmap_cache,
        )

    # --- Phase-d §3: collect AnnotatedField annotations ----------------------
    root_annotations: dict = {}
    root_aliases: dict = {}
    root_annotated_names: set = set()
    if (
        graphql_api_settings.OPTIMIZE_ANNOTATED_FIELDS
        and root_selection_set is not None
    ):
        try:
            root_annotations, root_aliases, root_annotated_names = (
                _collect_annotated_fields(
                    info, _fmap_cache=_fmap_cache, root_selection_set=root_selection_set
                )
            )
        except Exception as exc:  # noqa: BLE001 — degrade: skip annotation
            logging.getLogger("django_graphex.utils").warning(
                "AnnotatedField collection failed for %s; skipping annotation "
                "injection. %r",
                model.__name__,
                exc,
            )
            root_annotations, root_aliases, root_annotated_names = {}, {}, set()

    # --- Phase-d §5: SELECT→PREFETCH promotion --------------------------------
    # A relation currently in select_related whose child sub-selection contains
    # an AnnotatedField MUST be promoted to prefetch_related, because annotations
    # cannot be pushed through SQL JOINs.
    # Promotion runs BEFORE the prefix-drop so that promoted heads re-seed the
    # drop and orphaned grandchild select_related paths are correctly stripped.
    annotated_promotions: set[str] = set()
    if (
        graphql_api_settings.OPTIMIZE_ANNOTATED_FIELDS
        and select_related
        and root_selection_set is not None
    ):
        # Detect promotions: walk selection set, check each select relation's
        # sub-selection for AnnotatedFields on child types.
        # Gate does NOT require root_annotated_names — only the child may have
        # AnnotatedFields (e.g. Post has none, but Author.post_count does).
        return_type = get_named_type(info.return_type)
        if isinstance(return_type, GraphQLObjectType):

            def _detect_promotions(
                gql_t: Any,
                graphene_t: Any,
                sel_set: Any,
                depth: int = 0,
                prefix: str = "",
            ) -> None:
                """Detect select_related paths that have an AnnotatedField child.

                Recurses into every select_related sub-selection, carrying the
                dotted ORM prefix so a deeper hop is matched against the
                SAME lookup recursive_params emitted (e.g. post__author,
                not author).  Without the descent an AnnotatedField two or
                more forward-FK hops down is never promoted and resolves null.
                """
                if sel_set is None or depth > 3:
                    return
                from .fields import AnnotatedField  # noqa: PLC0415

                current_rel_map = (
                    _relation_field_map(
                        getattr(getattr(graphene_t, "_meta", None), "model", None)
                        or object,
                        _fmap_cache,
                    )
                    if getattr(graphene_t, "_meta", None)
                    and getattr(graphene_t._meta, "model", None)
                    else {}
                )

                for fnode in _iter_unique_promotion_fields(
                    sel_set, gql_t, info.schema, info.fragments, info.variable_values
                ):
                    fname = fnode.name.value
                    fsnake = to_snake_case(fname)
                    fsub = getattr(fnode, "selection_set", None)
                    if fsub is None:
                        continue
                    # Is this a select_related field?
                    rel_f = current_rel_map.get(fname, current_rel_map.get(fsnake))
                    if rel_f is None:
                        continue
                    opt = _relation_optimization(rel_f)
                    if opt is None or opt[0] != "select":
                        continue
                    lookup = prefix + opt[1]
                    # Check if sub-selection has any AnnotatedField.
                    sub_meta_fields: dict = {}
                    sub_gql = None
                    sub_graphene = None
                    if gql_t is not None:
                        fdef = gql_t.fields.get(fname)
                        if fdef is not None:
                            sub_gql = get_named_type(fdef.type)
                            sub_gql = (
                                sub_gql
                                if isinstance(sub_gql, GraphQLObjectType)
                                else None
                            )
                            sub_graphene = (
                                _gdx_graphene_type(sub_gql)
                                if sub_gql is not None
                                else None
                            )
                            if sub_graphene is not None:
                                sub_meta_fields = (
                                    getattr(
                                        getattr(sub_graphene, "_meta", None),
                                        "fields",
                                        None,
                                    )
                                    or {}
                                )
                    for sel in _iter_unique_promotion_fields(
                        fsub, sub_gql, info.schema, info.fragments, info.variable_values
                    ):
                        sname = sel.name.value
                        ssnake = to_snake_case(sname)
                        if isinstance(
                            sub_meta_fields.get(sname) or sub_meta_fields.get(ssnake),
                            AnnotatedField,
                        ):
                            if lookup in select_related:
                                annotated_promotions.add(lookup)
                            break

                    # Descend: the AnnotatedField may sit further down the
                    # select_related chain (e.g. "post { author { count } }").
                    if sub_graphene is not None:
                        _detect_promotions(
                            sub_gql,
                            sub_graphene,
                            fsub,
                            depth + 1,
                            lookup + LOOKUP_SEP,
                        )

            # Walk the merged root selection set for promotion detection.
            root_graphene_type = _gdx_graphene_type(return_type)
            if root_graphene_type is not None:
                _detect_promotions(return_type, root_graphene_type, root_selection_set)
                # Also walk through wrapper field (results).
                if root_selection_set:
                    for fnode in _iter_unique_promotion_fields(
                        root_selection_set,
                        return_type,
                        info.schema,
                        info.fragments,
                        info.variable_values,
                    ):
                        fname = fnode.name.value
                        fsub = getattr(fnode, "selection_set", None)
                        if fsub is None or fname.lower() in _PLUMBING_FIELDS:
                            continue
                        fdef = return_type.fields.get(fname)
                        if fdef is None:
                            continue
                        sub_gql = get_named_type(fdef.type)
                        if not isinstance(sub_gql, GraphQLObjectType):
                            continue
                        sub_graphene = _gdx_graphene_type(sub_gql)
                        if sub_graphene is not None:
                            _detect_promotions(sub_gql, sub_graphene, fsub)

            for promoted in annotated_promotions:
                if promoted in select_related:
                    select_related.remove(promoted)
                if promoted not in prefetch_related:
                    prefetch_related.append(promoted)

    # Drop any select_related path that crosses a prefetch boundary.
    # recursive_params descends unconditionally into ALL sub-selections, so a
    # query like "allAuthors { posts { category { title } } }" produces BOTH
    # "posts" in prefetch_related AND "posts__category" in select_related.
    # Applying select_related("posts__category") to the Author queryset raises
    # "Invalid field name(s) given in select_related: 'posts'" because "posts"
    # is a reverse FK (prefetch-only).  Phase B handles these sub-select_related
    # paths at the child-queryset level via _compute_child_only's child_select
    # derivation.  Safe to drop them here.
    if prefetch_related and select_related:
        prefetch_prefixes = {p + LOOKUP_SEP for p in prefetch_related}
        select_related = [
            sr
            for sr in select_related
            if not any(sr.startswith(pfx) for pfx in prefetch_prefixes)
        ]

    # Filtered nested lists are fetched once for all parents via a filtered
    # Prefetch. Anything prefetched *under* a filtered lookup is re-rooted into
    # that Prefetch's own queryset (Django forbids the same lookup with two
    # different querysets), which also optimizes the deeper level.
    # build_filtered_prefetches returns (filtered_prefetches, hook_map,
    # unsafe_lookups).
    if root_selection_set is not None:
        filtered_prefetches, hook_map, unsafe_lookups = build_filtered_prefetches(
            info,
            _fmap_cache=_fmap_cache,
            root_selection_set=root_selection_set,
            source_alias=base.db,
        )
    else:
        filtered_prefetches, hook_map, unsafe_lookups = [], {}, set()
    scoped_fks = _scoped_fk_prefetches(
        _root_named if isinstance(_root_named, GraphQLObjectType) else None,
        model,
        root_selection_set,
        info,
        alias=base.db,
        _fmap_cache=_fmap_cache,
    )
    if scoped_fks:
        # A joined FK cache is not a scoped destination read. The scoped
        # Prefetch stores its result separately and replaces that join path.
        select_related = [
            path
            for path in select_related
            if not any(
                path == scoped or path.startswith(scoped + LOOKUP_SEP)
                for scoped in scoped_fks
            )
        ]
        # A scoped generic prefetch supersedes the optimizer's own lookup of
        # the same GenericForeignKey, which would load the unscoped targets.
        scoped_gfks = {
            path for path, pf in scoped_fks.items() if hasattr(pf, "querysets")
        }
        prefetch_related = [
            lk for lk in prefetch_related if _prefetch_through(lk) not in scoped_gfks
        ]
        filtered_prefetches.extend(scoped_fks.values())
    # A lookup whose selections disagree about their filter must not be cached
    # at all: the plain prefetch (and anything under it, which would populate
    # the same cache) is dropped so every selection resolves per parent.
    if unsafe_lookups:
        prefetch_related = [
            lk
            for lk in prefetch_related
            if not any(
                lk == unsafe or lk.startswith(unsafe + LOOKUP_SEP)
                for unsafe in unsafe_lookups
            )
        ]
    prefetch_related, filtered_prefetches = _merge_filtered_prefetches(
        prefetch_related, filtered_prefetches, hook_map=hook_map, info=info
    )

    # Phase B + Phase-d §6: narrow each top_plain prefetch string to a
    # Prefetch(…).only(…) and/or .annotate(…).
    # Gate fires when EITHER OPTIMIZE_ONLY_FIELDS or OPTIMIZE_ANNOTATED_FIELDS
    # is on so that child annotations work even when column narrowing is off.
    # STRICTLY AFTER _merge_filtered_prefetches (REQ-B5).
    root_return_gql = get_named_type(info.return_type) if root_selection_set else None
    root_return_gql = (
        root_return_gql if isinstance(root_return_gql, GraphQLObjectType) else None
    )
    if (
        (
            graphql_api_settings.OPTIMIZE_ONLY_FIELDS
            or graphql_api_settings.OPTIMIZE_ANNOTATED_FIELDS
        )
        and not custom_used
        and root_selection_set is not None
        and prefetch_related
    ):
        only_map = _collect_prefetch_only_sets(
            model,
            root_selection_set,
            info.fragments,
            gql_type=root_return_gql,
            promoted_lookups=frozenset(annotated_promotions)
            if annotated_promotions
            else None,
            # ``getattr`` (not ``info.schema``) so a minimal/fake info without a
            # ``schema`` attribute degrades to the full-load GFK path (schema is
            # None -> the GFK-union branch ``continue``s) instead of raising.
            schema=getattr(info, "schema", None),
            fmap_cache=_fmap_cache,
        )
        if only_map:
            prefetch_related = [
                _narrow_plain_prefetch(model, lk, only_map, fmap_cache=_fmap_cache)
                for lk in prefetch_related
            ]

    # Phase E AC2b SITE A: apply optimize_<field> hooks to unfiltered top-level
    # plain prefetches.  This block is INDEPENDENT of the only/annotated gate
    # (AC11): the hook fires regardless of OPTIMIZE_ONLY_FIELDS /
    # OPTIMIZE_ANNOTATED_FIELDS / custom_used.  Guarded by ``if hook_map:``
    # only.  Runs AFTER _narrow_plain_prefetch (Phase B .only() + Phase D
    # annotations already present) and BEFORE base.prefetch_related().
    if hook_map:
        prefetch_related = [
            _apply_plain_hook(model, item, hook_map, info) for item in prefetch_related
        ]

    if select_related:
        base = base.select_related(*select_related)
    if prefetch_related or filtered_prefetches:
        base = _drop_superseded_prefetches(
            base, [*prefetch_related, *filtered_prefetches]
        )
    if prefetch_related:
        base = base.prefetch_related(*prefetch_related)
    if filtered_prefetches:
        base = base.prefetch_related(*filtered_prefetches)

    # --- #64: annotate parent rows with a Subquery count for each window-sliced
    # nested list so that list_resolver can read the total in memory even when the
    # window-sliced page is empty (offset-beyond-end or zero-child parent).
    # Each window Prefetch that fired build_window_prefetch carries three attrs:
    #   _gqx_cnt_qs       — filtered (but un-windowed) child queryset
    #   _gqx_cnt_fk_attname — e.g. "author_id"
    #   _gqx_cnt_parent_attname — parent column the FK targets, e.g. "id"
    #   _gqx_cnt_attr     — annotation key on the parent, e.g. "_gqx_cnt_posts"
    # We build a Subquery(Count) per nested-list and annotate the parent QS.
    # This is ONLY for top-level filtered_prefetches (window path only emits at
    # the root level; deeper window prefetches are re-rooted into parent
    # querysets by _merge_filtered_prefetches and are unreachable here).
    _window_cnt_annotations: dict[str, Any] = {}
    for _pf in filtered_prefetches:
        _cnt_qs = getattr(_pf, "_gqx_cnt_qs", None)
        _cnt_fk = getattr(_pf, "_gqx_cnt_fk_attname", None)
        _cnt_attr = getattr(_pf, "_gqx_cnt_attr", None)
        # Parent column the child FK stores: the pk unless the FK has to_field.
        _cnt_parent = getattr(_pf, "_gqx_cnt_parent_attname", "pk")
        if _cnt_qs is not None and _cnt_fk is not None and _cnt_attr is not None:
            from django.db.models import (
                Count as _Count,
            )  # noqa: PLC0415
            from django.db.models import (
                OuterRef as _OuterRef,
            )
            from django.db.models import (
                Subquery as _Subquery,
            )

            _sq = _Subquery(
                _cnt_qs.filter(**{_cnt_fk: _OuterRef(_cnt_parent)})
                .order_by()
                .values(_cnt_fk)
                .annotate(_n=_Count("pk"))
                .values("_n")[:1]
            )
            _window_cnt_annotations[_cnt_attr] = _sq
    if _window_cnt_annotations:
        try:
            base = base.annotate(**_window_cnt_annotations)
        except Exception as _exc:  # noqa: BLE001 — degrade gracefully; list_resolver falls back to count()
            logging.getLogger("django_graphex.utils").debug(
                "Window count annotation failed for %s; empty-page totalCount will "
                "fall back to per-parent count(). %r",
                model.__name__,
                _exc,
            )

    if (
        graphql_api_settings.OPTIMIZE_ONLY_FIELDS
        and not custom_used
        and root_selection_set is not None
    ):
        only_fields = _collect_only_fields(
            model,
            root_selection_set,
            info.fragments,
            annotated_names=root_annotated_names,
            current_type_name=root_type_name,
            variable_values=info.variable_values or {},
            _fmap_cache=_fmap_cache,
        )
        if only_fields:  # pragma: no branch
            base = base.only(*only_fields)

    # --- Phase-d §3: inject root annotations AFTER .only() to avoid FieldError -
    if root_annotations or root_aliases:
        try:
            if root_aliases:
                base = base.alias(**root_aliases)
            if root_annotations:
                base = base.annotate(**root_annotations)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger("django_graphex.utils").warning(
                "AnnotatedField injection failed for %s; serving without "
                "annotation. %r",
                model.__name__,
                exc,
            )

    return base


def apply_object_type_get_queryset(
    queryset: QuerySet, output_type: Any, info: GraphQLResolveInfo
) -> QuerySet:
    """Apply a "DjangoObjectType.get_queryset" row-level scope to a queryset.

    The choke point for the per-request scoping hook on queryset-based reads.
    It also scopes a generated mutation's destination FK/M2M ID link before
    persistence. Root, declared nested, automatic FK/reverse-FK and automatic
    OneToOne output paths call it before serving rows. M2M output traversal,
    custom resolvers, and joined filters are separate paths; this function
    does not establish a global row-level security policy.

    The sentinel "_dgx_has_object_type_get_queryset" is set on
    "DjangoObjectType" and inherited by every plain subclass; it is NOT present
    on "DjangoModelType" (separate hierarchy, whose own hook runs at the
    CRUD-method level), so the check guards against calling the wrong contract.

    Args:
        queryset: The queryset to scope.
        output_type: The "DjangoObjectType" subclass whose hook should run, or
            None to skip the hook.
        info: The GraphQL resolve info for the current field.

    Returns:
        The scoped queryset, or the input unchanged when no hook applies.

    Raises:
        TypeError: If the hook returns anything other than a "QuerySet". The
            scope cannot be honoured in that case, so the request is denied
            instead of silently serving unscoped rows.
    """
    if output_type is None or not getattr(
        output_type, "_dgx_has_object_type_get_queryset", False
    ):
        return queryset

    hooked = output_type.get_queryset(queryset, info)
    if not isinstance(hooked, QuerySet):
        raise TypeError(
            f"{output_type.__name__}.get_queryset must return a QuerySet, got "
            f"{type(hooked).__name__}. Returning anything else would serve "
            f"unscoped rows."
        )
    return hooked


def has_object_type_queryset_override(output_type: Any) -> bool:
    """Report whether an output type defines a non-default row scope.

    Args:
        output_type: Candidate Django object output type.

    Returns:
        Whether the type overrides the default no-op queryset hook.
    """
    if output_type is None or not getattr(
        output_type, "_dgx_has_object_type_get_queryset", False
    ):
        return False
    from .types import DjangoObjectType

    return (
        output_type.get_queryset.__func__ is not DjangoObjectType.get_queryset.__func__
    )


def queryset_factory(
    manager: Any,
    root: Any,
    info: GraphQLResolveInfo,
    *,
    output_type: Any = None,
    **kwargs: Any,
) -> QuerySet:
    """Build a queryset optimized for the requested GraphQL selection.

    This applies nested "select_related" / "prefetch_related" (eliminating the
    N+1 problem for related objects) and, when "OPTIMIZE_ONLY_FIELDS" is on, a
    conservative ".only()" column projection. It honors a custom
    "resolve_<field>" that returns a QuerySet. Behavior is controlled by the
    "OPTIMIZE_QUERYSET" and "OPTIMIZE_ONLY_FIELDS" settings.

    When "output_type" is a "DjangoObjectType" subclass (detected via the
    "_dgx_has_object_type_get_queryset" sentinel), its
    "get_queryset(queryset, info)" override is called AFTER the base queryset
    is built and BEFORE the optimizer runs, so
    "select_related"/"prefetch_related" are applied on top of the
    already-narrowed queryset. "DjangoModelType" does NOT have this sentinel
    and is therefore unaffected (its own "get_queryset" / "filter_queryset"
    path is invoked earlier, at the CRUD-method level in "types.py").

    Args:
        manager: A Django model, manager, or queryset to start from.
        root: The root value passed to the resolver.
        info: The GraphQL resolve info for the current field.
        output_type: Optional "DjangoObjectType" subclass whose "get_queryset"
            hook should be applied before the optimizer. Pass None (the
            default) to skip the hook.
        **kwargs: The resolver arguments, used to seed relation joins.

    Returns:
        queryset: The optimized queryset.
    """
    base = _get_queryset(manager)
    model = base.model

    custom_used = False
    custom_resolver = _get_custom_resolver(info)
    if custom_resolver is not None:
        produced = custom_resolver(root, info, **kwargs)
        if isinstance(produced, QuerySet):
            base = produced
            model = base.model
            custom_used = True

    # --- DjangoObjectType.get_queryset hook -----------------------------------
    # Apply the per-request scoping hook if the output type declares it.
    base = apply_object_type_get_queryset(base, output_type, info)
    model = base.model
    # -------------------------------------------------------------------------

    work = _request_work(info)
    if graphql_api_settings.OPTIMIZE_QUERYSET and not work["exhausted"]:
        if graphql_api_settings.OPTIMIZER_SAFE_MODE:
            try:
                optimized = _apply_optimizations(base, model, info, kwargs, custom_used)
            except Exception as exc:  # noqa: BLE001 - intentional broad degrade guard
                logging.getLogger("django_graphex.utils").warning(
                    "Queryset optimization failed for %s; serving un-optimized "
                    "queryset (OPTIMIZER_SAFE_MODE). %r",
                    model.__name__,
                    exc,
                )
                return base
        else:
            optimized = _apply_optimizations(base, model, info, kwargs, custom_used)
        # A walker that ran out of budget leaves a partial plan whose pieces
        # disagree (the plain prefetch survives while the filtered prefetch
        # carrying ordering, limit and offset is dropped), so a truncated plan
        # is discarded whole and the field resolves exactly as unoptimized.
        if not work["exhausted"]:
            return _get_queryset(optimized)

    root_type = get_named_type(info.return_type)
    scoped_fks = _scoped_fk_prefetches(
        root_type if isinstance(root_type, GraphQLObjectType) else None,
        model,
        _root_selection_set(info.field_nodes),
        info,
        alias=base.db,
        _fmap_cache={_WORK_KEY: work},
    )
    if scoped_fks:
        prefetches = list(scoped_fks.values())
        base = _drop_superseded_prefetches(base, prefetches)
        base = base.prefetch_related(*prefetches)
    return base


def parse_validation_exc(validation_exc: Any) -> list[dict[str, Any]]:
    """Parse a Django validation exception into a structured error list.

    Args:
        validation_exc: The Django validation exception to parse.

    Returns:
        A list of "{field, messages}" dictionaries, one per error.
    """
    errors_list = []
    for key, value in validation_exc.error_dict.items():
        for exc in value:
            errors_list.append({"field": key, "messages": exc.messages})

    return errors_list
