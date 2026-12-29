# Architecture review: Sales IVR / Firstpass Quotes

| | |
|---|---|
| Reviewed | 2026-12-23, commit `afd1e11`, branch `metrics-and-pulse-mcp` |
| Scope | Python package, web front end, tests, CI/CD, Kubernetes manifests, operating scripts |
| Not covered | The running cluster, Azure configuration, DNS/HTTPS proxy, quality of live model output |

Findings are marked **Reproduced** (triggered by running the code with a fake LLM), **By reading** (follows directly from the code), or **Inferred** (likely, but needs the real environment to confirm).

## Status after fixes (2026-12-29)

**Sections 1 to 10 describe commit `afd1e11`, before these changes.** Line links there may no longer match.

| Finding | Status | What changed or remains |
|---|---|---|
| F1 price, F2 compliance, F3 outage, F4 transfers | Fixed | Pricing and compliance are code. Failures expire. Dialling needs a click |
| F5 admin password | Fixed | Needs `PULSE_ADMIN_PASSWORD`; the panel is off without it |
| F6 sessions | Fixed in code | Redis store and manifest added; not yet run on the cluster |
| F7 timeouts | Fixed, except background jobs | A web quote fell from about 13 model calls to 2, so jobs were left out |
| F8 errors | Fixed | |
| F9 abuse limits | Partly | Shared and per-chat limits work. Per-visitor limits need `CLIENT_IP_HEADER`. No Azure budget alert |
| F10 identity, F11 internal data | Fixed | |
| F12 hardening | Partly | Non-root app, private Grafana, call endpoint removed. TLS ingress and OIDC remain |
| F13 privacy | Partly | A factual notice is on the site. The policy itself needs an owner |
| F14, F16-F19, F21, F22 | Fixed | The `gpt-5.4` price is a global list rate; confirm it for the region |
| F15 ledger | By design | Prometheus is the system of record; the ledger still resets on deploy |
| F20 App Service | Open | Set to one worker so it cannot split sessions. Deleting it is an owner decision |
| Section 8 testing | Fixed, except browser tests | Scripted model, opt-in live tests, `evals.json`, lint, types, syntax checks |

The false "approved rates" sentence was removed from the California pack. All disclosure wording still needs
qualified review.

## 1. Summary

The system is a modular monolith: one FastAPI process serves a chat and voice site, runs a conversation agent, and, when a quote is requested, runs an eight-node LangGraph pipeline against Azure OpenAI. The module boundaries are good, and keeping premium arithmetic in deterministic code was the right decision.

The main weakness is that **the deterministic parts advise the model instead of constraining it**. Price, eligibility, identity verification and compliance are all accepted from model output without a check in code. The second weakness is **process-global state**, which ties the service to one replica and lets one failed request take chat down for everyone.

It works well as a demo. Before it handles real customers, fix these five things:

