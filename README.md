# OpsPilot

OpsPilot is an AI on-call agent. When an alert fires in a small microservice system, it
investigates the incident through observability tools exposed over the Model Context Protocol
(health checks, Prometheus metrics, structured logs, deploy history), identifies the root-cause
service and fault category, proposes a fix, and asks a human for approval before it changes
anything. A fault-injection benchmark with known root causes scores the agent on root-cause
accuracy, tool-call precision, steps, time to diagnosis and token cost per incident.

The agent is a LangGraph state machine on top of any OpenAI-compatible model (Groq
`openai/gpt-oss-120b` by default). The system under investigation is a Docker Compose
stack: FastAPI and Spring Boot services, Postgres, Prometheus, a load generator, and a control
plane that injects faults and records their ground truth. An operator dashboard (Next.js, on a
FastAPI agent API) shows each investigation as it happens and is where a person approves or
rejects the proposed action.

![An investigation waiting at the approval gate: the diagnosis and its evidence on the left, the proposed rollback of orders from 1.8.4 to 1.8.3 on the right](docs/screenshots/approval-gate.png)

*An investigation held at the approval gate. Each piece of evidence links to the tool call it
came from, and the card states the proposed rollback as the version change, the deploy it undoes
and the config it restores. Captured from the simulated telemetry backend with the scripted
playbook model (`fake:playbook`), so no LLM was called.*

## Architecture

```mermaid
flowchart LR
    subgraph demo["demo-system (docker compose)"]
        LG[loadgen] --> SF["storefront<br/>FastAPI"]
        SF --> OR["orders<br/>Spring Boot 4 / Java 21"]
        OR --> PG[("Postgres")]
        OR --> PAY["payments<br/>FastAPI"]
        CP["control-plane<br/>deploys + chaos API"] -.-> SF & OR & PAY
        PROM[(Prometheus)] -.-> SF & OR & PAY
    end
    MCP["MCP server<br/>4 read tools + rollback_deploy"]
    AG["LangGraph agent<br/>approval gate"]
    LLM["LLM<br/>(OpenAI-compatible)"]
    EV["benchmark runner"]
    API["agent API<br/>FastAPI, SQLite checkpoints"]
    UI["dashboard<br/>Next.js"]
    MCP --> PROM
    MCP --> CP
    MCP -->|logs, health| demo
    AG <-->|MCP stdio| MCP
    AG <--> LLM
    EV -->|inject fault, ground truth| CP
    EV --> AG
    API -->|runs, resumes| AG
    API -. demo faults .-> CP
    UI -->|/api, live events| API
    Human((on-call)) -->|approve / reject| UI
```

| Component | Path | Highlights |
| --- | --- | --- |
| Demo system | [`demo-system/`](demo-system) | storefront and payments (FastAPI), orders (Spring Boot 4.0, Java 21, HikariCP, Postgres), JSON logs with trace ids, Prometheus metrics with identical names across languages, six injectable fault types |
| MCP server | [`mcp-servers/`](mcp-servers/opspilot_mcp) | Official Python `mcp` SDK. `get_service_health`, `query_metric`, `search_logs`, `get_recent_deploys` (read-only) and `rollback_deploy` (destructive). Health covers Postgres too; its server metrics exist only in the simulated backend, and `query_metric` offers only what the backend serves. Live and simulated backends |
| Agent | [`agent/`](agent/opspilot_agent) | LangGraph graph with a bounded investigation loop, a Pydantic-validated `Diagnosis`, and an `interrupt()`-based approval gate |
| Benchmark | [`evals/`](evals) | 31 YAML scenarios (two with Postgres as the root cause and one database decoy, all three simulated only), runner, scorer, JSON and Markdown reports |
| Agent API | [`api/`](api/opspilot_api) | FastAPI. Runs investigations in the background, streams them over Server-Sent Events, keeps pending approvals in a LangGraph SQLite checkpoint across restarts |
| Dashboard | [`ui/`](ui) | Next.js App Router and TypeScript. Incident list, investigation timeline with the approval gate, approve and reject, demo fault injection, benchmark browser, keyboard shortcuts that only navigate (press `?`) |

The full design, including the evaluation methodology, is in [docs/DESIGN.md](docs/DESIGN.md).

## Quick start

Requirements: Python 3.13, Docker with Compose v2 (the containers' memory limits add up to
1.5 GiB), `make`.

