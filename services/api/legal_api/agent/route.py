"""What a message in an ongoing chat asks for.

- new: a legal question that does not depend on the earlier answer;
- reformat: a change to how the earlier answer is presented (shorter, as a list, simpler);
  answered from the earlier answer's own cited sub-answers, without new retrieval;
- followup: a legal question that builds on the earlier one ("and for bills of exchange?");
  retrieved for together with the question it follows.

The decision model makes this judgment from the text. Without one, a message after an
answer is treated as a follow-up, as before.
"""

from __future__ import annotations

import asyncio
import re
from typing import Literal

from legal_api import decisions, llm
from legal_api.locale import chat_turns

Route = Literal["new", "reformat", "followup", "out_of_scope"]

INSTRUCTIONS = ("A lawyer is chatting with a legal research assistant. Decide what the new "
                "message asks for, given the previous question and the previous answer.")
CRITERIA = {
    "out_of_scope": "Only unrelated to legal work, even after a legal answer (e.g. just "
                    "a match score, weather or a recipe). A legal question about sports and "
                    "an answer to a pending question about the case are in scope.",
    "new": "A new legal question that can be answered without the previous answer.",
    "reformat": "Only a change to how the previous answer is presented (shorter, as a list or "
                "table, simpler words, only part of it). Nothing is asked that the previous "
                "answer does not already contain.",
    "followup": "Asks something the previous answer did not cover, about the same matter: "
                "what to do next, the steps or stages, the procedure, a further case, "
                "condition, exception or consequence, or a document to draft. A request "
                "for the justification, an example testing the result, an alternative "
                "interpretation, or verification is a follow-up when that content is missing.",
}


def direct_intent(message: str) -> str | None:
    """Only match complete utterances; a greeting introducing a question needs research."""
    phrase = " ".join(re.findall(r"\w+", message.casefold().replace("i\u0307", "i")))
    for intent, entry in chat_turns().items():
        if phrase in entry["phrases"]:
            return intent
    return None


async def route(message: str, previous_question: str | None, previous_answer: str | None,
                usage: llm.Usage) -> Route:
    if not previous_question or not previous_answer:
        return "new"
    if not decisions.enabled():
        return "followup"
    state = {"previous_question": previous_question,
             "previous_answer": previous_answer[:6000], "new_message": message}
    try:
        async with asyncio.timeout(2), decisions.client() as client:
            picked = await decisions.choose(client, state, INSTRUCTIONS, CRITERIA, usage, "route")
    except TimeoutError:
        return "followup"
    return picked[0] if picked else "followup"
