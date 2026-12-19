"""Environment-driven settings. Orchestrator-owned (PRD 3.1)."""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
# Load .env from the repo root for local runs (never overrides variables already set).
# AF_DOTENV=0 skips it: the test suite sets it so a developer's .env (AF_AUTH=on, DynamoDB
# backends, credentials) cannot leak into tests that must run offline and unauthenticated.
if os.getenv("AF_DOTENV", "1") != "0":
    load_dotenv(REPO_ROOT / ".env")

# If explicit AWS access keys are provided, do not let a placeholder AWS_PROFILE override them
if os.getenv("AWS_ACCESS_KEY_ID") and "AWS_PROFILE" in os.environ:
    if not (Path.home() / ".aws" / "config").exists() and not (Path.home() / ".aws" / "credentials").exists():
        del os.environ["AWS_PROFILE"]

# Ensure Python on macOS uses certifi's CA bundle for SSL verification if not already configured
try:
    import certifi
    if "SSL_CERT_FILE" not in os.environ:
        os.environ["SSL_CERT_FILE"] = certifi.where()
except ImportError:
    pass

# Corporate networks that re-sign TLS with a company CA: AF_OS_TRUSTSTORE=1 makes Python verify
# certificates with the operating system's store (where that CA is installed) instead of the
# bundled one. Verification stays on. Local development only; needs the `truststore` package.
if os.getenv("AF_OS_TRUSTSTORE", "").strip().lower() in ("1", "on", "true"):
    try:
        import truststore

        truststore.inject_into_ssl()
    except ImportError:
        pass

STARTER_DIR = Path(
    os.getenv("AF_STARTER_DIR", REPO_ROOT / "Datathon2026" / "alphaforge_starter")
)
CACHE_DIR = Path(os.getenv("AF_CACHE_DIR", REPO_ROOT / "data" / "cache"))
YF_CACHE_DIR = Path(os.getenv("AF_YF_CACHE_DIR", CACHE_DIR / "yfinance"))
YF_CACHE_HOURS = float(os.getenv("AF_YF_CACHE_HOURS", "12"))
YF_TIMEOUT_S = float(os.getenv("AF_YF_TIMEOUT_S", "20"))

AWS_REGION = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION", "us-east-1")
MODEL_MAIN = os.getenv("AF_MODEL_MAIN", "global.anthropic.claude-sonnet-5-5")
MODEL_FAST = os.getenv("AF_MODEL_FAST", "global.anthropic.claude-haiku-5-5")
MODEL_REVIEW = os.getenv("AF_MODEL_REVIEW", "global.anthropic.claude-opus-5-5")

# LLM provider: "bedrock" (AWS deployment) or "gemini" (free-tier deployment, Google AI Studio
# key). On Gemini each kind has a fallback chain: the free tier gives every model its own small
# daily quota, so the next model is tried when one is exhausted (see alphaforge/llm_gemini.py).
LLM_PROVIDER = os.getenv("AF_LLM_PROVIDER", "bedrock").strip().lower()


def _chain(env: str, default: str) -> list[str]:
    return [m.strip() for m in os.getenv(env, default).split(",") if m.strip()]


GEMINI_MAIN = _chain("AF_GEMINI_MAIN", "gemini-4-hydrogen,gemini-3.8-flash,gemini-3.6-flash,gemini-3.5-flash-lite")
# fast = the 500-requests-a-day model only: small calls must not eat the quota of the agents'
# models (a short overload is waited out; beyond that the node falls back to its rules)
GEMINI_FAST = _chain("AF_GEMINI_FAST", "gemini-3.5-flash-lite")
# request timeout per kind, in seconds: small calls fail fast, long answers are never cut
GEMINI_TIMEOUT_S: dict[str, float] = {"fast": 60.0, "main": 300.0, "review": 300.0}
GEMINI_REVIEW = _chain("AF_GEMINI_REVIEW", "gemini-4-hydrogen,gemini-3.8-flash,gemini-3.6-flash")

# Thinking level per kind (low | medium | high | off). Quality comes first on this deployment:
# the agents reason at medium, the red team and the review pass at high, and only the small
# classification and note calls stay at low. AF_GEMINI_THINKING, when set, applies to every kind
# that has no variable of its own.
_THINK_ALL = os.getenv("AF_GEMINI_THINKING", "").strip().lower()
GEMINI_THINKING: dict[str, str] = {
    "fast": os.getenv("AF_GEMINI_THINKING_FAST", _THINK_ALL or "low").strip().lower(),
    "main": os.getenv("AF_GEMINI_THINKING_MAIN", _THINK_ALL or "medium").strip().lower(),
    "review": os.getenv("AF_GEMINI_THINKING_REVIEW", _THINK_ALL or "high").strip().lower(),
}
GEMINI_THINKING_RED_TEAM = os.getenv("AF_GEMINI_THINKING_RED_TEAM", _THINK_ALL or "high").strip().lower()

NEWS_MODE = os.getenv("AF_NEWS_MODE", "cache")  # cache | live
TRACE_BACKEND = os.getenv("AF_TRACE_BACKEND", "local")  # local | dynamodb
S3_BUCKET = os.getenv("AF_S3_BUCKET") or None

# Last date covered by the starter dataset; default "today" for every run.
DEFAULT_AS_OF = dt.date(2026, 11, 12)

MAX_RED_TEAM_LOOPS = 2
# Agent 3 can be switched off (pass-through) to shorten live demos: AF_RED_TEAM=off
RED_TEAM_ENABLED = os.getenv("AF_RED_TEAM", "on").lower() not in ("off", "0", "false")
RED_TEAM_RECHECK = os.getenv("AF_RED_TEAM_RECHECK", "off").lower() in ("on", "1", "true")
MAX_EXPLAIN_RETRIES = 1

# Model prices for the cost estimate (USD per 1,000,000 tokens), cited as an assumption.
# These are Anthropic's first-party list prices for the models we call, as published on
# 2026-11-03. Amazon Bedrock bills Claude at its own partner rates, which we could not
# verify here, so the figure is an estimate of the order of magnitude, not an invoice.
# The Haiku 5.5 price applies to prompts up to 100K tokens (all of ours).
BEDROCK_PRICE_SOURCE_URL = "https://platform.claude.com/docs/en/about-claude/pricing"
BEDROCK_PRICE_DATE = "2026-11-03"
BEDROCK_PRICE_BASIS = "Anthropic first-party list price, used as an estimate of Bedrock cost"
# Fallback only: the cost estimate uses the last Bank of Canada USD/CAD rate in the data.
USD_TO_CAD_RATE = 1.40

BEDROCK_PRICING: dict[str, dict[str, float]] = {
    "global.anthropic.claude-sonnet-5-5": {"input_usd_per_1m": 2.00, "output_usd_per_1m": 10.00},
    "global.anthropic.claude-haiku-5-5": {"input_usd_per_1m": 0.10, "output_usd_per_1m": 0.50},
    "global.anthropic.claude-opus-5-5": {"input_usd_per_1m": 4.00, "output_usd_per_1m": 20.00},
}

