"""Helpers for linking to a call's page on Forkcast (https://forkcast.org)."""

from modules.call_series_config import get_forkcast_type

FORKCAST_CALLS_URL = "https://forkcast.org/calls"


def forkcast_call_url(call_series: str, number: int) -> str:
    """Build the Forkcast page URL; Forkcast zero-pads call numbers to 3 digits."""
    return f"{FORKCAST_CALLS_URL}/{get_forkcast_type(call_series)}/{number:03d}/"


def render_resource_comment_line(url: str) -> str:
    """Render the Forkcast line of the bot's "Protocol Call Resources" comment."""
    return f"✅ **Forkcast**: [Recording & Summary]({url})"
