"""An LLM agent that investigates an incident with tools and has to cite what it found.

Works with any provider that offers the OpenAI chat-completions format, including Groq, OpenAI,
Gemini's compatibility endpoint and a local Ollama. Configure it with LLM_BASE_URL, LLM_API_KEY
and LLM_MODEL.
"""

import json
import os
import time
from dataclasses import dataclass

import httpx
from pydantic import BaseModel, Field, ValidationError

from .incident import Incident
from .tools import SCHEMAS, Toolbox

MAX_STEPS = 14
PROMPT = """You are the on-call engineer. An alert fired on the gateway of a microservice shop.
Find the ONE service where the problem started.

How failures spread: a broken service makes every service above it look broken too. So the
loudest service is often a victim. Follow failing or slow calls downward until you reach a service
whose own processing got worse, or that stopped reporting.
One trap: if a caller sees failures but the callee handled its requests normally, or never received
them, the fault is in the caller's configuration.
Deploys are hints. Most are harmless.

Investigate with the tools, then call submit_report exactly once. Cite the [E..] ids of the facts
that support your answer. Set confidence to the probability that you are right."""


class Report(BaseModel):
    root_cause: str = Field(description="Name of the service where the problem started")
    ranking: list[str] = Field(description="Top 3 suspects, most likely first")
    confidence: float = Field(ge=0, le=1)
    explanation: str = Field(description="Two or three sentences on how the failure spread")
    evidence: list[str] = Field(min_length=1, description="Ids of supporting facts, like E7")
    suggested_action: str


SUBMIT = {"type": "function", "function": {
    "name": "submit_report",
    "description": "Finish the investigation.",
    "parameters": Report.model_json_schema(),
}}  # fmt: skip


@dataclass
class Result:
    report: Report | None
    steps: int
    seconds: float
    tokens_in: int
    tokens_out: int
    invented_citations: int = 0
    error: str = ""


class LLM:
    def __init__(self, transport: httpx.BaseTransport | None = None):
        self.model = os.environ.get("LLM_MODEL", "")
        base, key = os.environ.get("LLM_BASE_URL", ""), os.environ.get("LLM_API_KEY", "")
        if not (self.model and base):
            raise SystemExit("Set LLM_BASE_URL, LLM_MODEL and LLM_API_KEY (see README).")
        self.http = httpx.Client(base_url=base.rstrip("/") + "/", timeout=90, transport=transport,
                                 headers={"Authorization": f"Bearer {key}"})  # fmt: skip

    def chat(self, messages: list[dict], must_submit: bool) -> dict:
        body = {"model": self.model, "messages": messages, "temperature": 0,
                "tools": [SUBMIT] if must_submit else [*SCHEMAS, SUBMIT],
                "tool_choice": "required" if must_submit else "auto"}  # fmt: skip
        for attempt in range(6):
            r = self.http.post("chat/completions", json=body)
            if r.status_code not in (429, 500, 502, 503):
                break
            try:
                wait = float(r.headers.get("retry-after", ""))
            except ValueError:
                wait = 2**attempt
            time.sleep(min(60, wait))
        if r.status_code >= 400:
            raise RuntimeError(f"LLM returned {r.status_code}: {r.text[:300]}")
        return r.json()


def validate(args: str, box: Toolbox) -> tuple[Report, int]:
    """Parse a report, drop citations that no tool returned, and count how many there were."""
    report = Report.model_validate_json(args)
    if report.root_cause not in box.inc.services:
        raise ValueError(f"'{report.root_cause}' is not a service")
    cited = [e.strip("[] ") for e in report.evidence]
    report.evidence = [e for e in cited if e in box.evidence]
    if not report.evidence:
        raise ValueError("none of the cited evidence ids were returned by a tool")
    rest = [s for s in report.ranking if s in box.inc.services and s != report.root_cause]
    report.ranking = [report.root_cause, *dict.fromkeys(rest)][:3]
    return report, len(cited) - len(report.evidence)


def investigate(inc: Incident, llm: LLM, box: Toolbox | None = None) -> Result:
    box = box or Toolbox(inc)
    out = Result(None, 0, 0, 0, 0)
    messages = [{"role": "system", "content": PROMPT},
                {"role": "user", "content": "The alert just fired. Investigate."}]  # fmt: skip
    start = time.time()
    try:
        while out.steps < MAX_STEPS and out.report is None:
            out.steps += 1
            data = llm.chat(messages, must_submit=out.steps >= MAX_STEPS - 2)
            usage = data.get("usage") or {}
            out.tokens_in += usage.get("prompt_tokens", 0)
            out.tokens_out += usage.get("completion_tokens", 0)
            msg = data["choices"][0]["message"]
            calls = msg.get("tool_calls") or []
            messages.append({"role": "assistant", "content": msg.get("content") or ""}
                            | ({"tool_calls": calls} if calls else {}))  # fmt: skip
            if not calls:
                messages.append({"role": "user", "content": "Use a tool or call submit_report."})
            for c in calls:
                name, args = c["function"]["name"], c["function"].get("arguments") or "{}"
                if name == "submit_report":
                    try:
                        out.report, out.invented_citations = validate(args, box)
                        break
                    except (ValidationError, ValueError) as e:
                        reply = f"Report rejected: {e}. Fix it and submit again."
                else:
                    try:
                        parsed = json.loads(args) or {}
                        reply = box.call(name, parsed)
                    except (json.JSONDecodeError, TypeError) as e:
                        reply = f"error: bad arguments: {e}"
                messages.append({"role": "tool", "tool_call_id": c["id"], "content": reply})
        if out.report is None:
            out.error = "no valid report within the step limit"
    except (httpx.HTTPError, RuntimeError, KeyError) as e:
        out.error = f"{type(e).__name__}: {e}"
    out.seconds = round(time.time() - start, 1)
    return out
