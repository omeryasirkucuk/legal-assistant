import asyncio
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legal_api import llm
from legal_api.agent import pipeline
from legal_api.agent.answer import Event, step_event
from legal_api.api import chats
from legal_api.chat.service import drop_unanswered
from legal_api.config import get_settings
from legal_api.db.app_models import Chat, Message
from legal_api.main import create_app
from legal_api.retrieval.statutes import StatuteHit
from tests.accounts import register_invited

TR = json.loads((Path(__file__).parent / "fixtures" / "tr" / "test_strings.json").read_text(encoding="utf-8"))

_created: list[str] = []


def _email(prefix: str) -> str:
    """A fresh address; its user (and, by cascade, its chats) is deleted after the test."""
    email = f"{prefix}-{uuid.uuid4().hex[:8]}@example.com"
    _created.append(email)
    return email


@pytest.fixture(autouse=True)
async def _delete_test_users():
    yield
    if not _created:
        return
    engine = create_async_engine(get_settings().database_url)
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM users WHERE email = ANY(:emails)"),
                           {"emails": list(_created)})
    await engine.dispose()
    _created.clear()


async def test_answer_spend_survives_chat_deletion(monkeypatch):
    title_started = asyncio.Event()
    title_cancelled = asyncio.Event()

    async def title(_question, _usage):
        title_started.set()
        try:
            await asyncio.Future()
        finally:
            title_cancelled.set()

    async def answer(_message, _history, _previous, result, *_args, usage, workspace, **_kwargs):
        yield step_event("analyse", "done")
        await title_started.wait()
        usage.record("test", SimpleNamespace(cost=0.012), "write")
        result["result"] = SimpleNamespace(
            text="Answer", structure=dict, usage=usage, timings={}, trace={}, ledger=[],
        )
        yield Event("final", {"text": "Answer"})

    monkeypatch.setattr(chats, "generate_title", title)
    monkeypatch.setattr(chats, "turn_events", answer)
    async with await _client() as c:
        await register_invited(c, _email("test"), "Test")
        chat_id = (await c.post("/chats", json={"content": "Question"})).json()["id"]
        response = await c.post(f"/chats/{chat_id}/messages", json={"content": "Question"})
        assert "event: saved" in response.text
        assert title_cancelled.is_set()
        assert (await c.get(f"/chats/{chat_id}/messages")).json()[-1]["content"] == "Answer"
        assert (await c.get("/chats/stats/today")).json()["cost_usd"] == 0.012
        assert (await c.delete(f"/chats/{chat_id}")).status_code == 204
        assert (await c.get("/chats/stats/today")).json()["cost_usd"] == 0.012


async def test_pdf_export_failure_preserves_answer_and_download(monkeypatch):
    question = "Dilekçeyi tekrar yaz ve PDF olarak ver."
    petition = "AİLE MAHKEMESİNE"

    async def answer(_message, _history, _previous, holder, **kwargs):
        holder["result"] = SimpleNamespace(
            text=petition, full_text=petition, structure=dict, usage=kwargs["usage"],
            timings={}, trace={}, ledger=[], understanding=SimpleNamespace(
                task="drafting", output_format="pdf", petition_type="dava"),
        )
        yield Event("final", {"text": petition})

    async def fail_export(*args):
        raise OSError("temporary file storage failure")

    monkeypatch.setattr(chats, "turn_events", answer)
    monkeypatch.setattr(chats, "draft_file", fail_export)
    async with await _client() as c:
        await register_invited(c, _email("pdf"), "Test")
        chat_id = (await c.post("/chats", json={"content": question})).json()["id"]
        path = f"/chats/{chat_id}/messages"
        stream = await c.post(path, json={"content": question})
        assert "event: saved" in stream.text and "event: error" not in stream.text
        question_row, answer_row = (await c.get(path)).json()
        assert (question_row["content"], answer_row["content"]) == (question, petition)
        draft, = (await c.get("/drafts", params={"chat_id": chat_id})).json()
        assert draft["message_id"] == answer_row["id"]
        download = await c.get(f"/drafts/{draft['id']}/file")
        assert download.status_code == 200 and download.content.startswith(b"%PDF-")


async def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test")


