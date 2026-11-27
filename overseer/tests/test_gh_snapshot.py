# overseer/tests/test_gh_snapshot.py
import json
from pathlib import Path

import gh_snapshot as G
import state as S

FIX = json.loads((Path(__file__).parent / "fixtures" / "pr129.json").read_text())
T0 = "2026-10-01T20:00:00Z"


def test_checks_state():
    assert G.checks_state([]) == "none"
    assert G.checks_state([{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"}]) == "green"
    assert G.checks_state([{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "FAILURE"},
                           {"__typename": "CheckRun", "status": "IN_PROGRESS", "conclusion": None}]) == "red"
    assert G.checks_state([{"__typename": "CheckRun", "status": "IN_PROGRESS", "conclusion": None}]) == "pending"
    assert G.checks_state([{"__typename": "StatusContext", "state": "SUCCESS"}]) == "green"
    assert G.checks_state([{"__typename": "StatusContext", "state": "PENDING"}]) == "pending"
    assert G.checks_state([{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SKIPPED"},
                           {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "NEUTRAL"}]) == "green"


def test_classify_real_pr():
    row = G.classify_pr(FIX, unresolved=0)
    assert row["title"].startswith("fix(operator)")
    assert row["head"] == FIX["headRefOid"][:8]
    assert row["branch"] == "fix/worker-budget-concurrency"
    assert row["rounds"] == len({r["commit"]["oid"] for r in FIX["reviews"] if r["author"]["login"] == G.GATING_BOT})
    assert row["advisory_rounds"] == len({r["commit"]["oid"] for r in FIX["reviews"] if r["author"]["login"] == G.ADVISORY_BOT})
    labels = {l["name"] for l in FIX["labels"]}
    assert row["approved"] is ("approved" in labels) and row["lgtm"] is ("lgtm" in labels) and row["hold"] is ("do-not-merge/hold" in labels)
    assert row["reviewers"] == [r.get("login") or r.get("name") for r in FIX["reviewRequests"]]
    assert row["unresolved_threads"] == 0
    assert row["checks"] in ("green", "pending")      # frozen mid Tide-retest; the roll-up logic has its own tests
    assert row["state"] == "OPEN" and row["draft"] is False
    assert row["updated_at"] == FIX["updatedAt"]


def test_labels_drive_hold_lgtm_approved():
    pr = dict(FIX, labels=[{"name": "lgtm"}, {"name": "do-not-merge/hold"}])
    row = G.classify_pr(pr, 0)
    assert row["lgtm"] is True and row["hold"] is True and row["approved"] is False


def test_compute_drift():
    assert G.compute_drift({"rounds": 5, "unresolved_threads": 0, "hold": False, "owner_belief": None}) is None
    assert G.compute_drift({"rounds": 5, "unresolved_threads": 0, "hold": False,
                            "owner_belief": {"rounds": 5, "threads": 0, "hold": False}}) is None
    d = G.compute_drift({"rounds": 6, "unresolved_threads": 2, "hold": False,
                         "owner_belief": {"rounds": 5, "threads": 0, "hold": None}})
    assert "rounds 5" in d and "GitHub 6" in d and "threads 0" in d and "GitHub 2" in d
    assert G.compute_drift({"rounds": 6, "unresolved_threads": 2, "hold": True,
                            "owner_belief": {"rounds": None, "threads": None, "hold": False}}) == "owner says no hold, GitHub has hold"


def test_snapshot_merges_and_survives_a_failed_fetch():
    s = S.empty_state()
    S.pr(s, 129)["owner"] = "worker-54"
    S.pr(s, 129)["owner_belief"] = {"rounds": 5, "threads": 0, "hold": False}
    S.pr(s, 9999)["title"] = "old title"

    def fetch_pr(n):
        if n == 9999:
            raise RuntimeError("HTTP 502")
        return FIX

    result = G.snapshot(s, {129, 9999}, fetch_pr, lambda n: 0, T0)
    assert result["updated"] == [129] and list(result["errors"]) == [9999]
    assert s["prs"]["129"]["owner"] == "worker-54"
    assert s["prs"]["129"]["rounds"] == G.classify_pr(FIX, 0)["rounds"]
    assert s["prs"]["129"]["snapshot_error"] is None
    assert s["prs"]["9999"]["title"] == "old title"
    assert s["prs"]["9999"]["snapshot_error"] == "HTTP 502"
    d = s["prs"]["129"]["drift"]
    assert d is None if s["prs"]["129"]["rounds"] == 5 else "GitHub" in d


def test_scope_numbers_unions_lists_and_state():
    s = S.empty_state()
    S.pr(s, 5)
    cmds = {"prs": lambda: [5, 6], "reviews": lambda: [7], "reviewed": lambda: []}
    assert G.scope_numbers(s, cmds) == {5, 6, 7}


def test_settled_prs_are_not_fetched_again_unless_a_search_finds_them():
    from datetime import datetime, timezone
    now = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)
    s = S.empty_state()
    for n, state, end in [(1, "OPEN", None), (2, "MERGED", "2026-10-26T06:00:00Z"),
                          (3, "MERGED", "2026-10-24T06:00:00Z"), (4, "CLOSED", "2026-10-20T00:00:00Z"),
                          (5, "MERGED", None)]:
        S.pr(s, n)
        s["prs"][str(n)].update(state=state, merged_at=end if state == "MERGED" else None,
                                closed_at=end)
    assert G.apply_scopes(s, {}, now=now) == {1, 2, 5}      # 3 and 4 ended over a day ago; 5 has no end time
    assert G.apply_scopes(s, {"prs": {4}}, now=now) == {1, 2, 4, 5}   # a search hit, e.g. a reopened PR, comes back
    S.pr(s, 6)   # an issue number from a report: GitHub says it is not a PR
    s["prs"]["6"]["snapshot_error"] = "GraphQL: Could not resolve to a PullRequest with the number of 6."
    assert G.apply_scopes(s, {}, now=now) == {1, 2, 5}
    assert s["prs"]["6"]["state"] == S.NOT_A_PR and s["prs"]["6"]["snapshot_error"] is None   # a row from before the mark gets it


def test_a_number_that_is_not_a_pr_is_marked_and_not_fetched_again():
    s = S.empty_state()
    S.pr(s, 131).update(owner="worker-1", snapshot_error="HTTP 502")   # an issue number from a report, with an earlier error
    S.pr(s, 5).update(state="OPEN")

    def fetch_pr(n):
        raise RuntimeError(f"GraphQL: Could not resolve to a PullRequest with the number of {n}. (repository.pullRequest)")

    res = G.snapshot(s, {5, 131}, fetch_pr, lambda n: 0, T0)
    assert res["updated"] == [] and list(res["errors"]) == [5]          # 131 is not an error
    assert s["prs"]["131"]["state"] == S.NOT_A_PR and s["prs"]["131"]["snapshot_error"] is None
    assert s["prs"]["131"]["owner"] == "worker-1"
    assert s["prs"]["5"]["state"] == "OPEN" and s["prs"]["5"]["snapshot_error"]   # GitHub read it as a PR before: it stays one
    assert G.apply_scopes(s, {}) == {5}
    res = G.snapshot(s, {131}, fetch_pr, lambda n: 0, T0)               # asked by number: the same answer, the same mark
    assert res["errors"] == {} and s["prs"]["131"]["snapshot_error"] is None


def test_tide_context_is_merge_pool_state_not_a_check():
    assert G.checks_state([{"__typename": "StatusContext", "context": "tide", "state": "PENDING"},
                           {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"}]) == "green"
    assert G.checks_state([{"__typename": "StatusContext", "context": "tide", "state": "PENDING"}]) == "none"


def test_snapshot_keeps_previous_rounds_for_delta_detection():
    s = S.empty_state()
    G.snapshot(s, {129}, lambda n: FIX, lambda n: 0, T0)
    assert s["prs"]["129"]["rounds_prev"] is None
    G.snapshot(s, {129}, lambda n: FIX, lambda n: 0, T0)
    assert s["prs"]["129"]["rounds_prev"] == s["prs"]["129"]["rounds"]


def test_fetch_unresolved_paginates_past_100_threads():
    pages = [
        {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [{"isResolved": True}] * 99 + [{"isResolved": False}],
                                                                   "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}}}}},
        {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [{"isResolved": False}, {"isResolved": False}],
                                                                   "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}},
    ]
    seen = []
    def graphql(variables):
        seen.append(variables.get("after"))
        return pages.pop(0)
    assert G.fetch_unresolved(2056, graphql=graphql) == 3
    assert seen == [None, "c1"]


def test_fetch_threads_counts_unanswered_by_last_comment_author():
    def node(resolved, last):
        return {"isResolved": resolved, "comments": {"nodes": [{"author": {"login": last}}]}}
    page = {"data": {"repository": {"pullRequest": {"author": {"login": "pr-author"}, "reviewThreads": {
        "nodes": [node(True, "review-bot"), node(False, "pr-author"), node(False, "review-bot"),
                  node(False, "a-reviewer")],
        "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}}
    assert G.fetch_threads(1, graphql=lambda v: page) == (3, 2)   # the author's own reply leaves one waiting on a reviewer


def test_fetch_all_takes_a_threads_pair_or_a_bare_count():
    pair = G.fetch_all({2077}, lambda n: FIX, lambda n: (2, 0))[2077]
    assert (pair["unresolved_threads"], pair["unanswered_threads"]) == (2, 0)
    bare = G.fetch_all({2077}, lambda n: FIX, lambda n: 2)[2077]
    assert (bare["unresolved_threads"], bare["unanswered_threads"]) == (2, None)


def test_superseded_check_runs_do_not_count():
    rollup = [{"__typename": "CheckRun", "name": "classify", "status": "COMPLETED", "conclusion": "CANCELLED", "startedAt": "2026-10-01T18:47:10Z"},
              {"__typename": "CheckRun", "name": "classify", "status": "COMPLETED", "conclusion": "SUCCESS", "startedAt": "2026-10-01T18:51:20Z"}]
    assert G.checks_state(rollup) == "green"
    assert G.checks_state(list(reversed(rollup))) == "green"        # order in the roll-up does not matter
    rollup[1]["conclusion"] = "FAILURE"
    assert G.checks_state(rollup) == "red"                            # the latest run is what counts


def test_last_activity_is_the_latest_real_event_not_updated_at():
    pr = dict(FIX, updatedAt="2026-10-02T00:00:00Z")                  # updatedAt bumped by nothing visible
    row = G.classify_pr(pr, 0)
    expected = max([c["committedDate"] for c in FIX["commits"]] + [c["createdAt"] for c in FIX["comments"]]
                   + [r["submittedAt"] for r in FIX["reviews"]])
    assert row["last_activity"] == expected
    assert row["updated_at"] == "2026-10-02T00:00:00Z"
    bare = G.classify_pr({"updatedAt": "2026-10-01T00:00:00Z"}, 0)   # nothing but updatedAt: fall back to it
    assert bare["last_activity"] == "2026-10-01T00:00:00Z"


def test_scope_numbers_marks_which_search_found_each_pr():
    s = S.empty_state()
    S.pr(s, 5)["scopes"] = ["reviewed"]                  # found by a search last tick, not this one
    S.pr(s, 9)["scopes"] = ["review_requested"]
    def broken():
        raise RuntimeError("HTTP 502")
    cmds = {"mine": lambda: [6], "review_requested": broken, "reviewed": lambda: [7]}
    assert G.scope_numbers(s, cmds) == {5, 6, 7, 9}
    assert s["prs"]["6"]["scopes"] == ["mine"] and s["prs"]["7"]["scopes"] == ["reviewed"]
    assert s["prs"]["5"]["scopes"] == []                 # dropped out of the search: no longer in that group
    assert s["prs"]["9"]["scopes"] == ["review_requested"]   # that search failed: keep last tick's answer
    assert S.pr(S.empty_state(), 1)["scopes"] is None        # never searched: not the same as found by none


def test_optional_next_lane_does_not_make_a_pr_red():
    rollup = [{"__typename": "StatusContext", "context": "pull-widget-smoke-test-next", "state": "FAILURE"},
              {"__typename": "StatusContext", "context": "pull-widget-smoke-test", "state": "SUCCESS"}]
    assert G.checks_state(rollup) == "green"


def test_rounds_count_distinct_commits_not_duplicate_submissions():
    pr = dict(FIX)
    bot = [r for r in FIX["reviews"] if r["author"]["login"] == G.GATING_BOT]
    pr["reviews"] = FIX["reviews"] + [dict(bot[0])]          # the bot submitted twice on the same commit
    assert G.classify_pr(pr, 0)["rounds"] == G.classify_pr(FIX, 0)["rounds"]
    assert G.classify_pr(FIX, 0)["rounds"] == len({r["commit"]["oid"] for r in bot})


def test_snapshot_fetches_in_parallel_keeps_order_and_isolates_a_failure(monkeypatch):
    import threading
    import time
    monkeypatch.setattr(G, "WORKERS", 8)
    together = threading.Barrier(3, timeout=5)      # breaks unless all three fetches run at once

    def fetch_pr(n):
        together.wait()
        time.sleep(0.01 * (4 - n))                  # later numbers finish first
        if n == 2:
            raise RuntimeError("HTTP 502")
        return FIX

    s = S.empty_state()
    result = G.snapshot(s, {3, 1, 2}, fetch_pr, lambda n: 0, T0)
    assert result["updated"] == [1, 3] and result["errors"] == {2: "HTTP 502"}
    assert s["prs"]["2"]["snapshot_error"] == "HTTP 502" and s["prs"]["3"]["snapshot_error"] is None


def test_a_gh_call_that_hangs_is_killed_and_recorded_as_that_prs_error(monkeypatch):
    import time
    monkeypatch.setattr(G, "TIMEOUT", 0.2)
    started = time.monotonic()
    try:
        G._run(["sleep", "5"])
        assert False, "no timeout"
    except RuntimeError as e:
        assert "timed out after 0.2s" in str(e)
    assert time.monotonic() - started < 2

    def hang(cmd, **kw):
        raise G.subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr(G.subprocess, "run", hang)
    s = S.empty_state()
    result = G.snapshot(s, {7}, now=T0)              # the real fetch_pr and fetch_unresolved, through _run
    assert result["updated"] == [] and result["errors"][7].startswith("timed out after 0.2s: gh pr view")
    assert s["prs"]["7"]["snapshot_error"] == result["errors"][7]


def test_snapshot_reports_a_merge_and_a_new_round_once():
    s = S.empty_state()
    S.pr(s, 5).update(state="OPEN", rounds=1)
    S.pr(s, 6).update(state="OPEN", rounds=1)
    res = G.apply_snapshot(s, {5: {"state": "MERGED", "rounds": 1, "merged_at": "2026-10-15T20:00:00Z"},
                               6: {"state": "OPEN", "rounds": 2}}, T0)
    assert res["changes"] == [{"pr": 5, "kind": "merged", "at": "2026-10-15T20:00:00Z"},
                              {"pr": 6, "kind": "new-round", "round": 2}]
    res = G.apply_snapshot(s, {5: {"state": "MERGED", "rounds": 1}, 6: {"state": "OPEN", "rounds": 2}}, T0)
    assert res["changes"] == []                     # the same facts again are not news


def test_snapshot_reports_nothing_without_a_real_old_value():
    s = S.empty_state()
    res = G.apply_snapshot(s, {7: {"state": "MERGED", "rounds": 3}}, T0)     # first sight of the PR
    assert res["changes"] == []
    S.pr(s, 8).update(state="OPEN", rounds=1)
    res = G.apply_snapshot(s, {8: RuntimeError("HTTP 502")}, T0)            # failed fetch
    assert res["changes"] == [] and s["prs"]["8"]["state"] == "OPEN"


def test_snapshot_tells_a_close_from_a_merge():
    s = S.empty_state()
    S.pr(s, 9).update(state="OPEN", rounds=0)
    res = G.apply_snapshot(s, {9: {"state": "CLOSED", "rounds": 0, "closed_at": "2026-10-15T21:00:00Z"}}, T0)
    assert res["changes"] == [{"pr": 9, "kind": "closed", "at": "2026-10-15T21:00:00Z"}]


def test_snapshot_rereads_an_unknown_mergeable_once_after_a_wait():
    s = S.empty_state()
    reads, waits = {"n": 0}, []

    def fetch_pr(n):
        reads["n"] += 1
        return {**FIX, "state": "OPEN", "mergeable": "UNKNOWN" if reads["n"] == 1 else "CONFLICTING"}

    G.snapshot(s, {129}, fetch_pr, lambda n: 0, T0, sleep=waits.append)
    assert s["prs"]["129"]["mergeable"] == "CONFLICTING"
    assert waits == [G.MERGEABLE_RETRY_WAIT] and reads["n"] == 2


def test_snapshot_skips_the_wait_when_nothing_is_unknown():
    s = S.empty_state()
    waits = []
    G.snapshot(s, {129}, lambda n: {**FIX, "state": "OPEN", "mergeable": "MERGEABLE"}, lambda n: 0, T0, sleep=waits.append)
    assert waits == [] and s["prs"]["129"]["mergeable"] == "MERGEABLE"


def test_gating_check_bot_read_head_and_human_review():
    run = lambda name, concl, status="COMPLETED", at="2026-10-01T00:00:00Z": {
        "__typename": "CheckRun", "name": name, "conclusion": concl, "status": status, "startedAt": at}
    review = lambda who, oid, at: {"author": {"login": who}, "authorAssociation": "MEMBER", "commit": {"oid": oid},
                                   "submittedAt": at}
    pr = {"author": {"login": "me"}, "headRefOid": "head2", "updatedAt": "2026-10-01T00:00:00Z",
          "statusCheckRollup": [run("AI Review", "SUCCESS"), run("AI Review", "NEUTRAL", at="2026-10-01T01:00:00Z"),
                                run("build", "SUCCESS")],
          "reviews": [review(G.GATING_BOT, "head1", "2026-10-01T00:00:00Z"), review("me", "head2", "2026-10-01T02:00:00Z"),
                      review("helper[bot]", "head2", "2026-10-01T02:00:00Z")]}
    G.GATING_CHECK = "AI Review"
    try:
        row = G.classify_pr(pr, 0)
        assert row["gating_check"] == "NEUTRAL"              # the latest run, not the earlier green one
        assert row["bot_read_head"] is False                 # the bot read head1; the head is head2
        assert row["human_reviewed"] is False                # the author's replies and app bots do not count
        pr["reviews"].append(review("someone", "head2", "2026-10-01T03:00:00Z"))
        pr["statusCheckRollup"].append(run("AI Review", None, status="IN_PROGRESS", at="2026-10-01T04:00:00Z"))
        row = G.classify_pr(pr, 0)
        assert row["human_reviewed"] is True and row["gating_check"] == "PENDING"
        G.GATING_CHECK = ""
        assert G.classify_pr(pr, 0)["gating_check"] is None
    finally:
        G.GATING_CHECK = ""
    assert G.bot_read_head({"reviews": []}) is None


def test_a_new_human_review_is_a_one_shot_change():
    review = lambda who: {"author": {"login": who}, "authorAssociation": "MEMBER", "commit": {"oid": "h"},
                          "submittedAt": "2026-10-01T00:00:00Z"}
    pr = {"author": {"login": "me"}, "headRefOid": "h", "state": "OPEN", "updatedAt": "2026-10-01T00:00:00Z",
          "reviews": [review(G.GATING_BOT), review("me")]}
    before = G.classify_pr(pr, 0)
    assert before["human_reviews"] == 0 and before["last_human_reviewer"] is None
    pr["reviews"].append(review("alice"))
    got = G.classify_pr(pr, 1)
    assert got["human_reviews"] == 1 and got["last_human_reviewer"] == "alice"
    assert {"pr": 7, "kind": "human-review", "by": "alice"} in G._changes(7, before, got)
    assert all(c["kind"] != "human-review" for c in G._changes(7, got, got))       # no change, no notice
    assert all(c["kind"] != "human-review" for c in G._changes(7, {}, got))        # first sight: nothing to compare


def test_rerequest_due_names_humans_who_reviewed_before_the_last_push_and_are_not_asked():
    review = lambda who, state, at: {"author": {"login": who}, "authorAssociation": "MEMBER", "state": state,
                                     "submittedAt": at, "commit": {"oid": "x"}}
    pr = {"author": {"login": "me"}, "headRefOid": "h", "updatedAt": "2026-10-03T00:00:00Z",
          "commits": [{"committedDate": "2026-10-02T00:00:00Z"}],
          "reviewRequests": [{"login": "carol"}],
          "reviews": [review("alice", "COMMENTED", "2026-10-01T00:00:00Z"),          # before the push: due
                      review("bob", "CHANGES_REQUESTED", "2026-10-03T00:00:00Z"),    # after the push: not yet
                      review("carol", "COMMENTED", "2026-10-01T00:00:00Z"),          # already asked again
                      review("dave", "APPROVED", "2026-10-01T00:00:00Z"),            # approved: nothing to ask
                      review("me", "COMMENTED", "2026-10-01T00:00:00Z"),             # the author's own replies
                      review(G.GATING_BOT, "COMMENTED", "2026-10-01T00:00:00Z")]}
    assert G.classify_pr(pr, 0)["rerequest_due"] == ["alice"]


def test_a_new_human_pr_comment_is_a_human_review_change():
    comment = lambda who: {"author": {"login": who}, "authorAssociation": "MEMBER", "createdAt": "2026-10-01T00:00:00Z",
                           "body": "x"}
    pr = {"author": {"login": "me"}, "headRefOid": "h", "state": "OPEN", "updatedAt": "2026-10-01T00:00:00Z",
          "comments": [comment("me"), comment("google-oss-prow"), comment("github-actions"), comment(G.GATING_BOT)]}
    before = G.classify_pr(pr, 0)
    assert before["human_comments"] == 0
    pr["comments"].append(comment("erin"))
    got = G.classify_pr(pr, 0)
    assert got["human_comments"] == 1 and got["last_human_commenter"] == "erin"
    assert {"pr": 3, "kind": "human-review", "by": "erin"} in G._changes(3, before, got)


def test_a_review_or_a_comment_counts_as_of_a_human_only_with_standing_on_the_repository():
    review = lambda who, assoc: {"author": {"login": who}, "authorAssociation": assoc, "state": "COMMENTED",
                                 "commit": {"oid": "h"}, "submittedAt": "2026-10-01T00:00:00Z"}
    comment = lambda who, assoc: {"author": {"login": who}, "authorAssociation": assoc,
                                  "createdAt": "2026-10-01T00:00:00Z", "body": "x"}
    pr = {"author": {"login": "me"}, "headRefOid": "h", "state": "OPEN", "updatedAt": "2026-10-03T00:00:00Z",
          "commits": [{"committedDate": "2026-10-02T00:00:00Z"}],
          "reviews": [review("github-advanced-security", "NONE"), review("passer-by", "CONTRIBUTOR"),
                      {"author": {"login": "no-field"}, "commit": {"oid": "h"}, "submittedAt": "2026-10-01T00:00:00Z"}],
          "comments": [comment("passer-by", "NONE"), comment("first-timer", "FIRST_TIME_CONTRIBUTOR")]}
    before = G.classify_pr(pr, 0)                    # a public repository: each account can post these
    assert before["human_reviews"] == 0 and before["human_reviewed"] is False and before["last_human_reviewer"] is None
    assert before["human_comments"] == 0 and before["last_human_commenter"] is None and before["rerequest_due"] == []
    assert all(c["kind"] != "human-review" for c in G._changes(7, dict(before, human_reviews=0, human_comments=0), before))
    for n, assoc in enumerate(G.TRUSTED_ASSOCIATIONS, 1):
        pr["reviews"].append(review(f"reviewer-{n}", assoc))
        pr["comments"].append(comment(f"reviewer-{n}", assoc))
        got = G.classify_pr(pr, 0)
        assert got["human_reviews"] == n and got["human_comments"] == n and got["human_reviewed"] is True, assoc
        assert got["last_human_reviewer"] == got["last_human_commenter"] == f"reviewer-{n}"
    assert G.TRUSTED_ASSOCIATIONS == ("OWNER", "MEMBER", "COLLABORATOR")
    assert {"pr": 7, "kind": "human-review", "by": "reviewer-3"} in G._changes(7, before, got)
