"""Optional lightweight JSONL step telemetry for `scripts/nav/` (disabled by default)."""
from __future__ import annotations

import json
import pathlib
import time
from typing import Any


class NavTelemetry:
    """Writes step-level metrics to JSONL without saving unredacted full-screen images."""

    def __init__(
        self,
        out_path: str | pathlib.Path | None = None,
        *,
        enabled: bool = False,
    ) -> None:
        self.enabled = bool(enabled and out_path is not None)
        self.out_path = pathlib.Path(out_path) if out_path is not None else None
        if self.enabled and self.out_path is not None:
            self.out_path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, payload: dict[str, Any]) -> None:
        if not self.enabled or self.out_path is None:
            return
        entry = {"ts": round(time.time(), 3), **payload}
        try:
            with self.out_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass
