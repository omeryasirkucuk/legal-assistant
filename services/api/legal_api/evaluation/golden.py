"""Run the golden question set and report grounding, coverage, length, cost and latency.

    uv run python -m legal_api.evaluation.golden [--only ID ...] [--concurrency 3]

Each run writes the full answers and metrics to var/eval/<timestamp>.jsonl.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from contextlib import aclosing
from datetime import UTC, datetime

from legal_api import llm
from legal_api.agent.pipeline import WrittenResult
from legal_api.agent.turn import Previous, turn_events
from legal_api.config import REPO_ROOT
from legal_api.db.app_models import LLMConnectionSettings
from legal_api.db.session import get_sessionmaker
from legal_api.evaluation.coverage import grade_coverage
from legal_api.privacy.llm_settings import runtime_config

QUESTIONS = REPO_ROOT / "eval" / "golden" / "questions.jsonl"
OUT_DIR = REPO_ROOT / "var" / "eval"


async def metrics(item: dict, result: WrittenResult) -> dict:
    grading = llm.Usage()
    # Graded on the answer as the lawyer reads it: citation chips show the source.
    citations = {e.key: e.citation for e in result.ledger}
    text = re.sub(r"\[\[(E\d+)\]\]", lambda m: f"({citations.get(m.group(1), m.group(1))})",
                  result.text)
    covered = await grade_coverage(item["question"], text, item["must_cover"], grading)
    cited = {k for s in result.written.segments for k in s.keys}
    return {
        "id": item["id"],
        "expect": item["expect"],
        "task": result.understanding.task,
        "sources": len(list(result.ledger)),
        "cited": len(cited),
        "flagged": len(result.written.flagged),
        "flagged_sentences": result.written.flagged,
        "coverage": f"{sum(covered)}/{len(covered)}" if covered else "-",
        "covered": covered,
        "chars": len(text),
        # What was understood and found, to diagnose a miss without rerunning.
        "trace": result.trace,
        "cost_usd": round(result.usage.cost_usd, 4),
        "cost_by_step": result.usage.by_purpose(),
        "eval_cost_usd": round(grading.cost_usd, 4),
        "seconds": result.timings.get("total_s", 0.0),
        "timings": result.timings,
        "answer": text,
        "cited_sources": [f"[{e.key}] {e.citation}" for e in result.ledger if e.key in cited],
    }


def _passed(m: dict) -> bool:
    if not (m["covered"] and all(m["covered"]) and m["answer"].strip()):
        return False
    if m["expect"] == "answer":
        return m["cited"] > 0 and m["flagged"] == 0
    if m["expect"] == "abstain":
        return all(flag.get("reason") == "citation_missing"
                   for flag in m["flagged_sentences"])
    return False


async def _chat_answer(item: dict) -> WrittenResult:
    history = item.get("history") or []
    previous = None
    if len(history) >= 2 and history[-2]["role"] == "user" and history[-1]["role"] == "assistant":
        previous = Previous(history[-2]["content"], None, history[-1]["content"])
    holder = {}
    async with aclosing(turn_events(item["question"], history, previous, holder)) as events:
        async for _ in events:
            pass
    return holder["result"]


async def run(only: list[str], concurrency: int, max_usd: float) -> bool:
    items = [json.loads(line) for line in QUESTIONS.read_text(encoding="utf-8").splitlines()
             if line.strip()]
    items = [i for i in items if not only or i["id"] in only]
    if not items:
        raise ValueError("no golden questions selected")
    async with get_sessionmaker()() as db:
        config = runtime_config(await db.get(LLMConnectionSettings, 1))
    gate = asyncio.Semaphore(concurrency)
    spent = 0.0

    async def one(item: dict) -> dict | None:
        nonlocal spent
        async with gate:
            if spent >= max_usd:
                print(f"  skipped {item['id']}: budget {max_usd} $ reached", flush=True)
                return None
            token = llm.set_runtime_config(config)
            try:
                m = await metrics(item, await _chat_answer(item))
            finally:
                llm.reset_runtime_config(token)
            spent += m["cost_usd"] + m["eval_cost_usd"]
            print(f"  done {m['id']}: {m['seconds']}s ${m['cost_usd']} cov {m['coverage']}",
                  flush=True)
            return m

    results = [r for r in await asyncio.gather(*(one(i) for i in items)) if r]
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"{datetime.now(UTC):%Y%m%dT%H%M%S}.jsonl"
    out.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in results) + "\n",
                   encoding="utf-8")

    print(f"\n{'id':<12}{'pass':<6}{'cov':<6}{'task':<14}{'srcs':<6}{'flag':<6}"
          f"{'chars':<7}{'sec':<7}{'$':<7}")
    for m in results:
        print(f"{m['id']:<12}{'yes' if _passed(m) else 'NO':<6}{m['coverage']:<6}"
              f"{m['task']:<14}{m['sources']:<6}{m['flagged']:<6}{m['chars']:<7}"
              f"{m['seconds']:<7}{m['cost_usd']:<7}")
    points = [c for m in results for c in m["covered"]]
    seconds = sorted(m["seconds"] for m in results)
    print(f"\npassed {sum(_passed(m) for m in results)}/{len(results)}; "
          f"coverage {sum(points)}/{len(points)}; "
          f"median {seconds[len(seconds) // 2] if seconds else 'n/a'}s; "
          f"answers ${sum(m['cost_usd'] for m in results):.2f} + "
          f"grading ${sum(m['eval_cost_usd'] for m in results):.2f}")
    steps: dict[str, float] = {}
    for m in results:
        for step, row in m["cost_by_step"].items():
            steps[step] = steps.get(step, 0.0) + row["usd"]
    print("cost by step: " + ", ".join(f"{k} ${v:.3f}" for k, v in steps.items()))
    print(f"details: {out}")
    return len(results) == len(items) and all(_passed(m) for m in results)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", nargs="*", default=[])
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--max-usd", type=float, default=0.5,
                        help="stop starting new questions once this much has been spent")
    args = parser.parse_args()
    raise SystemExit(0 if asyncio.run(run(args.only, args.concurrency, args.max_usd)) else 1)


if __name__ == "__main__":
    main()
