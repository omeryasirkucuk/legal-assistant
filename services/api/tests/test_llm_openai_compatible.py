import base64
import io
import json

import httpx
import pytest
from PIL import Image

from legal_api import llm
from legal_api.agent.atoms import CitationStream, openai_segments_from
from legal_api.agent.sources import Source
from legal_api.agent.understand import Understanding
from legal_api.agent.write import write
from legal_api.config import Settings
from legal_api.files.context import MAX_IMAGE_BYTES, Attachment, for_writer
from legal_api.grounding.evidence import Evidence


def _settings() -> Settings:
    return Settings(llm_provider="openai_compatible", openai_api_key="test-token",
                    openai_base_url="http://openwebui.test/api",
                    openai_model_main="local/legal-model")


def test_openai_answer_keeps_only_citations_backed_by_their_source():
    sources = [("E1", "Enforcement Law art. 62", "The debtor may object within seven days.")]

    def segs(text):
        return openai_segments_from([llm.TextBlock("text", text)], sources)
    marked = segs("The debtor objects within seven days [[E1]]. Then the creditor sues.")
    assert marked[0].keys == () and marked[0].unverified == ("E1",)
    assert marked[1].text.strip() == ". Then the creditor sues." and not marked[1].keys
    # An exact quote is kept as the segment's quote, its words are not left in the prose.
    quoted = segs('Seven days. <quote ref="E1">may object within seven days</quote>[[E1]]')
    assert quoted[0].quotes == ("may object within seven days",)
    assert quoted[0].keys == ("E1",) and not quoted[0].unverified
    assert "may object" not in "".join(s.text for s in quoted)
    # Unknown sources and unsupported quotations leave a warning attached to the prose.
    for text in ('Five days. <quote ref="E1">objects within five days</quote>[[E1]]',
                 'Seven days <quote ref="E1">may object ... seven days</quote>',
                 "Five days [[E9]]"):
        segments = segs(text)
        assert all(not s.keys for s in segments)
        assert segments[0].unverified and "<quote" not in segments[0].text


def test_citations_check_only_the_source_text_sent_to_the_model():
    sources = [("E1", "Source", "Earlier passage. The debtor may object within seven days.")]
    content = [llm.TextBlock("text", 'Usable prose <quote ref="E1">may object within seven days</quote>.')]
    assert openai_segments_from(content, sources)[0].keys == ("E1",)
    result = openai_segments_from(content, sources, max_chars=16)
    assert result[0].unverified == ("E1",) and not result[0].keys


def test_internal_source_annotations_do_not_count_as_source_passages():
    note = "This internal note was added during retrieval."
    original = "The debtor may object within seven days."
    source = Source(Evidence("E1", "article", "Source", "", original), note + "\n" + original)
    blocks = [llm.TextBlock("text", f'Prose <quote ref="E1">{note}</quote>.')]
    assert openai_segments_from(blocks, [source])[0].unverified == ("E1",)


def test_stream_hides_provider_tags_split_across_chunks():
    raw = 'One<quote ref="E1">internal passage</quote> and two [[E4]].'
    stream = CitationStream()
    visible = "".join(stream.feed(letter) for letter in raw) + stream.finish()
    assert visible == "One and two ."


