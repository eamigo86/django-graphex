# graphql-core-speedups

[graphql-core-speedups](https://eamigo86.github.io/graphql-core-speedups/) is an optional Rust
accelerator for graphql-core execution, from the author of django-graphex. Its `FastExecutor` is a
drop-in executor class. Where it can, it completes a field natively in Rust; everything else runs
graphql-core's own code, so `data` and `errors` stay identical.

This page measures what it adds on django-graphex's playground, next to a change in django-graphex
itself that every project gets without installing anything: the HTTP views now run the bundled
GraphQL middleware only on documents it can act on.

!!! note "Needs graphql-core-speedups 0.3.0 or later"
    The gains below need graphql-core-speedups **0.3.0** or later. With 0.1.0, `FastExecutor` never
    takes its native path on django-graphex:

    - it cannot read the marks django-graphex sets on its plain field reads (0.2.0 and later read
      them);
    - it does not call custom resolvers natively (0.3.0 does).

    The marks themselves ([#271](https://github.com/eamigo86/django-graphex/pull/271)) shipped in
    django-graphex 4.5.0, and 4.6.0 adds the forward relations
    ([#278](https://github.com/eamigo86/django-graphex/pull/278)).

## Results on the playground project

!!! note "Reference figures"
    The tables in this section are the playground measured with django-graphex 4.5.0 on an Apple
    M3 Max. They are the reference for the middleware and scoping story and were not re-measured
    for later releases. For what the released packages give on Linux, see
    [Linux figures for the released packages](#linux-figures-for-the-released-packages).

The views serve the [playground project](examples/playground.md) through the real `GraphQLView`:
its settings, its schema with the three `DJANGO_GRAPHEX["MIDDLEWARE"]` entries, and its `seed`
data, posted as JSON by an anonymous user. The large query lists the 60 published posts with
author, tags and their first two comments (23,198 bytes, 1,143 field resolutions). The small one
reads three fields of one post.

Each row is the median time per request, and the ratio is against the first row. "Before scoping"
is the view handing graphql-core the whole middleware chain, as django-graphex did until now.
"Scoped" is the current view. `middleware=[]` is the floor, with no middleware at all.

| Large query | Plain graphql-core | With `FastExecutor` |
| --- | ---: | ---: |
| Before scoping | 45.39 ms (1.00×) | 45.49 ms (1.00×) |
| **Scoped (current)** | **31.72 ms (1.43×)** | **28.77 ms (1.58×)** |
| `middleware=[]` | 31.87 ms (1.42×) | 29.27 ms (1.55×) |

| Small query | Plain graphql-core | With `FastExecutor` |
| --- | ---: | ---: |
| Before scoping | 0.493 ms | 0.500 ms |
| **Scoped (current)** | **0.459 ms** | **0.459 ms** |
| `middleware=[]` | 0.464 ms | 0.442 ms |

Where each part of the gain comes from:

- **Scoping alone gives 1.43× on the large query** (45.39 → 31.72 ms), and every project gets it
  without installing graphql-core-speedups. It is as fast as `middleware=[]`, yet keeps every gate
  where it can act.
- **`FastExecutor` adds about 1.10× on top** (31.72 → 28.77 ms), for 1.58× against the view
  before scoping.
- **Before scoping, `FastExecutor` gained nothing (1.00×).** The bundled middleware ran on every
  document, and any middleware keeps `FastExecutor` on graphql-core's path. Scoped, the recorded
  diagnosis shows the native path taken (`_fast=True`, no failing condition) on both queries.
- **On the small query, scoping saves about 7 %** (0.493 → 0.459 ms), and `FastExecutor` adds
  nothing.

Most of the large request is still the same Python code with or without `FastExecutor`: the SQL
queries, the relation and pagination resolvers, and the view. The library speeds up graphql-core's
per-field work around them. For why each framework gains or not, see
[its per-case explanation](https://eamigo86.github.io/graphql-core-speedups/v0.3/results/#why-each-case-gains-or-not).

How it was measured:

- **Script:**
  [`benchmarks/middleware_cost.py`](https://github.com/eamigo86/django-graphex/blob/main/benchmarks/middleware_cost.py).
- **Recorded output:**
  [`benchmarks/results/middleware-cost/playground.txt`](https://github.com/eamigo86/django-graphex/blob/main/benchmarks/results/middleware-cost/playground.txt).
- **Method:** all arms ran interleaved in one process, with GC enabled: 1 warm-up round and 21
  recorded rounds, medians. Every arm returned a byte-identical response before timing.
  "Before scoping" is the same view with the scoping step replaced by the identity.
- **Environment:** Apple M3 Max, CPython 3.14.0, Django 6.0.8, graphql-core 3.3.2,
  graphql-core-speedups 0.3.0 built from its `main` branch.
- **Variance:** absolute times drift between runs, the ratios much less. Two earlier runs on the
  same machine
  ([run 1](https://github.com/eamigo86/django-graphex/blob/main/benchmarks/results/middleware-cost/playground-cfacad2-run1.txt),
  [run 2](https://github.com/eamigo86/django-graphex/blob/main/benchmarks/results/middleware-cost/playground-cfacad2-run2.txt))
  had the large query at 49.07 and 52.43 ms before scoping. Scoped, they gave 1.55× and 1.56×;
  with `FastExecutor`, 1.70× and 1.71×.

To reproduce, generate the playground's migrations, then run the script with a graphql-core-speedups
build (here, a local checkout of its repository):

```bash
uv run --frozen python examples/playground/manage.py makemigrations blog
uv run --frozen --with path/to/graphql-core-speedups python benchmarks/middleware_cost.py
```

## Where the middleware cost went

The same script first times the middleware chains on the large query, with plain graphql-core
(same recorded file):

| Chain | Median | vs no middleware |
| --- | ---: | ---: |
| None (`middleware=[]`) | 32.99 ms | — |
| The playground's three | 46.79 ms | +13.80 ms |
| The same three, without the view's observer | 35.13 ms | +2.14 ms |
| One at a time: introspection, authenticated fields, directives | 36.77 / 36.39 / 36.15 ms | +3.8 / +3.4 / +3.2 ms |
| One at a time, without the observer | 32.47 / 32.59 / 33.36 ms | −0.5 / −0.4 / +0.4 ms |

- **The middleware themselves are cheap.** All three together cost about 2 ms, and each alone is
  within noise of zero.
- **Most of the cost (84 to 88 % across the runs) was the view's coroutine observer.**
  - To refuse async resolvers cleanly, the HTTP view wraps each middleware in a per-request
    observer.
  - On every field call, for every middleware, the observer allocates a closure and inspects the
    next callable.
  - That is about 3.4 µs per field and middleware, 1,143 times over.
  - "Without the observer" runs the same middleware in a `MiddlewareManager` subclass, which the
    view does not wrap.

After 4.5.0 the observer got cheaper: the introspection and authentication middleware are no longer
wrapped, and the other entries skip the per-call closure and inspections. In one interleaved run of
the same script, the three together cost +1.34 ms (min 31.249, max 38.204 ms in that arm) against
+16.99 ms before, and the same chain without the observer cost +1.90 ms against +2.75 ms before. The
observed and unobserved arms now overlap
([before](https://github.com/eamigo86/django-graphex/blob/main/benchmarks/results/middleware-cost/playground-c86cf43.txt),
[after](https://github.com/eamigo86/django-graphex/blob/main/benchmarks/results/middleware-cost/playground-c542874.txt)).
The numbers above are from the 4.5.0 recording.

Scoping removes both costs at once on documents that need no gate. Which middleware runs for which
document, what always runs, and what is not scoped is described in
[Which documents run the middleware](security.md#which-documents-run-the-middleware). In short:

- the introspection gate runs only for `__schema` or `__type`;
- the authentication gate runs only for a private field name;
- the directive middleware runs only for a custom directive.

## Linux figures for the released packages

The latest benchmark batch of graphql-core-speedups 0.3.1 ran django-graphex at commit `24f9081`,
the code released as 4.6.1, three times on GitHub-hosted Linux runners (AMD EPYC 9V74, 9V74 and
7763; runs
[46831608546](https://github.com/eamigo86/graphql-core-speedups/actions/runs/46831608546),
[46831619120](https://github.com/eamigo86/graphql-core-speedups/actions/runs/46831619120) and
[46831629661](https://github.com/eamigo86/graphql-core-speedups/actions/runs/46831629661)). It uses
graphql-core-speedups' `bench/frameworks_perf.py` at `6b61e3f`. Every response was identical with
and without `FastExecutor`. For django-graphex, `FastExecutor` made the large query 1.92–2.35×
faster, the small query 1.047–1.055× and the mixed workload 1.99–2.33×. The large request went
from 493.4 to 241.7, 526.1 to 273.5 and 670.3 to 285.8 ms, without and with `FastExecutor`. With
`FastExecutor`, the profile is `orm` 63.7–66.2 %, `execute` 25.4–28.5 % and `json` 4.7–5.0 %.

The gain is about 2× and not the 10–34× that the same frameworks reach with in-memory data, because
loading the rows through Django's ORM costs the same with and without `FastExecutor`. The
[results page](https://eamigo86.github.io/graphql-core-speedups/v0.3/results/#per-framework) has
every framework's tables, explains each column and the Strawberry rows, and shows
[where django-graphex's request goes](https://eamigo86.github.io/graphql-core-speedups/v0.3/results/#where-django-graphexs-request-goes).

These are the reference for what the released packages give. The playground figures above measure
the middleware and scoping change.

## Enable it

Install it from PyPI. Prebuilt wheels cover Linux (x86-64, aarch64), macOS and Windows, so no Rust
toolchain is needed:

```bash
pip install "graphql-core-speedups>=0.3.0"
```

It supports Python 3.10 and later, so it covers every Python django-graphex supports; on 3.12 and
newer pip installs its `cp312-abi3` wheel. It accepts `graphql-core>=3.3.1,<3.4`. It takes its native path only
on the graphql-core releases it is tested against (3.3.1 and 3.3.2), and falls back to plain
graphql-core on any other.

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
argument. It works the same on `AuthenticatedGraphQLView`, or as an `executor_class` class attribute
on your own view subclass.

- **No setting selects the executor.** There is no `DJANGO_GRAPHEX` key for it: set
  `executor_class` on each view that should use it.
- **There is no async HTTP view.** All built-in HTTP views
  [execute synchronously](views.md#custom-execution-backend). `FastExecutor` only ever runs
  synchronous execution here, which is also the only kind it accelerates.
- **Subscriptions are not affected.** The WebSocket and SSE transports build graphql-core's own
  executor; the view's `executor_class` does not reach them.
- **If the extension cannot be loaded,** graphql-core-speedups warns and `FastExecutor` runs plain
  graphql-core, so the view keeps working.

!!! danger "Not with graphql-core-speedups 0.1.0 and `MAX_QUERY_COST`"
    With [`MAX_QUERY_COST`](query-limits.md) set, `GraphQLView` builds a new cost-checked executor
    class on top of the one you pass, for every request. graphql-core-speedups 0.1.0 caches per
    executor class and never drops an entry, so the process's memory grows with every request.
    0.2.0 fixed this, so 0.3.0 is safe. With 0.1.0, leave `MAX_QUERY_COST` unset on views that use
    `FastExecutor`.

## What the native path needs

`FastExecutor` completes a field natively only when the execution is synchronous with an
`is_awaitable` hook it accepts, and when no middleware runs for the document.

1. **Plain field reads are marked.**
   - django-graphex compiles every model field with its own resolver closure, which reads the
     Python attribute (`view_count`) where graphql-core's default resolver would read the GraphQL
     name (`viewCount`).
   - The closures that only read an attribute carry
     `__graphql_speedups__ = ("attr", "<attribute>", "dict_or_getattr_none")`. These are model
     scalars, choices enums, `ArrayField`, `RangeField`, `HStoreField`, and compiled object types
     without a custom resolver.
   - A forward foreign key or one-to-one field is marked too, when its target type does not override
     `get_queryset`: its resolver is then the same attribute read. A target with a `get_queryset`
     override keeps its filtering resolver, unmarked. The choice is made when the first execution
     builds the plan and stays fixed after it. Effect, from a Linux A/B recorded in
     graphql-core-speedups
     ([PR #22](https://github.com/eamigo86/graphql-core-speedups/tree/main/bench/results/v0.3/linux/ab-mapping-relations)):
     three runs, each with four arms on one runner (this change on or off, crossed with
     graphql-core-speedups' Mapping-check cache, its PR #21, on or off), each twice. On its large django-graphex query (5,000
     persons, `middleware=[]`, page size 5,000), marking the forward relations alone made the
     request 1.162–1.309× faster with `FastExecutor` (1.019–1.129× without it), and took the
     `FastExecutor` speed-up from 1.763–1.867× to 2.02–2.18×. The profile's `execute` phase with
     `FastExecutor` went from 96.2–165.7 ms to 54.3–83.5 ms, while `orm` stayed at 114–198 ms.
     Small queries were unchanged (0.995–1.023×), and every pair answered identically.
   - Resolvers that convert a value or query the database stay unmarked, and graphql-core-speedups
     0.3.0 calls them from its native walk.
2. **The view's `is_awaitable` hook is marked.** It carries
   `("is_awaitable", "builtins_not_awaitable")`. The native walk skips it for plain builtins and
   still calls it for every other value, so async resolvers get the same HTTP 500.
3. **No middleware runs for the document.** With scoping, that is every document that selects no
   introspection field, no private field and no custom directive. A document that needs a gate runs
   it and stays on graphql-core's path, as before. Your own middleware, if any, keeps every document
   there.

django-graphex does not import graphql-core-speedups. An executor that does not read these marks
ignores them.

## Limits

- **A document that needs a gate still pays for it.** It pays the middleware and the observer on
  every field, and `FastExecutor` stays on graphql-core's path. Examples are an introspection
  query, a logged-in user's private fields, or a custom directive.
- **Scoping is not measured on subscriptions.** The SSE and WebSocket transports scope the chain
  like the HTTP views do, but the numbers on this page are HTTP requests.
- **Small queries gain little.** Scoping saves about 7 % on the small query, and `FastExecutor`
  adds nothing measurable there.
- **Two environments.** The playground tables come from one Apple M3 Max laptop, the Linux
  figures from GitHub-hosted runners. Measure your own queries before relying on them.

## Why a separate library

graphql-core-speedups is not part of django-graphex. The reasons come from its design document,
[RFC 0001](https://eamigo86.github.io/graphql-core-speedups/rfc/0001-graphql-core-accelerator/):

- **graphql-core stays pure Python.** Its maintainers want it usable without compiled dependencies
  ([graphql-core#143](https://github.com/graphql-python/graphql-core/issues/143)), so the
  accelerator is an optional package next to graphql-core.
- **It is compiled code.** It is written in Rust with PyO3 and maturin, and ships `abi3` wheels. As
  an optional package, it leaves django-graphex a pure-Python package: only projects that opt in
  install a compiled wheel.
- **It is not Django-specific.** It plugs into graphql-core's `executor_class`, which plain
  graphql-core, Ariadne, Strawberry and django-graphex all pass through.
- **It is tied to graphql-core internals.** It has to follow graphql-core's releases, not
  django-graphex's, and falls back to plain graphql-core on a release it was not tested against.
