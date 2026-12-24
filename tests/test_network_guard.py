"""The suite must not reach an external service, directly, through a proxy
set in the environment, or from a child process."""

import subprocess
import sys

import httpx
import pytest
import requests


@pytest.mark.parametrize("trust_env", [True, False])
def test_external_hosts_are_unreachable(trust_env):
    with httpx.Client(trust_env=trust_env, timeout=5) as client:
        with pytest.raises(httpx.ConnectError):
            client.get("https://api.telegram.org/")


def test_environment_proxy_is_not_used():
    """A developer's or CI's own proxy listens on loopback, which the socket
    guard allows, so requests used to leave through it."""
    proxies = requests.utils.get_environ_proxies("https://api.telegram.org/")
    assert proxies["https"] == proxies["http"] == "http://127.0.0.1:9"
    with pytest.raises(requests.exceptions.ProxyError):
        requests.get("https://api.telegram.org/", timeout=5)


def test_child_process_cannot_reach_external_hosts():
    code = (
        "import httpx, sys\n"
        "try:\n"
        "    httpx.get('https://api.telegram.org/', timeout=5)\n"
        "except httpx.ConnectError:\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n"
    )
    assert subprocess.run([sys.executable, "-c", code], timeout=30).returncode == 0


def test_loopback_bypasses_the_blocked_proxy():
    assert requests.utils.should_bypass_proxies("http://127.0.0.1:8765/", None)
    assert requests.utils.should_bypass_proxies("http://localhost:8765/", None)
