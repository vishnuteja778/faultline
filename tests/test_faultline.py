import json
from pathlib import Path

import httpx
import pytest

from faultline import chaos
from faultline.agent import LLM, investigate, validate
from faultline.baselines import blame_graph, loudest
from faultline.evaluate import interval, score
from faultline.incident import Incident, make_patchy
from faultline.tools import Toolbox


def make(during: dict, spans: list[dict]) -> Incident:
    """Tiny incident: gateway calls cart. Healthy until 7 s, alert at 10 s, ends at 17 s."""
    metrics = []
    for svc in ("gateway", "cart"):
        for t in range(1, 17):
            m = {"service": svc, "t": t, "requests": 10, "errors": 0, "p50_ms": 5, "p95_ms": 10,
                 "rss_mb": 30}  # fmt: skip
            if t >= 8:
                m |= during.get(svc, {})
            metrics.append(m)
    meta = {"healthy_until": 7, "alert_at": 10, "ends_at": 17,
            "deploys": [{"service": "gateway", "t": 7.5}]}  # fmt: skip
    return Incident("t", meta, metrics, [], spans)


def request(n: int, t: float, *, client_ok=True, cart_ok=True, cart_ms=5, reached=True) -> list:
    g, c = f"g{n}", f"c{n}"
    rows = [
        {"side": "client", "service": "gateway", "peer": "cart", "parent": g, "t": t,
         "ms": cart_ms + 1, "ok": client_ok},
        {"side": "server", "service": "gateway", "span": g, "parent": None, "t": t,
         "ms": cart_ms + 4, "ok": client_ok},
    ]  # fmt: skip
    if reached:
        rows.append({"side": "server", "service": "cart", "span": c, "parent": g, "t": t,
                     "ms": cart_ms, "ok": cart_ok})  # fmt: skip
    return rows


def spans(**bad) -> list:
    healthy = [r for i in range(10) for r in request(i, 1 + i / 2)]
    return healthy + [r for i in range(10, 20) for r in request(i, 10 + (i - 10) / 2, **bad)]


ALL_FAIL = {"errors": 10}


def test_error_is_charged_to_the_service_that_raised_it():
    inc = make({"gateway": ALL_FAIL, "cart": ALL_FAIL}, spans(client_ok=False, cart_ok=False))
    assert blame_graph(inc)[0] == "cart"


def test_failed_calls_to_a_healthy_callee_are_charged_to_the_caller():
    inc = make({"gateway": ALL_FAIL}, spans(client_ok=False, reached=False))
    assert blame_graph(inc)[0] == "gateway"


def test_slow_dependency_is_not_charged_to_the_caller():
    slow = {"p95_ms": 300}
    inc = make({"gateway": slow, "cart": slow}, spans(cart_ms=300))
    assert blame_graph(inc)[0] == "cart"
    assert inc.service_stats["gateway"]["during"]["own_ms"] < 10


def test_silent_service_is_blamed():
    inc = make({"gateway": ALL_FAIL}, spans(client_ok=False, reached=False))
    inc.metrics = [m for m in inc.metrics if m["service"] != "cart" or m["t"] < 8]
    assert blame_graph(inc)[0] == loudest(inc)[0] == "cart"


def test_label_is_never_stored_with_the_incident(tmp_path, monkeypatch):
    monkeypatch.setattr(chaos, "WARMUP_S", 1)
    assert chaos.run_incident(2, 99, tmp_path, 23000)  # a real crash in real processes
    label = json.loads((tmp_path / "labels/s99-002.json").read_text())
    folder = tmp_path / "incidents/s99-002"
    meta = json.loads((folder / "meta.json").read_text())
    assert set(meta) == {"id", "healthy_until", "alert_at", "ends_at", "deploys"}
    assert blame_graph(Incident.load(folder))[0] == label["root_cause"]


def test_plan_is_repeatable():
    assert chaos.plan(5, 1) == chaos.plan(5, 1) != chaos.plan(5, 2)


def test_made_up_citations_are_dropped_and_counted():
    box = Toolbox(make({}, spans()))
    box.overview()
    args = {"root_cause": "cart", "ranking": ["gateway"], "confidence": 0.9, "explanation": "x",
            "evidence": ["E1", "[E99]"], "suggested_action": "x"}  # fmt: skip
    report, invented = validate(json.dumps(args), box)
    assert (report.evidence, invented, report.ranking) == (["E1"], 1, ["cart", "gateway"])
    with pytest.raises(ValueError, match="none of the cited"):
        validate(json.dumps(args | {"evidence": ["E99"]}), box)


def test_agent_survives_bad_input_and_finishes(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "fake")
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.test/v1")
    good = {"root_cause": "cart", "ranking": ["cart"], "confidence": 0.7, "explanation": "x",
            "evidence": ["E1"], "suggested_action": "x"}  # fmt: skip
    script = iter([("overview", "{}"), ("service_detail", '{"service": "nope"}'),
                   ("service_detail", "{broken"), ("submit_report", '{"root_cause": "cart"}'),
                   ("submit_report", json.dumps(good))])  # fmt: skip
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/v1/chat/completions"
        seen.append(json.loads(req.content)["messages"][-1]["content"])
        name, args = next(script)
        call = {"id": "1", "type": "function", "function": {"name": name, "arguments": args}}
        return httpx.Response(200, json={
            "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [call]}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2}})  # fmt: skip

    r = investigate(make({}, spans()), LLM(httpx.MockTransport(handler)))
    assert r.report.root_cause == "cart" and r.steps == 5 and r.tokens_in == 50
    assert "unknown service" in seen[2] and "bad arguments" in seen[3] and "rejected" in seen[4]


def test_scoring():
    labels = {i: {"root_cause": "a", "fault": {"kind": "crash"}} for i in "xyz"}
    s = score({"x": ["a"], "y": ["b", "a"], "z": []}, labels)
    assert (s["n"], s["top1"], s["top3"]) == (3, 1, 2)
    assert interval(50, 100) == "40% to 60%"


def test_patchy_view_hides_traces_but_not_metrics():
    folder = sorted(Path("data/test/incidents").iterdir())[0]
    full = Incident.load(folder)
    patchy = make_patchy(full)
    assert len(full.services) == len(patchy.services) == 14
    untraced = [s for s, w in patchy.service_stats.items() if not w["before"]["traced"]]
    assert len(untraced) >= 8
    assert len(patchy.spans) < len(full.spans) / 3
    box = Toolbox(patchy)
    assert "no traces" in box.service_detail(untraced[0])
    assert patchy.spans == make_patchy(full).spans
