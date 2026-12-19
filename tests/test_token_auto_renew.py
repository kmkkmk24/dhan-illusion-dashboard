"""A Dhan response saying the token is invalid starts one background renewal (debounced)."""

import asyncio

import httpx

from backend.services import dhan_client as dc
from backend.services import token_manager


def _resp(status, body):
    return httpx.Response(status, content=body.encode(), request=httpx.Request("GET", "https://api.dhan.co/v2/profile"))


def test_auth_failure_detection():
    assert dc.looks_like_auth_failure(401, "")
    assert dc.looks_like_auth_failure(400, '{"errorCode":"DH-906","errorMessage":"Invalid Token"}')
    assert dc.looks_like_auth_failure(401, '{"data":{"808":"Authentication Failed - Client ID or Token invalid"}}')
    assert not dc.looks_like_auth_failure(400, '{"errorCode":"DH-906","errorMessage":"Insufficient funds"}')
    assert not dc.looks_like_auth_failure(400, '{"errorCode":"DH-905","errorMessage":"Missing field"}')
    assert not dc.looks_like_auth_failure(500, "Invalid Token")


def test_rejected_token_triggers_one_renewal(monkeypatch):
    calls = []

    async def fake_ensure():
        calls.append(1)
        return {"success": True, "action": "renewed", "method": "totp_ui"}

    monkeypatch.setattr(token_manager, "ensure_valid_token", fake_ensure)

    async def scenario():
        await dc._on_dhan_response(_resp(400, '{"errorCode":"DH-906","errorMessage":"Invalid Token"}'))
        await dc._on_dhan_response(_resp(401, "{}"))           # while the first renewal runs / just after: ignored
        await asyncio.sleep(0)
        await dc._auth_state["task"]
        await dc._on_dhan_response(_resp(401, "{}"))           # within the re-trigger window: ignored
        await dc._on_dhan_response(_resp(400, '{"errorCode":"DH-905"}'))   # not an auth problem
        dc._auth_state["last"] -= dc.AUTH_RETRIGGER_SEC + 1      # window passed
        await dc._on_dhan_response(_resp(401, "{}"))
        await dc._auth_state["task"]

    asyncio.new_event_loop().run_until_complete(scenario())
    assert len(calls) == 2 and dc._auth_state["triggers"] == 2


def test_hook_is_installed_on_the_client(monkeypatch):
    monkeypatch.setenv("DHAN_CLIENT_ID", "1")
    monkeypatch.setenv("DHAN_ACCESS_TOKEN", "t")
    monkeypatch.setenv("DHAN_API_KEY", "k")
    monkeypatch.setenv("DHAN_API_SECRET", "s")

    async def build():
        c = dc.DhanClient()
        h = await c._get_client()
        hooks = h.event_hooks["response"]
        await c.close()
        return hooks

    assert dc._on_dhan_response in asyncio.new_event_loop().run_until_complete(build())
