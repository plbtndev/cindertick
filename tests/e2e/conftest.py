"""Start the demo server (real app + FakeBroker) in a subprocess for the browser tests."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def server_url(tmp_path_factory):
    port = _free_port()
    data = tmp_path_factory.mktemp("e2e-data")
    env = {**os.environ, "APP_PASSWORD": "demo", "PYTHONUNBUFFERED": "1"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "tests.e2e.serve_demo", "--port", str(port), "--data-dir", str(data)],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 30
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("demo server exited:\n" + proc.stdout.read().decode(errors="replace"))
        try:
            urllib.request.urlopen(url + "/api/health", timeout=1)
            break
        except OSError:
            time.sleep(0.2)
    else:
        proc.kill()
        raise RuntimeError("demo server did not start")
    yield url
    proc.terminate()
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.fixture(scope="session")
def base_url(server_url):
    # pytest-playwright uses base_url for page.goto("/...")
    return server_url


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args, playwright):
    # Test as a phone: the UI is mobile-first.
    device = {k: v for k, v in playwright.devices["iPhone 13"].items() if k != "default_browser_type"}
    return {**browser_context_args, **device}


@pytest.fixture
def logged_in(page):
    page.goto("/")
    page.get_by_label("Password").fill("demo")
    page.get_by_role("button", name="Unlock").click()
    page.locator("#equity").filter(has_text="$").wait_for()
    yield page
    # the page keeps polling: drop mocked requests that are still in flight
    page.unroute_all(behavior="ignoreErrors")
