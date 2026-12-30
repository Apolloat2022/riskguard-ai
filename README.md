# RiskGuard AI

Enterprise risk analytics & automated remediation platform. Scores loan customers for
default risk with a trained XGBoost pipeline, and for high-risk customers, kicks off a
stateful LangGraph agent that retrieves the applicable policy documents (parent-child RAG),
drafts a remediation plan via Claude Sonnet 4.6 (Amazon Bedrock, set by `BEDROCK_MODEL_ID`), runs it through a
deterministic compliance check, and pauses for human (compliance-officer) sign-off before
finalizing. The same workflow is also exposed as an MCP server, so any MCP-speaking AI
client (Claude Desktop, Cursor, etc.) can call it directly instead of going through the
REST API.

See [`PLAN.md`](./PLAN.md) for the full architectural blueprint this was built from, and
[`CHANGELOG.md`](./CHANGELOG.md) for what changed since.

## Architecture

```
                        ┌──────────────────────────────────────────────────────┐
                        │                    RiskGuard AI                      │
                        └──────────────────────────────────────────────────────┘

  OFFLINE (batch)                 ONLINE (request path)              AGENTIC (async, stateful)
┌──────────────────┐   joblib   ┌──────────────────────┐  p > 0.70  ┌─────────────────────────┐
│ generate_dataset  │  artifact  │ FastAPI (async)      │──────────▶│ LangGraph workflow      │
│ train.py          │──────────▶│ /api/v1/risk-        │  case_id   │                         │
│  - impute/scale   │           │  assessment/{id}     │            │ A. retrieve_context     │
│  - class imbal.   │           │        │             │            │    (parent-child RAG)   │
│  - XGBoost        │           │   CTE query          │            │ B. plan_remediation     │
│  - F1/P/R/ROC-AUC │           │        │             │            │    (Bedrock Sonnet 4.6) │
└──────────────────┘           │   Neon Postgres      │◀──────────│ C. compliance_check     │
                                │  - customers         │  persist   │ D. human_review         │
                                │  - risk_assessments  │  state +   │    ⏸ interrupt()        │
                                │  - remediation_cases │  audit     │    (checkpointed)       │
                                │  - audit_logs        │            │ E. finalize / escalate  │
                                └──────────────────────┘            └─────────────────────────┘
                                         ▲                                     ▲
                                         │  POST /remediation/{case}/approve   │
                                         └────────── compliance officer ───────┘
                                                    resumes the graph
```

Not pictured above: an **MCP server** (`FastMCP`, streamable-HTTP transport) is mounted
on the same FastAPI app at `/mcp`. It's a thin protocol-translation layer over the exact
same request path shown in the diagram — `assess_loan_risk`, `get_remediation_case`, and
`resume_remediation_case` tools call the REST endpoints in-process (via an ASGI-transport
`httpx` client), so there's zero duplicated business logic. A
`compliance://regulations/{state}` resource serves the same policy corpus the RAG
retriever draws from. See `app/mcp/server.py`.

### Workflow and its limits

```
retrieve_context → plan_remediation → compliance_check ─ passed ───→ human_review ─ approved → finalize
                        ▲                   │                             │
                        ├── needs revision ─┤                             │
                        └── rejected by a person ─────────────────────────┤
                                            └─ 3 revisions used ──────────┴──→ escalate
```

| Rule | Enforced in |
|---|---|
| Rate, forbearance and term must each be one whole number, or the plan goes back | `compliance_check` |
| State caps on rate and forbearance; 24-month cap on term extension | `compliance_check` |
| 3 revisions in total, whether asked for by the check or by a person | `route_compliance`, `route_human_decision` |
| Every step, and the human decision with its notes, is written to `audit_logs` | `graph.py` |
| Only one decision per case at a time | Postgres advisory lock in `api/remediation.py` |
| Approve and reject need a second key that MCP clients do not hold | `REVIEWER_API_KEY`, off until set (**on** in the live app) |

**Skills demonstrated, mapped to the codebase:**

| Area | Where |
|---|---|
| Traditional ML / data science — feature engineering, imputation, scaling, class imbalance (`scale_pos_weight` + optional SMOTE), XGBoost, threshold tuning, ROC-AUC | `ml/` |
| Backend engineering — async FastAPI, SQLAlchemy 2.0 async, a hand-written CTE, Neon Postgres | `app/` |
| GenAI / RAG — parent-child chunking retriever over policy documents, TF-IDF small-to-large retrieval | `app/rag/` |
| Agentic AI — stateful LangGraph with conditional edges, bounded revision loop, checkpointer, human-in-the-loop `interrupt()` | `app/agent/` |
| Agentic tool protocol — MCP server (`FastMCP`) exposing the workflow as tools + a resource for external AI clients, zero duplicated logic | `app/mcp/` |

