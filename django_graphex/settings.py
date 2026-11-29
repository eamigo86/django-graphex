"""Settings configuration for django-graphex.

This module provides configuration management for the django-graphex
package, including pagination, caching, schema/middleware and other global
settings. Everything is read from the SINGLE "DJANGO_GRAPHEX" Django-setting
namespace, exposed through the "graphql_api_settings" singleton.

Migration note (v1.x -> v2.0): the legacy graphene-django "GRAPHENE" namespace
is renamed to "DJANGO_GRAPHEX" (its schema/middleware/subscription keys are
merged into this package's own settings dict — there is no separate namespace).
"""

from __future__ import annotations

from difflib import get_close_matches
from math import isfinite
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.checks import Warning as CheckWarning
from django.core.exceptions import ImproperlyConfigured
from django.test.signals import setting_changed
from django.utils.module_loading import import_string

if TYPE_CHECKING:
    from django.apps import AppConfig
    from django.core.checks import CheckMessage

DEFAULTS = {
    # Pagination
    # Dotted path (or class) of the default paginator applied to list fields
    # that don't set their own. None disables default pagination.
    "DEFAULT_PAGINATION_CLASS": "django_graphex.paginations.LimitOffsetGraphqlPagination",
    "DEFAULT_PAGE_SIZE": 100,  # page size when the client omits one (None = no default)
    "MAX_PAGE_SIZE": None,  # hard ceiling on the effective page size (None = no cap)
    # Response shaping & cache
    "CLEAN_RESPONSE": False,  # strip null values from the response payload
    "CACHE_ACTIVE": False,  # enable per-request response caching in GraphQLView
    "CACHE_TIMEOUT": 300,  # response cache TTL in seconds (default 5 min)
    # "global" invalidates every GraphQL response identity after a mutation;
    # "identity" preserves the narrower 3.0 per-identity policy.
    "CACHE_INVALIDATION_SCOPE": "global",
    # In-process bound (per LRU) for the parse+validate document cache. graphql-
    # core re-parses and re-validates the identical document on every request; a
    # small replayed document set makes both memoizable. The parse cache maps
    # query text -> DocumentNode (immutable AST); the validation cache is keyed by
    # the schema OBJECT (a per-schema sub-cache) so a permission-pruned schema
    # never serves another schema's verdict. 0 disables both caches entirely.
    "DOCUMENT_CACHE_MAXSIZE": 128,
    # Per-entry bound (characters of query text) for those caches. A longer
    # document is parsed/validated but never retained, so worst-case retained
    # text is DOCUMENT_CACHE_MAXSIZE x this value. None = no per-entry bound.
    "DOCUMENT_CACHE_MAX_QUERY_LENGTH": 65_536,
    # Queryset optimization (N+1)
    # Apply nested select_related / prefetch_related derived from the query.
    "OPTIMIZE_QUERYSET": True,
    # Also narrow columns with .only() across the select_related span.
    # Conservative (keeps pk/FK/ordering, skips computed-field models); set to
    # False if your models read non-selected columns in properties/resolvers.
    "OPTIMIZE_ONLY_FIELDS": True,
    # Enable DB-side ROW_NUMBER window slicing for reverse-FK nested paginated
    # lists (LimitOffset and Page paginators). Set to False to opt out globally
    # and fall back to the in-memory order+slice path (exact pre-Phase-C
    # behavior).
    "OPTIMIZE_NESTED_PAGINATION": True,
    # Subscriptions: "id_only" (default) makes change notifications carry only
    # {<pk field name>: <pk>} and skip serializing the instance; "full" serializes
    # the full instance with the subscription's backend. Can be overridden per subscription
    # with `Meta.payload_mode` ("full" | "id_only").
    "SUBSCRIPTION_PAYLOAD_MODE": "id_only",
    # HTTP/view hardening
    # Maximum number of operations permitted in a single batch request.
    # Batch requests exceeding this limit are rejected with HTTP 400.
    # Default 10 is a pragmatic safety cap against request-amplification DoS.
    # Set to None to allow batches of any length (current pre-v1.2.1 behavior,
    # not recommended for public APIs — use only when you control all clients
    # and have independent rate limiting at the gateway/proxy level).
    "MAX_BATCH_SIZE": 10,
    # Require the "X-Requested-With" header on a POST whose content type a
    # browser can send cross-site with NO CORS preflight (form-urlencoded,
    # multipart, text/plain, or no content type at all). The endpoint is
    # csrf_exempt, so without this a cross-site <form> submit executes with the
    # victim's session cookie. The header is not CORS-safelisted, so demanding
    # it forces the preflight a forged request cannot pass. Requests sent as
    # "application/json" / "application/graphql" already require a preflight and
    # are never asked for it. Set to False only if a client cannot add the
    # header AND the endpoint is protected some other way.
    "REQUIRE_CSRF_HEADER": True,
    # Security middlewares
    # Allow __schema/__type introspection (DisableIntrospectionMiddleware).
    "ALLOW_INTROSPECTION": False,
    # Let superusers bypass the introspection block.
    "INTROSPECTION_ALLOW_SUPERUSER": True,
    # Extra top-level field names requiring auth (AuthenticatedFieldsMiddleware)
    # when not using DjangoGraphQLSchema.
    "PROTECTED_FIELDS": (),
    # Restrict the AUTHENTICATED endpoint (AuthenticatedGraphQLView) to members
    # of this Django auth Group (by name). "" (default) disables the gate (zero
    # impact). Non-members get HTTP 403 before any GraphQL parsing/execution; an
    # ACTIVE SUPERUSER always passes (hardcoded bypass). The public GraphQLView
    # is NOT affected. Not an import string.
    "API_ACCESS_GROUP": "",
    # Serve each AUTHENTICATED request (AuthenticatedGraphQLView) a permission-
    # scoped pruned schema: fields whose required perms the caller lacks are
    # ABSENT (a pruned field reads as "Cannot query field", not an authz error).
    # Read PER-REQUEST. Default False = byte-identical to today (feature inert).
    # An active superuser always gets the full schema; a non-superuser whose
    # pruned Query root is empty gets the endpoint's generic 403. The public
    # GraphQLView is NEVER pruned. Requires a labeled DjangoGraphQLSchema.
    "PERMISSION_SCOPED_SCHEMA": False,
    # In-process LRU bound (signature -> pruned schema) for PERMISSION_SCOPED_
    # SCHEMA. Entries are keyed by the caller's permission signature (perms ∩
    # schema label-set), never by user id, so distinct permission profiles share
    # one entry. Least-recently-used entries evict past this cap. Benchmark-
    # calibrated (64 holds a realistic ~50-signature working set at ~97% hit
    # rate for a few KiB each); raise it only if you have many distinct profiles.
    "PERMISSION_SCHEMA_CACHE_MAXSIZE": 64,
    # Global default maximum query depth (nested object levels) enforced by
    # DepthLimitValidationRule. None disables the global limit; per-type
    # `Meta.max_depth` still applies on top of (or instead of) it.
    "MAX_QUERY_DEPTH": None,
    # Query cost analysis (CostLimitValidationRule). Estimated cost of a query is
    # `own_cost + pagination_multiplier * sum(children)`; scalars cost 0, object/
    # list fields cost 1 unless a type declares `Meta.complexity`.
    "MAX_QUERY_COST": None,  # None disables the budget (queries are never blocked)
    "EXPOSE_QUERY_COST": False,  # True -> add `extensions.cost` to responses
    # Per-field @replace output cap in Unicode characters (not encoded bytes).
    # None restores the former uncapped behavior.
    "MAX_REPLACE_OUTPUT_LENGTH": 1_000_000,
    # Per-HTTP-request budget (Unicode characters) for text GROWN by directives,
    # summed over every field, alias and row, and shared by all items of a batch.
    # A subscription event has its own. None disables it.
    "MAX_DIRECTIVE_OUTPUT_TOTAL": 10_000_000,
    # Cost added for each custom directive use on a field (0 = directives are free).
    "COST_DIRECTIVE": 0,
    # Weight of each requested row of an object list (0 = rows are free, and a
    # type's Meta.complexity no longer weighs its rows).
    "COST_ROW_WEIGHT": 1,
    # Multiplier for a list field whose page size is unknown (no literal/variable
    # value and no MAX_PAGE_SIZE cap to fall back to).
    "DEFAULT_LIST_MULTIPLIER": 10,
    # Argument names treated as a list's page size when costing a field.
    "COST_PAGINATION_ARGS": ("limit", "page_size", "first", "last"),
    # Native filtering: the base lookup set every filterable field receives when
    # `Meta.filter_fields` declares a field in list form (text/ordered fields
    # also get type-specific lookups on top). See `filtering/lookups.py`.
    "COMMON_FILTER_LOOKUPS": ("exact", "in", "isnull"),
    # Optimizer safety net: when True, any exception raised inside the queryset
    # optimization block degrades to the un-optimized queryset and logs a WARNING
    # instead of surfacing a 500. Default False (fail loud).
    "OPTIMIZER_SAFE_MODE": False,
    # Per-operation-execution (each batch item is its own), per-walker cap on
    # the selection contexts the queryset
    # optimizer expands. A fragment reached through distinct relation paths
    # describes exponentially many select/prefetch lookups, so no memo can plan
    # it in linear time. Past the cap the optimizer stops planning deeper
    # relations (results stay correct; those relations load lazily). Far above
    # any realistic document. None disables the cap.
    "OPTIMIZER_WORK_BUDGET": 2000,
    # Inject DB annotations declared via AnnotatedField only when the field is
    # selected in the GraphQL query. This is the DEPENDABLE runtime kill-switch
    # for annotation injection — independent of OPTIMIZE_ONLY_FIELDS.
    # Child annotations inject even with .only() narrowing off (the prefetch-
    # narrow pass fires on EITHER setting — see utils §6).
    # NOTE: OPTIMIZER_SAFE_MODE does NOT cover errors from a malformed Expression
    # that raises FieldError at SQL-eval time (outside the build boundary). Set
    # this False to disable injection entirely without a code change.
    "OPTIMIZE_ANNOTATED_FIELDS": True,
    # ---------------------------------------------------------------------------
    # File uploads (multipart parts and opt-in Base64FileInput)
    # ---------------------------------------------------------------------------
    # Maximum size (bytes) of each received multipart file and decoded base64
    # upload. REQUIRED when Base64FileInput is used; raises ImproperlyConfigured
    # if unset and no per-field override is given. A per-field max_size= kwarg on
    # to_uploaded_file() / decode_base64_file() overrides this global cap.
    # None leaves multipart files without a per-file cap; MAX_REQUEST_BODY_SIZE
    # remains the separate whole-request limit.
    # Example: 5 * 1024 * 1024  →  5 MB
    "MAX_UPLOAD_SIZE": None,
    # Maximum total HTTP request body length (bytes) enforced by
    # BaseGraphQLView.dispatch BEFORE the JSON body is parsed. This is the
    # primary memory-safety cap: the base64 string is already in RAM once the
    # JSON body is parsed, so this guard prevents it from ever loading beyond
    # the threshold. None disables the guard (not recommended for public APIs).
    # The per-field decoded-size pre-check in decode_base64_file() is a
    # secondary guard that saves the decode allocation. Both guards compose:
    # peak memory ≈ body_size + MAX_UPLOAD_SIZE (batch runs sequentially).
    # For batch requests, this cap applies to the total body of all operations.
    # Example: 20 * 1024 * 1024  →  20 MB total body
    "MAX_REQUEST_BODY_SIZE": None,
    # ---------------------------------------------------------------------------
    # Schema / middleware (formerly a separate schema namespace; the key names
    # are kept close to graphene-django's for familiarity).
    # ---------------------------------------------------------------------------
    # Dotted path (or object) of the schema GraphQLView serves when no schema=
    # is passed to .as_view(). None = you must pass schema= explicitly.
    "SCHEMA": None,
    "SCHEMA_OUTPUT": "schema.json",  # default output file for the graphql_schema command
    "SCHEMA_INDENT": 2,  # JSON indent for graphql_schema output
    # GraphQL execution middleware (dotted paths or objects); the view's default
    # when middleware= is not passed. Bundled security middlewares plug in here.
    "MIDDLEWARE": (),
    # WebSocket subscription endpoint path advertised to clients (None = default).
    "SUBSCRIPTION_PATH": None,
    # Wrap each mutation in transaction.atomic() so a failure rolls back its writes.
    "ATOMIC_MUTATIONS": False,
    # Cap the number of GraphQL validation errors returned (None = no cap).
    "MAX_VALIDATION_ERRORS": None,
    # graphql-transport-ws: seconds the server waits for the first
    # ``connection_init`` after the socket opens before closing with 4408
    # (``connectionInitWaitTimeout``). The transport factory may override it.
    "SUBSCRIPTION_CONNECTION_INIT_TIMEOUT": 3.0,
    # Maximum number of concurrent subscriptions ONE graphql-transport-ws socket
    # may hold. A subscribe past the limit is rejected with an "error" frame;
    # the socket and its running operations survive. Default 50 is a pragmatic
    # safety cap: every live operation joins its own channel-layer group, so an
    # unbounded socket is a cheap amplification vector, and 50 concurrent
    # subscriptions on a SINGLE connection is already pathological.
    # Set to None to allow any number (pre-cap behavior, not recommended for
    # public endpoints — use only when you control all clients).
    "MAX_SUBSCRIPTIONS_PER_CONNECTION": 50,
    # SSE controls are independent and inert until explicitly enabled.
    "SSE_HEARTBEAT_ENABLED": False,
    "SSE_HEARTBEAT_INTERVAL": 15,
    "SSE_CONNECTION_LIMIT_ENABLED": False,
    "SSE_MAX_CONNECTIONS_PER_USER": 5,
    "SSE_CONNECTION_REDIS_URL": None,
}


