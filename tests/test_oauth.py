"""The OAuth sign-in a claude.ai connector goes through, end to end over HTTP."""

import asyncio
import base64
import hashlib
import importlib
import re
import secrets
import socket
from urllib.parse import parse_qs, urlparse

import httpx2
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

import splitwise_mcp.server as server

REDIRECT = "https://claude.ai/api/mcp/auth_callback"
PASSWORD = "correct horse"
STATIC = "lan-token"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def list_tools(base, token):
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
        async with streamable_http_client(f"{base}/mcp", http_client=http) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                return {t.name for t in (await session.list_tools()).tools}


def test_oauth_sign_in_flow(monkeypatch, tmp_path):
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("PUBLIC_URL", base)
    monkeypatch.setenv("MCP_LOGIN_PASSWORD", PASSWORD)
    monkeypatch.setenv("MCP_AUTH_TOKEN", STATIC)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    mod = importlib.reload(server)

    async def main():
        uv = uvicorn.Server(uvicorn.Config(mod.build_app(), host="127.0.0.1", port=port, log_level="warning"))
        task = asyncio.create_task(uv.serve())
        while not uv.started:
            await asyncio.sleep(0.02)
        try:
            async with httpx2.AsyncClient(base_url=base, follow_redirects=False) as http:
                # Unauthenticated requests point the client at the metadata.
                r = await http.post("/mcp", json={})
                assert r.status_code == 401
                assert "resource_metadata" in r.headers["www-authenticate"]
                prm = (await http.get("/.well-known/oauth-protected-resource/mcp")).json()
                assert prm["authorization_servers"][0].rstrip("/") == base
                meta = (await http.get("/.well-known/oauth-authorization-server")).json()
                assert meta["registration_endpoint"].endswith("/register")

                # Dynamic client registration, as claude.ai does it.
                reg = await http.post("/register", json={
                    "client_name": "Claude", "redirect_uris": [REDIRECT], "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
                })
                assert reg.status_code == 201, reg.text
                client_id = reg.json()["client_id"]

                verifier = secrets.token_urlsafe(48)
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
                r = await http.get("/authorize", params={
                    "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT, "state": "s1",
                    "code_challenge": challenge, "code_challenge_method": "S256", "resource": f"{base}/mcp",
                })
                assert r.status_code == 302
                login_url = r.headers["location"]
                assert login_url.startswith(f"{base}/login?request=")
                request_id = parse_qs(urlparse(login_url).query)["request"][0]

                page = await http.get(login_url)
                assert page.status_code == 200 and "Claude wants to use your Splitwise" in page.text

                bad = await http.post("/login", data={"request": request_id, "password": "nope"})
                assert bad.status_code == 401 and "Wrong password" in bad.text

                ok = await http.post("/login", data={"request": request_id, "password": PASSWORD})
                assert ok.status_code == 302
                callback = urlparse(ok.headers["location"])
                assert f"{callback.scheme}://{callback.netloc}{callback.path}" == REDIRECT
                params = parse_qs(callback.query)
                assert params["state"] == ["s1"]

                # The sign-in link is single-use.
                again = await http.post("/login", data={"request": request_id, "password": PASSWORD})
                assert again.status_code == 400

                tok = await http.post("/token", data={
                    "grant_type": "authorization_code", "code": params["code"][0], "redirect_uri": REDIRECT,
                    "client_id": client_id, "code_verifier": verifier, "resource": f"{base}/mcp",
                })
                assert tok.status_code == 200, tok.text
                tokens = tok.json()

                # Both the OAuth token and the static LAN token open an MCP session.
                assert "create_expense" in await list_tools(base, tokens["access_token"])
                assert "create_expense" in await list_tools(base, STATIC)
                assert (await http.post("/mcp", json={}, headers={"Authorization": "Bearer junk"})).status_code == 401

                # Refresh tokens rotate: the old one stops working once used.
                ref = await http.post("/token", data={
                    "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id,
                })
                assert ref.status_code == 200, ref.text
                reused = await http.post("/token", data={
                    "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id,
                })
                assert reused.status_code == 400

                # Repeated wrong passwords lock the sign-in page.
                r = await http.get("/authorize", params={
                    "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
                    "code_challenge": challenge, "code_challenge_method": "S256",
                })
                rid = re.search(r"request=([\w-]+)", r.headers["location"]).group(1)
                codes = [(await http.post("/login", data={"request": rid, "password": "x"})).status_code
                         for _ in range(5)]
                assert codes[-1] == 429
                locked = await http.post("/login", data={"request": rid, "password": PASSWORD})
                assert locked.status_code == 429

            # Clients and tokens survive a restart (they're on the data volume).
            reloaded = mod.PasswordOAuthProvider(tmp_path / "oauth.json", PASSWORD, base)
            assert await reloaded.get_client(client_id) is not None
            assert await reloaded.load_access_token(tokens["access_token"]) is not None
        finally:
            uv.should_exit = True
            await task

    try:
        asyncio.run(main())
    finally:
        for name in ("PUBLIC_URL", "MCP_LOGIN_PASSWORD", "MCP_AUTH_TOKEN", "DATA_DIR"):
            monkeypatch.delenv(name, raising=False)
        importlib.reload(server)
