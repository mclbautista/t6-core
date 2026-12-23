import socket
import unittest

from offline import NetworkBlocked


class OfflineGuardTests(unittest.TestCase):
    def test_real_network_call_fails_with_clear_message(self) -> None:
        with self.assertRaisesRegex(NetworkBlocked, "Real network call blocked.*api.notion.com"):
            socket.create_connection(("api.notion.com", 443), timeout=1)

    def test_blocked_by_address_too(self) -> None:
        for method in ("connect", "connect_ex"):
            with self.subTest(method=method), socket.socket() as client:
                client.settimeout(1)
                with self.assertRaisesRegex(NetworkBlocked, "Real network call blocked"):
                    getattr(client, method)(("203.0.113.5", 443))

    def test_name_lookups_are_blocked(self) -> None:
        lookups = (
            lambda: socket.gethostbyname("api.notion.com"),
            lambda: socket.gethostbyname_ex("api.notion.com"),
            lambda: socket.gethostbyaddr("203.0.113.5"),
            lambda: socket.getnameinfo(("203.0.113.5", 443), 0),
            lambda: socket.getaddrinfo("api.notion.com", 443),
        )
        for lookup in lookups:
            with self.assertRaisesRegex(NetworkBlocked, "Real network call blocked"):
                lookup()

    def test_loopback_lookups_are_allowed(self) -> None:
        socket.gethostbyname("localhost")
        socket.gethostbyaddr("127.0.0.1")
        socket.getnameinfo(("127.0.0.1", 80), 0)

    def test_loopback_is_allowed(self) -> None:
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            with socket.create_connection(server.getsockname(), timeout=1):
                pass

    def test_a_library_catching_exception_cannot_swallow_the_block(self) -> None:
        def swallow() -> None:
            try:
                socket.create_connection(("api.notion.com", 443), timeout=1)
            except Exception:  # noqa: BLE001, S110
                pass

        with self.assertRaises(NetworkBlocked):
            swallow()