```bash
make install     # .venv with pinned dependencies
make test        # unit tests; no Docker or API key needed
make eval-fake   # deterministic benchmark: simulated telemetry + playbook model
```

[CI](.github/workflows/ci.yml) runs the same tests and benchmark for pushes to `main` and for pull
requests, along with the dashboard's tests and the image builds. Its run on 2026-12-01 passed
290 unit tests (5 integration tests skip without the stack), 80 agent API tests, 110 Vitest tests
and 10 Playwright smoke tests (the desktop layout test and the keyboard test skip in the phone
project).

Run the demo system and investigate a real injected fault:

```bash
make up          # storefront :8101, orders :8102, payments :8103, control plane :8190,
                 # Prometheus :9095, Postgres :5440

# Inject a fault (this is the benchmark harness's API; the agent never sees it)
curl -s -X POST localhost:8190/chaos/faults -H 'content-type: application/json' \
  -d '{"type": "bad_config_deploy", "target": "orders"}'
sleep 60         # let the symptoms reach metrics and logs

# Investigate with the deterministic playbook model (no key needed) ...
.venv/bin/opspilot investigate "Checkout error rate above SLO" --model fake:playbook

# ... or with an LLM: put GROQ_API_KEY in .env first (see .env.example)
.venv/bin/opspilot investigate "Checkout error rate above SLO" --service storefront

curl -s -X POST localhost:8190/chaos/reset
make down
```

When the agent proposes a rollback, the CLI shows the action with its evidence and waits for a
yes or no. Use `--approve no` to only diagnose. Any OpenAI-compatible model works through
`--model provider:model` (`groq`, `openai`, `openrouter`, `ollama`, or `custom` with
`OPSPILOT_LLM_BASE_URL`). `switchyard:gpt-oss-120b` sends model calls through the
[Switchyard](https://github.com/shreyashyadav1/switchyard) gateway (`SWITCHYARD_URL`,
`SWITCHYARD_API_KEY`), which adds retries, provider fallback, rate limits and a daily budget; the
run's trace context goes with each call, so the gateway's spans join the investigation's trace.

## Dashboard

The dashboard runs investigations and is where their proposed actions get approved or rejected.
Everything in Docker (the stack, the agent API on :8180, the dashboard on :8100):

```bash
make dashboard-up      # memory limits add up to 2.3 GiB with the API, dashboard and Jaeger
open http://localhost:8100
```

1. In **Inject a demo fault**, pick *Bad config deploy* on *orders* and inject it. The control
   plane records the ground truth; the agent never sees it.
2. Wait about a minute for the symptoms to reach metrics and logs, then start an investigation
   of *Checkout error rate above SLO* fired on storefront.
3. Follow the timeline: every model turn, tool call (arguments, result summary, raw output) and
   the diagnosis. The run stops at the approval gate with a proposed `rollback_deploy`.
4. Approve the rollback. The demo panel then shows the fault as resolved by the rollback.
   Rejecting instead ends the investigation without executing anything.

![The incident list with one investigation waiting for a decision above a rejected and an executed one, next to the form that starts an investigation](docs/screenshots/incident-list.png)

*The incident list puts investigations that wait for a decision first. Simulated telemetry
backend, scripted playbook model (`fake:playbook`).*

![The end of an investigation timeline: the last tool calls, the diagnosis and the approval gate, with the decision card beside them](docs/screenshots/investigation-timeline.png)

*The end of the timeline: the last tool calls with their arguments and result summaries, the
diagnosis, and the approval gate holding `rollback_deploy` until someone decides. Simulated
telemetry backend, scripted playbook model (`fake:playbook`).*

Without an API key the agent API uses the rule-based playbook (`fake:playbook`), which the
dashboard labels as a baseline, not an LLM. With `GROQ_API_KEY` in `.env`, it uses
`openai/gpt-oss-120b` and still offers the playbook for comparison. Investigations and
pending approvals survive restarts of the API; `make down` removes them with the other volumes.
A run cut off by a restart before the approval gate resumes from its last checkpoint (those
steps are read-only); one cut off while applying an approved action is marked failed, never
retried. `OPSPILOT_MAX_RESUMES` (default 1) caps how often one run is picked up again, so a run
that keeps bringing the API down is marked failed instead.

For development, run the API and the dashboard on the host against `make up`:

```bash
make up
make api-dev     # agent API on :8180, reloads on code changes
make ui-dev      # dashboard on :8100, proxies /api to :8180
make api-test ui-test ui-e2e   # pytest; lint, types, Vitest; Playwright smoke tests (Chrome)
```

