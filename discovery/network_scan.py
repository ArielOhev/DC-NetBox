"""Find what is on a range of addresses, and what it says about itself without a login.

Used by the NetBox script (netbox_scripts/switch_comparison.py). It only opens connections,
asks for names, and reads the first web page. No login and no password is ever sent from
here. Everything that comes back was chosen by the other side, so it is a hint, not a fact.
"""

from __future__ import annotations

import contextlib
import errno
import html
import http.client
import ipaddress
import re
import socket
import ssl
import struct
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace

from switch_drift import DriftError

# Most addresses in one scan, so that a wrong setting cannot start a very long one.
MAX_ADDRESSES = 256

# Connections that are open at the same time.
PROBES = 32

# Seconds to wait for an address. The system needs 3.1 to find out that nothing uses it, and
# to know that early saves the questions to a free address.
FIRST_TIMEOUT = 5.0
# Seconds to wait for the SSH version line. A virtual switch under load can be slow.
BANNER_TIMEOUT = 10.0
# Seconds to wait for each further question to a device that is there.
TIMEOUT = 1.5

# Seconds after which a scan asks no new questions, so a large range cannot take forever.
SCAN_SECONDS = 100.0

SSH_PORT = 22
WEB_PORTS = (80, 443, 8080)

# What an open port says about a device, the clearest one first.
KINDS = (
    (62078, "an iPhone or iPad"),
    (9100, "a printer"),
    (515, "a printer"),
    (8009, "a Chromecast or Android TV"),
    (1400, "a Sonos speaker"),
    (554, "a camera or video recorder"),
    (3389, "a Windows computer"),
    (135, "a Windows computer"),
    (53, "a router or DNS server"),
    (445, "a computer or NAS with shared files"),
)
PORTS = tuple(dict.fromkeys((*(port for port, _ in KINDS), *WEB_PORTS)))

# Longest name or page title that is shown.
MAX_TEXT = 60


@dataclass(frozen=True)
class Found:
    """What is at one address."""

    # Whether anything uses the address, which needs an answer of any kind from it.
    exists: bool
    # The SSH version line, for example SSH-2.0-Cisco-1.25. Empty without SSH.
    banner: str = ""
    # The other open ports that were tried.
    ports: tuple[int, ...] = ()
    # The name that the device or the DNS server of the network gives. Often empty.
    name: str = ""
    # The title of its web page.
    title: str = ""
    # Whether there was time for all questions.
    complete: bool = True
    # Whether the first connection only timed out. The address is then free, or it has a
    # device with a firewall, and only an open port can still tell.
    silent: bool = False

    @property
    def is_cisco(self) -> bool:
        """Whether the banner is of a Cisco switch. Only then may a login be sent."""
        return re.match(r"SSH-[\d.]+-Cisco-", self.banner) is not None

    def __str__(self) -> str:
        """Describe it in a few words, without claiming more than what was seen."""
        parts = [self.name] if self.name else []
        kind = next((kind for port, kind in KINDS if port in self.ports), "")
        if kind:
            parts.append(f"looks like {kind}")
        if self.banner:
            parts.append(self.banner.split("-", 2)[-1])
        if self.title:
            parts.append(f'web page "{self.title}"')
        elif not parts and self.ports:
            parts.append(f"open port {', '.join(map(str, self.ports))}")
        if not self.complete:
            parts.append("no time to ask more")
        return ", ".join(parts) or "in use, says nothing about itself"


# --- Ranges -----------------------------------------------------------------------


def bounds(spec: str, name: str) -> tuple[ipaddress.IPv4Address, ipaddress.IPv4Address]:
    """Return the first and the last address of a range.

    It is written 192.168.1.80-192.168.1.99, 192.168.1.80-99, 192.168.1.80/28, or as one
    address.
    """
    first, dash, last = (part.strip() for part in spec.partition("-"))
    if last and "." not in last:
        last = f"{first.rpartition('.')[0]}.{last}"
    try:
        if "/" in first and not dash:
            network = ipaddress.IPv4Network(first, strict=False)
            return network.network_address, network.broadcast_address
        return ipaddress.IPv4Address(first), ipaddress.IPv4Address(last if dash else first)
    except ValueError as exc:
        raise DriftError(
            f"{name} cannot be read: {spec!r}. "
            "Write it like 192.168.1.80-192.168.1.99 or 192.168.1.80/28."
        ) from exc


