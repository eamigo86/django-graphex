"""A registered account can log in with a Django session.

"registerUser" makes a non-staff account, which the admin refuses. The
Playground therefore mounts Django's "LoginView" and "LogoutView" at
"/accounts/login/" and "/accounts/logout/": after logging in, GraphiQL reads
"me" and "/graphql/secure/" stops answering 403 with the same session cookie.

Run from this directory:

    cd examples/playground
    DJANGO_SETTINGS_MODULE=config.settings python -m pytest -q --no-migrations
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

import pytest
from django.test import Client

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser

pytestmark = pytest.mark.django_db

_PASSWORD = "S3cure-pass-phrase!"
_ME = "{ me { username } }"


def _graphql(client: Client, path: str, query: str) -> Any:
    """POST a query as JSON and return the response.

    Args:
        client: The Django test client issuing the request.
        path: The GraphQL endpoint path.
        query: The GraphQL document to execute.

    Returns:
        response: The HTTP response.
    """
    return client.post(
        path, data=json.dumps({"query": query}), content_type="application/json"
    )


def _register(client: Client, username: str) -> None:
    """Create an account through the public "registerUser" mutation.

    Args:
        client: The Django test client issuing the request.
        username: The username to register.
    """
    query = (
        f'mutation {{ registerUser(username: "{username}", password: "{_PASSWORD}") '
        "{ ok error } }"
    )
    payload = _graphql(client, "/graphql/", query).json()["data"]["registerUser"]
    assert payload["ok"] is True, payload


def _login(client: Client, username: str, password: str) -> Any:
    """Load the login page, then POST credentials with its CSRF token.

    Args:
        client: A client created with "enforce_csrf_checks=True".
        username: The username to submit.
        password: The password to submit.

    Returns:
        response: The response to the login POST.
    """
    page = client.get("/accounts/login/")
    token = re.search(
        r'name="csrfmiddlewaretoken" value="([^"]+)"', page.content.decode()
    )
    assert token, "the login form carries a CSRF token"
    return client.post(
        "/accounts/login/",
        {
            "username": username,
            "password": password,
            "csrfmiddlewaretoken": token.group(1),
        },
    )


def test_the_login_page_renders_a_form(client: Client) -> None:
    """Assert GET shows a form with the credential fields.

    Args:
        client: The Django test client issuing the request.
    """
    response = client.get("/accounts/login/")

    assert response.status_code == 200
    body = response.content.decode()
    assert "<form" in body
    assert 'name="username"' in body
    assert 'name="password"' in body


def test_a_registered_user_logs_in_and_reads_me(client: Client) -> None:
    """Assert the full flow: register, log in, read "me", pass the secure gate.

    Args:
        client: The Django test client issuing the requests.
    """
    _register(client, "ada")
    secure = Client()
    assert _graphql(secure, "/graphql/secure/", _ME).status_code == 403
    browser = Client(enforce_csrf_checks=True)

    response = _login(browser, "ada", _PASSWORD)

    assert response.status_code == 302
    assert response["Location"] == "/graphql/"
    me = _graphql(browser, "/graphql/", _ME).json()
    assert me["data"]["me"]["username"] == "ada"
    assert _graphql(browser, "/graphql/secure/", _ME).status_code != 403


def test_a_wrong_password_stays_on_the_page_without_a_session(
    client: Client, django_user_model: type[AbstractBaseUser]
) -> None:
    """Assert bad credentials re-render the form with an error and no session.

    Args:
        client: The Django test client issuing the registration.
        django_user_model: The project's user model.
    """
    _register(client, "grace")
    browser = Client(enforce_csrf_checks=True)

    response = _login(browser, "grace", "not-the-password")

    assert response.status_code == 200
    assert "errorlist" in response.content.decode()
    assert "_auth_user_id" not in browser.session
    assert _graphql(browser, "/graphql/secure/", _ME).status_code == 403


def test_logout_posts_clear_the_session(client: Client) -> None:
    """Assert POST "/accounts/logout/" ends the session.

    Args:
        client: The Django test client issuing the requests.
    """
    _register(client, "linus")
    browser = Client(enforce_csrf_checks=True)
    _login(browser, "linus", _PASSWORD)
    assert _graphql(browser, "/graphql/secure/", _ME).status_code != 403
    page = browser.get("/accounts/login/").content.decode()
    assert "linus" in page
    token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page)
    assert token

    response = browser.post(
        "/accounts/logout/", {"csrfmiddlewaretoken": token.group(1)}
    )

    assert response.status_code == 302
    assert "_auth_user_id" not in browser.session
    assert _graphql(browser, "/graphql/secure/", _ME).status_code == 403
