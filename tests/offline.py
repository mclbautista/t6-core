"""Offline guard: any socket connection that is not loopback fails the test.

Copied from the t6-drives guard. Name lookups (`getaddrinfo`, `gethostbyname*`, `getnameinfo`)
and TCP connects made in the pytest process are covered. Child processes and raw
`sendto`/`sendmsg` calls are out of scope, and a block on a background thread stops the call
without necessarily failing the test.

`NetworkBlocked` derives from `BaseException` so that library code that catches `Exception`
cannot swallow the failure and carry on.
"""

import ipaddress
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch


class NetworkBlocked(BaseException):
    pass


def _is_loopback(address: Any) -> bool:
    if isinstance(address, (bytes, str)):  # AF_UNIX path or abstract address
        return True
    host = address[0]
    if host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check(address: Any) -> None:
    if not _is_loopback(address):
        raise NetworkBlocked(
            f"Real network call blocked: {address!r}. Tests run offline; use a fake "
            "(for Notion, t6.integrations.notion.testing.FakeNotion) or a loopback server instead."
        )


def _check_host(host: Any) -> None:
    if host is not None:
        _check((host, 0))


@contextmanager
def network_blocked() -> Iterator[None]:
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo
    real_gethostbyname = socket.gethostbyname
    real_gethostbyname_ex = socket.gethostbyname_ex
    real_gethostbyaddr = socket.gethostbyaddr
    real_getnameinfo = socket.getnameinfo

    def connect(self: socket.socket, address: Any) -> Any:
        _check(address)
        return real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> Any:
        _check(address)
        return real_connect_ex(self, address)

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        _check_host(host)
        return real_getaddrinfo(host, *args, **kwargs)

    def gethostbyname(host: str) -> Any:
        _check_host(host)
        return real_gethostbyname(host)

    def gethostbyname_ex(host: str) -> Any:
        _check_host(host)
        return real_gethostbyname_ex(host)

    def gethostbyaddr(host: str) -> Any:
        _check_host(host)
        return real_gethostbyaddr(host)

    def getnameinfo(sockaddr: Any, flags: int) -> Any:
        _check(sockaddr)
        return real_getnameinfo(sockaddr, flags)

    with (
        patch.object(socket, "gethostbyname", gethostbyname),
        patch.object(socket, "gethostbyname_ex", gethostbyname_ex),
        patch.object(socket, "gethostbyaddr", gethostbyaddr),
        patch.object(socket, "getnameinfo", getnameinfo),
        patch.object(socket.socket, "connect", connect),
        patch.object(socket.socket, "connect_ex", connect_ex),
        patch.object(socket, "getaddrinfo", getaddrinfo),
    ):
        yield
