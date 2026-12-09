"""Shared test setup.

ALFREDO_TEST_MODE=1 is the only switch that lets ALFREDO_HITL_AUTO bypass the native
approval dialog. It is never honored outside the test suite.
"""

from __future__ import annotations

import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ["ALFREDO_TEST_MODE"] = "1"

STUDIO_BASE_URL = "http://127.0.0.1:8777"


def studio_client(app: FastAPI, *, authenticate: bool = True) -> TestClient:
    """TestClient on a loopback Host, logged in through the token-to-cookie exchange."""
    client = TestClient(app, base_url=STUDIO_BASE_URL)
    if authenticate:
        res = client.get(f"/?token={app.state.session_token}")
        assert res.status_code == 200, res.text
    return client


@pytest.fixture(autouse=True)
def _test_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALFREDO_TEST_MODE", "1")
    # Rich wraps at the terminal width; CI runners report 80 columns, which splits
    # long messages (and temp paths) across lines and breaks substring assertions.
    monkeypatch.setenv("COLUMNS", "200")
