"""Tests of discovery/network_scan.py. They use only this computer, and invented answers."""

from __future__ import annotations

import contextlib
import errno
import socket
import struct
import sys
import threading
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import network_scan  # noqa: E402
from network_scan import (  # noqa: E402
    Found,
    addresses_in,
    answers_ping,
    first_contact,
    netbios_answer,
    pointer_answer,
    pointer_question,
    title_of,
)
from switch_drift import DriftError  # noqa: E402


class RangeTest(unittest.TestCase):
    """Which addresses may be scanned."""

    ALLOWED = "192.0.2.1-192.0.2.20"

    def test_addresses_of_a_range(self) -> None:
        for spec, first, last, count in (
            ("192.0.2.1-192.0.2.20", 1, 20, 20),
            (" 192.0.2.8 - 9 ", 8, 9, 2),
            ("192.0.2.8/30", 8, 11, 4),
            ("192.0.2.9/30", 8, 11, 4),
            ("192.0.2.7", 7, 7, 1),
        ):
            with self.subTest(spec=spec):
                hosts = addresses_in(spec, self.ALLOWED)
                expected = (f"192.0.2.{first}", f"192.0.2.{last}", count)
                self.assertEqual((hosts[0], hosts[-1], len(hosts)), expected)

    def test_refused_ranges(self) -> None:
        for spec in (
            "192.0.2.0-5",
            "192.0.2.15-21",
            "192.0.2.0/24",
            "0.0.0.0/0",
            "198.51.100.1",
            "192.0.2.9-5",
            "192.0.2.5-",
            "192.0.2.1-300",
            "192.0.2.1,192.0.2.5",
            "",
        ):
            with self.subTest(spec=spec), self.assertRaises(DriftError):
                addresses_in(spec, self.ALLOWED)
        with self.assertRaisesRegex(DriftError, "more than 256"):
            addresses_in("192.0.0.0/16", "192.0.0.0/8")


def pointer_message(name: bytes, extra: bytes = b"") -> bytes:
    """Return an answer to the question for 192.0.2.7, with this encoded name."""
    question = pointer_question("192.0.2.7")[12:]
    record = b"\xc0\x0c" + struct.pack("!HHIH", 12, 1, 60, len(name)) + name
    return struct.pack("!6H", 1, 0x8400, 1, 1, 0, 0) + question + record + extra


class AnswerTest(unittest.TestCase):
    """Reading answers that another device wrote."""

    def test_pointer(self) -> None:
        self.assertEqual(pointer_answer(pointer_message(b"\x03nas\x05local\0")), "nas")
        at = len(pointer_message(b"xx"))
        compressed = pointer_message(struct.pack("!H", 0xC000 | at), b"\x03nas\x05local\0")
        self.assertEqual(pointer_answer(compressed), "nas")

    def test_broken_pointer(self) -> None:
        good = pointer_message(b"\x03nas\x05local\0")
        endless = pointer_message(struct.pack("!H", 0xC000 | (len(pointer_message(b"")))))
        for message in (*(good[:end] for end in range(len(good))), endless, b"\xff" * 80):
            with self.subTest(message=message):
                self.assertIn(pointer_answer(message), ("", "nas"))

    def test_netbios(self) -> None:
        def entry(name: bytes, kind: int, flags: int) -> bytes:
            return name.ljust(15) + bytes([kind, flags, 0])

        entries = entry(b"HOME", 0, 0x84) + entry(b"PC-1", 0x20, 4) + entry(b"PC-1", 0, 4)
        message = bytes(56) + b"\x03" + entries
        self.assertEqual(netbios_answer(message), "PC-1")
        for end in range(len(message)):
            self.assertIn(netbios_answer(message[:end]), ("", "PC-1"))
        self.assertEqual(netbios_answer(bytes(56) + b"\x01" + entry(b"HOME", 0, 0x84)), "")

    def test_description(self) -> None:
        for found, text in (
            (Found(True), "in use, says nothing about itself"),
            (Found(True, "SSH-2.0-OpenSSH_10.2"), "OpenSSH_10.2"),
            (Found(True, ports=(9100, 80), name="P1"), "P1, looks like a printer"),
            (Found(True, ports=(80,), title="Router"), 'web page "Router"'),
            (Found(True, ports=(80, 443)), "open port 80, 443"),
        ):
            with self.subTest(text=text):
                self.assertEqual(str(found), text)

    def test_only_cisco_gets_the_login(self) -> None:
        for banner, expected in (
            ("SSH-2.0-Cisco-1.25", True),
            ("SSH-1.99-Cisco-1.25", True),
            ("SSH-2.0-OpenSSH_10.2 Cisco-1", False),
            ("", False),
        ):
            with self.subTest(banner=banner):
                self.assertEqual(Found(True, banner).is_cisco, expected)


class ConnectionTest(unittest.TestCase):
    """What a real connection gives."""

    def with_server(self, answer: bytes, close: bool, use: Callable[[int], object]) -> object:
        """Call `use` with the port of a local server that sends this answer once."""
        with socket.create_server(("127.0.0.1", 0)) as server:
            done = threading.Event()

            def serve() -> None:
                connection, _ = server.accept()
                with connection:
                    connection.sendall(answer)
                    if not close:
                        done.wait(5)

            thread = threading.Thread(target=serve)
            thread.start()
            try:
                return use(server.getsockname()[1])
            finally:
                done.set()
                thread.join()

    def test_banner(self) -> None:
        for answer, close, expected in (
            (b"SSH-2.0-Cisco-1.25\n", False, "SSH-2.0-Cisco-1.25"),
            (b"Welcome\r\nSSH-2.0-OpenSSH_10.2\r\n", False, "SSH-2.0-OpenSSH_10.2"),
            (b"220 mail server\r\n", True, ""),
            (b"", False, ""),
            (b"SSH-2.0-Cisco", True, ""),
        ):
            with self.subTest(answer=answer):
                found = self.with_server(
                    answer, close, lambda port: first_contact("127.0.0.1", port, banner_timeout=0.5)
                )
                self.assertEqual(found, Found(True, expected))

    def test_address_without_ssh(self) -> None:
        for error, exists in (
            (ConnectionRefusedError(), True),
            (OSError(errno.EHOSTUNREACH, "No route to host"), False),
            (OSError(errno.ENETUNREACH, "Network is unreachable"), False),
        ):
            with (
                self.subTest(error=error),
                mock.patch("socket.create_connection", side_effect=error),
            ):
                self.assertEqual(first_contact("192.0.2.1"), Found(exists))

    def test_timeout_is_not_a_device(self) -> None:
        """Only an answer to a ping makes an address that timed out one that is in use."""
        for answer, expected in ((True, Found(True)), (False, Found(False, silent=True))):
            with (
                self.subTest(answer=answer),
                mock.patch("socket.create_connection", side_effect=TimeoutError()),
                mock.patch.object(network_scan, "answers_ping", return_value=answer),
            ):
                self.assertEqual(first_contact("192.0.2.1"), expected)

    def test_ping_without_permission(self) -> None:
        with mock.patch("socket.socket", side_effect=PermissionError()):
            self.assertFalse(answers_ping("127.0.0.1"))

    def test_title(self) -> None:
        head = b"HTTP/1.0 200 OK\r\n\r\n"
        for answer, expected in (
            (head + b"<html><TITLE a='b'>My\n &amp; NAS</title>", "My & NAS"),
            (head + b"<title>" + b"x" * 99 + b"</title>", "x" * 60),
            (head + b"no title", ""),
            (b"HTTP/1.0 302 Found\r\nLocation: /x\r\n\r\n<title>Moved</title>", ""),
            (b"not a web server\r\n", ""),
        ):
            with self.subTest(answer=answer):
                title = self.with_server(answer, True, lambda port: title_of("127.0.0.1", port))
                self.assertEqual(title, expected)

    def test_title_that_never_ends(self) -> None:
        """A device that sends one byte at a time cannot hold the scan."""
        with socket.create_server(("127.0.0.1", 0)) as server:

            def drip() -> None:
                connection, _ = server.accept()
                with connection, contextlib.suppress(OSError):
                    connection.sendall(b"HTTP/1.0 200 OK\r\nX: ")
                    for _ in range(100):
                        connection.sendall(b"x")
                        time.sleep(0.05)

            thread = threading.Thread(target=drip)
            thread.start()
            start = time.monotonic()
            with mock.patch.object(network_scan, "TIMEOUT", 0.3):
                self.assertEqual(title_of("127.0.0.1", server.getsockname()[1]), "")
            self.assertLess(time.monotonic() - start, 2)
            thread.join()

    def test_scan(self) -> None:
        """A Cisco switch and a free address are asked nothing more."""
        first = {
            "192.0.2.1": Found(True),
            "192.0.2.2": Found(True, "SSH-2.0-Cisco-1.25"),
            "192.0.2.3": Found(False),
        }
        with (
            mock.patch.object(network_scan, "first_contact", side_effect=first.get),
            mock.patch.object(
                network_scan, "is_open", side_effect=lambda _, port: port in (53, 80)
            ) as is_open,
            mock.patch.object(network_scan, "name_of", return_value="gw") as name_of,
            mock.patch.object(network_scan, "title_of", return_value="Router"),
        ):
            found = network_scan.scan(list(first))
        self.assertEqual({call.args[0] for call in is_open.call_args_list}, {"192.0.2.1"})
        name_of.assert_called_once_with("192.0.2.1", ["192.0.2.1"])
        self.assertEqual(str(found["192.0.2.1"]).split(",")[0], "gw")
        for host in ("192.0.2.2", "192.0.2.3"):
            self.assertEqual(found[host], first[host])

    def test_scan_of_silent_addresses(self) -> None:
        """Of two addresses that timed out, only the one with an open port is in use."""
        with (
            mock.patch.object(
                network_scan, "first_contact", return_value=Found(False, silent=True)
            ),
            mock.patch.object(
                network_scan, "is_open", side_effect=lambda host, port: (host, port) == ("b", 445)
            ),
            mock.patch.object(network_scan, "name_of", return_value="") as name_of,
        ):
            found = network_scan.scan(["a", "b"])
        self.assertFalse(found["a"].exists)
        self.assertEqual(found["b"], Found(True, ports=(445,)))
        name_of.assert_called_once_with("b", [])

    def test_scan_without_time(self) -> None:
        """After the deadline nothing more is asked, and the result says so."""
        with (
            mock.patch.object(network_scan, "SCAN_SECONDS", 0),
            mock.patch.object(network_scan, "first_contact", return_value=Found(True)),
            mock.patch.object(network_scan, "is_open") as is_open,
            mock.patch.object(network_scan, "name_of") as name_of,
        ):
            found = network_scan.scan(["192.0.2.1"])
        is_open.assert_not_called()
        name_of.assert_not_called()
        self.assertEqual(str(found["192.0.2.1"]), "no time to ask more")


if __name__ == "__main__":
    unittest.main()