async def test_auth_and_chat_lifecycle():
    email = _email("test")
    async with await _client() as c:
        assert (await c.get("/chats")).status_code == 401
        r = await register_invited(c, email, "Test")
        assert r.status_code == 201
        assert (await c.get("/auth/me")).json()["email"] == email

        chat = (await c.post("/chats", json={"content": "Kira tahliye sorusu " * 10})).json()
        assert len(chat["title"]) <= 60
        assert next(x["id"] for x in (await c.get("/chats")).json()) == chat["id"]

        renamed = await c.patch(f"/chats/{chat['id']}", json={"title": "Kira"})
        assert renamed.json()["title"] == "Kira"
        assert (await c.get(f"/chats/{chat['id']}/messages")).json() == []
        assert (await c.delete(f"/chats/{chat['id']}")).status_code == 204
        assert (await c.get(f"/chats/{chat['id']}/messages")).status_code == 404


async def test_wrong_password_and_foreign_chat_are_rejected():
    email = _email("test")
    async with await _client() as owner:
        await register_invited(owner, email, "Owner")
        chat = (await owner.post("/chats", json={"content": "x"})).json()
    async with await _client() as other:
        assert (await other.post("/auth/login", json={"email": email, "password": "wrong-pass"})
                ).status_code == 401
        await register_invited(other, _email("o"), "Other")
        assert (await other.get(f"/chats/{chat['id']}/messages")).status_code == 404


async def test_registration_requires_the_invite_code():
    async with await _client() as c:
        r = await c.post("/auth/register", json={
            "email": _email("x"), "password": "secret-pass",
            "name": "X", "invite_code": "wrong"})
        assert r.status_code == 403


async def test_an_unanswered_last_question_is_dropped():
    async with await _client() as c:
        await register_invited(c, _email("test"), "T")
        chat_id = (await c.post("/chats", json={"content": "x"})).json()["id"]
    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        chat = await db.get(Chat, uuid.UUID(chat_id))
        db.add(Message(chat_id=chat.id, role="user", content=TR["api_chats_1"], meta={}))
        await db.commit()
        await drop_unanswered(db, chat)
        left = (await db.scalars(text("SELECT role FROM messages WHERE chat_id = :c")
                                 .bindparams(c=chat.id))).all()
        assert left == []
    await engine.dispose()


async def test_change_password_keeps_current_session_and_invalidates_other_sessions():
    email = _email("password-test")
    old, new = "original-test-secret", "new-test-secret"
    change = {"current_password": old, "new_password": new}
    async with await _client() as owner, await _client() as other, await _client() as guest:
        registered = await register_invited(owner, email, "User", old)
        assert registered.status_code == 201 and not registered.json()["is_admin"]
        assert (await other.post("/auth/login", json={"email": email, "password": old})).status_code == 200
        assert (await guest.put("/auth/password", json=change)).status_code == 401
        assert (await owner.put("/auth/password", json={**change, "current_password": "wrong"})).status_code == 403
        assert (await owner.put("/auth/password", json={**change, "new_password": "short"})).status_code == 422
        assert (await owner.put("/auth/password", json={**change, "new_password": old})).status_code == 409

        response = await owner.put("/auth/password", json=change)
        assert response.status_code == 204
        assert response.content == b""
        assert (await owner.get("/auth/me")).status_code == 200
        assert (await other.get("/auth/me")).status_code == 401
        assert (await other.post("/auth/login", json={"email": email, "password": old})).status_code == 401
        assert (await other.post("/auth/login", json={"email": email, "password": new})).status_code == 200


async def test_stalled_answer_closes_the_stream_and_can_be_retried(monkeypatch):
    cleaned = asyncio.Event()

    async def stalled(*_args, **_kwargs):
        try:
            yield Event("step", {"name": "analyse", "state": "active"})
            await asyncio.Future()
        finally:
            cleaned.set()

    async with await _client() as c:
        await register_invited(c, _email("timeout"), "Test")
        chat_id = (await c.post("/chats", json={"content": "Merhaba"})).json()["id"]
        with monkeypatch.context() as patch:
            patch.setattr(chats, "ANSWER_TIMEOUT_S", 0.05)
            patch.setattr(chats, "turn_events", stalled)
            response = await c.post(f"/chats/{chat_id}/messages", json={"content": "Merhaba"})
        assert 'event: error\ndata: {"timed_out": true}' in response.text
        assert cleaned.is_set()
        assert (await c.get(f"/chats/{chat_id}/run")).status_code == 204
        retried = await c.post(f"/chats/{chat_id}/messages", json={"content": "Merhaba"})
        assert "event: saved" in retried.text