# List of settings that may be in string import notation.
IMPORT_STRINGS = ("DEFAULT_PAGINATION_CLASS", "MIDDLEWARE", "SCHEMA")

#: Limits whose boundary value used to mean the OPPOSITE of what an operator
#: writing it can intend, mapped to (smallest usable value, remedy). Zero was a
#: second, silent way to disable the depth and cost guards, and a negative
#: enforced a budget no query could meet while naming that negative in the
#: error; the cache bound at zero quietly restored the default 64. Each is now
#: refused where every reader routes through, so the mistake surfaces as a
#: configuration error instead of as a guard that is not running. The batch,
#: body, and document-cache bounds allow zero but reject negative integers.
LIMIT_MINIMUMS = {
    "MAX_QUERY_DEPTH": (1, "Use None to disable the global depth guard."),
    "MAX_QUERY_COST": (1, "Use None to disable the cost budget."),
    "MAX_REPLACE_OUTPUT_LENGTH": (1, "Use None to disable the output cap."),
    "MAX_DIRECTIVE_OUTPUT_TOTAL": (1, "Use None to disable the output budget."),
    "OPTIMIZER_WORK_BUDGET": (1, "Use None to disable the optimizer work cap."),
    "PERMISSION_SCHEMA_CACHE_MAXSIZE": (
        0,
        "Use 0 to cache nothing, or None to keep the calibrated default.",
    ),
    "MAX_BATCH_SIZE": (
        0,
        "Use 0 to allow no batch operations, or None to remove the cap.",
    ),
    "MAX_REQUEST_BODY_SIZE": (
        0,
        "Use 0 to allow no request-body bytes, or None to disable the body-size guard.",
    ),
    "DOCUMENT_CACHE_MAXSIZE": (
        0,
        "Use 0 to disable both document caches, or None to leave them unbounded.",
    ),
    "DOCUMENT_CACHE_MAX_QUERY_LENGTH": (
        0,
        "Use 0 to cache no document, or None to remove the per-entry bound.",
    ),
}

