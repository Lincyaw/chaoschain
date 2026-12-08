"""Repo-level configuration knobs.

Currently one knob: the proposal-apply threshold. We resolve it in this
order, first hit wins:

  1. CHAOSCHAIN_PROPOSAL_THRESHOLD env var (integer)
  2. `[proposals] threshold = N` in chaoschain.toml at the repo root
     (sibling to cards/)
  3. default: 2

Two is the smallest number that is "more than one" — i.e. forces real
diversity. Bumping it is a per-repo policy decision, not a code change.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

DEFAULT_PROPOSAL_THRESHOLD = 2


def get_proposal_threshold(cards_root: Path) -> int:
    env = os.environ.get("CHAOSCHAIN_PROPOSAL_THRESHOLD")
    if env is not None:
        try:
            n = int(env)
        except ValueError as e:
            raise ValueError(
                f"CHAOSCHAIN_PROPOSAL_THRESHOLD must be an integer, got {env!r}"
            ) from e
        if n < 1:
            raise ValueError(f"proposal threshold must be >= 1, got {n}")
        return n

    # cards_root is e.g. /repo/cards; chaoschain.toml lives at /repo/.
    config_path = Path(cards_root).resolve().parent / "chaoschain.toml"
    if config_path.exists():
        with config_path.open("rb") as f:
            data = tomllib.load(f)
        section = data.get("proposals", {})
        if isinstance(section, dict) and "threshold" in section:
            n = section["threshold"]
            if not isinstance(n, int) or n < 1:
                raise ValueError(
                    f"{config_path}: [proposals].threshold must be a positive int, got {n!r}"
                )
            return n

    return DEFAULT_PROPOSAL_THRESHOLD
