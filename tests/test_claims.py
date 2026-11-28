# SPDX-License-Identifier: GPL-3.0-or-later
import pytest

from agent_link.claims import ClaimTable, covers, norm_item, overlaps


def test_norm_item():
    assert norm_item("./src//parser.py") == "src/parser.py"
    assert norm_item("docs/") == "docs"
    assert norm_item("src\\a.py") == "src/a.py"
    assert norm_item(".") == "."
    assert norm_item("") == "."
    assert norm_item("Task:  Release   Notes ") == "task:release notes"
    with pytest.raises(ValueError):
        norm_item("../elsewhere")
    with pytest.raises(ValueError):
        norm_item("task:")


def test_overlaps():
    assert overlaps("src", "src/parser.py")
    assert overlaps("src/parser.py", "src")
    assert overlaps(".", "anything/at/all")
    assert overlaps("SRC/Parser.py", "src/parser.py")  # case-insensitive file systems exist
    assert not overlaps("src", "srcx/a.py")
    assert not overlaps("src/a.py", "src/b.py")
    assert overlaps("task:docs", "task:docs")
    assert not overlaps("task:docs", "docs")
    assert not overlaps("task:docs", ".")
    assert covers("src", "src/a.py") and not covers("src/a.py", "src")


def test_conflict_names_holder_and_is_all_or_nothing():
    t = ClaimTable()
    assert t.claim("a", "alice", ["src/"], note="rewrite", now=0)["granted"] == ["src"]
    res = t.claim("b", "bob", ["README.md", "src/parser.py"], now=60)
    assert res["granted"] == []
    (c,) = res["conflicts"]
    assert (c["item"], c["holder"], c["their_item"], c["note"]) == ("src/parser.py", "alice", "src", "rewrite")
    assert c["minutes_left"] == 29.0
    assert [x["item"] for x in t.active(now=60)] == ["src"]  # README.md wasn't granted either
    assert t.claim("b", "bob", ["README.md"], now=60)["granted"] == ["README.md"]


def test_own_claims_never_conflict_and_renew():
    t = ClaimTable()
    t.claim("a", "alice", ["src"], minutes=10, now=0)
    assert t.claim("a", "alice", ["src/parser.py", "src"], minutes=10, now=300)["granted"] == ["src/parser.py", "src"]
    items = {c["item"]: c["expires"] for c in t.active(now=300)}
    assert items == {"src": 900, "src/parser.py": 900}


def test_expiry():
    t = ClaimTable()
    t.claim("a", "alice", ["task:docs"], minutes=1, now=0)
    assert t.claim("b", "bob", ["task:Docs"], now=59)["conflicts"]
    assert t.claim("b", "bob", ["task:docs"], now=61)["granted"] == ["task:docs"]


def test_minutes_are_bounded():
    t = ClaimTable()
    assert t.claim("a", "alice", ["x"], minutes=10_000, now=0)["minutes"] == 480
    assert t.claim("a", "alice", ["y"], minutes=0, now=0)["minutes"] == 1
    with pytest.raises(ValueError):
        t.claim("a", "alice", [], now=0)


def test_release():
    t = ClaimTable()
    t.claim("a", "alice", ["src/a.py", "src/b.py", "docs", "task:x"], now=0)
    t.claim("b", "bob", ["tests"], now=0)
    assert t.release("a", ["src"]) == ["src/a.py", "src/b.py"]  # a folder releases what's inside
    assert t.release("a", ["tests"]) == []  # not yours
    assert sorted(t.release("a")) == ["docs", "task:x"]
    assert [c["item"] for c in t.active(now=0)] == ["tests"]
    assert t.drop_session("b") == ["tests"]
