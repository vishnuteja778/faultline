"""Score diagnoses against the known root causes."""

import json
from collections import defaultdict
from math import sqrt
from pathlib import Path

from .agent import LLM, investigate
from .baselines import BASELINES
from .incident import load_all, make_patchy


def interval(hits: int, n: int) -> str:
    """95% Wilson interval. With about 100 incidents, small gaps between methods mean little."""
    if n == 0:
        return "-"
    p, z = hits / n, 1.96
    mid = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return f"{mid - half:.0%} to {mid + half:.0%}"


def score(rankings: dict[str, list[str]], labels: dict[str, dict]) -> dict:
    by_fault = defaultdict(lambda: [0, 0])
    top1 = top3 = 0
    for i, ranking in rankings.items():
        truth, kind = labels[i]["root_cause"], labels[i]["fault"]["kind"]
        hit = ranking[:1] == [truth]
        top1 += hit
        top3 += truth in ranking[:3]
        by_fault[kind][0] += hit
        by_fault[kind][1] += 1
    return {"n": len(rankings), "top1": top1, "top3": top3, "by_fault": dict(by_fault)}


def evaluate(data: Path, out: Path, with_agent: bool, limit: int | None,
             patchy: bool) -> None:  # fmt: skip
    incidents = load_all(data)[:limit]
    if patchy:
        incidents = [(make_patchy(i), label) for i, label in incidents]
    labels = {i.id: label for i, label in incidents}
    results = {name: score({i.id: f(i) for i, _ in incidents}, labels)
               for name, f in BASELINES.items()}  # fmt: skip
    if with_agent:
        llm = LLM()
        runs = {}
        for inc, label in incidents:
            r = investigate(inc, llm)
            runs[inc.id] = r
            got = r.report.root_cause if r.report else r.error
            print(f"{inc.id}: said {got}, truth {label['root_cause']}", flush=True)
        rankings = {i: r.report.ranking if r.report else [] for i, r in runs.items()}
        n = max(1, len(runs))
        sure = [i for i, r in runs.items() if r.report and r.report.confidence >= 0.8]
        results[f"agent ({llm.model})"] = score(rankings, labels) | {
            "failed_runs": sum(r.report is None for r in runs.values()),
            "confident": len(sure),
            "confident_but_wrong": sum(rankings[i][0] != labels[i]["root_cause"] for i in sure),
            "invented_citations": sum(r.invented_citations for r in runs.values()),
            "mean_steps": round(sum(r.steps for r in runs.values()) / n, 1),
            "mean_seconds": round(sum(r.seconds for r in runs.values()) / n, 1),
            "mean_tokens_in": round(sum(r.tokens_in for r in runs.values()) / n),
            "mean_tokens_out": round(sum(r.tokens_out for r in runs.values()) / n),
        }
    table = render(results)
    out.mkdir(parents=True, exist_ok=True)
    name = data.name + "-patchy" * patchy + "-agent" * with_agent
    (out / f"{name}.json").write_text(json.dumps(results, indent=1))
    (out / f"{name}.md").write_text(table)
    print("\n" + table)


def render(results: dict[str, dict]) -> str:
    lines = ["| Method | Top-1 | 95% interval | Top-3 |", "|---|---|---|---|"]
    for name, r in results.items():
        n, one, three = r["n"], r["top1"], r["top3"]
        lines.append(f"| {name} | {one}/{n} ({one / n:.0%}) | {interval(one, n)} "
                     f"| {three}/{n} ({three / n:.0%}) |")  # fmt: skip
    kinds = sorted({k for r in results.values() for k in r["by_fault"]})
    lines += ["", "Top-1 by fault type:", "", "| Fault | " + " | ".join(results) + " |",
              "|---|" + "---|" * len(results)]  # fmt: skip
    for k in kinds:
        cells = ["{}/{}".format(*r["by_fault"].get(k, (0, 0))) for r in results.values()]
        lines.append(f"| {k} | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"
