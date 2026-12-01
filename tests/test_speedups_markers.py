"""Opt-in graphql-core-speedups markers on plain-read resolvers and the view hook.

django-graphex never imports graphql-core-speedups. It only sets the documented
"__graphql_speedups__" attribute on closures whose behaviour is exactly the
promised read, so an executor that understands the marker may skip them.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from django.db import models
from django.test import RequestFactory
from graphql import (
    GraphQLField,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
    execute,
    get_named_type,
    parse,
)
from graphql.pyutils import is_awaitable

from django_graphex import views
from django_graphex.core import ObjectType
from django_graphex.core.compiler import _reset_cache, compile_schema
from django_graphex.core.ir import FieldSpec, TypeRef, TypeSpec
from django_graphex.core.output_compiler import _to_graphql_field
from django_graphex.core.permission_signature_cache import pruned_schema_for
from django_graphex.fields import DjangoFilterListField
from django_graphex.registry import Registry, get_global_registry
from django_graphex.schema import DjangoGraphQLSchema
from django_graphex.types import DjangoModelType, DjangoObjectType
from django_graphex.views import GraphQLView
from tests._schema_isolation import isolated_default_pair, isolated_pair
from tests.core.test_output_compiler_coverage import (
    StubRegistry,
    _FakeArrayField,
    _FakeRangeField,
)
from tests.models import Author, ScalarKindsModel


def _attr(name: str) -> tuple[str, str, str]:
    """Return the resolver marker for one Python attribute name.

    Args:
        name: The snake_case attribute the resolver reads.

    Returns:
        The exact marker tuple.
    """
    return ("attr", name, "dict_or_getattr_none")


class _MarkerChoiceModel(models.Model):
    """Unbound model carrying a multi-word choices field."""

    ticket_status = models.CharField(max_length=1, choices=[("a", "A"), ("b", "B")])

    class Meta:
        """Register under the shared test app label without a table."""

        app_label = "tests"


class _HStoreStub(models.Field):
    """psycopg-free stand-in for a PostgreSQL HStoreField."""

    def get_internal_type(self) -> str:
        """Report the supported PostgreSQL field identity.

        Returns:
            The internal field name the output compiler dispatches on.
        """
        return "HStoreField"


def _marker_of(field: models.Field) -> Any:
    """Compile one model field and return its resolver's marker.

    Args:
        field: A Django field with a name set.

    Returns:
        The resolver's "__graphql_speedups__" or None when absent.
    """
    compiled = _to_graphql_field(field, StubRegistry(), get_global_registry())
    (gql_field,) = compiled.values()
    return getattr(gql_field.resolve, "__graphql_speedups__", None)


def test_choices_enum_resolver_is_marked() -> None:
    """A multi-word choices field is marked with its snake_case name.

    This test fails if that contract regresses.
    """
    field = _MarkerChoiceModel._meta.get_field("ticket_status")
    assert _marker_of(field) == _attr("ticket_status")


def test_scalar_resolver_is_marked_with_snake_name() -> None:
    """A plain multi-word scalar reads its Python name, not the camelCase name.

    This test fails if that contract regresses.
    """
    assert _marker_of(models.IntegerField(name="view_count")) == _attr("view_count")


def test_array_range_and_hstore_resolvers_are_marked() -> None:
    """The PostgreSQL kinds mark their plain reads too.

    This test fails if that contract regresses.
    """
    array = _FakeArrayField(models.CharField(max_length=5), name="tag_list")
    range_ = _FakeRangeField(name="seat_range")
    hstore = _HStoreStub(name="extra_labels", null=True)
    assert _marker_of(array) == _attr("tag_list")
    assert _marker_of(range_) == _attr("seat_range")
    assert _marker_of(hstore) == _attr("extra_labels")


def test_value_transforming_resolvers_are_not_marked() -> None:
    """Duration and Binary transform values, so they never claim a plain read.

    This test fails if that contract regresses.
    """
    assert _marker_of(models.DurationField(name="run_time", null=True)) is None
    assert _marker_of(models.BinaryField(name="raw_blob", null=True)) is None


def test_range_bounds_are_not_marked() -> None:
    """Range lower/upper bound resolvers convert values and stay unmarked.

    This test fails if that contract regresses.
    """
    composite = _to_graphql_field(
        _FakeRangeField(name="seat_range"), StubRegistry(), None
    )["seatRange"]
    bounds = composite.type.fields
    assert {
        name: getattr(f.resolve, "__graphql_speedups__", None)
        for name, f in bounds.items()
    } == {name: None for name in bounds}


def test_snake_key_default_resolver_marked_but_custom_one_is_not() -> None:
    """The compiler marks its own default closure and never a user resolver.

    This test fails if that contract regresses.
    """
    _reset_cache()
    custom = lambda *_: "x"  # noqa: E731
    spec = TypeSpec(
        name="MarkerQuery",
        fields=(
            FieldSpec(name="created_at", type=TypeRef(name="String")),
            FieldSpec(name="made_by", type=TypeRef(name="String"), resolver=custom),
        ),
    )
    fields = compile_schema(types=[spec], enums=[], query=spec).query_type.fields
    assert fields["createdAt"].resolve.__graphql_speedups__ == _attr("created_at")
    assert fields["madeBy"].resolve is custom
    assert not hasattr(custom, "__graphql_speedups__")


def _fk_schema(scoped: bool) -> DjangoGraphQLSchema:
    """Build a pair-local schema whose "author" FK target may override "get_queryset".

    Args:
        scoped: Whether the FK target type overrides "get_queryset".

    Returns:
        A schema over ScalarKindsModel rows with a forward "author" FK.
    """
    registry_ = Registry()

    class AuthorType(DjangoObjectType):
        """FK target, scoped or not."""

        class Meta:
            """Bind to Author in the pair-local registry."""

            model = Author
            registry = registry_
            only_fields = ("id", "name")

    if scoped:

        @classmethod  # type: ignore[misc]
        def get_queryset(cls: Any, queryset: Any, info: Any) -> Any:
            """Hide every author.

            Args:
                cls: The type.
                queryset: Candidate rows.
                info: Resolve info.

            Returns:
                An empty queryset.
            """
            return queryset.none()

        AuthorType.get_queryset = get_queryset

    class KindType(DjangoObjectType):
        """Row type with the forward FK."""

        class Meta:
            """Bind to ScalarKindsModel in the pair-local registry."""

            model = ScalarKindsModel
            registry = registry_
            only_fields = ("id", "char", "author")

    class Query(ObjectType):
        """Root listing the rows."""

        kinds = DjangoFilterListField(KindType)

    return DjangoGraphQLSchema(query=Query, registries=isolated_pair(registry_))


@pytest.fixture
def kinds_schema() -> Iterator[DjangoGraphQLSchema]:
    """Build an isolated schema over ScalarKindsModel and Author.

    Yields:
        A schema whose root lists ScalarKindsModel rows.
    """
    with isolated_default_pair():

        class KindsType(DjangoModelType):
            """Model type with scalars, Duration, Binary and a FK."""

            class Meta:
                """Bind to ScalarKindsModel."""

                model = ScalarKindsModel

        class AuthorType(DjangoModelType):
            """Model type with a reverse list relation."""

            class Meta:
                """Bind to Author."""

                model = Author

        class Query(ObjectType):
            """Root exposing both types."""

            kinds = KindsType.ListField()
            authors = AuthorType.ListField()

        yield DjangoGraphQLSchema(query=Query)


def _marker(gql_type: Any, name: str) -> Any:
    """Return a field resolver's marker, or None when absent.

    Args:
        gql_type: A GraphQL object type.
        name: The field name.

    Returns:
        The marker tuple or None.
    """
    return getattr(gql_type.fields[name].resolve, "__graphql_speedups__", None)


def _row_type(schema: GraphQLSchema, root: str) -> Any:
    """Return the row object type behind a root list field.

    Args:
        schema: The schema.
        root: The root field name.

    Returns:
        The element object type (through the results container if present).
    """
    named = get_named_type(schema.query_type.fields[root].type)
    if "results" in named.fields:
        named = get_named_type(named.fields["results"].type)
    return named


def test_compiled_model_type_marks_only_plain_reads(
    kinds_schema: DjangoGraphQLSchema,
) -> None:
    """Scalars and a plain forward FK carry the marker; Duration, Binary and lists do not.

    Args:
        kinds_schema: The isolated schema under test.
    """
    kinds = _row_type(kinds_schema.graphql_schema, "kinds")
    assert _marker(kinds, "bigInteger") == _attr("big_integer")
    assert _marker(kinds, "uuidField") == _attr("uuid_field")
    assert _marker(kinds, "duration") is None
    assert _marker(kinds, "binary") is None
    assert _marker(kinds, "author") == _attr("author")
    authors = _row_type(kinds_schema.graphql_schema, "authors")
    relation_lists = [n for n, f in authors.fields.items() if "scalarKinds" in n]
    assert relation_lists
    assert all(_marker(authors, n) is None for n in relation_lists)


@pytest.mark.django_db
def test_pruned_schema_keeps_the_same_marked_resolvers(
    kinds_schema: DjangoGraphQLSchema, django_user_model: Any
) -> None:
    """A permission-scoped pruned schema reuses the marked resolver objects.

    Args:
        kinds_schema: The isolated schema under test.
        django_user_model: The project's user model.
    """
    full = kinds_schema.graphql_schema
    plain = django_user_model.objects.create_user(username="plain", password="x")
    pruned = pruned_schema_for(plain, full)
    if pruned.query_type is None:
        pytest.skip("pruned to nothing for an unprivileged user")
    kinds = _row_type(pruned, "kinds")
    assert _marker(kinds, "bigInteger") == _attr("big_integer")
    assert (
        kinds.fields["bigInteger"].resolve
        is _row_type(full, "kinds").fields["bigInteger"].resolve
    )


def _fk_resolver(scoped: bool) -> Any:
    """Return the compiled resolver of the "author" FK.

    Args:
        scoped: Whether the FK target overrides "get_queryset".

    Returns:
        The field's resolver.
    """
    schema = _fk_schema(scoped).graphql_schema
    return _row_type(schema, "kinds").fields["author"].resolve


def test_forward_fk_to_plain_target_is_marked_and_reads_like_getattr() -> None:
    """A FK whose target has no "get_queryset" override is a plain read.

    This test fails if that contract regresses.
    """
    resolve = _fk_resolver(scoped=False)
    assert resolve.__graphql_speedups__ == _attr("author")
    assert resolve._gqx_automatic_fk is True
    related = object()
    assert resolve(SimpleNamespace(author=related), None) is related
    assert resolve(SimpleNamespace(author=None), None) is None
    assert resolve(SimpleNamespace(), None) is None
    assert resolve({"author": related}, None) is related
    assert resolve({}, None) is None


def test_forward_fk_to_scoped_target_is_not_marked() -> None:
    """A FK whose target overrides "get_queryset" keeps its filtering resolver.

    This test fails if that contract regresses.
    """
    resolve = _fk_resolver(scoped=True)
    assert getattr(resolve, "__graphql_speedups__", None) is None
    assert resolve._gqx_automatic_fk is True


def test_missing_related_object_reads_as_none_when_marked() -> None:
    """A dangling relation (RelatedObjectDoesNotExist) reads as None.

    This test fails if that contract regresses.
    """
    resolve = _fk_resolver(scoped=False)
    assert resolve(ScalarKindsModel(), None) is None


def test_track_awaitable_hook_is_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sync view's awaitable hook carries the hook marker and still decides.

    Args:
        monkeypatch: Pytest's temporary patch fixture.
    """
    seen: list[Any] = []

    def capture(schema: Any, document: Any, **options: Any) -> Any:
        """Record the hook the view passes and run nothing.

        Args:
            schema: Ignored.
            document: Ignored.
            **options: Execution options.

        Returns:
            An empty result.
        """
        seen.append(options["is_awaitable"])
        return SimpleNamespace(data={}, errors=None)

    monkeypatch.setattr(views, "execute", capture)
    schema = GraphQLSchema(GraphQLObjectType("Q", {"a": GraphQLField(GraphQLString)}))
    views._execute_synchronously(schema, parse("{a}"), {})
    (hook,) = seen
    assert hook.__graphql_speedups__ == ("is_awaitable", "builtins_not_awaitable")
    assert hook is not is_awaitable
    assert [hook(v) for v in ("a", 1, 1.5, True, None, [], {}, ())] == [False] * 8


