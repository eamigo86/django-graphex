# graphql-core-speedups

[graphql-core-speedups](https://eamigo86.github.io/graphql-core-speedups/) is an optional Rust
accelerator for graphql-core execution, from the author of django-graphex. Its `FastExecutor` is a
drop-in executor class: subtrees resolved by graphql-core's default resolver are completed in Rust,
and everything else runs graphql-core's own code, so `data` and `errors` stay identical. It is
published on [PyPI](https://pypi.org/project/graphql-core-speedups/).

!!! warning "No speed-up with the released graphql-core-speedups yet"
    With graphql-core-speedups 0.1.0, the released version, `FastExecutor` never takes its native
    path on django-graphex: every query returns the same result at the same speed. django-graphex
    now marks its plain field reads for graphql-core-speedups, and an unreleased build that reads
    those marks does take the native path on views without middleware. See the
    [results on the playground](#results-on-the-playground-project) and
    [what keeps the native path off](#what-keeps-the-native-path-off).

## Enable it

Install the package:

```bash
pip install graphql-core-speedups
```

It needs Python 3.12 or later. Version 0.1.0 pins `graphql-core==3.3.2` exactly; django-graphex
accepts `graphql-core>=3.3.1,<3.4`, so installing it settles graphql-core on 3.3.2.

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
- **It is tied to graphql-core internals.** It hooks the executor's object and list completion, and
  lists "graphql-core internals change between releases" as a risk. Version 0.1.0 pins
  `graphql-core==3.3.2` exactly; later builds accept a range but fall back to plain graphql-core on a
  release they were not tested against. It has to follow graphql-core's releases, not
  django-graphex's.
- **It falls back.** If the extension cannot load, graphql-core runs unchanged, which only works
  when the accelerator is an optional add-on rather than a required part of the stack.

## Results on the playground project

The views serve the [playground project](examples/playground.md): its settings, schema and `seed`
data, through the real `GraphQLView` (a JSON `POST` from an anonymous user). Within each row, the
only difference is `executor_class=FastExecutor`, and both views returned byte-identical responses
before timing. Times are medians per request. The ratio is the median without divided by the median
with, so below 1.00× means `FastExecutor` was slower. Both variants ran interleaved in one process
with GC enabled: 1 warm-up round and 11 recorded rounds. All runs: graphql-core 3.3.2, Django 6.0.8,
CPython 3.12.11 on an Apple M3 Max.

### graphql-core-speedups 0.1.0

The playground as shipped, with django-graphex 4.4.0:

| Query | Response | Without | With `FastExecutor` | Ratio | Native path |
| --- | ---: | ---: | ---: | ---: | --- |
| Small: one post by id, 3 scalar fields | 75 B | 0.446 ms | 0.446 ms | 1.00× | no |
| Large: 60 published posts with author, tags and first 2 comments | 23,198 B | 35.627 ms | 35.835 ms | 0.99× | no |

There is no gain: `FastExecutor` turns into graphql-core's own executor (`_FallbackExecutor`) for
every request, so both columns run the same code. To reproduce, run this from the repository root:

```bash
uv run --frozen --with graphql-core-speedups==0.1.0 python benchmarks/fastexecutor_playground.py
```

The recorded output, with the queries and the native-path diagnosis, is
[`playground-speedups-0.1.0.txt`](https://github.com/eamigo86/django-graphex/blob/main/benchmarks/results/fastexecutor/playground-speedups-0.1.0.txt).
It was recorded before the script measured the `middleware=[]` variant.

### graphql-core-speedups `feat/framework-reach` (unreleased)

An unreleased graphql-core-speedups build that reads django-graphex's marks: branch
`feat/framework-reach` at commit `6cb5a16`, built locally. django-graphex is this repository with
the marks described [below](#what-keeps-the-native-path-off). Each query runs twice: on the
playground as shipped, with its three `DJANGO_GRAPHEX["MIDDLEWARE"]` entries, and with
`middleware=[]` passed to both views.

| Query | Middleware | Without | With `FastExecutor` | Ratio | `execute_field` calls | Native path |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Small: one post by id | as shipped | 0.413 ms | 0.406 ms | 1.02× | 4 → 4 | no |
| Large: 60 published posts | as shipped | 32.661 ms | 34.044 ms | 0.96× | 1,143 → 1,143 | no |
| Small: one post by id | `middleware=[]` | 0.376 ms | 0.365 ms | 1.03× | 4 → 1 | yes |
| Large: 60 published posts | `middleware=[]` | 27.578 ms | 26.158 ms | 1.05× | 1,143 → 483 | yes |

`execute_field` calls are graphql-core's per-field steps for one request; fields completed natively
skip them. As shipped, the middleware keeps `FastExecutor` on graphql-core's path, so both columns
again run graphql-core's code. Without middleware, it takes the native path: 9 of the 20 selected
fields in the large query can be read natively, and 660 of the 1,143 `execute_field` calls disappear.
That saves about 1.4 ms of 27.6 ms, because the rest of the request (SQL queries, pagination and
relation resolvers, and the view itself) is unchanged.

To reproduce, build graphql-core-speedups from that commit and pass its wheel:

```bash
BENCH_SPEEDUPS_SOURCE="feat/framework-reach 6cb5a16" BENCH_SPEEDUPS_LABEL=framework-reach-6cb5a16 \
  uv run --frozen --with path/to/graphql_core_speedups.whl python benchmarks/fastexecutor_playground.py
```

The recorded output is
[`playground-speedups-framework-reach-6cb5a16.txt`](https://github.com/eamigo86/django-graphex/blob/main/benchmarks/results/fastexecutor/playground-speedups-framework-reach-6cb5a16.txt),
and the script is
[`benchmarks/fastexecutor_playground.py`](https://github.com/eamigo86/django-graphex/blob/main/benchmarks/fastexecutor_playground.py).

## What keeps the native path off

`FastExecutor` completes a field natively only when graphql-core would run its default resolver, or
when the resolver is marked as a plain attribute read; when the execution is synchronous with an
`is_awaitable` hook it accepts; and when there is no middleware.

1. **Plain field reads are marked.** django-graphex compiles every model field with its own resolver
   closure, which reads the Python attribute (`view_count`), while graphql-core's default resolver
   reads the GraphQL name (`viewCount`). The closures that only read an attribute (model scalars,
   choices enums, `ArrayField`, `RangeField`, `HStoreField`, and compiled object types without a
   custom resolver) now carry
   `__graphql_speedups__ = ("attr", "<attribute>", "dict_or_getattr_none")`. Resolvers that convert
   a value or query the database (`DurationField`, `BinaryField`, range bounds, foreign and generic
   keys, lists and relations) stay unmarked, and graphql-core runs them inside objects that are
   otherwise completed natively.
2. **The view's `is_awaitable` hook is marked.** To refuse async resolvers with a clean HTTP 500, the
   view always runs graphql-core with a hook that tracks coroutines. It now carries
   `("is_awaitable", "builtins_not_awaitable")`: it is never true for plain builtins (`str`, `int`,
   `float`, `bool`, `None`, `list`, `dict`, `tuple`), so the native walk skips it for those values
   only and still calls it for every other value. Async resolvers get the same HTTP 500.
3. **Middleware keeps it off.** Any middleware, from `DJANGO_GRAPHEX["MIDDLEWARE"]` or from the
   view's `middleware` argument, keeps `FastExecutor` on graphql-core's path. The library default
   has none; the playground configures three (introspection, authenticated fields, directives).
   Passing `middleware=[]` also removes what that middleware enforces, such as the authenticated
   fields check, so do it only on a view that does not need it.

django-graphex does not import graphql-core-speedups, and an executor that does not read these marks
ignores them. graphql-core-speedups 0.1.0 reads neither, so points 1 and 2 still keep it off there.

### Where it helps today

On graphql-core directly, with default resolvers, graphql-core-speedups 0.1 measured 13.4–14.5× on the
[graphql-core#189](https://github.com/graphql-python/graphql-core/issues/189) large response,
4.3–4.4× on a small query, about 1.5× with two custom-resolver fields, and at most 1.5 % slower when
the native path cannot be used (Apple M3 Max, CPython 3.12.11). See its
[v0.1 results](https://eamigo86.github.io/graphql-core-speedups/v0.1/results/).
