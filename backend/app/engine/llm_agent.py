"""Optional LLM text mode: the same two agents as voice (same prompts, same tools), driven by an
OpenAI-compatible chat model with function calling. Enabled when OPENAI_API_KEY is set and the
client asks for mode="llm". Without a key the deterministic decision engine answers instead."""

from __future__ import annotations

import json
from typing import Any

import httpx

from app.config import settings
from app.engine.memory import Session
from app.prompts import PRIMARY_PROMPT, SPECIALIST_PROMPT
from app.tools import registry as T

URL = "https://api.openai.com/v1/chat/completions"


def _tools(agent: str) -> list[dict[str, Any]]:
    names = T.PRIMARY_TOOLS if agent == "primary" else T.SPECIALIST_TOOLS
    out = [{"type": "function", "function": T.SCHEMAS[n]} for n in names]
    if agent == "primary":
        out.append({"type": "function", "function": {"name": "handoff_to_core_admissions_specialist",
                                                      "description": "Hand the live conversation to the specialist. Only after transfer_to_core_admissions_agent succeeded.",
                                                      "parameters": {"type": "object", "properties": {}}}})
    return out


def _history(s: Session, agent: str) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = [{"role": "system", "content": PRIMARY_PROMPT if agent == "primary" else SPECIALIST_PROMPT}]
    msgs.append({"role": "system", "content": "Known student profile: " + json.dumps(s.profile.known())})
    for m in s.transcript[-24:]:
        if m["role"] in ("user", "assistant"):
            msgs.append({"role": m["role"], "content": m["text"]})
    return msgs


def _chat(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
    r = httpx.post(URL, timeout=45, headers={"Authorization": f"Bearer {settings.openai_api_key}"},
                   json={"model": settings.openai_model, "messages": messages, "tools": tools, "temperature": 0.3})
    r.raise_for_status()
    return r.json()["choices"][0]["message"]


def _run_agent(s: Session, agent: str, max_steps: int = 6) -> tuple[str, bool]:
    messages = _history(s, agent)
    if agent == "specialist" and not any(m.get("event") == "specialist_intro" for m in s.transcript):
        ctx = T.run(s, "get_handoff_context", {})
        messages.append({"role": "system", "content": "Handoff context (already fetched): " + json.dumps(ctx)[:6000]})
    handoff = False
    for _ in range(max_steps):
        msg = _chat(messages, _tools(agent))
        calls = msg.get("tool_calls") or []
        if not calls:
            return (msg.get("content") or "").strip(), handoff
        messages.append(msg)
        for c in calls:
            name = c["function"]["name"]
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except ValueError:
                args = {}
            if name == "handoff_to_core_admissions_specialist":
                result = {"ok": s.current_agent == "specialist"}
                handoff = s.current_agent == "specialist"
            else:
                result = T.run(s, name, args)
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": json.dumps(result, default=str)[:4000]})
    return "Sorry — I took too long on that. Could you say it again?", handoff


def handle_message_llm(s: Session, text: str) -> dict[str, Any]:
    from app.engine.counsellor import analyse

    s.add("user", text)
    before = len(s.tool_calls)
    a = analyse(s, text)  # keeps the structured profile current, same as voice tools do
    replies = []
    agent = s.current_agent
    reply, handoff = _run_agent(s, agent)
    s.add("assistant", reply)
    replies.append({"agent": agent, "text": reply})
    if agent == "primary" and s.current_agent == "specialist":
        intro, _ = _run_agent(s, "specialist")
        s.add("assistant", intro, event="specialist_intro")
        replies.append({"agent": "specialist", "text": intro})
    T.run(s, "save_conversation", {})
    return {"session_id": s.id, "replies": replies, "current_agent": s.current_agent, "intents": a["intents"], "underlying": a["underlying"],
            "trees": a["trees"], "tools_used": [c["tool"] for c in s.tool_calls[before:]], "escalation": None,
            "decision_path": ["llm mode: model followed the decision trees in its prompt"], "profile": s.profile.known(), "transfer": s.transfer}
