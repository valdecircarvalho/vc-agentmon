"""Optional alerts for waiting sessions, full contexts and low quotas ([alerts] in config.toml)."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import threading
import time
import urllib.request

from agent_top.config import get_config
from agent_top.log import log_limited
from agent_top.models import AgentSession

log = logging.getLogger(__name__)


class AlertMonitor:
    """Raises each condition once, and re-arms it when the condition clears."""

    def __init__(self) -> None:
        self._waiting_since: dict[str, float] = {}
        self._active: set[tuple[str, str]] = set()

    def check(self, sessions: list[AgentSession], quotas: dict[str, dict], now: float | None = None) -> list[dict]:
        """Return the alerts that just started. Payloads never carry prompts, paths or command lines."""
        cfg = get_config()["alerts"]
        now = time.monotonic() if now is None else now
        current: dict[tuple[str, str], dict] = {}

        waiting = {s.session_key for s in sessions if s.status == "WAIT"}
        self._waiting_since = {k: self._waiting_since.get(k, now) for k in waiting}
        for s in sessions:
            waited = now - self._waiting_since.get(s.session_key, now)
            if s.status == "WAIT" and waited >= cfg["wait_seconds"]:
                current[(s.session_key, "wait")] = self._alert(s.tool, s.name, "wait", round(waited))
            if s.context_pct >= cfg["context_pct"]:
                current[(s.session_key, "context")] = self._alert(s.tool, s.name, "context", s.context_pct)

        accounts = {("claude", ""): quotas.get("claude") or {}}
        accounts |= {("codex", acct): info for acct, info in (quotas.get("codex") or {}).items()}
        for (tool, acct), info in accounts.items():
            for window in ("5h", "7d"):
                left = info.get(f"{window}_rem")
                if left is not None and left <= cfg["quota_remaining_pct"]:
                    current[(f"{tool}:{acct}", window)] = self._alert(tool, acct, f"quota_{window}", left)

        new = [alert for key, alert in current.items() if key not in self._active]
        self._active = set(current)
        return new

    @staticmethod
    def _alert(tool: str, session: str, rule: str, value: float) -> dict:
        return {"tool": tool, "session": session, "rule": rule, "value": value}


def _describe(a: dict) -> str:
    text = {
        "wait": f"waiting for {a['value']}s",
        "context": f"context at {a['value']:.0f}%",
        "quota_5h": f"5h quota: {a['value']}% left",
        "quota_7d": f"7d quota: {a['value']}% left",
    }[a["rule"]]
    return f"{a['session']}: {text}" if a["session"] else text


def _deliver(alerts: list[dict], desktop: bool, webhook_url: str) -> None:
    notify = shutil.which("notify-send") if desktop else None
    for a in alerts:
        try:
            if notify:
                subprocess.run([notify, "--", f"vcagentmon · {a['tool']}", _describe(a)], timeout=5, check=False)
            if webhook_url:
                request = urllib.request.Request(
                    webhook_url, data=json.dumps(a).encode(), headers={"Content-Type": "application/json"}
                )
                urllib.request.urlopen(request, timeout=5).close()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            log_limited(log, logging.WARNING, "alert", "alert not delivered: %s", exc)


def send_alerts(alerts: list[dict]) -> None:
    """Deliver in the background so a slow webhook never delays collection."""
    cfg = get_config()["alerts"]
    if alerts:
        threading.Thread(target=_deliver, args=(alerts, cfg["desktop"], cfg["webhook_url"]), daemon=True).start()
