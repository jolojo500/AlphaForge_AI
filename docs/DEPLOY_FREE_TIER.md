# AlphaForge AI on free tiers

Branch `deploy/free-tier` runs the same application without AWS. The AWS deployment
(`infra/deploy.sh`, Bedrock, DynamoDB, S3, Cognito) still works: every replacement below is a
backend selected by an environment variable, not a rewrite.

| AWS deployment | Free-tier deployment | Selected by |
|---|---|---|
| EC2 + ECR (one container) | Render free web service, same `infra/Dockerfile` | `render.yaml` |
| Bedrock: Claude Sonnet / Haiku / Opus 5.5 | Gemini Developer API free tier, with a fallback chain | `AF_LLM_PROVIDER=gemini` |
| DynamoDB: traces, users, suitability | Supabase Postgres, schema `alphaforge` | `AF_*_BACKEND=postgres` |
| DynamoDB checkpoints | LangGraph Postgres checkpointer | `AF_CHECKPOINTER=postgres` |
| S3: run states, PDFs, dossiers | Postgres (JSONB, text; the PDF is rebuilt from its record) | same as above |
| Cognito | Supabase Auth | `AF_AUTH_PROVIDER=supabase` |
| SSM Parameter Store | host environment variables | – |
| CloudWatch Logs | host logs | – |

## 1. The LLM on a free quota

`alphaforge/llm_gemini.py` calls the Gemini REST API with `httpx`. Google's free tier gives
each model its own quota (seen on the AI Studio rate-limit page, December 2026):

| Model | Requests/min | Requests/day | Used for |
|---|---|---|---|
| `gemini-4-hydrogen` | 5 | 20 | first choice for the agents (`main`, `review`) |
| `gemini-3.8-flash`, `gemini-3.6-flash` | 5 | 20 each | next in the chain |
| `gemini-3.5-flash-lite` | 15 | 500 | news classification and notes (`fast`); last resort for `main` |

A run makes about 9 calls: 3 on the `main` chain (profile, red team, explanation) and about 6
on `fast`. When a model answers 429 it is skipped until its quota resets and the next one is
tried; a failed call is never retried on the same model. When the whole chain is exhausted the
nodes fall back to their deterministic text (the same path as `AF_LLM_OFFLINE=1`), and the
verifier still checks every number. The three demo personas also open as saved replays, which
make no model call at all.

Settings: `AF_GEMINI_MAIN`, `AF_GEMINI_FAST`, `AF_GEMINI_REVIEW` (comma-separated chains) and a
thinking level per step (`low`, `medium`, `high`, `off`): `AF_GEMINI_THINKING_MAIN=medium` for
the agents, `AF_GEMINI_THINKING_RED_TEAM=high` for the critique, `AF_GEMINI_THINKING_FAST=low`
for classification and notes. The request timeout is 300 s, so a slow answer is kept rather
than thrown away with its daily request.

Measured on the Robert + TSLA request against the run recorded on Claude (Bedrock):

| | Claude Sonnet 5.5 | Gemini, all steps `low` | Gemini, `medium` / red team `high` |
|---|---|---|---|
| Verifier | passed | passed | passed |
| Most coherent scenario | profile_baseline | profile_baseline | profile_baseline |
| Evidence cited in the explanation | 26 | 19 | 24 |
| Percentages quoted | 18 | 10 | 16 |
| Red-team objections | 3 (bond-fund overlap found) | 2 (generic) | 4 (bond-fund overlap found) |
| Duration | – | 45 to 177 s | 51 s |

One run on each side: an indication, not a benchmark.

Scenario notes are written by the smallest model. When it writes an evidence id where the value
belongs ("la baisse maximale est de EP16"), `repair_placeholders` in `nodes/notes.py` puts the
value of that evidence in its place and cites the id; the usual number check then applies.

**Grounding with Google Search is not available on the free tier**: the same request that
returns 200 without tools returns 429 (quota 0) with `google_search` on every model tried.
Live web search would need a billed Gemini project or a Tavily key (`AF_NEWS_MODE=live`).
With the frozen dataset (analysis date 2026-11-12) it would add little anyway: anything
published after that date is discarded by the as-of rule.