def addresses_in(spec: str, allowed: str) -> list[str]:
    """Return the addresses of a range that a person typed. All must be inside `allowed`."""
    start, end = bounds(spec, "The address range")
    if end < start:
        raise DriftError(f"The range {spec} ends before it starts.")
    first, last = bounds(allowed, "SCAN_RANGE")
    if start < first or end > last:
        raise DriftError(
            f"{spec} is not completely inside the range that may be scanned, so nothing was "
            f"scanned. Allowed: {allowed}. To change it, edit SCAN_RANGE in the .env file on "
            "the server and run ./docker/netbox.sh up."
        )
    if int(end) - int(start) >= MAX_ADDRESSES:
        raise DriftError(f"{spec} has more than {MAX_ADDRESSES} addresses.")
    return [str(ipaddress.IPv4Address(number)) for number in range(int(start), int(end) + 1)]


# --- One address -------------------------------------------------------------------


def first_contact(
    host: str, port: int = SSH_PORT, banner_timeout: float = BANNER_TIMEOUT
) -> Found:
    """Say whether anything uses the address, and read its SSH version line."""
    try:
        connection = socket.create_connection((host, port), FIRST_TIMEOUT)
    except ConnectionRefusedError:
        return Found(exists=True)
    except TimeoutError:
        # Not a sign of a device: Linux limits how many "no route to host" messages it sends
        # to a container, so with many free addresses some of them end here.
        return Found(exists=True) if answers_ping(host) else Found(exists=False, silent=True)
    except OSError as exc:
        return Found(exists=exc.errno == errno.ECONNRESET)
    received = b""
    deadline = time.monotonic() + banner_timeout
    with connection:
        # A server may send other lines before the version line (RFC 4253, 4.2). The limits
        # stop one that sends forever.
        while len(received) < 4096 and (left := deadline - time.monotonic()) > 0:
            connection.settimeout(left)
            try:
                part = connection.recv(1024)
            except OSError:
                break
            received += part
            for line in received.split(b"\n")[:-1]:
                if line.startswith(b"SSH-"):
                    return Found(True, line[:MAX_TEXT].decode("ascii", "replace").strip())
            if not part:
                break
    return Found(exists=True)


def answers_ping(host: str) -> bool:
    """Say whether the address answers a ping. Without permission to send one, it does not."""
    echo = struct.pack("!BBHHH", 8, 0, 0, 0, 1)  # the system fills in the checksum and the id
    with contextlib.suppress(OSError):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP) as connection:
            connection.settimeout(TIMEOUT)
            connection.connect((host, 0))
            connection.send(echo)
            return connection.recv(64)[:1] == b"\0"
    return False


def is_open(host: str, port: int) -> bool:
    """Say whether a TCP port accepts a connection. Nothing is sent to it."""
    try:
        socket.create_connection((host, port), TIMEOUT).close()
    except OSError:
        return False
    return True


