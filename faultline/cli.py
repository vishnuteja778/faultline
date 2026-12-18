"""Command line: break the shop, diagnose an incident, score the methods, build the demo page."""

import argparse
from pathlib import Path

from .agent import LLM, investigate
from .baselines import blame_scores
from .chaos import generate
from .demo import build
from .evaluate import evaluate
from .incident import Incident, make_patchy
from .tools import Toolbox


def diagnose(folder: Path, use_agent: bool, patchy: bool) -> None:
    inc = Incident.load(folder)
    if patchy:
        inc = make_patchy(inc)
    box = Toolbox(inc)
    if not use_agent:
        scores = sorted(blame_scores(inc).items(), key=lambda kv: -kv[1])[:3]
        print(f"{inc.id}: alert fired {inc.meta['alert_at']:.1f}s into the recording\n")
        print("Where the harm starts (blame-graph):")
        for s, v in scores:
            print(f"  {s:<14} {v:.2f}")
        print(f"\nEvidence for {scores[0][0]}:")
        print(box.service_detail(scores[0][0]), box.call_edges(scores[0][0]), sep="\n")
        return
    r = investigate(inc, LLM(), box)
    if r.report is None:
        raise SystemExit(f"investigation failed: {r.error}")
    print(f"Root cause: {r.report.root_cause} (confidence {r.report.confidence:.0%})")
    print(r.report.explanation)
    for e in r.report.evidence:
        print(f"  [{e}] {box.evidence[e]}")
    print(f"Suggested action: {r.report.suggested_action}")
    print(f"{r.steps} steps, {r.seconds}s, {r.tokens_in} tokens in, {r.tokens_out} out")


def main() -> None:
    p = argparse.ArgumentParser(prog="faultline", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate", help="inject faults into running services and record them")
    g.add_argument("--count", type=int, default=7)
    g.add_argument("--seed", type=int, default=3)
    g.add_argument("--workers", type=int, default=2)
    g.add_argument("--out", type=Path, default=Path("data/mine"))
    d = sub.add_parser("diagnose", help="diagnose one recorded incident")
    d.add_argument("incident", type=Path)
    d.add_argument("--agent", action="store_true", help="use the LLM agent")
    d.add_argument("--patchy", action="store_true", help="remove most of the tracing first")
    e = sub.add_parser("evaluate", help="score every method on a dataset")
    e.add_argument("data", type=Path, nargs="?", default=Path("data/test"))
    e.add_argument("--agent", action="store_true", help="also run the LLM agent")
    e.add_argument("--patchy", action="store_true", help="remove most of the tracing first")
    e.add_argument("--limit", type=int, help="only the first N incidents")
    e.add_argument("--out", type=Path, default=Path("results"))
    m = sub.add_parser("demo", help="build the demo page from a dataset")
    m.add_argument("data", type=Path, nargs="?", default=Path("data/test"))
    m.add_argument("--out", type=Path, default=Path("docs/index.html"))
    a = p.parse_args()
    if a.cmd == "generate":
        generate(a.count, a.seed, a.out, a.workers)
    elif a.cmd == "diagnose":
        diagnose(a.incident, a.agent, a.patchy)
    elif a.cmd == "evaluate":
        evaluate(a.data, a.out, a.agent, a.limit, a.patchy)
    else:
        build(a.data, a.out)


if __name__ == "__main__":
    main()
