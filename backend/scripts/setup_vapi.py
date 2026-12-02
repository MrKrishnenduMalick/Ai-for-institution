"""Create (or export) the Vapi configuration: shared function tools, the two assistants and the squad.

    # write the JSON definitions to ../vapi/ without calling Vapi
    python scripts/setup_vapi.py --dry-run --server-url https://YOUR-API.onrender.com

    # create everything in your Vapi org (needs VAPI_PRIVATE_KEY)
    VAPI_PRIVATE_KEY=... python scripts/setup_vapi.py --server-url https://YOUR-API.onrender.com

It prints VAPI_SQUAD_ID / VAPI_PRIMARY_ASSISTANT_ID to put in the backend's environment.

Design
- Every function tool points at POST {server}/api/vapi/tools (same handlers as text mode).
- Primary assistant "Aria" has the native Vapi `handoff` tool to the specialist; context
  (contextEngineeringPlan "all") and extracted variables travel with the handoff.
- Our backend records the transfer first (transfer_to_core_admissions_agent) and the specialist
  calls get_handoff_context as its first action, so context is guaranteed even if a model
  forgets details.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys

import httpx

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.prompts import PRIMARY_PROMPT, SPECIALIST_PROMPT  # noqa: E402
from app.tools.registry import PRIMARY_TOOLS, SCHEMAS, SPECIALIST_TOOLS  # noqa: E402

API = "https://api.vapi.ai"
OUT = pathlib.Path(__file__).resolve().parents[2] / "vapi"
SPECIALIST_NAME = "Core Admissions Specialist"
PRIMARY_NAME = "Aria - Adamas Admission Counsellor"


def function_tool(name: str, server_url: str, secret: str | None) -> dict:
    server: dict = {"url": f"{server_url}/api/vapi/tools", "timeoutSeconds": 20}
    if secret:
        server["headers"] = {"x-vapi-secret": secret}
    return {"type": "function", "async": False, "function": SCHEMAS[name], "server": server,
            "messages": [{"type": "request-start", "blocking": False, "content": ""}]}


def assistant(name: str, prompt: str, tool_ids: list[str], first_message: str | None, voice_id: str, server_url: str, secret: str | None,
              extra_tools: list[dict] | None = None) -> dict:
    server: dict = {"url": f"{server_url}/api/vapi/events"}
    if secret:
        server["headers"] = {"x-vapi-secret": secret}
    a = {
        "name": name,
        "model": {"provider": "openai", "model": "gpt-4o", "temperature": 0.3,
                  "messages": [{"role": "system", "content": prompt}], "toolIds": tool_ids, "tools": extra_tools or []},
        "voice": {"provider": "vapi", "voiceId": voice_id},
        "transcriber": {"provider": "deepgram", "model": "nova-3", "language": "multi"},
        "firstMessageMode": "assistant-speaks-first" if first_message else "assistant-speaks-first-with-model-generated-message",
        "server": server,
        "serverMessages": ["end-of-call-report", "status-update", "transcript", "tool-calls", "handoff-destination-request"],
        "maxDurationSeconds": 900,
        "backgroundDenoisingEnabled": True,
        "startSpeakingPlan": {"waitSeconds": 0.4},
        "stopSpeakingPlan": {"numWords": 2},
        "analysisPlan": {"summaryPlan": {"enabled": True}},
    }
    if first_message:
        a["firstMessage"] = first_message
    return a


def handoff_tool(specialist_id: str) -> dict:
    return {
        "type": "handoff",
        "destinations": [{
            "type": "assistant",
            "assistantId": specialist_id,
            "description": "Only after evaluate_escalation approved and transfer_to_core_admissions_agent succeeded.",
            "contextEngineeringPlan": {"type": "all"},
            "variableExtractionPlan": {"schema": {"type": "object", "properties": {
                "student_name": {"type": "string", "description": "Name the caller gave"},
                "qualification": {"type": "string"}, "marks": {"type": "string"}, "course": {"type": "string"},
                "unresolved_issue": {"type": "string", "description": "The issue the specialist must resolve"}}}},
        }],
        "function": {"name": "handoff_to_core_admissions_specialist",
                     "parameters": {"type": "object", "properties": {"destination": {"type": "string", "enum": [specialist_id]},
                                                                     "unresolved_issue": {"type": "string"}}, "required": ["destination"]}},
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--server-url", required=True, help="Public base URL of the FastAPI backend, e.g. https://adamas-api.onrender.com")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    server_url = args.server_url.rstrip("/")
    secret = os.getenv("VAPI_WEBHOOK_SECRET")
    key = os.getenv("VAPI_PRIVATE_KEY")
    OUT.mkdir(exist_ok=True)

    names = sorted(set(PRIMARY_TOOLS) | set(SPECIALIST_TOOLS))
    tools = {n: function_tool(n, server_url, secret) for n in names}
    first = ("Hello! I'm Aria, the AI admission counsellor for Adamas University. I can help with courses, eligibility, fees, scholarships and admissions. "
             "Are you a student or a parent, and what would you like help with?")

    if args.dry_run or not key:
        (OUT / "tools.json").write_text(json.dumps(list(tools.values()), indent=2))
        (OUT / "specialist_assistant.json").write_text(json.dumps(assistant(SPECIALIST_NAME, SPECIALIST_PROMPT, [f"<id of {n}>" for n in SPECIALIST_TOOLS], None, "Rohan", server_url, secret), indent=2))
        (OUT / "primary_assistant.json").write_text(json.dumps(assistant(PRIMARY_NAME, PRIMARY_PROMPT, [f"<id of {n}>" for n in PRIMARY_TOOLS], first, "Neha", server_url, secret,
                                                                         [handoff_tool("<specialist assistant id>")]), indent=2))
        (OUT / "squad.json").write_text(json.dumps({"name": "Adamas Admissions", "members": [{"assistantId": "<primary assistant id>"}, {"assistantId": "<specialist assistant id>"}]}, indent=2))
        print(f"Wrote dry-run definitions to {OUT}" + ("" if key else " (no VAPI_PRIVATE_KEY set)"))
        return

    h = {"Authorization": f"Bearer {key}"}
    with httpx.Client(base_url=API, headers=h, timeout=30) as c:
        existing = {t.get("function", {}).get("name"): t["id"] for t in c.get("/tool", params={"limit": 200}).json() if t.get("type") == "function"}
        ids: dict[str, str] = {}
        for n, body in tools.items():
            if n in existing:
                r = c.patch(f"/tool/{existing[n]}", json={k: v for k, v in body.items() if k != "type"})
            else:
                r = c.post("/tool", json=body)
            r.raise_for_status()
            ids[n] = r.json()["id"]
            print("tool", n, ids[n])
        spec = c.post("/assistant", json=assistant(SPECIALIST_NAME, SPECIALIST_PROMPT, [ids[n] for n in SPECIALIST_TOOLS], None, "Rohan", server_url, secret))
        spec.raise_for_status()
        spec_id = spec.json()["id"]
        prim = c.post("/assistant", json=assistant(PRIMARY_NAME, PRIMARY_PROMPT, [ids[n] for n in PRIMARY_TOOLS], first, "Neha", server_url, secret, [handoff_tool(spec_id)]))
        prim.raise_for_status()
        prim_id = prim.json()["id"]
        sq = c.post("/squad", json={"name": "Adamas Admissions", "members": [{"assistantId": prim_id}, {"assistantId": spec_id}]})
        sq.raise_for_status()
        print("\nAdd to the backend environment:")
        print(f"VAPI_PRIMARY_ASSISTANT_ID={prim_id}\nVAPI_SPECIALIST_ASSISTANT_ID={spec_id}\nVAPI_SQUAD_ID={sq.json()['id']}")


if __name__ == "__main__":
    main()