#: Enumerated settings whose misspelling would silently select an undefined
#: security/correctness policy if accepted verbatim.
SETTING_CHOICES = {
    "CACHE_INVALIDATION_SCOPE": frozenset({"global", "identity"}),
}

_SSE_BOOLEAN_SETTINGS = frozenset(
    {"SSE_HEARTBEAT_ENABLED", "SSE_CONNECTION_LIMIT_ENABLED"}
)


def _validate_sse_setting(value: Any, attr: str, namespace: str) -> None:
    """Reject malformed SSE controls before the streaming response is opened.

    Args:
        value: The configured value.
        attr: The SSE setting key.
        namespace: The containing Django setting namespace.

    Raises:
        ImproperlyConfigured: If the value cannot safely drive this control.
    """
    valid = True
    if attr in _SSE_BOOLEAN_SETTINGS:
        valid = isinstance(value, bool)
    elif attr == "SSE_HEARTBEAT_INTERVAL":
        valid = (
            not isinstance(value, bool)
            and isinstance(value, (int, float))
            and isfinite(value)
            and value > 0
        )
    elif attr == "SSE_MAX_CONNECTIONS_PER_USER":
        valid = not isinstance(value, bool) and isinstance(value, int) and value > 0
    elif attr == "SSE_CONNECTION_REDIS_URL":
        valid = value is None or (
            isinstance(value, str) and value.startswith(("redis://", "rediss://"))
        )
    if not valid:
        raise ImproperlyConfigured(f"{namespace}['{attr}'] has an invalid value.")


