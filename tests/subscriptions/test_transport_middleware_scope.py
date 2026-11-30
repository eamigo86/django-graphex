# -*- coding: utf-8 -*-
"""The SSE and WebSocket transports scope the stock middleware to the document.

The HTTP views hand "execute" only the stock gates a document can act on
("middleware_for_document"). Both subscription transports do the same, on the
subscribe entry and on every delivery pass, using the operation's own document.
Each case runs over both transports, with a spy on the three stock "resolve"
methods, so a gate that is skipped is proven skipped and a gate that must act is
proven to still deny.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, override_settings

pytest.importorskip("channels")

from channels.layers import InMemoryChannelLayer  # noqa: E402
from channels.testing import WebsocketCommunicator  # noqa: E402
from graphql import GraphQLSchema  # noqa: E402

from django_graphex.directives.string import UppercaseGraphQLDirective  # noqa: E402
from django_graphex.middleware import GraphQLDirectiveMiddleware  # noqa: E402
from django_graphex.security import (  # noqa: E402
    AuthenticatedFieldsMiddleware,
    DisableIntrospectionMiddleware,
)
from tests.subscriptions._sse import sse_frames  # noqa: E402
from tests.subscriptions._transport_schema import build_native_schema  # noqa: E402
from tests.subscriptions.test_security_2_0_1 import (  # noqa: E402
    _build_private_schema,
)

pytestmark = pytest.mark.django_db(transaction=True)

UPPERCASE = UppercaseGraphQLDirective()  # registers "@uppercase" globally

_PUBLIC = "subscription { post(action: CREATE) { id title } }"
_PUBLIC_DIRECTIVE = "subscription { post(action: CREATE) { id title @uppercase } }"
_PUBLIC_WITH_QUERY = (
    "query Q { __schema { queryType { name } } } "
    "subscription S { post(action: CREATE) { id title } }"
)
_PRIVATE = "subscription { secretRecord(action: CREATE) { id title } }"
_POST_DATA = {"id": 1, "title": "hello", "author": 7, "tags": [3]}
_SECRET_DATA = {"id": 7, "title": "hello"}
_STOCK = (
    AuthenticatedFieldsMiddleware,
    DisableIntrospectionMiddleware,
    GraphQLDirectiveMiddleware,
)


class _User:
    """A minimal authenticated user stand-in."""

    is_authenticated = True
    pk = 1


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Spy on the three stock middleware "resolve" methods.

    Args:
        monkeypatch: The pytest fixture that swaps the class attributes.

    Returns:
        The class names, in call order, each time a stock middleware ran.
    """
    seen: list[str] = []
    for cls in _STOCK:
        original = cls.resolve

        def spy(self: Any, *args: Any, _o: Any = original, **kw: Any) -> Any:
            seen.append(type(self).__name__)
            return _o(self, *args, **kw)

        monkeypatch.setattr(cls, "resolve", spy)
    return seen


def _directive_schema() -> GraphQLSchema:
    """Return the public schema with "@uppercase" declared, so a document may use it.

    Returns:
        A copy of the shared native schema that also declares the directive.
    """
    options = build_native_schema().to_kwargs()
    options["directives"] = (*options["directives"], UPPERCASE)
    return GraphQLSchema(**options)


def _settings() -> Any:
    """Return "override_settings" configuring the three stock middleware.

    Returns:
        The configured "override_settings" context manager.
    """
    return override_settings(
        DJANGO_GRAPHEX={
            "SCHEMA": "tests.schema.schema",
            "MIDDLEWARE": list(_STOCK),
        }
    )


def _notify(stream: str, group: str, data: dict[str, Any]) -> dict[str, Any]:
    """Build a producer-shaped "subscription.notify" envelope.

    Args:
        stream: The stream name the event belongs to.
        group: The channel-layer group the message targets.
        data: The serialized payload data.

    Returns:
        The notify message dict.
    """
    return {
        "type": "subscription.notify",
        "stream": stream,
        "group": group,
        "pk": data["id"],
        "payload": {"action": "create", "model": "tests.post", "data": data},
    }


async def _sse(
    schema: GraphQLSchema,
    query: str,
    user: Any,
    stream: str,
    data: dict[str, Any],
    operation: str | None = None,
) -> dict[str, Any]:
    """Subscribe over SSE and return the first result payload.

    Args:
        schema: The native schema.
        query: The subscription document.
        user: The request user.
        stream: The stream the event is published on.
        data: The event payload.
        operation: The operation name to select, if any.

    Returns:
        The decoded first "next" frame data.
    """
    from django_graphex.subscriptions.transports import sse

    layer = InMemoryChannelLayer()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("channels.layers.get_channel_layer", lambda *a, **k: layer)
        request = RequestFactory().post(
            "/sse",
            data=json.dumps({"query": query, "operationName": operation}),
            content_type="application/json",
        )
        request.user = user
        response = await sse.subscription_sse_view(schema=schema)(request)
        started = sse.get_started_source(response)
        if started is not None:
            group = started.joined_groups[0]
            await layer.group_send(group, _notify(stream, group, data))
        aiter = sse_frames(response).__aiter__()
        chunk = await asyncio.wait_for(aiter.__anext__(), timeout=2.0)
        await aiter.aclose()
    text = chunk.decode() if isinstance(chunk, bytes) else chunk
    return json.loads(text.split("data: ", 1)[1])


