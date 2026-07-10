"""Central configuration: paths, model, pricing."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

DB_PATH = Path(os.getenv("JOBSCOUT_DB", PROJECT_ROOT / "jobscout.db"))
CV_PATH = Path(os.getenv("JOBSCOUT_CV", PROJECT_ROOT / "profile" / "cv.md"))

MODEL = os.getenv("JOBSCOUT_MODEL", "claude-opus-4-8")

# "api" uses the Anthropic SDK (needs ANTHROPIC_API_KEY + credits).
# "cli" shells out to the local `claude` CLI and runs on a Claude subscription.
BACKEND = os.getenv("JOBSCOUT_BACKEND", "cli" if not os.getenv("ANTHROPIC_API_KEY") else "api")

# USD per 1M tokens — used for per-application cost tracking.
PRICING = {
    "claude-opus-4-8": {"input": 5.00, "output": 25.00},
    "claude-sonnet-5": {"input": 3.00, "output": 15.00},
    "claude-haiku-4-5": {"input": 1.00, "output": 5.00},
}


def load_cv() -> str:
    if not CV_PATH.exists():
        raise FileNotFoundError(
            f"CV not found at {CV_PATH}. Run: jobscout import-cv <path-to-pdf>"
        )
    return CV_PATH.read_text(encoding="utf-8")


def cost_usd(model: str, tokens_in: int, tokens_out: int) -> float:
    rates = PRICING.get(model, PRICING["claude-opus-4-8"])
    return tokens_in / 1e6 * rates["input"] + tokens_out / 1e6 * rates["output"]
