"""Measure what the playground's GraphQL middleware costs per request (django-graphex).

Reuses the harness of "fastexecutor_playground.py" (same seeded playground, same two
operations, same interleaved medians) and serves each operation through the real
"GraphQLView" in two tables:

1. The split: middleware chains with none, each one alone, all but one, all three (the
   playground's "DJANGO_GRAPHEX['MIDDLEWARE']"), and all three in a manager the view
   does not wrap in its per-request coroutine observer. These arms run with
   "middleware_for_document" turned off, so they measure the middleware themselves.
2. The prototype: the playground's own view as shipped, with "middleware_for_document"
   off (the behavior before it) and on, each with and without graphql-core-speedups'
   "FastExecutor", next to "middleware=[]" as the floor.

Every arm of a table must answer byte-identically before any timing starts.

Run from the repo root:

    uv run --frozen --with graphql-core-speedups python benchmarks/middleware_cost.py
"""

import statistics
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fastexecutor_playground as fp  # noqa: E402
from graphql import MiddlewareManager  # noqa: E402

from django_graphex import views as gx_views  # noqa: E402
from django_graphex.middleware import GraphQLDirectiveMiddleware  # noqa: E402
from django_graphex.security import (  # noqa: E402
    AuthenticatedFieldsMiddleware,
    DisableIntrospectionMiddleware,
)

MIDDLEWARE = {
    "introspection": DisableIntrospectionMiddleware,
    "auth": AuthenticatedFieldsMiddleware,
    "directives": GraphQLDirectiveMiddleware,
}
SCOPED = gx_views.middleware_for_document


class _Unobserved(MiddlewareManager):
    """A manager the view does not wrap in its per-request coroutine observer.

    "_execute_synchronously" re-wraps only an exact "MiddlewareManager" or a list, so
    this arm isolates what that observer costs from what the middleware cost.
    """


def _unscoped(middleware: Any, schema: Any, document: Any) -> Any:
    """Hand execution the configured chain, as the view did before scoping.

    Args:
        middleware: The configured chain.
        schema: Unused.
        document: Unused.

    Returns:
        The chain, unchanged.
    """
    return middleware


def served(view: Any, query: str, scoped: bool) -> Callable[[], bytes]:
    """Return a call serving "query" through "view" with scoping on or off.

    Args:
        view: The view callable.
        query: The GraphQL document.
        scoped: Whether the view narrows the chain per document.

    Returns:
        A zero-argument callable returning the response body.
    """

    def call() -> bytes:
        """Serve once.

        Returns:
            The response body.
        """
        gx_views.middleware_for_document = SCOPED if scoped else _unscoped
        return fp.serve(view, query).content

    return call


def split_arms(query: str) -> dict[str, Callable[[], bytes]]:
    """Return the split table's arms, by name.

    Args:
        query: The GraphQL document.

    Returns:
        "none", one "only <name>" and one "all but <name>" arm per middleware,
        "all three" in the playground's order, then each one and all three
        "unobserved".
    """
    chains: dict[str, Any] = {"none": []}
    for name, cls in MIDDLEWARE.items():
        chains[f"only {name}"] = [cls()]
    for name in MIDDLEWARE:
        chains[f"all but {name}"] = [c() for n, c in MIDDLEWARE.items() if n != name]
    chains["all three"] = [c() for c in MIDDLEWARE.values()]
    for name, cls in MIDDLEWARE.items():
        chains[f"only {name}, unobserved"] = _Unobserved(cls())
    chains["all three, unobserved"] = _Unobserved(*chains["all three"])
    return {
        name: served(fp.make_view(middleware=chain), query, scoped=False)
        for name, chain in chains.items()
    }


def prototype_arms(query: str) -> dict[str, Callable[[], bytes]]:
    """Return the prototype table's arms, by name.

    Args:
        query: The GraphQL document.

    Returns:
        The shipped view before and after scoping, and "middleware=[]", each with
        and without "FastExecutor".
    """
    arms = {}
    for suffix, extra in (
        ("", {}),
        (" + FastExecutor", {"executor_class": fp.FastExecutor}),
    ):
        arms[f"before scoping{suffix}"] = served(fp.make_view(**extra), query, False)
        arms[f"scoped{suffix}"] = served(fp.make_view(**extra), query, True)
        arms[f"middleware=[]{suffix}"] = served(
            fp.make_view(middleware=[], **extra), query, True
        )
    return arms


def native(query: str) -> str:
    """Report whether "FastExecutor" takes its native path on the scoped view.

    Args:
        query: The GraphQL document.

    Returns:
        The executor class after construction and its "_fast" flag.
    """
    built: list[Any] = []
    init = fp.FastExecutor.__init__

    def capture(self: Any, *args: Any, **kwargs: Any) -> None:
        """Build the executor, then keep it.

        Args:
            self: The executor.
            *args: Passed through.
            **kwargs: Passed through.
        """
        init(self, *args, **kwargs)
        built.append(self)

    fp.FastExecutor.__init__ = capture
    try:
        served(fp.make_view(executor_class=fp.FastExecutor), query, True)()
    finally:
        fp.FastExecutor.__init__ = init
    return ", ".join(
        f"{type(e).__name__} _fast={getattr(e, '_fast', '?')}" for e in built
    )


def report(title: str, arms: dict[str, Callable[[], bytes]], base: str) -> None:
    """Check every arm answers identically, then time and print them.

    Args:
        title: The table title.
        arms: The arms, by name.
        base: The arm the others are compared with.

    Raises:
        SystemExit: When the arms answer differently.
    """
    print(f"\n== {title} ==")
    if len({arm() for arm in arms.values()}) != 1:
        sys.exit(f"ABORT: arms answer differently in '{title}'")
    samples = fp.measure_interleaved(arms)
    reference = statistics.median(samples[base])
    for name, values in samples.items():
        median = statistics.median(values)
        print(
            f"{name:>32}: median {median * 1e3:7.3f} ms  "
            f"({(median - reference) * 1e3:+7.3f} ms vs {base})  "
            f"min {min(values) * 1e3:.3f}  max {max(values) * 1e3:.3f}"
        )


def main() -> None:
    """Seed, then print both tables for both operations.

    Every arm turns scoping on or off itself before each request it serves.
    """
    fp.REPEAT = 21
    fp.call_command("migrate", run_syncdb=True, verbosity=0)
    fp.call_command("seed", verbosity=0)
    for query_name, query in fp.operations().items():
        report(f"split | {query_name}", split_arms(query), "none")
        print(f"scoped FastExecutor: {native(query)}")
        report(f"prototype | {query_name}", prototype_arms(query), "before scoping")


if __name__ == "__main__":
    main()
