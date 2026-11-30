"""Measure FastExecutor through the playground's real GraphQLView (django-graphex).

Boots "examples/playground" (settings "config.settings", unchanged) on a throwaway
SQLite file, seeds it with the playground's own "seed" command, then serves two public
operations through "GraphQLView.as_view(schema=...)" with and without
"executor_class=FastExecutor", once as shipped (the playground's "DJANGO_GRAPHEX"
middleware) and once with "middleware=[]" on both views. It reports whether the native
path is reachable, the "execute_field" calls of one request and the interleaved median time
per request. Timing harness adapted from graphql-core-speedups "bench/_harness.py" (same
author, MIT).

Run from the repo root (the PyPI wheel, no change to "uv.lock" or "pyproject.toml"):

    uv run --frozen --with graphql-core-speedups==0.1.0 python benchmarks/fastexecutor_playground.py

"--frozen" keeps "uv.lock" untouched; "--with" overlays the PyPI wheel on the repo's
".venv" for this run only.

To measure an unreleased build, overlay its wheel and name its source; the label also
names the results file:

    BENCH_SPEEDUPS_SOURCE="feat/framework-reach 6cb5a16" \
    BENCH_SPEEDUPS_LABEL=framework-reach-6cb5a16 \
    uv run --frozen --with <wheel> python benchmarks/fastexecutor_playground.py

Results are also written to
"benchmarks/results/fastexecutor/playground-speedups-<label>.txt", where the label defaults
to the installed version.
"""

import importlib.metadata as md
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
PLAYGROUND = REPO / "examples" / "playground"
RESULTS = REPO / "benchmarks/results/fastexecutor"
REPEAT, WARMUP, MIN_SAMPLE_S = 11, 1, 0.2

sys.path.insert(0, str(PLAYGROUND))
os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"

import django  # noqa: E402
from django.conf import settings  # noqa: E402

DB_DIR = tempfile.TemporaryDirectory(prefix="fastexecutor-playground-")
settings.DATABASES["default"]["NAME"] = str(Path(DB_DIR.name) / "bench.sqlite3")
django.setup()

from django.contrib.auth.models import AnonymousUser  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.test import RequestFactory  # noqa: E402
from graphql import (  # noqa: E402
    TypeInfo,
    TypeInfoVisitor,
    Visitor,
    default_field_resolver,
    visit,
)
from graphql.execution.execute import assume_not_awaitable  # noqa: E402
from graphql.execution.incremental.incremental_executor import (  # noqa: E402
    IncrementalExecutor,
)
from graphql_core_speedups import FastExecutor  # noqa: E402

from django_graphex.views import GraphQLView  # noqa: E402

# The native diagnosis reads graphql-core-speedups internals, which can change in any release.
# Every such read goes through "probe", so a missing or changed name prints "unavailable";
# the identity check, the timing and the "execute_field" counts use no private names.
fast_module = sys.modules[FastExecutor.__module__]
UNAVAILABLE = "unavailable"

OUT: list[str] = []


def probe(read: Callable[[], Any]) -> Any:
    """Return what "read" returns, or "unavailable" if it fails.

    Args:
        read: A read of graphql-core-speedups internals.

    Returns:
        The value read, or "unavailable".
    """
    try:
        return read()
    except Exception:
        return UNAVAILABLE


def document_is_static(executor: Any) -> bool:
    """Ask graphql-core-speedups whether the executed document is static.

    Later builds have an executor method; 0.1.0 has a module function.

    Args:
        executor: A built FastExecutor.

    Returns:
        Whether the document is static.
    """
    method = getattr(executor, "_document_is_static", None)
    if callable(method):
        return method()
    return fast_module._document_is_static(
        executor.operation, executor.fragment_definitions
    )


def say(line: str = "") -> None:
    """Print a report line and keep it for the results file.

    Args:
        line: The line to print.
    """
    print(line)
    OUT.append(line)


