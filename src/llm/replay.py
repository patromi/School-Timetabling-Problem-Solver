"""Replay cache for LLM-generated heuristics.

Path: generated/replay/seed_{seed}_{instance_id}_{variant}_{model}.jsonl
(under $LLM_DATA_DIR/replay instead when set, see src.llm.pool)
Each line: {"trigger_idx", "candidate_idx", "h_id", "code"}

On a re-run with the same seed, instance, prompt variant and model,
pool.maybe_generate reads from this file instead of calling the LLM.  The
variant and model are part of the key so that runs of different prompt
variants (EXP-L2) or models never replay each other's heuristics.  Loaded
heuristics are marked source="llm_replay" in their Heuristic object so they
are distinguishable in logs and run summaries.
"""

import json
import os
import re
from pathlib import Path
from typing import Any

from src.llm.filelock import append_line

_REPLAY_DIR = Path("generated/replay")


def _safe(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", text)


def _replay_dir() -> Path:
    """$LLM_DATA_DIR/replay when set (one directory per experiment, see
    src.llm.pool), else generated/replay."""
    base = os.environ.get("LLM_DATA_DIR")
    return Path(base) / "replay" if base else _REPLAY_DIR


def _replay_path(seed: int, instance_id: str, variant: str, model: str) -> Path:
    return (
        _replay_dir()
        / f"seed_{seed}_{_safe(instance_id)}_{_safe(variant)}_{_safe(model)}.jsonl"
    )


def load(
    seed: int, instance_id: str, *, variant: str, model: str
) -> list[dict[str, Any]]:
    """Return all replay entries for the key, sorted by (trigger_idx, candidate_idx)."""
    path = _replay_path(seed, instance_id, variant, model)
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return sorted(entries, key=lambda e: (e["trigger_idx"], e["candidate_idx"]))


def save_entry(
    seed: int,
    instance_id: str,
    trigger_idx: int,
    candidate_idx: int,
    h_id: str,
    code: str,
    *,
    variant: str,
    model: str,
    sample_idx: int | None = None,
) -> None:
    """Append one validated heuristic to the replay file. `sample_idx` (the
    candidate's index among the LLM samples) fixes its validation seed."""
    entry: dict[str, object] = {
        "trigger_idx": trigger_idx,
        "candidate_idx": candidate_idx,
        "h_id": h_id,
        "code": code,
    }
    if sample_idx is not None:
        entry["sample_idx"] = sample_idx
    append_line(
        _replay_path(seed, instance_id, variant, model),
        json.dumps(entry, ensure_ascii=False),
    )


def has_trigger(
    seed: int, instance_id: str, trigger_idx: int, *, variant: str, model: str
) -> bool:
    """Return True if the replay file contains at least one entry for trigger_idx."""
    entries = load(seed, instance_id, variant=variant, model=model)
    return any(e["trigger_idx"] == trigger_idx for e in entries)