def ask(host: str, port: int, question: bytes) -> bytes:
    """Send one UDP question and return the answer, or nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
        connection.settimeout(TIMEOUT)
        try:
            connection.connect((host, port))  # answers from other addresses are ignored
            connection.send(question)
            return connection.recv(4096)
        except OSError:
            return b""


def pointer_question(host: str) -> bytes:
    """Return the DNS question for the name of an address."""
    labels = [*reversed(host.split(".")), "in-addr", "arpa"]
    name = b"".join(bytes([len(label)]) + label.encode() for label in labels)
    return struct.pack("!6H", 0x4E42, 0x0100, 1, 0, 0, 0) + name + struct.pack("!BHH", 0, 12, 1)


def _dns_name(message: bytes, at: int) -> tuple[str, int]:
    """Return a name inside a DNS message, and the position after it."""
    labels: list[str] = []
    after = 0
    for _ in range(64):  # more steps than any valid name needs, against endless pointers
        length = message[at]
        if length >= 0xC0:
            after = after or at + 2
            at = struct.unpack_from("!H", message, at)[0] & 0x3FFF
        elif length:
            labels.append(message[at + 1 : at + 1 + length].decode("utf-8", "replace"))
            at += 1 + length
        else:
            return ".".join(labels), after or at + 1
    raise ValueError("endless name")


def pointer_answer(message: bytes) -> str:
    """Return the name in the answer to pointer_question, without the domain."""
    try:
        questions, answers = struct.unpack_from("!2H", message, 4)
        at = 12
        for _ in range(questions):
            at = _dns_name(message, at)[1] + 4
        for _ in range(answers):
            at = _dns_name(message, at)[1]
            kind, _, _, length = struct.unpack_from("!HHIH", message, at)
            if kind == 12:
                return _dns_name(message, at + 10)[0].split(".")[0]
            at += 10 + length
    except (struct.error, IndexError, ValueError):
        pass
    return ""


# Asks a Windows computer or a file server for its names (NetBIOS node status, RFC 1002).
NETBIOS_QUESTION = (
    struct.pack("!6H", 0x4E42, 0, 1, 0, 0, 0)
    + (b"\x20CK" + b"A" * 30)
    + struct.pack("!BHH", 0, 33, 1)
)


def netbios_answer(message: bytes) -> str:
    """Return the computer name in the answer to NETBIOS_QUESTION."""
    names = message[57:]
    for at in range(0, 18 * (message[56] if len(message) > 56 else 0), 18):
        entry = names[at : at + 18]
        # Type 0 is the computer. The highest bit of the flags marks a group.
        if len(entry) == 18 and entry[15] == 0 and not entry[16] & 0x80:
            return entry[:15].decode("ascii", "replace").strip(" \0")
    return ""


def name_of(host: str, dns_servers: Sequence[str]) -> str:
    """Return the name that the device gives itself, or that a DNS server has for it."""
    question = pointer_question(host)
    name = pointer_answer(ask(host, 5353, question)) or netbios_answer(
        ask(host, 137, NETBIOS_QUESTION)
    )
    for server in dns_servers:
        name = name or pointer_answer(ask(server, 53, question))
    return name[:MAX_TEXT]


def _hang_up(connection: socket.socket) -> None:
    """End a connection that another thread is still reading, which then gets no more."""
    with contextlib.suppress(OSError):  # it was closed in the meantime
        socket.socket.shutdown(connection, socket.SHUT_RDWR)


def title_of(host: str, port: int) -> str:
    """Return the title of the first web page. Nobody logs in, and no link is followed."""
    connection: http.client.HTTPConnection
    if port == 443:
        # The certificate is not checked, because nothing secret is sent.
        context = ssl._create_unverified_context()
        connection = http.client.HTTPSConnection(host, port, timeout=TIMEOUT, context=context)
    else:
        connection = http.client.HTTPConnection(host, port, timeout=TIMEOUT)
    page = b""
    timer = None
    try:
        connection.connect()
        # TIMEOUT is for each read, so a device that sends byte by byte could go on forever.
        timer = threading.Timer(2 * TIMEOUT, _hang_up, [connection.sock])
        timer.start()
        connection.request("GET", "/")
        answer = connection.getresponse()
        if answer.status >= 300:
            return ""
        while len(page) < 32768 and (part := answer.read1(8192)):
            page += part
    except (OSError, http.client.HTTPException, ValueError):
        pass
    finally:
        if timer:
            timer.cancel()
        connection.close()
    match = re.search(r"<title[^>]*>(.*?)</title", page.decode("utf-8", "replace"), re.S | re.I)
    return " ".join(html.unescape(match[1]).split())[:MAX_TEXT] if match else ""


# --- A range -----------------------------------------------------------------------


def scan(hosts: Sequence[str]) -> dict[str, Found]:
    """Return what is at every address."""
    deadline = time.monotonic() + SCAN_SECONDS

    def in_time() -> bool:
        return time.monotonic() < deadline

    with ThreadPoolExecutor(max_workers=PROBES) as pool:
        found = dict(zip(hosts, pool.map(first_contact, hosts)))
        # A Cisco switch is read with a login by the caller, so nothing more is asked here.
        others = [
            host
            for host in hosts
            if (found[host].exists or found[host].silent) and not found[host].is_cisco
        ]

        pairs = [(host, port) for host in others for port in PORTS]
        answers = pool.map(lambda pair: in_time() and is_open(*pair), pairs)
        opened = [pair for pair, answer in zip(pairs, answers) if answer]
        ports = {host: tuple(port for owner, port in opened if owner == host) for host in others}
        # A silent address without an open port is free as far as anyone can see.
        others = [host for host in others if found[host].exists or ports[host]]

        servers = [host for host in others if 53 in ports[host]][:2]

        def name(host: str) -> str:
            return name_of(host, servers) if in_time() else ""

        names = dict(zip(others, pool.map(name, others)))

        def first_title(host: str) -> str:
            web = [port for port in WEB_PORTS if port in ports[host]]
            pages = (title_of(host, port) for port in web if in_time())
            return next(filter(None, pages), "")

        titles = dict(zip(others, pool.map(first_title, others)))
        complete = in_time()
    for host in others:
        found[host] = replace(
            found[host],
            exists=True,
            silent=False,
            ports=ports[host],
            name=names[host],
            title=titles[host],
            complete=complete,
        )
    return found