## Repository layout

```
riskguard-ai/
├── PLAN.md                # full architectural blueprint
├── CHANGELOG.md            # what changed, and what to do when deploying it
├── AWS_DEPLOYMENT.md       # deploy history and runbook
├── pyproject.toml          # single project; deps grouped [ml] [api] [agent] [mcp] [dev]
├── .env.example            # every env var, no values
├── Dockerfile               # multi-stage, uvicorn, for Fargate
├── docker-compose.yml       # local Postgres for dev (optional; Neon otherwise)
│
├── ml/                      # dataset generation, training, inference wrapper
├── app/
│   ├── main.py              # FastAPI app factory + lifespan
│   ├── auth.py              # API key middleware + reviewer key check
│   ├── config.py, logging_conf.py, exceptions.py
│   ├── db/                  # models, engine, the risk-assessment CTE
│   ├── api/                 # risk.py, remediation.py, health.py
│   ├── rag/                 # policy documents + retriever
│   ├── agent/                # state, nodes, graph, Bedrock LLM wrapper
│   ├── mcp/                  # FastMCP server: tools + compliance:// resource
│   └── schemas.py
├── scripts/                 # seed_db.py, run_migration.sql
└── tests/
```

## Quickstart

**Python 3.12 is required** — CI and the container image both run 3.12, and the
project declares `>=3.12,<3.13` so a mismatched interpreter fails at install
rather than diverging quietly. If you don't have it:

```bash
pip install uv && uv python install 3.12   # user-scoped, no admin rights, no MSI
```

```bash
python -m venv .venv && source .venv/bin/activate   # or .venv\Scripts\activate on Windows
pip install -e ".[ml,api,agent,mcp]"   # mcp is required, not optional — app/main.py
                                         # imports it unconditionally to mount the server

cp .env.example .env   # fill DATABASE_URL (Neon or local docker-compose), AWS_REGION

python ml/generate_dataset.py --rows 25000 --seed 42
python ml/train.py                         # prints P/R/F1/ROC-AUC, writes ml/artifacts/v1/

python scripts/seed_db.py                  # tables + 50 demo customers (every 7th is high-risk)

uvicorn app.main:app --reload
```

Local Postgres via `docker-compose up -d` is supported as an alternative to Neon — just
point `DATABASE_URL` at `postgresql+asyncpg://riskguard:riskguard@localhost:5432/riskguard`
(no `ssl=` parameter needed for the local container).

## Demo script

Customer `28` is one of the seeded high-risk profiles (every 7th seeded customer — see
`scripts/seed_db.py`) — low credit score, high DTI, several severely-late payments.

```bash
# 1. Score a high-risk customer — creates a remediation case (probability > 0.70)
curl -s -X POST http://localhost:8000/api/v1/risk-assessment/28 | jq
# => {"customer_id":28,"default_probability":0.995...,"risk_flag":"CRITICAL","remediation_case_id":"<uuid>"}

# 2. The agent runs in the background: retrieves CA policy clauses, drafts a plan via
#    Bedrock, runs the deterministic compliance check, and pauses for human review.
CASE_ID=<uuid from step 1>
curl -s http://localhost:8000/api/v1/remediation/$CASE_ID | jq
# => {"status":"AWAITING_HUMAN_REVIEW","remediation_plan":"RATE_REDUCTION_BPS: ...", ...}

# 3. Simulate compliance-officer sign-off
curl -s -X POST http://localhost:8000/api/v1/remediation/$CASE_ID/approve | jq
# => {"status":"APPROVED","resolved_at":"..."}

# ...or request a revision instead:
curl -s -X POST http://localhost:8000/api/v1/remediation/$CASE_ID/reject \
  -H 'Content-Type: application/json' -d '{"notes": "Shorten the term extension."}' | jq
```

The same flow is available over MCP instead of REST — the server is mounted at `/mcp`
(streamable-HTTP) on the same app, so nothing extra needs to run. `tests/test_mcp.py`
has a complete working client example (`ClientSession` over
`mcp.client.streamable_http`); the tools are `assess_loan_risk(customer_id)`,
`get_remediation_case(case_id)`, and `resume_remediation_case(case_id, approved, notes)`,
plus a `compliance://regulations/{state}` resource.

If `API_KEY` is set, every call above also needs `X-API-Key`. If `REVIEWER_API_KEY` is set, approve
and reject need `X-Reviewer-Key` as well, and `resume_remediation_case` returns a 403 over MCP.

