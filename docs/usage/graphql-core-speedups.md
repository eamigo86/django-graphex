# graphql-core-speedups

[graphql-core-speedups](https://eamigo86.github.io/graphql-core-speedups/) is an optional Rust
accelerator for graphql-core execution, from the author of django-graphex. Its `FastExecutor` is a
drop-in executor class: subtrees resolved by graphql-core's default resolver are completed in Rust,
and everything else runs graphql-core's own code, so `data` and `errors` stay identical. It is
published on [PyPI](https://pypi.org/project/graphql-core-speedups/).

!!! warning "No speed-up with the released graphql-core-speedups yet"
    With graphql-core-speedups 0.1.0, the released version, `FastExecutor` never takes its native
    path on django-graphex: every query returns the same result at the same speed. django-graphex
    now marks its plain field reads for graphql-core-speedups. Unreleased builds that read those
    marks take the native path, but only on views without middleware: the playground's
    `DJANGO_GRAPHEX["MIDDLEWARE"]`, as shipped, disables it. See the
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
with GC enabled: 1 warm-up round and 11 recorded rounds. All runs: graphql-core 3.3.2 and Django
6.0.8 on an Apple M3 Max, with CPython 3.12.11 unless a section says otherwise.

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

### graphql-core-speedups `feat/native-resolvers` (unreleased 0.3.0)

The unreleased graphql-core-speedups 0.3.0: branch `feat/native-resolvers`, built from its working
tree at commit `d62696c`. Its native walk also calls custom resolvers itself, so on a view without
middleware graphql-core's per-field step runs only for the root field. django-graphex is this
repository at `b2da6d0`, with the marks. This run used CPython 3.14.0; the queries and middleware
variants are the same as above.

| Query | Middleware | Without | With `FastExecutor` | Ratio | `execute_field` calls | Native path |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Small: one post by id | as shipped | 0.424 ms | 0.420 ms | 1.01× | 4 → 4 | no |
| Large: 60 published posts | as shipped | 42.735 ms | 43.512 ms | 0.98× | 1,143 → 1,143 | no |
| Small: one post by id | `middleware=[]` | 0.390 ms | 0.385 ms | 1.01× | 4 → 1 | yes |
| Large: 60 published posts | `middleware=[]` | 29.774 ms | 27.031 ms | 1.10× | 1,143 → 1 | yes |

**The playground's shipped `MIDDLEWARE` disables the native path.** With its three
`DJANGO_GRAPHEX["MIDDLEWARE"]` entries, `FastExecutor` turns into graphql-core's own executor on
every request, so both columns run graphql-core's code. The recorded diagnosis names the only
failing condition: `no middleware`. With `middleware=[]`, the large query is about 2.7 ms faster
(29.8 ms → 27.0 ms). The resolvers, the SQL queries and the view still run the same Python code; the
gain is graphql-core's per-field work around them.

To reproduce, pass a build of that commit:

```bash
BENCH_SPEEDUPS_SOURCE="feat/native-resolvers d62696c" BENCH_SPEEDUPS_LABEL=native-resolvers-d62696c \
  uv run --frozen --with path/to/graphql-core-speedups python benchmarks/fastexecutor_playground.py
```

graphql-core-speedups' benchmark harness ran the script and captured its output, which is
[`playground-speedups-native-resolvers-d62696c.txt`](https://github.com/eamigo86/django-graphex/blob/main/benchmarks/results/fastexecutor/playground-speedups-native-resolvers-d62696c.txt).

#### A model schema, measured by graphql-core-speedups

graphql-core-speedups' own framework benchmark serves a schema over `Person` and `Pet` models (5,000
persons in in-memory SQLite) through the real `GraphQLView`, with default settings and
`middleware=[]`. Each person comes with its address, job, partner, school and pets. It ran the same
0.3.0 build against django-graphex 4.4.0 from PyPI and against this repository with the marks
(`b2da6d0`): CPython 3.12.11, Django 6.1.3, 21 interleaved rounds, medians, identical responses.

| Query | django-graphex | Without | With `FastExecutor` | Ratio | `execute_field` calls | Native path |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| `large`: the `people` list | 4.4.0 | 8.486 ms | 8.439 ms | 1.006× | 2,002 → 2,002 | no |
| `large`: the `people` list | with the marks | 8.336 ms | 5.072 ms | 1.644× | 2,002 → 1 | yes |
| `small`: one person by id | 4.4.0 | 1.331 ms | 1.337 ms | 0.996× | 21 → 21 | no |
| `small`: one person by id | with the marks | 1.304 ms | 1.257 ms | 1.037× | 21 → 1 | yes |
| `mixed`: `large` with custom `name` resolvers | 4.4.0 | 8.510 ms | 8.482 ms | 1.003× | 2,002 → 2,002 | no |
| `mixed`: `large` with custom `name` resolvers | with the marks | 8.409 ms | 5.064 ms | 1.661× | 2,002 → 1 | yes |

The harness also times `FastExecutor` against itself as a noise floor; that control read 0.978× to
0.998×, so the small query's 1.037× is barely above the noise. The recorded output is in the
graphql-core-speedups repository, branch `feat/native-resolvers`, commit `f624904`:
`bench/results/v0.3/frameworks-perf/django-graphex.txt` (4.4.0) and `django-graphex-markers.txt`
(with the marks), from `bench/frameworks_perf.py`.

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
   keys, lists and relations) stay unmarked. graphql-core-speedups 0.1.0 and `feat/framework-reach`
   hand them to graphql-core inside objects that are otherwise completed natively; the 0.3.0 build
   calls them from its native walk.
2. **The view's `is_awaitable` hook is marked.** To refuse async resolvers with a clean HTTP 500, the
   view always runs graphql-core with a hook that tracks coroutines. It now carries
   `("is_awaitable", "builtins_not_awaitable")`: it is never true for plain builtins (`str`, `int`,
   `float`, `bool`, `None`, `list`, `dict`, `tuple`), so the native walk skips it for those values
   only and still calls it for every other value. Async resolvers get the same HTTP 500.
3. **Middleware keeps it off.** Any middleware, from `DJANGO_GRAPHEX["MIDDLEWARE"]` or from the
   view's `middleware` argument, keeps `FastExecutor` on graphql-core's path, in every build
   measured here, 0.3.0 included. The library default has none; the playground configures three
   (introspection, authenticated fields, directives), so the playground as shipped never takes the
   native path.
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
