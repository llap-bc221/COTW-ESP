"""记录体重评分和毛皮数据最近一次读取结果。"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import DATA_STATUS_PATH

DATA_STATUS_SCHEMA = 1


def load_data_status(path: str | Path = DATA_STATUS_PATH) -> dict[str, dict[str, Any]]:
    target = Path(path)
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        print(f"读取数据状态失败：{exc}", file=sys.stderr)
        return {}
    if not isinstance(data, dict) or data.get("schema") != DATA_STATUS_SCHEMA:
        return {}
    sources = data.get("sources")
    if not isinstance(sources, dict):
        return {}
    return {
        kind: entry
        for kind, entry in sources.items()
        if kind in {"fur", "scoring", "antler"} and isinstance(entry, dict)
    }


def record_data_status(
    kind: str,
    *,
    ok: bool,
    rows: int = 0,
    error: str = "",
    game_version: str = "",
    archives_version: str = "",
    path: str | Path = DATA_STATUS_PATH,
) -> None:
    if kind not in {"fur", "scoring", "antler"}:
        raise ValueError(f"未知数据类型：{kind}")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    sources = load_data_status(target)
    sources[kind] = {
        "ok": bool(ok),
        "rows": int(rows),
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "game_version": game_version,
        "archives_version": archives_version,
        "error": error if not ok else "",
    }
    payload = {"schema": DATA_STATUS_SCHEMA, "sources": sources}
    temporary = target.with_name(f".data_status-{os.getpid()}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(temporary, target)
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise
