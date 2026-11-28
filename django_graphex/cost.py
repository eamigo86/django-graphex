"""Query cost analysis via a graphql-core validation rule.

Cost analysis estimates how much work a query asks for before execution and
rejects queries over a budget. Unlike depth limiting it captures width times
depth times page size in a single number:

    cost(field) = own_cost + multiplier * (row + sum(cost(child)))

- "own_cost": 0 for scalar leaves, 1 for object/list fields, or a type's
  "Meta.complexity" when declared.
- "multiplier": a list field's page size (the "limit" / "page_size" / "first" /
  "last" argument), capped at "MAX_PAGE_SIZE"; 1 otherwise.
- "row": the weight of one requested row of an object list: the row type's
  "Meta.complexity" when declared, else "COST_ROW_WEIGHT" (default 1), and 0
  for every other field. With rows weighted, a page of scalar-only rows costs
  by its size; "COST_ROW_WEIGHT = 0" turns row weighting off entirely.

The estimate seeds enforcement ("MAX_QUERY_COST" via
"CostLimitValidationRule") and optional reporting ("EXPOSE_QUERY_COST" adds
"extensions.cost" to responses, wired in "GraphQLView"). The walk resolves
field types from the schema and follows inline + named fragments
(cycle-guarded), so fragments cannot be used to under-count.
"""

from __future__ import annotations

import warnings
from typing import TYPE_CHECKING, Any, Callable, NamedTuple

from graphql import GraphQLError, GraphQLList, OperationType, get_named_type
from graphql.language import (
    FieldNode,
    FragmentSpreadNode,
    InlineFragmentNode,
    IntValueNode,
    VariableNode,
)
from graphql.validation import ValidationRule

from . import settings as _settings
from ._directives_eval import is_selection_skipped
from ._fragment_cycles import find_fragment_cycle
from ._strconv import to_snake_case
from .core.compat import _gdx_meta as _native_gdx_meta

if TYPE_CHECKING:
    from graphql import (
        DocumentNode,
        FragmentDefinitionNode,
        GraphQLNamedType,
        GraphQLSchema,
        OperationDefinitionNode,
        SelectionSetNode,
    )

__all__ = ("CostReport", "analyze_cost", "CostLimitValidationRule")

#: Emit the "unbounded list" warning at most once per process.
_unbounded_warned = False


class CostReport(NamedTuple):
    """The estimated cost of an operation and the configured budget.

    Attributes:
        total: The estimated cost of the operation.
        max_cost: The configured budget ("MAX_QUERY_COST"), or None when no
            budget is set.
    """

    total: int
    max_cost: int | None


def _settings_value(name: str) -> Any:
    """Read a settings value through the module so overrides are honored."""
    return getattr(_settings.graphql_api_settings, name)


def _type_complexity(named_type: GraphQLNamedType) -> int | None:
    """Return a type's declared "Meta.complexity", or None.

    Uses the "_gdx_meta" shim which tries "graphene_type._meta" first
    (graphene path) and falls back to "extensions['gdx']._meta" (native path).
    """
    try:
        meta = _native_gdx_meta(named_type)
    except AttributeError:
        return None
    value = getattr(meta, "complexity", None)
    if value is None:
        return None
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


