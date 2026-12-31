from __future__ import annotations

import os
from dataclasses import dataclass, fields
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Limits:
    """How much bad data one file may hold before the whole file is refused. Shares run from 0 to 1."""

    max_file_mb: int = 130  # largest size tested: 127 MB, 357,000 isolates, about 2 GB of memory
    max_blank_id_share: float = 0.01
    max_unreadable_date_share: float = 0.05
    max_unknown_ast_share: float = 0.05
    max_row_drop: float = 0.20  # hold a file this much smaller than the last accepted one


def load(path: Path | None = None) -> dict:
    cfg = yaml.safe_load((path or ROOT / "configs" / "amr.yaml").read_text(encoding="utf-8"))
    if os.environ.get("AMR_WAREHOUSE"):  # lets tests point the app at a temporary warehouse
        cfg["warehouse"] = os.environ["AMR_WAREHOUSE"]
    unknown = set(cfg.get("limits") or {}) - {f.name for f in fields(Limits)}
    if unknown:
        raise ValueError(f"configs/amr.yaml: unknown limits {sorted(unknown)}")
    cfg["limits"] = Limits(**(cfg.get("limits") or {}))
    return cfg