async def _ws(
    schema: GraphQLSchema,
    query: str,
    user: Any,
    stream: str,
    data: dict[str, Any],
    operation: str | None = None,
) -> dict[str, Any]:
    """Subscribe over WebSocket and return the first result payload.

    Args:
        schema: The native schema.
        query: The subscription document.
        user: The scope user.
        stream: The stream the event is published on.
        data: The event payload.
        operation: The operation name to select, if any.

    Returns:
        The "payload" of the first "next" or "error" message.
    """
    from django_graphex.subscriptions.transports import ws

    layer = InMemoryChannelLayer()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("channels.layers.get_channel_layer", lambda *a, **k: layer)
        app = ws.subscription_ws_consumer(schema=schema, init_timeout=5.0)
        communicator = WebsocketCommunicator(
            app.as_asgi(), "/graphql/", subprotocols=["graphql-transport-ws"]
        )
        communicator.scope["user"] = user
        assert (await communicator.connect())[0]
        await communicator.send_json_to({"type": "connection_init"})
        await communicator.receive_json_from(timeout=2)
        await communicator.send_json_to(
            {
                "id": "1",
                "type": "subscribe",
                "payload": {"query": query, "operationName": operation},
            }
        )
        await asyncio.sleep(0.3)
        live = ws.get_live_consumer(communicator.scope)
        started = live.started_source("1") if live is not None else None
        if started is not None:
            group = started.joined_groups[0]
            await layer.group_send(group, _notify(stream, group, data))
        message = await communicator.receive_json_from(timeout=2)
        await communicator.disconnect()
    return message["payload"]


def _first(transport: str) -> Any:
    """Return the "first result" driver for a transport name.

    Args:
        transport: "sse" or "ws".

    Returns:
        The matching async driver.
    """
    return _sse if transport == "sse" else _ws


transports = pytest.mark.parametrize("transport", ["sse", "ws"])


@transports
async def test_document_without_a_gate_runs_no_stock_middleware(
    transport: str, calls: list[str]
) -> None:
    """A document no stock gate can act on runs none of them, subscribe or delivery.

    Args:
        transport: The transport under test.
        calls: The stock middleware call spy.
    """
    with _settings():
        payload = await _first(transport)(
            build_native_schema(), _PUBLIC, _User(), "posts", _POST_DATA
        )
    assert payload["data"]["post"]["title"] == "hello"
    assert calls == []


@transports
async def test_private_field_still_denies_an_anonymous_subscriber(
    transport: str, calls: list[str]
) -> None:
    """A protected field keeps AuthenticatedFieldsMiddleware and its denial.

    Args:
        transport: The transport under test.
        calls: The stock middleware call spy.
    """
    with _settings():
        payload = await _first(transport)(
            _build_private_schema(), _PRIVATE, AnonymousUser(), "secret_records", {}
        )
    assert "Authentication required." in json.dumps(payload)
    assert set(calls) == {"AuthenticatedFieldsMiddleware"}


@transports
async def test_delivery_pass_keeps_the_gate_for_a_private_field(
    transport: str, calls: list[str]
) -> None:
    """An authenticated subscriber's delivery pass still runs only the auth gate.

    Args:
        transport: The transport under test.
        calls: The stock middleware call spy.
    """
    with _settings():
        payload = await _first(transport)(
            _build_private_schema(), _PRIVATE, _User(), "secret_records", _SECRET_DATA
        )
    assert payload["data"]["secretRecord"] == {"id": "7", "title": "hello"}
    # Subscribe entry plus the delivery root field and its two children.
    assert len(calls) > 1
    assert set(calls) == {"AuthenticatedFieldsMiddleware"}


@transports
async def test_custom_directive_keeps_its_middleware(
    transport: str, calls: list[str]
) -> None:
    """A custom directive on a field keeps GraphQLDirectiveMiddleware only.

    Args:
        transport: The transport under test.
        calls: The stock middleware call spy.
    """
    with _settings():
        payload = await _first(transport)(
            _directive_schema(), _PUBLIC_DIRECTIVE, _User(), "posts", _POST_DATA
        )
    assert payload["data"]["post"]["title"] == "HELLO"
    assert set(calls) == {"GraphQLDirectiveMiddleware"}


@transports
async def test_introspection_in_the_document_keeps_its_gate(
    transport: str, calls: list[str]
) -> None:
    """A document selecting "__schema" anywhere keeps DisableIntrospectionMiddleware.

    Args:
        transport: The transport under test.
        calls: The stock middleware call spy.
    """
    with _settings():
        payload = await _first(transport)(
            build_native_schema(),
            _PUBLIC_WITH_QUERY,
            _User(),
            "posts",
            _POST_DATA,
            "S",
        )
    assert payload["data"]["post"]["title"] == "hello"
    assert set(calls) == {"DisableIntrospectionMiddleware"}
