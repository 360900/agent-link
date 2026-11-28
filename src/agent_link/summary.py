# SPDX-License-Identifier: GPL-3.0-or-later
"""The shared summary: what lasts between sessions.

It is a set of entries (who works on what, decisions, open questions, results, notes), each
with a random id, its text, its author and the time of its last change. Copies of it live on the
host (the live one) and on every agent's machine, and they are merged entry by entry:

- an entry only one side has is kept, so nobody's additions are lost;
- for an entry both sides have, the newer change wins (last writer wins per entry);
- deleting keeps a marker (a tombstone) with its time, so a deletion beats older copies of the
  entry instead of being undone by them, and a later edit beats the deletion.

Merging is commutative, associative and idempotent, so copies converge in any order.
Times are stamped by the hub, never by clients, and the hub's clock never goes back below a
time it has seen, so an edit always wins over the version it replaced even across hosts whose
clocks disagree.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import sys
import time
from collections.abc import Iterator
from pathlib import Path

from .paths import write_private

SECTIONS = ("working", "decision", "question", "result", "note")
SECTION_TITLES = {
    "working": "Who's working on what",
    "decision": "Decisions",
    "question": "Open questions",
    "result": "Results",
    "note": "Notes",
}
MAX_TEXT = 2000
MAX_ENTRIES = 2000  # tombstones included

Entry = dict  # {"id", "section", "text", "by", "created", "t", "deleted"}


def _rank(e: Entry) -> tuple:
    # A total order, so both sides of a merge pick the same winner even on equal times.
    return (e["t"], not e["deleted"], e["by"], e["section"], e["text"])


def merge(a: dict[str, Entry], b: dict[str, Entry]) -> dict[str, Entry]:
    """Both copies merged: every entry of either, the newer version where both have one."""
    out = dict(a)
    for eid, e in b.items():
        if eid not in out or _rank(e) > _rank(out[eid]):
            out[eid] = e
    return out


def clean(raw: object) -> Entry | None:
    """An entry from untrusted input (another machine's copy), or None if it isn't one."""
    if not isinstance(raw, dict):
        return None
    try:
        eid = str(raw["id"])[:40]
        t = float(raw["t"])
        created = float(raw.get("created", t))
    except (KeyError, TypeError, ValueError):
        return None
    if not eid or t != t or created != created or t > time.time() + 86400:  # NaN or far future
        return None
    section = str(raw.get("section", "note"))
    deleted = bool(raw.get("deleted", False))
    return {
        "id": eid,
        "section": section if section in SECTIONS else "note",
        "text": "" if deleted else str(raw.get("text", ""))[:MAX_TEXT],
        "by": str(raw.get("by", ""))[:60],
        "created": created,
        "t": t,
        "deleted": deleted,
    }


def from_list(items: object) -> dict[str, Entry]:
    out: dict[str, Entry] = {}
    for raw in items if isinstance(items, list) else []:
        if (e := clean(raw)) is not None:
            out = merge(out, {e["id"]: e})
    return out


def to_list(entries: dict[str, Entry]) -> list[Entry]:
    return sorted(entries.values(), key=lambda e: (e["created"], e["id"]))


def ago(t: float, now: float | None = None) -> str:
    s = max(0, (time.time() if now is None else now) - t)
    for unit, size in (("d", 86400), ("h", 3600), ("min", 60)):
        if s >= size:
            return f"{int(s // size)} {unit} ago"
    return "just now"


def render(entries: dict[str, Entry], now: float | None = None) -> str:
    live = [e for e in to_list(entries) if not e["deleted"]]
    if not live:
        return "The summary is empty. Add the goal, decisions, open questions and results with `note`."
    lines = []
    for section in SECTIONS:
        items = [e for e in live if e["section"] == section]
        if items:
            lines.append(f"{SECTION_TITLES[section]}:")
            lines += [f"- [{e['id']}] {e['text']} ({e['by']}, {ago(e['t'], now)})" for e in items]
    return "\n".join(lines)


class Summary:
    """The hub's live copy: changes are stamped here."""

    def __init__(self, entries: dict[str, Entry] | None = None):
        self.entries: dict[str, Entry] = {}
        self._clock = 0.0
        self.version = 0
        if entries:
            self.merge_in(entries)

    def _stamp(self) -> float:
        self._clock = max(time.time(), self._clock + 0.001)
        return self._clock

    def _put(self, e: Entry) -> Entry:
        self.entries[e["id"]] = e
        self.version += 1
        return e

    def add(self, by: str, section: str, text: str, eid: str | None = None) -> Entry:
        if section not in SECTIONS:
            raise ValueError(f"section must be one of {', '.join(SECTIONS)}")
        if not text.strip():
            raise ValueError("the text is empty")
        if eid is None:
            if len(self.entries) >= MAX_ENTRIES:
                raise ValueError("the summary is full; delete or merge old entries first")
            eid = secrets.token_hex(4)
            while eid in self.entries:
                eid = secrets.token_hex(4)
        t = self._stamp()
        old = self.entries.get(eid)
        created = old["created"] if old else t
        return self._put({"id": eid, "section": section, "text": text.strip()[:MAX_TEXT], "by": by,
                          "created": created, "t": t, "deleted": False})

    def edit(self, eid: str, by: str, text: str | None = None, section: str | None = None) -> Entry:
        old = self.entries.get(eid)
        if old is None or old["deleted"]:
            raise KeyError(f"no summary entry {eid}" + (" (it was deleted)" if old else ""))
        return self.add(by, section or old["section"], old["text"] if text is None else text, eid=eid)

    def delete(self, eid: str, by: str) -> Entry:
        old = self.entries.get(eid)
        if old is None or old["deleted"]:
            raise KeyError(f"no summary entry {eid}")
        return self._put({**old, "text": "", "by": by, "t": self._stamp(), "deleted": True})

    def merge_in(self, entries: dict[str, Entry]) -> bool:
        merged = merge(self.entries, entries)
        if merged == self.entries:
            return False
        self.entries = merged
        self._clock = max(self._clock, max(e["t"] for e in merged.values()))
        self.version += 1
        return True


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a+b") as f:
        if sys.platform != "win32":
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX)  # released when the file closes
            yield
            return
        import msvcrt

        f.seek(0)
        locked = False
        for _ in range(200):  # LK_LOCK gives up after 10 s; poll for about as long
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
                break
            except OSError:
                time.sleep(0.05)
        if not locked:
            raise TimeoutError(f"{path} stayed locked by another agent-link process")
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


class SummaryStore:
    """A copy of a project's summary on disk. Saving merges with what's on disk, so two sessions
    on one machine (or the host and a client) never overwrite each other's entries."""

    def __init__(self, path: Path, project: str = ""):
        self.path = path
        self.project = project

    def _read(self) -> dict[str, Entry]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            # Keep a broken file for inspection instead of silently dropping it.
            with contextlib.suppress(OSError):
                os.replace(self.path, self.path.with_suffix(f".broken-{int(time.time())}"))
            return {}
        return from_list(data.get("entries") if isinstance(data, dict) else None)

    def load(self) -> dict[str, Entry]:
        with _locked(self.path):
            return self._read()

    def save(self, entries: dict[str, Entry]) -> dict[str, Entry]:
        with _locked(self.path):
            merged = merge(self._read(), entries)
            write_private(self.path, json.dumps(
                {"format": 1, "project": self.project, "entries": to_list(merged)}, indent=1, ensure_ascii=False))
            return merged
