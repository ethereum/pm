#!/usr/bin/env python3
"""
Comment on recently held call issues with a link to the call's Forkcast page.

Forkcast (https://forkcast.org) publishes a page with the recording, transcript
and summary of a call some time after the asset pipeline commits the call's
artifacts. This script runs on every pipeline run and, for each call held in
the last few days, posts a single comment linking to that page once it is live.

A call is linked when all of these hold:
  - the meeting has ended, no more than MAX_AGE_DAYS ago
  - the pipeline has produced a summary (tldr.json) for it
  - the Forkcast page responds with HTTP 200
  - the issue does not link to the page yet (body or comments)

If the page never appears, nothing is posted and the issue is closed as usual
by close_stale_meetings.py. Closed issues still receive the comment.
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
from modules.mapping_manager import MappingManager  # noqa: E402

FORKCAST_CALLS_URL = "https://forkcast.org/calls"
ARTIFACTS_DIR = ACDBOT_DIR / "artifacts"
MAX_AGE_DAYS = 3
DEFAULT_DURATION_MINUTES = 60
REQUEST_TIMEOUT_SECONDS = 15
POSTED_FLAG = "forkcast_link_posted"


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
    if occurrence.get(POSTED_FLAG) or not occurrence.get("issue_number"):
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


def forkcast_call_url(call_series: str, number: int) -> str:
    """Build the Forkcast page URL; Forkcast zero-pads call numbers to 3 digits."""
    return f"{FORKCAST_CALLS_URL}/{get_forkcast_type(call_series)}/{number:03d}/"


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


def already_linked(issue, pattern: re.Pattern) -> bool:
    """Whether the issue body or any comment already links to the page."""
    if pattern.search(issue.body or ""):
        return True
    return any(pattern.search(comment.body or "") for comment in issue.get_comments())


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
                       dry_run: bool = False) -> bool:
    """
    Post the Forkcast link for one occurrence if its page is live.

    Returns True when the occurrence is settled (linked by us or by someone
    else) and should not be checked again.
    """
    issue_number = occurrence["issue_number"]
    number = get_occurrence_call_number(occurrence)
    if number is None:
        return False
    if not has_summary(call_series, occurrence, number):
        print(f"[INFO] #{issue_number} ({call_series} {number}): no summary yet")
        return False

    url = forkcast_call_url(call_series, number)
    if not page_is_live(url):
        print(f"[INFO] #{issue_number} ({call_series} {number}): {url} is not live yet")
        return False

    issue = repo.get_issue(issue_number)
    if already_linked(issue, forkcast_link_pattern(call_series, number)):
        print(f"[INFO] #{issue_number} ({call_series} {number}): already links to Forkcast")
        return True

    comment = build_comment(url, repo_name, find_next_occurrence(series_data, occurrence))
    if dry_run:
        print(f"[DRY RUN] Would comment on #{issue_number}:\n{comment}")
        return False
    issue.create_comment(comment)
    print(f"[INFO] #{issue_number} ({call_series} {number}): posted {url}")
    return True


def main():
    parser = argparse.ArgumentParser(description="Post Forkcast links on recently held call issues")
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
                settled = process_occurrence(repo, repo_name, call_series, series_data, occurrence, args.dry_run)
            except Exception as e:
                print(f"[ERROR] Failed to process issue #{occurrence.get('issue_number')}: {e}")
                continue
            if settled and not args.dry_run:
                occurrence[POSTED_FLAG] = True
                changed = True

    if changed:
        mapping_manager.save_mapping()


if __name__ == "__main__":
    main()
