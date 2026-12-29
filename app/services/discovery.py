"""LAN auto-discovery for the Android app.

Listens for UDP broadcasts containing "PRISM" and replies with the server's
LAN IPs so clients can find Prism without a configured URL.

Protocol: client sends any datagram starting with b"PRISM" to UDP
PRISM_DISCOVERY_PORT; server replies JSON {"product": "prism", "ips": [...]}.
"""

import asyncio
import json
import logging
import os
import socket
import subprocess

log = logging.getLogger(__name__)

DISCOVERY_PORT = int(os.getenv("PRISM_DISCOVERY_PORT", "47819"))
_MAGIC = b"PRISM"


def _private_ipv4(addrs: list[str]) -> list[str]:
    out = []
    for ip in addrs:
        parts = ip.split(".")
        if len(parts) != 4:
            continue
        try:
            a, b = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if a == 10 or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168) or (a == 169 and b == 254):
            out.append(ip)
    return out


def _lan_ips() -> list[str]:
    """Best-effort private IPv4 addresses of this host."""
    ips: list[str] = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.255.255", 80))  # no traffic; picks primary iface
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        out = subprocess.run(
            ["hostname", "-I"], capture_output=True, text=True, timeout=3,
        ).stdout
        ips += out.split()
    except Exception:  # noqa: BLE001
        pass
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ips.append(info[4][0])
    except OSError:
        pass
    seen, result = set(), []
    for ip in _private_ipv4(ips):
        if ip not in seen:
            seen.add(ip)
            result.append(ip)
    return result


class _DiscoveryProtocol(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        if not data.strip().upper().startswith(_MAGIC):
            return
        ips = _lan_ips()
        if not ips:
            return
        payload = json.dumps({"product": "prism", "ips": ips}).encode()
        self.transport.sendto(payload, addr)
        log.info("discovery reply to %s: %s", addr[0], ips)


async def _run() -> None:
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        _DiscoveryProtocol, local_addr=("0.0.0.0", DISCOVERY_PORT),
    )
    log.info("LAN discovery listening on udp/%d", DISCOVERY_PORT)
    try:
        await asyncio.Event().wait()  # run until cancelled
    finally:
        transport.close()


def start() -> asyncio.Task:
    async def _guarded() -> None:
        try:
            await _run()
        except OSError as exc:
            log.warning("LAN discovery disabled: %r", exc)

    return asyncio.create_task(_guarded())
