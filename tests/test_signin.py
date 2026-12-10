"""Sign-in with a URL client ID (claude.ai). No network: the document fetch is faked.

claude.ai does not register with the server. Its client ID is the URL of a
public JSON document that names where its sign-in may return to. These tests
run the real FastMCP sign-in proxy at /authorize, so a FastMCP upgrade that
stops accepting claude.ai fails here before it can be deployed.
"""

from __future__ import annotations

import asyncio
import json
from urllib.parse import urlparse

import httpx2
import pytest
from fastmcp import FastMCP
from fastmcp.server.auth import cimd as cimd_module
from key_value.aio.stores.memory import MemoryStore

from tesla_fleet import core, remote

BASE = "https://tesla.example"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"


class FakeResponse:
    status_code = 200
    headers = {"cache-control": "public, max-age=300", "content-type": "application/json"}

    def __init__(self, document: dict) -> None:
        self.content = json.dumps(document).encode()


@pytest.fixture
def fetch(monkeypatch):
    """Control what the proxy sees when it fetches a client's metadata document."""
    state = {"reachable": True, "fetched": []}

    async def fake_fetch(url, **_):
        state["fetched"].append(url)
        if not state["reachable"]:
            raise cimd_module.SSRFFetchError(f"HTTP 302 fetching {url}")
        return FakeResponse(remote.PINNED_CLIENT_METADATA[url])

    monkeypatch.setattr(cimd_module, "ssrf_safe_fetch_response", fake_fetch)
    return state


def provider(audit):
    return remote.OwnerGitHubProvider(
        client_id="gh-app-id",
        client_secret="gh-app-secret",
        base_url=BASE,
        jwt_signing_key="k" * 48,
        client_storage=MemoryStore(),
        audit=audit,
    )


def authorize(auth, client_id=remote.CLAUDE_AI_CLIENT_ID, redirect_uri=CLAUDE_CALLBACK):
    """Start a sign-in the way claude.ai does; return the HTTP response."""
    server = FastMCP("test")
    server.auth = auth
    app = server.http_app(path="/mcp")

    async def go():
        async with app.router.lifespan_context(app):
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(transport=transport, base_url=BASE) as client:
                return await client.get(
                    "/authorize",
                    headers={"accept": "text/html"},
                    params={
                        "response_type": "code",
                        "client_id": client_id,
                        "redirect_uri": redirect_uri,
                        "code_challenge": "c" * 43,
                        "code_challenge_method": "S256",
                        "state": "s",
                        "resource": f"{BASE}/mcp",
                    },
                )

    return asyncio.run(go())


def goes_to_consent(response) -> bool:
    return response.status_code == 302 and urlparse(response.headers["location"]).path == "/consent"


def events(audit):
    if not audit.path.exists():
        return []
    return [json.loads(line)["event"] for line in audit.path.read_text().splitlines()]


def test_claude_ai_signs_in_with_the_live_document(tmp_path, fetch):
    audit = remote.AuditLog(tmp_path / "audit.log")
    response = authorize(provider(audit))
    assert goes_to_consent(response), response.text[:300]
    assert fetch["fetched"] == [remote.CLAUDE_AI_CLIENT_ID]
    assert "client_metadata_pinned" not in events(audit)


def test_claude_ai_signs_in_when_its_document_cannot_be_fetched(tmp_path, fetch):
    """Regression: an unreachable document showed claude.ai "Client Not Registered"."""
    fetch["reachable"] = False
    audit = remote.AuditLog(tmp_path / "audit.log")
    response = authorize(provider(audit))
    assert "Client Not Registered" not in response.text
    assert goes_to_consent(response), response.text[:300]
    assert "client_metadata_pinned" in events(audit)


def test_pinned_copy_still_only_returns_to_claude_ai(tmp_path, fetch):
    fetch["reachable"] = False
    response = authorize(provider(remote.AuditLog(tmp_path / "audit.log")), redirect_uri="https://attacker.example/cb")
    assert not goes_to_consent(response)
    assert response.status_code == 400


def test_other_url_clients_get_no_pinned_copy(tmp_path, fetch):
    fetch["reachable"] = False
    response = authorize(provider(remote.AuditLog(tmp_path / "audit.log")), client_id="https://other.example/oauth/metadata")
    assert not goes_to_consent(response)
    assert "Client Not Registered" in response.text


def test_pinned_client_matches_the_one_built_from_the_live_document(tmp_path, fetch):
    auth = provider(remote.AuditLog(tmp_path / "audit.log"))
    live = asyncio.run(auth._cimd_manager.get_client(remote.CLAUDE_AI_CLIENT_ID))
    pinned = auth.pinned_client(remote.CLAUDE_AI_CLIENT_ID)
    drop = {"cimd_fetched_at"}
    assert pinned.model_dump(mode="json", exclude=drop) == live.model_dump(mode="json", exclude=drop)


def test_claude_ai_url_client_keeps_the_trusted_budget():
    assert urlparse(remote.CLAUDE_AI_CLIENT_ID).hostname == "claude.ai"
    assert "claude.ai" in core.TRUSTED_CLIENTS
