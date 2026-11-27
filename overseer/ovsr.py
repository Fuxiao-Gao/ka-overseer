"""Overseer CLI. The Overseer session drives everything through this file."""
import argparse
import json
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import drift as D
import gh_snapshot as G
import needs as N
import render as V
import signals as X
import state as S
import worktrees as W
from report import parse_report
from config import CFG
from roster import notify as _osascript_notify

FIRED = []  # tests replace notify and collect here


def notify(title, text):
    _osascript_notify(title, text)


INTRO_TEXT = """INTRO from the Overseer ({me}). I track every session working on {repo}, keep the dashboard, relay numbered rules, and poke stalled sessions. I may tell you to STOP only for a written rule; everything else is advice.
FIRST: invoke the skill `working-with-the-overseer` with the Skill tool — it is in your skill listing now — and follow it. If the listing does not show it yet, read {skill}. Rules: {rules}. Dashboard: {dir}/dashboard.html.
Reply now with a report in this exact shape (first line verbatim with your own name from ListAgents):
OVERSEER REPORT <your-session-name>
role: pr-minder|bug-minder|review-minder|task | theme: <topic> | driver: loop/<N>m|goal|manual | mode: auto|other
prs: #<n> round <r> <k>-threads hold|no-hold <free text>; ...   (or: none)
status: working|waiting-human: <question>|waiting-review|idle
rules: <highest rule number you have read>
From now on send me that report whenever your status or PR list changes, BEFORE you ask {human} anything (status waiting-human), before you stop a loop, and when I PING you."""


class Paths:
    def __init__(self, d):
        self.dir = Path(d)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state = self.dir / "state.json"
        self.log = self.dir / "reports.log"
        self.roster = self.dir / "roster.json"
        self.rules = self.dir.parent / "docs" / "rules.md"
        self.skill = self.dir.parent / "skills" / "working-with-the-overseer" / "SKILL.md"
        self.html = self.dir / "dashboard.html"
        self.needs = self.dir / "needs.json"


def _load(p):
    try:
        return S.load_state(p.state)
    except json.JSONDecodeError:
        return S.rebuild_from_log(p.log)


@contextmanager
def _locked(p):
    """The current state, under the state lock: run the whole load-modify-save (through _finish) inside."""
    with S.locked(p.state):
        yield _load(p)


ROSTER_MAX_AGE_MIN = 5


def _live_roster():
    import roster as R
    return R.read_roster()


def _roster(p):
    if p.roster.exists():
        try:
            data = json.loads(p.roster.read_text())
            age = S.parse_iso(S.now_iso()) - S.parse_iso(data["ts"])
            if age.total_seconds() <= ROSTER_MAX_AGE_MIN * 60:
                return data.get("sessions", [])
        except (ValueError, KeyError):
            pass                      # torn write or old shape: fall through to a live read
    return _live_roster()


def _render(p, state):
    roster = None
    if p.roster.exists():
        try:
            roster = json.loads(p.roster.read_text()).get("sessions")
        except ValueError:
            roster = None
    S.write_atomic(p.html, V.render(state, roster, S.now_iso(), *N.read(p.needs)))


def _read_github(p, roster):
    """The tick's slow part, run with no lock held. Works on a scratch copy of the state that is never saved;
    the results are applied to the state as it is after."""
    scratch = _load(p)
    hits = G.scope_hits()
    fetched = G.fetch_all(G.apply_scopes(scratch, hits))
    now = S.now_iso()
    S.apply_roster(scratch, roster, now)    # the worktree scan reads each session's cwd and liveness from this roster
    refresh_worktrees(scratch, now)
    return {"hits": hits, "fetched": fetched, "worktrees": scratch.get("worktrees")}


def refresh_worktrees(state, now):
    """Never fails the tick: a broken scan is shown on the dashboard instead."""
    try:
        W.refresh(state, now, G.branch_prs)
    except Exception as e:
        prev = state.get("worktrees") or {"rows": []}
        state["worktrees"] = {**prev, "errors": [f"scan failed: {e}"]}


def _notify_new(state):
    for item in state["attention"]:
        if item.get("notified"):
            continue
        if item["kind"] == "waiting":        # watch.sh already notified this one
            item["notified"] = True
            continue
        notify("Overseer", f"{item['session']}: {item['what']}")
        item["notified"] = True