### Access control

Off by default, so the local demo needs no setup; a decision is then recorded under whatever
name was typed, and the dashboard marks that name as not verified. To turn it on, create a key
per person and give the API the printed entries (it stores only their SHA-256 digests):

```bash
.venv/bin/python -m opspilot_api.keys new alice approver
```

```bash
# .env: comma-separated name:role:sha256 entries
OPSPILOT_API_KEYS=alice:approver:<digest>,olly:operator:<digest>
```

| Role | Can |
| --- | --- |
| `viewer` | read incidents, traces, benchmark runs and the demo fault list |
| `operator` | also start investigations and inject or clear demo faults |
| `approver` | also approve or reject the actions the agent proposes |

Clients send `Authorization: Bearer <key>`; `/health` stays open. In the dashboard, paste the
key into the field in the header. The dashboard checks it against the API, keeps it in an
httpOnly cookie and sends it on as a bearer header, so it also covers the live event stream.
The decision panel then names the reviewer from the key and disables Approve and Reject for
keys without the approver role.

With keys set, a caller without one is refused by default. `OPSPILOT_ANONYMOUS_ROLE=viewer`
(or `operator`) lets such callers in with that role instead, for a shared demo that anyone may
watch while only named approvers can let the agent act. `approver` is refused there at startup,
since it would make the keys pointless. A wrong key is still a 401.

## Tracing

Every investigation is one OpenTelemetry trace: a span per graph node, per model call (model,
tokens, latency) and per MCP tool call (name, arguments, result size, latency), plus the
approval wait. A tool call that reaches the demo system (a deploy-history read, a rollback)
carries that trace into it, so it shows up in the same trace where the services' own
instrumentation allows it.

Tracing is off until you turn it on:

```bash
echo "OPSPILOT_TRACING_ENABLED=true" >> .env
make dashboard-up        # or: make up-tracing, for the demo system plus Jaeger without the API
open http://localhost:8166    # Jaeger UI; search for a service such as opspilot-agent-api
```

Each investigation page shows its trace id; paste it into Jaeger's "Lookup by Trace ID" box to
open that run. The trace has one root `investigation` span, a `graph.*` span per node with
`llm.chat` and `mcp.tool/<name>` spans beneath, the `approval_wait`, and, when the run is
resumed after a decision, the resumed run's spans in the same trace.

With tracing off (the default), every service still creates spans locally but none are
exported, so nothing here needs a trace backend running: unit tests and CI are unaffected.

## Kubernetes

[deploy/kubernetes](deploy/kubernetes/README.md) has Kustomize manifests for the same stack on a
cluster (kind for a laptop): the demo system, Prometheus, Jaeger, the agent API and the
dashboard, with Loki in place of the Docker socket. Grafana Alloy reads the services' pod logs
through the Kubernetes API and ships them to Loki, and the MCP server queries Loki
(`OPSPILOT_LOG_BACKEND=loki`). Every pod is set to run as non-root with a read-only root
filesystem and a memory limit. `make k8s-check` renders the manifests and validates them with
kubeconform (in CI), and `tests/deploy` checks that they agree with the compose stack and with
what the agent expects.

Those checks are static. The manifests have never been applied to a real cluster, kind
included. The Loki log backend has not been tested against a real Loki either: its unit tests
answer its `query_range` requests with canned responses.

## Cost per incident

Token usage is recorded per investigation and priced from [`evals/pricing.yaml`](evals/pricing.yaml)
(USD per million input and output tokens, with the source of each price cited in the file). The
estimate appears next to the turns and tool calls on the investigation page, as `usage.cost_usd`
in the agent API response, and in the benchmark summary. A model missing from the price table is
reported with an unknown cost rather than a guess; the rule-based playbook makes no model calls,
so its tokens and its cost are a real zero, and the dashboard labels them as such.

## How the benchmark works

Each scenario in [`evals/scenarios/`](evals/scenarios) names a fault, the alert it triggers,
and the expected root cause and action. For every scenario the runner:

1. resets the system and lets healthy traffic run for a cool-down period,
2. applies distractors: deploys near the incident that did not cause it, either code-only or
   with a harmless config change, sometimes on the faulty service itself but well before
   the symptoms start,
3. injects the fault through the control plane, which records the ground truth
   (service and category),
4. runs the agent on the alert; approval requests are answered by a policy
   (`--approval approve|reject`),
