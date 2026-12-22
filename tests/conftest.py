import pytest

from agent_top import config
from agent_top.models import AgentSession


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    """Never read the developer's real config file."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    config.get_config.cache_clear()
    yield
    config.get_config.cache_clear()


@pytest.fixture
def make_session():
    def _make(key="claude:abc", **kw):
        base = dict(
            session_key=key, tool=key.split(":")[0], pid=100, ppid=1, tty="pts/1", status="BUSY", name="n",
            model="claude-opus-5-6", effort="", cwd="/tmp/p", git_branch="main", cpu_pct=0.0, mem_mb=0.0,
            uptime_sec=5.0, session_id=key.split(":")[-1], started_at_ms=1_700_000_000_000,
        )
        base.update(kw)
        return AgentSession(**base)

    return _make
