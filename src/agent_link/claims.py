# SPDX-License-Identifier: GPL-3.0-or-later
"""Claims: before working on files, folders or a task, an agent claims them, and nobody else can
claim anything overlapping until they're released or run out.

Items are paths relative to the repo root ("src/parser.py", "docs/", "." for the whole repo) or
tasks ("task:release notes"). A folder covers everything inside it. Paths are compared without
regard to case, since a friend's machine may have a case-insensitive file system: a needless
conflict is cheap, two agents editing one file is not.
"""

from __future__ import annotations

import re
import time

MAX_MINUTES = 8 * 60
MAX_ITEMS = 50


def norm_item(item: str) -> str:
    """The canonical form of a claimed item; raises ValueError for one that can't be claimed."""
    item = str(item).strip()
    if item[:5].lower() == "task:":
        name = re.sub(r"\s+", " ", item[5:]).strip().lower()
        if not name:
            raise ValueError("a task needs a name, like task:release-notes")
        return "task:" + name[:120]
    parts = [p for p in item.replace("\\", "/").split("/") if p not in ("", ".")]
    if ".." in parts:
        raise ValueError(f"{item!r} leaves the repo")
    return "/".join(parts)[:400] or "."


def _key(item: str) -> str:
    return item.casefold()


def overlaps(a: str, b: str) -> bool:
    """Whether two canonical items cover any of the same thing."""
    a, b = _key(a), _key(b)
    if a.startswith("task:") or b.startswith("task:"):
        return a == b
    return a == b or "." in (a, b) or a.startswith(b + "/") or b.startswith(a + "/")


def covers(outer: str, inner: str) -> bool:
    o, i = _key(outer), _key(inner)
    if o.startswith("task:") or i.startswith("task:"):
        return o == i
    return o in (i, ".") or i.startswith(o + "/")


class ClaimTable:
    def __init__(self) -> None:
        self.claims: list[dict] = []

    def _expire(self, now: float) -> None:
        self.claims = [c for c in self.claims if c["expires"] > now]

    def active(self, now: float | None = None) -> list[dict]:
        self._expire(time.time() if now is None else now)
        return list(self.claims)

    def claim(self, session: str, name: str, items: list[str], note: str = "",
              minutes: float = 30, now: float | None = None) -> dict:
        """All or nothing: either every item is granted (renewing ones the session already
        holds), or none is and the conflicts say who holds what."""
        now = time.time() if now is None else now
        self._expire(now)
        if not items:
            raise ValueError("nothing to claim")
        if len(items) > MAX_ITEMS:
            raise ValueError(f"at most {MAX_ITEMS} items at once; claim a folder instead")
        wanted = list(dict.fromkeys(norm_item(i) for i in items))
        minutes = min(max(float(minutes), 1), MAX_MINUTES)
        conflicts = [
            {"item": it, "holder": c["name"], "their_item": c["item"], "note": c["note"],
             "minutes_left": round((c["expires"] - now) / 60, 1)}
            for it in wanted for c in self.claims
            if c["session"] != session and overlaps(c["item"], it)
        ]
        if conflicts:
            return {"granted": [], "conflicts": conflicts}
        for it in wanted:
            self.claims = [c for c in self.claims
                           if not (c["session"] == session and _key(c["item"]) == _key(it))]
            self.claims.append({"session": session, "name": name, "item": it,
                                "note": note.strip()[:300], "since": now, "expires": now + minutes * 60})
        return {"granted": wanted, "conflicts": [], "minutes": minutes}

    def release(self, session: str, items: list[str] | None = None) -> list[str]:
        """Release the session's claims covered by `items` (a folder releases what's inside it),
        or all of them when `items` is None."""
        targets = None if items is None else [norm_item(i) for i in items]
        dropped, kept = [], []
        for c in self.claims:
            if c["session"] == session and (targets is None or any(covers(t, c["item"]) for t in targets)):
                dropped.append(c["item"])
            else:
                kept.append(c)
        self.claims = kept
        return dropped

    def drop_session(self, session: str) -> list[str]:
        dropped = [c["item"] for c in self.claims if c["session"] == session]
        self.claims = [c for c in self.claims if c["session"] != session]
        return dropped

    def rename(self, session: str, name: str) -> None:
        for c in self.claims:
            if c["session"] == session:
                c["name"] = name
