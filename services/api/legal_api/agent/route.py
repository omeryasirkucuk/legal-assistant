"""Choose how to handle a chat message and answer general explanations in the same call."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import date
from typing import Literal

import anthropic
import httpx

from legal_api import llm
from legal_api.clock import date_context, istanbul_date
from legal_api.locale import chat_turns
from legal_api.prompts import prompt

Route = Literal["new", "reformat", "followup", "out_of_scope", "explanation"]
_ROUTE_TIMEOUT_S = 5
_ROUTES = ("new", "reformat", "followup", "out_of_scope", "explanation")
_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": list(_ROUTES)},
        "reply": {"type": "string"},
    },
    "required": ["kind", "reply"],
    "additionalProperties": False,
}


def direct_intent(message: str) -> str | None:
    """Only match complete utterances; a greeting introducing a question needs research."""
    phrase = " ".join(re.findall(r"\w+", message.casefold().replace("i\u0307", "i")))
    for intent, entry in chat_turns().items():
        if phrase in entry["phrases"]:
            return intent
    return None



async def route(message: str, history: list[dict], usage: llm.Usage, *,
                today: date | None = None) -> tuple[Route, str]:
    """Use one bounded model call for the answer or the next step."""
    context = [{"role": turn["role"], "content": turn["content"][:3000]} for turn in history[-4:]]
    fallback = "followup" if context else "new"
    try:
        async with asyncio.timeout(_ROUTE_TIMEOUT_S):
            response = await llm.create(
                "write", usage, "route", max_tokens=600,
                system=f"{prompt('route')}\n\n{date_context(today or istanbul_date())}",
                messages=[*context, {"role": "user", "content": message}],
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": _SCHEMA}},
            )
        if getattr(response, "stop_reason", None) == "max_tokens":
            return fallback, ""
        payload = json.loads(next((block.text for block in response.content
                                   if block.type == "text"), ""))
    except (TimeoutError, anthropic.APIError, httpx.HTTPError, ValueError):
        return fallback, ""
    if not isinstance(payload, dict) or payload.get("kind") not in _ROUTES:
        return fallback, ""
    kind, reply = payload["kind"], payload.get("reply")
    if kind == "explanation":
        return (kind, reply.strip()) if isinstance(reply, str) and reply.strip() else (fallback, "")
    return (fallback if not context and kind in {"reformat", "followup"} else kind), ""
