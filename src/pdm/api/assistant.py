"""AI maintenance assistant backed by a local LLM through Ollama's /api/chat.

Grounded: the prompt carries the live model output (risk, RUL, part, reasons,
plan), and the model is told to answer only from it.
"""

from __future__ import annotations

import json
import os

import httpx

SYSTEM = """You are the maintenance assistant for a semiconductor fab's etch tools.
Answer ONLY from the live monitoring data given in the context JSON. If the data does not
answer the question, say so. Be brief and concrete: name machine IDs, the likely failing part,
failure probability, remaining-life range and the top reasons. Never invent sensor values.
When asked for a work order, write it with these headings: Work order, Machine, Suspected part,
Priority, Evidence, Recommended action, Safety notes, Parts and tools, Estimated downtime."""


class AssistantUnavailable(RuntimeError):
    pass


def ollama_settings() -> tuple[str, str]:
    return (os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/"),
            os.environ.get("OLLAMA_MODEL", "qwen3:8b"))


def build_messages(question: str, context: dict, work_order: bool = False) -> list[dict]:
    q = question.strip() or "Summarise the fleet status."
    if work_order:
        q = f"Draft a maintenance work order. {q}"
    return [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": "Context JSON:\n" + json.dumps(context, default=float)[:12000]
         + f"\n\nQuestion: {q}"},
    ]


def ask(question: str, context: dict, work_order: bool = False, timeout: float = 90.0) -> dict:
    url, model = ollama_settings()
    payload = {"model": model, "messages": build_messages(question, context, work_order),
               "stream": False, "think": False, "options": {"temperature": 0.2}}
    try:
        r = httpx.post(f"{url}/api/chat", json=payload, timeout=timeout)
    except httpx.HTTPError as e:
        raise AssistantUnavailable(f"Ollama not reachable at {url} ({type(e).__name__}).") from e
    if r.status_code != 200:
        raise AssistantUnavailable(f"Ollama at {url} returned {r.status_code}: {r.text[:200]}")
    answer = r.json().get("message", {}).get("content", "").strip()
    return {"answer": answer, "model": model}
