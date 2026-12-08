"""上次核对结果的持久化（JSON，原子写）。

按盘槽保存最近一次完整响应；复核接口永远重新取数，这里只作为
“凭上次结果复核”的对照基线。
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class ResultStore:
    def __init__(self, state_dir: str | os.PathLike[str]):
        self.state_dir = Path(state_dir)
        self.results_path = self.state_dir / "last_results.json"
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            # 目录不可写时退化为纯内存模式（/healthz 会体现状态）
            self._writable = False
        else:
            self._writable = os.access(self.state_dir, os.W_OK)

    @property
    def writable(self) -> bool:
        return getattr(self, "_writable", False)

    def _load_raw(self) -> dict[str, Any]:
        try:
            with open(self.results_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            pass
        return {}

    def _save_raw(self, data: dict[str, Any]) -> None:
        if not self.writable:
            return
        self.state_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".last_results.", suffix=".json", dir=self.state_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.results_path)
        except OSError:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def save(self, slot: str, response: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
        record = {"saved_at": _utc_now(), "slot": slot, "request": request, "response": response}
        data = self._load_raw()
        data[slot] = record
        self._save_raw(data)
        return record

    def load(self, slot: str) -> dict[str, Any] | None:
        return self._load_raw().get(slot)

    def latest(self) -> dict[str, Any] | None:
        data = self._load_raw()
        if not data:
            return None
        return max(data.values(), key=lambda rec: rec.get("saved_at", ""))

    def index(self) -> list[dict[str, Any]]:
        data = self._load_raw()
        return [
            {"slot": slot, "saved_at": rec.get("saved_at"), "pid": rec.get("request", {}).get("pid")}
            for slot, rec in sorted(data.items(), key=lambda kv: kv[1].get("saved_at", ""), reverse=True)
        ]
