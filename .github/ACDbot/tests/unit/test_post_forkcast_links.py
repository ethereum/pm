"""Tests for posting Forkcast links on recently held call issues."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from scripts import post_forkcast_links as pfl


NOW = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)


def make_occurrence(**overrides) -> dict:
    occurrence = {
        "issue_number": 2320,
        "issue_title": "All Core Devs - Testing (ACDT) #105, November 30, 2026",
        "start_time": "2026-11-30T14:00:00Z",
        "duration": 90,
    }
    occurrence.update(overrides)
    return occurrence


URL = "https://forkcast.org/calls/acdt/105/"
RESOURCES = "⚡ **Protocol Call Resources:**\n\n✅ **Discourse**: [Discussion Topic](https://ethereum-magicians.org/t/30500)"
FORKCAST_LINE = f"✅ **Forkcast**: [Recording & Summary]({URL})"


def make_comment(body: str, login: str = "someone") -> Mock:
    comment = Mock()
    comment.body = body
    comment.user = SimpleNamespace(login=login)
    return comment


def make_resource_comment(body: str = RESOURCES) -> Mock:
    return make_comment(body, login="github-actions[bot]")


def make_issue(body: str = "", comments: tuple = ()) -> Mock:
    issue = Mock()
    issue.body = body
    issue.get_comments.return_value = list(comments)
    return issue


def make_repo(issue: Mock) -> Mock:
    repo = Mock()
    repo.get_issue.return_value = issue
    return repo


@pytest.fixture
def summary_exists(tmp_path, monkeypatch):
    call_dir = tmp_path / "acdt" / "2026-11-30_105"
    call_dir.mkdir(parents=True)
    (call_dir / "tldr.json").write_text("{}")
    monkeypatch.setattr(pfl, "ARTIFACTS_DIR", tmp_path)
    return call_dir


class TestIsCandidate:
    def test_recently_ended_call(self):
        assert pfl.is_candidate(make_occurrence(), NOW)

    def test_call_not_ended_yet(self):
        assert not pfl.is_candidate(make_occurrence(start_time="2026-12-01T07:00:00Z"), NOW)

    def test_call_older_than_max_age(self):
        assert not pfl.is_candidate(make_occurrence(start_time="2026-11-27T14:00:00Z"), NOW)

    def test_already_posted(self):
        assert not pfl.is_candidate(make_occurrence(forkcast_url=URL), NOW)

    def test_missing_issue_number(self):
        assert not pfl.is_candidate(make_occurrence(issue_number=None), NOW)

    def test_unparseable_start_time(self):
        assert not pfl.is_candidate(make_occurrence(start_time="Nov 30"), NOW)


class TestForkcastUrl:
    def test_series_key_used_by_default(self):
        assert pfl.forkcast_call_url("acdt", 105) == "https://forkcast.org/calls/acdt/105/"

    def test_number_is_zero_padded(self):
        assert pfl.forkcast_call_url("acdt", 99) == "https://forkcast.org/calls/acdt/099/"

    def test_renamed_series_uses_forkcast_type(self):
        assert pfl.forkcast_call_url("pqinterop", 33) == "https://forkcast.org/calls/pqi/033/"

    @pytest.mark.parametrize("text", [
        "https://forkcast.org/calls/acdt/099/",
        "see forkcast.org/calls/acdt/99 for notes",
        "[forkcast](https://forkcast.org/calls/ACDT/099)",
    ])
    def test_pattern_matches_padded_and_unpadded(self, text):
        assert pfl.forkcast_link_pattern("acdt", 99).search(text)

    @pytest.mark.parametrize("text", [
        "https://forkcast.org/calls/acdt/990/",
        "https://forkcast.org/calls/acde/099/",
        "https://forkcast.org/calls/",
    ])
    def test_pattern_rejects_other_calls(self, text):
        assert not pfl.forkcast_link_pattern("acdt", 99).search(text)


class TestHasSummary:
    def test_tldr_present(self, summary_exists):
        assert pfl.has_summary("acdt", make_occurrence(), 105)

    def test_tldr_missing(self, summary_exists):
        (summary_exists / "tldr.json").unlink()
        assert not pfl.has_summary("acdt", make_occurrence(), 105)

    def test_other_call_number_on_same_date(self, summary_exists):
        assert not pfl.has_summary("acdt", make_occurrence(), 106)

    def test_unknown_series(self, summary_exists):
        assert not pfl.has_summary("acde", make_occurrence(), 105)


class TestPageIsLive:
    def test_live_page(self, monkeypatch):
        monkeypatch.setattr(pfl.requests, "get", lambda *a, **k: SimpleNamespace(status_code=200))
        assert pfl.page_is_live("https://forkcast.org/calls/acdt/105/")

    def test_unpublished_page(self, monkeypatch):
        monkeypatch.setattr(pfl.requests, "get", lambda *a, **k: SimpleNamespace(status_code=404))
        assert not pfl.page_is_live("https://forkcast.org/calls/acdt/106/")

    def test_network_error(self, monkeypatch):
        def raise_error(*args, **kwargs):
            raise requests.ConnectionError("boom")

        monkeypatch.setattr(pfl.requests, "get", raise_error)
        assert not pfl.page_is_live("https://forkcast.org/calls/acdt/105/")


class TestNextOccurrence:
    def test_picks_earliest_later_occurrence_with_issue(self):
        current = make_occurrence()
        series = {"occurrences": [
            make_occurrence(issue_number=2306, start_time="2026-11-23T14:00:00Z"),
            current,
            make_occurrence(issue_number=2340, start_time="2026-12-14T14:00:00Z"),
            make_occurrence(issue_number=2328, start_time="2026-12-07T14:00:00Z"),
            make_occurrence(issue_number=None, start_time="2026-12-02T14:00:00Z"),
        ]}
        assert pfl.find_next_occurrence(series, current)["issue_number"] == 2328

    def test_none_when_no_later_occurrence(self):
        current = make_occurrence()
        assert pfl.find_next_occurrence({"occurrences": [current]}, current) is None


class TestBuildComment:
    def test_with_next_call(self):
        comment = pfl.build_comment(
            "https://forkcast.org/calls/acdt/105/", "ethereum/pm", {"issue_number": 2328}
        )
        assert comment == (
            "- Recording and summary: https://forkcast.org/calls/acdt/105/\n"
            "- Next call: https://github.com/ethereum/pm/issues/2328"
        )

    def test_without_next_call(self):
        comment = pfl.build_comment("https://forkcast.org/calls/acdt/105/", "ethereum/pm", None)
        assert comment == "- Recording and summary: https://forkcast.org/calls/acdt/105/"


class TestIsResourceComment:
    def test_bot_resources_comment(self):
        assert pfl.is_resource_comment(make_resource_comment())

    def test_bot_username_without_suffix(self):
        assert pfl.is_resource_comment(make_comment(RESOURCES, login="github-actions"))

    def test_other_bot_comment(self):
        closing = make_comment("Closing automatically.", login="github-actions[bot]")
        assert not pfl.is_resource_comment(closing)

    def test_human_quoting_the_resources_comment(self):
        assert not pfl.is_resource_comment(make_comment(RESOURCES, login="someone"))


class TestProcessOccurrence:
    def run(self, issue, occurrence=None, dry_run=False):
        occurrence = occurrence or make_occurrence()
        series = {"occurrences": [occurrence]}
        return pfl.process_occurrence(make_repo(issue), "ethereum/pm", "acdt", series, occurrence, dry_run)

    def test_updates_resources_comment_and_posts(self, summary_exists, monkeypatch):
        monkeypatch.setattr(pfl, "page_is_live", lambda url: True)
        resources = make_resource_comment()
        issue = make_issue(body="### Agenda", comments=(resources, make_comment("+1")))
        assert self.run(issue) == URL
        resources.edit.assert_called_once_with(f"{RESOURCES}\n{FORKCAST_LINE}")
        issue.create_comment.assert_called_once_with(f"- Recording and summary: {URL}")

    def test_posts_without_a_resources_comment(self, summary_exists, monkeypatch):
        monkeypatch.setattr(pfl, "page_is_live", lambda url: True)
        issue = make_issue()
        assert self.run(issue) == URL
        issue.create_comment.assert_called_once_with(f"- Recording and summary: {URL}")

    def test_waits_when_page_is_not_live(self, summary_exists, monkeypatch):
        monkeypatch.setattr(pfl, "page_is_live", lambda url: False)
        resources = make_resource_comment()
        issue = make_issue(comments=(resources,))
        assert self.run(issue) is None
        resources.edit.assert_not_called()
        issue.create_comment.assert_not_called()

    def test_waits_without_summary(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pfl, "ARTIFACTS_DIR", tmp_path)
        page_is_live = Mock(return_value=True)
        monkeypatch.setattr(pfl, "page_is_live", page_is_live)
        issue = make_issue()
        assert self.run(issue) is None
        page_is_live.assert_not_called()
        issue.create_comment.assert_not_called()

    def test_human_comment_link_still_updates_resources_comment(self, summary_exists, monkeypatch):
        monkeypatch.setattr(pfl, "page_is_live", lambda url: True)
        resources = make_resource_comment()
        issue = make_issue(comments=(resources, make_comment(f"- Recording and summary: {URL}")))
        assert self.run(issue) == URL
        resources.edit.assert_called_once_with(f"{RESOURCES}\n{FORKCAST_LINE}")
        issue.create_comment.assert_not_called()

    def test_body_link_suppresses_the_new_comment(self, summary_exists, monkeypatch):
        monkeypatch.setattr(pfl, "page_is_live", lambda url: True)
        issue = make_issue(body=f"### Recording & Summary\n\n- {URL}")
        assert self.run(issue) == URL
        issue.create_comment.assert_not_called()

    def test_resources_comment_link_alone_does_not_suppress_the_new_comment(self, summary_exists, monkeypatch):
        """A retry after the edit succeeded but the comment failed still posts."""
        monkeypatch.setattr(pfl, "page_is_live", lambda url: True)
        resources = make_resource_comment(f"{RESOURCES}\n{FORKCAST_LINE}")
        issue = make_issue(comments=(resources,))
        assert self.run(issue) == URL
        resources.edit.assert_not_called()
        issue.create_comment.assert_called_once()

    def test_dry_run_changes_nothing(self, summary_exists, monkeypatch):
        monkeypatch.setattr(pfl, "page_is_live", lambda url: True)
        resources = make_resource_comment()
        issue = make_issue(comments=(resources,))
        assert self.run(issue, dry_run=True) is None
        resources.edit.assert_not_called()
        issue.create_comment.assert_not_called()
