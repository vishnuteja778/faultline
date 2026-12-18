"""Run the shop, break one service on purpose, and save what the telemetry saw.

The true cause goes to labels/<id>.json, outside the incident folder, so nothing that diagnoses
an incident can read the answer by accident.
"""

import argparse
import asyncio
import gzip
import json
import multiprocessing as mp
import random
import shutil
import subprocess
import sys
import time
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout

from . import service
from .service import percentile
from .topology import DEPS, SERVICES, WORK_MS

HEALTHY_S, FAULT_S, WARMUP_S, RPS = 8, 9, 2, 24
KINDS = ["latency", "errors", "crash", "blocked_loop", "memory_leak", "bad_endpoint",
         "tight_timeout"]  # fmt: skip


def plan(incident: int, seed: int) -> dict:
    """Choose a fault. Deterministic for a given seed, so a dataset can be planned again."""
    rng = random.Random(f"{seed}-{incident}")
    kind = KINDS[incident % len(KINDS)]
    needs_dep = kind in ("bad_endpoint", "tight_timeout")
    target = rng.choice([s for s in SERVICES if s != "gateway" and (DEPS[s] or not needs_dep)])
    fault = {"kind": kind}
    if kind == "latency":
        fault |= {"ms": rng.randint(80, 320), "share": round(rng.uniform(0.4, 1), 2)}
    elif kind == "errors":
        fault |= {"share": round(rng.uniform(0.15, 0.7), 2)}
    elif kind == "blocked_loop":
        fault |= {"ms": rng.randint(20, 45)}
    elif kind == "memory_leak":
        fault |= {"mb": rng.choice([0.5, 1.0]), "ms_per_mb": round(rng.uniform(1.5, 4), 1)}
    elif needs_dep:
        dep = rng.choice(DEPS[target])
        fault |= {"dep": dep}
        if kind == "tight_timeout":
            fault |= {"ms": max(3, round(WORK_MS[dep] * rng.uniform(0.7, 1.1)))}

    others = [s for s in SERVICES if s != target]
    # Real incidents come with distractions: unrelated deploys, and a service that is a bit slow
    decoy = {}
    if rng.random() < 0.4:
        decoy = {"service": rng.choice(others), "ms": rng.randint(8, 25)}
    # Negative means deployed after the fault began, so the newest deploy is not always guilty
    deploys = [{"service": s, "before_fault_s": round(rng.uniform(-1.5, 6), 1)}
               for s in rng.sample(others, rng.choice([0, 1, 1, 2]))]  # fmt: skip
    if needs_dep or rng.random() < 0.4:  # config faults always arrive with a deploy
        deploys.append({"service": target, "before_fault_s": 0.1})
    return {"target": target, "fault": fault, "decoy": decoy, "deploys": deploys}


async def _load(http: ClientSession, url: str, stop: float, rng: random.Random) -> None:
    async def hit():
        try:
            async with http.get(url, timeout=ClientTimeout(3)) as r:
                await r.read()
        except (ClientError, TimeoutError, OSError):
            pass

    tasks = set()
    while time.time() < stop:
        t = asyncio.create_task(hit())
        tasks.add(t)
        t.add_done_callback(tasks.discard)
        await asyncio.sleep(rng.expovariate(RPS))
    await asyncio.gather(*tasks)


async def _experiment(p: dict, ports: dict[str, int], procs: dict, seed: int) -> tuple:
    async with ClientSession() as http:
        for s in SERVICES:
            for _ in range(200):
                try:
                    async with http.get(f"http://127.0.0.1:{ports[s]}/_ready"):
                        break
                except (ClientError, OSError):
                    await asyncio.sleep(0.1)
            else:
                raise RuntimeError(f"{s} did not start on port {ports[s]}")
        start = time.time() + WARMUP_S
        inject_at, stop = start + HEALTHY_S, start + HEALTHY_S + FAULT_S
        url = f"http://127.0.0.1:{ports['gateway']}/work"
        load = asyncio.create_task(_load(http, url, stop, random.Random(seed)))
        await asyncio.sleep(inject_at - time.time())

        async def set_fault(svc: str, body: dict) -> None:
            async with http.post(f"http://127.0.0.1:{ports[svc]}/_fault", json=body):
                pass

        if p["decoy"]:
            await set_fault(p["decoy"]["service"],
                            {"kind": "latency", "ms": p["decoy"]["ms"], "share": 1})  # fmt: skip
        if p["fault"]["kind"] == "crash":
            procs[p["target"]].kill()
        else:
            await set_fault(p["target"], p["fault"])
        await load
        return start, inject_at, stop


