"""The only place gh is called. Writes the prs part of state.json and looks up PRs for worktree branches."""
import argparse
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import state as S

from config import CFG

REPO = CFG["repo"]
GATING_BOT = CFG["gating_bot"]
ADVISORY_BOT = CFG["advisory_bot"]
GATING_CHECK = CFG["gating_check"]
ROUND_CAP = int(CFG["round_cap"])
WORKERS = int(CFG["gh_workers"])
TIMEOUT = float(CFG["gh_timeout_s"])
PR_FIELDS = "author,title,headRefOid,headRefName,url,state,isDraft,mergeable,labels,reviews,reviewRequests,statusCheckRollup,updatedAt,mergedAt,closedAt,commits,comments"
THREADS_QUERY = ("query($o:String!,$r:String!,$n:Int!,$after:String){repository(owner:$o,name:$r)"
                 "{pullRequest(number:$n){author{login} reviewThreads(first:100,after:$after)"
                 "{nodes{isResolved comments(last:1){nodes{author{login}}}} pageInfo{hasNextPage endCursor}}}}}")
GOOD = {"SUCCESS", "SKIPPED", "NEUTRAL"}
BAD = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}


def _run(cmd):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)   # kills gh on timeout
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"timed out after {TIMEOUT:g}s: {' '.join(cmd[:3])}") from None
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or f"exit {out.returncode}")
    return out.stdout


def _pmap(fn, items):
    """fn over items on WORKERS threads; results in input order."""
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        return list(pool.map(fn, items))


IGNORED_CONTEXTS = set(CFG["ignored_check_contexts"])  # e.g. tide: merge-pool state, PENDING until merge, not a CI check


def _latest_runs(rollup):
    """A re-run check leaves its cancelled or failed predecessor in the roll-up; keep the latest run per name."""
    latest = {}
    for c in rollup:
        if c.get("__typename") == "CheckRun" and c.get("name"):
            key = ("run", c["name"])
            if key not in latest or (c.get("startedAt") or "") > (latest[key].get("startedAt") or ""):
                latest[key] = c
        else:
            latest[("ctx", c.get("context"), id(c))] = c
    return list(latest.values())


def checks_state(rollup):
    rollup = _latest_runs([c for c in (rollup or []) if c.get("context") not in IGNORED_CONTEXTS])
    if not rollup:
        return "none"
    red = pending = False
    for c in rollup:
        if c.get("__typename") == "StatusContext":
            st = c.get("state")
            if st in ("FAILURE", "ERROR"):
                red = True
            elif st in ("PENDING", "EXPECTED"):
                pending = True
        else:
            if c.get("status") != "COMPLETED":
                pending = True
            elif c.get("conclusion") in BAD:
                red = True
    return "red" if red else "pending" if pending else "green"


def last_activity(pr):
    """The latest real event: a commit, a comment, or a review. updatedAt moves for invisible reasons."""
    events = [c.get("committedDate") for c in pr.get("commits") or []]
    events += [c.get("createdAt") for c in pr.get("comments") or []]
    events += [r.get("submittedAt") for r in pr.get("reviews") or []]
    events = [e for e in events if e]
    return max(events) if events else pr.get("updatedAt")


def _rounds(reviews, login):
    """One round per distinct commit the bot reviewed; a duplicate submission on the same commit is not a new round."""
    if not login:                     # no such bot configured
        return 0
    commits = set()
    n = 0
    for r in reviews:
        if ((r.get("author") or {}).get("login")) != login:
            continue
        oid = (r.get("commit") or {}).get("oid")
        if oid is None:
            n += 1
        elif oid not in commits:
            commits.add(oid)
            n += 1
    return n


def gating_check(rollup):
    """The gating bot's check run on the head: its conclusion, PENDING while it runs, None when absent."""
    runs = [c for c in _latest_runs(rollup or []) if c.get("__typename") == "CheckRun" and GATING_CHECK
            and c.get("name") == GATING_CHECK]
    if not runs:
        return None
    return runs[0].get("conclusion") if runs[0].get("status") == "COMPLETED" else "PENDING"


