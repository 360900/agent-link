# SPDX-License-Identifier: GPL-3.0-or-later
import subprocess

import pytest


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Keep tests away from the real config, state, ngrok token and git identity."""
    monkeypatch.setenv("AGENT_LINK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGENT_LINK_NO_TUNNEL", "1")
    monkeypatch.delenv("NGROK_AUTHTOKEN", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for xdg in ("XDG_CONFIG_HOME", "XDG_STATE_HOME"):  # e.g. opencode's config and service file
        monkeypatch.setenv(xdg, str(tmp_path / xdg.lower()))


@pytest.fixture
def anyio_backend():
    return "asyncio"


def make_repo(path, origin="git@github.com:friends/project.git"):
    path.mkdir(parents=True)
    run = lambda *a: subprocess.run(["git", *a], cwd=path, check=True, capture_output=True)  # noqa: E731
    run("init", "-q", "-b", "main")
    run("remote", "add", "origin", origin)
    (path / "src").mkdir()
    (path / "src" / "parser.py").write_text("x = 1\n")
    run("add", ".")
    run("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")
    return path