class _BaseAPISettings:
    """Read a namespaced Django setting with defaults and import strings.

    Self-contained (no DRF dependency): mirrors the small slice of DRF's
    APISettings the package used, so django-graphex imports
    without djangorestframework installed. A subclass/instance reads one
    Django setting namespace (DJANGO_GRAPHEX), resolving missing keys from
    defaults and dotted import-path strings for keys listed in
    import_strings.
    """

    def __init__(
        self,
        user_settings: dict[str, Any] | None = None,
        defaults: dict[str, Any] | None = None,
        import_strings: tuple[str, ...] | None = None,
        setting_name: str = "",
    ) -> None:
        """Initialize the settings reader.

        Args:
            user_settings: Explicit user settings (else read from Django).
            defaults: The default values mapping.
            import_strings: Keys whose string values are import paths.
            setting_name: The Django setting namespace to read (e.g.
                "DJANGO_GRAPHEX"); also used in error messages.
        """
        if user_settings:
            self._user_settings = user_settings
        self.defaults = defaults or {}
        self.import_strings = import_strings or ()
        self.setting_name = setting_name

    @property
    def user_settings(self) -> dict[str, Any]:
        """Return the namespaced Django setting mapping (cached)."""
        if not hasattr(self, "_user_settings"):
            self._user_settings = getattr(settings, self.setting_name, {})
        return self._user_settings

    def __getattr__(self, attr: str) -> Any:
        """Resolve a setting from user settings, falling back to defaults.

        Args:
            attr: The setting name.

        Returns:
            The (possibly import-resolved) setting value.

        Raises:
            AttributeError: If attr is not a known setting.
            ImproperlyConfigured: If attr is a limit set below the smallest
                value that means anything.
        """
        if attr not in self.defaults:
            raise AttributeError(f"Invalid {self.setting_name} setting: '{attr}'")
        try:
            value = self.user_settings[attr]
        except KeyError:
            value = self.defaults[attr]
        if attr in self.import_strings:
            value = _perform_import(value, attr)
        if attr in LIMIT_MINIMUMS:
            _validate_limit(value, attr, self.setting_name)
        if (
            attr in ("MAX_REPLACE_OUTPUT_LENGTH", "MAX_DIRECTIVE_OUTPUT_TOTAL")
            and value is not None
            and (isinstance(value, bool) or not isinstance(value, int))
        ):
            raise ImproperlyConfigured(
                f"{self.setting_name}['{attr}'] must be a positive integer or None."
            )
        if attr == "COST_DIRECTIVE" and (
            isinstance(value, bool) or not isinstance(value, int) or value < 0
        ):
            raise ImproperlyConfigured(
                f"{self.setting_name}['COST_DIRECTIVE'] = {value!r} must be a "
                "non-negative integer (0 makes directives free)."
            )
        if attr == "COST_ROW_WEIGHT" and (
            isinstance(value, bool) or not isinstance(value, int) or value < 0
        ):
            raise ImproperlyConfigured(
                f"{self.setting_name}['COST_ROW_WEIGHT'] = {value!r} must be a "
                "non-negative integer (0 disables row weighting)."
            )
        if attr in SETTING_CHOICES:
            _validate_choice(value, attr, self.setting_name)
        if attr.startswith("SSE_"):
            _validate_sse_setting(value, attr, self.setting_name)
        setattr(self, attr, value)
        return value

    def reload(self) -> None:
        """Clear all cached setting values and re-read from Django on next access.

        Called by reload_api_settings when setting_changed fires so that
        override_settings(...) works correctly in tests without replacing the
        singleton object (which would break any from .settings import
        graphql_api_settings bindings held in other modules).
        """
        # Remove the cached _user_settings dict so the property re-reads from Django.
        self.__dict__.pop("_user_settings", None)
        # Remove any individually cached setting attributes (set via setattr in __getattr__).
        for key in list(self.defaults):
            self.__dict__.pop(key, None)