Prompts are sent to Google's free tier, whose terms allow use of the data to improve their
products. The application only handles fictional profiles; do not enter real client data.

## 2. Supabase

1. Create a project. In *Connect*, copy the **Session pooler** string
   (`postgresql://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres`).
   The direct host `db.<ref>.supabase.co` is IPv6-only and cannot be reached from Render's free
   tier.
2. Set `AF_DATABASE_URL` to it. The schema is created on first use (`alphaforge/pg.py`).
3. Copy the project URL, the publishable key and the secret key.
4. Create the demo accounts once:
   `AF_DEMO_PASSWORD=... AF_ADVISOR_PASSWORD=... uv run python scripts/seed_supabase_users.py`

Security choices:

- Every table lives in the `alphaforge` schema, which Supabase's REST API does not expose, and
  row level security is enabled with no policy: only this service, connecting as the database
  owner, reads or writes. The publishable key gives access to none of it.
- The browser never talks to Supabase. It calls `/auth/login` and `/auth/register` on our API,
  which uses the admin API (secret key) to create a confirmed account and the password grant
  to sign in.
- Username and groups (`advisor`) are stored in `app_metadata`, writable only with the secret
  key. `user_metadata`, which a user can edit, is never used for identity or roles.
- Access tokens (ES256) are verified locally against the project's JWKS, with issuer and
  audience checks.
- Free projects pause after a week without database activity: `/health` runs a trivial query
  every few hours, and the uptime monitor calls `/health`.

To give someone the advisor role: Supabase dashboard → Authentication → the user →
`app_metadata` → `{"username": "...", "groups": ["advisor"]}`.

## 3. Render

1. New → Blueprint → select the repository; Render reads `render.yaml`.
2. Enter the secrets it asks for: `GEMINI_API_KEY`, `AF_DATABASE_URL`, `SUPABASE_URL`,
   `SUPABASE_PUBLISHABLE_KEY`, `SUPABASE_SECRET_KEY`, and for live news `FINNHUB_API_KEY` and
   `TAVILY_API_KEY` (both have a free tier; leave them empty to stay on the committed cache).
3. Deploy. The container listens on `$PORT`; `/health` is the health check.

The free instance has 512 MB of memory and sleeps after 15 minutes without traffic (about a
minute to wake up). `AF_MAX_CONCURRENT_RUNS=1` keeps memory and the 5-requests-a-minute quota
under control.

## 4. Uptime monitor

UptimeRobot (free): HTTP(s) monitor on `https://<service>.onrender.com/health`, every 5
minutes. It keeps the instance awake and, through `/health`, the database active.

## 5. Local run

```bash
cp .env.example .env        # fill the "free-tier" block
uv run uvicorn alphaforge.api.server:app --port 8000
cd frontend && npm run dev
```

On a corporate network that re-signs TLS, set `AF_OS_TRUSTSTORE=1` (certificates are then
verified with the operating system's store; verification is never disabled).

## 6. What differs from the AWS deployment

- Answers are written by Gemini, not Claude. The prompts were written for Claude; the
  verifier (numbers, evidence ids, wording) applies unchanged, and the template fallback
  guarantees a verified answer when the model fails it twice.
- Data is live as on AWS (`render.yaml`): Yahoo prices, Finnhub news, Tavily search, DefiLlama
  crypto context, and ingestion of outside tickers. Each falls back on its own: prices to the
  frozen starter dataset (`/health` then shows `"fallback": true`), news and crypto to the
  committed cache. Ingested tickers live in SQLite on the instance's disk, which a free host
  resets at each restart: they are downloaded again on demand.
- In live mode the model chooses Agent 2's lookups and the press articles are classified in
  one batched call per 20 articles (one call per article ran past the free per-minute quota).
  Measured on a MSFT request: 251 articles fetched, 40 read, 12 kept, 3 small-model calls.
- The free Gemini tier answers 503 "high demand" at busy hours. A short pause is waited out
  (up to 150 s per call) and the next model of the chain is used, so a run can take several
  minutes and its explanation can come from a smaller model. The verifier applies either way.
- The cost line of a run shows 0: the free tier is not billed. Tokens and latency are still
  recorded per node.