async def test_new_check_in_replies_directly_without_verification(monkeypatch):
    async def no_model(*_args, **_kwargs):
        pytest.fail("A standalone check-in should not invoke a model")

    monkeypatch.setattr(pipeline, "understand", no_model)
    monkeypatch.setattr(chats, "generate_title", no_model)
    question = "Merhaba, nasılsın?"
    async with await _client() as c:
        await register_invited(c, _email("check-in"), "Test")
        chat_id = (await c.post("/chats", json={"content": question})).json()["id"]
        response = await c.post(f"/chats/{chat_id}/messages", json={"content": question})
        assert 'event: route\ndata: {"kind": "direct"}' in response.text
        assert "event: saved" in response.text
        messages = (await c.get(f"/chats/{chat_id}/messages")).json()
        assert messages[-1]["meta"]["answer"]["task"] == "direct"
        assert messages[-1]["meta"]["cost_usd"] == 0
        assert "checked" not in messages[-1]["meta"]


@pytest.mark.parametrize("legacy", [False, True])
async def test_general_explanations_use_one_model_call_and_keep_chat_context(monkeypatch, legacy):
    questions = ["Bir dilekçede TBK gördüm, ne demek?", "Peki bunun kapsamı ne?"]
    replies = ["TBK, Türk Borçlar Kanunu'nun kısaltmasıdır.",
               "TBK sözleşmeleri, haksız fiili ve sebepsiz zenginleşmeyi kapsar."]
    calls = []

    async def create(role, usage, purpose, **request):
        messages = request["messages"]
        i = questions.index(messages[-1]["content"])
        assert (role, purpose) == ("write", "route")
        if i == 1:
            assert messages[:-1] == [{"role": "user", "content": questions[0]},
                                     {"role": "assistant", "content": replies[0]}]
        calls.append(i)
        usage.record("test", SimpleNamespace(cost=0.001), purpose)
        return SimpleNamespace(content=[llm.TextBlock("text", json.dumps({
            "kind": "explanation", "reply": replies[i],
        }))])

    async def unexpected(*args, **kwargs):
        pytest.fail("A general explanation should bypass research planning and title generation")

    monkeypatch.setattr(llm, "create", create)
    monkeypatch.setattr(pipeline, "understand", unexpected)
    monkeypatch.setattr(chats, "generate_title", unexpected)
    async with await _client() as c:
        await register_invited(c, _email("general-explanation"), "Test")
        chat_id = (await c.post("/chats", json={"content": questions[0]})).json()["id"]
        endpoint = f"/chats/{chat_id}/messages"
        if legacy:
            engine = create_async_engine(get_settings().database_url)
            try:
                async with async_sessionmaker(engine)() as db:
                    db.add(Message(chat_id=uuid.UUID(chat_id), role="user", content=questions[0]))
                    await db.flush()
                    db.add(Message(chat_id=uuid.UUID(chat_id), role="assistant", content=replies[0],
                                   meta={"answer": {"task": "direct"},
                                         "trace": {"route": "law_definition"}}))
                    await db.commit()
            finally:
                await engine.dispose()
        for question in questions[1 if legacy else 0:]:
            response = await c.post(endpoint, json={"content": question})
            assert "event: saved" in response.text
            assert "event: evidence" not in response.text
        assert calls == ([1] if legacy else [0, 1])
        messages = (await c.get(endpoint)).json()
        assert messages[-1]["content"] == replies[-1]
        assert messages[-1]["meta"]["answer"]["task"] == "explanation"
        assert messages[-1]["meta"]["cost_usd"] == 0.001
        assert "checked" not in messages[-1]["meta"]


async def test_chat_history_omits_only_generic_check_in_warning():
    checked = {"citation_check": "source_passages", "issues": [], "claims": [
        {"sentence": "", "keys": [], "verdict": "partial", "reason": "citation_missing"}
    ]}
    async with await _client() as c:
        await register_invited(c, _email("check-in-history"), "Test")
        chat_id = (await c.post("/chats", json={"content": "Nasılsın"})).json()["id"]
        engine = create_async_engine(get_settings().database_url)
        try:
            async with async_sessionmaker(engine)() as db:
                for question, answer in [
                    ("Nasılsın", "İyiyim, teşekkür ederim!"),
                    ("Nasılsın? Kira artışı nasıl hesaplanır?", "Örnek hukuki yanıt."),
                ]:
                    db.add(Message(chat_id=uuid.UUID(chat_id), role="user", content=question))
                    await db.flush()
                    db.add(Message(chat_id=uuid.UUID(chat_id), role="assistant", content=answer,
                                   meta={"checked": checked, "cost_usd": 0.002}))
                    await db.flush()
                await db.commit()
        finally:
            await engine.dispose()
        messages = (await c.get(f"/chats/{chat_id}/messages")).json()
        assert "checked" not in messages[1]["meta"]
        assert messages[1]["meta"]["cost_usd"] == 0.002
        assert messages[3]["meta"]["checked"] == checked


