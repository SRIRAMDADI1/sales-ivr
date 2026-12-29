# Sales IVR (LLM agents)

Insurance sales IVR platform driven by **real LLM agents** (Azure OpenAI by default),
with pricing, identity checks and compliance decided in code.

## Quick start

```powershell
cd sales-ivr
python -m venv .venv
.\.venv\Scripts\activate
pip install -e ".[dev]"
copy .env.example .env
# edit .env — set AZURE_OPENAI_API_KEY and AZURE_OPENAI_ENDPOINT
python -m pytest
python -m sales_ivr.cli auto_quote_ca.json
python -m sales_ivr.web.app
```

Web UI: http://127.0.0.1:8000

## Azure OpenAI setup (do this once)

### 1. Create an Azure OpenAI resource

1. Open [https://portal.azure.com](https://portal.azure.com) and sign in.
2. Click **Create a resource** → search **Azure OpenAI** → **Create**.
3. Fill in:
   - Subscription: your credit subscription
   - Resource group: create `rg-sales-ivr` (or any name)
   - Region: pick one that supports your model (e.g. East US, Sweden Central)
   - Name: e.g. `sales-ivr-openai`
   - Pricing tier: Standard S0
4. **Review + create** → **Create**. Wait until deployment finishes.

> If you get "Request access": Azure OpenAI may still require a one-time access
> request for some subscriptions. Complete the form if prompted, then retry.

### 2. Deploy a model

1. Open your Azure OpenAI resource in the portal.
2. Click **Model deployments** / **Go to Azure AI Foundry** (or OpenAI Studio).
3. **Deploy model** → **Deploy base model**.
4. Choose a chat model (e.g. **gpt-4o-mini** for demos).
5. Set **Deployment name** to match `config.yaml` → `llm.deployment`.
6. Deploy.

### 3. Copy endpoint + API key

1. Back in the Azure portal → your OpenAI resource.
2. Left menu: **Keys and Endpoint**.
3. Copy:
   - **Endpoint** (e.g. `https://sales-ivr-openai.openai.azure.com/`)
   - **KEY 1**

> **The key and endpoint must come from the same resource that owns the deployment.**
> Foundry can show a deployment as `Succeeded` while your endpoint points at a different
> resource — Azure then answers every request with `404 DeploymentNotFound` and this app
> falls back to passthrough.

Only the resource root belongs in `AZURE_OPENAI_ENDPOINT`. Do not paste the full target URI
shown on a Foundry deployment page — the SDK appends
`/openai/deployments/<name>/chat/completions` itself, so a full URL produces a 404.

### 4. Store credentials once

**Option A — `.env` (recommended)**

```powershell
copy .env.example .env
# edit .env and set AZURE_OPENAI_API_KEY and AZURE_OPENAI_ENDPOINT
```

**Option B — `config.local.yaml`**

```powershell
copy config.local.yaml.example config.local.yaml
# edit: set llm.api_key, llm.endpoint, llm.provider: azure
```

Both files are gitignored. Do **not** put real keys in `config.yaml`.

Shell env still works if you prefer:

```powershell
$env:AZURE_OPENAI_API_KEY = "<KEY 1>"
$env:AZURE_OPENAI_ENDPOINT = "https://your-resource-name.openai.azure.com/"
```

Ensure `config.yaml` `llm.deployment` matches your Azure deployment name.

### 5. Verify

```powershell
pip install -e ".[dev]"
python -m sales_ivr.cli auto_quote_ca.json
```

You should see `llm_calls:` with real token counts.

## Without Azure credentials

There is **no mock LLM**. If `provider` is not `azure`, the API key/endpoint are missing,
or the model **deployment does not exist**, `run_session` returns the **input state unchanged**
(passthrough). The web chat asks the customer to try again, and the server log says what to fix.

```bash
python -m pytest
python -m sales_ivr.cli auto_quote_ca.json
```

## CLI & batch

```bash
python -m sales_ivr.cli auto_quote_ca.json
python -m sales_ivr.cli auto_quote_ca.json --json
python run_batch.py
```

## Web conversation agent

```bash
sales-ivr-web
# or: python -m sales_ivr.web.app
# open http://127.0.0.1:8000
```

The web agent accepts details in any order, answers open-ended messages, and keeps the
conversation active after quoting. When the customer requests a quote or changes details and
asks for a revision, it builds a fresh session JSON and reruns the complete agent pipeline.

**Talk with voice** uses the browser microphone and speaker (Chrome or Edge, on localhost
or HTTPS). No extra speech key is required. The same quote agent answers, then reads the
reply aloud. Tap the orb to interrupt and talk over it.

Public deploy (Kubernetes): [WEB.md](WEB.md)

## Coverage

Appointed in all 50 states and the District of Columbia. The catalog includes personal,
life, supplemental health, and commercial lines. A few lines are narrower:

- Private workers compensation is not offered in ND, OH, WA, or WY.
- Standardized Medicare supplement is not offered in MA, MN, or WI.
- Residential earthquake, snowmobile, and yacht products are regional.
- Farm, crop, and equine products are not offered in DC.

Premiums use illustrative jurisdiction factors. They are not filed rates.

## Architecture

Models classify, choose and explain. Code verifies, prices and approves.

| Step | Decided by |
|---|---|
| Intake, business hours | Code |
| Caller verification (phone and ZIP against the CRM) | Code |
| Intent | Model, skipped on the web where the chat already knows it |
| Product, tier and rating facts | Model, then checked against the catalog |
| Premium | Code (`pricing/engine.py`) |
| Compliance and disclosures | Code (`compliance/gate.py`), exact wording from the state pack |
| Objections, handoff summary, customer copy | Model. Copy with a wrong amount or prohibited phrase is replaced |

A web quote normally uses two agents after the chat turn: product selection and customer copy.
The price is withheld unless compliance passes, and asking for a price is never recorded as
accepting it (`status: quoted`).

`sales_ivr/telemetry/` holds the usage ledger, Prometheus metrics and JSON logs. Prometheus is
the system of record; the ledger resets when a container is replaced.

## Tests

```bash
python -m pytest            # never calls Azure, even with a .env
python -m pytest --live     # also runs tests that call Azure and cost money
python run_batch.py --check # scores every fixture against evals.json (calls Azure)
ruff check . && mypy
```

After changing dependencies in `pyproject.toml`, regenerate both lock files with the commands
at the top of `requirements.lock` and `requirements-dev.lock`.

## Settings

| Variable | Purpose |
|---|---|
| `REDIS_URL` | Shared chat sessions and limits. Without it they live in one process |
| `PULSE_ADMIN_PASSWORD` | Turns on the staff panel at `/#pulse`. At least 12 characters |
| `CLIENT_IP_HEADER` | Header your proxy always overwrites with the visitor address. Enables per-visitor limits |
| `MAX_CONCURRENT_QUOTES` | Default 8 |
| `LOG_LEVEL` | Default `INFO` |
| `HOST`, `PORT` | Local bind address, default `127.0.0.1:8000` |

## Input / output

**Input:** fixture JSON under `sales_ivr/fixtures/sessions/`  
**Output:** enriched `IVRState` with quote/handoff + `llm_usage[]`
