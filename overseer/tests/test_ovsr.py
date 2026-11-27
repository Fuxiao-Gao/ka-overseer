# overseer/tests/test_ovsr.py
import json
import io
from pathlib import Path

import pytest

import ovsr
import state as S
from config import CFG

REPORT = "OVERSEER REPORT worker-54\nrole: pr-minder | theme: budget | driver: loop/30m | mode: auto\nprs: #2077 round 5\nstatus: waiting-human: which side moves\nrules: 9\n"


def setup(tmp_path, monkeypatch):
    (tmp_path / "docs").mkdir(exist_ok=True)
    (tmp_path / "docs" / "rules.md").write_text("# Overseer rules\n\n## Rules\n\n1. one\n2. two\n")
    tmp_path = tmp_path / "overseer"; tmp_path.mkdir(exist_ok=True)
    monkeypatch.setattr(ovsr, "notify", lambda title, text: ovsr.FIRED.append(text))
    ovsr.FIRED.clear()
    return str(tmp_path)


def test_report_appends_log_applies_and_renders(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.stdin", io.StringIO(REPORT))
    assert ovsr.main(["--dir", d, "report"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["session"] == "worker-54" and len(out["new_attention"]) == 1
    assert (Path(d) / "reports.log").read_text().count("\n") == 1
    assert (Path(d) / "dashboard.html").exists()
    assert S.load_state(Path(d) / "state.json")["sessions"]["worker-54"]["role"] == "pr-minder"
    assert ovsr.FIRED == ["worker-54: which side moves"]


def test_unparseable_report_exits_2(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.stdin", io.StringIO("hi"))
    assert ovsr.main(["--dir", d, "report", "--from", "worker-9"]) == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert (Path(d) / "reports.log").read_text().count("\n") == 1   # still logged


def test_tick_without_gh_applies_roster_and_computes_actions(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    (Path(d) / "roster.json").write_text(json.dumps({"ts": S.now_iso(), "sessions": [
        {"name": "worker-7", "status": "idle", "kind": "interactive", "started_at": "2026-01-01T00:00:00Z"}]}))
    assert ovsr.main(["--dir", d, "tick", "--no-gh", "--session", "worker-65", "--next-wake", "2026-10-01T20:15:00Z"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [a["type"] for a in out["actions"]] == ["INTRO"]
    assert len(out["summary"]) <= 5
    st = S.load_state(Path(d) / "state.json")
    assert st["overseer"] == {"session": "worker-65", "tick": 1, "next_wake": "2026-10-01T20:15:00Z"}
    assert st["sessions"]["worker-7"]["roster_status"] == "idle"


def test_tick_notifies_new_attention_once(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    (Path(d) / "roster.json").write_text(json.dumps({"ts": S.now_iso(), "sessions": [
        {"name": "worker-7", "status": "waiting", "kind": "interactive", "started_at": "2026-01-01T00:00:00Z"}]}))
    ovsr.main(["--dir", d, "tick", "--no-gh"])
    ovsr.main(["--dir", d, "tick", "--no-gh"])
    # the watcher owns the `waiting` notification; the tick records the item but stays quiet
    assert ovsr.FIRED == []
    items = S.load_state(Path(d) / "state.json")["attention"]
    assert [i["kind"] for i in items] == ["waiting"] and items[0]["notified"] is True
    monkeypatch.setattr("sys.stdin", io.StringIO("OVERSEER REPORT worker-7\nstatus: waiting-human: q\n"))
    ovsr.main(["--dir", d, "report"])
    ovsr.main(["--dir", d, "tick", "--no-gh"])
    assert ovsr.FIRED == ["worker-7: q"]                                  # other kinds notify once


def test_rule_appends_and_bumps_version(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    assert ovsr.main(["--dir", d, "rule", "No pushes after 5pm Friday."]) == 0
    assert capsys.readouterr().out.strip() == "RULE 3: No pushes after 5pm Friday."
    assert (Path(d).parent / "docs" / "rules.md").read_text().rstrip().endswith("3. No pushes after 5pm Friday.")
    assert S.load_state(Path(d) / "state.json")["rules_version"] == 3


def test_assign_sets_owner_and_prints_message(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    assert ovsr.main(["--dir", d, "assign", "2077", "worker-7", "--hazards", "edits manifests.go"]) == 0
    msg = capsys.readouterr().out
    assert msg.startswith("ASSIGN #2077") and "edits manifests.go" in msg
    st = S.load_state(Path(d) / "state.json")
    assert st["prs"]["2077"]["owner"] == "worker-7" and st["prs"]["2077"]["hazards"] == "edits manifests.go"


def test_tick_raises_the_orphan_for_a_pr_dropped_onto_a_gone_session(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    st = S.empty_state()
    S.session(st, "worker-a").update(roster_status="gone", gone_since="2026-10-01T19:00:00Z",
                                          last_report="2026-10-01T18:00:00Z", prs=[5])
    S.pr(st, 5).update(owner="worker-a", state="OPEN", pending_orphan=True)
    S.save_state(st, Path(d) / "state.json")
    (Path(d) / "roster.json").write_text(json.dumps({"ts": S.now_iso(), "sessions": []}))
    assert ovsr.main(["--dir", d, "tick", "--no-gh", "--session", "overseer"]) == 0      # no fresh GitHub: wait
    st = S.load_state(Path(d) / "state.json")
    assert st["attention"] == [] and st["prs"]["5"]["pending_orphan"] is True
    monkeypatch.setattr(ovsr.G, "scope_hits", lambda: {})
    monkeypatch.setattr(ovsr.G, "fetch_all", lambda numbers: {})   # GitHub says still open
    assert ovsr.main(["--dir", d, "tick", "--session", "overseer"]) == 0
    st = S.load_state(Path(d) / "state.json")
    assert [i["id"] for i in st["attention"]] == ["worker-a:orphan:5"] and st["prs"]["5"]["pending_orphan"] is False


def test_assign_drops_the_previous_owners_belief(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    st = S.empty_state()
    S.pr(st, 5).update(owner="worker-x", owner_belief={"rounds": 3, "threads": 0, "hold": True},
                       last_owner_report="2026-10-01T20:00:00Z", drift="owner says rounds 3, GitHub 6")
    S.save_state(st, Path(d) / "state.json")
    assert ovsr.main(["--dir", d, "assign", "5", "worker-y"]) == 0
    p = S.load_state(Path(d) / "state.json")["prs"]["5"]
    assert p["owner"] == "worker-y"
    assert p["owner_belief"] is None and p["last_owner_report"] is None and p["drift"] is None


def test_sent_retire_clear_intro(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.stdin", io.StringIO(REPORT))
    ovsr.main(["--dir", d, "report"])
    capsys.readouterr()
    assert ovsr.main(["--dir", d, "sent", "PING", "worker-54"]) == 0
    st = S.load_state(Path(d) / "state.json")
    assert st["sessions"]["worker-54"]["ladder"] == 0 and st["sessions"]["worker-54"]["last_poke"]
    assert ovsr.main(["--dir", d, "clear", "worker-54:waiting-human:-"]) == 0
    assert S.load_state(Path(d) / "state.json")["attention"] == []
    assert ovsr.main(["--dir", d, "intro", "worker-54"]) == 0
    intro = capsys.readouterr().out
    assert intro.startswith("INTRO") and "Skill tool" in intro and "working-with-the-overseer" in intro
    assert ovsr.main(["--dir", d, "retire", "worker-54"]) == 0
    assert "worker-54" not in S.load_state(Path(d) / "state.json")["sessions"]


def test_rebuild_from_log(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.stdin", io.StringIO(REPORT))
    ovsr.main(["--dir", d, "report"])
    (Path(d) / "state.json").unlink()
    assert ovsr.main(["--dir", d, "rebuild"]) == 0
    assert S.load_state(Path(d) / "state.json")["sessions"]["worker-54"]["role"] == "pr-minder"


def test_tick_never_intros_the_overseer_itself(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    (Path(d) / "roster.json").write_text(json.dumps({"ts": S.now_iso(), "sessions": [
        {"name": "worker-65", "status": "busy", "kind": "interactive", "started_at": "2026-01-01T00:00:00Z"},
        {"name": "worker-7", "status": "idle", "kind": "interactive", "started_at": "2026-01-01T00:00:00Z"}]}))
    ovsr.main(["--dir", d, "tick", "--no-gh", "--session", "worker-65"])
    out = json.loads(capsys.readouterr().out)
    assert [a["session"] for a in out["actions"]] == ["worker-7"]


def test_tick_fills_in_the_overseers_own_row(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    (Path(d) / "roster.json").write_text(json.dumps({"ts": S.now_iso(), "sessions": [
        {"name": "worker-65", "status": "busy", "kind": "interactive", "started_at": "2026-01-01T00:00:00Z"}]}))
    ovsr.main(["--dir", d, "tick", "--no-gh", "--session", "worker-65"])
    me = S.load_state(Path(d) / "state.json")["sessions"]["worker-65"]
    assert me["role"] == "overseer" and me["status"] == "working" and me["last_report"] and me["rules_ack"] == 9


def test_report_refreshes_drift_without_a_github_pull(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    st = S.empty_state()
    S.pr(st, 2077).update(rounds=6, unresolved_threads=0, hold=False, owner="worker-54",
                          owner_belief={"rounds": 5, "threads": 0, "hold": True}, drift="owner says rounds 5, GitHub 6; owner says hold, GitHub has no hold")
    S.save_state(st, Path(d) / "state.json")
    monkeypatch.setattr("sys.stdin", io.StringIO("OVERSEER REPORT worker-54\nprs: #2077 round 6 0-threads no-hold\nstatus: working\n"))
    ovsr.main(["--dir", d, "report"])
    assert S.load_state(Path(d) / "state.json")["prs"]["2077"]["drift"] is None


def test_sent_ping_records_the_poke_without_a_second_ladder_bump(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    st = S.empty_state()
    S.session(st, "worker-1").update(status="working", roster_status="idle", cadence_min=30, prs=[5],
                                              last_report="2026-01-01T00:00:00Z", last_activity="2026-01-01T00:00:00Z")
    S.pr(st, 5).update(owner="worker-1", state="OPEN", checks="green", unresolved_threads=0, rounds=1,
                       last_activity="2026-01-02T00:00:00Z")
    S.save_state(st, Path(d) / "state.json")
    (Path(d) / "roster.json").write_text(json.dumps({"ts": S.now_iso(), "sessions": [
        {"name": "worker-1", "status": "idle", "kind": "interactive", "started_at": "2026-01-01T00:00:00Z"}]}))
    ovsr.main(["--dir", d, "tick", "--no-gh"])
    assert S.load_state(Path(d) / "state.json")["sessions"]["worker-1"]["ladder"] == 1
    ovsr.main(["--dir", d, "sent", "PING", "worker-1"])
    assert S.load_state(Path(d) / "state.json")["sessions"]["worker-1"]["ladder"] == 1


def test_report_from_mismatch_is_rejected(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.stdin", io.StringIO("OVERSEER REPORT worker-54\nprs: #77 round 1\nstatus: working\n"))
    assert ovsr.main(["--dir", d, "report", "--from", "worker-99"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and "worker-54" in out["error"] and "worker-99" in out["error"]
    assert "worker-54" not in S.load_state(Path(d) / "state.json")["sessions"]


def test_unknown_status_is_rejected_with_exit_2(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.stdin", io.StringIO("OVERSEER REPORT worker-9\nstatus: blocked: need a decision\n"))
    assert ovsr.main(["--dir", d, "report"]) == 2
    assert "status" in json.loads(capsys.readouterr().out)["error"]


def test_stale_or_corrupt_roster_file_falls_back_to_a_live_read(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    monkeypatch.setattr(ovsr, "_live_roster", lambda: [{"name": "worker-1", "status": "busy", "kind": "interactive", "started_at": "2026-01-01T00:00:00Z"}])
    (Path(d) / "roster.json").write_text(json.dumps({"ts": "2026-01-01T00:00:00Z", "sessions": []}))   # stale
    ovsr.main(["--dir", d, "tick", "--no-gh"])
    assert S.load_state(Path(d) / "state.json")["sessions"]["worker-1"]["roster_status"] == "busy"
    (Path(d) / "roster.json").write_text("{not json")                                                  # torn write
    assert ovsr.main(["--dir", d, "tick", "--no-gh"]) == 0


def test_attention_command_opens_a_manual_item_once_and_notifies(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    assert ovsr.main(["--dir", d, "attention", "worker-d4", "drift-check", "1884", "15 gating rounds; re-evaluate for drift"]) == 0
    assert ovsr.main(["--dir", d, "attention", "worker-d4", "drift-check", "1884", "15 gating rounds; re-evaluate for drift"]) == 1
    items = S.load_state(Path(d) / "state.json")["attention"]
    assert [i["id"] for i in items] == ["worker-d4:drift-check:1884"]
    assert ovsr.FIRED == ["worker-d4: 15 gating rounds; re-evaluate for drift"]
    assert ovsr.main(["--dir", d, "attention", "-", "orphan", "1885", "no driver"]) == 0
    assert S.load_state(Path(d) / "state.json")["attention"][1]["session"] == "-"
    # hand-raised items are marked manual and survive the sweep a tick runs
    (Path(d) / "roster.json").write_text(json.dumps({"ts": S.now_iso(), "sessions": []}))
    assert ovsr.main(["--dir", d, "tick", "--no-gh", "--session", "overseer"]) == 0
    items = S.load_state(Path(d) / "state.json")["attention"]
    assert [i["id"] for i in items] == ["worker-d4:drift-check:1884", "-:orphan:1885"]
    assert all(i["manual"] for i in items)


def test_runtime_dir_is_created_on_first_use(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ovsr, "notify", lambda title, text: None)
    d = tmp_path / "fresh" / "overseer"
    assert ovsr.main(["--dir", str(d), "intro", "some-session"]) == 0
    assert (d / "state.json").exists()


def test_tick_writes_a_one_line_overseer_name_file(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    (Path(d) / "roster.json").write_text(json.dumps({"ts": S.now_iso(), "sessions": []}))
    ovsr.main(["--dir", d, "tick", "--no-gh", "--session", "worker-65"])
    assert (Path(d) / "OVERSEER").read_text() == "worker-65\n"


def test_decision_command_logs_and_prints_a_verbatim_decision(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    assert ovsr.main(["--dir", d, "decision", "worker-d4", "1884", "I agree with the push and the split."]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"DECISION from {CFG['human']} via the Overseer") and '"I agree with the push and the split."' in out and "#1884" in out
    log = (Path(d) / "decisions.log").read_text().splitlines()
    assert len(log) == 1 and json.loads(log[0])["to"] == "worker-d4" and json.loads(log[0])["quote"] == "I agree with the push and the split."


def test_decision_text_asks_for_a_report_now_and_when_done(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    ovsr.main(["--dir", d, "decision", "worker-d4", "-", "go"])
    out = capsys.readouterr().out
    assert "Reply with a short report now that you have it, and another when done." in out


def test_decision_answers_a_waiting_session_at_once(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.stdin", io.StringIO(REPORT))
    ovsr.main(["--dir", d, "report"])
    capsys.readouterr()
    assert ovsr.main(["--dir", d, "decision", "worker-54", "2077", "approve"]) == 0
    st = json.loads((Path(d) / "state.json").read_text())
    row = st["sessions"]["worker-54"]
    assert row["status"] == "working" and row["needs"] is None
    assert row["status_detail"].startswith("acting on a DECISION sent ")
    assert st["attention"] == []
    assert "acting on a DECISION" in (Path(d) / "dashboard.html").read_text()
    # its next report decides what it is really doing, as before
    monkeypatch.setattr("sys.stdin", io.StringIO(REPORT.replace("which side moves", "a new question")))
    ovsr.main(["--dir", d, "report"])
    st = json.loads((Path(d) / "state.json").read_text())
    assert st["sessions"]["worker-54"]["status"] == "waiting-human"
    assert [i["what"] for i in st["attention"]] == ["a new question"]


def test_decision_leaves_a_session_that_is_not_waiting_alone(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.stdin", io.StringIO(REPORT.replace("waiting-human: which side moves", "waiting-review")))
    ovsr.main(["--dir", d, "report"])
    before = json.loads((Path(d) / "state.json").read_text())
    ovsr.main(["--dir", d, "decision", "worker-54", "-", "go"])
    ovsr.main(["--dir", d, "decision", "worker-unknown", "-", "go"])   # never reported: no row is made
    after = json.loads((Path(d) / "state.json").read_text())
    assert after["sessions"] == before["sessions"]


def test_tick_line_survives_the_summary_cap(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    item = {"session": "worker-7", "what": "#5 hit the round cap; drift check"}
    monkeypatch.setattr(ovsr.G, "scope_hits", lambda: {})
    monkeypatch.setattr(ovsr.G, "fetch_all", lambda nums: {5: RuntimeError("HTTP 502")})
    monkeypatch.setattr(ovsr, "refresh_worktrees", lambda state, now: None)
    monkeypatch.setattr(ovsr.X, "compute_actions", lambda state, now: [{"type": "PING", "session": "worker-7"}])
    monkeypatch.setattr(ovsr.X, "apply_actions", lambda state, actions, now: [])
    monkeypatch.setattr(ovsr, "_drift_tick", lambda p, state, actions, now: [5])
    monkeypatch.setattr(ovsr, "_drift_collect", lambda state, now: [item])
    monkeypatch.setattr(ovsr.S, "retire_due", lambda state, now: ["worker-8"])
    assert ovsr.main(["--dir", d, "tick"]) == 0
    summary = json.loads(capsys.readouterr().out)["summary"]
    assert len(summary) == 5
    assert summary[-1].startswith("tick 1, ")             # the tick line carries the worktree count; never cut


def test_a_report_and_a_clear_during_the_github_read_survive_the_tick(tmp_path, monkeypatch, capsys):
    import gh_snapshot as G
    d = setup(tmp_path, monkeypatch)
    ovsr.main(["--dir", d, "attention", "worker-7", "drift-check", "5", "look at #5"])
    (Path(d) / "roster.json").write_text(json.dumps({"ts": S.now_iso(), "sessions": [
        {"name": "worker-54", "status": "busy", "kind": "interactive", "started_at": "2026-01-01T00:00:00Z"}]}))
    fix = json.loads((Path(__file__).parent / "fixtures" / "pr129.json").read_text())

    def fetch_all(numbers):                         # other commands write while the tick reads GitHub
        monkeypatch.setattr("sys.stdin", io.StringIO(REPORT))
        assert ovsr.main(["--dir", d, "report"]) == 0
        assert ovsr.main(["--dir", d, "clear", "worker-7:drift-check:5"]) == 0
        return {2077: G.classify_pr(fix, 0)}

    monkeypatch.setattr(G, "scope_hits", lambda: {"mine": {2077}})
    monkeypatch.setattr(G, "fetch_all", fetch_all)
    assert ovsr.main(["--dir", d, "tick"]) == 0
    st = S.load_state(Path(d) / "state.json")
    me = st["sessions"]["worker-54"]
    assert me["status"] == "waiting-human" and me["prs"] == [2077] and me["last_report"]
    assert [i["id"] for i in st["attention"]] == ["worker-54:waiting-human:-"]   # the cleared item stays gone
    row = st["prs"]["2077"]
    assert row["owner"] == "worker-54" and row["owner_belief"]["rounds"] == 5
    assert row["title"] == fix["title"] and row["scopes"] == ["mine"] and st["overseer"]["tick"] == 1


def test_every_state_writer_saves_under_the_lock(tmp_path, monkeypatch, capsys):
    from contextlib import contextmanager
    import gh_snapshot as G
    d = setup(tmp_path, monkeypatch)
    held, saves = [], []
    real_locked, real_save = S.locked, S.save_state

    @contextmanager
    def locked(path):
        with real_locked(path):
            held.append(path)
            yield
            held.pop()

    monkeypatch.setattr(S, "locked", locked)
    monkeypatch.setattr(S, "save_state", lambda state, path: (saves.append(bool(held)), real_save(state, path)))
    monkeypatch.setattr(ovsr.D, "SPAWN", lambda argv, path, cwd: 4242)
    monkeypatch.setattr(G, "scope_hits", lambda: {})
    monkeypatch.setattr(G, "fetch_all", lambda nums: {})
    monkeypatch.setattr("sys.stdin", io.StringIO(REPORT))
    v = "worker-54"
    for argv in (["report"], ["tick"], ["tick", "--no-gh"], ["sent", "PING", v], ["assign", "77", v],
                 ["attention", v, "drift-check", "77", "x"], ["clear", f"{v}:drift-check:77"], ["rule", "be kind"],
                 ["intro", v], ["drift", "77"], ["retire", v], ["rebuild"]):
        before = len(saves)
        ovsr.main(["--dir", d, *argv])
        assert len(saves) == before + 1, argv
    G.main(["--state", str(Path(d) / "state.json"), "77"])
    assert len(saves) == 13 and all(saves) and not held


def test_a_writer_waits_for_the_lock(tmp_path, monkeypatch, capsys):
    import threading
    d = setup(tmp_path, monkeypatch)
    t = threading.Thread(target=ovsr.main, args=(["--dir", d, "sent", "PING", "worker-1"],))
    with S.locked(Path(d) / "state.json"):
        t.start()
        t.join(0.3)
        assert t.is_alive() and not (Path(d) / "state.json").exists()
    t.join(5)
    assert not t.is_alive() and S.load_state(Path(d) / "state.json")["sessions"]["worker-1"]["last_poke"]


def test_tick_sends_a_merge_notice_once_even_after_a_tick_without_github(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    st = S.empty_state()
    S.session(st, "worker-a").update(roster_status="idle", status="waiting-review",
                                          last_report=S.now_iso(), prs=[5])
    S.pr(st, 5).update(owner="worker-a", state="OPEN", rounds=1)
    S.save_state(st, Path(d) / "state.json")
    (Path(d) / "roster.json").write_text(json.dumps({"ts": S.now_iso(), "sessions": [
        {"name": "worker-a", "status": "idle", "kind": "interactive", "started_at": "2026-01-01T00:00:00Z"}]}))
    monkeypatch.setattr(ovsr.G, "scope_hits", lambda: {})
    monkeypatch.setattr(ovsr.G, "fetch_all", lambda numbers: {5: {"state": "MERGED", "rounds": 1,
                                                                   "merged_at": "2026-10-15T20:00:00Z"}})
    assert ovsr.main(["--dir", d, "tick", "--session", "overseer"]) == 0
    acts = json.loads(capsys.readouterr().out)["actions"]
    assert [(a["type"], a["kind"], a["session"]) for a in acts] == [("ADVICE", "merged", "worker-a")]
    assert ovsr.main(["--dir", d, "tick", "--no-gh", "--session", "overseer"]) == 0
    assert [a for a in json.loads(capsys.readouterr().out)["actions"] if a["kind"] == "merged"] == []


def test_snooze_and_unsnooze_commands(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    assert ovsr.main(["--dir", d, "snooze", "worker-ws4", "77", "red", "--hours", "6", "red by choice"]) == 0
    assert capsys.readouterr().out.startswith("snoozed red for worker-ws4 on #77 until ")
    assert ovsr.main(["--dir", d, "snooze", "worker-ws4", "-", "*", "--hours", "1.5", "on leave"]) == 0
    assert "on no PR until" in capsys.readouterr().out
    st = S.load_state(Path(d) / "state.json")
    assert [(e["session"], e["pr"], e["kind"], e["reason"]) for e in st["snoozes"]] == [
        ("worker-ws4", 77, "red", "red by choice"), ("worker-ws4", None, "*", "on leave")]
    e = st["snoozes"][0]
    assert (S.parse_iso(e["until"]) - S.parse_iso(e["set"])).total_seconds() == 6 * 3600 and e["until"].endswith("Z")
    assert ovsr.main(["--dir", d, "unsnooze", "worker-ws4", "77", "threads"]) == 1    # nothing matches
    assert ovsr.main(["--dir", d, "unsnooze", "worker-ws4", "77", "*"]) == 0
    assert [e["pr"] for e in S.load_state(Path(d) / "state.json")["snoozes"]] == [None]
    assert ovsr.main(["--dir", d, "unsnooze", "worker-ws4", "-", "*"]) == 0
    assert S.load_state(Path(d) / "state.json")["snoozes"] == []


def test_snooze_cli_parse_errors(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    for argv in (["snooze", "s", "abc", "red", "--hours", "1", "r"],      # pr is a number or -
                 ["snooze", "s", "5", "red", "r"]):                       # --hours is required
        with pytest.raises(SystemExit) as e:
            ovsr.main(["--dir", d] + argv)
        assert e.value.code == 2


def test_tick_drops_a_snoozed_ping_until_the_snooze_ends(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    old = "2026-01-01T00:00:00Z"
    st = S.empty_state()
    S.session(st, "worker-a").update(roster_status="idle", status="waiting-review", last_report=old, prs=[5])
    S.pr(st, 5).update(owner="worker-a", state="OPEN", checks="red", reviewers=["x"], last_activity=old)
    S.save_state(st, Path(d) / "state.json")
    (Path(d) / "roster.json").write_text(json.dumps({"ts": S.now_iso(), "sessions": [
        {"name": "worker-a", "status": "idle", "kind": "interactive", "started_at": old}]}))
    ovsr.main(["--dir", d, "snooze", "worker-a", "5", "red", "--hours", "6", "red by the human's choice"])
    capsys.readouterr()
    assert ovsr.main(["--dir", d, "tick", "--no-gh", "--session", "overseer"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["actions"] == [] and ", 1 snoozed, " in out["summary"][-1]
    row = S.load_state(Path(d) / "state.json")["sessions"]["worker-a"]
    assert row["ladder"] == 0 and row["last_poke"] is None
    st = S.load_state(Path(d) / "state.json")
    st["snoozes"][0]["until"] = "2026-01-02T00:00:00Z"                   # the snooze ends
    S.save_state(st, Path(d) / "state.json")
    assert ovsr.main(["--dir", d, "tick", "--no-gh", "--session", "overseer"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [(a["type"], a["kind"]) for a in out["actions"]] == [("PING", "red")] and "snoozed" not in out["summary"][-1]
    st = S.load_state(Path(d) / "state.json")
    assert st["snoozes"] == [] and st["sessions"]["worker-a"]["ladder"] == 1


def test_prs_unchanged_keeps_the_previous_list(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.stdin", io.StringIO("OVERSEER REPORT worker-a\nprs: #5 round 1 0-threads no-hold; #6 round 2 1-threads hold\nstatus: working\n"))
    assert ovsr.main(["--dir", d, "report"]) == 0
    monkeypatch.setattr("sys.stdin", io.StringIO("OVERSEER REPORT worker-a\nprs: unchanged\nstatus: waiting-review\n"))
    assert ovsr.main(["--dir", d, "report"]) == 0
    st = S.load_state(Path(d) / "state.json")
    assert st["sessions"]["worker-a"]["prs"] == [5, 6]
    assert st["prs"]["5"]["owner"] == st["prs"]["6"]["owner"] == "worker-a"
    assert st["sessions"]["worker-a"]["status"] == "waiting-review"


def test_unowned_prs_lists_only_the_humans_open_prs_without_an_owner():
    import ovsr
    import state as S
    s = S.empty_state()
    for n, owner, st, scopes in ((1, None, "OPEN", ["mine"]), (2, "w", "OPEN", ["mine"]), (3, None, "MERGED", ["mine"]),
                                 (4, None, "OPEN", ["reviewed"])):
        S.pr(s, n).update(owner=owner, state=st, scopes=scopes)
    assert ovsr.unowned_prs(s) == [1]


def test_tick_does_not_count_a_number_that_is_not_a_pr_as_a_gh_error(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    monkeypatch.setattr(ovsr.G, "scope_hits", lambda: {})
    monkeypatch.setattr(ovsr.G, "fetch_all", lambda nums: {
        131: RuntimeError("GraphQL: Could not resolve to a PullRequest with the number of 131.")})
    assert ovsr.main(["--dir", d, "tick"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["gh_errors"] == {} and not any(line.startswith("gh errors") for line in out["summary"])
    assert S.load_state(Path(d) / "state.json")["prs"]["131"]["state"] == S.NOT_A_PR