def bot_read_head(pr):
    """Whether the gating bot's latest review is on the head commit; None when it never reviewed."""
    mine = [r for r in pr.get("reviews") or [] if (r.get("author") or {}).get("login") == GATING_BOT]
    if not GATING_BOT or not mine:
        return None
    last = max(mine, key=lambda r: r.get("submittedAt") or "")
    return (last.get("commit") or {}).get("oid") == pr.get("headRefOid")


def _is_bot(login):
    return login in (GATING_BOT, ADVISORY_BOT) or login.endswith("[bot]") or "bot" in login.lower() \
        or login in ("google-oss-prow", "github-actions", "k8s-ci-robot")


# Each GitHub account can review or comment on a public repository. Only a person with standing on the repository
# (this authorAssociation) counts as a human reviewer.
TRUSTED_ASSOCIATIONS = ("OWNER", "MEMBER", "COLLABORATOR")


def _human_comments(pr):
    """Plain PR comments from people other than the author: a reviewer's question often comes this way, not as a review."""
    author = (pr.get("author") or {}).get("login")
    return [c for c in pr.get("comments") or []
            if (login := (c.get("author") or {}).get("login")) and login != author and not _is_bot(login)
            and c.get("authorAssociation") in TRUSTED_ASSOCIATIONS]


def _human_reviews(pr):
    author = (pr.get("author") or {}).get("login")
    bots = {GATING_BOT, ADVISORY_BOT, author}
    return [r for r in pr.get("reviews") or []
            if (login := (r.get("author") or {}).get("login")) and login not in bots and not login.endswith("[bot]")
            and r.get("authorAssociation") in TRUSTED_ASSOCIATIONS]


def human_reviewed(pr):
    """Someone other than the author and the bots left a review. The author's thread replies are reviews too."""
    author = (pr.get("author") or {}).get("login")
    bots = {GATING_BOT, ADVISORY_BOT, author}
    return any((login := (r.get("author") or {}).get("login")) and login not in bots and not login.endswith("[bot]")
               and r.get("authorAssociation") in TRUSTED_ASSOCIATIONS
               for r in pr.get("reviews") or [])


def rerequest_due(pr):
    """Humans whose last review (comment or changes requested) is older than the head commit and who are not asked
    again: after the author answered them, only a fresh request puts the PR back in their queue."""
    pushed = max((c.get("committedDate") or "" for c in pr.get("commits") or []), default="")
    asked = {r.get("login") for r in pr.get("reviewRequests") or []}
    last = {}
    for r in _human_reviews(pr):
        last[r["author"]["login"]] = r
    return sorted(login for login, r in last.items()
                  if r.get("state") in ("COMMENTED", "CHANGES_REQUESTED") and (r.get("submittedAt") or "") < pushed
                  and login not in asked)


def classify_pr(pr, unresolved, unanswered=None):
    labels = {l["name"] for l in pr.get("labels", [])}
    reviews = pr.get("reviews", [])
    return {
        "title": pr.get("title"),
        "head": (pr.get("headRefOid") or "")[:8] or None,
        "branch": pr.get("headRefName"),
        "url": pr.get("url"),
        "state": pr.get("state"),
        "draft": bool(pr.get("isDraft")),
        "mergeable": pr.get("mergeable"),
        "checks": checks_state(pr.get("statusCheckRollup") or []),
        "unresolved_threads": unresolved,
        # unresolved threads whose last word is not the PR author's: a declined finding the author answered waits
        # on a reviewer, not on the owner (None when unknown; signals then fall back to unresolved_threads)
        "unanswered_threads": unanswered,
        "rounds": _rounds(reviews, GATING_BOT),
        "advisory_rounds": _rounds(reviews, ADVISORY_BOT),
        "gating_check": gating_check(pr.get("statusCheckRollup") or []),
        "bot_read_head": bot_read_head(pr),
        "human_reviewed": human_reviewed(pr),
        "human_reviews": len(_human_reviews(pr)),
        "rerequest_due": rerequest_due(pr),
        "human_comments": len(_human_comments(pr)),
        "last_human_commenter": ((_human_comments(pr) or [{}])[-1].get("author") or {}).get("login"),
        "last_human_reviewer": ((_human_reviews(pr) or [{}])[-1].get("author") or {}).get("login"),
        "hold": "do-not-merge/hold" in labels,
        "lgtm": "lgtm" in labels,
        "approved": "approved" in labels,
        "reviewers": [r.get("login") or r.get("name") for r in pr.get("reviewRequests", [])],
        "last_activity": last_activity(pr),
        "updated_at": pr.get("updatedAt"),
        "merged_at": pr.get("mergedAt"),
        "closed_at": pr.get("closedAt"),
    }