class _CostAnalyzer:
    """Estimates the cost of an operation's selection tree."""

    def __init__(
        self,
        schema: GraphQLSchema,
        get_fragment: Callable[[str], FragmentDefinitionNode | None],
        variable_values: dict[str, Any],
        variable_defaults: dict[str, Any],
    ) -> None:
        """Capture the schema, fragment resolver and variable context.

        Args:
            schema: The graphql-core schema (for type resolution).
            get_fragment: Resolves a fragment definition by name.
            variable_values: Bound variable values (empty during validation).
            variable_defaults: Default value nodes from the operation's variable
                definitions, keyed by variable name.
        """
        self._schema = schema
        self._get_fragment = get_fragment
        self._variable_values = variable_values
        self._variable_defaults = variable_defaults
        # Compare snake_case forms so the wire name (``pageSize``) matches ``page_size``.
        self._pagination_args = frozenset(
            to_snake_case(name)
            for name in _settings_value("COST_PAGINATION_ARGS") or ()
        )
        #: Cost of a spread, keyed by (fragment name, parent type name).
        self._spread_costs: dict[tuple[str, str], int] = {}
        #: Counts cycle-guard short-circuits so truncated walks are not cached.
        self._cycle_cuts = 0

    # -- public ----------------------------------------------------------------

    def operation_cost(self, node: OperationDefinitionNode) -> int:
        """Return the estimated cost of a single operation."""
        root_type = {
            OperationType.QUERY: self._schema.query_type,
            OperationType.MUTATION: self._schema.mutation_type,
            OperationType.SUBSCRIPTION: self._schema.subscription_type,
        }.get(node.operation)
        if root_type is None:
            return 0
        return self._selection_set_cost(node.selection_set, root_type)

    # -- internals -------------------------------------------------------------

    def _selection_set_cost(
        self,
        selection_set: SelectionSetNode,
        parent_type: GraphQLNamedType,
    ) -> int:
        """Sum the cost of every selection in a selection tree.

        The tree is costed with an explicit stack instead of recursion, so
        neither a long fragment chain nor deep inline nesting can exhaust the
        Python stack. Fragment cycles are rejected up front; the path guard is
        a defense for callers that reach this walker directly.
        """
        #: Open levels as [selections, parent type, running total, how the
        #: finished total folds into its parent: a list multiplier, row weight and own cost
        #: for a field, or a memo key for a fragment spread, plus the cycle-cut
        #: count when that spread was entered].
        stack: list[list[Any]] = [
            [iter(selection_set.selections), parent_type, 0, None, None, 0]
        ]
        #: Fragment names on the current path (the cycle guard).
        active: set[str] = set()
        while True:
            frame = stack[-1]
            selections, level_type = frame[0], frame[1]
            fields = getattr(level_type, "fields", None)
            for selection in selections:
                # Honor @skip / @include directives (conservative: unresolvable
                # variable conditions are never skipped).
                if is_selection_skipped(selection, self._variable_values):
                    continue

                if isinstance(selection, FieldNode):
                    if selection.name.value.startswith("__"):
                        continue  # introspection meta-fields are free
                    if not fields or selection.name.value not in fields:
                        continue
                    field_def = fields[selection.name.value]
                    field_type = get_named_type(field_def.type)
                    has_children = selection.selection_set is not None
                    own = self._own_cost(field_type, has_children)
                    # A directive runs once on the field's whole value, so one
                    # on a scalar list is costed once; only the enclosing object
                    # lists multiply it (through the parent's multiplier).
                    own += self._directive_cost(selection)
                    if not has_children:
                        frame[2] += own
                        continue
                    multiplier = self._list_multiplier(selection, field_def)
                    row = self._row_weight(field_type, field_def)
                    stack.append(
                        [
                            iter(selection.selection_set.selections),
                            field_type,
                            0,
                            (own, multiplier, row),
                            None,
                            0,
                        ]
                    )
                    break

                if isinstance(selection, InlineFragmentNode):
                    frag_type = level_type
                    if selection.type_condition is not None:
                        frag_type = (
                            self._schema.get_type(selection.type_condition.name.value)
                            or level_type
                        )
                    stack.append(
                        [
                            iter(selection.selection_set.selections),
                            frag_type,
                            0,
                            None,
                            None,
                            0,
                        ]
                    )
                    break

                if isinstance(selection, FragmentSpreadNode):
                    name = selection.name.value
                    if name in active:
                        self._cycle_cuts += 1
                        continue
                    fragment = self._get_fragment(name)
                    if fragment is None:
                        continue
                    frag_type = (
                        self._schema.get_type(fragment.type_condition.name.value)
                        or level_type
                    )
                    # A spread's cost depends only on the fragment and the type
                    # it is resolved against, so memoize it: without this a
                    # fragment reachable by K paths is costed K times
                    # (exponential for a fan-out document).  Every spread still
                    # adds its full cost.
                    key = (name, frag_type.name)
                    cost = self._spread_costs.get(key)
                    if cost is not None:
                        frame[2] += cost
                        continue
                    active.add(name)
                    stack.append(
                        [
                            iter(fragment.selection_set.selections),
                            frag_type,
                            0,
                            None,
                            key,
                            self._cycle_cuts,
                        ]
                    )
                    break
            else:
                _, _, total, weights, key, cuts_before = stack.pop()
                if not stack:
                    return int(total)
                if weights is not None:
                    own, multiplier, row = weights
                    total = own + multiplier * (row + total)
                elif key is not None:
                    active.discard(key[0])
                    if cuts_before == self._cycle_cuts:
                        # A walk truncated by the cycle guard is path-dependent
                        # and must not be reused elsewhere.
                        self._spread_costs[key] = total
                stack[-1][2] += total

    @staticmethod
    def _directive_cost(node: FieldNode) -> int:
        """Return the configured cost of the custom directives used on a field."""
        weight = max(int(_settings_value("COST_DIRECTIVE") or 0), 0)
        if not weight:
            return 0
        used = sum(
            1 for d in node.directives or () if d.name.value not in ("skip", "include")
        )
        return used * weight

    @staticmethod
    def _own_cost(field_type: GraphQLNamedType, has_children: bool) -> int:
        """Return a field's own weight (type complexity, or 0/1 by kind)."""
        declared = _type_complexity(field_type)
        if declared is not None:
            return declared
        return 1 if has_children else 0

    def _row_weight(self, field_type: GraphQLNamedType, field_def: Any) -> int:
        """Return the weight of one requested row of an object-list field.

        Args:
            field_type: The named type of the field.
            field_def: The field definition, used to tell a list from an object.

        Returns:
            0 for a field that is not a list or when "COST_ROW_WEIGHT" is 0;
            otherwise the row type's "Meta.complexity" when declared, else
            "COST_ROW_WEIGHT".
        """
        configured = int(_settings_value("COST_ROW_WEIGHT"))
        if not configured or not self._is_list_field(field_def):
            return 0
        declared = _type_complexity(field_type)
        return configured if declared is None else declared

    def _list_multiplier(self, node: FieldNode, field_def: Any) -> int:
        """Return the page-size multiplier for a (possibly list) field."""
        if not self._is_list_field(field_def):
            return 1

        max_page_size = _settings_value("MAX_PAGE_SIZE")

        size = self._page_size_argument(node)
        if size is not None:
            # A negative page size is invalid at runtime; clamp it so it can
            # never become a negative multiplier that subtracts sibling cost.
            size = max(size, 0)
            return min(size, max_page_size) if max_page_size else size

        if max_page_size:
            return int(max_page_size)
        default_page_size = _settings_value("DEFAULT_PAGE_SIZE")
        if default_page_size:
            return int(default_page_size)
        self._warn_unbounded()
        return int(_settings_value("DEFAULT_LIST_MULTIPLIER") or 1)

    def _page_size_argument(self, node: FieldNode) -> int | None:
        """Resolve the page-size argument value from the query, if present."""
        for argument in node.arguments or ():
            if to_snake_case(argument.name.value) not in self._pagination_args:
                continue
            value = argument.value
            if isinstance(value, IntValueNode):
                return int(value.value)
            if isinstance(value, VariableNode):
                name = value.name.value
                if name in self._variable_values:
                    try:
                        return int(self._variable_values[name])
                    except (TypeError, ValueError):
                        return None
                default = self._variable_defaults.get(name)
                if isinstance(default, IntValueNode):
                    return int(default.value)
            return None
        return None

    def _is_list_field(self, field_def: Any) -> bool:
        """Whether a field returns a GraphQL list.

        A DjangoListObjectType wrapper is an object container, not a list: its
        "results" field is the list that carries the page-size argument and
        multiplies the rows, so the wrapper must not multiply them again.
        """
        node_type = field_def.type
        while hasattr(node_type, "of_type"):
            if isinstance(node_type, GraphQLList):
                return True
            node_type = node_type.of_type
        return False

    @staticmethod
    def _warn_unbounded() -> None:
        """Warn once that costing an unbounded list relies on a soft default."""
        global _unbounded_warned
        if _unbounded_warned:
            return
        _unbounded_warned = True
        warnings.warn(
            "Query cost analysis is active but MAX_PAGE_SIZE is None: list fields "
            "without a page size are costed with DEFAULT_LIST_MULTIPLIER, so the "
            "estimate is unreliable. Set MAX_PAGE_SIZE for accurate costs.",
            RuntimeWarning,
            stacklevel=2,
        )


