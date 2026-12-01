"""The synchronous view's coroutine observer adds little work per field call."""

from __future__ import annotations

import gc
import inspect
import sys
import warnings
from typing import Any

import pytest
from graphql import (
    GraphQLField,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
    build_schema,
    parse,
)

from django_graphex import views
from django_graphex.security import (
    AuthenticatedFieldsMiddleware,
    DisableIntrospectionMiddleware,
)

_SCHEMA = build_schema("type Query { items: [Item!]! } type Item { n: Int! }")


def _run(middleware: list[Any], size: int = 5) -> list[int]:
    """Execute a list query and count the view's frames under every resolver.

    Args:
        middleware: Middleware entries handed to the synchronous execution.
        size: Number of list items, which sets the number of "n" resolutions.

    Returns:
        For each resolution, the number of "views.py" frames on the call stack.
    """
    depths: list[int] = []

    def resolver(source: Any, info: Any, **kwargs: Any) -> Any:
        """Resolve a list of items, recording the observer frames on the stack.

        Args:
            source: Parent value.
            info: Resolve info.
            **kwargs: Field arguments.

        Returns:
            The list for "items", an int for "n".
        """
        if info.field_name == "items":
            return [{} for _ in range(size)]
        frame, count = sys._getframe(), 0
        while frame is not None:
            count += frame.f_code.co_filename == views.__file__
            frame = frame.f_back
        depths.append(count)
        return 1

    result = views._execute_synchronously(
        _SCHEMA,
        parse("{ items { n } }"),
        {"middleware": middleware, "field_resolver": resolver},
    )
    assert result.errors is None
    assert result.data == {"items": [{"n": 1}] * size}
    return depths


def test_stock_sync_middleware_adds_no_observer_frame() -> None:
    """Leave a stock middleware that only forwards its next result unwrapped.

    Only "_execute_synchronously" itself is on the stack for every resolution.
    """
    depths = _run([DisableIntrospectionMiddleware(), AuthenticatedFieldsMiddleware()])
    assert depths == [1] * 5


def test_custom_sync_middleware_pays_one_observer_frame() -> None:
    """Bound an arbitrary middleware to one wrapper frame, with no closure frame.

    The stack holds "_execute_synchronously" plus the entry's single wrapper.
    """

    def custom(next_: Any, root: Any, info: Any, **kwargs: Any) -> Any:
        """Forward to the next callable.

        Args:
            next_: Next callable.
            root: Root value.
            info: Resolve info.
            **kwargs: Field arguments.

        Returns:
            The next callable's value.
        """
        return next_(root, info, **kwargs)

    assert _run([custom]) == [2] * 5


def test_observer_inspection_does_not_scale_with_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read per-entry facts once, not once per resolved field.

    Args:
        monkeypatch: Replaces "inspect.iscoroutinefunction" with a counting probe.
    """
    calls: list[Any] = []
    real = inspect.iscoroutinefunction

    def probe(candidate: Any) -> bool:
        """Count each coroutine-function inspection.

        Args:
            candidate: The inspected callable.

        Returns:
            The real answer.
        """
        calls.append(candidate)
        return real(candidate)

    class Forwarding:
        """A custom middleware object."""

        def resolve(self, next_: Any, root: Any, info: Any, **kwargs: Any) -> Any:
            """Forward to the next callable.

            Args:
                next_: Next callable.
                root: Root value.
                info: Resolve info.
                **kwargs: Field arguments.

            Returns:
                The next callable's value.
            """
            return next_(root, info, **kwargs)

    monkeypatch.setattr(inspect, "iscoroutinefunction", probe)
    _run([Forwarding()], size=2)
    small = len(calls)
    calls.clear()
    _run([Forwarding()], size=40)
    assert len(calls) == small


def test_async_resolver_behind_stock_middleware_is_still_closed() -> None:
    """Close a coroutine a custom middleware drops behind stock middleware.

    The stock entries are not wrapped, yet the async resolver below them is still
    tracked through the first observed entry.
    """

    async def resolve_async(source: Any, info: Any) -> str:
        """Resolve asynchronously.

        Args:
            source: Parent value.
            info: Resolve info.

        Returns:
            A constant.
        """
        return "x"

    def drop(next_: Any, root: Any, info: Any, **kwargs: Any) -> Any:
        """Call the next callable and discard its coroutine.

        Args:
            next_: Next callable.
            root: Root value.
            info: Resolve info.
            **kwargs: Field arguments.

        Returns:
            A plain value.
        """
        next_(root, info, **kwargs)
        return "dropped"

    schema = GraphQLSchema(
        GraphQLObjectType(
            "Q", {"a": GraphQLField(GraphQLString, resolve=resolve_async)}
        )
    )
    chain = [DisableIntrospectionMiddleware(), AuthenticatedFieldsMiddleware(), drop]
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(views._UnsupportedAsyncExecution):
            views._execute_synchronously(schema, parse("{ a }"), {"middleware": chain})
        gc.collect()
    assert not [w for w in caught if "never awaited" in str(w.message)]
