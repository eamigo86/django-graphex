# Upgrading to django-graphex 4.4

This guide covers the move from 4.3 to 4.4. If you are still on 4.2, follow
the [4.3 upgrade guide](UPGRADE-4.3.md) first.

```bash
uv add "django-graphex==4.4.0"
# or
pip install "django-graphex==4.4.0"
```

4.4 keeps the `graphql-core>=3.3.1,<3.4` requirement of 4.3.

## Upgrading to 4.4.0

4.4.0 is a minor release. Schemas behave as in 4.3.1 except for the query cost
estimate described below.

- **Query cost weighs each requested row.** An object list (a list field with a
  selection set) now costs `own + multiplier * (row + children)`. `row` is the
  row type's `Meta.complexity` when it declares one, otherwise the new
  `COST_ROW_WEIGHT` setting (default `1`). Before, a page of scalar-only rows
  cost the same for every page size, so `results(first: 100) { id }` cost as
  little as `first: 1`, and aliases of a full page bypassed the budget
  ([#266](https://github.com/eamigo86/django-graphex/issues/266)).

  Only projects that set `MAX_QUERY_COST` are affected (its default is `None`),
  and their estimates for list queries rise. With `MAX_PAGE_SIZE = 100`,
  `{ invoices { results(first: 100) { id } } }` went from 2 to 102. To migrate,
  pick one:

  1. Measure your real queries with `EXPOSE_QUERY_COST` and raise
     `MAX_QUERY_COST` as needed.
  2. Set `COST_ROW_WEIGHT = 0` to keep the previous calculation. It turns row
     weighting off entirely, `Meta.complexity` included.

  A type's `Meta.complexity` now also weighs each requested row of that type,
  not only the type's own cost. See [Query limits](usage/query-limits.md).
- **Example project.** The Playground rejects a `Document.attached_file` upload
  whose content does not match its extension, on both upload paths, and accounts
  made by `registerUser` log in at `/accounts/login/` and log out with a POST to
  `/accounts/logout/`
  ([#265](https://github.com/eamigo86/django-graphex/pull/265)). No action is
  needed for library users.
