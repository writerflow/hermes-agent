import socket
import subprocess
import sys

import pytest


def test_no_outbound_connection():
    with pytest.raises(OSError):
        socket.create_connection(("1.1.1.1", 443), timeout=5)


def test_no_dns():
    # The pin's conftest fences socket.getaddrinfo inside the test process, so resolve in a
    # child process, which is outside that fence and sees only the container's network.
    proc = subprocess.run(
        [sys.executable, "-c", "import socket; socket.getaddrinfo('github.com', 443)"],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode != 0, "DNS resolved: the container has a network"
