"""The upload content check: leading bytes must match the file extension.

"Document.attached_file" already restricts the extension, but a name proves
nothing: "x.png" can hold HTML. "validate_upload_signature" compares the
leading bytes with the extension's signature, and both upload paths (base64
"uploadDocument" and multipart "documentCreate") apply it through the model
field validators.

Run from this directory:

    cd examples/playground
    DJANGO_SETTINGS_MODULE=config.settings python -m pytest -q --no-migrations
"""

from __future__ import annotations

import base64
import json
from typing import TYPE_CHECKING, Any

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

if TYPE_CHECKING:
    from pathlib import Path

    from django.test import Client

pytestmark = pytest.mark.django_db

_PDF = b"%PDF-1.4\n%%EOF"
_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 8
_GIF = b"GIF89a" + b"\x00" * 8
_VALID = [
    ("a.pdf", _PDF),
    ("a.png", _PNG),
    ("a.jpg", _JPEG),
    ("a.JPEG", _JPEG),
    ("a.gif", _GIF),
    ("a.gif", b"GIF87a" + b"\x00" * 8),
    ("a.txt", "héllo, wörld".encode()),
]
_SPOOFED = [
    ("a.png", b"<html><script>alert(1)</script></html>"),
    ("a.pdf", b"<html></html>"),
    ("a.jpg", _PNG),
    ("a.gif", _JPEG),
    ("a.txt", b"hello\x00world"),
    ("a.txt", b"\xff\xfe\xfa invalid utf-8"),
]


@pytest.fixture(autouse=True)
def _media_in_tmp(settings: Any, tmp_path: Path) -> None:
    """Point "MEDIA_ROOT" at a temporary directory for every test here.

    Args:
        settings: The pytest-django settings fixture, reverted after the test.
        tmp_path: The per-test temporary directory to store uploads in.
    """
    settings.MEDIA_ROOT = tmp_path


def _base64(client: Client, filename: str, content: bytes) -> dict[str, Any]:
    """Upload through the base64 "uploadDocument" mutation.

    Args:
        client: The Django test client issuing the request.
        filename: The file name to declare.
        content: The raw file bytes.

    Returns:
        payload: The decoded "uploadDocument" payload.
    """
    data = base64.b64encode(content).decode()
    query = (
        f'mutation {{ uploadDocument(name: "x", file: {{ filename: "{filename}", '
        f'data: "{data}", contentType: "application/octet-stream" }}) '
        "{ ok error } }"
    )
    response = client.post(
        "/graphql/", data=json.dumps({"query": query}), content_type="application/json"
    )
    return response.json()["data"]["uploadDocument"]


def _multipart(client: Client, filename: str, content: bytes) -> dict[str, Any]:
    """Upload through the multipart "documentCreate" mutation.

    Args:
        client: The Django test client issuing the request.
        filename: The file name to declare.
        content: The raw file bytes.

    Returns:
        payload: The decoded "documentCreate" payload.
    """
    response = client.post(
        "/graphql/",
        data={
            "query": 'mutation { documentCreate(newDocument: { name: "x" }) '
            "{ ok errors { field messages } } }",
            "attachedFile": SimpleUploadedFile(filename, content),
        },
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    return response.json()["data"]["documentCreate"]


def _stored(tmp_path: Path) -> list[Path]:
    """List every file stored under the temporary "MEDIA_ROOT".

    Args:
        tmp_path: The temporary "MEDIA_ROOT".

    Returns:
        files: The stored files.
    """
    return [p for p in tmp_path.rglob("*") if p.is_file()]


@pytest.mark.parametrize("upload", [_base64, _multipart])
@pytest.mark.parametrize(("filename", "content"), _SPOOFED)
def test_content_that_does_not_match_its_extension_is_refused(
    client: Client,
    tmp_path: Path,
    upload: Any,
    filename: str,
    content: bytes,
) -> None:
    """Assert a spoofed or malformed file is refused on both paths, unstored.

    Args:
        client: The Django test client issuing the request.
        tmp_path: The temporary "MEDIA_ROOT" that must stay empty.
        upload: The helper driving one of the two upload paths.
        filename: The declared file name.
        content: Bytes that do not match the extension.
    """
    payload = upload(client, filename, content)

    assert payload["ok"] is False, payload
    assert _stored(tmp_path) == []


@pytest.mark.parametrize("upload", [_base64, _multipart])
@pytest.mark.parametrize(("filename", "content"), _VALID)
def test_content_that_matches_its_extension_is_accepted(
    client: Client,
    tmp_path: Path,
    upload: Any,
    filename: str,
    content: bytes,
) -> None:
    """Assert a genuine signature (or plain UTF-8 text) is stored on both paths.

    Args:
        client: The Django test client issuing the request.
        tmp_path: The temporary "MEDIA_ROOT" receiving the upload.
        upload: The helper driving one of the two upload paths.
        filename: The declared file name.
        content: Bytes matching the extension.
    """
    payload = upload(client, filename, content)

    assert payload["ok"] is True, payload
    assert len(_stored(tmp_path)) == 1
    assert _stored(tmp_path)[0].read_bytes() == content


def test_the_refusal_names_the_extension(client: Client) -> None:
    """Assert the caller learns which extension the content failed.

    Args:
        client: The Django test client issuing the request.
    """
    payload = _base64(client, "a.png", b"<html></html>")

    assert payload["error"] == "File content does not match its .png extension."
