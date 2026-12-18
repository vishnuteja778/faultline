"""Diagnosis without an LLM. Anything the LLM agent does has to beat these to be worth its cost."""

from .incident import Incident


def _ranked(scores: dict[str, float]) -> list[str]:
    return sorted(scores, key=lambda s: (-scores[s], s))


def loudest(inc: Incident) -> list[str]:
    """Blame whichever service's dashboard got worse the most. Roughly what a tired human does."""
    scores = {}
    for svc, w in inc.service_stats.items():
        b, d = w["before"], w["during"]
        scores[svc] = (d["error_rate"] - b["error_rate"]) + (d["p95_ms"] / max(1, b["p95_ms"]) - 1)
        if not d["reporting"]:
            scores[svc] = 1e6
    return _ranked(scores)


def newest_deploy(inc: Incident) -> list[str]:
    """Blame the most recent deploy, then fall back to the loudest service."""
    deployed = [d["service"] for d in reversed(inc.meta["deploys"])]
    return list(dict.fromkeys(deployed + loudest(inc)))


def blame_scores(inc: Incident) -> dict[str, float]:
    """Score each service by the harm that starts there rather than harm passed on from below.

    Three kinds of harm, on one scale where 1.0 means every request fails or is 100 ms slower:
      - own errors and own added time
      - the service has stopped reporting
      - calls that fail although the callee looks healthy, which is charged to the caller

    Without traces, own harm cannot be separated from harm passed on, so a service that sends none
    is scored on half of what its metrics show.
    """
    scores = {}
    for svc, w in inc.service_stats.items():
        b, d = w["before"], w["during"]
        if not d["reporting"]:
            scores[svc] = 10.0
            continue
        if d["traced"] and b["traced"]:
            scores[svc] = max(0, d["own_error_rate"] - b["own_error_rate"])
            scores[svc] += max(0, d["own_ms"] - b["own_ms"]) / 100
        else:
            scores[svc] = max(0, d["error_rate"] - b["error_rate"]) / 2
            scores[svc] += max(0, d["p95_ms"] - b["p95_ms"]) / 200
    for (caller, callee), w in inc.edge_stats.items():
        b, d = w["before"], w["during"]
        new_failures = d["failure_rate"] - b["failure_rate"]
        before, during = inc.service_stats[callee].values()
        if during["traced"]:
            callee_errors, slower_by = d["callee_error_rate"], d["callee_ms"] - b["callee_ms"]
        else:
            callee_errors = during["error_rate"]
            slower_by = during["p95_ms"] - before["p95_ms"]
        if new_failures > 0 and during["reporting"] and slower_by <= 60:
            scores[caller] += max(0, new_failures - callee_errors)
    return scores


def blame_graph(inc: Incident) -> list[str]:
    return _ranked(blame_scores(inc))


BASELINES = {"newest-deploy": newest_deploy, "loudest": loudest, "blame-graph": blame_graph}