def compute_drift(row):
    b = row.get("owner_belief")
    if not b:
        return None
    parts = []
    if b.get("rounds") is not None and row.get("rounds") is not None and b["rounds"] != row["rounds"]:
        parts.append(f"owner says rounds {b['rounds']}, GitHub {row['rounds']}")
    if b.get("threads") is not None and row.get("unresolved_threads") is not None and b["threads"] != row["unresolved_threads"]:
        parts.append(f"owner says threads {b['threads']}, GitHub {row['unresolved_threads']}")
    if b.get("hold") is not None and row.get("hold") is not None and b["hold"] != row["hold"]:
        parts.append("owner says hold, GitHub has no hold" if b["hold"] else "owner says no hold, GitHub has hold")
    return "; ".join(parts) or None


def fetch_pr(number):
    return json.loads(_run(["gh", "pr", "view", str(number), "-R", REPO, "--json", PR_FIELDS]))


def _graphql_threads(variables):
    cmd = ["gh", "api", "graphql", "-f", f"query={THREADS_QUERY}"]
    for k, v in variables.items():
        if v is not None:
            cmd += ["-F" if isinstance(v, int) else "-f", f"{k}={v}"]
    return json.loads(_run(cmd))


def fetch_threads(number, graphql=_graphql_threads):
    """(unresolved, unanswered): unanswered counts unresolved threads whose last comment is not by the PR author."""
    owner, name = REPO.split("/")
    after, unresolved, unanswered = None, 0, 0
    while True:
        out = graphql({"o": owner, "r": name, "n": number, "after": after})
        pr = out["data"]["repository"]["pullRequest"]
        author = (pr.get("author") or {}).get("login")
        threads = pr["reviewThreads"]
        for t in threads["nodes"]:
            if t["isResolved"]:
                continue
            unresolved += 1
            last = ((t.get("comments") or {}).get("nodes") or [{}])[-1]
            if author is None or (last.get("author") or {}).get("login") != author:
                unanswered += 1
        if not threads["pageInfo"]["hasNextPage"]:
            return unresolved, unanswered
        after = threads["pageInfo"]["endCursor"]


def fetch_unresolved(number, graphql=_graphql_threads):
    return fetch_threads(number, graphql)[0]


def _numbers(extra):
    out = _run(["gh", "pr", "list", "-R", REPO, "--state", "open", *extra, "--json", "number", "--jq", ".[].number"])
    return [int(x) for x in out.split()]


LIST_CMDS = {name: (lambda extra=extra: _numbers(extra)) for name, extra in CFG["scope_queries"].items()}


def scope_hits(list_cmds=LIST_CMDS):
    """{search name: PR numbers it found}; a search that fails is left out."""
    hits = {}
    for name, fn in list_cmds.items():
        try:
            hits[name] = set(fn())
        except RuntimeError as e:
            print(f"scope list failed: {e}", file=sys.stderr)
    return hits


SETTLED_AFTER_HOURS = 24  # a PR merged or closed longer ago than this is not fetched again; GitHub has nothing new on it
NOT_A_PR_ERROR = "Could not resolve to a PullRequest"   # GitHub's answer for a number that is not a pull request


def settled(row, now=None):
    """A merged or closed PR whose end is older than SETTLED_AFTER_HOURS, or a number GitHub says is not a PR (an
    issue number from a report). A row with no readable end time is not."""
    if row.get("state") == S.NOT_A_PR:
        return True
    if row.get("state") not in ("MERGED", "CLOSED"):
        return False
    end = row.get("merged_at") or row.get("closed_at")
    try:
        ended = S.parse_iso(end)
    except (AttributeError, TypeError, ValueError):
        return False
    return (now or datetime.now(timezone.utc)) - ended > timedelta(hours=SETTLED_AFTER_HOURS)


