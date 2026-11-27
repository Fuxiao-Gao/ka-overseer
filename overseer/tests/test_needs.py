# overseer/tests/test_needs.py
import inspect
import json
import time

import pytest

import needs as N
import ovsr
import render as V
import state as S

T0 = "2026-10-01T20:00:00Z"
T1 = "2026-10-01T21:00:00Z"
T2 = "2026-10-01T22:00:00Z"
BASE = V.PR_URL.format(n="")
SCRIPT = "<script>alert(1)</script>"


# ---- the store ----

def test_add_gives_short_ids_and_an_open_item():
    items = []
    a = N.add(items, "4101", "Post the comment on #4101?", T0, title="Sample topic", rec="Post it", why="The draft is approved",
              word="post 4101", clock="2026-10-02T17:00:00Z", links=[4111])
    b = N.add(items, "Cluster 1 upgrade", "Start the upgrade?", T1)
    assert (a["id"], b["id"]) == ("n1", "n2")
    assert a == {"id": "n1", "group": 4101, "group_title": "Sample topic", "ask": "Post the comment on #4101?",
                 "recommendation": "Post it", "why": "The draft is approved", "word": "post 4101",
                 "clock": "2026-10-02T17:00:00Z", "links": [4111], "kind": None, "tldr": None, "detail": None,
                 "status": "open", "opened": T0, "closed": None, "note": None}
    assert b["group"] == "Cluster 1 upgrade" and b["links"] == [] and b["clock"] is None


def test_a_number_group_is_an_integer_and_text_stays_text():
    assert N.group_key("4101") == 4101 and N.group_key("#4101") == 4101 and N.group_key(4101) == 4101
    assert N.group_key("Cluster 1 upgrade") == "Cluster 1 upgrade" and N.group_key("v0.18") == "v0.18"
    for text in ("0", "#0", "007", "²", "١٢", "#", ""):           # not a PR number: no link to /pull/0, no crash
        assert N.group_key(text) == text


def test_save_and_load_keep_every_item(tmp_path):
    path = tmp_path / "needs.json"
    assert N.load(path) == []                       # no file yet: no items
    items = []
    N.add(items, 5, "one", T0)
    N.add(items, "topic", "two", T1)
    N.save(items, path)
    assert N.load(path) == items
    assert not list(tmp_path.glob(".needs.json*"))    # the temporary file of the atomic write is gone


def test_done_closes_an_item_and_keeps_it_in_the_file():
    items = []
    N.add(items, 5, "one", T0)
    item = N.done(items, "n1", T1, note="approved in chat")
    assert item["status"] == "done" and item["closed"] == T1 and item["note"] == "approved in chat"
    assert len(items) == 1
    assert N.done(items, "n1", T2) is None          # already closed
    assert N.done(items, "n9", T2) is None          # no such item
    assert items[0]["closed"] == T1


def test_a_done_item_keeps_its_id_out_of_use():
    items = []
    N.add(items, 5, "one", T0)
    N.done(items, "n1", T1)
    assert N.add(items, 5, "two", T2)["id"] == "n2"


def test_drop_removes_the_item():
    items = []
    N.add(items, 5, "one", T0)
    N.add(items, 5, "two", T1)
    assert N.drop(items, "n1") is True
    assert [i["id"] for i in items] == ["n2"]
    assert N.drop(items, "n1") is False


@pytest.mark.parametrize("text", ["[{\"id\": \"n1\"", "", "{\"n1\": {}}", "[1, 2]"])
def test_a_bad_file_is_an_error_not_an_empty_list(tmp_path, text):
    path = tmp_path / "needs.json"
    path.write_text(text)
    with pytest.raises(N.NeedsError) as err:
        N.load(path)
    assert str(path) in str(err.value) and "Repair the file" in str(err.value)
    assert path.read_text() == text                 # the file stays as it is
    assert N.read(path) == ([], str(err.value))     # the page gets the error text


def test_a_file_that_cannot_be_read_is_the_same_error(tmp_path):
    path = tmp_path / "needs.json"
    path.mkdir()                                    # a folder, not a file
    with pytest.raises(N.NeedsError) as err:
        N.load(path)
    assert "cannot be read" in str(err.value)
    assert N.read(path) == ([], str(err.value))