def _finish(p, state):
    _notify_new(state)
    S.save_state(state, p.state)
    _render(p, state)


def cmd_report(p, a):
    raw = sys.stdin.read()
    now = S.now_iso()
    report = parse_report(raw)
    S.append_log(p.log, a.from_ or (report["session"] if report else None), raw, now)
    error = None
    if not report:
        error = "not in OVERSEER REPORT schema"
    elif a.from_ and a.from_ != report["session"]:
        error = f"report names {report['session']} but came from {a.from_}; not applied"
    elif report["status"] is not None and report["status"] not in S.SESSION_STATUSES:
        error = f"unknown status {report['status']!r}; expected one of {sorted(S.SESSION_STATUSES)}"
    if error:
        print(json.dumps({"ok": False, "session": a.from_, "new_attention": [], "error": error}))
        return 2
    with _locked(p) as state:
        new = S.apply_report(state, report, now)
        for number in report["prs"] or ():
            row = state["prs"][str(number)]
            if row.get("rounds") is not None:
                row["drift"] = G.compute_drift(row)
        _finish(p, state)
    print(json.dumps({"ok": True, "session": report["session"], "new_attention": new, "error": None}))
    return 0


def unowned_prs(state):
    """The human's own open PRs that no session lists: nothing routes their threads, reds or reviews to anyone."""
    return sorted(int(n) for n, row in state["prs"].items()
                  if row.get("state") == "OPEN" and not row.get("owner") and "mine" in (row.get("scopes") or []))


def cmd_tick(p, a):
    roster = _roster(p)
    gh = None if a.no_gh else _read_github(p, roster)
    # Everything below reads and writes the state as it is now, so a report, clear or sent that landed
    # during the GitHub read is kept, and the pings and attention items are computed from it.
    with _locked(p) as state:
        now = S.now_iso()
        if a.session:
            state["overseer"]["session"] = a.session
            me = S.session(state, a.session)
            me.update(role="overseer", status="working", last_report=now, rules_ack=state["rules_version"],
                      theme=me["theme"] or "all kube-agents sessions", driver=me["driver"] or "loop")
            S.write_atomic(p.dir / "OVERSEER", a.session + "\n")   # one line, grep-proof: who the Overseer is right now
        new = S.apply_roster(state, roster, now)
        gh_errors = {}
        changes = []
        if gh:
            G.apply_scopes(state, gh["hits"])
            res = G.apply_snapshot(state, gh["fetched"], now)
            gh_errors = {str(k): v for k, v in res["errors"].items()}
            changes = res["changes"]
            state["worktrees"] = gh["worktrees"]
        new += S.raise_orphans(state, now, fresh=not a.no_gh)   # after the snapshot: a dropped PR that merged raises nothing
        S.prune_snoozes(state, now)
        actions = X.drop_snoozed(state, X.compute_actions(state, now) + X.notices(state, changes), now)
        new += X.apply_actions(state, actions, now)
        drift_started = _drift_tick(p, state, actions, now)
        new += _drift_collect(state, now)
        retired = S.retire_due(state, now)
        unowned = unowned_prs(state)
        ov = state["overseer"]
        ov["tick"] = (ov.get("tick") or 0) + 1
        if a.next_wake:
            ov["next_wake"] = a.next_wake
        _finish(p, state)
    summary = []
    if new:
        summary.append("needs you: " + "; ".join(f"{i['session']} {i['what']}" for i in new))
    sends = [x for x in actions if x["type"] != "ATTENTION"]
    if sends:
        summary.append("to send: " + ", ".join(f"{x['type']} {x['session']}" for x in sends))
    if unowned:
        summary.append("unowned open PRs: " + ", ".join(f"#{n}" for n in unowned))
    if gh_errors:
        summary.append("gh errors: " + ", ".join(gh_errors))
    if retired:
        summary.append("retired: " + ", ".join(retired))
    if drift_started:
        summary.append("drift review started: " + ", ".join(f"#{n}" for n in drift_started))
    wt = (state.get("worktrees") or {}).get("rows") or []
    cleanup = sum(1 for r in wt if r["status"] in ("cleanup", "missing"))
    wt_part = f", {cleanup} worktree{'s' if cleanup != 1 else ''} to clean up" if cleanup else ""
    sn_part = f", {len(state['snoozes'])} snoozed" if state.get("snoozes") else ""
    summary.append(f"tick {ov['tick']}, {len(state['attention'])} open attention{wt_part}{sn_part}, next wake {ov.get('next_wake') or 'unset'}")
    summary = summary[:4] + summary[-1:] if len(summary) > 5 else summary   # the tick line always survives the cap
    print(json.dumps({"actions": actions, "new_attention": new, "gh_errors": gh_errors, "summary": summary}, indent=1))
    return 0


