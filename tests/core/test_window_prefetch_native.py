"""WU6b TDD RED/GREEN — Native DB-side window-prefetch optimizer port (B8 part 2).

Proves the cardinal WU6b property: a nested paginated
list query slices the page DB-side via the window-function prefetch
("ROW_NUMBER()" + "COUNT(*) OVER"), not in-memory after a full per-relation
load. The signal is the SQL: a windowable nested page must emit "ROW_NUMBER()"
SQL exactly like the graphene backend, and the executed query count must be
bounded (window-function prefetch, not N+1 one-query-per-parent).

The failure this guards against: WU6a wired native nested lists through the
standard "paginate_queryset" (in-memory) path — the prefetch loads all children
of every parent, then slices in memory. For a deep page (offset large) that is a
correctness + perf gap: "totalCount" rides "_gqx_total" only on the window
path, and the unbounded load defeats the optimizer.

Run:
    .venv/bin/python -m pytest \
        tests/core/test_window_prefetch_native.py -q --no-cov
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from graphql import GraphQLSchema

    from django_graphex.paginations.pagination import LimitOffsetGraphqlPagination


def _make_django_type(name: str, base: type, meta_attrs: dict, **extra) -> type:
    """Build a DjangoObjectType / DjangoListObjectType subclass dynamically.

    S6b re-parented these types onto the native (Pydantic ModelMetaclass)
    base, so the bare type(name, (Base,), {"Meta": type("Meta", (), attrs)})
    idiom now crashes: pydantic's inspect_namespace reads
    namespace['__module__'] (KeyError when absent) and only ignores a nested
    Meta class when Meta.__qualname__.startswith(f"{namespace['__qualname__']}.").
    The 3-arg type() form does NOT auto-inject __module__ / __qualname__
    (unlike a real class statement), so we inject them and re-stamp the nested
    Meta qualname — the same fix base_types.factory_type applies in prod.
    """
    meta = type("Meta", (), meta_attrs)
    meta.__qualname__ = f"{name}.Meta"
    ns = {"__module__": __name__, "__qualname__": name, "Meta": meta, **extra}
    return type(name, (base,), ns)


# ---------------------------------------------------------------------------
# Shared native schema builder: Author list -> nested paginated Post list.
# ---------------------------------------------------------------------------


def _build_native_nested_schema(
    pagination: LimitOffsetGraphqlPagination | None = None,
) -> GraphQLSchema:
    """Compile a native GraphQLSchema: authors -> posts (nested paginated list).

    The posts field is a DjangoNestedListObjectField over Author.posts.

    Args:
        pagination: Optional paginator for the nested Post list.

    Returns:
        A graphql-core schema assembled by compile_native_root.
    """
    from tests._schema_isolation import isolated_default_pair

    with isolated_default_pair():
        return _build_native_nested_schema_in_isolation(pagination)


def _build_native_nested_schema_in_isolation(
    pagination: LimitOffsetGraphqlPagination | None = None,
) -> GraphQLSchema:
    """Build one nested schema against its scoped default registry pair.

    Args:
        pagination: Optional paginator for the nested Post list.

    Returns:
        The native schema whose output classes live in the scoped pair.
    """
    from graphql import GraphQLSchema

    from django_graphex.core import CharField, ObjectType
    from django_graphex.core.registry_compiler import compile_all_outputs
    from django_graphex.core.schema_compiler import compile_native_root
    from django_graphex.fields import (
        DjangoListObjectField,
        DjangoNestedListObjectField,
    )
    from django_graphex.paginations.pagination import LimitOffsetGraphqlPagination
    from django_graphex.types import DjangoListObjectType, DjangoObjectType
    from tests.models import Author, Post

    reg: dict = {}
    if pagination is None:
        pagination = LimitOffsetGraphqlPagination(default_limit=5, max_limit=100)

    def resolve_excerpt(root: Post, info: object) -> str:
        """Read a model column the row selection does not name.

        Args:
            root: The post being resolved.
            info: The GraphQL resolve info (unused).

        Returns:
            The first ten characters of the body.
        """
        return root.body[:10]

    _PostType = _make_django_type(
        "_WU6bPostType",
        DjangoObjectType,
        {"model": Post, "registry": reg},
        excerpt=CharField(),
        resolve_excerpt=staticmethod(resolve_excerpt),
    )
    _PostList = _make_django_type(
        "_WU6bPostList",
        DjangoListObjectType,
        {
            "model": Post,
            "pagination": pagination,
            "filter_fields": {"title": ["icontains"]},
            "registry": reg,
        },
    )
    _AuthorType = _make_django_type(
        "_WU6bAuthorType",
        DjangoObjectType,
        {"model": Author, "registry": reg},
        posts=DjangoNestedListObjectField(_PostList, accessor="posts"),
    )
    _AuthorList = _make_django_type(
        "_WU6bAuthorList", DjangoListObjectType, {"model": Author, "registry": reg}
    )

    compile_all_outputs()

    query_root = type(
        "_WU6bQuery",
        (ObjectType,),
        {"authors": DjangoListObjectField(_AuthorList)},
    )
    native_query = compile_native_root(query_root, name="Query")
    return GraphQLSchema(query=native_query)


def _seed(num_authors=3, posts_each=8):
    """Create num_authors authors each with posts_each posts."""
    from tests.models import Author, Post

    authors = []
    for a in range(num_authors):
        author = Author.objects.create(name=f"wu6b-author{a:02d}")
        for p in range(posts_each):
            Post.objects.create(title=f"a{a:02d}-post{p:02d}", author=author)
        authors.append(author)
    return authors


# ---------------------------------------------------------------------------
# CARDINAL: native nested paginated query emits DB-side window SQL (ROW_NUMBER).
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_native_nested_pagination_emits_window_sql() -> None:
    """Ships broken if a native nested paginated list stops emitting
    ROW_NUMBER() SQL (DB-side window slicing), falling back to loading every
    child in memory instead — must match the graphene backend.
    """
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from graphql import graphql_sync

    _seed(num_authors=3, posts_each=8)
    schema = _build_native_nested_schema()

    query = """
    { authors { results {
        posts { results(limit: 3, offset: 0, ordering: "title") { title } totalCount }
    } totalCount } }
    """
    with CaptureQueriesContext(connection) as ctx:
        result = graphql_sync(schema, query)

    assert result.errors is None, result.errors
    sql_list = [q["sql"].upper() for q in ctx.captured_queries]
    window_sql = [s for s in sql_list if "ROW_NUMBER()" in s]
    assert len(window_sql) >= 1, (
        "WU6b: native nested paginated list MUST emit ROW_NUMBER() window SQL "
        "(DB-side slicing). Got NONE — the native path is still loading all "
        "children and slicing in memory. SQL emitted:\n" + "\n".join(sql_list)
    )


@pytest.mark.django_db
def test_native_nested_pagination_query_count_bounded_no_n_plus_1() -> None:
    """Ships broken if the executed query count stops being bounded
    (window-function prefetch) and regresses to N+1 (one COUNT/SELECT per
    parent) instead.
    """
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from graphql import graphql_sync

    # 5 parents: an N+1 path would scale with parent count; a window path is flat.
    _seed(num_authors=5, posts_each=10)
    schema = _build_native_nested_schema()

    query = """
    { authors { results {
        posts { results(limit: 2, offset: 0, ordering: "title") { title } totalCount }
    } totalCount } }
    """
    with CaptureQueriesContext(connection) as ctx:
        result = graphql_sync(schema, query)

    assert result.errors is None, result.errors
    n_queries = len(ctx.captured_queries)
    # Window-prefetch path: ~3-4 queries total (count authors, fetch authors,
    # window-prefetch posts, optional count subquery) regardless of parent count.
    # An N+1 path would be >= 5 (one per parent) + base queries.
    assert n_queries <= 5, (
        "WU6b: native nested paginated query is N+1 (scales with parent count). "
        f"Expected a BOUNDED window-prefetch count (<=5), got {n_queries}:\n"
        + "\n".join(q["sql"] for q in ctx.captured_queries)
    )


# ---------------------------------------------------------------------------
# Correctness: the window-sliced page returns the right rows and totalCount.
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_native_nested_window_page_correct_rows_and_count() -> None:
    """Ships broken if the DB-side window slice stops returning the correct
    page rows and totalCount (count from "_gqx_total" / count-subquery, not
    "len(loaded rows)").
    """
    from graphql import graphql_sync

    from tests.models import Author, Post

    author = Author.objects.create(name="wu6b-solo")
    for p in range(10):
        Post.objects.create(title=f"post{p:02d}", author=author)

    schema = _build_native_nested_schema()
    query = """
    { authors { results {
        posts { results(limit: 3, offset: 4, ordering: "title") { title } totalCount }
    } } }
    """
    result = graphql_sync(schema, query)
    assert result.errors is None, result.errors
    author_node = result.data["authors"]["results"][0]
    titles = [r["title"] for r in author_node["posts"]["results"]]
    assert titles == ["post04", "post05", "post06"], titles
    # totalCount must be the FULL count (10), not the sliced page size (3).
    assert author_node["posts"]["totalCount"] == 10, author_node["posts"]["totalCount"]


@pytest.mark.django_db
def test_native_nested_window_offset_beyond_end_count_correct() -> None:
    """Ships broken if an offset beyond the end stops yielding an empty page
    with the full totalCount — proves the count-subquery / "_gqx_cnt" path
    works under native.
    """
    from graphql import graphql_sync

    from tests.models import Author, Post

    author = Author.objects.create(name="wu6b-beyond")
    for p in range(5):
        Post.objects.create(title=f"bpost{p:02d}", author=author)

    schema = _build_native_nested_schema()
    query = """
    { authors { results {
        posts { results(limit: 3, offset: 50, ordering: "title") { title } totalCount }
    } } }
    """
    result = graphql_sync(schema, query)
    assert result.errors is None, result.errors
    author_node = result.data["authors"]["results"][0]
    assert author_node["posts"]["results"] == []
    assert author_node["posts"]["totalCount"] == 5, author_node["posts"]["totalCount"]


# ---------------------------------------------------------------------------
# Ordering security on the window path under native.
#
# A relation-spanning ordering term ("author__name") is a DoS vector (arbitrary
# join chains). On the window path it must DECLINE the DB-side window opt
# (pre-check 5 in build_window_prefetch rejects non-concrete attnames) so no
# ROW_NUMBER() SQL is emitted, and the plain prefetch path it falls back to must
# then REFUSE the term rather than silently ignoring it.
#
# The refusal used to depend on whether the nested type carried a projection:
# a projecting type raised, an unprojected one sorted by nothing at all. Now the
# allowlist is read off the compiled type, which every type has, so both answer
# the same way -- and the same way the top-level queryset path already did.
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_native_nested_window_relation_spanning_ordering_declines_window() -> None:
    """Ships broken if relation-spanning ordering stops declining the window
    optimization (no ROW_NUMBER SQL, no arbitrary-join DoS) or stops being
    refused by the plain prefetch path it falls back to.
    """
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from graphql import graphql_sync

    from tests.models import Author, Post

    author = Author.objects.create(name="wu6b-sec")
    Post.objects.create(title="p", author=author)

    schema = _build_native_nested_schema()
    query = """
    { authors { results {
        posts { results(ordering: "author__name") { title } }
    } } }
    """
    with CaptureQueriesContext(connection) as ctx:
        result = graphql_sync(schema, query)

    assert [str(e.message) for e in (result.errors or [])] == [
        "Invalid ordering field: 'author__name'."
    ]
    sql_list = [q["sql"].upper() for q in ctx.captured_queries]
    window_sql = [s for s in sql_list if "ROW_NUMBER()" in s]
    assert len(window_sql) == 0, (
        "relation-spanning ordering must DECLINE the window opt (no arbitrary "
        "join chain via ROW_NUMBER); got window SQL:\n" + "\n".join(sql_list)
    )


@pytest.mark.django_db
def test_native_nested_window_invalid_ordering_does_not_leak_or_crash() -> None:
    """Ships broken if an invalid concrete-looking ordering term on the native
    window path starts crashing with a raw FieldError 500 (CWE-209 field-list
    leak).
    """
    from graphql import graphql_sync

    from tests.models import Author, Post

    author = Author.objects.create(name="wu6b-inv")
    Post.objects.create(title="p", author=author)

    schema = _build_native_nested_schema()
    query = """
    { authors { results {
        posts { results(ordering: "nonexistent_field") { title } }
    } } }
    """
    result = graphql_sync(schema, query)
    # Either a clean GraphQLError or graceful empty/ignored ordering — never a
    # raw 500 with the model field list leaked. Parity with graphene.
    if result.errors:
        for e in result.errors:
            assert "fielderror" not in str(e).lower(), e


# ---------------------------------------------------------------------------
# Cursor paginator: prefetch_window_slice returns None -> in-memory fallback,
# no window SQL, no error (keyset is opaque).
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_native_nested_cursor_falls_back_without_window() -> None:
    """Ships broken if a Cursor-paginated native nested list starts emitting
    window SQL (keyset is opaque, "prefetch_window_slice" returns None) or
    stops executing without error.
    """
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from graphql import graphql_sync

    from django_graphex.paginations.pagination import CursorGraphqlPagination
    from tests.models import Author, Post

    author = Author.objects.create(name="wu6b-cursor")
    for p in range(6):
        Post.objects.create(title=f"cpost{p:02d}", author=author)

    schema = _build_native_nested_schema(
        pagination=CursorGraphqlPagination(ordering="title", page_size=3)
    )
    query = """
    { authors { results {
        posts { results(first: 3) { title } totalCount }
    } } }
    """
    with CaptureQueriesContext(connection) as ctx:
        result = graphql_sync(schema, query)

    assert result.errors is None, result.errors
    sql_list = [q["sql"].upper() for q in ctx.captured_queries]
    window_sql = [s for s in sql_list if "ROW_NUMBER()" in s]
    assert len(window_sql) == 0, (
        "Cursor nested list must NOT use the window optimizer (keyset opaque); "
        "got ROW_NUMBER() SQL:\n" + "\n".join(sql_list)
    )


# ---------------------------------------------------------------------------
# Twin selections of one nested list share a prefetch: it must load the UNION
# of their columns, whichever twin comes first.
# ---------------------------------------------------------------------------

_NARROW_TWIN = 'a: posts { results(limit: 3, offset: 0, ordering: "title") { title } }'
_WIDE_TWIN = (
    'b: posts { results(limit: 3, offset: 0, ordering: "title") { title body } }'
)
_TWIN_QUERIES = {
    "aliases": (
        "{ authors { results { name %s %s } } }" % (_NARROW_TWIN, _WIDE_TWIN),
        "{ authors { results { name %s %s } } }" % (_WIDE_TWIN, _NARROW_TWIN),
    ),
    "fragment": (
        "{ authors { results { name ...Narrow %s } } }"
        " fragment Narrow on _WU6bAuthorType { %s }" % (_WIDE_TWIN, _NARROW_TWIN),
        "{ authors { results { name %s ...Narrow } } }"
        " fragment Narrow on _WU6bAuthorType { %s }" % (_WIDE_TWIN, _NARROW_TWIN),
    ),
}


@pytest.mark.django_db
@pytest.mark.parametrize("window", [True, False], ids=["window", "plain"])
@pytest.mark.parametrize("shape", list(_TWIN_QUERIES))
def test_twin_selections_load_union_of_columns(shape: str, window: bool) -> None:
    """Ships broken if two selections of one nested list (aliases, or a
    fragment beside a direct selection) share a prefetch narrowed to ONE
    selection's columns: the other selection then loads each missing column
    per row (N+1), and only for one order of the twins.

    Args:
        shape: Key into "_TWIN_QUERIES": aliases, or a fragment beside a
            direct selection.
        window: Whether the window prefetch is enabled; False takes the
            plain prefetch path.
    """
    from django.db import connection
    from django.test.utils import CaptureQueriesContext, override_settings
    from graphql import graphql_sync

    _seed(num_authors=5, posts_each=8)
    schema = _build_native_nested_schema()

    runs = []
    with override_settings(DJANGO_GRAPHEX={"OPTIMIZE_NESTED_PAGINATION": window}):
        for query in _TWIN_QUERIES[shape]:
            with CaptureQueriesContext(connection) as ctx:
                result = graphql_sync(schema, query)
            assert result.errors is None, result.errors
            runs.append((result.data, [q["sql"] for q in ctx.captured_queries]))

    (narrow_first, narrow_sql), (wide_first, wide_sql) = runs
    assert len(narrow_sql) == len(wide_sql), "\n".join(narrow_sql + ["---"] + wide_sql)
    assert narrow_first == wide_first


_COMPUTED_TWIN = (
    'b: posts { results(limit: 3, offset: 0, ordering: "title") { title excerpt } }'
)
_FILTERED = 'posts(filter: {title: {icontains: "post0"}})'
_COMPUTED_TWIN_QUERIES = {
    "aliases": (
        "{ authors { results { name %s %s } } }" % (_NARROW_TWIN, _COMPUTED_TWIN),
        "{ authors { results { name %s %s } } }" % (_COMPUTED_TWIN, _NARROW_TWIN),
    ),
    "filtered_aliases": (
        "{ authors { results { name %s %s } } }"
        % (
            _NARROW_TWIN.replace("posts", _FILTERED),
            _COMPUTED_TWIN.replace("posts", _FILTERED),
        ),
        "{ authors { results { name %s %s } } }"
        % (
            _COMPUTED_TWIN.replace("posts", _FILTERED),
            _NARROW_TWIN.replace("posts", _FILTERED),
        ),
    ),
    "fragment": (
        "{ authors { results { name ...Narrow %s } } }"
        " fragment Narrow on _WU6bAuthorType { %s }" % (_COMPUTED_TWIN, _NARROW_TWIN),
        "{ authors { results { name %s ...Narrow } } }"
        " fragment Narrow on _WU6bAuthorType { %s }" % (_COMPUTED_TWIN, _NARROW_TWIN),
    ),
}


@pytest.mark.django_db
@pytest.mark.parametrize("window", [True, False], ids=["window", "plain"])
@pytest.mark.parametrize("shape", list(_COMPUTED_TWIN_QUERIES))
def test_twin_with_a_computed_field_loads_every_column(
    shape: str, window: bool
) -> None:
    """Ships broken if a twin that cannot be narrowed (a computed field whose
    resolver reads a model column) is served by the other twin's narrowed
    prefetch: it then loads the missing column once per row, in both orders.

    Args:
        shape: Key into "_COMPUTED_TWIN_QUERIES": aliases, the same aliases
            with one filter, or a fragment beside a direct selection.
        window: Whether the window prefetch is enabled; False takes the
            plain prefetch path.
    """
    from django.test.utils import override_settings

    _seed(num_authors=5, posts_each=8)
    schema = _build_native_nested_schema()

    with override_settings(DJANGO_GRAPHEX={"OPTIMIZE_NESTED_PAGINATION": window}):
        alone = _COMPUTED_TWIN
        if shape == "filtered_aliases":
            alone = alone.replace("posts", _FILTERED)
        _, alone_sql = _run_captured(
            schema, "{ authors { results { name %s } } }" % alone
        )
        runs = [_run_captured(schema, q) for q in _COMPUTED_TWIN_QUERIES[shape]]

    (narrow_first, narrow_sql), (computed_first, computed_sql) = runs
    for sql in (narrow_sql, computed_sql):
        assert len(sql) == len(alone_sql), "\n".join(sql + ["---"] + alone_sql)
    assert narrow_first == computed_first
    first_posts = narrow_first["authors"]["results"][0]["b"]["results"]
    assert [post["excerpt"] for post in first_posts] == [""] * 3


# ---------------------------------------------------------------------------
# Counts on demand: "_gqx_total" and the #64 "_gqx_cnt_" subquery exist only to
# answer "totalCount", so a nested list that does not select it pays for neither.
# ---------------------------------------------------------------------------


def _run_captured(schema: GraphQLSchema, query: str) -> tuple[dict, list[str]]:
    """Execute a query and return its data with the SQL it emitted.

    Args:
        schema: The native schema to execute against.
        query: The GraphQL document.

    Returns:
        The response data and the upper-cased SQL statements, in order.
    """
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from graphql import graphql_sync

    with CaptureQueriesContext(connection) as ctx:
        result = graphql_sync(schema, query)
    assert result.errors is None, result.errors
    return result.data, [q["sql"].upper() for q in ctx.captured_queries]


def _posts_nodes(data: dict, key: str = "posts") -> list[dict]:
    """Return the nested list node of every author, ordered by author name.

    Args:
        data: The response data of an "authors" query.
        key: The response key of the nested list.

    Returns:
        The nested list nodes.
    """
    rows = sorted(data["authors"]["results"], key=lambda r: r["name"])
    return [r[key] for r in rows]


@pytest.mark.django_db
def test_window_without_total_count_adds_neither_count() -> None:
    """Ships broken if a nested page that never selects "totalCount" still adds
    the window COUNT column or the per-parent count subquery.
    """
    _seed(num_authors=3, posts_each=8)
    schema = _build_native_nested_schema()
    data, sql = _run_captured(
        schema,
        '{ authors { results { name posts { results(limit: 3, offset: 2, ordering: "title") { title } } } } }',
    )
    joined = "\n".join(sql)
    assert "ROW_NUMBER()" in joined
    assert "_GQX_CNT_" not in joined, joined
    assert "COUNT(*) OVER" not in joined, joined
    assert "_GQX_TOTAL" not in joined, joined
    for i, node in enumerate(_posts_nodes(data)):
        assert [r["title"] for r in node["results"]] == [
            f"a{i:02d}-post{p:02d}" for p in (2, 3, 4)
        ]


_TOTAL_SELECTIONS = {
    "direct": ("totalCount", ""),
    "alias": ("n: totalCount", ""),
    "inline_fragment": ("... on _WU6bPostList { totalCount }", ""),
    "named_fragment": ("...F", "fragment F on _WU6bPostList { totalCount }"),
}


@pytest.mark.django_db
@pytest.mark.parametrize("shape", sorted(_TOTAL_SELECTIONS))
def test_window_with_total_count_keeps_both_counts(shape: str) -> None:
    """Ships broken if a nested page that selects "totalCount" (directly, by
    alias or through an inline or named fragment) loses a count or its value.

    Args:
        shape: The key of the "totalCount" selection shape under test.
    """
    _seed(num_authors=3, posts_each=8)
    schema = _build_native_nested_schema()
    selection, fragment = _TOTAL_SELECTIONS[shape]
    key = "n" if shape == "alias" else "totalCount"
    data, sql = _run_captured(
        schema,
        '{ authors { results { name posts { results(limit: 3, offset: 0, ordering: "title") { title } '
        + selection
        + " } } } } "
        + fragment,
    )
    joined = "\n".join(sql)
    assert "COUNT(*) OVER" in joined, joined
    assert "_GQX_CNT_" in joined, joined
    nodes = _posts_nodes(data)
    assert [n[key] for n in nodes] == [8, 8, 8]
    assert all(len(n["results"]) == 3 for n in nodes)


@pytest.mark.django_db
def test_two_aliases_only_one_selects_total_count_keeps_counts() -> None:
    """Ships broken if two aliases of one relation share a window prefetch that
    was built without the counts because the first alias skipped "totalCount".
    """
    _seed(num_authors=3, posts_each=8)
    schema = _build_native_nested_schema()
    args = '(limit: 3, offset: 0, ordering: "title")'
    data, sql = _run_captured(
        schema,
        "{ authors { results { name "
        f"a: posts {{ results{args} {{ title }} }} "
        f"b: posts {{ results{args} {{ title }} totalCount }} "
        "} } }",
    )
    # The twin rebuilds the shared prefetch with both counts.
    joined = "\n".join(sql)
    assert "COUNT(*) OVER" in joined, joined
    assert "_GQX_CNT_" in joined, joined
    for node in _posts_nodes(data, "b"):
        assert node["totalCount"] == 8
        assert len(node["results"]) == 3
    for node in _posts_nodes(data, "a"):
        assert len(node["results"]) == 3
    # No per-parent queries: count authors? + authors + one shared window prefetch.
    assert len(sql) <= 4, sql


@pytest.mark.django_db
def test_two_aliases_total_on_narrower_second_keeps_first_columns() -> None:
    """Ships broken if the alias that selects "totalCount" takes over the shared
    prefetch and its narrower columns, so the first alias's extra column loads
    once per row.
    """
    _seed(num_authors=5, posts_each=8)
    schema = _build_native_nested_schema()
    args = '(limit: 3, offset: 0, ordering: "title")'
    wide = f"a: posts {{ results{args} {{ title body }} }} "
    _, baseline = _run_captured(
        schema,
        "{ authors { results { name "
        + wide
        + f"b: posts {{ results{args} {{ title }} }} }} }} }}",
    )
    data, sql = _run_captured(
        schema,
        "{ authors { results { name "
        + wide
        + f"b: posts {{ results{args} {{ title }} totalCount }} }} }} }}",
    )
    assert len(sql) == len(baseline), sql
    assert [n["totalCount"] for n in _posts_nodes(data, "b")] == [8] * 5
    assert all(len(n["results"]) == 3 for n in _posts_nodes(data, "a"))


@pytest.mark.django_db
def test_two_aliases_total_count_on_first_only_keeps_counts() -> None:
    """Ships broken if the later, count-less alias rebuilds the shared prefetch
    without the counts the first alias selects.
    """
    _seed(num_authors=2, posts_each=6)
    schema = _build_native_nested_schema()
    args = '(limit: 2, offset: 0, ordering: "title")'
    data, sql = _run_captured(
        schema,
        "{ authors { results { name "
        f"a: posts {{ results{args} {{ title }} totalCount }} "
        f"b: posts {{ results{args} {{ title }} }} "
        "} } }",
    )
    assert "COUNT(*) OVER" in "\n".join(sql)
    assert [n["totalCount"] for n in _posts_nodes(data, "a")] == [6, 6]
    assert len(sql) <= 4, sql


@pytest.mark.django_db
def test_empty_page_without_total_count_runs_no_count_query() -> None:
    """Ships broken if an offset-beyond-end page that never selects "totalCount"
    still runs a COUNT query, per parent or otherwise.
    """
    _seed(num_authors=4, posts_each=5)
    schema = _build_native_nested_schema()
    template = (
        "{ authors { results { name posts { results(limit: 3, offset: %d, "
        'ordering: "title") { title } } } } }'
    )
    _, sql_page = _run_captured(schema, template % 0)
    data, sql_empty = _run_captured(schema, template % 50)
    assert all(n["results"] == [] for n in _posts_nodes(data))
    assert len(sql_empty) == len(sql_page), sql_empty
    assert "COUNT(" not in "\n".join(sql_empty), sql_empty


@pytest.mark.django_db
def test_empty_page_with_total_count_uses_subquery_no_n_plus_1() -> None:
    """Ships broken if an offset-beyond-end page that selects "totalCount" reports
    the wrong total or falls back to a COUNT per parent.
    """
    _seed(num_authors=4, posts_each=5)
    schema = _build_native_nested_schema()
    query = (
        "{ authors { results { name posts { results(limit: 3, offset: 50, "
        'ordering: "title") { title } totalCount } } } }'
    )
    data, sql = _run_captured(schema, query)
    assert all(n["results"] == [] for n in _posts_nodes(data))
    assert [n["totalCount"] for n in _posts_nodes(data)] == [5, 5, 5, 5]
    assert "_GQX_CNT_" in "\n".join(sql)
    assert len(sql) <= 4, sql


@pytest.mark.django_db
def test_non_empty_page_with_total_count_unchanged() -> None:
    """Ships broken if a non-empty page that selects "totalCount" stops reading
    the partition total from the window column.
    """
    _seed(num_authors=3, posts_each=8)
    schema = _build_native_nested_schema()
    data, sql = _run_captured(
        schema,
        '{ authors { results { name posts { results(limit: 3, offset: 6, ordering: "title") { title } totalCount } } } }',
    )
    assert [n["totalCount"] for n in _posts_nodes(data)] == [8, 8, 8]
    assert [len(n["results"]) for n in _posts_nodes(data)] == [2, 2, 2]
    assert len(sql) <= 4, sql


@pytest.mark.parametrize("has_type", [False, True])
def test_unreadable_selection_keeps_the_counts(has_type: bool) -> None:
    """Ships broken if a selection the optimizer cannot read (no wrapper type,
    or a field node without a selection set) drops the window counts.

    Args:
        has_type: Whether a wrapper type is passed while the selection is missing.
    """
    from graphql import FieldNode, GraphQLField, GraphQLInt, GraphQLObjectType, NameNode

    from django_graphex.utils import _selects_total_count

    wrapper = GraphQLObjectType("W", {"totalCount": GraphQLField(GraphQLInt)})
    field = FieldNode(name=NameNode(value="posts"), selection_set=None)
    assert _selects_total_count(field, wrapper if has_type else None, None) is True