def test_only_a_full_iso_time_is_a_deadline_with_a_known_time():
    assert N.clock_time("2026-10-02T17:00:00Z") == 1790960400
    assert N.clock_time("2026-10-02T13:00:00-04:00") == 1790960400
    assert N.clock_time("2026-10-02T17:00") is not None            # no zone: local time
    # a date with no time would show "late" one day early in a zone west of UTC; an hour with no minutes breaks in the browser
    for text in ("2026-10-02", "2026-10-02T17", "2026-13-40T17:00:00Z", "2026-10-02T17:00 or later", "Friday", "", None, 5):
        assert N.clock_time(text) is None, text


def test_the_earliest_deadline_is_first_and_a_late_one_is_not_below_a_far_one():
    items = []
    N.add(items, 1, "far deadline, oldest item", T0, clock="2026-10-09T17:00:00Z")
    N.add(items, "topic", "text clock", T0, clock="Friday")
    N.add(items, 2, "old item, no clock", T0)
    N.add(items, 2, "late deadline, newest item", T2, clock="2026-09-30T17:00:00Z")
    N.add(items, 3, "no clock", T1)
    got = N.groups(items)
    assert [(key, [i["ask"] for i in rows]) for key, _, rows in got] == [
        (2, ["late deadline, newest item", "old item, no clock"]),      # in a group, the item with a clock is first
        (1, ["far deadline, oldest item"]),
        ("topic", ["text clock"]),                                      # a text clock has no known time
        (3, ["no clock"])]


def test_groups_put_a_clock_first_then_the_oldest_item():
    items = []
    N.add(items, "old topic", "oldest", T0)
    N.add(items, 7, "newer, no clock", T1)
    N.add(items, 9, "newest, with a clock", T2, title="Nine", clock="Friday")
    N.add(items, "7", "second item of 7", T2)
    N.add(items, 8, "closed", T0)
    N.done(items, "n5", T1)
    got = N.groups(items)
    assert [(key, title, [i["ask"] for i in rows]) for key, title, rows in got] == [
        (9, "Nine", ["newest, with a clock"]),
        ("old topic", None, ["oldest"]),
        (7, None, ["newer, no clock", "second item of 7"])]


# ---- the commands ----

def setup(tmp_path, monkeypatch):
    d = tmp_path / "overseer"
    d.mkdir()
    monkeypatch.setattr(ovsr, "notify", lambda title, text: None)
    return d


