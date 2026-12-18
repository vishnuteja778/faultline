"""Load an incident and turn raw telemetry into the evidence that diagnosis works from."""

import gzip
import json
import random
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in gzip.decompress(path.read_bytes()).splitlines()]


def mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def median(xs: list[float]) -> float:
    return sorted(xs)[len(xs) // 2] if xs else 0.0


@dataclass
class Incident:
    id: str
    meta: dict
    metrics: list[dict]
    logs: list[dict]
    spans: list[dict]

    @classmethod
    def load(cls, folder: Path) -> "Incident":
        meta = json.loads((folder / "meta.json").read_text())
        data = {k: _rows(folder / f"{k}.jsonl.gz") for k in ("metrics", "logs", "spans")}
        return cls(folder.name, meta, **data)

    def window(self, t: float) -> str | None:
        """'before' is the known-healthy period; 'during' is everything from 2 s before the alert.

        The gap between them is skipped because nobody on call knows when the fault began.
        """
        if t < self.meta["healthy_until"]:
            return "before"
        return "during" if t >= self.meta["alert_at"] - 2 else None

    @cached_property
    def services(self) -> list[str]:
        return sorted({m["service"] for m in self.metrics if self.window(m["t"]) == "before"})

    @cached_property
    def edges(self) -> list[tuple[str, str]]:
        """Who calls whom, learned from traces rather than read from the topology file."""
        return sorted({(s["service"], s["peer"]) for s in self.spans if s["side"] == "client"})

    @cached_property
    def service_stats(self) -> dict[str, dict]:
        """Per service and window: traffic, error rate, latency, memory, and 'own' numbers.

        Own time is a request's duration minus the time spent waiting on other services.
        An own error is a failed request in which no downstream call failed.
        """
        out = {s: {} for s in self.services}
        for w in ("before", "during"):
            ms = defaultdict(list)
            for m in self.metrics:
                if self.window(m["t"]) == w:
                    ms[m["service"]].append(m)
            waiting, failed_child = Counter(), set()
            for s in self.spans:
                if s["side"] == "client":
                    waiting[s["parent"]] += s["ms"]
                    if not s["ok"]:
                        failed_child.add(s["parent"])
            own_ms, own_err = defaultdict(list), defaultdict(list)
            for s in self.spans:
                if s["side"] == "server" and self.window(s["t"]) == w:
                    own_ms[s["service"]].append(max(0, s["ms"] - waiting[s["span"]]))
                    own_err[s["service"]].append(not s["ok"] and s["span"] not in failed_child)
            for svc in self.services:
                m = ms[svc]
                reqs = sum(x["requests"] for x in m)
                out[svc][w] = {
                    "reporting": bool(m) and m[-1]["t"] > self._last_tick(w) - 2.5,
                    "requests_per_s": round(reqs / max(1, len(m)), 1),
                    "error_rate": round(sum(x["errors"] for x in m) / max(1, reqs), 3),
                    "p95_ms": round(median([x["p95_ms"] for x in m if x["requests"]]), 1),
                    "traced": bool(own_ms[svc]),
                    "own_ms": round(mean(own_ms[svc]), 1),
                    "own_error_rate": round(mean(own_err[svc]), 3),
                    "rss_mb": round(m[-1]["rss_mb"], 1) if m else 0.0,
                }
        return out

    def _last_tick(self, w: str) -> float:
        return self.meta["healthy_until"] if w == "before" else self.meta["ends_at"]

    @cached_property
    def edge_stats(self) -> dict[tuple[str, str], dict]:
        """Per call edge and window: how calls look to the caller, next to how the callee saw them.

        When the caller sees failures but the callee answered every request it received, the
        problem is on the caller's side.
        """
        calls, served = defaultdict(list), defaultdict(list)
        owner = {s["span"]: s["service"] for s in self.spans if s["side"] == "server"}
        for s in self.spans:
            if s["side"] == "client":
                calls[(s["service"], s["peer"]), self.window(s["t"])].append(s)
            elif s.get("parent") in owner:
                served[(owner[s["parent"]], s["service"]), self.window(s["t"])].append(s)
        out = {}
        for e in self.edges:
            out[e] = {}
            for w in ("before", "during"):
                c, r = calls[e, w], served[e, w]
                out[e][w] = {
                    "calls": len(c),
                    "failure_rate": round(mean([not x["ok"] for x in c]), 3),
                    "caller_ms": round(median([x["ms"] for x in c]), 1),
                    "callee_received": len(r),
                    "callee_ms": round(median([x["ms"] for x in r]), 1),
                    "callee_error_rate": round(mean([not x["ok"] for x in r]), 3),
                }
        return out

    def log_groups(self, window: str) -> Counter:
        return Counter((x["service"], x["level"], x["msg"])
                       for x in self.logs if self.window(x["t"]) == window)  # fmt: skip


def make_patchy(inc: Incident, untraced: int = 8, keep: float = 0.15) -> Incident:
    """The same incident as seen by a company with gaps in its tracing.

    Some services send no traces at all and the rest are sampled lightly. Logs and metrics stay.
    The choice depends only on the incident id, so every method faces the same gaps.
    """
    rng = random.Random(inc.id)
    silent = set(rng.sample(inc.services, untraced))
    kept = {t for t in sorted({s["trace"] for s in inc.spans}) if rng.random() < keep}
    spans = [s for s in inc.spans if s["trace"] in kept and s["service"] not in silent]
    return Incident(inc.id, inc.meta, inc.metrics, inc.logs, spans)


def load_all(root: Path) -> list[tuple[Incident, dict]]:
    out = []
    for folder in sorted((root / "incidents").iterdir()):
        label = json.loads((root / "labels" / f"{folder.name}.json").read_text())
        out.append((Incident.load(folder), label))
    return out
