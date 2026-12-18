"""One microservice. The same program runs every service; topology.py decides who calls whom.

Each service is its own OS process. It writes logs, spans and per-second metrics to a JSONL file,
the way a real service would ship them to Loki, Jaeger and Prometheus. Faults are switched on
through /_fault, and the service never writes to its telemetry that a fault was injected.
"""

import asyncio
import json
import random
import time
import uuid
from pathlib import Path

import psutil
from aiohttp import ClientSession, ClientTimeout, TCPConnector, web

from .topology import DEPS, ROUTE_WEIGHTS, WORK_MS

TRACE_SAMPLE = 0.4
DEFAULT_TIMEOUT_S = 0.6


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    return s[min(len(s) - 1, int(q * len(s)))]


class Service:
    def __init__(self, name: str, ports: dict[str, int], out: Path, seed: int):
        self.name, self.ports = name, ports
        self.rng = random.Random(f"{seed}-{name}")
        self.file = (out / f"{name}.jsonl").open("a", buffering=1)
        self.fault: dict = {}
        self.leak: list[bytearray] = []
        self.durations: list[float] = []
        self.requests = self.errors = 0
        self.http: ClientSession | None = None

    def emit(self, kind: str, **fields) -> None:
        self.file.write(json.dumps({"kind": kind, "service": self.name, **fields}) + "\n")

    def log(self, level: str, msg: str, trace: str) -> None:
        self.emit("log", t=round(time.time(), 4), level=level, msg=msg, trace=trace)

    async def own_work(self) -> None:
        """The service's own processing, including whatever the current fault does to it."""
        ms = WORK_MS[self.name] * self.rng.lognormvariate(0, 0.35)
        await asyncio.sleep(ms / 1000)
        f = self.fault
        kind = f.get("kind")
        if kind == "latency" and self.rng.random() < f["share"]:
            await asyncio.sleep(f["ms"] / 1000 * self.rng.uniform(0.7, 1.3))
        elif kind == "blocked_loop":
            time.sleep(f["ms"] / 1000)  # really blocks: every concurrent request waits
        elif kind == "memory_leak":
            self.leak.append(bytearray(int(f["mb"] * 1_048_576)))
            # allocation pressure slows requests down as the heap grows
            await asyncio.sleep(min(0.4, len(self.leak) * f["mb"] * f["ms_per_mb"] / 1000))

    async def call(self, dep: str, trace: str, parent: str, sampled: bool) -> bool:
        f = self.fault
        port, timeout = self.ports[dep], DEFAULT_TIMEOUT_S
        if f.get("dep") == dep:
            if f["kind"] == "bad_endpoint":
                port = 1  # nothing listens here
            elif f["kind"] == "tight_timeout":
                timeout = f["ms"] / 1000
        start, problem = time.time(), None
        headers = {"x-trace": trace, "x-parent": parent, "x-sampled": str(int(sampled))}
        try:
            url = f"http://127.0.0.1:{port}/work"
            async with self.http.get(url, headers=headers, timeout=ClientTimeout(timeout)) as r:
                if r.status >= 500:
                    problem = f"HTTP {r.status}"
        except TimeoutError:
            problem = "timed out"
        except OSError:
            problem = "connection failed"
        except Exception as e:  # aiohttp wraps some disconnects in its own types
            problem = f"connection failed ({type(e).__name__})"
        if sampled:
            self.emit("span", side="client", trace=trace, parent=parent, peer=dep,
                      t=round(start, 4), ms=round((time.time() - start) * 1000, 2),
                      ok=problem is None)  # fmt: skip
        if problem:
            self.log("ERROR", f"call to {dep} failed: {problem}", trace)
        return problem is None

    async def work(self, req: web.Request) -> web.Response:
        start = time.time()
        trace = req.headers.get("x-trace") or uuid.uuid4().hex[:12]
        if "x-sampled" in req.headers:
            sampled = req.headers["x-sampled"] == "1"
        else:
            sampled = self.rng.random() < TRACE_SAMPLE
        span, ok = uuid.uuid4().hex[:8], True
        try:
            await self.own_work()
            if self.fault.get("kind") == "errors" and self.rng.random() < self.fault["share"]:
                self.log("ERROR", "unhandled exception in request handler", trace)
                ok = False
            deps = DEPS[self.name]
            if self.name == "gateway":
                deps = self.rng.choices(deps, [ROUTE_WEIGHTS[d] for d in deps])
            for dep in deps if ok else []:
                if not await self.call(dep, trace, span, sampled):
                    ok = False
                    break
        finally:  # also runs when the caller gives up and disconnects
            ms = (time.time() - start) * 1000
            self.requests += 1
            self.errors += not ok
            self.durations.append(ms)
            if sampled:
                self.emit("span", side="server", trace=trace, span=span,
                          parent=req.headers.get("x-parent"),
                          t=round(start, 4), ms=round(ms, 2), ok=ok)  # fmt: skip
        if self.rng.random() < 0.02:
            self.log("INFO", "request handled", trace)
        return web.Response(status=200 if ok else 500)

    async def set_fault(self, req: web.Request) -> web.Response:
        self.fault = await req.json()
        return web.Response()

    async def report_metrics(self) -> None:
        proc = psutil.Process()
        while True:
            await asyncio.sleep(1)
            d, self.durations = self.durations, []
            n, self.requests = self.requests, 0
            e, self.errors = self.errors, 0
            self.emit("metric", t=round(time.time(), 3), requests=n, errors=e,
                      p50_ms=round(percentile(d, 0.5), 1), p95_ms=round(percentile(d, 0.95), 1),
                      rss_mb=round(proc.memory_info().rss / 1_048_576, 1))  # fmt: skip

    async def lifespan(self, _app: web.Application):
        self.http = ClientSession(connector=TCPConnector(limit=0))
        task = asyncio.create_task(self.report_metrics())
        yield
        task.cancel()
        await self.http.close()


def run(name: str, ports: dict[str, int], out: str, seed: int) -> None:
    svc = Service(name, ports, Path(out), seed)
    app = web.Application()
    app.router.add_get("/work", svc.work)
    app.router.add_post("/_fault", svc.set_fault)
    app.router.add_get("/_ready", lambda _r: _ready())
    app.cleanup_ctx.append(svc.lifespan)
    web.run_app(app, host="127.0.0.1", port=ports[name], print=None, access_log=None)


async def _ready() -> web.Response:
    return web.Response()
