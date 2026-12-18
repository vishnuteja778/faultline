"""Build a single-page demo where visitors try to find the root cause before the algorithm does."""

import json
from collections import defaultdict
from pathlib import Path

from .baselines import blame_graph, blame_scores, loudest
from .incident import load_all
from .tools import Toolbox

PER_FAULT = 3


def build(data: Path, out: Path) -> None:
    groups = defaultdict(list)
    for inc, label in load_all(data):
        groups[label["fault"]["kind"]].append((inc, label))
    # Interleave fault types, taking the first few of each. No picking by result.
    picked = [g[i] for i in range(PER_FAULT) for g in groups.values() if i < len(g)]
    incidents = []
    for inc, label in picked:
        box = Toolbox(inc)
        detail = {s: [f.split("] ", 1)[1] for f in
                      (box.service_detail(s) + "\n" + box.call_edges(s) + "\n" + box.error_logs(s))
                      .splitlines() if "] " in f] for s in inc.services}  # fmt: skip
        incidents.append({
            "id": inc.id, "truth": label["root_cause"], "fault": label["fault"]["kind"],
            "stats": inc.service_stats, "detail": detail,
            "deploys": [d["service"] for d in inc.meta["deploys"]],
            "loudest": loudest(inc)[0], "graph": blame_graph(inc)[0],
            "scores": {s: round(v, 2) for s, v in blame_scores(inc).items()},
        })  # fmt: skip
    edges = sorted({e for inc, _ in picked for e in inc.edges})
    payload = json.dumps({"incidents": incidents, "edges": edges}, separators=(",", ":"))
    html = (Path(__file__).parent / "demo.html").read_text(encoding="utf-8")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html.replace("/*DATA*/null", payload.replace("</", "<\\/")), encoding="utf-8")
    print(f"wrote {out} with {len(incidents)} incidents")