async def test_openwebui_create_uses_api_route_and_normalizes_response(monkeypatch):
    settings = _settings()
    seen = {}

    def respond(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["authorization"] = request.headers.get("authorization")
        seen["payload"] = json.loads(request.content)
        return httpx.Response(200, json={
            "model": "local/legal-model",
            "choices": [{"message": {"content": "Seven days [[E1]]"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4, "cost": 0.002},
        })

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(llm, "get_settings", lambda: settings)
    monkeypatch.setattr(llm, "openai_client", lambda route=False: httpx.AsyncClient(
        base_url=settings.openai_base_url, headers={"authorization": "Bearer test-token"},
        transport=transport))
    usage = llm.Usage()
    result = await llm.create("main", usage, "test", max_tokens=100,
                              system="Grounded answer.",
                              messages=[{"role": "user", "content": "Question"}],
                              output_config={"format": {"type": "json_schema", "schema": {
                                  "type": "object", "properties": {"answer": {"type": "string"}},
                                  "required": ["answer"], "additionalProperties": False,
                              }}})

    assert seen["path"] == "/api/chat/completions"
    assert seen["authorization"] == "Bearer test-token"
    assert seen["payload"]["model"] == "local/legal-model"
    assert seen["payload"]["response_format"]["json_schema"]["strict"] is True
    assert result.content[0].text == "Seven days [[E1]]"
    assert result.usage.input_tokens == 12
    assert usage.cost_usd == 0.002


@pytest.mark.asyncio
async def test_openai_stream_yields_text_and_final_usage(monkeypatch):
    settings = _settings()
    body = (
        'data: {"model":"local/legal-model","choices":[{"delta":{"content":"Seven "}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"days [[E1]]"},"finish_reason":"stop"}]}\n\n'
        'data: {"choices":[],"usage":{"prompt_tokens":8,"completion_tokens":3}}\n\n'
        'data: [DONE]\n\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/chat/completions"
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(llm, "get_settings", lambda: settings)
    monkeypatch.setattr(llm, "openai_client", lambda route=False: httpx.AsyncClient(
        base_url=settings.openai_base_url, transport=transport))
    usage = llm.Usage()
    items = [item async for item in llm.stream(
        "main", usage, "detail", max_tokens=100,
        messages=[{"role": "user", "content": "Question"}],
    )]

    assert items[:-1] == ["Seven ", "days [[E1]]"]
    assert items[-1].content[0].text == "Seven days [[E1]]"
    assert items[-1].usage.input_tokens == 8
    assert usage.calls[0]["output"] == 3


async def test_chat_writer_sends_each_contract_photo_to_openrouter(monkeypatch):
    settings = _settings()
    settings.decision_api_key = "test-token"
    settings.write_route = "vision-writer"
    monkeypatch.setattr(llm, "get_settings", lambda: settings)
    photos = []
    for page in range(1, 5):
        image = io.BytesIO()
        Image.new("RGB", (8, 8), (page * 50, 0, 0)).save(image, format="JPEG")
        photos.append(Attachment(f"page-{page}.jpg", "image/jpeg", "", image.getvalue()))
    document = Attachment("notes.txt", "text/plain", "Case notes")
    oversized = Attachment("oversized.jpg", "image/jpeg", "", bytes(MAX_IMAGE_BYTES + 1))
    question = "What does the contract say about its term?"
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, text=(
            'data: {"choices":[{"delta":{"content":"Contract reviewed."},"finish_reason":"stop"}]}\n\n'
        ))

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(llm, "openai_client", lambda _: httpx.AsyncClient(
        base_url="https://openrouter.test", transport=transport))

    result = [item async for item in write(
        question, Understanding(), [], llm.Usage(),
        context=for_writer([document, *photos, oversized]),
    )]

    assert len(seen) == 1
    assert seen[0]["model"] == "vision-writer"
    assert seen[0]["provider"] == {"data_collection": "deny"}
    content = seen[0]["messages"][-1]["content"]
    assert "Case notes" in content[1]["text"]
    for index, photo in enumerate(photos):
        label, image = content[2 + 2 * index:4 + 2 * index]
        assert photo.name in label["text"]
        assert image["type"] == "image_url"
        prefix, encoded = image["image_url"]["url"].split(",", 1)
        assert prefix == "data:image/jpeg;base64"
        assert base64.b64decode(encoded) == photo.image
    assert "oversized.jpg" in content[-2]["text"]
    assert question in content[-1]["text"]
    assert result[-1].text == "Contract reviewed."


def test_text_only_document_completion_keeps_flattened_source_text():
    content = [
        {"type": "document", "title": "E1", "source": {"type": "text", "data": "Statute"}},
        {"type": "text", "text": "Question"},
    ]
    assert llm._openai_content(content) == "\n<E1>\nStatute\n</E1>\n\nQuestion"


def test_a_marker_cites_only_the_sentence_before_it():
    sources = [("E1", "Enforcement Law art. 62", "The debtor may object within seven days.")]
    segs = openai_segments_from([llm.TextBlock(
        "text", 'COURT HEADING\n\nPARTIES: A v. B\n\nThe debtor may object in seven days '
        '<quote ref="E1">may object within seven days</quote>.')], sources)
    cited = [s for s in segs if s.keys]
    assert len(cited) == 1 and cited[0].text == "The debtor may object in seven days"


@pytest.mark.parametrize(("configured_writer", "fallback"), [("", ""), ("writer", "main")])
async def test_openrouter_recovers_before_streaming_when_writer_cannot_afford_enough_tokens(
        monkeypatch, configured_writer, fallback):
    settings = _settings()
    settings.write_route = configured_writer
    settings.write_fallback_route = fallback
    monkeypatch.setattr(llm, "get_settings", lambda: settings)
    default_main = "unused-default" if configured_writer else "main"
    monkeypatch.setattr(llm, "routed", lambda role: {"write": "writer", "main": default_main}.get(role))
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append((payload["model"], payload["max_tokens"]))
        assert payload["provider"] == {"data_collection": "deny"}
        if payload["max_tokens"] > 2400:
            cap = 323 if payload["model"] == "writer" else 2400
            return httpx.Response(402, json={"error": {"message": f"You can only afford {cap}."}})
        return httpx.Response(200, text=(
            'data: {"choices":[{"delta":{"content":"Verified answer"},"finish_reason":"length"}]}\n\n'
            'data: [DONE]\n\n'))

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(llm, "openai_client", lambda _: httpx.AsyncClient(
        base_url="https://openrouter.test", transport=transport))
    usage = llm.Usage()
    items = [item async for item in llm.stream(
        "write", usage, "write", max_tokens=8000, messages=[{"role": "user", "content": "Test"}])]
    assert requests == [("writer", 8000), ("main", 4000), ("main", 2400)]
    assert items[0] == "Verified answer"
    assert items[-1].model == "main"
    assert items[-1].stop_reason == "max_tokens"


@pytest.mark.parametrize("status, expected", [(401, True), (402, True), (403, True), (429, False)])
def test_openai_provider_failure_has_correct_chat_status(status, expected):
    request = httpx.Request("POST", "https://model.test/chat/completions")
    error = httpx.HTTPStatusError("provider", request=request,
                                  response=httpx.Response(status, request=request))
    assert llm.unavailable(error) is expected
