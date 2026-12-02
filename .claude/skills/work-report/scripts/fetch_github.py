#!/usr/bin/env python3
"""Gather a user's GitHub PRs, commits, and PR reviews in an org over a date range,
bucketed by local date (configurable timezone). Uses the `gh` CLI. Emits JSON to stdout.

Why this exists: the report dates are local time, but GitHub timestamps are UTC.
Shifting commit dates by hand is error-prone (a 02:00 UTC commit is the previous
evening in US Eastern), so the conversion is done once, here, deterministically.

Reviews left on OTHER people's PRs are gathered separately from authored PRs (`--reviewed-by`
in the search, then `pulls/{number}/reviews` for the actual state/date) so the report can say
"reviewed and approved" / "reviewed and requested changes" instead of missing that work entirely.
PRs the user only commented on (`--commenter`) are included too, with per-day comment counts.

On the user's own PRs, feedback from others (`review_received`, per reviewer) and the user's
replies (`reply`) are counted per local day, so time spent answering review is visible.

Org and timezone come from `config.json` next to the skill (see config.example.json);
override with --org / --tz. Usage:
  python fetch_github.py --since 2026-06-01 --until 2026-06-30 [--org ORG] [--author LOGIN] [--tz ZONE] [--config PATH]

If `gh` is not authenticated it exits non-zero; fall back to the GitHub MCP tools (see SKILL.md).
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo


def run(cmd, retries=4):
    """Run a command, retrying with backoff on GitHub secondary-rate-limit / 403."""
    for attempt in range(retries):
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0:
            return r.stdout
        err = (r.stderr or "").strip()
        transient = "rate limit" in err.lower() or "HTTP 403" in err or "was submitted too quickly" in err
        if transient and attempt < retries - 1:
            wait = 30 * (attempt + 1)
            print("rate limited; sleeping %ds before retry..." % wait, file=sys.stderr)
            time.sleep(wait)
            continue
        raise RuntimeError("command failed: %s\n%s" % (" ".join(cmd), err))
    raise RuntimeError("command failed after %d retries: %s" % (retries, " ".join(cmd)))


def gh_json(args):
    return json.loads(run(["gh"] + args))


def ny_date(iso_utc, tz):
    """'2026-06-10T02:00:37Z' -> '6/9/2026' in the target zone (no leading zeros)."""
    dt = datetime.fromisoformat(iso_utc.replace("Z", "+00:00")).astimezone(tz)
    return "%d/%d/%d" % (dt.month, dt.day, dt.year)


def ymd(mdy):
    """'6/9/2026' -> (2026, 6, 9) for sorting / range checks."""
    m, d, y = (int(x) for x in mdy.split("/"))
    return (y, m, d)


def pr_comments(repo, number):
    """(login, created_at) for every inline comment, conversation comment and review verdict/body.

    Bot reviewers (Copilot etc.) are kept: answering their feedback is the user's work too. Bot
    conversation comments are dropped: those are link-backs and status posts (issue-tracker
    and CI bots), not feedback that asks for changes.
    Review containers with no body and a COMMENTED state are skipped: their inline comments are
    already counted, so including them would double-count one round of feedback.
    """
    # ponytail: first 100 per endpoint only; paginate if a PR ever carries more
    out = []
    for path in ("pulls/%d/comments", "issues/%d/comments"):
        for c in gh_json(["api", ("repos/%s/" + path + "?per_page=100") % (repo, number)]):
            login = c["user"]["login"]
            if path.startswith("issues") and login.endswith("[bot]"):
                continue
            out.append((login, c["created_at"]))
    for r in gh_json(["api", "repos/%s/pulls/%d/reviews?per_page=100" % (repo, number)]):
        if not r.get("submitted_at") or r.get("state") == "PENDING":
            continue
        if r.get("body") or r.get("state") in ("APPROVED", "CHANGES_REQUESTED"):
            out.append((r["user"]["login"], r["submitted_at"]))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", required=True, help="inclusive local start, YYYY-MM-DD")
    ap.add_argument("--until", required=True, help="inclusive local end, YYYY-MM-DD")
    ap.add_argument("--org", default=None, help="GitHub org; defaults to github_org in config.json")
    ap.add_argument("--author", default=None, help="defaults to the authenticated gh user")
    ap.add_argument("--tz", default=None, help="IANA timezone; defaults to config.json or America/New_York")
    ap.add_argument("--config", default=None, help="path to config.json (default: ../config.json next to this script)")
    args = ap.parse_args()

    cfg_path = args.config or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.json")
    cfg = {}
    try:
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        pass

    org = args.org or cfg.get("github_org")
    if not org:
        sys.exit('No GitHub org. Pass --org or set "github_org" in %s (see config.example.json).' % cfg_path)
    tz = ZoneInfo(args.tz or cfg.get("timezone") or "America/New_York")

    # Search date qualifiers are UTC days, so local-evening activity on the last day lands on the
    # next UTC day. Pad the search by a day each side; commits and reviews are then filtered by
    # local date below.
    pad = timedelta(days=1)
    rng = "%s..%s" % (date.fromisoformat(args.since) - pad, date.fromisoformat(args.until) + pad)
    # "updated" is open-ended: a PR touched in the window and again later has its updatedAt past
    # the window, and a closed range would drop it from a retroactive run.
    updated_since = ">=%s" % (date.fromisoformat(args.since) - pad)
    since_key = (int(args.since[:4]), int(args.since[5:7]), int(args.since[8:10]))
    until_key = (int(args.until[:4]), int(args.until[5:7]), int(args.until[8:10]))

    if subprocess.run(["gh", "auth", "status"], capture_output=True).returncode != 0:
        sys.exit("gh is not authenticated. Run `gh auth login`, or use the GitHub MCP fallback (see SKILL.md).")

    author = args.author or run(["gh", "api", "user", "-q", ".login"]).strip()

    # PRs the user touched in the window: created OR merged OR updated in range.
    # Use gh flags (not query-string qualifiers, which gh mangles). Dedupe by repo+number.
    fields = "repository,number,title,url,state,createdAt,closedAt,isDraft"
    base = ["search", "prs", "--author", author, "--owner", org, "--limit", "200", "--json", fields]
    seen = {}
    for date_flag, val in (("--created", rng), ("--merged-at", rng), ("--updated", updated_since)):
        try:
            items = gh_json(base + [date_flag, val])
        except RuntimeError as e:
            print("warning: search %s failed: %s" % (date_flag, e), file=sys.stderr)
            continue
        for it in items:
            repo = it["repository"].get("nameWithOwner") or ("%s/%s" % (org, it["repository"]["name"]))
            seen[(repo, it["number"])] = (repo, it)
        time.sleep(1)  # be gentle with the search API

    prs = []
    by_date = {}
    for (repo, number) in sorted(seen.keys()):
        _, it = seen[(repo, number)]
        created = ny_date(it["createdAt"], tz) if it.get("createdAt") else None
        # gh reports PR state as "merged" (vs "closed" = closed-unmerged); closedAt is the merge time.
        merged = ny_date(it["closedAt"], tz) if (it.get("state") == "merged" and it.get("closedAt")) else None
        commit_days = {}
        try:
            commits = gh_json(["api", "repos/%s/pulls/%d/commits?per_page=100" % (repo, number)])
            for c in commits:
                day = ny_date(c["commit"]["author"]["date"], tz)
                if since_key <= ymd(day) <= until_key:
                    commit_days[day] = commit_days.get(day, 0) + 1
        except RuntimeError as e:
            print("warning: commits for %s#%d failed: %s" % (repo, number, e), file=sys.stderr)
        time.sleep(0.5)

        prs.append({
            "repo": repo, "number": number, "title": it.get("title"), "url": it.get("url"),
            "state": it.get("state"), "draft": it.get("isDraft", False),
            "created_local": created, "merged_local": merged, "commit_days": commit_days,
        })
        pr_ref = {"repo": repo, "number": number, "title": it.get("title"), "url": it.get("url")}
        for day, n in commit_days.items():
            by_date.setdefault(day, []).append(dict(pr_ref, kind="commit", commits=n))

        # Feedback received on the user's own PR and the user's replies to it: answering review
        # is real time that commits alone don't show.
        try:
            received, replies = {}, {}
            for login, ts in pr_comments(repo, number):
                day = ny_date(ts, tz)
                if not (since_key <= ymd(day) <= until_key):
                    continue
                if login == author:
                    replies[day] = replies.get(day, 0) + 1
                else:
                    received.setdefault(day, {}).setdefault(login, 0)
                    received[day][login] += 1
            for day, who in received.items():
                for login, n in who.items():
                    by_date.setdefault(day, []).append(dict(pr_ref, kind="review_received", reviewer=login, comments=n))
            for day, n in replies.items():
                by_date.setdefault(day, []).append(dict(pr_ref, kind="reply", comments=n))
        except RuntimeError as e:
            print("warning: comments for %s#%d failed: %s" % (repo, number, e), file=sys.stderr)
        time.sleep(0.5)

    # Other people's PRs the user reviewed or only commented on (a distinct signal from
    # authored work: "reviewed and approved" / "reviewed and requested changes").
    review_fields = "repository,number,title,url,author"
    others = {}
    for flag in ("--reviewed-by", "--commenter"):
        try:
            items = gh_json(["search", "prs", flag, author, "--owner", org, "--limit", "200",
                             "--json", review_fields, "--updated", updated_since])
        except RuntimeError as e:
            print("warning: %s search failed: %s" % (flag, e), file=sys.stderr)
            continue
        for it in items:
            repo = it["repository"].get("nameWithOwner") or ("%s/%s" % (org, it["repository"]["name"]))
            others[(repo, it["number"])] = it
        time.sleep(1)

    reviews_out = []
    for it in others.values():
        repo = it["repository"].get("nameWithOwner") or ("%s/%s" % (org, it["repository"]["name"]))
        number = it["number"]
        pr_author = (it.get("author") or {}).get("login")
        if pr_author == author:
            continue  # self-authored PRs are already covered above via commits/creation
        try:
            reviews = gh_json(["api", "repos/%s/pulls/%d/reviews?per_page=100" % (repo, number)])
        except RuntimeError as e:
            print("warning: reviews for %s#%d failed: %s" % (repo, number, e), file=sys.stderr)
            continue
        time.sleep(0.5)
        for r in reviews:
            if r.get("user", {}).get("login") != author or not r.get("submitted_at"):
                continue
            state = r.get("state")
            if state == "PENDING":
                continue
            day = ny_date(r["submitted_at"], tz)
            if not (since_key <= ymd(day) <= until_key):
                continue
            entry = {
                "repo": repo, "number": number, "title": it.get("title"), "url": it.get("url"),
                "pr_author": pr_author, "state": state,
            }
            reviews_out.append(dict(entry, date=day))
            by_date.setdefault(day, []).append(dict(entry, kind="review"))

        try:
            mine = {}
            for login, ts in pr_comments(repo, number):
                day = ny_date(ts, tz)
                if login == author and since_key <= ymd(day) <= until_key:
                    mine[day] = mine.get(day, 0) + 1
            for day, n in mine.items():
                by_date.setdefault(day, []).append(
                    {"repo": repo, "number": number, "title": it.get("title"), "url": it.get("url"),
                     "pr_author": pr_author, "kind": "comment", "comments": n})
        except RuntimeError as e:
            print("warning: comments for %s#%d failed: %s" % (repo, number, e), file=sys.stderr)

    out = {
        "author": author, "org": org, "tz": str(tz), "range": [args.since, args.until],
        "prs": prs,
        "reviews": reviews_out,
        "by_date": dict(sorted(by_date.items(), key=lambda kv: ymd(kv[0]))),
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