| # | Problem | Evidence |
|---|---|---|
| [F1](#f1-the-quoted-price-is-whatever-the-model-reports) | The quoted price is whatever the model reports | Reproduced |
| [F2](#f2-a-failed-compliance-check-does-not-withhold-the-quote) | A failed compliance check does not withhold the quote | Reproduced |
| [F3](#f3-one-transient-azure-error-disables-chat-until-restart) | One transient Azure error disables chat until restart | Reproduced |
| [F4](#f4-ordinary-insurance-requests-trigger-a-call-transfer) | Ordinary requests such as "life insurance for one person" trigger a call transfer | Reproduced |
| [F5](#f5-the-admin-password-is-hard-coded) | The admin password is a short constant in source | By reading |

## 2. System today

### 2.1 Components

```mermaid
flowchart LR
    subgraph Browser
        UI[app.js chat UI]
        V[voice.js<br/>browser speech APIs]
        PU[pulse.js admin panel]
    end
    subgraph Pod["App pod (1 replica)"]
        API[FastAPI<br/>web/app.py]
        CS[chat_service.py<br/>sessions in a dict]
        G[LangGraph pipeline<br/>8 agent nodes]
        P[Presentation agent]
        T[Tools: CRM, catalog,<br/>pricing, compliance, objections]
        L[llm/client.py]
        LED[(JSONL ledger)]
        M["/metrics :8001"]
    end
    AOAI[Azure OpenAI]
    PROM[Prometheus]
    GRAF[Grafana]
    TEL[Phone app or Teams]
    MCP[Pulse MCP, stdio,<br/>developer machine]

    V --- UI
    UI --> API --> CS
    CS --> L
    CS --> G --> L
    CS --> P --> L
    G --> T
    L --> AOAI
    L --> LED --> M
    PU --> API --> LED
    PROM --> M
    GRAF --> PROM
    UI -->|tel: or Teams link| TEL
    MCP -.->|reads local ledger file| LOCAL[(Local ledger)]
```

| Area | Location | Responsibility |
|---|---|---|
| Web/API | [app.py](sales_ivr/web/app.py) | Routes, static files, admin gate |
| Conversation | [chat_service.py](sales_ivr/web/chat_service.py) | Sessions, conversation agent, pipeline invocation, spoken replies |
| Orchestration | [graph.py](sales_ivr/orchestrator/graph.py) | Node wiring and routing |
| Agents | [agents/](sales_ivr/agents) | Prompt, output schema and state update for each step |
| LLM layer | [llm/](sales_ivr/llm) | Azure client, availability probe, tool loop, tool handlers |
| Domain rules | [pricing/](sales_ivr/pricing), [catalog/](sales_ivr/catalog), [compliance/](sales_ivr/compliance) | Rating, 61 products, 51 jurisdiction packs |
| Human transfer | [transfer.py](sales_ivr/transfer.py) | Phrase detection and dial links |
| Observability | [pulse_ledger.py](sales_ivr/web/pulse_ledger.py), [metrics.py](sales_ivr/web/metrics.py), [mcp/pulse.py](sales_ivr/mcp/pulse.py) | Usage ledger, Prometheus, MCP reader |

### 2.2 Quote flow

1. `POST /api/chat/message` runs the conversation agent, which returns a reply plus the known phone, state, ZIP, need and details.
2. If the model sets `run_pipeline` and code finds no missing fields, the response has `pipeline_pending: true`.
3. The browser then calls `POST /api/chat/quote`, which blocks while the pipeline runs.
4. The chat is condensed into a synthetic `CallSession`, the graph runs, and a presentation agent writes the customer copy.

```mermaid
flowchart TD
    A[call_intake] --> B[caller_id] --> C[intent_router]
    C -->|quote| D[product_recommendation]
    C -->|other intent or failed verification| H[handoff]
    D --> E[quote_generation] --> F[compliance] --> O[objection_handling]
    D -->|nothing eligible| H
    E -->|failed| H
    F -->|failed| H
    O -->|price objection, max 2 loops| E
    O -->|accepted| Z((end))
    O -->|escalate| H --> Z
```

### 2.3 Cost and latency of one quote

The local ledger holds one complete quote run from 2026-11-09, apparently started outside the web flow because it has no presentation call. It made **12 LLM calls**, spent about **22.6 seconds** in the model and used about 23,000 tokens. The web flow adds a presentation call and an availability probe. This is a single sample, but the calls are strictly sequential, so the shape will hold. The loading panel tells customers "a few seconds".

### 2.4 What "IVR" means here

There is no telephony integration. Voice is the browser's speech recognition and synthesis, DTMF is a field on the session, and a transfer is a `tel:` or Teams link opened in the visitor's browser. That is reasonable for a demo, but a real phone channel would need a media/telephony adapter, streaming, and far lower latency than the current pipeline.

## 3. What works well

- **Deterministic rating.** [engine.py](sales_ivr/pricing/engine.py) takes real-world attributes, not multipliers, clamps the result, and explains every factor it used or ignored.
- **Consistent agent structure.** Every agent has a Pydantic output model and runs through one [loop](sales_ivr/llm/agent_runner.py) with a bounded number of tool rounds and one repair attempt.
- **Rules as data.** Products and state packs are YAML. Re-running the generator in a scratch copy produced no differences from the committed files.
- **No mock results.** Without Azure, the system returns the input instead of inventing a quote.
- **Defence in depth on human requests.** Code can override the model when a caller asks for a person. The idea is right even though the pattern is too broad (F4).
- **Sensible metrics.** Labels are limited to agent and model, and `/metrics` is on a separate port that the public service does not expose.
- **Useful delivery basics.** CI tests two Python versions, builds the wheel and image, and deploys images tagged by commit.

## 4. Findings: fix before real customers

### F1. The quoted price is whatever the model reports

**Reproduced.** [quote_generation.py:77-85](sales_ivr/agents/quote_generation.py#L77-L85) copies `quote_amount_monthly` from the model's JSON. The prompt says to use `calculate_premium`, but nothing checks that the tool was called or that the numbers match. A fake model that called no tools and returned $1.23 produced a customer-facing $1.23 quote.

The pricing tool is also permissive. Each of these returned a normal premium:

| Input | Result |
|---|---|
| Unknown tier ID | Silently priced as the first listed tier, [engine.py:430](sales_ivr/pricing/engine.py#L430) |
| Workers compensation in Ohio, where it is not offered | $180.00 |
| Driver aged 5, product `min_age` 18 | $152.28 |

**Fix.** Have the agent choose only `product_id`, `tier_id` and attributes. Then call `PricingEngine` in the node and build `QuoteResult` from its output. Make the engine reject unknown tiers, ineligible states and under-age applicants.

### F2. A failed compliance check does not withhold the quote

**Reproduced.** Compliance is decided entirely by a model. When it returned `compliance_passed: false`, the API still sent the price, `quote_ready: true`, and the reply "Your quote is ready." The payload builder includes any quote that exists ([chat_service.py:343](sales_ivr/web/chat_service.py#L343)), and the UI renders it.

Related gaps, by reading:

- **Required disclosures are not shown verbatim.** The UI shows only the presentation agent's own disclaimer. `required_before_quote_acceptance` is never read by the application.
- **Acceptance is manufactured.** Every web quote appends "I want to proceed with this estimate" to the caller's words ([chat_service.py:286-295](sales_ivr/web/chat_service.py#L286-L295)), so sessions can end as `quote_accepted` when the customer only asked for a price.
- **California's pack contradicts itself.** One disclosure says premiums are "based on approved rates filed" with the state; another says the estimate "is not a filed rate". The README agrees with the second. This text needs review by someone qualified in insurance compliance.

**Fix.** Load the state pack in code, match prohibited phrases in code, attach the exact disclosure text to the response, and omit the price unless the gate passes. A model can add judgement on top but should not be able to turn a failure into a pass. Record acceptance only from a real customer action.

### F3. One transient Azure error disables chat until restart

**Reproduced.** Availability is cached in module globals ([client.py:30-32](sales_ivr/llm/client.py#L30-L32)). Any probe failure, including a timeout, is stored as "unavailable" with no expiry. Every quote also resets these globals ([chat_service.py:365-366](sales_ivr/web/chat_service.py#L365-L366)), so every quote re-runs the probe and re-exposes the whole service to this risk.

In the test, one timeout followed by a healthy upstream left every later chat refused, with no further upstream attempts. Only a restart, or a client calling the quote endpoint directly, clears it. The health check returns a constant, so Kubernetes would not notice.

The same test exposed two more problems. The customer was told "Your quote is ready" when there was no quote, and the summary showed the raw error plus instructions to check `AZURE_OPENAI_API_KEY` ([customer_presentation.py:97-113](sales_ivr/agents/customer_presentation.py#L97-L113)).

**Fix.** Remove both resets from the request path. Create the client once at startup. Treat only configuration and authentication errors as lasting, and expire everything else after a short interval. Show customers a neutral message and log the detail.

### F4. Ordinary insurance requests trigger a call transfer

**Reproduced.** The pattern in [transfer.py:15-29](sales_ivr/transfer.py#L15-L29) matches "need/want/get" followed within a few words by "person", "someone" or "agent":

| Customer says | Treated as a request for a human |
|---|---|
| "I need life insurance for one person" | Yes |
| "I want renters insurance for a single person" | Yes |
| "I want a policy for someone who drives for Uber" | Yes |
| "I need auto insurance" | No |

This check runs before the model, and the browser then navigates to the phone or Teams link automatically. The intent router applies the same pattern to the condensed session.

**Fix.** Limit the pattern to contact verbs ("talk to", "speak with", "transfer me to") and let the conversation agent's `request_human` field handle the rest. Add the sentences above as regression tests, and make the customer click before dialling.

### F5. The admin password is hard-coded

**By reading.** [app.py:21](sales_ivr/web/app.py#L21) holds a five-digit constant for a panel linked from the public home page, with no rate limit. The browser keeps it in `sessionStorage`. The exposed data is usage and cost, not customer records, which limits the damage.

**Fix.** Read it from a Kubernetes Secret, refuse to start the panel without one, rotate it, and rate-limit attempts. Better still, remove the panel from the public site, since Grafana now covers most of it.

## 5. Findings: reliability and scale

### F6. Sessions live in one process

**By reading.** `_SESSIONS` ([chat_service.py:90](sales_ivr/web/chat_service.py#L90)) is a plain dictionary with no expiry, size limit or lock.

- Every deploy or restart drops all conversations.
- A second replica or worker would return "session not found" for requests that land on the wrong one.
- Memory grows for the life of the process, and session creation is unauthenticated.
- Two simultaneous quote requests for one chat can interleave their updates.

**Fix.** Put sessions in Redis with a time limit and a per-session lock or version. This is the prerequisite for more than one replica.

### F7. Long synchronous requests can starve the health check

**By reading; the cascade is inferred.** All handlers, including `/api/health`, are synchronous and share one thread pool. No timeout is set on the OpenAI client, whose SDK default is ten minutes with retries. During an Azure slowdown, waiting quotes can fill the pool, the liveness probe times out, and Kubernetes restarts the pod, losing every session (F6).

**Fix.** Set explicit timeouts and a deadline for the whole pipeline, make the health endpoint `async`, cap concurrent quotes, and add a separate readiness signal. Longer term, make a quote a job: return an ID, then stream progress.

### F8. Most upstream errors escape as HTTP 500

**Reproduced for chat.** `handle_user_message` catches only `RuntimeError`, so timeouts and rate limits propagate. The user's message has already been saved, so a retry duplicates it in the history. In the pipeline, an unexpected value has the same effect: if the caller-ID agent returns "California" instead of "CA", `CallerProfile` validation raises and the quote fails.

**Fix.** Define a small set of application errors at the LLM boundary, save turns only when they complete, and normalise model output before building domain objects.

### F9. The public API has no abuse controls

**By reading.** Anyone can create sessions and trigger pipelines of a dozen or more paid model calls. There is no rate limit, quota or spend cap.

**Fix.** Rate-limit by IP and session at the proxy, cap quotes per session, and set an Azure budget alert.

## 6. Findings: security and privacy

### F10. Identity verification is delegated to the model

**By reading.** `lookup_crm` returns the full record, including the expected ZIP and the last four SSN digits ([tools.py:120-125](sales_ivr/llm/tools.py#L120-L125)), and the model decides whether the caller matches. It accepts any phone number, and all five tools are offered to every tool-using agent. A prompt injection could therefore request another customer's record. The CRM is sample data today, but this design must not be connected to a real one.

**Fix.** Look up and compare in code using the session's own phone number, pass the model only `verified` and the fields it needs, never include SSN digits, and give each agent only its own tools.

### F11. Internal data is returned to the browser

**By reading.** The quote response includes audit notes, the handoff summary written for staff, token counts, customer ID and the session JSON. Some of it is shown under "For developers". `GET /api/chat/{id}` returns the same data to anyone who has the session ID.

**Fix.** Define an explicit public response model and put diagnostics behind an authenticated or debug-only route.

### F12. Transport and container hardening

**By reading.**

- Grafana has a public load balancer over plain HTTP, so its admin login travels unencrypted.
- The app's load balancer also accepts plain HTTP, bypassing the HTTPS address.
- The app container runs as root, although Grafana and Prometheus do not.
- CD uses a long-lived kubeconfig and registry password. GitHub OIDC federation would remove both.
- `POST /api/call/human` is unused by the front end. On a Windows developer machine it starts a call with no authentication, and the server listens on all interfaces.

**Fix.** Use one ingress with TLS, keep Grafana internal or behind sign-in, add a non-root user, move CD to OIDC, and delete the call endpoint and its Windows window-management code.

### F13. No stated policy for personal data

**By reading.** Phone numbers, ZIP codes and conversation text go to Azure OpenAI, and browser speech recognition may send audio to the browser vendor. The disclosures say the call may be recorded, but the site shows no privacy notice, consent step or retention period.

## 7. Findings: maintainability

| # | Finding | Recommendation |
|---|---|---|
| F14 | **The model layer depends on the web layer.** `llm/client.py` imports `web/pulse_ledger.py`, which imports `web/metrics.py`. Errors are swallowed, and a failed ledger write also skips the Prometheus update. | Move telemetry to its own package, inject it as a callback, record metrics independently, and log failures. |
| F15 | **The ledger is ephemeral in production.** It is written inside the container with no volume, so it resets on each deploy while Prometheus keeps 15 days. Each 8-second panel refresh re-reads the entire file. The MCP server sees only the developer's local file. | Choose one system of record. Prometheus is enough for totals; use a database if per-call history matters. |
| F16 | **Cost estimates are approximate.** `gpt-5.4` is not in the price table and is matched by substring to `gpt-5`. | Add exact entries and flag unknown models instead of guessing. |
| F17 | **Some settings do nothing.** `after_hours_*`, `max_verification_attempts` and `carrier.supported_states` have no runtime effect. The intake prompt refers to business hours "given in context", but none are supplied. | Implement or delete them. Compute after-hours in code. |
| F18 | **`--config` is only partly honoured.** The CLI and batch runner use it to find fixtures, but the pipeline reloads configuration through its own discovery. | Pass one `AppConfig` through, or set it once at startup. |
| F19 | **Eligibility rules are repeated** in the catalog, `jurisdictions.py`, a hard-coded prompt note and the README. | Generate the prompt note from the catalog. |
| F20 | **There are two deployment paths.** AKS is current. `startup.sh`, root `app.py`, `requirements.txt` and `pack_azure_zip.py` serve App Service, where two workers would split sessions and probably collide on the metrics port (inferred). | Delete the App Service path if unused. |
| F21 | **Builds are not reproducible.** Dependencies have only lower bounds and are listed twice. | Commit a lock file and install from it in CI and Docker. |
| F22 | **Little operational logging.** There is no application logging or trace ID, so one customer's failed quote cannot be followed through the pipeline. | Add structured logs keyed by session and run ID, without personal data. |

### Is an eight-agent pipeline the right shape?

Several nodes do work that code does better. Intake, caller lookup and compliance are mostly deterministic, and the conversation agent has already extracted the intent and facts that the pipeline infers again. The objection node also has little to work with on the web, because the transcript is synthetic and no new customer turn can arrive between loops.

A leaner flow would be: conversation agent → code-based CRM check → one agent to select product, tier and attributes → code-based eligibility, pricing and compliance → one agent to explain the result. That leaves roughly two model decisions per quote instead of eight or more, and it resolves F1, F2 and F10 by construction. Keep the graph for routing, handoff and audit.

## 8. Testing

All **60 tests pass** in a clean environment with Azure credentials blanked. The existing local `.venv` could not run them because it lacks `prometheus_client`; `pip install -e ".[dev]"` fixes that.

- **The pipeline is not exercised end to end in CI.** The live tests return early without Azure and count as passes, so the happy path is never checked there. Mark them as skipped.
- **Local runs may cost money.** With a real `.env`, the same tests call Azure. Make live tests opt-in with a marker.
- **There is no scripted fake client.** `BaseLLMClient` and `set_llm_client` already allow one, but the reset in F3 discards it. A fake would make routing, compliance failure, tool loops and error handling testable.
- **No prompt evaluation.** The fixtures and `run_batch.py` are a good base for a scored regression set covering intent, product, price match and disclosures.
- **No linting, type checking, or front-end tests** in CI.

## 9. Recommended plan

Effort is relative: S is a contained change, M touches several modules, L changes the design.

| Phase | Work | Findings | Effort |
|---|---|---|---|
| **1. Make it safe** | Price from the engine, with strict eligibility | F1 | S |
| | Enforce compliance in code, show exact disclosures, stop synthetic acceptance | F2 | M |
| | Remove per-request resets and make failures expire | F3 | S |
| | Narrow the human-request pattern | F4 | S |
| | Move the admin password to a Secret and rate-limit the API | F5, F9 | S |
| **2. Make it dependable** | Timeouts, async health check, typed errors | F7, F8 | S |
| | Scripted fake client and end-to-end tests | Section 8 | M |
| | Code-based verification, scoped tools, public response model | F10, F11 | M |
| | TLS ingress, non-root container, lock file, structured logs | F12, F21, F22 | M |
| **3. Make it scale** | Redis sessions, then a second replica | F6 | M |
| | Collapse the pipeline to about two model decisions | Section 7 | L |
| | Background quote jobs with streamed progress | F7 | L |
| **4. Clean up** | Remove dead settings, the App Service path and the local call endpoint; separate telemetry | F12, F14-F20 | S-M |

Build the fake client early in phase 1 if possible, since it makes the other changes much safer to verify.

## 10. Decisions for the owner

1. **Is this a demo or a product?** Phase 1 is worthwhile either way because the site is public. Phases 2 and 3 depend on the answer.
2. **Is real telephony planned?** If so, choose the provider before redesigning the pipeline, because latency will drive the design.
3. **Who approves the disclosure wording?** The state packs are generated from code and at least one contradicts itself.
4. **Is App Service still needed?** If not, its four files can be deleted.