## Live demo (Swagger UI)

The deployed API is at `http://riskguard-alb-143265901.us-east-1.elb.amazonaws.com`.
`/docs` (Swagger UI) and `/openapi.json` are public so the API can be browsed; every
endpoint they list still requires the API key, and approve and reject also require the
reviewer key.

**Get the API key.** It lives in AWS Secrets Manager (us-east-1) as
`riskguard-ai/api-key` — the ECS task injects it as `API_KEY`. Console: Secrets Manager →
`riskguard-ai/api-key` → **Retrieve secret value**, or:

```bash
aws secretsmanager get-secret-value --secret-id riskguard-ai/api-key   --region us-east-1 --query SecretString --output text
```

This is *not* an AWS access key — never paste AWS credentials into Swagger.

**Get the reviewer key** (needed only for step 4). It is a separate secret,
`riskguard-ai/reviewer-api-key`; retrieve it the same way. Give it to human reviewers only.
An MCP client or other AI agent that holds it could approve its own plan.

**Walk the flow:**

1. Open `/docs` → **Authorize** → paste the key into `APIKeyHeader (apiKey)` →
   **Authorize**. To approve or reject later, also paste the reviewer key into
   `ReviewerKey (apiKey)` → **Authorize**. Then **Close**. Swagger sends them as `X-API-Key`
   and `X-Reviewer-Key`.
2. `POST /api/v1/risk-assessment/{customer_id}` → **Try it out** → `28` → **Execute**.
   Expect `risk_flag: "CRITICAL"`, `default_probability` ≈ 0.99 and a
   `remediation_case_id` — copy it. (High-risk seeded customers: 7, 14, 21, 28, 35, 42, 49;
   anything else scores lower and returns `remediation_case_id: null`.)
3. `GET /api/v1/remediation/{case_id}` with that ID. The agent runs in the background
   (policy retrieval → Bedrock draft → compliance check), so re-execute every ~15 s until
   `status` is `AWAITING_HUMAN_REVIEW`; `remediation_plan` then holds the drafted plan.
4. Decide as the compliance officer (this needs the reviewer key) — either:
   - `POST /api/v1/remediation/{case_id}/approve` → `status: "APPROVED"`, `resolved_at` set.
   - `POST /api/v1/remediation/{case_id}/reject` with body `{"notes": "Shorten the term
     extension."}` → the agent redrafts with your notes and the case returns to review
     with `revision_count` incremented.

   The body is optional on both (`{"notes": "..."}` only — the endpoint decides
   approve vs. reject).

Each step-2 execute opens a new case, so the flow is repeatable.

**If something's off:**

| Response | Meaning |
|---|---|
| `401 unauthorized` | Key missing or mistyped (watch for a trailing space/newline) — re-Authorize. |
| `403` on approve/reject | Reviewer key missing or wrong. The normal API key does not work here. |
| `404` on step 2 | No such customer; the seeded IDs are 1–50. |
| `404` on step 3 | Case ID mistyped. |
| `409` on approve/reject | Case isn't in `AWAITING_HUMAN_REVIEW` yet (still drafting) or was already decided — check step 3. |
| `status: "ESCALATED"` | The agent gave up: the Bedrock call failed/timed out, or compliance rejected the draft. `compliance_notes` says which; CloudWatch logs have details. |

The `curl` demo above targets a local run with `API_KEY` unset. Against the deployed API,
add `-H "X-API-Key: $API_KEY"` to each call, and `-H "X-Reviewer-Key: $REVIEWER_API_KEY"` to
approve and reject.

## Model card (from `ml/artifacts/v1/metrics.json`)

| Metric | Value |
|---|---|
| Precision (at tuned threshold) | 0.476 |
| Recall (at tuned threshold) | 0.477 |
| F1 | 0.476 |
| ROC-AUC | **0.899** |
| PR-AUC | 0.501 |
| Tuned classification threshold | 0.80 |
| Training rows | 25,000 (7.84% positive class) |
| `scale_pos_weight` vs. `--use-smote` | `scale_pos_weight` is the default; `--use-smote` (via an `imblearn.pipeline.Pipeline`, so resampling never leaks into inference) is available for comparison |

Note: the tuned classification threshold (0.80, F1-optimal on a held-out validation slice)
is independent of the *business* trigger threshold (`RISK_TRIGGER_THRESHOLD=0.70`) that
decides whether to open a remediation case — the two serve different purposes and are
allowed to diverge.

## Testing

```bash
pip install -e ".[dev]"
pytest
```

