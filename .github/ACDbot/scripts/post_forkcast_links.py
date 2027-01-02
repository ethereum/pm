#!/usr/bin/env python3
"""
Link recently held call issues to the call's Forkcast page.

Forkcast (https://forkcast.org) publishes a page with the recording, transcript
and summary of a call some time after the asset pipeline commits the call's
artifacts. This script runs on every pipeline run and, for each call held in
the last few days, links the issue to that page once it is live:

  - it adds a Forkcast line to the bot's "Protocol Call Resources" comment
  - it posts a new comment with the link (and the next call's issue, if any),
    since editing a comment notifies nobody; this is skipped when the issue
    body or another comment already links to the page

A call is linked when all of these hold:
  - the meeting has ended, no more than MAX_AGE_DAYS ago
  - the pipeline has produced a summary (tldr.json) for it
  - the Forkcast page responds with HTTP 200

The page URL is then stored on the occurrence as "forkcast_url" in the mapping,
which stops further checks and lets handle_protocol_call.py keep the line if it
regenerates the resources comment.

If the page never appears, nothing is posted and the issue is closed as usual
by close_stale_meetings.py. Closed issues are still linked.
"""

import argparse
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from github import Github

ACDBOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ACDBOT_DIR))
sys.path.insert(0, str(ACDBOT_DIR / "scripts" / "asset_pipeline"))

from meeting_identity import get_occurrence_call_number  # noqa: E402
from modules.call_series_config import get_forkcast_type  # noqa: E402
from modules.forkcast import forkcast_call_url, render_resource_comment_line  # noqa: E402
from modules.mapping_manager import MappingManager  # noqa: E402

ARTIFACTS_DIR = ACDBOT_DIR / "artifacts"
MAX_AGE_DAYS = 3
DEFAULT_DURATION_MINUTES = 60
REQUEST_TIMEOUT_SECONDS = 15
FORKCAST_URL_KEY = "forkcast_url"
RESOURCE_COMMENT_MARKER = "**Protocol Call Resources"


def parse_start_time(value) -> datetime | None:
    """Parse an occurrence start_time into an aware datetime, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def get_end_time(occurrence: dict) -> datetime | None:
    """Return when the occurrence ended (start time plus duration)."""
    start_time = parse_start_time(occurrence.get("start_time"))
    if not start_time:
        return None
    try:
        duration = int(occurrence.get("duration", DEFAULT_DURATION_MINUTES))
    except (TypeError, ValueError):
        duration = DEFAULT_DURATION_MINUTES
    return start_time + timedelta(minutes=duration)


def is_candidate(occurrence: dict, now: datetime, max_age_days: int = MAX_AGE_DAYS) -> bool:
    """Whether the occurrence ended recently and has not been linked yet."""
    if occurrence.get(FORKCAST_URL_KEY) or not occurrence.get("issue_number"):
        return False
    end_time = get_end_time(occurrence)
    if not end_time:
        return False
    return now - timedelta(days=max_age_days) <= end_time <= now


def has_summary(call_series: str, occurrence: dict, number: int) -> bool:
    """Whether the asset pipeline has written a tldr.json for this call."""
    date = str(occurrence.get("start_time", ""))[:10]
    series_dir = ARTIFACTS_DIR / call_series
    if not date or not series_dir.is_dir():
        return False
    for call_dir in series_dir.glob(f"{date}_*"):
        suffix = call_dir.name.rsplit("_", 1)[-1]
        if suffix.isdigit() and int(suffix) == number:
            return (call_dir / "tldr.json").is_file()
    return False


def forkcast_link_pattern(call_series: str, number: int) -> re.Pattern:
    """Match a link to this call's Forkcast page, padded or not."""
    forkcast_type = re.escape(get_forkcast_type(call_series))
    return re.compile(rf"forkcast\.org/calls/{forkcast_type}/0*{number}(?!\d)", re.IGNORECASE)


def page_is_live(url: str) -> bool:
    """Whether the Forkcast page exists (unpublished calls return 404)."""
    try:
        response = requests.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
    except requests.RequestException as e:
        print(f"[WARN] Could not reach {url}: {e}")
        return False
    return response.status_code == 200


def is_resource_comment(comment) -> bool:
    """Whether this is the bot's "Protocol Call Resources" comment."""
    bot_username = os.getenv("GITHUB_BOT_USERNAME", "github-actions")
    login = (getattr(getattr(comment, "user", None), "login", "") or "").lower()
    return (
        login in (bot_username.lower(), "github-actions[bot]")
        and RESOURCE_COMMENT_MARKER in (comment.body or "")
    )