class GraphQLAPISettings(_BaseAPISettings):
    """Read the "DJANGO_GRAPHEX" settings namespace.

    Binds the base reader to the "DJANGO_GRAPHEX" namespace with this package's
    "DEFAULTS" and "IMPORT_STRINGS", so callers get a ready-to-use singleton.
    """

    def __init__(
        self,
        user_settings: dict[str, Any] | None = None,
        defaults: dict[str, Any] | None = None,
        import_strings: tuple[str, ...] | None = None,
    ) -> None:
        """Initialize the reader bound to the "DJANGO_GRAPHEX" namespace.

        Args:
            user_settings: Explicit user settings (else read from Django).
            defaults: The default values mapping (defaults to "DEFAULTS").
            import_strings: Keys whose string values are import paths
                (defaults to "IMPORT_STRINGS").
        """
        super().__init__(
            user_settings,
            defaults or DEFAULTS,
            import_strings or IMPORT_STRINGS,
            "DJANGO_GRAPHEX",
        )


#: Limits that are strictly integer or None. The older limits keep their
#: lenient type policy; these were added later and are compared or sliced
#: directly, so a string fails on every request and "True" silently means 1.
_STRICT_INTEGER_LIMITS = frozenset(
    {"OPTIMIZER_WORK_BUDGET", "DOCUMENT_CACHE_MAX_QUERY_LENGTH"}
)


