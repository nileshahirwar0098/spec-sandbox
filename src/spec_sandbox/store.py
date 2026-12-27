"""What the sandbox keeps: records, the journal of writes, replies kept for repeated requests, faults."""

from __future__ import annotations

import copy
import json
import os
import time
from pathlib import Path


class Store:
    def __init__(self):
        self.tables: dict[str, dict[str, dict]] = {}
        self.serial: dict[str, int] = {}
        self.journal: list[dict] = []
        self.replays: dict[str, dict] = {}
        self.seq = 0
        self._seed: dict | None = None

    def rows(self, table: str) -> list[dict]:
        return sorted(self.tables.get(table, {}).values(), key=lambda row: row["seq"])

    def get(self, table: str, key) -> dict | None:
        return self.tables.get(table, {}).get(str(key))

    def put(self, table: str, key, data: dict, parents: dict | None = None) -> dict:
        rows = self.tables.setdefault(table, {})
        old = rows.get(str(key))
        if old is None:
            self.seq += 1
            old = rows[str(key)] = {"seq": self.seq, "parents": dict(parents or {})}
        old["data"] = data
        return old

    def drop(self, table: str, key) -> None:
        self.tables.get(table, {}).pop(str(key), None)

    def next_serial(self, table: str) -> int:
        self.serial[table] = self.serial.get(table, 0) + 1
        return self.serial[table]

    def mark_seed(self) -> None:
        self._seed = copy.deepcopy({"tables": self.tables, "serial": self.serial, "seq": self.seq})

    def reset(self) -> None:
        seed = copy.deepcopy(self._seed or {"tables": {}, "serial": {}, "seq": 0})
        self.tables, self.serial, self.seq = seed["tables"], seed["serial"], seed["seq"]
        self.journal, self.replays = [], {}

    def dump(self) -> dict:
        return {
            "tables": self.tables,
            "serial": self.serial,
            "seq": self.seq,
            "journal": self.journal,
            "replays": self.replays,
        }

    def save(self, path: str) -> None:
        target = Path(path)
        scratch = target.with_name(target.name + ".tmp")
        scratch.write_text(json.dumps(self.dump()), encoding="utf-8")
        os.replace(scratch, target)

    def read(self, path: str) -> None:
        kept = json.loads(Path(path).read_text(encoding="utf-8"))
        self.tables = kept.get("tables") or {}
        self.serial = kept.get("serial") or {}
        self.seq = int(kept.get("seq") or 0)
        self.journal = kept.get("journal") or []
        self.replays = kept.get("replays") or {}


class Faults:
    """Failures a test asks for, and a request limit."""

    FIELDS = {"status", "times", "method", "path", "after_write", "delay_ms", "retry_after", "body"}

    def __init__(self, clock=time.time):
        self.clock = clock
        self.rules: list[dict] = []
        self.limit: tuple[int, float] | None = None
        self.windows: dict[str, tuple[float, int]] = {}
        self._next = 1

    def add(self, rule: dict) -> dict:
        if not isinstance(rule, dict):
            raise ValueError("a fault is a JSON object")
        unknown = set(rule) - self.FIELDS
        if unknown:
            raise ValueError(f"unknown fault field: {', '.join(sorted(unknown))}")
        status = rule.get("status", None if rule.get("delay_ms") else 503)
        times = rule.get("times", 1)
        if status is not None and (not isinstance(status, int) or isinstance(status, bool) or not 200 <= status <= 599):
            raise ValueError("status must be an HTTP status")
        if status is None and rule.get("after_write"):
            raise ValueError("a fault after the write needs a status")
        if not isinstance(times, int) or isinstance(times, bool) or times < 1:
            raise ValueError("times must be 1 or more")
        kept = {
            "id": self._next,
            "status": status,
            "times": times,
            "method": str(rule["method"]).upper() if rule.get("method") else None,
            "path": rule.get("path"),
            "after_write": bool(rule.get("after_write")),
            "delay_ms": int(rule.get("delay_ms") or 0),
            "retry_after": rule.get("retry_after"),
            "body": rule.get("body"),
        }
        self._next += 1
        self.rules.append(kept)
        return kept

    def pick(self, method: str, path: str, template: str, operation_id: str, after_write: bool) -> dict | None:
        """The first fault that applies to this request. Using it counts against its times."""
        for rule in self.rules:
            if rule["after_write"] != after_write or rule["times"] < 1:
                continue
            if rule["method"] and rule["method"] != method:
                continue
            if rule["path"] and rule["path"] not in (path, template, operation_id):
                continue
            rule["times"] -= 1
            return rule
        return None

    def limited(self, who: str) -> int | None:
        """Seconds to wait when this caller is over the limit, else None. Counts the request."""
        if self.limit is None:
            return None
        most, seconds = self.limit
        now = self.clock()
        started, count = self.windows.get(who, (now, 0))
        if now - started >= seconds:
            started, count = now, 0
        if count >= most:
            self.windows[who] = (started, count)
            return max(1, int(started + seconds - now + 0.999))
        self.windows[who] = (started, count + 1)
        return None

    def live(self) -> list[dict]:
        return [rule for rule in self.rules if rule["times"] > 0]
