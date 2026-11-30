# graphql-core-speedups

[graphql-core-speedups](https://eamigo86.github.io/graphql-core-speedups/) is an optional Rust
accelerator for graphql-core execution, from the author of django-graphex. Its `FastExecutor` is a
drop-in executor class: subtrees resolved by graphql-core's default resolver are completed in Rust,
and everything else runs graphql-core's own code, so `data` and `errors` stay identical. It is
published on [PyPI](https://pypi.org/project/graphql-core-speedups/).

!!! warning "django-graphex 4.4 does not reach the native path yet"
    You can enable `FastExecutor` today and every query still returns the same result, but
    django-graphex 4.4 never uses its native path, so there is no speed-up yet. The
    [results on the playground](#results-on-the-playground-project) and
    [why there is no gain yet](#why-there-is-no-gain-yet) below explain it.

## Enable it

Install the package:

```bash
pip install graphql-core-speedups
```

It needs Python 3.12 or later and pins `graphql-core==3.3.2` exactly. django-graphex accepts
`graphql-core>=3.3.1,<3.4`, so installing it settles graphql-core on 3.3.2.

Then pass the executor to the view in `urls.py`:

```python
from django.urls import path
from django_graphex.views import GraphQLView
from graphql_core_speedups import FastExecutor

from myapp.schema import schema

urlpatterns = [
    path("graphql/", GraphQLView.as_view(schema=schema, executor_class=FastExecutor)),
]
```

`executor_class` is the view's [custom execution backend](views.md#custom-execution-backend)
argument, so it works the same on `AuthenticatedGraphQLView`, or as an `executor_class` class
attribute on your own view subclass.

!!! danger "Do not combine `FastExecutor` with `MAX_QUERY_COST` yet"
    With [`MAX_QUERY_COST`](query-limits.md) set, `GraphQLView` builds a new cost-checked executor
    class on top of the class you pass, for every request. graphql-core-speedups 0.1.0 caches
    per executor class and never drops an entry, so that cache grows with every request and the
    process's memory grows with it. Until graphql-core-speedups fixes this, leave `MAX_QUERY_COST`
    unset on views that use `FastExecutor`.

### Settings and async views

- **No setting selects the executor.** There is no `DJANGO_GRAPHEX` key for it: set `executor_class`
  on each view that should use it.
- **There is no async HTTP view.** All built-in HTTP views
  [execute synchronously](views.md#custom-execution-backend) and refuse an awaitable with HTTP 500,
  so `FastExecutor` only ever runs synchronous execution, which is also the only kind it accelerates.
- **Subscriptions are not affected.** The WebSocket and SSE transports build graphql-core's own
  executor; the view's `executor_class` does not reach them.

### When the extension is missing

If the compiled extension cannot be loaded, `graphql-core-speedups` warns and `FastExecutor` runs
plain graphql-core, so the view keeps working.

## Why a separate library

graphql-core-speedups is not part of django-graphex. The reasons come from its design document,
[RFC 0001](https://eamigo86.github.io/graphql-core-speedups/rfc/0001-graphql-core-accelerator/):

- **graphql-core stays pure Python.** Its maintainers want it usable without compiled dependencies
  ([graphql-core#143](https://github.com/graphql-python/graphql-core/issues/143)), and upstreaming
  is a non-goal of the RFC. The accelerator is therefore an optional package next to graphql-core.
- **It is compiled code.** It is written in Rust with PyO3 and maturin, and ships `abi3` wheels for
  Linux, macOS and Windows. As a separate, optional package, it leaves django-graphex a pure-Python
  package: only projects that opt in install a compiled wheel.
- **It is not Django-specific.** It plugs into graphql-core's `executor_class`, which plain
  graphql-core, Ariadne, Strawberry and django-graphex all pass through. In
  [its v0.1 framework survey](https://eamigo86.github.io/graphql-core-speedups/usage/frameworks/),
  Ariadne already reaches the native path.
- **It is tied to graphql-core internals.** It hooks the executor's object and list completion, so it
  pins `graphql-core==3.3.2` exactly and lists "graphql-core internals change between releases" as a
  risk. It has to follow graphql-core's releases, not django-graphex's.
- **It falls back.** If the extension cannot load, graphql-core runs unchanged, which only works
  when the accelerator is an optional add-on rather than a required part of the stack.

## Results on the playground project

Both views serve the [playground project](examples/playground.md) as shipped: its settings, schema
and `seed` data, through the real `GraphQLView` (a JSON `POST` from an anonymous user). The only
difference is `executor_class=FastExecutor`. Before timing, both returned byte-identical responses.

| Query | Response | Without | With `FastExecutor` | Ratio | Native path |
| --- | ---: | ---: | ---: | ---: | --- |
| Small: one post by id, 3 scalar fields | 75 B | 0.446 ms | 0.446 ms | 1.00× | no |
| Large: 60 published posts with author, tags and first 2 comments | 23,198 B | 35.627 ms | 35.835 ms | 0.99× | no |

Median time per request. Ratio is the median without divided by the median with, so below 1.00× means
`FastExecutor` was slower. Measured with graphql-core-speedups 0.1.0 from PyPI, graphql-core 3.3.2,
Django 6.0.8 and django-graphex 4.4.0, on CPython 3.12.11 on an Apple M3 Max. Both variants ran
interleaved in one process with GC enabled: 1 warm-up round and 11 recorded rounds.

There is no gain, as expected: `FastExecutor` turns into graphql-core's own executor
(`_FallbackExecutor`) for every request, so both columns run the same code. To reproduce, run this
from the repository root:

```bash
uv run --frozen --with graphql-core-speedups==0.1.0 python benchmarks/fastexecutor_playground.py
```

The script is
[`benchmarks/fastexecutor_playground.py`](https://github.com/eamigo86/django-graphex/blob/main/benchmarks/fastexecutor_playground.py),
and its recorded output, with the queries and the native-path diagnosis, is
[`benchmarks/results/fastexecutor/playground-speedups-0.1.0.txt`](https://github.com/eamigo86/django-graphex/blob/main/benchmarks/results/fastexecutor/playground-speedups-0.1.0.txt).

## Why there is no gain yet

`FastExecutor` takes the native path only when graphql-core itself would run its default resolver,
synchronously and without middleware. django-graphex 4.4 misses all three conditions:

1. **Every model field has its own resolver.** django-graphex compiles each model scalar with a
   private resolver closure (`django_graphex/core/output_compiler.py`), so no field uses
   graphql-core's default resolver. That closure reads the Python attribute name (`view_count`),
   while graphql-core's default resolver reads the GraphQL field name (`viewCount`), so only
   single-word fields could switch to it. In the large query above, only `hasNextPage` and
   `endCursor` (2 of the 20 selected fields) use graphql-core's default resolver.
2. **The view passes its own `is_awaitable` hook.** To refuse async resolvers with a clean HTTP 500,
   the view always runs graphql-core with an `is_awaitable` hook that tracks coroutines
   (`django_graphex/views.py`). `FastExecutor` goes native only with graphql-core's synchronous
   sentinel.
3. **The playground configures middleware.** Its `DJANGO_GRAPHEX["MIDDLEWARE"]` has three entries
   (introspection, authenticated fields, directives), and `FastExecutor` needs no middleware.

The graphql-core-speedups 0.2 roadmap covers executors with a custom `is_awaitable` hook, which
names Strawberry and django-graphex. Points 1 and 3 are on the django-graphex side.

### Where it helps today

On graphql-core directly, with default resolvers, graphql-core-speedups 0.1 measured 13.4–14.5× on the
[graphql-core#189](https://github.com/graphql-python/graphql-core/issues/189) large response,
4.3–4.4× on a small query, about 1.5× with two custom-resolver fields, and at most 1.5 % slower when
the native path cannot be used (Apple M3 Max, CPython 3.12.11). See its
[v0.1 results](https://eamigo86.github.io/graphql-core-speedups/v0.1/results/).
