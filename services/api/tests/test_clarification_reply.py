import pytest

from legal_api.agent import turn
from legal_api.agent.answer import Event
from legal_api.files.context import Attachment

CHOICES = [
    {"question": "Alıcı tanıştırıldı mı?", "options": ["Evet", "Hayır"]},
    {"question": "İlan yayında mı?", "options": ["Evet, yayında", "Hayır"]},
]


@pytest.mark.parametrize("message, picked", [
    ("Alıcı tanıştırıldı mı? Hayır\nİlan yayında mı? Evet, yayında",
     "Alıcı tanıştırıldı mı? Hayır\nİlan yayında mı? Evet, yayında"),
    ("İlan yayında mı? Evet, yayında\nİlanı kim kaldırır?", "İlan yayında mı? Evet, yayında"),
])
async def test_submitted_choices_focus_analysis_and_writing(monkeypatch, message, picked):
    async def unexpected_route(*args):
        pytest.fail("A reply matching the preceding choices should not need classification")

    async def answer(question, history, result, **kwargs):
        assert question == message
        tagged = f"<clarification_reply>{picked}</clarification_reply>"
        assert tagged in kwargs["search_text"]
        assert tagged in kwargs["followup_context"]
        assert "<previous_answer>Önceki değerlendirme.</previous_answer>" in kwargs["followup_context"]
        assert kwargs["attachments"] == attached
        yield Event("final", {})

    monkeypatch.setattr(turn, "route", unexpected_route)
    monkeypatch.setattr(turn, "answer_events", answer)
    previous = turn.Previous("Sözleşmeyi nasıl sona erdiririm?", {"clarify": CHOICES},
                             "Önceki değerlendirme.")
    attached = [Attachment("ilan.txt", "text/plain", "İlan bilgisi")] if "\nİlanı" in message else []
    events = [e async for e in turn.turn_events(message, [], previous, {}, attachments=attached)]
    assert next(e.data["kind"] for e in events if e.type == "route") == "followup"
    assert events[-1].type == "final"


@pytest.mark.parametrize("message, drafting", [
    ("İlan yayında mı? Evet, yayında olabilir", False),
    ("İlan yayında mı? Evet, yayında", True),
])
async def test_free_text_and_drafting_keep_their_existing_paths(monkeypatch, message, drafting):
    routed = False

    async def route(*args, **kwargs):
        nonlocal routed
        routed = True
        return "followup", ""

    async def answer(question, history, result, **kwargs):
        assert "<clarification_reply>" not in kwargs.get("followup_context", "")
        assert kwargs["just_asked"] is drafting
        assert ("<previous_question>" in question) is drafting
        yield Event("final", {})

    monkeypatch.setattr(turn, "route", route)
    monkeypatch.setattr(turn, "answer_events", answer)
    previous = turn.Previous("İlan için ne yapabilirim?",
                             {"clarify": CHOICES, "asked": drafting}, "Önceki değerlendirme.")
    assert [e async for e in turn.turn_events(message, [], previous, {})][-1].type == "final"
    assert routed
