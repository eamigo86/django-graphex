"""Tests for "middleware_for_document": stock middleware runs only where it can act.

graphql-core wraps EVERY field resolution in every middleware, so the three stock
middleware cost about a third of a large playground request even when the document
selects no introspection field, no protected root field and no custom directive.
"middleware_for_document" drops a stock middleware for such a document and keeps
everything else (and the chain order) untouched.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory
from graphql import (
    GraphQLField,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
    MiddlewareManager,
    parse,
    specified_directives,
)

from django_graphex import security, views
from django_graphex.directives.string import UppercaseGraphQLDirective
from django_graphex.middleware import (
    GraphQLDirectiveMiddleware,
    middleware_for_document,
)
from django_graphex.security import (
    AuthenticatedFieldsMiddleware,
    DisableIntrospectionMiddleware,
)

if TYPE_CHECKING:
    from pytest import MonkeyPatch

UPPERCASE = UppercaseGraphQLDirective()  # also registers "@uppercase" globally

SCHEMA = GraphQLSchema(
    query=GraphQLObjectType(
        "Query",
        {
            "a": GraphQLField(GraphQLString, resolve=lambda *_: "x"),
            "me": GraphQLField(GraphQLString, resolve=lambda *_: "secret"),
        },
    ),
    directives=[*specified_directives, UPPERCASE],
    extensions={"gdx_protected_fields": frozenset({"me"})},
)


def stock() -> list[Any]:
    """Return the playground's chain: introspection, auth, directives.

    Returns:
        One fresh instance of each stock middleware, in the playground's order.
    """
    return [
        DisableIntrospectionMiddleware(),
        AuthenticatedFieldsMiddleware(),
        GraphQLDirectiveMiddleware(),
    ]


def kept(document: str, chain: Any = None, schema: GraphQLSchema = SCHEMA) -> list:
    """Return the class names "middleware_for_document" keeps for a document.

    Args:
        document: The GraphQL document text.
        chain: The middleware chain; the three stock middleware by default.
        schema: The executed schema.

    Returns:
        The kept entries' class names (function names for function middleware).
    """
    chain = stock() if chain is None else chain
    result = middleware_for_document(chain, schema, parse(document))
    return [getattr(e, "__name__", type(e).__name__) for e in result]


def test_plain_document_drops_every_stock_middleware() -> None:
    """A document none of the three can act on runs with no middleware at all.

    If this fails, a plain document still pays for every stock middleware on every field.
    """
    assert kept("{ a }") == []


def test_introspection_field_keeps_introspection_middleware() -> None:
    """The "__schema" and "__type" fields keep the introspection gate.

    If this fails, an introspection query would run without the gate that blocks it.
    """
    assert kept("{ __schema { queryType { name } } }") == [
        "DisableIntrospectionMiddleware"
    ]
    assert kept('{ a __type(name: "Query") { name } }') == [
        "DisableIntrospectionMiddleware"
    ]


def test_introspection_inside_fragment_keeps_introspection_middleware() -> None:
    """A field reached through a fragment counts like one written inline.

    If this fails, introspection hidden in a fragment would bypass the gate.
    """
    document = "{ ...F } fragment F on Query { __schema { queryType { name } } }"
    assert kept(document) == ["DisableIntrospectionMiddleware"]


def test_typename_alone_drops_introspection_middleware() -> None:
    """A lone "__typename" is never gated, so it does not keep the gate.

    If this fails, nearly every client document would keep paying for the gate.
    """
    assert kept("{ __typename a }") == []


def test_protected_root_field_keeps_auth_middleware() -> None:
    """A field named in the schema's protected set keeps the auth gate, aliased or not.

    If this fails, an aliased private field would resolve without authentication.
    """
    assert kept("{ me }") == ["AuthenticatedFieldsMiddleware"]
    assert kept("{ who: me }") == ["AuthenticatedFieldsMiddleware"]


def test_protected_fields_setting_fallback(monkeypatch: MonkeyPatch) -> None:
    """A schema without the marker reads "PROTECTED_FIELDS", as the gate does.

    Args:
        monkeypatch: Sets "PROTECTED_FIELDS" for this test only.
    """
    plain = GraphQLSchema(
        query=GraphQLObjectType("Query", {"me": GraphQLField(GraphQLString)})
    )
    assert kept("{ me }", schema=plain) == []
    monkeypatch.setattr(security.graphql_api_settings, "PROTECTED_FIELDS", ("me",))
    assert kept("{ me }", schema=plain) == ["AuthenticatedFieldsMiddleware"]


def test_protected_set_is_read_like_the_gate(monkeypatch: MonkeyPatch) -> None:
    """The filter reads the protected set with the gate's own "in" test.

    If this fails, a protected set the gate understands (a bare string reads as a
    substring test) would let the filter drop the gate and serve the field.

    Args:
        monkeypatch: Sets an unreadable "PROTECTED_FIELDS" for this test only.
    """
    as_string = GraphQLSchema(
        query=SCHEMA.query_type, extensions={"gdx_protected_fields": "me"}
    )
    assert kept("{ me }", schema=as_string) == ["AuthenticatedFieldsMiddleware"]
    plain = GraphQLSchema(
        query=GraphQLObjectType("Query", {"me": GraphQLField(GraphQLString)})
    )
    monkeypatch.setattr(security.graphql_api_settings, "PROTECTED_FIELDS", 7)
    # The gate raises per field on a value it cannot read; the filter keeps it so
    # the request fails exactly that way instead of before execution.
    assert kept("{ me }", schema=plain) == ["AuthenticatedFieldsMiddleware"]


def test_instance_override_is_kept() -> None:
    """A method replaced on the instance counts like one overridden on a subclass.

    If this fails, a gate customized per instance would be skipped on documents
    it means to block.
    """
    gate = AuthenticatedFieldsMiddleware()
    gate.get_protected_fields = lambda info: {"a"}  # type: ignore[method-assign]
    assert kept("{ a }", [gate]) == ["AuthenticatedFieldsMiddleware"]


def test_registered_directive_keeps_directive_middleware() -> None:
    """A registered custom directive on any field keeps the directive middleware.

    If this fails, "@uppercase" and friends would silently stop transforming values.
    """
    assert kept("{ a @uppercase }") == ["GraphQLDirectiveMiddleware"]
    assert kept("{ ...F } fragment F on Query { a @uppercase }") == [
        "GraphQLDirectiveMiddleware"
    ]


def test_builtin_or_unknown_directive_drops_directive_middleware() -> None:
    """The "@skip", "@include" and unregistered names are ignored by the middleware.

    If this fails, documents using only built-in directives keep paying for it.
    """
    assert kept("{ a @skip(if: false) b: a @include(if: true) }") == []
    assert kept("{ a @notRegistered }") == []


def test_subclass_overriding_the_gate_is_kept() -> None:
    """A subclass whose decision we cannot mirror runs on every document.

    If this fails, a customized gate would be skipped on documents it means to block.
    """

    class Strict(DisableIntrospectionMiddleware):
        def resolve(self, next: Any, root: Any, info: Any, **kwargs: Any) -> Any:
            """Delegate to the stock gate (an override all the same).

            Args:
                next: The next resolver.
                root: The root value.
                info: The resolve info.
                **kwargs: The field arguments.

            Returns:
                The stock gate's result.
            """
            return super().resolve(next, root, info, **kwargs)

    class OwnFields(AuthenticatedFieldsMiddleware):
        def get_protected_fields(self, info: Any) -> Any:
            """Protect every field.

            Args:
                info: The resolve info.

            Returns:
                A set naming the only root field.
            """
            return {"a"}

    assert kept("{ a }", [Strict(), OwnFields()]) == ["Strict", "OwnFields"]


def test_subclass_changing_only_the_error_is_dropped() -> None:
    """Overriding "get_error_extensions" does not change WHEN the gate acts.

    If this fails, a project that only enriches the error loses the speed-up, or worse its gate.
    """

    class Hinted(AuthenticatedFieldsMiddleware):
        def get_error_extensions(self, info: Any, user: Any) -> dict[str, Any]:
            """Add a hint.

            Args:
                info: The resolve info.
                user: The request user.

            Returns:
                The stock extensions plus a hint.
            """
            return {**super().get_error_extensions(info, user), "hint": "log in"}

    assert kept("{ a }", [Hinted()]) == []
    assert kept("{ me }", [Hinted()]) == ["Hinted"]


def test_other_middleware_is_kept_in_order() -> None:
    """Middleware the library does not own always runs, in its original position.

    If this fails, third-party middleware would be dropped or reordered.
    """

    def timing(next: Any, root: Any, info: Any, **kwargs: Any) -> Any:
        """Pass through.

        Args:
            next: The next resolver.
            root: The root value.
            info: The resolve info.
            **kwargs: The field arguments.

        Returns:
            The next resolver's result.
        """
        return next(root, info, **kwargs)

    chain = [timing, *stock(), timing]
    assert kept("{ me }", chain) == [
        "timing",
        "AuthenticatedFieldsMiddleware",
        "timing",
    ]


def test_manager_is_filtered_and_subclass_left_alone() -> None:
    """A plain "MiddlewareManager" is filtered; a subclass of it is not touched.

    If this fails, a custom manager could lose behavior the library cannot see.
    """

    class Manager(MiddlewareManager):
        """A manager with behavior the library cannot see."""

    assert kept("{ a }", MiddlewareManager(*stock())) == []
    custom = Manager(*stock())
    assert middleware_for_document(custom, SCHEMA, parse("{ a }")) is custom


def test_legacy_protected_attribute_is_read() -> None:
    """A schema carrying only the legacy attribute is read like the gate reads it.

    If this fails, a schema protected through "_gde_protected_fields" alone would
    lose its gate on the documents that select a protected field.
    """
    legacy = GraphQLSchema(query=SCHEMA.query_type)
    legacy._gde_protected_fields = frozenset({"me"})  # type: ignore[attr-defined]
    assert kept("{ me }", schema=legacy) == ["AuthenticatedFieldsMiddleware"]
    assert kept("{ a }", schema=legacy) == []


def test_protected_mutation_keeps_auth_middleware() -> None:
    """A protected mutation field keeps the gate like a protected query field.

    If this fails, an anonymous client could run a private mutation.
    """
    with_mutation = GraphQLSchema(
        query=SCHEMA.query_type,
        mutation=GraphQLObjectType(
            "Mutation", {"postDelete": GraphQLField(GraphQLString)}
        ),
        extensions={"gdx_protected_fields": frozenset({"postDelete"})},
    )
    assert kept("mutation { postDelete }", schema=with_mutation) == [
        "AuthenticatedFieldsMiddleware"
    ]


def test_include_and_inline_fragments_never_drop_a_gate() -> None:
    """Fields under inline fragments count, and "@skip" / "@include" are not evaluated.

    If this fails, a protected field behind an inline fragment, or behind a
    condition the filter misjudged, would resolve without the gate.
    """
    assert kept("{ ... on Query @include(if: true) { me } }") == [
        "AuthenticatedFieldsMiddleware"
    ]
    assert kept("{ ... @skip(if: true) { me } }") == ["AuthenticatedFieldsMiddleware"]


def test_nested_field_sharing_a_protected_name_keeps_the_gate() -> None:
    """Names are matched at any depth, so a nested namesake keeps the gate too.

    If this fails, the filter started telling root fields apart from nested ones;
    that is safe only if it follows fragments into the root exactly.
    """
    post = GraphQLObjectType("Post", {"me": GraphQLField(GraphQLString)})
    nested = GraphQLSchema(
        query=GraphQLObjectType("Query", {"post": GraphQLField(post)}),
        extensions={"gdx_protected_fields": frozenset({"me"})},
    )
    assert kept("{ post { me } }", schema=nested) == ["AuthenticatedFieldsMiddleware"]


def test_every_operation_of_the_document_is_read() -> None:
    """A protected field in any operation keeps the gate, whichever one runs.

    If this fails, the filter would depend on "operationName" without reading it.
    """
    assert kept("query A { a } query B { me }") == ["AuthenticatedFieldsMiddleware"]


def test_tuple_chain_is_filtered() -> None:
    """A tuple chain is filtered like a list.

    If this fails, a chain configured as a tuple keeps paying for every gate.
    """
    assert kept("{ me }", tuple(stock())) == ["AuthenticatedFieldsMiddleware"]


def test_subclass_changing_only_the_bypass_is_dropped() -> None:
    """Overriding "_allowed" does not change WHEN the introspection gate acts.

    If this fails, a project that only widens the bypass loses the speed-up, or
    worse, its gate on introspection documents.
    """

    class Open(DisableIntrospectionMiddleware):
        @staticmethod
        def _allowed(info: Any) -> bool:
            """Allow everyone.

            Args:
                info: The resolve info.

            Returns:
                Always True.
            """
            return True

    assert kept("{ a }", [Open()]) == []
    assert kept("{ __schema { queryType { name } } }", [Open()]) == ["Open"]


def test_none_stays_none() -> None:
    """No middleware configured stays no middleware.

    If this fails, a view without middleware would start receiving an empty chain.
    """
    assert middleware_for_document(None, SCHEMA, parse("{ a }")) is None


def post(query: str | list[str], monkeypatch: MonkeyPatch) -> tuple[int, Any, list]:
    """POST a query anonymously through "GraphQLView" with the three stock middleware.

    Args:
        query: The GraphQL document, or a list of them sent as one batch.
        monkeypatch: Records the middleware graphql-core receives.

    Returns:
        The HTTP status, the JSON body and the middleware chain of each execution.
    """
    seen: list = []

    def execute(*args: Any, **kwargs: Any) -> Any:
        """Record the chain, then execute.

        Args:
            *args: Passed through.
            **kwargs: Passed through.

        Returns:
            graphql-core's result.
        """
        seen.append(kwargs.get("middleware"))
        return real_execute(*args, **kwargs)

    real_execute = views.execute
    monkeypatch.setattr(views, "execute", execute)
    batch = isinstance(query, list)
    payload = [{"query": q} for q in query] if batch else {"query": query}
    request = RequestFactory().post(
        "/graphql/", data=json.dumps(payload), content_type="application/json"
    )
    request.user = AnonymousUser()
    response = views.GraphQLView.as_view(
        schema=SimpleNamespace(graphql_schema=SCHEMA), middleware=stock(), batch=batch
    )(request)
    return response.status_code, json.loads(response.content), seen


def test_view_runs_a_plain_document_without_middleware(
    monkeypatch: MonkeyPatch,
) -> None:
    """The view hands graphql-core an empty chain for a document no gate can act on.

    Args:
        monkeypatch: Passed to "post".
    """
    status, body, seen = post("{ a }", monkeypatch)
    assert (status, body) == (200, {"data": {"a": "x"}})
    assert seen == [[]]


def test_view_auth_error_is_unchanged(monkeypatch: MonkeyPatch) -> None:
    """An anonymous protected field still answers 200 with partial data and the same error.

    Args:
        monkeypatch: Passed to "post".
    """
    status, body, _ = post("{ a me }", monkeypatch)
    assert status == 200
    assert body == {
        "errors": [
            {
                "message": "Authentication required.",
                "locations": [{"line": 1, "column": 5}],
                "path": ["me"],
                "extensions": {"code": "UNAUTHENTICATED", "status_code": 401},
            }
        ],
        "data": {"a": "x", "me": None},
    }


def test_view_introspection_error_is_unchanged(monkeypatch: MonkeyPatch) -> None:
    """Disabled introspection still answers 200 with partial data and the same error.

    Args:
        monkeypatch: Passed to "post"; also turns introspection off.
    """
    monkeypatch.setattr(security.graphql_api_settings, "ALLOW_INTROSPECTION", False)
    status, body, _ = post('{ a __type(name: "Query") { name } }', monkeypatch)
    assert status == 200
    assert body == {
        "errors": [
            {
                "message": "GraphQL introspection is disabled.",
                "locations": [{"line": 1, "column": 5}],
                "path": ["__type"],
                "extensions": {"code": "INTROSPECTION_DISABLED", "status_code": 403},
            }
        ],
        "data": {"a": "x", "__type": None},
    }


def test_view_still_hides_suggestions_when_the_gate_is_dropped(
    monkeypatch: MonkeyPatch,
) -> None:
    """Suggestion hiding follows the configured chain, not the per-document one.

    Args:
        monkeypatch: Passed to "post"; also turns introspection off.
    """
    monkeypatch.setattr(security.graphql_api_settings, "ALLOW_INTROSPECTION", False)
    status, body, _ = post("{ aa }", monkeypatch)
    assert status == 400
    assert body["errors"][0]["message"] == "Cannot query field 'aa' on type 'Query'."


def test_view_directive_still_applies(monkeypatch: MonkeyPatch) -> None:
    """A registered directive still transforms the value.

    Args:
        monkeypatch: Passed to "post".
    """
    _, body, seen = post("{ a @uppercase }", monkeypatch)
    assert body == {"data": {"a": "X"}}
    assert len(seen[0]) == 1


@pytest.mark.django_db
def test_view_scopes_each_batch_item(monkeypatch: MonkeyPatch) -> None:
    """Each batch item gets the chain its own document needs.

    If this fails, one item's document would decide the gates of the others.

    Args:
        monkeypatch: Passed to "post".
    """
    status, body, seen = post(["{ a }", "{ a me }"], monkeypatch)
    assert [len(chain) for chain in seen] == [0, 1]
    assert body[0]["data"] == {"a": "x"}
    assert body[1]["data"] == {"a": "x", "me": None}
    assert body[1]["errors"][0]["message"] == "Authentication required."
    assert status == 200