def test_need_add_prints_the_id_saves_and_renders(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    assert ovsr.main(["--dir", str(d), "need", "add", "--group", "4101", "--title", "Sample topic", "--ask", "Post the comment?",
                      "--rec", "Post it", "--why", "The draft is approved", "--word", "post 4101",
                      "--clock", "2026-10-02T17:00:00Z", "--link", "4111", "4112", "--link", "4113"]) == 0
    assert capsys.readouterr().out == "n1\n"
    assert ovsr.main(["--dir", str(d), "need", "add", "--group", "Cluster 1 upgrade", "--ask", "Start the upgrade?"]) == 0
    assert capsys.readouterr().out == "n2\n"
    first, second = json.loads((d / "needs.json").read_text())
    assert first["group"] == 4101 and first["group_title"] == "Sample topic" and first["links"] == [4111, 4112, 4113]
    assert first["recommendation"] == "Post it" and first["word"] == "post 4101" and first["status"] == "open"
    assert second["group"] == "Cluster 1 upgrade" and second["recommendation"] is None
    html = (d / "dashboard.html").read_text()
    assert "<title>Overseer (2)</title>" in html and "Post the comment?" in html and "Start the upgrade?" in html


def test_need_done_closes_the_item_and_the_page_drops_it(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    ovsr.main(["--dir", str(d), "need", "add", "--group", "5", "--ask", "Merge it?"])
    assert ovsr.main(["--dir", str(d), "need", "done", "n1", "--note", "he said yes"]) == 0
    item = json.loads((d / "needs.json").read_text())[0]
    assert item["status"] == "done" and item["note"] == "he said yes" and item["closed"]
    html = (d / "dashboard.html").read_text()
    assert "Merge it?" not in html and "Nothing needs you now." in html and "<title>Overseer (0)</title>" in html
    capsys.readouterr()
    assert ovsr.main(["--dir", str(d), "need", "done", "n1"]) == 1      # not open any more
    assert "n1" in capsys.readouterr().err


def test_need_drop_removes_the_item(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    ovsr.main(["--dir", str(d), "need", "add", "--group", "5", "--ask", "A mistake"])
    ovsr.main(["--dir", str(d), "need", "add", "--group", "5", "--ask", "Merge it?"])
    assert ovsr.main(["--dir", str(d), "need", "drop", "n1"]) == 0
    assert [i["id"] for i in json.loads((d / "needs.json").read_text())] == ["n2"]
    assert "A mistake" not in (d / "dashboard.html").read_text()
    assert ovsr.main(["--dir", str(d), "need", "drop", "n1"]) == 1


def test_need_list_is_plain_text_with_the_full_url_of_each_number_group(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    assert ovsr.main(["--dir", str(d), "need", "list"]) == 0
    assert capsys.readouterr().out == "Nothing needs you now.\n"
    ovsr.main(["--dir", str(d), "need", "add", "--group", "Cluster 1 upgrade", "--ask", "Start the upgrade?"])
    ovsr.main(["--dir", str(d), "need", "add", "--group", "4101", "--title", "Sample topic", "--ask", "Post the comment?",
               "--rec", "Post it", "--why", "The draft is approved", "--word", "post 4101", "--clock", "Friday", "--link", "4111"])
    ovsr.main(["--dir", str(d), "need", "add", "--group", "4101", "--ask", "Ask for a review?"])
    ovsr.main(["--dir", str(d), "need", "add", "--group", "8", "--ask", "Closed already"])
    ovsr.main(["--dir", str(d), "need", "done", "n4"])
    capsys.readouterr()
    assert ovsr.main(["--dir", str(d), "need", "list"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"#4101 Sample topic - {BASE}4101",
        f"  n2  Post the comment? | rec: Post it | why: The draft is approved | type to approve: post 4101 | deadline: Friday"
        f" | see: {BASE}4111",
        "  n3  Ask for a review?",
        "Cluster 1 upgrade",
        "  n1  Start the upgrade?"]


def test_need_list_gives_a_url_for_each_number_in_a_text_and_the_deadline_in_local_time(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        ovsr.main(["--dir", str(d), "need", "add", "--group", "4101", "--ask", "Post on #4101 after #4100 merges?",
                   "--why", "See #4111 and #4100", "--clock", "2026-10-02T17:00:00Z", "--link", "4111"])
        capsys.readouterr()
        assert ovsr.main(["--dir", str(d), "need", "list"]) == 0
        assert capsys.readouterr().out.splitlines() == [
            f"#4101 - {BASE}4101",
            f"  n1  Post on #4101 after #4100 merges? | why: See #4111 and #4100 | deadline: Fri Oct 02 13:00 EDT"
            f" | see: {BASE}4111 {BASE}4100"]
    finally:
        monkeypatch.undo()
        time.tzset()


def test_need_add_refuses_an_empty_group(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    assert ovsr.main(["--dir", str(d), "need", "add", "--group", " ", "--ask", "x"]) == 2
    out = capsys.readouterr()
    assert out.out == "" and "--group" in out.err
    assert not (d / "needs.json").exists()


@pytest.mark.parametrize("field, value", [("links", 5), ("opened", 5)])
def test_a_wrong_value_in_the_file_does_not_stop_the_tick_or_the_page(tmp_path, monkeypatch, capsys, field, value):
    d = setup(tmp_path, monkeypatch)
    items = []
    N.add(items, 5, "one", T0)
    N.add(items, 5, "two", T1)[field] = value
    N.save(items, d / "needs.json")
    assert ovsr.main(["--dir", str(d), "tick", "--no-gh"]) == 0
    assert "actions" in json.loads(capsys.readouterr().out)               # the tick still prints its JSON
    html = (d / "dashboard.html").read_text()
    assert "<title>Overseer (!)</title>" in html and "The page cannot show needs.json" in html
    assert "Nothing needs you now." not in html and "<h2>Sessions</h2>" in html


def test_a_bad_needs_file_stops_the_need_commands_and_loses_nothing(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    bad = '[{"id": "n1", "ask": "half a file'
    (d / "needs.json").write_text(bad)
    for args in (["add", "--group", "5", "--ask", "x"], ["done", "n1"], ["drop", "n1"], ["list"]):
        assert ovsr.main(["--dir", str(d), "need"] + args) == 2
        out = capsys.readouterr()
        assert out.out == "" and "needs.json is not valid JSON" in out.err
    assert (d / "needs.json").read_text() == bad
    # the other commands still work, and the page shows the error, not an empty list
    assert ovsr.main(["--dir", str(d), "sent", "PING", "worker-1"]) == 0
    html = (d / "dashboard.html").read_text()
    assert "needs.json is not valid JSON" in html and "Nothing needs you now." not in html
    assert "<title>Overseer (!)</title>" in html


# ---- the page ----

def needs():
    items = []
    N.add(items, "Cluster 1 upgrade", "Start the upgrade?", T0)
    N.add(items, 4101, "Post the comment?", T1, title="Sample topic", rec="Post it", why="The draft is approved",
          word="post 4101", clock="2026-10-02T17:00:00Z", links=[4111])
    N.add(items, 4101, "Ask for a review after #4100 merges?", T2, clock="after the release")
    N.add(items, 8, "Closed already", T0)
    N.done(items, "n4", T1)
    return items


def test_the_page_opens_with_the_open_items_and_counts_them():
    html = V.render(S.empty_state(), None, T2, needs())
    assert "<title>Overseer (3)</title>" in html and "<h1>Needs you (3)</h1>" in html
    assert 'http-equiv="refresh" content="60"' in html
    assert html.count('<details class="need"') == 3 and '<details class="need" data-need="n1">' in html
    assert "<h2>Other items (3)</h2>" in html                              # items with no kind are one section
    for text in ("Start the upgrade?", "Post the comment?", "Post it", "The draft is approved", "<code>post 4101</code>"):
        assert text in html
    assert "Closed already" not in html                                    # done items are not on the page
    assert f'<span class="muted"><span data-ts="{T1}">{T1}</span> · n2</span></summary>' in html   # the age, computed client-side


def test_items_are_grouped_and_a_number_group_is_a_link():
    html = V.render(S.empty_state(), None, T2, needs())
    assert html.count(f'<span class="muted"><a href="{BASE}4101">#4101</a></span>') == 2          # a closed row has the short group only
    assert html.count("Sample topic") == 1 and "<dt>Topic</dt><dd>Sample topic</dd>" in html       # the title is in the open row of its item
    assert '<span class="muted">Cluster 1 upgrade</span>' in html
    assert html.index("Post the comment?") < html.index("Ask for a review") < html.index("Start the upgrade?")
    assert f'<dt>See</dt><dd><a href="{BASE}4111">#4111</a></dd>' in html   # the other numbers of an item
    assert f'<a href="{BASE}4100">#4100</a>' in html                       # a number inside a text


def test_a_group_with_a_clock_is_first_then_the_oldest_item():
    items = []
    N.add(items, "oldest topic", "first asked", T0)
    N.add(items, 7, "second asked", T1)
    N.add(items, 9, "last asked, with a clock", T2, clock="Friday")
    html = V.render(S.empty_state(), None, T2, items)
    assert html.index("last asked, with a clock") < html.index("first asked") < html.index("second asked")


def test_a_time_clock_counts_down_and_a_text_clock_shows_its_text():
    html = V.render(S.empty_state(), None, T2, needs())
    assert '<span data-ts="2026-10-02T17:00:00Z" data-stale="1">' in html
    assert '<span class="clock">after the release</span>' in html
    # a date with no time is text: the browser would read it as midnight UTC and show "late" one day early
    item = dict(N.add([], 5, "x", T0), clock="2026-10-02")
    assert '<span class="clock">2026-10-02</span>' in V.render(S.empty_state(), None, T2, [item])


def test_no_open_item_shows_one_line():
    for items in ([], [dict(N.add([], 5, "Closed", T0), status="done")]):
        html = V.render(S.empty_state(), None, T0, items)
        assert "Nothing needs you now." in html and "<title>Overseer (0)</title>" in html
        assert '<div class="needs">' not in html and 'class="need"' not in html


def test_everything_else_is_inside_one_closed_details_block():
    s = S.empty_state()
    S.session(s, "worker-1").update(role="task", status="working")
    S.add_attention(s, "worker-1", "waiting-human", 5, "old attention item", T0)
    html = V.render(s, None, T0, needs())
    start = html.index('<details id="state"><summary>State (sessions, PRs, worktrees)')
    end = html.index("</details>", start)
    assert html.count('<details id="state"') == 1 and "<details open" not in html and " open>" not in html
    assert html.index("<h1>Needs you") < html.index("Start the upgrade?") < start
    for old in ('class="attention red"', "old attention item", "<h2>Sessions</h2>", "<h2>PRs</h2>", "<h2>Worktrees</h2>"):
        assert start < html.index(old) < end, old
    assert "sessionStorage" in html                                         # an opened block stays open across the refresh


def test_the_closed_block_does_not_hide_rows_that_wait_on_the_human():
    plain = "<summary>State (sessions, PRs, worktrees)</summary>"
    s = S.empty_state()
    assert plain in V.render(s, None, T0, [])                               # nothing waits: the plain summary
    S.add_attention(s, "worker-1", "gone-question", None, "a note, not a wait", T0)
    html = V.render(s, None, T0, [])
    assert plain in html and "Nothing needs you now." in html               # a note does not count
    S.add_attention(s, "worker-1", "waiting-human", 5, "approve the text", T0)
    html = V.render(s, None, T0, [])
    assert '<summary>State (sessions, PRs, worktrees) · <span class="s-bad">⚑ 1 row waits on you</span></summary>' in html
    assert "Nothing needs you now." not in html                             # no all-clear line while a row waits
    assert "No items in this list. 1 row waits on you in the State block below." in html
    S.add_attention(s, "worker-2", "lgtm-wanted", 6, "ready for lgtm", T0)
    html = V.render(s, None, T0, needs())
    assert "⚑ 2 rows wait on you</span></summary>" in html and "No items in this list." not in html


def test_every_text_field_is_escaped():
    fields = ("group", "group_title", "ask", "recommendation", "why", "word", "clock", "id", "tldr", "detail")
    item = dict(N.add([], "x", "x", T0), **{f: f"{f} {SCRIPT}" for f in fields})
    html = V.render(S.empty_state(), None, T0, [item])
    assert "<script>alert" not in html
    for f in fields:
        assert f"{f} &lt;script&gt;alert(1)&lt;/script&gt;" in html, f
    # values that go into an attribute cannot end the attribute
    item = dict(N.add([], 5, "x", T0), links=[f'"\'>{SCRIPT}'], opened=f'"\'>{SCRIPT}', clock=f'2026-10-02T17:00:00Z"\'>{SCRIPT}')
    html = V.render(S.empty_state(), None, T0, [item])
    assert "<script>alert" not in html and html.count("&quot;&#x27;&gt;&lt;script&gt;") >= 4


def test_a_bad_needs_file_shows_on_the_page():
    html = V.render(S.empty_state(), None, T0, [], f"needs.json is not valid JSON {SCRIPT}")
    assert "needs.json is not valid JSON &lt;script&gt;" in html and "<script>alert" not in html
    assert "Nothing needs you now." not in html and "<title>Overseer (!)</title>" in html


def test_render_cli_reads_the_needs_file(tmp_path):
    S.save_state(S.empty_state(), tmp_path / "state.json")
    N.save(needs(), tmp_path / "needs.json")
    V.main(["--state", str(tmp_path / "state.json"), "--roster", str(tmp_path / "none.json"),
            "--needs", str(tmp_path / "needs.json"), "--out", str(tmp_path / "d.html")])
    assert "<title>Overseer (3)</title>" in (tmp_path / "d.html").read_text()


def test_the_pr_group_function_is_defined_once():
    assert inspect.getsource(V).count("def _group(") == 1


def test_each_change_of_the_list_reloads_the_window_and_a_read_does_not(tmp_path, monkeypatch, capsys):
    """Rule 53: the event is a change of the action items. add, done and drop reload the page's window
    after the page is written; `need list` and a failed done do not change the list, but the page is
    written again in each case, so a reload there is harmless and only the read is held to zero."""
    d = setup(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(ovsr, "reload_window", lambda p: calls.append((d / "dashboard.html").read_text()))
    ovsr.main(["--dir", str(d), "need", "add", "--group", "5", "--ask", "Merge it?"])
    assert len(calls) == 1 and "Merge it?" in calls[0]          # the page was written before the reload
    ovsr.main(["--dir", str(d), "need", "list"])
    assert len(calls) == 1
    ovsr.main(["--dir", str(d), "need", "done", "n1"])
    assert len(calls) == 2 and "Merge it?" not in calls[1]
    ovsr.main(["--dir", str(d), "need", "add", "--group", "6", "--ask", "Close it?"])
    ovsr.main(["--dir", str(d), "need", "drop", "n2"])
    assert len(calls) == 4


# ---- rows that open, and the kinds ----

def kinds():
    items = []
    N.add(items, 5, "An old item with no kind?", T0)
    N.add(items, 4112, "Send the two texts in the chat.", T1, kind="hands", tldr="Send two texts",
          detail="Hi <name>,\n\nline two & more")
    N.add(items, 4120, "Take the four points of the review?", T2, kind="design", tldr="4120: four design points", word="4120: all four")
    return items


def test_a_closed_row_shows_the_tldr_and_the_open_row_has_each_field():
    html = V.render(S.empty_state(), None, T2, kinds())
    row = html[html.index('<details class="need" data-need="n3">'):]
    row = row[:row.index("</details>")]
    summary, body = row.split("</summary>")
    assert '<span class="tldr">4120: four design points</span>' in summary and "<code>4120: all four</code>" in summary
    assert "Take the four points" not in summary                             # the ask is in the open row only
    assert "<dt>Ask</dt><dd>Take the four points of the review?</dd>" in body
    assert "<dt>Type to approve</dt><dd><code>4120: all four</code></dd>" in body
    assert "<dt>Recommendation</dt>" not in body                             # an empty field has no line
    # an item with no tldr shows its ask in the closed row
    assert '<span class="tldr">An old item with no kind?</span>' in html


def test_the_text_of_an_item_is_in_the_open_row_with_a_copy_button():
    html = V.render(S.empty_state(), None, T2, kinds())
    assert ('<dt>Text</dt><dd><button type="button" class="copy">Copy</button>'
            "<pre>Hi &lt;name&gt;,\n\nline two &amp; more</pre></dd>") in html
    assert html.count('class="copy"') == 1 and "navigator.clipboard.writeText" in html
    assert "needs-open" in html                                               # an opened row stays open across the refresh


def test_design_questions_are_first_then_the_steps_of_the_human_then_the_other_items():
    html = V.render(S.empty_state(), None, T2, kinds())
    order = [html.index(text) for text in ("<h2>Design questions (1)</h2>", "4120: four design points",
                                           "<h2>Only you can do (1)</h2>", "Send two texts",
                                           "<h2>Other items (1)</h2>", "An old item with no kind?")]
    assert order == sorted(order)
    assert "<h1>Needs you (3)</h1>" in html
    # a kind that the page does not know is in the last section; a kind with no open item has no heading
    item = dict(N.add([], 5, "x", T0), kind="surprise")
    html = V.render(S.empty_state(), None, T2, [item])
    assert "<h2>Other items (1)</h2>" in html and "Design questions" not in html and "Only you can do" not in html


def test_a_group_in_two_sections_keeps_its_title_in_the_list_and_a_done_item_is_not_on_the_page(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    ovsr.main(["--dir", str(d), "need", "add", "--group", "7", "--title", "The relay", "--ask", "A step of yours.", "--kind", "hands"])
    ovsr.main(["--dir", str(d), "need", "add", "--group", "7", "--ask", "A design question?", "--kind", "design"])
    ovsr.main(["--dir", str(d), "need", "add", "--group", "8", "--ask", "Done long ago", "--tldr", "old one"])
    ovsr.main(["--dir", str(d), "need", "done", "n3", "--note", "a note <b>"])
    capsys.readouterr()
    ovsr.main(["--dir", str(d), "need", "list"])
    assert capsys.readouterr().out.splitlines() == [
        "== Design questions ==", f"#7 The relay - {BASE}7", "  n2  A design question?",
        "== Only you can do ==", f"#7 The relay - {BASE}7", "  n1  A step of yours."]
    html = (d / "dashboard.html").read_text()
    assert "old one" not in html and "Done long ago" not in html and "a note" not in html


def test_need_add_takes_the_kind_the_tldr_and_a_text_file(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    text = tmp_path / "reply.txt"
    text.write_text("Thank you.\nLine two.\n")
    assert ovsr.main(["--dir", str(d), "need", "add", "--group", "7", "--ask", "Send it?", "--kind", "hands",
                      "--tldr", "Send the reply", "--detail-file", str(text)]) == 0
    item = json.loads((d / "needs.json").read_text())[0]
    assert (item["kind"], item["tldr"], item["detail"]) == ("hands", "Send the reply", "Thank you.\nLine two.\n")
    assert "<pre>Thank you.\nLine two.\n</pre>" in (d / "dashboard.html").read_text()
    capsys.readouterr()
    # a file that cannot be read stops the command and changes nothing
    assert ovsr.main(["--dir", str(d), "need", "add", "--group", "7", "--ask", "x", "--detail-file", str(tmp_path / "none.txt")]) == 2
    assert "--detail-file" in capsys.readouterr().err
    assert len(json.loads((d / "needs.json").read_text())) == 1
    with pytest.raises(SystemExit):                                           # a text and a text file together are refused
        ovsr.main(["--dir", str(d), "need", "add", "--group", "7", "--ask", "x", "--detail", "a", "--detail-file", str(text)])
    with pytest.raises(SystemExit):                                           # a kind that the page does not know is refused
        ovsr.main(["--dir", str(d), "need", "add", "--group", "7", "--ask", "x", "--kind", "noise"])


def test_need_set_changes_only_the_named_fields_of_an_open_item(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    ovsr.main(["--dir", str(d), "need", "add", "--group", "7", "--ask", "Send it?", "--rec", "Yes", "--kind", "design"])
    assert ovsr.main(["--dir", str(d), "need", "set", "n1", "--tldr", "Send the reply", "--kind", "hands", "--detail", "The text"]) == 0
    item = json.loads((d / "needs.json").read_text())[0]
    assert (item["kind"], item["tldr"], item["detail"]) == ("hands", "Send the reply", "The text")
    assert (item["ask"], item["recommendation"], item["status"]) == ("Send it?", "Yes", "open")
    assert "Send the reply" in (d / "dashboard.html").read_text()
    assert ovsr.main(["--dir", str(d), "need", "set", "n1", "--kind", "other"]) == 0      # back to the last section
    assert "<h2>Other items (1)</h2>" in (d / "dashboard.html").read_text()
    assert json.loads((d / "needs.json").read_text())[0]["kind"] is None                  # "other" is no kind
    # each other field goes to its own key
    assert ovsr.main(["--dir", str(d), "need", "set", "n1", "--title", "T", "--ask", "A", "--rec", "R", "--why", "W",
                      "--word", "go", "--clock", "Friday"]) == 0
    item = json.loads((d / "needs.json").read_text())[0]
    assert [item[k] for k in ("group_title", "ask", "recommendation", "why", "word", "clock")] == ["T", "A", "R", "W", "go", "Friday"]
    assert (item["tldr"], item["detail"], item["group"], item["id"], item["status"]) == ("Send the reply", "The text", 7, "n1", "open")
    capsys.readouterr()
    assert ovsr.main(["--dir", str(d), "need", "set", "n1"]) == 2                           # no field: a mistake, nothing changes
    assert "name one field" in capsys.readouterr().err
    capsys.readouterr()
    ovsr.main(["--dir", str(d), "need", "done", "n1"])
    assert ovsr.main(["--dir", str(d), "need", "set", "n1", "--tldr", "late"]) == 1         # not open any more
    assert "n1" in capsys.readouterr().err
    assert json.loads((d / "needs.json").read_text())[0]["tldr"] == "Send the reply"


def test_need_list_has_a_line_for_each_section_when_items_have_kinds(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    ovsr.main(["--dir", str(d), "need", "add", "--group", "Old topic", "--ask", "An old item?"])
    ovsr.main(["--dir", str(d), "need", "add", "--group", "Chat", "--ask", "Send the two texts.", "--kind", "hands",
               "--tldr", "Send two texts", "--detail", "one\ntwo\nthree"])
    ovsr.main(["--dir", str(d), "need", "add", "--group", "Design", "--ask", "Take the four points?", "--kind", "design"])
    capsys.readouterr()
    assert ovsr.main(["--dir", str(d), "need", "list"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "== Design questions ==", "Design", "  n3  Take the four points?",
        "== Only you can do ==", "Chat", "  n2  TL;DR: Send two texts | Send the two texts. | text: on the page",
        "== Other items ==", "Old topic", "  n1  An old item?"]