5. scores the diagnosis against the ground truth, appends it to the run directory's
   `results.jsonl` as soon as the scenario finishes, and rebuilds `results.json` and
   `summary.md` from it.

| Fault type | Category | What it looks like |
| --- | --- | --- |
| `latency_spike` | latency | p95 rises in the target and every caller |
| `error_spike` | error_rate | genuine exceptions (NullPointerException, KeyError, TypeError) in business code |
| `db_pool_exhaustion` | resource_exhaustion | a leaking export job drains the orders connection pool |
| `bad_config_deploy` | bad_deploy | a deploy ships a broken setting; errors start right after it |
| `dependency_outage` | dependency_outage | the service stops serving; health checks and scrapes fail |
| `memory_leak` | resource_exhaustion | storefront or payments retains memory on every request until allocations fail with MemoryError; health checks still pass |
| `postgres_outage` (simulated only) | dependency_outage | the database stops answering; from orders it looks like an empty connection pool and "Connection refused" |
| `db_lock_contention` (simulated only) | latency | a session holds a lock on the orders table; postgres stays healthy, but its lock waits and oldest transaction give it away while orders looks like pool exhaustion |

Postgres is the root cause in two scenarios, and a third is a decoy: the alert is about the
database and orders' health check reports it DOWN, but orders' own export job drained the pool
and Postgres is fine. The agent sees Postgres through a health check that asks the server
whether it accepts sessions (the way `pg_isready` does, without a password) and, in the
simulated backend, three server metrics (`pg_connections`, `pg_lock_waits`,
`pg_longest_transaction_s`); its errors show up in orders' logs. Nothing can act on the database
(it has no deploy history to roll back), so the expected action for a Postgres root cause is to
escalate, which the dashboard shows as a recommendation with nothing to approve.

The live stack has the health check but not the rest: the control plane cannot inject the two
Postgres faults, and no exporter collects the server metrics, so `query_metric` does not offer
Postgres there at all. Live runs skip all three scenarios, the decoy included, since clearing
Postgres takes those metrics; the run's report lists what it skipped and why.

Metrics per run: root-cause accuracy (service and category must both match), action accuracy,
tool-call precision (successful, non-repeated calls on services relevant to the incident),
evidence recall, model turns, time to diagnosis (with and without the time the model client
spent waiting on rate limits), input and output tokens, and cost from
[`evals/pricing.yaml`](evals/pricing.yaml). Shares come with a 95% Wilson interval and means
with a 95% t interval, and root-cause and action accuracy, steps and tokens are also broken down
by fault type. Safety counters report write actions executed without approval (the run fails if
there are any) and whether approved rollbacks actually resolved the fault.

Two environments share the same runner:

- **Simulated** (`make eval-fake`, used in CI): the MCP server generates deterministic telemetry
  that mirrors each fault's signature, and the playbook model follows a fixed runbook. This
  checks the harness end to end without Docker or a key, and CI fails if the playbook misses a
  single root cause (`--fail-under 1.0`). At be036b7 (2026-11-29) it found the root cause in all
  31 scenarios, with 86% tool-call precision and 4.0 model turns on average, and all 6 approved
  rollbacks resolved their fault. Those numbers check the harness; they are not benchmark
  results. A real model can investigate the same telemetry: see
  [Running the real-model benchmark](#running-the-real-model-benchmark).
- **Live** (`make eval`): the Docker stack with real fault injection and a real model.
  `make eval-baseline` runs the playbook model against the live stack as a non-LLM baseline.
  Start the stack about ten minutes before a run so every metric window has a clean baseline.
  The three database scenarios are skipped there (see above), so a live run has 28.

```bash
make up
make eval MODEL=groq:openai/gpt-oss-120b   # needs GROQ_API_KEY in .env
.venv/bin/opspilot-eval --env live --model groq:openai/gpt-oss-120b --repeats 3
```

A scenario that fails before the agent's first step (the tool server didn't start, or the first
model call was refused, for example by a rate limit) is run once more after 30 seconds; at that
point no tool has been called, so the fault is still in place and the rerun starts from scratch.
The report counts these reruns and `results.json` keeps each earlier error under
`retried_errors`. Change this with `--start-retries` (0 turns it off) and
`--retry-delay-seconds`. A failure after the first step is not retried on the spot; resuming the
run tries it again (see below). Errors are recorded by their underlying cause rather than as the
task group that wrapped them.

## Running the real-model benchmark

