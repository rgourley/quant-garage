"""Shared request helper for SEC EDGAR.

EDGAR is not a Massive endpoint, so skills call it directly. SEC's fair-use
policy asks automated clients to identify themselves with contact details.
Set `SEC_USER_AGENT` to your name and email to send yours. Without it,
requests carry a plain client name, which SEC may refuse with a 403.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

# No URL in this one: EDGAR refuses client.DEFAULT_USER_AGENT.
DEFAULT_SEC_USER_AGENT = "quant-garage/0.1"


def sec_headers() -> dict[str, str]:
    """Headers for an EDGAR request. Reads the environment on every call."""
    # Claude Code exports the plugin's `sec_user_agent` user_config option
    # as CLAUDE_PLUGIN_OPTION_SEC_USER_AGENT.
    user_agent = (
        os.environ.get("SEC_USER_AGENT", "").strip()
        or os.environ.get("CLAUDE_PLUGIN_OPTION_SEC_USER_AGENT", "").strip()
        or DEFAULT_SEC_USER_AGENT
    )
    return {"User-Agent": user_agent}


def fetch_sec_json(url: str) -> dict[str, Any]:
    """GET a JSON document from EDGAR."""
    headers = sec_headers()
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 403 and headers["User-Agent"] == DEFAULT_SEC_USER_AGENT:
            e.msg = f"{e.msg} (set SEC_USER_AGENT to your name and email)"
        raise