def _drift_tick(p, state, actions, now):
    """Every drift-check ATTENTION starts a headless drift review of that PR (once per head)."""
    started = []
    for x in actions:
        if x["type"] == "ATTENTION" and x.get("kind") == "drift-check" and x.get("pr") is not None:
            rounds = (state["prs"].get(str(x["pr"])) or {}).get("rounds")
            if D.launch(state, x["pr"], rounds, G.ROUND_CAP, p.dir / "drift", now):
                started.append(x["pr"])
    return started


def _drift_collect(state, now):
    """A finished drift review becomes an attention item that names its verdict and file."""
    new = []
    for pr, run in D.collect(state):
        owner = (state["prs"].get(str(pr)) or {}).get("owner") or "-"
        what = f"drift review of #{pr}: {run.get('verdict') or 'no verdict line (read the file)'}; {run['path']}"
        item = S.add_attention(state, owner, "drift-review", pr, what, now)
        if item:
            item["manual"] = True      # a report for the human to read, not a fact the sweep can overtake
            new.append(item)
    return new


def cmd_drift(p, a):
    """Start a drift review by hand (re-runs even if one already ran for this head)."""
    with _locked(p) as state:
        now = S.now_iso()
        (state.get("drift_runs") or {}).pop(str(a.pr), None)
        rounds = (state["prs"].get(str(a.pr)) or {}).get("rounds")
        run = D.launch(state, a.pr, rounds, G.ROUND_CAP, p.dir / "drift", now)
        _finish(p, state)
    print(json.dumps({"pr": a.pr, "path": run["path"] if run else None}))
    return 0 if run else 1


def cmd_sent(p, a):
    with _locked(p) as state:
        row = S.session(state, a.session)
        row["last_poke"] = S.now_iso()      # the ladder was already advanced by the tick that listed the PING
        _finish(p, state)
    return 0


def cmd_assign(p, a):
    with _locked(p) as state:
        pr = S.pr(state, a.pr)
        previous = pr["owner"]
        S.hand_off(state, a.pr, a.session)
        pr["hazards"] = a.hazards
        S.session(state, a.session)
        _finish(p, state)
    print(f"ASSIGN #{a.pr} to you from the Overseer. Previous owner: {previous or 'none'}. Hazards: {a.hazards or 'none recorded'}. "
          f"Reply with a report listing #{a.pr}.")
    return 0


def cmd_retire(p, a):
    with _locked(p) as state:
        ok = S.retire(state, a.session, S.now_iso())
        _finish(p, state)
    return 0 if ok else 1


def cmd_clear(p, a):
    with _locked(p) as state:
        if getattr(a, "snooze", False):
            parts = a.id.rsplit(":", 2)          # <session>:<kind>:<pr>
            if len(parts) == 3 and parts[2].isdigit():
                S.snooze(state, parts[0], parts[1], int(parts[2]))
                ok = True
            else:
                ok = False
        else:
            ok = S.clear_attention(state, a.id)
        _finish(p, state)
    return 0 if ok else 1


def _pr_arg(s):
    return None if s == "-" else int(s)


def cmd_snooze(p, a):
    """Quiet PING and ADVICE for a session that waits on purpose; the tick drops them until the snooze ends."""
    with _locked(p) as state:
        e = S.add_snooze(state, a.session, a.pr, a.kind, a.hours, a.reason, S.now_iso())
        _finish(p, state)
    print(f"snoozed {a.kind} for {a.session} on {'#%d' % a.pr if a.pr is not None else 'no PR'} until {e['until']}: {a.reason}")
    return 0