def find_alert(metrics: list[dict]) -> float | None:
    """The page that wakes someone up: gateway errors or p95 out of bounds for two seconds."""
    gw = sorted((m for m in metrics if m["service"] == "gateway"), key=lambda m: m["t"])
    healthy = [m["p95_ms"] for m in gw if m["t"] < HEALTHY_S]
    limit = 1.5 * percentile(healthy, 0.5)
    streak = 0
    for m in gw:
        bad = m["requests"] and (m["errors"] / m["requests"] > 0.05 or m["p95_ms"] > limit)
        streak = streak + 1 if bad and m["t"] >= HEALTHY_S else 0
        if streak == 2:
            return m["t"]
    return None


def run_incident(incident: int, seed: int, out: Path, base_port: int) -> bool:
    """Returns False when the fault never tripped the alert; such incidents are not saved."""
    p = plan(incident, seed)
    name = f"s{seed}-{incident:03d}"
    raw = out / ".run" / name
    shutil.rmtree(raw, ignore_errors=True)
    raw.mkdir(parents=True)
    ports = {s: base_port + i for i, s in enumerate(SERVICES)}
    ctx = mp.get_context("fork" if "fork" in mp.get_all_start_methods() else "spawn")
    procs = {s: ctx.Process(target=service.run, args=(s, ports, str(raw), seed * 1000 + incident),
                            daemon=True) for s in SERVICES}  # fmt: skip
    for proc in procs.values():
        proc.start()
    try:
        start, inject_at, stop = asyncio.run(_experiment(p, ports, procs, incident))
    finally:
        for proc in procs.values():
            proc.kill()
            proc.join()

    rows: dict[str, list] = {"metric": [], "log": [], "span": []}
    for f in raw.glob("*.jsonl"):
        for line in f.read_text().splitlines():
            try:
                r = json.loads(line)
            except json.JSONDecodeError:  # a killed process can leave half a line
                continue
            r["t"] = round(r["t"] - start, 3)
            if 0 <= r["t"] <= stop - start:
                rows[r.pop("kind")].append(r)
    shutil.rmtree(raw)
    alert = find_alert(rows["metric"])
    if alert is None:
        return False

    deploys = sorted(({"t": round(HEALTHY_S - d["before_fault_s"], 1), "service": d["service"]}
                      for d in p["deploys"] if HEALTHY_S - d["before_fault_s"] < alert),
                     key=lambda d: d["t"])  # fmt: skip
    folder = out / "incidents" / name
    folder.mkdir(parents=True, exist_ok=True)
    meta = {"id": name, "healthy_until": HEALTHY_S - 1, "alert_at": alert,
            "ends_at": round(stop - start, 1), "deploys": deploys}  # fmt: skip
    (folder / "meta.json").write_text(json.dumps(meta, indent=1))
    for kind, data in rows.items():
        data.sort(key=lambda r: r["t"])
        text = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in data)
        (folder / f"{kind}s.jsonl.gz").write_bytes(gzip.compress(text.encode(), mtime=0))
    (out / "labels").mkdir(exist_ok=True)
    label = {"root_cause": p["target"], "fault": p["fault"], "decoy": p["decoy"],
             "injected_at": round(inject_at - start, 2)}  # fmt: skip
    (out / "labels" / f"{name}.json").write_text(json.dumps(label, indent=1))
    return True


def generate(count: int, seed: int, out: Path, workers: int) -> None:
    cmd = [sys.executable, "-m", "faultline.chaos", "--count", str(count), "--seed", str(seed),
           "--out", str(out), "--workers", str(workers)]  # fmt: skip
    jobs = [subprocess.Popen([*cmd, "--worker", str(w)]) for w in range(workers)]
    if any([j.wait() for j in jobs]):
        raise SystemExit("a worker failed")
    shutil.rmtree(out / ".run", ignore_errors=True)
    saved = len(list((out / "incidents").glob(f"s{seed}-*")))
    print(f"{saved} of {count} injected faults tripped the alert and were saved to {out}")


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    for flag in ("count", "seed", "workers", "worker"):
        a.add_argument(f"--{flag}", type=int, required=True)
    a.add_argument("--out", type=Path, required=True)
    o = a.parse_args()
    for i in range(o.worker, o.count, o.workers):
        saved = run_incident(i, o.seed, o.out, 21000 + o.worker * 100)
        print(f"[{o.worker}] incident {i}: {'saved' if saved else 'no alert'}", flush=True)
