"""GraphQL middleware for processing custom directives."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Coroutine, Generator

from graphql import (
    DocumentNode,
    FieldNode,
    GraphQLError,
    GraphQLSchema,
    MiddlewareManager,
)
from graphql.execution.values import get_directive_values
from graphql.pyutils import is_awaitable
from graphql.type.directives import GraphQLIncludeDirective, GraphQLSkipDirective

from ._execution_state import (
    ExecutionStates,
    RequestBudget,
    current_request_budget,
    is_subscription,
)
from .registry import get_global_registry
from .security import (
    _INTROSPECTION_FIELDS,
    AuthenticatedFieldsMiddleware,
    DisableIntrospectionMiddleware,
    _protected_fields,
)
from .settings import graphql_api_settings

if TYPE_CHECKING:
    from graphql import GraphQLResolveInfo

_BUILTIN_DIRECTIVES = frozenset(
    (GraphQLIncludeDirective.name, GraphQLSkipDirective.name)
)


class _DirectiveAwaitable:
    """Defer coroutine creation until native GraphQL execution awaits it."""

    def __init__(self, factory: Callable[[], Coroutine[Any, Any, Any]]) -> None:
        """Retain the coroutine factory without starting or allocating work.

        Args:
            factory: Creates the directive-processing coroutine on demand.
        """
        self._factory = factory

    def __await__(self) -> Generator[Any, Any, Any]:
        """Create the coroutine only when native execution awaits this value.

        Returns:
            An iterator yielding the resolved and transformed field value.
        """
        return self._factory().__await__()


#: Counters of executions that carry no request budget (anything not run by the
#: GraphQL view: subscription events, transports, direct "execute" calls).
_EXECUTIONS = ExecutionStates()


def _charge(info: GraphQLResolveInfo, grown: int, directive_name: str) -> None:
    """Charge text grown by a directive against the output budget.

    The counter never lives in anything the client controls. An execution run
    by the GraphQL view shares the budget of its whole HTTP request (a context
    variable the view sets around the request, whatever the context type), so
    every item of a batch draws from the same "MAX_DIRECTIVE_OUTPUT_TOTAL". Anything
    else (a subscription event, a transport, a direct "execute" call) is its own
    scope: the counter is kept per execution in a table keyed by the
    graphql-core executor, so it lasts as long as the execution. Subscription
    events share the executor of their source stream and run one after the
    other, so the entry also tracks the root response path of the current event
    (graphql-core makes a new one per event, so a source yielding the same
    object each time still restarts) and begins a new counter when it changes.
    The entry never holds the root value, which may reference the executor. An
    info without an executor falls back to a bounded table keyed by the identity
    of the variable values and root value; its entries hold both objects, so an
    identity can only match while its execution is alive.

    Args:
        info: The GraphQL resolve info for the field.
        grown: Characters the directive added to the value (0 only checks).
        directive_name: Directive name, used in the error message.

    Raises:
        GraphQLError: When the request has produced more directive text than
            "MAX_DIRECTIVE_OUTPUT_TOTAL" allows.
    """
    maximum = graphql_api_settings.MAX_DIRECTIVE_OUTPUT_TOTAL
    if maximum is None:
        return
    shared = None if is_subscription(info) else current_request_budget()
    with _EXECUTIONS.lock:
        if shared is None:
            counter = _EXECUTIONS.get(info, RequestBudget)
        else:
            counter = shared
        counter.used += grown
        used = counter.used
    if used > maximum:
        raise GraphQLError(
            f"@{directive_name} output exceeds the request budget "
            f"MAX_DIRECTIVE_OUTPUT_TOTAL={maximum}."
        )


class GraphQLDirectiveMiddleware:
    """Middleware that processes custom GraphQL directives during execution.

    Wraps each field resolver so that any custom directive registered on the
    field (via the global registry) is applied to the resolved value, in field
    declaration order. The built-in "@skip" / "@include" directives are left to
    graphql-core and ignored here.
    """

    def resolve(
        self,
        next: Callable[..., Any],
        root: Any,
        info: GraphQLResolveInfo,
        **kwargs: Any,
    ) -> Any:
        """Process field resolution with directive handling.

        Args:
            next: The next resolver in the middleware chain.
            root: The root value passed to the resolver.
            info: The GraphQL resolve info for the field.
            **kwargs: The field arguments forwarded to the next resolver.

        Returns:
            The field value after applying any custom directives.
        """
        result = next(root, info, **kwargs)
        return self.__process_value(result, root, info, **kwargs)

    def __process_value(
        self,
        value: Any,
        root: Any,
        info: GraphQLResolveInfo,
        **kwargs: Any,
    ) -> Any:
        """Apply each custom directive on the field to the resolved value.

        Args:
            value: The resolved field value.
            root: The root value passed to the resolver.
            info: The GraphQL resolve info for the field.
            **kwargs: The field arguments forwarded to each directive.

        Returns:
            The value after every registered directive has been applied.
        """
        registry = get_global_registry()
        field = info.field_nodes[0]
        if not field.directives:
            return value

        if is_awaitable(value):

            async def resolve_awaitable() -> Any:
                """Apply field directives after native async resolution.

                Returns:
                    The resolved value after its directives are applied.
                """
                resolved = await value
                return self.__process_value(resolved, root, info, **kwargs)

            return _DirectiveAwaitable(resolve_awaitable)

        new_value = value
        for directive in field.directives:
            name = directive.name.value
            if name in (GraphQLIncludeDirective.name, GraphQLSkipDirective.name):
                continue

            directive_class = registry.get_directive(name)
            if directive_class is None:
                # Standard or third-party directive not handled here.
                continue
            # Refuse before producing more text once the budget is spent.
            _charge(info, 0, name)

            # Coerce the directive arguments once (resolves variables, applies
            # coercion and default values) instead of parsing the AST by hand.
            args = (
                get_directive_values(directive_class, field, info.variable_values) or {}
            )
            before = len(new_value) if isinstance(new_value, str) else 0
            new_value = directive_class.resolve(
                new_value, args, directive, root, info, **kwargs
            )
            if isinstance(new_value, str) and len(new_value) > before:
                _charge(info, len(new_value) - before, name)

        return new_value


def _selected_names(document: DocumentNode) -> tuple[set[str], set[str]]:
    """Collect every field name and every field directive name in a document.

    Operations and fragment definitions are both walked, so a field reached
    through a fragment counts like one written inline.

    Args:
        document: The parsed GraphQL document.

    Returns:
        The field names (not aliases) and the names of the directives on fields.
    """
    fields: set[str] = set()
    directives: set[str] = set()
    pending = [
        definition.selection_set
        for definition in document.definitions
        if getattr(definition, "selection_set", None)
    ]
    while pending:
        for selection in pending.pop().selections:
            if isinstance(selection, FieldNode):
                fields.add(selection.name.value)
                directives.update(d.name.value for d in selection.directives or ())
            if getattr(selection, "selection_set", None):
                pending.append(selection.selection_set)
    return fields, directives


def _stock(entry: Any, cls: type, *names: str) -> bool:
    """Return whether these methods of an entry are still the ones "cls" defines.

    Read through the instance, so a method replaced on a subclass or on the
    instance itself both count as changed.

    Args:
        entry: One middleware chain entry.
        cls: The stock middleware class.
        *names: The method names that decide when the middleware acts.

    Returns:
        True when every named method is the stock one.
    """
    return all(
        getattr(getattr(entry, name, None), "__func__", None) is getattr(cls, name)
        for name in names
    )


def _may_act(
    entry: Any, schema: GraphQLSchema, fields: set[str], directives: set[str]
) -> bool:
    """Return whether a middleware entry can act on a document with these names.

    Only the stock middleware can be dropped, and only while the methods that
    decide WHEN they act are the stock ones; anything else always runs.

    Args:
        entry: One middleware chain entry.
        schema: The executed schema.
        fields: Every field name the document selects.
        directives: Every directive name on a field of the document.

    Returns:
        False only when the entry provably does nothing for this document.
    """
    try:
        if _stock(entry, DisableIntrospectionMiddleware, "resolve"):
            return not fields.isdisjoint(_INTROSPECTION_FIELDS)
        if _stock(
            entry, AuthenticatedFieldsMiddleware, "resolve", "get_protected_fields"
        ):
            protected = _protected_fields(schema)
            # The gate's own "in" test, so a set of any shape reads the same way.
            # ponytail: any-depth names over-approximate the top-level gate; a
            # nested field sharing a protected name only keeps the middleware.
            return any(name in protected for name in fields)
        if _stock(entry, GraphQLDirectiveMiddleware, "resolve"):
            registry = get_global_registry()
            return any(
                registry.get_directive(name) is not None
                for name in directives - _BUILTIN_DIRECTIVES
            )
    except Exception:
        # Cannot tell (a protected set the gate cannot read either): keep the
        # middleware, so the request fails exactly where it did without scoping.
        return True
    return True


def middleware_for_document(
    middleware: Any, schema: GraphQLSchema, document: DocumentNode
) -> Any:
    """Return the middleware chain without the stock entries this document cannot use.

    graphql-core wraps EVERY field resolution in every middleware, but the stock
    gates act only on "__schema" / "__type", on protected top-level fields and
    on fields carrying a registered custom directive. A document selecting none
    of those runs without them, which is also what lets an alternative executor
    take a middleware-free path. Every other entry, and the chain order, is kept.

    Args:
        middleware: The chain execution would get: a list or tuple, a
            "MiddlewareManager", or None.
        schema: The executed schema.
        document: The parsed, validated document.

    Returns:
        A filtered list; or the input itself when it is None or a
        "MiddlewareManager" subclass, whose behavior cannot be seen from here.
    """
    if type(middleware) is MiddlewareManager:
        chain = middleware.middlewares
    elif isinstance(middleware, (list, tuple)):
        chain = middleware
    else:
        return middleware
    fields, directives = _selected_names(document)
    return [entry for entry in chain if _may_act(entry, schema, fields, directives)]