def _variable_defaults(node: OperationDefinitionNode) -> dict[str, Any]:
    """Map variable name -> default value node for an operation."""
    return {
        definition.variable.name.value: definition.default_value
        for definition in (node.variable_definitions or ())
    }


def analyze_cost(
    schema: GraphQLSchema,
    document: DocumentNode,
    operation_name: str | None = None,
    variable_values: dict[str, Any] | None = None,
) -> CostReport:
    """Estimate the cost of an operation in "document".

    Args:
        schema: The graphql-core schema.
        document: The parsed query document.
        operation_name: Which operation to cost (required when the document has
            several); the sole/first operation is used otherwise.
        variable_values: Bound variables, so variabled page sizes are exact.

    Returns:
        report: A "CostReport" with the estimated total and the configured
            budget.

    Raises:
        GraphQLError: If any named fragments form a reference cycle.
    """
    from graphql.language import FragmentDefinitionNode, OperationDefinitionNode

    fragments: dict[str, FragmentDefinitionNode] = {}
    operations: list[OperationDefinitionNode] = []
    for definition in document.definitions:
        if isinstance(definition, FragmentDefinitionNode):
            fragments[definition.name.value] = definition
        elif isinstance(definition, OperationDefinitionNode):
            operations.append(definition)

    cycle = find_fragment_cycle(document)
    if cycle is not None:
        raise GraphQLError("Cyclic fragment reference in document.", cycle)

    operation = None
    if operation_name is not None:
        operation = next(
            (o for o in operations if o.name and o.name.value == operation_name), None
        )
    elif operations:
        operation = operations[0]

    max_cost = _settings_value("MAX_QUERY_COST")
    if operation is None:
        return CostReport(0, max_cost)

    analyzer = _CostAnalyzer(
        schema,
        fragments.get,
        variable_values or {},
        _variable_defaults(operation),
    )
    return CostReport(analyzer.operation_cost(operation), max_cost)