def cmd_unsnooze(p, a):
    with _locked(p) as state:
        n = S.remove_snoozes(state, a.session, a.pr, a.kind)
        _finish(p, state)
    return 0 if n else 1


def cmd_attention(p, a):
    """A judgment item the Overseer opens by hand (drift check, policy orphan). Notifies once like any other."""
    with _locked(p) as state:
        pr = int(a.pr) if a.pr not in (None, "-", "") else None
        item = S.add_attention(state, a.session, a.kind, pr, a.what, S.now_iso())
        if item:
            item["manual"] = True          # judgment, not a fact: S.sweep never drops it
        _finish(p, state)
    return 0 if item else 1


DECISION_TEXT = ("DECISION from {human} via the Overseer, on {scope}. Verbatim: \"{quote}\" "
                 "This is the human's own word (rule 13): act on it as you would on an instruction typed in your session, "
                 "including outward-facing steps it names. Reply with a short report now that you have it, "
                 "and another when done.")


def cmd_decision(p, a):
    """Relay a decision the human made in the Overseer's session, quoted verbatim, and log it.

    The human has answered, so a session waiting on him is now working on the answer: the row
    and its waiting-human item say so at once, not only after the session's next report.
    """
    now = S.now_iso()
    with (p.dir / "decisions.log").open("a") as f:
        f.write(json.dumps({"ts": now, "to": a.session, "pr": a.pr, "quote": a.quote}) + "\n")
    with _locked(p) as state:
        if S.answer_waiting(state, a.session, now):
            _finish(p, state)
    scope = f"#{a.pr}" if a.pr not in (None, "-", "") else "your current work"
    print(DECISION_TEXT.format(human=CFG["human"], scope=scope, quote=a.quote))
    return 0


def cmd_rule(p, a):
    with _locked(p) as state:            # also numbers rules.md: two rules at once never share a number
        text = p.rules.read_text() if p.rules.exists() else "# Overseer rules\n\n## Rules\n\n"
        nums = [int(m) for m in re.findall(r"^(?:~~)?(\d+)\. ", text, re.M)]
        n = (max(nums) if nums else 0) + 1
        p.rules.write_text(text.rstrip("\n") + f"\n{n}. {a.text}\n")
        state["rules_version"] = n
        _finish(p, state)
    print(f"RULE {n}: {a.text}")
    return 0


def cmd_intro(p, a):
    with _locked(p) as state:
        S.session(state, a.session)["last_poke"] = S.now_iso()
        _finish(p, state)
    print(INTRO_TEXT.format(me=state["overseer"].get("session") or "this session", dir=p.dir, repo=CFG["repo"],
                            human=CFG["human"], skill=p.skill, rules=p.rules))
    return 0


def cmd_rebuild(p, a):
    with S.locked(p.state):
        state = S.rebuild_from_log(p.log)
        _finish(p, state)
    return 0


RELOAD_TAB = '''if application "Google Chrome" is running then
tell application "Google Chrome"
repeat with w in windows
repeat with t in tabs of w
if URL of t ends with "%s" then tell t to reload
end repeat
end repeat
end tell
end if'''


