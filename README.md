# Faultline

Finds which service started an outage when a whole chain of services looks broken.

When one microservice fails, everything that depends on it starts failing too, and the loudest alert usually comes from a victim. Faultline works out where the trouble began. It is scored on outages with a known cause, because it creates those outages itself.

**Demo:** open `docs/index.html` and try to find the broken service yourself.

## How it works

1. **A system to break.** A test shop of 14 HTTP services, each in its own process, under constant traffic. Every service writes logs, traces and metrics.
2. **Faults injected on purpose.** Crashes, slow responses, errors, blocked event loops, memory leaks, wrong endpoints and timeouts set too low. Harmless deploys and a slightly slow bystander are added as distractions. The true cause is saved outside the incident folder, so no method can read it.
3. **Diagnosis, two ways.** Simple algorithms come first. Then an LLM agent investigates with read-only tools. It has to cite the facts behind its answer, and citations that no tool returned are dropped and counted.

## Results

94 held-out incidents. Methods were tuned on a separate set of 65. Share of incidents where the method's first answer was the true cause:

| Method | Full tracing | Patchy tracing |
|---|---|---|
| Blame the newest deploy | 53% | 53% |
| Blame the loudest service | 64% | 64% |
| **Blame graph** | **99%** (94 to 100) | **68%** (58 to 77) |
| LLM agent | not measured yet | not measured yet |

Brackets are 95% intervals. Full tables, including results by fault type, are in [`results/`](results).

**Patchy tracing** removes all traces from 8 of the 14 services and keeps 15% of the rest, which is closer to what many teams really have. The level was chosen on the development set so that the problem was neither solved nor hopeless.

What this shows:

- With complete tracing, a short algorithm solves this problem. An LLM would add cost and no accuracy.
- With patchy tracing, the blame graph's first answer is right 68% of the time, but the true cause is in its top three 98% of the time. Choosing between those three is the job left for the LLM agent.

## Run it

Needs Python 3.11 or newer. No Docker or Kubernetes.

```
pip install -e ".[dev]"
pytest
faultline evaluate                 # score the algorithms, full tracing
faultline evaluate --patchy        # the harder version
faultline diagnose data/test/incidents/s2-000
faultline generate --count 7       # break the services and record new incidents
faultline demo                     # rebuild docs/index.html
```

### LLM agent

Works with any provider that supports the OpenAI chat format and tool calling. Set three variables, shown here for Groq:

```
export LLM_BASE_URL=https://api.groq.com/openai/v1
export LLM_API_KEY=your-key
export LLM_MODEL=a-model-that-supports-tool-calling
```

In Windows PowerShell, use `$env:LLM_API_KEY="your-key"` and so on.

```
faultline diagnose data/test/incidents/s2-000 --patchy --agent
faultline evaluate data/dev --patchy --agent --limit 10     # try prompts on dev only
faultline evaluate data/test --patchy --agent               # once, when finished
```

The agent report also covers confident wrong answers, invented citations, time and tokens per investigation.

## Design decisions

- **Own time, not total time.** A service waiting on a slow dependency is slow too. Subtracting time spent in calls separates causes from victims.
- **Compare both ends of each call.** If the caller sees failures but the callee handled its requests normally, the fault is in the caller, such as a wrong address or a timeout that is too short.
- **Tools summarise, the model decides.** The agent never sees raw logs. Tools return counted, before-and-after facts, which keeps prompts small.
- **Read-only.** The agent suggests an action and cannot take one.

## Limits

- The shop is synthetic and small. Real systems have retries, queues, caches and hundreds of services.
- Each incident has one cause and lasts seconds. Real outages can have several and build up over hours.
- The injected faults and the blame graph come from the same project, so expect lower accuracy on faults it was not designed around.
- 11 of 105 injected test faults were too mild to trip the alert and are not included.

## Layout

| File | What it does |
|---|---|
| `faultline/service.py` | One microservice, with its faults and telemetry |
| `faultline/chaos.py` | Starts the services, injects a fault, records the incident |
| `faultline/incident.py` | Turns telemetry into before-and-after evidence |
| `faultline/baselines.py` | The three algorithms |
| `faultline/tools.py`, `agent.py` | The LLM agent and its tools |
| `faultline/evaluate.py` | Scoring |