def _validate_limit(value: Any, key: str, setting_name: str) -> None:
    """Refuse a limit below its smallest useful value, or of the wrong type.

    "None" is every one of these keys' documented off switch. For the keys in
    "_STRICT_INTEGER_LIMITS" only an integer (not a boolean) is accepted; for
    the others a non-integer is somebody else's error to report.

    Args:
        value: The resolved setting value.
        key: The limit key being read (a key of "LIMIT_MINIMUMS").
        setting_name: The Django setting namespace (for the message).

    Raises:
        ImproperlyConfigured: When "value" is not an integer or None, or is an
            integer below the minimum.
    """
    if value is None:
        return
    strict = key in _STRICT_INTEGER_LIMITS
    if strict and (isinstance(value, bool) or not isinstance(value, int)):
        raise ImproperlyConfigured(
            "{}['{}'] = {!r} must be an integer or None.".format(
                setting_name, key, value
            )
        )
    minimum, remedy = LIMIT_MINIMUMS[key]
    if not isinstance(value, int) or value >= minimum:
        return
    raise ImproperlyConfigured(
        "{}['{}'] = {!r} is below the minimum of {}, so it cannot mean what "
        "it says. {}".format(setting_name, key, value, minimum, remedy)
    )


def _validate_choice(value: Any, key: str, setting_name: str) -> None:
    """Refuse a value outside an enumerated setting's supported policies.

    Args:
        value: The resolved setting value.
        key: The setting key being read (a key of SETTING_CHOICES).
        setting_name: The Django setting namespace (for the message).

    Raises:
        ImproperlyConfigured: When value is not a supported choice.
    """
    choices = SETTING_CHOICES[key]
    if isinstance(value, str) and value in choices:
        return
    raise ImproperlyConfigured(
        "{}['{}'] = {!r} is invalid. Choose one of: {}.".format(
            setting_name, key, value, ", ".join(sorted(choices))
        )
    )