def run(*cmd: str) -> str:
    """Run a command and return its stripped stdout, or "unknown" on failure.

    Args:
        *cmd: The command and its arguments.

    Returns:
        The stdout, or "unknown".
    """
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, check=True, timeout=10, cwd=REPO
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def make_view(**kwargs: Any) -> Any:
    """Build a "GraphQLView" over the playground schema.

    Args:
        **kwargs: Extra "as_view" options ("executor_class").

    Returns:
        The view callable.
    """
    from blog.schema import schema

    return GraphQLView.as_view(schema=schema, **kwargs)


def serve(view: Any, query: str) -> Any:
    """POST one JSON GraphQL request through the view as an anonymous user.

    Args:
        view: The view callable.
        query: The GraphQL document.

    Returns:
        The HTTP response.
    """
    request = RequestFactory().post(
        "/graphql/",
        data=json.dumps({"query": query}),
        content_type="application/json",
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    request.user = AnonymousUser()
    return view(request)


def field_resolvers(schema: Any, operation: Any) -> list[str]:
    """List the resolver behind every selected field, as FastExecutor's plan sees it.

    A field can be read natively only when it has no arguments and its resolver is
    graphql-core's default ("None" or "default_field_resolver") or, from graphql-core-speedups
    builds that read markers, a resolver marked as a plain attribute read.

    Args:
        schema: The executed schema.
        operation: The executed operation node.

    Returns:
        One line per selected field, then a count of natively readable fields.
    """
    # 0.1.0 has no "_read_marker": it reads no marks, so nothing is marked for it.
    read_marker = getattr(fast_module, "_read_marker", lambda _: None)
    type_info = TypeInfo(schema)
    fields: dict[str, str] = {}

    class Fields(Visitor):
        def enter_field(self, node: Any, *_: Any) -> None:
            """Record the resolver of one selected field.

            Args:
                node: The field node.
                *_: Other visitor arguments.
            """
            field = type_info.get_field_def()
            if field is None or node.name.value.startswith("__"):
                return
            resolve = field.resolve
            readable = not field.args
            if resolve in (None, default_field_resolver):
                name = "graphql-core default"
            else:
                func = getattr(resolve, "func", resolve)  # functools.partial
                name = getattr(func, "__qualname__", type(func).__name__)
                try:  # graphql-core-speedups internals: see "probe"
                    marker = read_marker(resolve)
                    note = marker and f"marked read: {marker[0]} {marker[1]!r}"
                except Exception:
                    marker, note = None, "marker check unavailable"
                readable = readable and marker is not None
                if note:
                    name += f" [{note}]"
            args = " (has arguments)" if field.args else ""
            key = f"{type_info.get_parent_type().name}.{node.name.value}"
            fields[key] = (name + args, readable)

    visit(operation, TypeInfoVisitor(type_info, Fields()))
    lines = [f"{key}: {name}" for key, (name, _) in fields.items()]
    native = sum(readable for _, readable in fields.values())
    lines.append(
        "selected fields readable natively (default resolver or marked read, "
        f"no arguments): {native} of {len(fields)}"
    )
    return lines


def diagnose(view: Any, query: str) -> list[str]:
    """Serve "query" once and report each FastExecutor built and why it is (not) native.

    Args:
        view: A view built with "executor_class=FastExecutor".
        query: The GraphQL document.

    Returns:
        The report lines.
    """
    built = []
    init = FastExecutor.__init__

    def capture(self: Any, *args: Any, **kwargs: Any) -> None:
        """Record the requested class, then build the executor.

        Args:
            self: The executor.
            *args: Passed through.
            **kwargs: Passed through.
        """
        requested = type(self)
        init(self, *args, **kwargs)
        built.append((self, requested))

    FastExecutor.__init__ = capture
    try:
        serve(view, query)
    finally:
        FastExecutor.__init__ = init
    lines = [f"FastExecutor instances built: {len(built)}"]
    for n, (e, requested) in enumerate(built):
        mm = e.middleware_manager
        n_mw = 0 if mm is None else len(mm.middlewares)
        # 0.1.0 has no "_awaitable_mode": it accepts only the sync sentinel.
        aw_mode = getattr(fast_module, "_awaitable_mode", None)
        aw_ok = probe(
            lambda: (
                aw_mode(e.is_awaitable) is not fast_module._UNSUPPORTED
                if aw_mode
                else e.is_awaitable is assume_not_awaitable
            )
        )
        conds = {
            "is_awaitable accepted (sync sentinel or marked hook)": aw_ok,
            "no middleware": n_mw == 0,
            "field_resolver is default": e.field_resolver is default_field_resolver,
            "abort_signal is None": e.abort_signal is None,
            "document static": probe(lambda: document_is_static(e)),
        }
        lines.append(
            f"  #{n}: _fast={getattr(e, '_fast', UNAVAILABLE)}; "
            f"requested class={requested.__name__}; "
            f"class after __init__={type(e).__name__}; middleware entries={n_mw}"
        )
        lines += [f"      {k}: {v}" for k, v in conds.items()]
        failing = [k for k, ok in conds.items() if ok is False]
        lines.append(f"      failing conditions: {failing or 'none'}")
    if built:
        lines.append("field resolvers:")
        lines += [
            "  " + line
            for line in field_resolvers(built[0][0].schema, built[0][0].operation)
        ]
    return lines


def count_execute_field(view: Any, query: str) -> int:
    """Serve "query" once and count graphql-core's "execute_field" calls.

    Fields completed natively never reach "execute_field", so fewer calls mean more native
    completions. The counter wraps the method where it is defined, so "FastExecutor"'s
    check for overridden methods still sees graphql-core's own.

    Args:
        view: The view callable.
        query: The GraphQL document.

    Returns:
        The number of calls.
    """
    owner = next(c for c in IncrementalExecutor.__mro__ if "execute_field" in vars(c))
    original = owner.execute_field
    calls = 0

    def counted(*args: Any, **kwargs: Any) -> Any:
        """Count one call and run graphql-core's method.

        Args:
            *args: Passed through.
            **kwargs: Passed through.

        Returns:
            The original result.
        """
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    owner.execute_field = counted
    try:
        serve(view, query)
    finally:
        owner.execute_field = original
    return calls


def sample(fn: Callable[[], object], number: int) -> float:
    """Time "number" calls of "fn".

    Args:
        fn: The callable.
        number: Calls to make.

    Returns:
        Total seconds.
    """
    start = time.perf_counter()
    for _ in range(number):
        fn()
    return time.perf_counter() - start


def calibrate(fn: Callable[[], object]) -> int:
    """Double the calls per sample until one sample lasts "MIN_SAMPLE_S".

    Args:
        fn: The callable.

    Returns:
        Calls per sample.
    """
    number = 1
    while sample(fn, number) < MIN_SAMPLE_S:
        number *= 2
    return number


def measure_interleaved(
    fns: dict[str, Callable[[], object]],
) -> dict[str, list[float]]:
    """Measure callables in alternating rounds with GC enabled.

    Args:
        fns: The callables by name.

    Returns:
        Per-call seconds, one entry per recorded round, by name.
    """
    numbers = {name: calibrate(fn) for name, fn in fns.items()}
    samples: dict[str, list[float]] = {name: [] for name in fns}
    for i in range(WARMUP + REPEAT):
        for name in list(fns) if i % 2 == 0 else list(fns)[::-1]:
            elapsed = sample(fns[name], numbers[name]) / numbers[name]
            if i >= WARMUP:
                samples[name].append(elapsed)
    return samples


def operations() -> dict[str, str]:
    """Return the two public operations, taken from the playground docs.

    Returns:
        Query text by name.
    """
    from blog.models import Post

    post_id = (
        Post.objects.filter(status=Post.Status.PUBLISHED).order_by("id").first().pk
    )
    return {
        "small: one post by id": (f"{{ post(id: {post_id}) {{ id title status }} }}"),
        "large: published posts (limit 100) with author, tags and comments": """{
  posts(filter: { status: { exact: PUBLISHED } }) {
    totalCount
    results(limit: 100, ordering: "-id") {
      id
      title
      status
      author { name }
      tags { totalCount results { name } }
      comments {
        totalCount
        results(first: 2) { authorName text }
        pageInfo(first: 2) { hasNextPage endCursor }
      }
    }
  }
}""",
    }


def main() -> None:
    """Seed, verify, diagnose, time and report.

    Raises:
        SystemExit: When a view fails or the two responses differ.
    """
    call_command("migrate", run_syncdb=True, verbosity=0)
    call_command("seed", verbosity=0)
    native = probe(lambda: fast_module._native is not None)
    version = md.version("graphql-core-speedups")
    label = os.environ.get("BENCH_SPEEDUPS_LABEL") or version
    source = os.environ.get("BENCH_SPEEDUPS_SOURCE") or "PyPI"

    say("django-graphex FastExecutor benchmark (playground, real GraphQLView)")
    say(f"OS: {platform.platform()} ({platform.machine()})")
    say(f"CPU: {run('sysctl', '-n', 'machdep.cpu.brand_string')}")
    say(f"Python: {platform.python_version()}")
    say(f"Django: {md.version('django')}")
    say(f"graphql-core: {md.version('graphql-core')}")
    say(f"graphql-core-speedups: {version} (source: {source})")
    say(f"graphql-core-speedups native extension loaded: {native}")
    dirty = (
        "+dirty" if run("git", "status", "--porcelain", "--untracked-files=no") else ""
    )
    say(
        f"django-graphex: {md.version('django-graphex')} "
        f"(git {run('git', 'rev-parse', '--short', 'HEAD')}{dirty})"
    )
    say(
        f"timing: GC enabled, {WARMUP} warm-up + {REPEAT} recorded interleaved rounds, medians"
    )
    ops = operations()
    for name, query in ops.items():
        say()
        say(f"query ({name}):")
        say(query)

    variants = {
        "as shipped (DJANGO_GRAPHEX MIDDLEWARE)": {},
        "middleware=[] on both views": {"middleware": []},
    }
    summary: list[str] = []
    for variant, extra in variants.items():
        plain = make_view(**extra)
        fast = make_view(executor_class=FastExecutor, **extra)
        for name, query in ops.items():
            case = f"{name} | {variant}"
            say()
            say(f"== {case} ==")
            a, b = serve(plain, query), serve(fast, query)
            for who, r in (("plain", a), ("FastExecutor", b)):
                body = json.loads(r.content)
                if r.status_code != 200 or body.get("errors") or not body.get("data"):
                    sys.exit(
                        f"ABORT: {who} view failed on '{case}': {r.status_code} {body}"
                    )
            if json.loads(a.content) != json.loads(b.content):
                sys.exit(f"ABORT: responses differ on '{case}'")
            say(
                f"response size: {len(a.content)} bytes; identical results: "
                f"{a.content == b.content} (byte-identical), JSON-equal: True, "
                "status 200, no errors"
            )
            posts = json.loads(a.content)["data"].get("posts")
            if posts:
                say(
                    f"posts returned: {len(posts['results'])} "
                    f"(totalCount {posts['totalCount']})"
                )
            calls = (
                count_execute_field(plain, query),
                count_execute_field(fast, query),
            )
            say(
                f"execute_field calls for one request: plain {calls[0]}, FastExecutor {calls[1]}"
            )
            say("native diagnosis:")
            for line in diagnose(fast, query):
                say("  " + line)
            s = measure_interleaved(
                {
                    "plain": lambda q=query, v=plain: serve(v, q).content,
                    "FastExecutor": lambda q=query, v=fast: serve(v, q).content,
                }
            )
            med = {k: statistics.median(v) for k, v in s.items()}
            for k, v in s.items():
                say(
                    f"{k:>12}: median {med[k] * 1e3:.3f} ms/request  "
                    f"min {min(v) * 1e3:.3f}  max {max(v) * 1e3:.3f}"
                )
            ratio = med["plain"] / med["FastExecutor"]
            say(f"ratio (plain median / FastExecutor median): {ratio:.2f}x")
            summary.append(
                f"{case}: plain {med['plain'] * 1e3:.3f} ms, FastExecutor "
                f"{med['FastExecutor'] * 1e3:.3f} ms, {ratio:.2f}x, "
                f"execute_field {calls[0]} -> {calls[1]}"
            )

    say()
    say("summary:")
    for line in summary:
        say("  " + line)
    result = RESULTS / f"playground-speedups-{label}.txt"
    result.parent.mkdir(parents=True, exist_ok=True)
    result.write_text("\n".join(OUT) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