def already_linked(issue, comments: list, pattern: re.Pattern) -> bool:
    """Whether the issue body or any of the given comments links to the page."""
    if pattern.search(issue.body or ""):
        return True
    return any(pattern.search(comment.body or "") for comment in comments)


def find_next_occurrence(series_data: dict, occurrence: dict) -> dict | None:
    """Return the earliest later occurrence of the series that has an issue."""
    start_time = parse_start_time(occurrence.get("start_time"))
    if not start_time:
        return None
    later = []
    for other in series_data.get("occurrences", []):
        other_start = parse_start_time(other.get("start_time"))
        if other_start and other_start > start_time and other.get("issue_number"):
            later.append((other_start, other))
    if not later:
        return None
    return min(later, key=lambda item: item[0])[1]


def build_comment(url: str, repo_name: str, next_occurrence: dict | None) -> str:
    """Build the comment body."""
    lines = [f"- Recording and summary: {url}"]
    if next_occurrence:
        next_url = f"https://github.com/{repo_name}/issues/{next_occurrence['issue_number']}"
        lines.append(f"- Next call: {next_url}")
    return "\n".join(lines)


def process_occurrence(repo, repo_name: str, call_series: str, series_data: dict, occurrence: dict,
                       dry_run: bool = False) -> str | None:
    """
    Link one occurrence's issue to its Forkcast page if the page is live.

    Returns the page URL once the issue is linked and should not be checked
    again, otherwise None.
    """
    issue_number = occurrence["issue_number"]
    number = get_occurrence_call_number(occurrence)
    if number is None:
        return None
    if not has_summary(call_series, occurrence, number):
        print(f"[INFO] #{issue_number} ({call_series} {number}): no summary yet")
        return None

    url = forkcast_call_url(call_series, number)
    if not page_is_live(url):
        print(f"[INFO] #{issue_number} ({call_series} {number}): {url} is not live yet")
        return None

    issue = repo.get_issue(issue_number)
    pattern = forkcast_link_pattern(call_series, number)
    comments = list(issue.get_comments())
    label = f"#{issue_number} ({call_series} {number})"

    # Add the link to the bot's resources comment
    resource_comment = next((c for c in comments if is_resource_comment(c)), None)
    if resource_comment is None:
        print(f"[INFO] {label}: no resources comment to update")
    elif pattern.search(resource_comment.body or ""):
        print(f"[INFO] {label}: resources comment already links to Forkcast")
    elif dry_run:
        print(f"[DRY RUN] {label}: would add to the resources comment: {render_resource_comment_line(url)}")
    else:
        resource_comment.edit(f"{resource_comment.body.rstrip()}\n{render_resource_comment_line(url)}")
        print(f"[INFO] {label}: added {url} to the resources comment")

    # Post a new comment, unless the issue links to the page somewhere else
    other_comments = [c for c in comments if c is not resource_comment]
    if already_linked(issue, other_comments, pattern):
        print(f"[INFO] {label}: body or another comment already links to Forkcast")
    else:
        comment = build_comment(url, repo_name, find_next_occurrence(series_data, occurrence))
        if dry_run:
            print(f"[DRY RUN] {label}: would comment:\n{comment}")
        else:
            issue.create_comment(comment)
            print(f"[INFO] {label}: posted {url}")

    return None if dry_run else url


def main():
    parser = argparse.ArgumentParser(description="Link recently held call issues to their Forkcast page")
    parser.add_argument("--dry-run", action="store_true", help="Print what would be posted without posting")
    parser.add_argument("--max-age-days", type=int, default=MAX_AGE_DAYS,
                        help=f"Stop retrying this many days after the call (default: {MAX_AGE_DAYS})")
    args = parser.parse_args()

    github_token = os.environ.get("GITHUB_TOKEN")
    repo_name = os.environ.get("GITHUB_REPOSITORY")
    if not github_token or not repo_name:
        print("[ERROR] GITHUB_TOKEN and GITHUB_REPOSITORY must be set")
        sys.exit(1)

    repo = Github(github_token).get_repo(repo_name)
    mapping_manager = MappingManager()
    now = datetime.now(timezone.utc)
    changed = False

    for call_series, series_data in mapping_manager.mapping.items():
        if not isinstance(series_data, dict):
            continue
        for occurrence in series_data.get("occurrences", []):
            if not is_candidate(occurrence, now, args.max_age_days):
                continue
            try:
                url = process_occurrence(repo, repo_name, call_series, series_data, occurrence, args.dry_run)
            except Exception as e:
                print(f"[ERROR] Failed to process issue #{occurrence.get('issue_number')}: {e}")
                continue
            if url:
                occurrence[FORKCAST_URL_KEY] = url
                changed = True

    if changed:
        mapping_manager.save_mapping()


if __name__ == "__main__":
    main()