def reload_window(p):
    """Reload the dashboard tab in the browser now (rule 53). The event is a change of the action items;
    the page's own 60-second reload is only the fallback. A browser or a tab that is not there is no error."""
    if sys.platform != "darwin":
        return
    try:
        tail = "/".join(p.html.resolve().parts[-2:])                # "overseer/dashboard.html", also for --dir .
        subprocess.run(["osascript", "-e", RELOAD_TAB % tail], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


@contextmanager
def _needs_locked(p):
    """The human's action items, under the state lock: load, change, save, render the page, reload its window."""
    with _locked(p) as state:
        items = N.load(p.needs)
        yield items
        N.save(items, p.needs)
        _render(p, state)
    reload_window(p)


def cmd_need_add(p, a):
    """A new action item for the human. Prints its id."""
    if not a.group.strip():
        print("--group must be an issue or PR number, or a topic text. It is empty.", file=sys.stderr)
        return 2
    detail = _need_detail(a)
    if detail is False:
        return 2
    with _needs_locked(p) as items:
        item = N.add(items, a.group, a.ask, S.now_iso(), title=a.title, rec=a.rec, why=a.why, word=a.word,
                     clock=a.clock, links=a.link, kind=_need_kind(a.kind), tldr=a.tldr, detail=detail)
    print(item["id"])
    return 0


def _need_detail(a):
    """The long text of an item: --detail, or the content of --detail-file. None if neither is given.
    False, with a line on stderr, if the file cannot be read."""
    if not a.detail_file:
        return a.detail
    try:
        return Path(a.detail_file).read_text()
    except (OSError, ValueError) as err:
        print(f"--detail-file {a.detail_file} cannot be read ({err}). No item was changed.", file=sys.stderr)
        return False


def _need_kind(kind):
    """The command word "other" means no kind."""
    return None if kind == "other" else kind


NEED_SET_FIELDS = (("title", "group_title"), ("ask", "ask"), ("rec", "recommendation"), ("why", "why"),
                   ("word", "word"), ("clock", "clock"), ("tldr", "tldr"))


def cmd_need_set(p, a):
    """Change fields of an open item. Only the fields that the command names change."""
    detail = _need_detail(a)
    if detail is False:
        return 2
    fields = {key: getattr(a, arg) for arg, key in NEED_SET_FIELDS if getattr(a, arg) is not None}
    if a.kind is not None:
        fields["kind"] = _need_kind(a.kind)
    if detail is not None:
        fields["detail"] = detail
    if not fields:
        print("need set: name one field or more to change. No item was changed.", file=sys.stderr)
        return 2
    with _needs_locked(p) as items:
        item = N.change(items, a.id, fields)
    if not item:
        print(f"no open item has the id {a.id}", file=sys.stderr)
    return 0 if item else 1


def cmd_need_done(p, a):
    with _needs_locked(p) as items:
        item = N.done(items, a.id, S.now_iso(), a.note)
    if not item:
        print(f"no open item has the id {a.id}", file=sys.stderr)
    return 0 if item else 1


def cmd_need_drop(p, a):
    """Remove an item that was a mistake."""
    with _needs_locked(p) as items:
        ok = N.drop(items, a.id)
    if not ok:
        print(f"no item has the id {a.id}", file=sys.stderr)
    return 0 if ok else 1


def _local_clock(clock):
    """An ISO deadline in the local time of this machine. Other clock text stays as it is."""
    t = N.clock_time(clock)
    return clock if t is None else time.strftime("%a %b %d %H:%M %Z", time.localtime(t))


def cmd_need_list(p, a):
    """Plain text for the chat: the open items, grouped as on the page. Each number has its full URL:
    the numbered groups, the links of an item, and each #N in its texts."""
    lines = []
    found = N.sections(N.load(p.needs))
    for kind, name, groups in found:
        if kind or len(found) > 1:                       # a list with no kinds has no section lines
            lines.append(f"== {name} ==")
        for key, title, rows in groups:
            head = [f"#{key}", title, "- " + V.PR_URL.format(n=key)] if isinstance(key, int) else [key, title]
            lines.append(" ".join(x for x in head if x))
            for i in rows:
                texts = [str(i.get(k) or "") for k in ("ask", "recommendation", "why")]
                parts = ([f"TL;DR: {i['tldr']}"] if i.get("tldr") else []) + [texts[0]] + [f"{label}: {text}" for label, text in (
                    ("rec", texts[1]), ("why", texts[2]), ("type to approve", i.get("word")),
                    ("deadline", _local_clock(i.get("clock")))) if text]
                see = [str(n) for n in i.get("links") or []] + V.PR_REF.findall(" ".join(texts + [str(i.get("tldr") or "")]))
                see = [n for n in dict.fromkeys(see) if n != str(key)]       # each number one time; the group line has its own
                if see:
                    parts.append("see: " + " ".join(V.PR_URL.format(n=n) for n in see))
                if i.get("detail"):
                    parts.append("text: on the page")
                lines.append(f"  {i.get('id')}  " + " | ".join(parts))
    print("\n".join(lines) if lines else "Nothing needs you now.")
    return 0


def _need_text_args(s):
    s.add_argument("--kind", choices=N.KIND_NAMES + ("other",), help="design: a design question; hands: a step that only the human can do")
    s.add_argument("--tldr", help="the one line of the closed row")
    text = s.add_mutually_exclusive_group()
    text.add_argument("--detail", help="the long text of the open row, for example a text to send")
    text.add_argument("--detail-file", help="a file that holds that text; it is read now")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ovsr")
    ap.add_argument("--dir", default=str(Path(__file__).parent))
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("report"); s.add_argument("--from", dest="from_"); s.set_defaults(fn=cmd_report)
    s = sub.add_parser("tick"); s.add_argument("--no-gh", action="store_true"); s.add_argument("--session"); s.add_argument("--next-wake"); s.set_defaults(fn=cmd_tick)
    s = sub.add_parser("sent"); s.add_argument("type"); s.add_argument("session"); s.set_defaults(fn=cmd_sent)
    s = sub.add_parser("assign"); s.add_argument("pr", type=int); s.add_argument("session"); s.add_argument("--hazards"); s.set_defaults(fn=cmd_assign)
    s = sub.add_parser("retire"); s.add_argument("session"); s.set_defaults(fn=cmd_retire)
    s = sub.add_parser("clear"); s.add_argument("id")
    s.add_argument("--snooze", action="store_true", help="keep the item quiet until the PR's head changes")
    s.set_defaults(fn=cmd_clear)
    s = sub.add_parser("snooze"); s.add_argument("session"); s.add_argument("pr", type=_pr_arg); s.add_argument("kind")
    s.add_argument("--hours", type=float, required=True); s.add_argument("reason"); s.set_defaults(fn=cmd_snooze)
    s = sub.add_parser("unsnooze"); s.add_argument("session"); s.add_argument("pr", type=_pr_arg); s.add_argument("kind"); s.set_defaults(fn=cmd_unsnooze)
    s = sub.add_parser("rule"); s.add_argument("text"); s.set_defaults(fn=cmd_rule)
    s = sub.add_parser("attention"); s.add_argument("session"); s.add_argument("kind"); s.add_argument("pr"); s.add_argument("what"); s.set_defaults(fn=cmd_attention)
    s = sub.add_parser("decision"); s.add_argument("session"); s.add_argument("pr"); s.add_argument("quote"); s.set_defaults(fn=cmd_decision)
    s = sub.add_parser("intro"); s.add_argument("session"); s.set_defaults(fn=cmd_intro)
    s = sub.add_parser("rebuild"); s.set_defaults(fn=cmd_rebuild)
    s = sub.add_parser("drift"); s.add_argument("pr", type=int); s.set_defaults(fn=cmd_drift)
    need = sub.add_parser("need", help="the human's action items, shown first on the dashboard").add_subparsers(dest="need", required=True)
    s = need.add_parser("add"); s.add_argument("--group", required=True, help="an issue or PR number, or a topic text")
    s.add_argument("--title"); s.add_argument("--ask", required=True); s.add_argument("--rec"); s.add_argument("--why")
    s.add_argument("--word", help="the short phrase the human types to approve"); s.add_argument("--clock", help="a deadline: text or an ISO time")
    s.add_argument("--link", type=int, nargs="+", action="extend", default=[]); s.set_defaults(fn=cmd_need_add)
    _need_text_args(s)
    s = need.add_parser("set", help="change fields of an open item"); s.add_argument("id")
    for arg in ("--title", "--ask", "--rec", "--why", "--word", "--clock"):
        s.add_argument(arg)
    _need_text_args(s); s.set_defaults(fn=cmd_need_set)
    s = need.add_parser("done"); s.add_argument("id"); s.add_argument("--note"); s.set_defaults(fn=cmd_need_done)
    s = need.add_parser("drop"); s.add_argument("id"); s.set_defaults(fn=cmd_need_drop)
    s = need.add_parser("list"); s.set_defaults(fn=cmd_need_list)
    a = ap.parse_args(argv)
    try:
        return a.fn(Paths(a.dir), a)
    except N.NeedsError as err:          # a bad needs.json: say so and leave the file as it is
        print(err, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