def apply_scopes(state, found, now=None):
    """Every PR to snapshot: each row that is not settled, plus every search hit (a reopened PR comes back that
    way). Also records on each PR row which searches found it (`scopes`), for the dashboard's groups. A search
    that failed leaves every row's mark for it as it was."""
    for row in state["prs"].values():      # a row that got the not-a-PR answer before the NOT_A_PR mark existed
        if row.get("state") is None and NOT_A_PR_ERROR in (row.get("snapshot_error") or ""):
            row.update(state=S.NOT_A_PR, snapshot_error=None)
    nums = {int(n) for n, row in state["prs"].items() if not settled(row, now)}
    for name, hits in found.items():
        nums |= hits
        for n in hits:
            S.pr(state, n)
        for n, row in state["prs"].items():
            marks = [s for s in (row["scopes"] or []) if s != name]
            row["scopes"] = marks + [name] if int(n) in hits else marks
    return nums


def scope_numbers(state, list_cmds=LIST_CMDS):
    return apply_scopes(state, scope_hits(list_cmds))


def fetch_all(numbers, fetch_pr=fetch_pr, fetch_unresolved=fetch_threads, sleep=time.sleep):
    """{n: classified row, or the exception that stopped it}, fetched in parallel; one PR failing never fails another."""
    def one(n):
        try:
            pr = fetch_pr(n)
            t = fetch_unresolved(n)           # (unresolved, unanswered), or a bare unresolved count from a stub
            unresolved, unanswered = t if isinstance(t, tuple) else (t, None)
            return classify_pr(pr, unresolved, unanswered)
        except Exception as e:
            return e
    nums = sorted(numbers)
    fetched = dict(zip(nums, _pmap(one, nums)))
    _retry_unknown_mergeable(fetched, fetch_pr, sleep)
    return fetched


MERGEABLE_RETRY_WAIT = 5   # seconds; GitHub computes mergeability lazily, so the first read after main moves says UNKNOWN


def _retry_unknown_mergeable(fetched, fetch_pr, sleep):
    """The first read asked GitHub to compute mergeability; one re-read after a short wait usually has it."""
    unknown = [n for n, row in fetched.items()
               if isinstance(row, dict) and row.get("state") == "OPEN" and row.get("mergeable") == "UNKNOWN"]
    if not unknown:
        return
    sleep(MERGEABLE_RETRY_WAIT)

    def reread(n):
        try:
            return fetch_pr(n).get("mergeable")
        except Exception:
            return None
    for n, value in zip(unknown, _pmap(reread, unknown)):
        if value:
            fetched[n]["mergeable"] = value


def _changes(n, before, got):
    """What moved between the stored row and a fresh fetch, for the owner's notices. Only a real old value counts:
    a row seen for the first time, or one whose fetch failed, has nothing to compare."""
    out = []
    if before.get("state") == "OPEN" and got.get("state") == "MERGED":
        out.append({"pr": n, "kind": "merged", "at": got.get("merged_at")})
    elif before.get("state") == "OPEN" and got.get("state") == "CLOSED":
        out.append({"pr": n, "kind": "closed", "at": got.get("closed_at")})
    elif got.get("state") == "OPEN" and before.get("rounds") is not None \
            and (got.get("rounds") or 0) > before["rounds"]:
        out.append({"pr": n, "kind": "new-round", "round": got["rounds"]})
    if got.get("state") == "OPEN" and before.get("human_reviews") is not None \
            and (got.get("human_reviews") or 0) > before["human_reviews"]:
        out.append({"pr": n, "kind": "human-review", "by": got.get("last_human_reviewer")})
    if got.get("state") == "OPEN" and before.get("human_comments") is not None \
            and (got.get("human_comments") or 0) > before["human_comments"]:
        out.append({"pr": n, "kind": "human-review", "by": got.get("last_human_commenter")})
    return out


