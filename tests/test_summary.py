# SPDX-License-Identifier: GPL-3.0-or-later
import itertools
import json
import random
import time

from agent_link.summary import Summary, SummaryStore, clean, from_list, merge, render


def entry(eid, text, t, by="a", deleted=False, section="note"):
    return {"id": eid, "section": section, "text": "" if deleted else text, "by": by,
            "created": 0.0, "t": float(t), "deleted": deleted}


def as_map(*entries):
    return {e["id"]: e for e in entries}


def test_additions_from_both_sides_are_kept():
    a = as_map(entry("1", "from a", 1))
    b = as_map(entry("2", "from b", 2))
    assert set(merge(a, b)) == set(merge(b, a)) == {"1", "2"}


def test_newer_edit_wins_per_entry():
    a = as_map(entry("1", "old", 1), entry("2", "a's newer", 5))
    b = as_map(entry("1", "new", 3), entry("2", "b's older", 4))
    m = merge(a, b)
    assert m["1"]["text"] == "new" and m["2"]["text"] == "a's newer"
    assert merge(b, a) == m


def test_deletion_is_explicit_and_ordered_by_time():
    alive = as_map(entry("1", "text", 1))
    gone = as_map(entry("1", "", 2, deleted=True))
    assert merge(alive, gone)["1"]["deleted"] and merge(gone, alive)["1"]["deleted"]
    edited_later = as_map(entry("1", "back", 3))
    assert merge(gone, edited_later)["1"]["text"] == "back"


def test_merge_is_a_semilattice():
    rnd = random.Random(7)
    copies = [as_map(*(entry(str(rnd.randrange(6)), f"v{rnd.randrange(3)}", rnd.randrange(4),
                             by=rnd.choice("ab"), deleted=rnd.random() < 0.2) for _ in range(5)))
              for _ in range(6)]
    for x, y, z in itertools.product(copies, repeat=3):
        assert merge(x, y) == merge(y, x)
        assert merge(merge(x, y), z) == merge(x, merge(y, z))
        assert merge(x, x) == x


def test_clean_rejects_junk():
    assert clean("nope") is None
    assert clean({"id": "x"}) is None
    assert clean({"id": "x", "t": "nan"}) is None
    assert clean({"id": "x", "t": time.time() + 10 * 86400}) is None
    e = clean({"id": "x", "t": 1, "section": "bogus", "text": "y" * 5000, "deleted": True})
    assert e["section"] == "note" and e["text"] == "" and e["deleted"]
    assert from_list([{"id": "x", "t": 1, "text": "a"}, 3, {"id": "x", "t": 2, "text": "b"}])["x"]["text"] == "b"


def test_hub_stamps_beat_what_they_replace_even_with_clock_skew():
    s = Summary(as_map(entry("1", "from a host whose clock is ahead", time.time() + 3600)))
    edited = s.edit("1", "bob", "edited here")
    assert edited["t"] > time.time() + 3600 - 1
    new = s.add("bob", "decision", "use httpx2")
    assert new["t"] > edited["t"]
    assert merge(as_map(entry("1", "stale copy", time.time() + 1800)), s.entries)["1"]["text"] == "edited here"


def test_summary_edit_delete_and_render():
    s = Summary()
    q = s.add("alice", "question", "sqlite or files?")
    s.add("bob", "decision", "files")
    s.delete(q["id"], "bob")
    text = render(s.entries)
    assert "Decisions:" in text and "files (bob" in text and "sqlite" not in text
    try:
        s.edit(q["id"], "alice", "again")
    except KeyError as exc:
        assert "deleted" in str(exc)
    else:
        raise AssertionError("edited a deleted entry")
    v = s.version
    assert not s.merge_in(dict(s.entries)) and s.version == v


def test_store_merges_instead_of_overwriting(tmp_path):
    path = tmp_path / "s.json"
    one, two = SummaryStore(path, "p"), SummaryStore(path, "p")
    one.save(as_map(entry("1", "one", 1)))
    two.save(as_map(entry("2", "two", 1)))  # a second session on the same machine
    assert set(one.load()) == {"1", "2"}
    assert json.loads(path.read_text())["project"] == "p"


def test_store_keeps_a_broken_file(tmp_path):
    path = tmp_path / "s.json"
    path.write_text("{broken")
    assert SummaryStore(path).load() == {}
    assert list(tmp_path.glob("s.broken-*"))


def test_file_names_are_safe_everywhere():
    from agent_link.paths import slug

    assert slug("github.com/friends/project") == "github.com_friends_project"
    assert slug("con") == "con_" and slug("LPT1.x") == "LPT1.x_" and slug("console") == "console"
    assert slug("../..") == "default" and slug("héllo wörld") == "h_llo_w_rld"