class CostLimitValidationRule(ValidationRule):
    """Reject queries whose estimated cost exceeds "MAX_QUERY_COST".

    A no-op unless "MAX_QUERY_COST" is set. Added to "GraphQLView" by default.
    Variables aren't bound during validation, so a variabled page size is
    costed with the conservative fallback ("MAX_PAGE_SIZE", else
    "DEFAULT_PAGE_SIZE" / "DEFAULT_LIST_MULTIPLIER") and NOT with the default
    declared in the document: that default is written by the same client that
    sends the real, possibly much larger, variable values at execution time.
    """

    def enter_document(self, node: DocumentNode, *_args: Any) -> None:
        """Check the fragment graph before any operation's cost expansion.

        Args:
            node: The document definition root.
            *_args: Additional visitor arguments supplied by graphql-core.
        """
        self._cyclic_fragments = find_fragment_cycle(node) is not None

    def enter_operation_definition(
        self, node: OperationDefinitionNode, *_args: Any
    ) -> None:
        """Cost a single operation and report when it is over budget.

        Args:
            node: The operation definition AST node.
            *_args: Additional visitor arguments supplied by graphql-core.
        """
        if self._cyclic_fragments:
            return
        max_cost = _settings_value("MAX_QUERY_COST")
        if not max_cost:
            return
        analyzer = _CostAnalyzer(
            self.context.schema,
            self.context.get_fragment,
            {},
            {},  # document-declared defaults are client-controlled: don't trust them
        )
        total = analyzer.operation_cost(node)
        if total > max_cost:
            self.report_error(
                GraphQLError(
                    "Query cost {total} exceeds the maximum of {limit}.".format(
                        total=total, limit=max_cost
                    ),
                    node,
                    extensions={"code": "QUERY_TOO_COMPLEX"},
                )
            )