def _perform_import(value: Any, setting_name: str) -> Any:
    """Resolve dotted import-path strings in a setting value.

    Args:
        value: The raw setting value (string, list/tuple, or already resolved).
        setting_name: The setting key (for error messages).

    Returns:
        The value with any import-path strings resolved to objects.

    Raises:
        ImportError: If an import-path string cannot be imported.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return _import_from_string(value, setting_name)
    if isinstance(value, (list, tuple)):
        return [
            _import_from_string(item, setting_name) if isinstance(item, str) else item
            for item in value
        ]
    return value


def _import_from_string(value: str, setting_name: str) -> Any:
    """Import an object from its dotted path.

    Args:
        value: The dotted import path ("pkg.module.Object").
        setting_name: The setting key (for error messages).

    Returns:
        The imported object.

    Raises:
        ImportError: If the path cannot be imported.
    """
    try:
        return import_string(value)
    except ImportError as exc:
        raise ImportError(
            "Could not import '{}' for setting '{}'. {}: {}.".format(
                value, setting_name, exc.__class__.__name__, exc
            )
        )


#: The single reader for every django-graphex setting (the ``DJANGO_GRAPHEX``
#: namespace), including the schema/middleware/subscription keys that used to
#: live in a separate schema-settings dict.
graphql_api_settings = GraphQLAPISettings(None, DEFAULTS, IMPORT_STRINGS)


def reload_api_settings(*args: Any, **kwargs: Any) -> None:
    """Clear the cached settings on the singleton when "DJANGO_GRAPHEX" changes.

    Keeps "override_settings(DJANGO_GRAPHEX=...)" working in tests. Uses
    "singleton.reload()" rather than replacing the object so that any
    "from .settings import graphql_api_settings" bindings in other modules
    continue to reference the correct (updated) singleton.

    Args:
        *args: positional arguments from the "setting_changed" signal.
        **kwargs: keyword arguments from the signal, including "setting".
    """
    setting = kwargs.get("setting")
    if setting == "DJANGO_GRAPHEX":
        graphql_api_settings.reload()


setting_changed.connect(reload_api_settings)


def check_unknown_settings(
    app_configs: list[AppConfig] | None = None, **kwargs: Any
) -> list[CheckMessage]:
    """Report keys of the "DJANGO_GRAPHEX" dict that are not real settings.

    An unknown key is silently dropped by the reader, so the setting it was
    meant to configure keeps its library default: a misspelled cap
    ("MAX_PAGE_SIZ") or security flag ("CACHE_ACTIV") does nothing at all.
    This is a WARNING and never an exception, so an app that starts today
    keeps starting. Registered from "DjangoGraphexConfig.ready" under
    "Tags.compatibility", so "manage.py check" surfaces it.

    Args:
        app_configs: The app configs Django is checking, or None for all
            (unused: the setting is global).
        **kwargs: Extra arguments passed by the checks framework.

    Returns:
        A single-element list carrying the warning when unknown keys exist,
        otherwise an empty list.
    """
    unknown = sorted(set(graphql_api_settings.user_settings) - set(DEFAULTS))
    if not unknown:
        return []
    hints = []
    for key in unknown:
        closest = get_close_matches(key, DEFAULTS, n=1)
        hints.append(
            "'{}' -> did you mean '{}'?".format(key, closest[0])
            if closest
            else "'{}' has no close match — remove it.".format(key)
        )
    return [
        CheckWarning(
            "Unknown DJANGO_GRAPHEX setting(s) {!r}. They are IGNORED, so the "
            "setting they were meant to configure keeps its default.".format(unknown),
            hint=" ".join(hints),
            id="django_graphex.W001",
        )
    ]