async def test_out_of_scope_chat_bypasses_research_and_uses_message_date(monkeypatch):
    async def classify(role, usage, phase, **request):
        assert (role, phase) == ("write", "route")
        assert "<today>2026-11-27</today>" in request["system"]
        assert "<yesterday>2026-11-26</yesterday>" in request["system"]
        assert request["messages"][-1]["content"] == question
        schema = request["output_config"]["format"]["schema"]
        assert "out_of_scope" in schema["properties"]["kind"]["enum"]
        return SimpleNamespace(content=[llm.TextBlock("text", '{"kind": "out_of_scope", "reply": ""}')])

    async def unexpected(*_args, **_kwargs):
        pytest.fail("An out-of-scope request should skip research, writing and title generation")

    # 21:15 UTC on 26 November is already 27 November in Istanbul. Set it
    # before insertion so this works even when SQLAlchemy has cached an INSERT.
    def message_time(_mapper, _connection, message):
        if message.role == "user":
            message.created_at = datetime(2026, 11, 26, 21, 15, tzinfo=UTC)

    monkeypatch.setattr(llm, "create", classify)
    monkeypatch.setattr(pipeline, "research", unexpected)
    monkeypatch.setattr(pipeline, "write", unexpected)
    monkeypatch.setattr(chats, "generate_title", unexpected)
    question = "dün ki beşiktaş maçı kaç kaç bitti"
    event.listen(Message, "before_insert", message_time)
    try:
        async with await _client() as c:
            await register_invited(c, _email("outside-scope"), "Test")
            chat_id = (await c.post("/chats", json={"content": question})).json()["id"]
            response = await c.post(f"/chats/{chat_id}/messages", json={"content": question})
            assert "event: saved" in response.text
            assert "event: evidence" not in response.text
            messages = (await c.get(f"/chats/{chat_id}/messages")).json()
            assert messages[-1]["meta"]["answer"]["task"] == "direct"
            assert "checked" not in messages[-1]["meta"]
            assert messages[-1]["content"].startswith("Ben bir hukuk asistanıyım.")
    finally:
        event.remove(Message, "before_insert", message_time)


async def test_explicit_article_text_is_served_with_its_source(monkeypatch):
    async def article(_connection, law, label):
        assert (law, label) == ("6098", "344")
        return StatuteHit(1, law, "Türk Borçlar Kanunu", "s", label, "",
                          "Yerel dizinden alınan örnek madde metni.", "https://example.com/article",
                          datetime.now(UTC))

    async def no_model(*_args, **_kwargs):
        pytest.fail("An explicit article text request should not invoke a model")

    monkeypatch.setattr(pipeline, "get_article", article)
    monkeypatch.setattr(pipeline, "understand", no_model)
    monkeypatch.setattr(chats, "generate_title", no_model)
    monkeypatch.setattr(chats, "style_book", no_model)
    question = "6098 sayılı Kanun’un 344. maddesinin metnini göster"
    async with await _client() as c:
        await register_invited(c, _email("article"), "Test")
        chat_id = (await c.post("/chats", json={"content": question})).json()["id"]
        response = await c.post(f"/chats/{chat_id}/messages", json={"content": question})
        assert "event: evidence" in response.text and "event: saved" in response.text
        assert '"first_delta_s":' in response.text
        messages = (await c.get(f"/chats/{chat_id}/messages")).json()
        assert "Yerel dizinden alınan örnek madde metni." in messages[-1]["content"]
        assert messages[-1]["evidence"][0]["url"] == "https://example.com/article"
        assert 0 <= messages[-1]["meta"]["timings"]["first_delta_s"] <= (
            messages[-1]["meta"]["timings"]["total_s"])


@pytest.mark.parametrize("document", [None, "attachment", "inline"])
async def test_no_authority_abstains_but_document_review_keeps_case_facts(monkeypatch, document):
    from legal_api.agent.research import Research
    from legal_api.agent.understand import Understanding
    from legal_api.agent.write import Written
    from legal_api.files.context import Attachment

    async def understand(*_args, **_kwargs):
        return Understanding(task="review" if document else "lookup")

    async def research(*_args, **_kwargs):
        return Research()

    async def write(question, *_args, **kwargs):
        assert document and "Teslim tutanağı" in str([question, kwargs["context"]])
        yield Written([], "Belgenin başlığı Teslim tutanağı.", [])

    monkeypatch.setattr(pipeline, "understand", understand)
    monkeypatch.setattr(pipeline, "research", research)
    monkeypatch.setattr(pipeline, "write", write)
    attachments = [Attachment("tutanak.txt", "text/plain", "Teslim tutanağı")] \
        if document == "attachment" else []
    question = "Bu ne anlama geliyor?"
    if document == "inline":
        question += " Belge metni: Teslim tutanağı"
    holder = {}
    async for _ in pipeline.answer_events(question, result=holder, attachments=attachments):
        pass
    result = holder["result"]
    if document:
        assert "Teslim tutanağı" in result.text
    else:
        assert "incelenen kaynaklarda doğrulayamadım" in result.text
        assert result.trace["no_verified_authority"]
    assert result.written.flagged == []