def apply_snapshot(state, fetched, now=None):
    now = now or S.now_iso()
    result = {"updated": [], "errors": {}, "changes": []}
    for n, got in sorted(fetched.items()):
        row = S.pr(state, n)
        if isinstance(got, Exception):  # keep the old row, record why
            if NOT_A_PR_ERROR in str(got) and row.get("state") in (None, S.NOT_A_PR):
                # an issue number that a report cited: not an error and not an open PR. A row that GitHub
                # read as a PR before keeps its state.
                row.update(state=S.NOT_A_PR, snapshot_error=None)
                continue
            row["snapshot_error"] = str(got)
            result["errors"][n] = str(got)
            continue
        prev = row.get("rounds")
        result["changes"] += _changes(n, row, got)
        row.update(got)
        row["rounds_prev"] = prev
        row["snapshot_error"] = None
        row["drift"] = compute_drift(row)
        result["updated"].append(n)
    state["updated"] = now
    return result


def snapshot(state, numbers, fetch_pr=fetch_pr, fetch_unresolved=fetch_threads, now=None, sleep=time.sleep):
    return apply_snapshot(state, fetch_all(numbers, fetch_pr, fetch_unresolved, sleep), now)


BRANCH_PR_FIELDS = "number,state,headRefName,headRefOid,headRepositoryOwner,url,updatedAt"


def _pick(candidates):
    """Several PRs can share a branch name over time: the open one wins, else the newest."""
    return max(candidates, key=lambda p: (p["state"] == "OPEN", p.get("updatedAt") or "")) if candidates else None


def branch_prs(rows, run=_run):
    """PRs for worktree branches: {(repo, branch): pr}, plus errors keyed by repo (the list failed) or (repo, branch).

    One `--author @me` list per repo covers most branches; a per-branch query covers PRs someone else opened.
    A PR only matches when its head is on the worktree's fork, so another person's same-named branch never does.
    """
    found, errors = {}, {}
    by_repo = {}
    for r in rows:
        by_repo.setdefault(r["repo"], {})[r["branch"]] = r.get("fork_owner")

    def matches(p, branch, owner):
        head_owner = (p.get("headRepositoryOwner") or {}).get("login")
        return p.get("headRefName") == branch and (owner is None or head_owner is None or head_owner.lower() == owner.lower())

    def row(repo, p):
        return {"repo": repo, "number": p["number"], "state": p["state"], "url": p.get("url"), "head_oid": p.get("headRefOid")}

    def by_head(repo, branch, owner):
        try:
            return _pick([p for p in json.loads(run(["gh", "pr", "list", "-R", repo, "--state", "all", "--head", branch,
                                                     "--json", BRANCH_PR_FIELDS])) if matches(p, branch, owner)])
        except (RuntimeError, ValueError) as e:
            return e

    for repo, branches in by_repo.items():
        try:
            mine = json.loads(run(["gh", "pr", "list", "-R", repo, "--state", "all", "--author", "@me",
                                   "--limit", "200", "--json", BRANCH_PR_FIELDS]))
        except (RuntimeError, ValueError) as e:
            errors[repo] = str(e)
            continue
        hits = {branch: _pick([p for p in mine if matches(p, branch, owner)]) for branch, owner in branches.items()}
        rest = [branch for branch, hit in hits.items() if hit is None]
        hits.update(zip(rest, _pmap(lambda b: by_head(repo, b, branches[b]), rest)))
        for branch, hit in hits.items():
            if isinstance(hit, Exception):
                errors[(repo, branch)] = str(hit)
            elif hit:
                found[(repo, branch)] = row(repo, hit)
    return found, errors


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", default=str(Path(__file__).parent / "state.json"))
    ap.add_argument("numbers", nargs="*", type=int)
    a = ap.parse_args(argv)
    hits = {} if a.numbers else scope_hits()
    fetched = fetch_all(set(a.numbers) or apply_scopes(S.load_state(a.state), hits))
    with S.locked(a.state):            # the network work is done; apply it to the state as it is now
        state = S.load_state(a.state)
        apply_scopes(state, hits)
        result = apply_snapshot(state, fetched)
        S.save_state(state, a.state)
    print(json.dumps(result))
    return 1 if result["errors"] and not result["updated"] else 0


if __name__ == "__main__":
    sys.exit(main())
