"""Agency 1.0.0.Local orchestration, diagnostics, offline tutorial, team prompts, project memory, reviewed patch delivery, and optional distributed building blocks."""
import json
from pathlib import Path

from .engine import PlanError, Retry, Scope, Work, run

__version__ = "1.0.0"
__all__ = ["PlanError", "Retry", "Scope", "Work", "run", "sample"]


def sample() -> dict:
    """Load a fresh copy of the fictional support-form assignment."""
    return json.loads(Path(__file__).with_name("support-form.json").read_text(encoding="utf-8"))
