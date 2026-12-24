"""The page runs only scripts this server delivers.

It loaded Chart.js and Alpine from a public site. Without that site the page had
no Pause button, and a changed file there could have pressed it.
"""

import re

import pytest
from fastapi.testclient import TestClient

import dashboard.server as dashboard_server

PAGE = (dashboard_server.DASHBOARD_DIR / "index.html").read_text(encoding="utf-8")
SCRIPTS = re.findall(r"<script[^>]*\bsrc=\"([^\"]+)\"", PAGE)


def test_the_page_names_its_two_libraries():
    assert len(SCRIPTS) == 2


@pytest.mark.parametrize("path", SCRIPTS)
def test_every_script_comes_from_this_server(path, monkeypatch):
    monkeypatch.setattr(dashboard_server, "_PASSWORD", "")
    assert path.startswith("/")
    answer = TestClient(dashboard_server.app).get(path)
    assert answer.status_code == 200
    assert "javascript" in answer.headers["content-type"]
    assert len(answer.content) > 40_000


@pytest.mark.parametrize("name", ["server.py", "..%2Fserver.py", "nothing.js"])
def test_no_other_file_is_delivered(name, monkeypatch):
    monkeypatch.setattr(dashboard_server, "_PASSWORD", "")
    answer = TestClient(dashboard_server.app).get(f"/vendor/{name}")
    assert answer.status_code == 404