# --------------------------------------------------------------------------- #
# FastExecutor integration (needs a graphql-core-speedups with the markers)    #
# --------------------------------------------------------------------------- #
def _fast_executor_module() -> Any:
    """Import the speedups executor, skipping when absent or too old.

    Returns:
        The "graphql_core_speedups.executor" module.
    """
    pytest.importorskip("graphql_core_speedups")
    from graphql_core_speedups import executor

    if not hasattr(executor, "_HOOK_MARKER"):
        pytest.skip("graphql-core-speedups predates the opt-in markers")
    return executor


@pytest.fixture
def fast_module() -> Any:
    """Provide the speedups executor module or skip the test.

    Returns:
        The "graphql_core_speedups.executor" module.
    """
    return _fast_executor_module()


def _post(view: Any, query: str) -> Any:
    """Send one JSON GraphQL POST straight to a view.

    Args:
        view: A configured view callable.
        query: The GraphQL document.

    Returns:
        The HTTP response.
    """
    request = RequestFactory().post(
        "/graphql/", data=json.dumps({"query": query}), content_type="application/json"
    )
    return view(request)


class _Spy:
    """Count "execute_field" calls and record each FastExecutor built."""

    def __init__(self, module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        """Install the spies.

        Args:
            module: The speedups executor module.
            monkeypatch: Pytest's temporary patch fixture.
        """
        from graphql.execution.incremental.incremental_executor import (
            IncrementalExecutor,
        )

        self.calls = 0
        self.built: list[Any] = []
        execute_field = IncrementalExecutor.execute_field
        init = module.FastExecutor.__init__

        def counted(executor: Any, *args: Any, **kwargs: Any) -> Any:
            """Count one field execution.

            Args:
                executor: The executor.
                *args: Passed through.
                **kwargs: Passed through.

            Returns:
                graphql-core's result.
            """
            self.calls += 1
            return execute_field(executor, *args, **kwargs)

        def captured(executor: Any, *args: Any, **kwargs: Any) -> None:
            """Record the executor after it decided its path.

            Args:
                executor: The executor.
                *args: Passed through.
                **kwargs: Passed through.
            """
            init(executor, *args, **kwargs)
            self.built.append(executor)

        monkeypatch.setattr(IncrementalExecutor, "execute_field", counted)
        monkeypatch.setattr(module.FastExecutor, "__init__", captured)


_QUERY = "{ kinds { results { char bigInteger uuidField author { name } } } }"


@pytest.mark.django_db
def test_fast_executor_goes_native_and_matches_plain_bytes(
    kinds_schema: DjangoGraphQLSchema,
    fast_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without middleware the native path engages, runs fewer fields, same bytes.

    Args:
        kinds_schema: The isolated schema under test.
        fast_module: The speedups executor module.
        monkeypatch: Pytest's temporary patch fixture.
    """
    author = Author.objects.create(name="ada")
    for i in range(3):
        ScalarKindsModel.objects.create(char=f"c{i}", big_integer=i, author=author)
    spy = _Spy(fast_module, monkeypatch)
    # The view falls back to the MIDDLEWARE setting (non-empty here), which
    # alone would block the native path, so state "no middleware" explicitly.
    options: dict[str, Any] = {"schema": kinds_schema, "middleware": []}
    plain = _post(GraphQLView.as_view(**options), _QUERY)
    plain_calls, spy.calls, spy.built = spy.calls, 0, []
    fast = _post(
        GraphQLView.as_view(executor_class=fast_module.FastExecutor, **options),
        _QUERY,
    )
    assert plain.status_code == fast.status_code == 200
    assert json.loads(fast.content)["data"]["kinds"]["results"][0]["author"] == {
        "name": "ada"
    }
    assert fast.content == plain.content
    assert [e._fast for e in spy.built] == [True]
    assert 0 < spy.calls < plain_calls


@pytest.mark.django_db
def test_fast_executor_falls_back_with_middleware_and_matches_plain(
    kinds_schema: DjangoGraphQLSchema,
    fast_module: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Middleware keeps the plain path but must not change the response.

    Args:
        kinds_schema: The isolated schema under test.
        fast_module: The speedups executor module.
        monkeypatch: Pytest's temporary patch fixture.
    """
    ScalarKindsModel.objects.create(char="m", big_integer=7)

    def passthrough(next_: Any, root: Any, info: Any, **kwargs: Any) -> Any:
        """Delegate to the next resolver.

        Args:
            next_: The next resolver.
            root: The parent value.
            info: Resolve info.
            **kwargs: Field arguments.

        Returns:
            The next resolver's value.
        """
        return next_(root, info, **kwargs)

    spy = _Spy(fast_module, monkeypatch)
    options: dict[str, Any] = {"schema": kinds_schema, "middleware": [passthrough]}
    plain = _post(GraphQLView.as_view(**options), _QUERY)
    spy.built = []
    fast = _post(
        GraphQLView.as_view(executor_class=fast_module.FastExecutor, **options), _QUERY
    )
    assert fast.status_code == plain.status_code == 200
    assert fast.content == plain.content
    assert [e._fast for e in spy.built] == [False]


@pytest.mark.parametrize("fast", [False, True])
def test_async_resolver_is_refused_the_same_way_under_fast_executor(
    fast: bool, fast_module: Any
) -> None:
    """The async refusal is unchanged, and no coroutine is left un-awaited.

    Args:
        fast: Whether the FastExecutor is plugged in.
        fast_module: The speedups executor module.

    Raises:
        AssertionError: From the nested resolver, if its coroutine ever runs.
    """
    import warnings

    async def late(*_args: Any) -> str:
        """Fail the test if the forbidden coroutine ever runs."""
        raise AssertionError("must never run")

    schema = GraphQLSchema(
        GraphQLObjectType("Q", {"late": GraphQLField(GraphQLString, resolve=late)})
    )
    options: dict[str, Any] = {"schema": SimpleNamespace(graphql_schema=schema)}
    if fast:
        options["executor_class"] = fast_module.FastExecutor
    with warnings.catch_warnings(record=True) as records:
        warnings.simplefilter("always")
        response = _post(GraphQLView.as_view(**options), "{ late }")
        import gc

        gc.collect()
    assert response.status_code == 500
    assert response["Content-Type"].startswith("application/json")
    assert json.loads(response.content) == {
        "errors": [
            {
                "message": "Async execution is not supported by this HTTP view. "
                "Use synchronous resolvers and middleware."
            }
        ]
    }
    assert not [r for r in records if "never awaited" in str(r.message)]


class _DictSub(dict):  # type: ignore[type-arg]
    """A dict subclass whose "get" the native read must honour."""

    def get(self, key: str, default: Any = None) -> Any:
        """Upper-case every string value, proving this override ran.

        Args:
            key: The requested key.
            default: Fallback value.

        Returns:
            The transformed value.
        """
        value = super().get(key, default)
        return value.upper() if isinstance(value, str) else value


@pytest.mark.parametrize("root_kind", [dict, _DictSub])
def test_dict_and_dict_subclass_roots_resolve_the_same_under_fast_executor(
    root_kind: type, fast_module: Any
) -> None:
    """Marked closures read dict and dict-subclass roots like the plain path.

    Args:
        root_kind: The dict type used as the root value.
        fast_module: The speedups executor module.
    """
    _reset_cache()
    spec = TypeSpec(
        name="RootQuery",
        fields=(FieldSpec(name="first_name", type=TypeRef(name="String")),),
    )
    schema = compile_schema(types=[spec], enums=[], query=spec)
    root = root_kind(first_name="ada")
    document = parse("{ firstName }")
    plain = execute(schema, document, root_value=root)
    fast = execute(
        schema,
        document,
        root_value=root,
        **{views._EXECUTION_BACKEND_KEYWORD: fast_module.FastExecutor},
    )
    assert plain.data == fast.data
    assert fast.errors is None


@pytest.mark.django_db
@pytest.mark.parametrize("scoped", [False, True])
def test_forward_fk_native_walk_skips_the_resolver_and_matches_plain_bytes(
    scoped: bool, fast_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain FK is read natively; a scoped one is still called. Same bytes.

    Args:
        scoped: Whether the FK target overrides "get_queryset".
        fast_module: The speedups executor module.
        monkeypatch: Pytest's temporary patch fixture.
    """
    schema = _fk_schema(scoped)
    author = Author.objects.create(name="ada")
    ScalarKindsModel.objects.create(char="a", author=author)
    ScalarKindsModel.objects.create(char="b")
    resolver_type = type(
        _row_type(schema.graphql_schema, "kinds").fields["author"].resolve
    )
    calls: list[Any] = []
    original = resolver_type.__call__

    def counted(self: Any, *args: Any, **kwargs: Any) -> Any:
        """Count one resolver call.

        Args:
            self: The resolver.
            *args: Passed through.
            **kwargs: Passed through.

        Returns:
            The resolver's value.
        """
        calls.append(args)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(resolver_type, "__call__", counted)
    query = "{ kinds { char author { name } } }"
    options: dict[str, Any] = {"schema": schema, "middleware": []}
    plain = _post(GraphQLView.as_view(**options), query)
    plain_calls, calls[:] = len(calls), []
    fast = _post(
        GraphQLView.as_view(executor_class=fast_module.FastExecutor, **options), query
    )
    assert plain.status_code == fast.status_code == 200
    assert fast.content == plain.content
    assert plain_calls == 2
    assert len(calls) == (2 if scoped else 0)
