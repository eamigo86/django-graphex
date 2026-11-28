"""Each requested row carries a weight inside the list multiplier (issue 266).

A page of N rows that selects only scalars used to cost the same for every N,
so aliases repeated it almost for free. An object-list field now folds as
"own + multiplier * (row + children)", where "row" is the row type's declared
"Meta.complexity" or else the "COST_ROW_WEIGHT" setting. A weight of 0 turns
the feature off and restores the previous calculation.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings
from graphql import (
    GraphQLArgument,
    GraphQLField,
    GraphQLID,
    GraphQLInt,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
    parse,
    validate,
)

from django_graphex.cost import CostLimitValidationRule, analyze_cost
from django_graphex.settings import graphql_api_settings

_PAGE = {"MAX_PAGE_SIZE": 100}


def _schema(row_complexity: int | None = None) -> GraphQLSchema:
    """Build the issue's shape: invoices -> results(first) -> id.

    Args:
        row_complexity: When given, declared as the row type's "Meta.complexity".

    Returns:
        The schema, with a nested "lines" list on the row and a scalar list.
    """
    line = GraphQLObjectType("Line", {"id": GraphQLField(GraphQLNonNull(GraphQLID))})
    invoice = GraphQLObjectType(
        "InvoiceType",
        {
            "id": GraphQLField(GraphQLNonNull(GraphQLID)),
            "lines": GraphQLField(
                GraphQLList(line), args={"first": GraphQLArgument(GraphQLInt)}
            ),
            "tags": GraphQLField(GraphQLList(GraphQLString)),
        },
    )
    if row_complexity is not None:
        invoice.graphene_type = SimpleNamespace(
            _meta=SimpleNamespace(complexity=row_complexity)
        )
    listing = GraphQLObjectType(
        "InvoiceListType",
        {
            "results": GraphQLField(
                GraphQLList(invoice), args={"first": GraphQLArgument(GraphQLInt)}
            ),
            "totalCount": GraphQLField(GraphQLInt),
        },
    )
    query = GraphQLObjectType("Query", {"invoices": GraphQLField(listing)})
    return GraphQLSchema(query=query, types=[invoice, line, listing])


def _total(query: str, schema: GraphQLSchema | None = None) -> int:
    """Return the estimated cost of a query.

    Args:
        query: The GraphQL document.
        schema: The schema to cost against.

    Returns:
        The estimated total.
    """
    return analyze_cost(schema or _schema(), parse(query)).total


@override_settings(DJANGO_GRAPHEX=_PAGE)
def test_cost_grows_with_the_rows_requested() -> None:
    """A bigger page of scalar-only rows costs more than a smaller one.

    If this fails, a query can request any page size for the same cost.
    """
    small = _total("{ invoices { results(first: 1) { id } } }")
    large = _total("{ invoices { results(first: 100) { id } } }")
    assert small == 3
    assert large == 102
    assert small < large


@override_settings(DJANGO_GRAPHEX=_PAGE)
def test_aliases_of_a_full_page_exceed_the_budget() -> None:
    """500 aliases of a full page cost at least 50,000 and are refused.

    If this fails, aliases still bypass "MAX_QUERY_COST" for id-only rows.
    """
    aliases = " ".join(f"a{i}: results(first: 100) {{ id }}" for i in range(500))
    document = f"{{ invoices {{ {aliases} }} }}"
    assert _total(document) >= 50_000
    with override_settings(DJANGO_GRAPHEX={**_PAGE, "MAX_QUERY_COST": 15000}):
        errors = validate(_schema(), parse(document), [CostLimitValidationRule])
    assert len(errors) == 1
    assert "15000" in errors[0].message


@override_settings(DJANGO_GRAPHEX={**_PAGE, "COST_ROW_WEIGHT": 0})
def test_zero_row_weight_restores_the_previous_numbers() -> None:
    """With "COST_ROW_WEIGHT" 0 the totals are those of 4.3.1: 2, 2 and 501.

    If this fails, the opt-out does not give the old calculation back.
    """
    aliases = " ".join(f"a{i}: results(first: 100) {{ id }}" for i in range(500))
    assert _total("{ invoices { results(first: 1) { id } } }") == 2
    assert _total("{ invoices { results(first: 100) { id } } }") == 2
    assert _total(f"{{ invoices {{ {aliases} }} }}") == 501


@override_settings(DJANGO_GRAPHEX={**_PAGE, "COST_ROW_WEIGHT": 0})
def test_zero_row_weight_ignores_declared_complexity_as_row_weight() -> None:
    """0 disables row weighting entirely, "Meta.complexity" included.

    The type's complexity still acts as the field's own cost, as before.
    """
    assert _total("{ invoices { results(first: 100) { id } } }", _schema(3)) == 4


@override_settings(DJANGO_GRAPHEX=_PAGE)
def test_declared_complexity_is_the_row_weight() -> None:
    """A row type declaring "Meta.complexity" 3 weighs each row 3, not 1.

    Own cost is 3 as well: 1 + 1 * (3 + 100 * (3 + 0)) = 304.
    """
    assert _total("{ invoices { results(first: 100) { id } } }", _schema(3)) == 304


@override_settings(DJANGO_GRAPHEX={**_PAGE, "COST_ROW_WEIGHT": 5})
def test_configured_weight_applies_when_the_row_type_declares_none() -> None:
    """The setting value is the row weight when the row type declares none.

    results: 1 + 100 * (5 + 0) = 501; the wrapper adds its own 1, giving 502.
    """
    assert _total("{ invoices { results(first: 100) { id } } }") == 502


@override_settings(DJANGO_GRAPHEX={**_PAGE, "MAX_PAGE_SIZE": 10})
def test_a_nested_list_multiplies_the_inner_rows() -> None:
    """Inner rows are weighted inside every outer row.

    lines: 1 + 10 * (1 + 0) = 11; results: 1 + 10 * (1 + 11) = 121; plus 1.
    """
    document = "{ invoices { results(first: 10) { lines(first: 10) { id } } } }"
    assert _total(document) == 122


@override_settings(DJANGO_GRAPHEX=_PAGE)
def test_the_wrapper_is_not_double_counted() -> None:
    """The wrapper object carries no row weight; its results list does.

    wrapper own 1 + results (1 + 2 * (1 + 0)) = 4: the wrapper would add more
    if it were also weighted as a list.
    """
    with_total = _total("{ invoices { totalCount results(first: 2) { id } } }")
    assert with_total == 1 + 1 * (1 + 2 * 1)
    assert with_total == 4


@override_settings(DJANGO_GRAPHEX=_PAGE)
def test_a_scalar_list_is_unchanged() -> None:
    """A list without a selection set carries no row weight.

    tags costs 0 as a leaf; results: 1 + 100 * (1 + 0); invoices: 1 + that.
    """
    assert _total("{ invoices { results(first: 100) { tags } } }") == 102


@override_settings(DJANGO_GRAPHEX=_PAGE)
def test_fragments_give_the_same_total_as_the_inline_selection() -> None:
    """A spread and an inline fragment cost what the inline selection costs.

    If this fails, moving rows into a fragment would dodge the row weight.
    """
    inline = _total("{ invoices { results(first: 100) { id } } }")
    spread = _total(
        "{ invoices { results(first: 100) { ...F } } } fragment F on InvoiceType { id }"
    )
    typed = _total("{ invoices { results(first: 100) { ... on InvoiceType { id } } } }")
    assert inline == spread == typed == 102


@pytest.mark.parametrize("bad", [-1, True, "1", 1.5, None])
def test_row_weight_rejects_values_that_cannot_mean_a_weight(bad: Any) -> None:
    """A negative, boolean, string, fractional or missing weight is refused.

    Args:
        bad: The invalid setting value.
    """
    with override_settings(DJANGO_GRAPHEX={"COST_ROW_WEIGHT": bad}):
        with pytest.raises(ImproperlyConfigured, match="COST_ROW_WEIGHT"):
            graphql_api_settings.COST_ROW_WEIGHT  # noqa: B018


@pytest.mark.parametrize("good", [0, 1, 7])
def test_row_weight_accepts_non_negative_integers(good: int) -> None:
    """Zero and positive integers are valid.

    Args:
        good: The valid setting value.
    """
    with override_settings(DJANGO_GRAPHEX={"COST_ROW_WEIGHT": good}):
        assert graphql_api_settings.COST_ROW_WEIGHT == good


def test_row_weight_defaults_to_one() -> None:
    """The default weighs every row 1.

    If this fails, the new default no longer closes the issue's bypass.
    """
    assert graphql_api_settings.COST_ROW_WEIGHT == 1


def test_row_weight_is_part_of_the_validation_cache_key() -> None:
    """Changing the weight changes the key that caches validation verdicts.

    If this fails, a verdict cached under one weight would be served after the
    weight changes, so the budget would be checked against a stale estimate.
    """
    from django_graphex.views import _dynamic_limits_key

    before = _dynamic_limits_key()
    with override_settings(DJANGO_GRAPHEX={"COST_ROW_WEIGHT": 4}):
        assert _dynamic_limits_key() != before
