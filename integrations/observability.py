"""Small structured log helpers. Callers must pass metadata, never DM text or credentials."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any


def event_fingerprint(provider_id: str) -> str:
    """Return a stable, non-reversible short correlation ID for logs."""
    return hashlib.sha256(str(provider_id).encode("utf-8")).hexdigest()[:12]


def log_event(logger: logging.Logger, level: int, name: str, **fields: Any) -> None:
    record = {
        "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "event": name,
        **fields,
    }
    logger.log(level, json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str))
