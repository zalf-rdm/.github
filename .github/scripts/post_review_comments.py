#!/usr/bin/env python3
"""Publish the GWDG review as a sticky summary plus one batched review.

The full review (REVIEW_PATH) is kept in a single marked pull request comment
that is updated in place on every run, so repeated `/review` requests do not
pile up summary comments. Older one-per-run summaries from previous versions of
this workflow are removed as well. Actionable findings (FINDINGS_PATH) are
anchored to lines added by the PR and submitted together as one review
(event=COMMENT): GitHub sends one notification for the whole review instead of
one per finding, and inline comments from previous runs are deleted once the
new review has been accepted.

Only added lines are eligible for inline comments. Findings on unchanged lines
are not introduced by the PR and stay in the sticky summary only.

Configuration (all via environment):
  GH_TOKEN             required, token with pull-requests/issues write access
  GITHUB_REPOSITORY    owner/repo
  PR_NUMBER            pull request number
  DIFF_PATH            unified diff of the PR
  REVIEW_PATH          markdown review from gwdg_pr_review.py
  FINDINGS_PATH        findings.json from gwdg_pr_review.py
  MAX_INLINE_COMMENTS  cap on inline comments per run (default 5)
  MIN_INLINE_SEVERITY  lowest severity posted inline: low, medium, high
                       (default medium; lower severities stay in the summary)
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request

GITHUB_API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
PR_NUMBER = os.environ.get("PR_NUMBER", "")
DIFF_PATH = os.environ.get("DIFF_PATH", "pr.diff")
REVIEW_PATH = os.environ.get("REVIEW_PATH", "review.md")
FINDINGS_PATH = os.environ.get("FINDINGS_PATH", "findings.json")

HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3}

# Hidden markers so later runs can find and update/replace their own output.
SUMMARY_MARKER = "<!-- gwdg-pr-review-summary -->"
INLINE_MARKER = "<!-- gwdg-pr-review -->"
# Inline bodies written by earlier versions of this workflow did not carry
# INLINE_MARKER.
LEGACY_INLINE_MARKERS = ("see the summary comment for the full review",)
# Older versions posted a new summary comment on every run. Those are deleted
# once the sticky summary exists, so a PR ends up with one current summary.
LEGACY_SUMMARY_MARKERS = (
    "GWDG AcademicCloud",
    "Automated review, not a substitute for human review.",
)


def warn(message):
    print(f"warning: {message}", file=sys.stderr)


def fail(message):
    print(f"error: {message}", file=sys.stderr)
    sys.exit(1)


def env_int(name, default):
    raw = os.environ.get(name, str(default))
    try:
        return int(raw)
    except ValueError:
        fail(f"{name} must be an integer, got {raw!r}")


def env_choice(name, default, choices):
    value = os.environ.get(name, default).strip().lower()
    if value not in choices:
        fail(f"{name} must be one of {', '.join(choices)}, got {value!r}")
    return value


def parse_diff(diff):
    """Map each file in the diff to the set of new-side line numbers that the
    PR adds or changes.

    Context lines are deliberately excluded: a finding on an unchanged line is
    not introduced by this PR and should not be posted inline."""
    added = {}
    current = None
    submodule = False
    in_hunk = False
    new_line = 0
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            current = None
            submodule = False
            in_hunk = False
        elif line.startswith("index ") and line.rstrip().endswith("160000"):
            submodule = True  # gitlink/submodule pointer: not commentable
        elif line.startswith("+++ ") and not in_hunk and not submodule:
            path = line[4:].strip()
            if path.startswith("b/"):
                path = path[2:]
            current = None if path == "/dev/null" else path
            if current is not None:
                added.setdefault(current, set())
        elif line.startswith("@@"):
            match = HUNK_RE.match(line)
            if match and current is not None:
                new_line = int(match.group(1))
                in_hunk = True
        elif current is not None:
            if line.startswith("+"):
                added[current].add(new_line)
                new_line += 1
            elif line.startswith(" "):
                new_line += 1
            elif line.startswith("-") or line.startswith("\\"):
                pass  # old-side-only line / "\ No newline at end of file"
    return added


def clamp_range(lines, start, end):
    """Return the largest contiguous run of added lines starting at `start` and
    not extending past `end`.

    GitHub rejects a multi-line comment when any line in the range is not part
    of the diff, so a range reported by the model is clipped to added lines.
    Returns (start, hi) or None if `start` itself is not an added line."""
    if start not in lines:
        return None
    hi = start
    if end and end > start:
        while hi + 1 <= end and (hi + 1) in lines:
            hi += 1
    return start, hi


def github_api(token, method, path, payload=None):
    request = urllib.request.Request(
        f"{GITHUB_API}{path}",
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method=method,
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        body = response.read().decode("utf-8")
    if not body.strip():  # DELETE returns 204 No Content
        return None
    return json.loads(body)


def list_paginated(token, path):
    """Return all items of a paginated list endpoint (bounded to 1000)."""
    items = []
    for page in range(1, 11):
        batch = github_api(token, "GET", f"{path}?per_page=100&page={page}")
        if not isinstance(batch, list):
            warn(f"unexpected response from {path}, stopping pagination")
            return items
        items.extend(batch)
        if len(batch) < 100:
            break
    return items


def upsert_summary(token, body):
    """Create or update the single sticky summary comment. Returns
    (comment, created)."""
    marked = f"{body.rstrip()}\n\n{SUMMARY_MARKER}"
    comments = list_paginated(
        token, f"/repos/{REPO}/issues/{PR_NUMBER}/comments"
    )
    matches = [
        comment for comment in comments
        if (comment.get("user") or {}).get("type") == "Bot"
        and SUMMARY_MARKER in (comment.get("body") or "")
    ]
    if matches:
        # Update the newest marked comment in case an older run left duplicates.
        comment = matches[-1]
        updated = github_api(
            token, "PATCH",
            f"/repos/{REPO}/issues/comments/{comment['id']}",
            {"body": marked},
        )
        return updated, False
    created = github_api(
        token, "POST",
        f"/repos/{REPO}/issues/{PR_NUMBER}/comments",
        {"body": marked},
    )
    return created, True


def is_superseded_summary(comment, keep_id):
    body = comment.get("body") or ""
    user = comment.get("user") or {}
    if user.get("type") != "Bot" or comment.get("id") == keep_id:
        return False
    if SUMMARY_MARKER in body:
        return True
    return all(marker in body for marker in LEGACY_SUMMARY_MARKERS)


def delete_superseded_summaries(token, keep_id):
    """Remove older summary comments, including the one-per-run comments
    posted by previous versions of this workflow."""
    comments = list_paginated(
        token, f"/repos/{REPO}/issues/{PR_NUMBER}/comments"
    )
    deleted = 0
    for comment in comments:
        if not is_superseded_summary(comment, keep_id):
            continue
        try:
            github_api(token, "DELETE", f"/repos/{REPO}/issues/comments/{comment['id']}")
            deleted += 1
        except urllib.error.HTTPError as exc:
            warn(f"could not delete old summary comment {comment['id']}: "
                 f"HTTP {exc.code}")
        except urllib.error.URLError as exc:
            warn(f"could not reach GitHub API while deleting summaries: {exc}")
            break
    return deleted


def is_our_inline_comment(comment):
    body = comment.get("body") or ""
    user = comment.get("user") or {}
    return user.get("type") == "Bot" and (
        INLINE_MARKER in body
        or any(marker in body for marker in LEGACY_INLINE_MARKERS)
    )


def delete_old_inline_comments(token, comments):
    deleted = 0
    for comment in comments:
        if not is_our_inline_comment(comment):
            continue
        try:
            github_api(token, "DELETE", f"/repos/{REPO}/pulls/comments/{comment['id']}")
            deleted += 1
        except urllib.error.HTTPError as exc:
            warn(f"could not delete old review comment {comment['id']}: "
                 f"HTTP {exc.code}")
        except urllib.error.URLError as exc:
            warn(f"could not reach GitHub API while deleting comments: {exc}")
            break
    return deleted


def build_comments(findings, added, max_inline, min_severity):
    """Group findings by anchor line and build review-comment payloads."""
    min_rank = SEVERITY_RANK[min_severity]
    groups = {}
    order = []
    skipped = {"severity": 0, "unanchorable": 0, "empty": 0}

    for finding in findings:
        path = (finding.get("path") or "").strip()
        line = finding.get("line")
        severity = str(finding.get("severity") or "medium").lower()
        text = (finding.get("text") or "").strip()

        if not path or not isinstance(line, int) or isinstance(line, bool):
            skipped["unanchorable"] += 1
            continue
        if not text:
            skipped["empty"] += 1
            continue
        severity_rank = SEVERITY_RANK.get(severity, SEVERITY_RANK["medium"])
        if severity_rank < min_rank:
            skipped["severity"] += 1
            continue

        lines = added.get(path)
        span = clamp_range(lines, line, finding.get("end_line")) if lines else None
        if span is None:
            skipped["unanchorable"] += 1
            continue

        start, end = span
        key = (path, start, end)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append((severity, text))

    comments = []
    for key in order[:max_inline]:
        path, start, end = key
        bullets = []
        seen = set()
        for severity, text in sorted(
            groups[key], key=lambda item: -SEVERITY_RANK.get(item[0], 2)
        ):
            if (severity, text) in seen:
                continue
            seen.add((severity, text))
            bullets.append(f"- **{severity}** — {text}")

        body = "\n".join(bullets) + (
            "\n\n<sub>GWDG automated review — see the review summary for details."
            f"</sub>\n{INLINE_MARKER}"
        )
        comment = {"path": path, "line": end, "side": "RIGHT", "body": body}
        if end != start:
            comment["start_line"] = start
            comment["start_side"] = "RIGHT"
        comments.append(comment)

    skipped["over_cap"] = sum(
        len(groups[key]) for key in order[max_inline:]
    )
    return comments, skipped


def submit_inline_review(token, commit_id, comments):
    """Submit all inline comments as one review. Returns True when the review
    was posted (and therefore triggered a notification)."""
    if not comments:
        return False
    payload = {
        "commit_id": commit_id,
        "body": "Inline findings from the automated GWDG review. "
                "See the review summary comment for details.",
        "event": "COMMENT",
        "comments": comments,
    }
    try:
        github_api(
            token, "POST", f"/repos/{REPO}/pulls/{PR_NUMBER}/reviews", payload
        )
        return True
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        if exc.code in (400, 422):
            # The summary already contains every finding, so a rejected inline
            # anchor must not fail the run.
            warn(f"inline review rejected (HTTP {exc.code}): {detail}; "
                 "the sticky summary still contains all findings")
            return False
        fail(f"could not submit inline review: HTTP {exc.code}: {detail}")
    except urllib.error.URLError as exc:
        fail(f"could not reach GitHub API: {exc}")


def main():
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        fail("GH_TOKEN is not set")
    if not REPO or not PR_NUMBER:
        fail("GITHUB_REPOSITORY and PR_NUMBER must be set")
    max_inline = env_int("MAX_INLINE_COMMENTS", 5)
    min_severity = env_choice(
        "MIN_INLINE_SEVERITY", "medium", tuple(SEVERITY_RANK)
    )

    try:
        with open(DIFF_PATH, encoding="utf-8", errors="replace") as handle:
            added = parse_diff(handle.read())
    except OSError as exc:
        fail(f"cannot read diff at {DIFF_PATH}: {exc}")

    try:
        with open(FINDINGS_PATH, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"cannot read findings at {FINDINGS_PATH}: {exc}")
    if not isinstance(data, dict):
        fail(f"findings at {FINDINGS_PATH} must be a JSON object")

    try:
        with open(REVIEW_PATH, encoding="utf-8") as handle:
            review_body = handle.read().strip()
    except OSError as exc:
        fail(f"cannot read review at {REVIEW_PATH}: {exc}")
    if not review_body:
        fail(f"review at {REVIEW_PATH} is empty")

    findings = data.get("findings", [])
    if not isinstance(findings, list):
        fail("findings.json does not contain a findings list")

    try:
        pull = github_api(token, "GET", f"/repos/{REPO}/pulls/{PR_NUMBER}")
        commit_id = pull["head"]["sha"]
    except (urllib.error.URLError, KeyError, TypeError, json.JSONDecodeError) as exc:
        fail(f"cannot fetch PR head sha: {exc}")

    comments, skipped = build_comments(
        findings, added, max_inline, min_severity
    )

    # Record old inline comments before posting the new review. Deletion happens
    # only after the summary has been written, so a failed run never removes the
    # previous output without replacing it.
    try:
        old_inline = list_paginated(
            token, f"/repos/{REPO}/pulls/{PR_NUMBER}/comments"
        )
    except (urllib.error.URLError, json.JSONDecodeError) as exc:
        warn(f"cannot list old review comments, skipping cleanup: {exc}")
        old_inline = []

    try:
        summary, created = upsert_summary(token, review_body)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        fail(f"cannot publish summary comment: HTTP {exc.code}: {detail}")
    except (urllib.error.URLError, json.JSONDecodeError) as exc:
        fail(f"cannot publish summary comment: {exc}")

    summary_id = (summary or {}).get("id")
    deleted_summaries = 0
    if summary_id is not None:
        try:
            deleted_summaries = delete_superseded_summaries(token, summary_id)
        except (urllib.error.URLError, json.JSONDecodeError) as exc:
            warn(f"cannot clean up old summary comments: {exc}")

    posted_review = submit_inline_review(token, commit_id, comments)
    deleted = delete_old_inline_comments(token, old_inline)

    print(f"{'created' if created else 'updated'} summary comment {summary_id or '?'}")
    print(f"deleted {deleted_summaries} superseded summary comment(s)")
    if posted_review:
        print(f"submitted one review with {len(comments)} inline comment(s)")
    else:
        print("no inline review submitted")
    print(f"deleted {deleted} old GWDG inline comment(s)")
    print(
        "skipped findings: "
        f"{skipped['severity']} below {min_severity} severity, "
        f"{skipped['unanchorable']} not on added lines, "
        f"{skipped['empty']} empty, "
        f"{skipped['over_cap']} over the inline cap"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