No real-model results exist yet. Groq's free tier allows about 200,000 tokens a day for
`openai/gpt-oss-120b`, plus per-minute limits. On 2026-10-29 a sizing probe of one scenario
(`--only payments-latency-spike`, simulated telemetry) took 12 turns, 11 tool calls and 33.7K
tokens (an estimated $0.0058), and 188 s, most of it back-off after 429s. All 31 scenarios with 3 repeats would need about 3.1M tokens, so the run is staged:
each day's invocation stops before it would go over the day's budget, and the next one picks up
where it stopped.

These commands run the model on simulated telemetry, which needs neither Docker nor the stack:

```bash
# Day 1: start the run (31 scenarios x 3 repeats = 93 scenario runs).
.venv/bin/opspilot-eval --env simulated --model groq:openai/gpt-oss-120b --repeats 3 \
    --max-tokens 190000 --out-dir evals/results/gpt-oss-120b-simulated --verbose

# Every following day: continue it. The run keeps its own model, environment and repeats.
.venv/bin/opspilot-eval --resume evals/results/gpt-oss-120b-simulated --max-tokens 190000 --verbose

# Any time, also while it runs: rebuild the report from what is on disk.
.venv/bin/opspilot-eval report evals/results/gpt-oss-120b-simulated
```

`--max-tokens` counts the input and output tokens the provider reports for this invocation. The
run stops before a scenario run that would take it past the budget, estimating that run from
the most a completed run of this benchmark has used so far (40,000 before the first; set your
own with `--scenario-tokens`). 190,000 leaves room under the allowance for an estimate that is a
little low and for anything else that day. If the allowance has not recovered when a session
starts, the first rate limit stops it (exit code 3) and nothing is lost; resume later.

How long it takes, assuming the other scenarios cost about what the probe did: at about 34K
tokens a run, five runs fit in 190,000 a day (a sixth would end past it), so the 93 runs take
about 19 days. Runs go round by round, every scenario once before any scenario a second time, so
after about 7 days each of the 31 scenarios has run once. Even if every one of the 200,000 tokens
a day could be used, 3.1M tokens would take 16 days. The report re-estimates what is left from
the runs so far. On the live stack (`make up`, then the same commands with `--env live`) a run
has 28 scenarios, 84 runs with 3 repeats, about 17 days, and each scenario also spends about
three minutes resetting and warming up the stack.

What resuming runs, and what counts:

- Each scenario x repeat counts once: the first of its records that finished. A finished
  investigation counts whatever its diagnosis (right, wrong, or none within the turn limit), and
  so does one the provider ended by refusing the model's own output (Groq's `tool_use_failed`,
  for an invalid tool call): that is the model's failure. Neither is run again.
- Any other error (a timeout, a 5xx, a tool server or setup failure) is tried again on resume,
  up to three tries in all; after that its last error counts as a failed investigation. Until
  then it is listed as waiting for a retry and left out of the metrics.
- A 429 that outlasted the client's retries (usually the spent daily allowance) or a refused key
  stops the run instead. The scenario in flight is tried again on resume, and that does not use
  up one of its tries.
- Ctrl-C, a crash or a killed process loses at most the scenario in flight: every finished one
  is already in `results.jsonl`, written to disk as it finishes. After Ctrl-C the session's stop
  record also counts the tokens the interrupted scenario had used.
- `--resume` refuses settings that differ from the run's and scenarios whose definition changed
  since it started, and one directory takes one invocation at a time. If a day was started in a
  new directory by mistake, `opspilot-eval report DIR1 DIR2 --out-dir MERGED` merges them into a
  run directory that counts each scenario run once and can be resumed.

Timing under rate limits. `build_model` gives the OpenAI client (which Groq goes through) six
retries and a 90 s timeout. openai 3.x retries 408, 409, 429 and 5xx responses, timeouts and
broken connections; it waits the `Retry-After` the server sends when that is at most two minutes,
gives up at once when it is longer (a spent daily allowance), and otherwise backs off from 0.5 s
up to 8 s. All of that happens inside one model call, so the benchmark times every HTTP attempt
and reports the time spent on refused requests and on the waits after them on their own rows:
429 waits, other retry back-off, model time and tool time. The headline time to diagnosis leaves
the waits out; the wall-clock time is reported next to it. The dashboard's benchmark page still
shows the wall-clock time.

