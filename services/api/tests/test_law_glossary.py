import pytest

from legal_api.agent import turn
from legal_api.agent.answer import Event
from legal_api.files.context import Attachment


@pytest.mark.parametrize("question, number, title", [
    ("tbk ne demek", "6098", "Türk Borçlar Kanunu"),
    ("bir dilekçede tbk gördüm ne demek", "6098", "Türk Borçlar Kanunu"),
    ("Bir dilekçede “TBK” gördüm, ne demek?", "6098", "Türk Borçlar Kanunu"),
    ("TBK’nın açılımı nedir?", "6098", "Türk Borçlar Kanunu"),
    ("TBK?", "6098", "Türk Borçlar Kanunu"),
    ("hmk açılımı nedir?", "6100", "Hukuk Muhakemeleri Kanunu"),
    ("iik neyin kısaltması", "2004", "İcra ve İflâs Kanunu"),
])
async def test_definition_turn_skips_models_and_research(monkeypatch, question, number, title):
    async def unexpected(*args, **kwargs):
        pytest.fail("A glossary reply should not call the planner or research pipeline")

    monkeypatch.setattr(turn, "route", unexpected)
    monkeypatch.setattr(turn, "answer_events", unexpected)
    holder = {}
    previous = turn.Previous("Önceki soru", {}, "Önceki yanıt")
    history = [{"role": "user", "content": previous.question}]
    events = [e async for e in turn.turn_events(question, history, previous, holder)]
    reply = events[-1].data
    assert [e.data["kind"] for e in events if e.type == "route"] == ["direct"]
    assert reply["cost_usd"] == 0
    assert "checked" not in reply
    assert title in reply["text"]
    assert f"{number} sayılı" in reply["text"]
    assert "[TBMM kaydı](https://" in reply["text"]
    assert holder["result"].text == reply["text"]
    assert holder["result"].trace["route"] == "law_definition"


@pytest.mark.parametrize("question, attached, drafting", [
    ("TBK m. 315 ne demek?", False, False),
    ("TBK ne demek? Kiracımı çıkarabilir miyim?", False, False),
    ("BK ne demek?", False, False),
    ("XYZ ne demek?", False, False),
    ("TBK ne demek?", True, False),
    ("TBK ne demek?", False, True),
])
async def test_other_turns_use_normal_pipeline(monkeypatch, question, attached, drafting):
    async def route(*args):
        return "followup" if drafting else "new"

    async def answer(*args, **kwargs):
        assert kwargs["just_asked"] is drafting
        yield Event("final", {"text": "Araştırma yanıtı"})

    monkeypatch.setattr(turn, "route", route)
    monkeypatch.setattr(turn, "answer_events", answer)
    attachments = [Attachment("dilekce.txt", "text/plain", "TBK")] if attached else []
    previous = turn.Previous("Dilekçe yaz", {"asked": True}, "Dayanağı nedir?") if drafting else None
    events = [e async for e in turn.turn_events(question, [], previous, {}, attachments=attachments)]
    assert events[-1].data["text"] == "Araştırma yanıtı"
