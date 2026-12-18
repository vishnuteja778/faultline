"""Read-only tools the agent investigates with.

Every fact a tool returns carries an id such as [E7]. The final report has to cite those ids, so
a citation the agent made up can be caught by checking it against what was really returned.
"""

from .incident import Incident


class Toolbox:
    def __init__(self, inc: Incident):
        self.inc = inc
        self.evidence: dict[str, str] = {}
        self._ids: dict[str, str] = {}
        self.calls = 0

    def _fact(self, text: str) -> str:
        if text not in self._ids:  # the same fact keeps its id when a tool is called twice
            self._ids[text] = f"E{len(self._ids) + 1}"
            self.evidence[self._ids[text]] = text
        return f"[{self._ids[text]}] {text}"

    def _check(self, service: str) -> None:
        if service not in self.inc.services:
            raise ValueError(f"unknown service '{service}'. Known: {', '.join(self.inc.services)}")

    def overview(self) -> str:
        """Error rate, p95 latency and traffic for every service, before and during."""
        lines = []
        for s, w in self.inc.service_stats.items():
            b, d = w["before"], w["during"]
            if not d["reporting"]:
                lines.append(self._fact(f"{s}: STOPPED REPORTING METRICS during the incident"))
                continue
            lines.append(self._fact(
                f"{s}: errors {b['error_rate']:.0%} -> {d['error_rate']:.0%}, "
                f"p95 {b['p95_ms']:.0f} -> {d['p95_ms']:.0f} ms, "
                f"traffic {b['requests_per_s']} -> {d['requests_per_s']}/s"))  # fmt: skip
        return "\n".join(lines)

    def service_detail(self, service: str) -> str:
        """Splits one service's trouble into what it caused itself and what it waited for."""
        self._check(service)
        b, d = self.inc.service_stats[service].values()
        memory = f"{service}: memory {b['rss_mb']} -> {d['rss_mb']} MB"
        if not (b["traced"] and d["traced"]):
            return self._fact(f"{service}: no traces, so own time and own errors are unknown") + (
                "\n" + self._fact(memory))  # fmt: skip
        facts = [
            f"{service}: own processing time (excluding calls) {b['own_ms']} -> {d['own_ms']} ms",
            f"{service}: requests failing with no failed downstream call "
            f"{b['own_error_rate']:.0%} -> {d['own_error_rate']:.0%}",
            memory,
        ]
        return "\n".join(map(self._fact, facts))

    def call_edges(self, service: str) -> str:
        """Every call into and out of a service, as the caller saw it and as the callee saw it."""
        self._check(service)
        lines = []
        for (a, z), w in self.inc.edge_stats.items():
            if service not in (a, z):
                continue
            b, d = w["before"], w["during"]
            seen = (f"{a} -> {z}: caller saw {b['failure_rate']:.0%} -> {d['failure_rate']:.0%} "
                    f"failures and {b['caller_ms']:.0f} -> {d['caller_ms']:.0f} ms. ")  # fmt: skip
            if any(w["traced"] for w in self.inc.service_stats[z].values()):
                seen += (f"During the incident {a} made {d['calls']} sampled calls, {z} received "
                         f"{d['callee_received']}, failed {d['callee_error_rate']:.0%} of them "
                         f"and took {b['callee_ms']:.0f} -> {d['callee_ms']:.0f} ms")  # fmt: skip
            else:
                seen += f"{z} sends no traces, so its side is unknown"
            lines.append(self._fact(seen))
        if not any(w["traced"] for w in self.inc.service_stats[service].values()):
            lines.append(self._fact(f"{service} sends no traces, so its outgoing calls are "
                                    "not listed. Its error logs name failing calls"))  # fmt: skip
        return "\n".join(lines)

    def error_logs(self, service: str = "") -> str:
        """Error log lines during the incident, grouped and counted. Empty service means all."""
        if service:
            self._check(service)
        groups = [(n, s, m) for (s, level, m), n in self.inc.log_groups("during").items()
                  if level == "ERROR" and service in ("", s)]  # fmt: skip
        lines = [self._fact(f"{s} logged {n}x: {m}") for n, s, m in sorted(groups, reverse=True)]
        return "\n".join(lines[:25]) or "no error logs"

    def deploys(self) -> str:
        """Recent deploys. Most deploys are harmless, so treat one as a hint and not as proof."""
        alert = self.inc.meta["alert_at"]
        lines = [self._fact(f"{d['service']} was deployed {alert - d['t']:.1f}s before the alert")
                 for d in self.inc.meta["deploys"]]  # fmt: skip
        return "\n".join(lines) or "no deploys"

    def call(self, name: str, args: dict) -> str:
        self.calls += 1
        if name not in TOOL_NAMES:
            return f"error: unknown tool '{name}'"
        try:
            return getattr(self, name)(**args)
        except (ValueError, TypeError) as e:
            return f"error: {e}"


TOOL_NAMES = ("overview", "service_detail", "call_edges", "error_logs", "deploys")


def _schema(name: str) -> dict:
    takes_service = name in ("service_detail", "call_edges", "error_logs")
    return {"type": "function", "function": {
        "name": name,
        "description": getattr(Toolbox, name).__doc__,
        "parameters": {
            "type": "object",
            "properties": {"service": {"type": "string"}} if takes_service else {},
            "required": ["service"] if name in ("service_detail", "call_edges") else [],
        },
    }}  # fmt: skip


SCHEMAS = [_schema(n) for n in TOOL_NAMES]