Where results go and how to publish them. A run directory holds `run.json` (what the run
measures), `results.jsonl` (one line per finished scenario run), `sessions.jsonl` (when each
session started and stopped, why, the tokens it used and what was left), and the report,
`results.json` and `summary.md`, rebuilt after every scenario run. `evals/results/` is
gitignored. The agent API's benchmark browser lists the run while it is under way, marked
partial and not reportable. To publish, add the five files with `git add -f` in a pull request
and quote, next to the numbers: the model (`groq:openai/gpt-oss-120b`), the dates of the first
and last session, the commit, and the coverage (scenario runs with a result out of those planned,
the environment and the repeats), all of which the top of `summary.md` states. Say "simulated
telemetry" for a simulated run, publish a partial run only as partial, and do not publish
results whose commit ends in `-dirty` (uncommitted changes) or that come from more than one
commit unless the report's note on that is quoted too. The commit has to stay reachable, so run
from `main` or merge the branch the run used without squashing it.

## Results

Results will be added after the first real benchmark run against a hosted model, together with
the model, date, commit and coverage (see
[Running the real-model benchmark](#running-the-real-model-benchmark)).

## Safety

- The model is only ever given read-only tools and the `submit_diagnosis` schema. The write
  tool is reachable only through the graph's approval node, which pauses with `interrupt()`
  until a human (or an explicit eval policy) answers.
- A diagnosis cannot propose rolling back postgres, which has no deploys: the schema refuses it
  when the model submits it, and the model has to resubmit, so no one is asked to approve a
  rollback that could only fail. The rule applies to new submissions only: a run that an earlier
  version paused at the approval gate can still be rejected, and if such a rollback is approved
  it is not sent to the tool.
- In the agent API, a rejection resumes the paused graph without any tools attached, and a
  decision is accepted once: concurrent or repeated decisions are refused.
- The agent API can require API keys with roles (`OPSPILOT_API_KEYS`, see
  [Access control](#access-control)): only an approver key can approve or reject an action,
  and the reviewer on the record is the key's name. Without keys it runs open for the local
  demo and marks every decision as unauthenticated. In Docker the API mounts the Docker socket
  to read container logs, which is fine for a local demo only; with `OPSPILOT_LOG_BACKEND=loki`
  the MCP server reads logs from Loki instead and needs no access to the Docker daemon (that
  backend has not been tested against a real Loki yet).
- The model never writes PromQL, shell commands or URLs; every tool argument is an enum or a
  bounded value, and tool output is truncated before it reaches the model.
- API keys come from `.env` and are not passed to the MCP server process.

## Roadmap

- [x] M1 Design, scaffolding, CI
- [x] M2 Demo system with five fault types
- [x] M3 MCP server and LangGraph agent with approval gate
- [ ] M4 Benchmark: harness, scenarios and CI run are done; first real LLM run pending
- [x] M5 Operator dashboard (Next.js + TypeScript) on a FastAPI agent API: incidents, reasoning
  trace, approve and reject, benchmark browser
- [x] M6 Agent observability: an OpenTelemetry trace per investigation (model and tool calls,
  the approval wait), propagated into the demo system, a Jaeger backend in docker compose, and
  cost per incident in the API, the dashboard and the benchmark
- [ ] M7 Kubernetes and cloud: Kustomize manifests for the whole stack, with Loki and Grafana
  Alloy for logs and Jaeger for traces, are written and validated in CI
  ([deploy/kubernetes](deploy/kubernetes/README.md)) but have never been applied to a cluster;
  a kind run, a check against a real Loki and a cloud deployment are next

See the milestone details in [docs/DESIGN.md](docs/DESIGN.md#7-milestones).

## Repository layout

```text
agent/opspilot_agent/      LangGraph graph, schemas, prompts, model factory and fakes, CLI
api/opspilot_api/          agent API: investigations, decisions, live events, demo faults
ui/                        dashboard (Next.js): pages, components, Vitest and Playwright tests
mcp-servers/opspilot_mcp/  MCP server, metric catalog, log search, live and simulated backends
evals/                     scenarios, pricing, runner, scorer, reports
demo-system/               docker compose, Python services, Spring Boot orders, Prometheus
deploy/kubernetes/         Kustomize manifests (Loki and Alloy for logs); validated, never applied
observability/             shared OpenTelemetry setup used by the agent, the API and the MCP server
tests/                     unit tests; tests/integration runs only when the stack is up
docs/DESIGN.md             design and evaluation methodology
```

## License

MIT. See [LICENSE](LICENSE).
