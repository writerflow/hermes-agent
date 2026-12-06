import socket

import pytest


def test_no_outbound_connection():
    with pytest.raises(OSError):
        socket.create_connection(("1.1.1.1", 443), timeout=5)


def test_no_dns():
    with pytest.raises(OSError):
        socket.getaddrinfo("github.com", 443)
