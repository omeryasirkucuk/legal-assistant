import asyncio
from types import SimpleNamespace

import pytest

from legal_api import llm
from legal_api.agent import route as routing


@pytest.mark.parametrize("payload", [
    "not JSON",
    '{"kind":"explanation","reply":""}',
    '{"kind":"unknown","reply":"some text"}',
])
@pytest.mark.parametrize("has_context", [False, True])
async def test_invalid_route_falls_back_to_research(monkeypatch, payload, has_context):
    async def create(*args, **kwargs):
        return SimpleNamespace(content=[llm.TextBlock("text", payload)])

    monkeypatch.setattr(llm, "create", create)
    history = [{"role": "user", "content": "Önceki soru"},
               {"role": "assistant", "content": "Önceki yanıt"}] if has_context else []
    assert await routing.route("Yeni mesaj", history, llm.Usage()) == (
        "followup" if has_context else "new", "")


async def test_route_timeout_falls_back_to_research(monkeypatch):
    async def create(*args, **kwargs):
        await asyncio.Future()

    monkeypatch.setattr(llm, "create", create)
    monkeypatch.setattr(routing, "_ROUTE_TIMEOUT_S", 0.01)
    assert await routing.route("Yeni soru", [], llm.Usage()) == ("new", "")


async def test_research_route_ignores_model_reply(monkeypatch):
    async def create(*args, **kwargs):
        return SimpleNamespace(content=[llm.TextBlock(
            "text", '{"kind":"new","reply":"Bu metin kullanıcıya ulaşmamalı"}')])

    monkeypatch.setattr(llm, "create", create)
    assert await routing.route("Tahliye için ne yapmalıyım?", [], llm.Usage()) == ("new", "")