- `test_ml_pipeline.py` — trains on a small synthetic sample, asserts metrics/artifacts are well-formed
- `test_retriever.py` — parent-child RAG retrieval, state-scoping, fallback behavior
- `test_compliance.py` — the compliance rules and the revision limit, with no database or model
- `test_agent_graph.py` — the LangGraph workflow end-to-end (happy path, revision loop, human-denial-triggers-revision, max-revisions-exhausted-escalates) against a real database with a **mocked** Anthropic client
- `test_api.py` — the full HTTP surface via `httpx.AsyncClient` against the real app (real lifespan, real DB, mocked LLM)
- `test_mcp.py` — the same scenarios as `test_api.py`, driven through the real MCP tools/resource instead of REST, over the real streamable-HTTP protocol (in-process, no real sockets)

All DB-backed tests create their own rows (prefixed `TEST-...`) and clean them up —
none of them touch the seeded demo data.

## Dependencies and the lockfile

`pyproject.toml` declares loose ranges for humans; `requirements.lock` is what
actually gets installed. The Docker build installs from the lock and then the
app itself with `--no-deps`, so a build never re-resolves against PyPI.

This exists because it bit. `mcp>=1.9` had no upper bound, a fresh image
resolved **mcp 2.0.0**, and the container crash-looped on
`from mcp.server.fastmcp import FastMCP` — a module 2.0 removed. Nothing in the
repo had changed. The local venv still held 1.28.1, so the full suite passed
while the container could not start: the tests never exercise a fresh
dependency resolution, which makes that whole class of failure invisible to
them.

**Regenerating must happen on linux/amd64.** Marker resolution is
platform-specific, so a lock generated on Windows is not installable in the
image:

```bash
docker run --rm -v "$PWD:/w" -w /w python:3.12-slim sh -c \
  "pip install -q uv && uv pip compile --universal --extra ml --extra api --extra agent \
   --extra mcp pyproject.toml -o requirements.lock"

# and the dev variant, so local envs match CI and the image
docker run --rm -v "$PWD:/w" -w /w python:3.12-slim sh -c \
  "pip install -q uv && uv pip compile --universal --extra ml --extra api --extra agent \
   --extra mcp --extra dev pyproject.toml -o requirements-dev.lock"
```

After regenerating, diff the resulting image's `pip freeze` against the running
one before deploying — an unintended version bump is much easier to see there
than in a 300-line lock diff.

**The locks are universal**, so one file installs correctly on Windows and
linux. Entries that don't apply everywhere carry a marker rather than being
silently omitted — e.g. `uvloop==0.22.1 ; sys_platform != 'win32'`, which pip
skips on Windows and installs in the image.

`--universal` is load-bearing, not decoration. Without it `uv pip compile`
resolves for whichever platform it runs on and emits uvloop **unmarked**, which
makes the lock uninstallable on Windows and pushes local development back onto
the unpinned `pyproject` ranges — the exact divergence the lock exists to
remove.

Verified both directions: the universal lock installs on Windows with uvloop
correctly skipped, and resolves to a byte-identical 92-package set on linux.

## Verification notes

The HTTP flow, the Docker image and a real Bedrock call were all verified live in July 2026. See
[`BUILD_STATUS.md`](./BUILD_STATUS.md) for the record. The changes marked unreleased in
[`CHANGELOG.md`](./CHANGELOG.md) came later and have not been verified live.

## Production upgrade notes

- **Checkpointer**: `CHECKPOINTER_BACKEND=memory` (LangGraph `MemorySaver`) is demo-only —
  paused workflows are lost if the process restarts. Set `CHECKPOINTER_BACKEND=postgres` to
  use `langgraph-checkpoint-postgres` against the same Neon database instead
  (the AWS task definition does this). The Docker image runs two workers, so with `memory` an
  approval can also reach a worker that never saw the case.
- **RAG retrieval**: the TF-IDF retriever in `app/rag/retriever.py` is a fully-offline mock.
  The production swap is an embedding model + `pgvector` on the same Neon instance — the
  `retrieve_policies()` interface and `ParentChunk` shape are designed to stay the same.
- **Model registry**: `ml/artifacts/v1/` is a poor-man's model registry (a versioned
  directory). MLflow (or similar) would replace this for real deployment tracking.
- **Deployment**: containerize via the included `Dockerfile` and deploy to AWS Fargate
  behind an ALB — not Vercel (XGBoost/scikit-learn/pandas exceed Vercel's serverless bundle
  limits, and the LangGraph human-in-the-loop workflow needs a process that survives
  between requests). Secrets from AWS Secrets Manager → env vars; Bedrock access via the
  task's IAM role (never static keys). `.github/workflows/ci.yml` lints, tests, and builds
  the image, and a merge to `main` deploys it.