def test_followup_retains_cited_authorities_with_provenance():
    from legal_api.agent.turn import EvidenceCopy, Previous, _cited_authorities

    date = datetime(2026, 11, 27, tzinfo=UTC)
    article = EvidenceCopy("E1", "article", "Yönetmelik, m. 9", "https://example.com/article",
                           "Doğrulanmış hüküm.", date)
    uncited = EvidenceCopy("E2", "decision", "İlgisiz karar", "https://example.com/decision",
                           "Önceki cevapta atıf yapılmadı.", date)
    calculation = EvidenceCopy("E3", "calculation", "Önceki hesap", "", "100 TL", date)
    previous = Previous("İlk soru", {"segments": [{"keys": ["E1", "E3"]}]},
                        "Önceki yanıtın kendi metni.", [article, uncited, calculation])

    retained, = _cited_authorities(previous)

    assert retained.evidence == article
    assert retained.document == article.text
    assert retained.source_status.endswith("2026-11-27")


async def test_followup_uses_refreshed_article_and_retains_other_prior_provision(monkeypatch):
    from legal_api.agent.research import Research
    from legal_api.agent.sources import Source
    from legal_api.agent.turn import EvidenceCopy
    from legal_api.agent.understand import Understanding
    from legal_api.agent.write import Written

    url = "https://example.com/public-register"
    earlier = datetime(2026, 1, 1, tzinfo=UTC)
    old = EvidenceCopy("E1", "article", "Eski Başlık, m. 7", url, "Eski metin", earlier)
    other = EvidenceCopy("E2", "article", "Eski Başlık, m. 8", url, "Diğer hüküm", earlier)

    async def understand(*_args, **_kwargs):
        return Understanding(task="lookup")

    async def research(_db, finder, *_args, **_kwargs):
        source = finder.ledger.add_record(
            source_id="new-article", kind="article", citation="Yeni Başlık, m. 7",
            url=url, text="Güncel metin")
        return Research([Source(source, source.text)])

    async def write(_question, _understanding, sources, *_args, **_kwargs):
        assert [source.document for source in sources] == ["Güncel metin", "Diğer hüküm"]
        assert sources[1].evidence.fetched_at == earlier
        assert sources[0].evidence.key != sources[1].evidence.key
        yield Written([], "Karşılaştırma", [])

    monkeypatch.setattr(pipeline, "understand", understand)
    monkeypatch.setattr(pipeline, "research", research)
    monkeypatch.setattr(pipeline, "write", write)
    holder = {}
    async for _ in pipeline.answer_events("İki hükmün farkı nedir?", result=holder,
                                          prior_sources=[Source(e, e.text) for e in (old, other)]):
        pass
    assert holder["result"].trace["prior_authorities_retained"] == 1


async def test_precedent_gap_is_streamed_and_saved_without_decision_evidence(monkeypatch):
    from legal_api.agent.research import Research
    from legal_api.agent.understand import Understanding

    async def understand(*_args, **_kwargs):
        return Understanding(task="search", case_law_query="kira tahliye")

    async def research(*_args, **_kwargs):
        return Research(trace={"case_law_searched": True, "direct_decisions": 0})

    def write(*_args, **_kwargs):
        pytest.fail("A precedent search with no decision evidence should skip the writer")

    monkeypatch.setattr(pipeline, "understand", understand)
    monkeypatch.setattr(pipeline, "research", research)
    monkeypatch.setattr(pipeline, "write", write)
    holder = {}
    events = [event async for event in pipeline.answer_events(
        "Kira tahliyesi hakkında Yargıtay kararı bul.", result=holder,
    )]

    note = "Bu noktada bir emsal doğrulayamadım."
    assert any(event.type == "delta" and note in event.data["text"] for event in events)
    assert all(event.type != "evidence" for event in events)
    result = holder["result"]
    assert result.text == note
    assert result.trace["no_verified_precedent"] is True
    assert result.written.flagged == []
