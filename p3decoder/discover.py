"""Find P3 decoders on the wired LAN.

Strategy, cheapest first:
1. Broadcast ping on each wired interface so the decoder ARPs us (fills the neighbour table).
2. Listen briefly for UDP datagrams on the decoder discovery ports (5303, 5403).
3. Probe TCP 5403 on neighbours, MYLAPS/AMB MAC prefix (00:04:B7) first.
4. Probe TCP 5403 on every address of each wired subnet.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .protocol import DEFAULT_PORT, TOR, FrameReader, ProtocolError, decode_frame, version_request

AMB_OUI = "00:04:b7"
UDP_DISCOVERY_PORTS = (5303, 5403)
MAX_SCAN_PREFIX = 16


@dataclass(frozen=True, slots=True)
class WiredInterface:
    name: str
    up: bool
    networks: tuple[ipaddress.IPv4Interface, ...]


def _ip_json(*args: str) -> list[dict]:
    out = subprocess.run(["ip", "-j", *args], capture_output=True, text=True, check=True).stdout
    return json.loads(out or "[]")


def wired_interfaces(only: str | None = None) -> list[WiredInterface]:
    result = []
    for link in _ip_json("addr", "show"):
        name = link["ifname"]
        if only and name != only:
            continue
        sys = Path("/sys/class/net", name)
        if not only and (not (sys / "device").exists() or (sys / "wireless").exists()):
            continue  # skip virtual (docker, lo, vpn) and wifi interfaces
        nets = tuple(
            ipaddress.IPv4Interface(f"{a['local']}/{a['prefixlen']}")
            for a in link.get("addr_info", [])
            if a.get("family") == "inet"
        )
        result.append(WiredInterface(name, link.get("operstate") == "UP", nets))
    return result


def neighbours(iface: str) -> list[tuple[str, str]]:
    """(ip, mac) of IPv4 neighbours on `iface`."""
    out = []
    for entry in _ip_json("-4", "neigh", "show", "dev", iface):
        mac = entry.get("lladdr")
        if mac and entry.get("state", ["FAILED"])[0] != "FAILED":
            out.append((entry["dst"], mac.lower()))
    return out


def broadcast_ping(iface: str, net: ipaddress.IPv4Interface) -> None:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            ["ping", "-b", "-c", "2", "-i", "0.3", "-W", "1", "-I", iface, str(net.network.broadcast_address)],
            capture_output=True,
            timeout=5,
        )


async def listen_udp(duration: float) -> set[str]:
    """Source addresses of any datagram arriving on the discovery ports."""
    senders: set[str] = set()
    loop = asyncio.get_running_loop()

    class Proto(asyncio.DatagramProtocol):
        def datagram_received(self, data: bytes, addr: tuple) -> None:
            senders.add(addr[0])

    transports = []
    for port in UDP_DISCOVERY_PORTS:
        with contextlib.suppress(OSError):
            transport, _ = await loop.create_datagram_endpoint(
                Proto, local_addr=("0.0.0.0", port), allow_broadcast=True, reuse_port=True
            )
            transports.append(transport)
    await asyncio.sleep(duration)
    for transport in transports:
        transport.close()
    return senders


async def probe(host: str, port: int = DEFAULT_PORT, timeout: float = 0.6) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (OSError, TimeoutError):
        return False
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return True


async def probe_many(hosts: list[str], port: int, concurrency: int = 512, timeout: float = 0.6) -> list[str]:
    sem = asyncio.Semaphore(concurrency)

    async def one(host: str) -> str | None:
        async with sem:
            return host if await probe(host, port, timeout) else None

    return [h for h in await asyncio.gather(*(one(h) for h in hosts)) if h]


async def discover(iface: str | None = None, port: int = DEFAULT_PORT, full_scan: bool = True, log=print) -> list[str]:
    ifaces = [i for i in wired_interfaces(iface) if i.networks]
    if not ifaces:
        log("No wired interface with an IPv4 address. Is the ethernet cable plugged in and the link up?")
        log("  check: nmcli device status ; nmcli connection up mylaps-lan")
        return []

    for i in ifaces:
        log(f"Interface {i.name}: {', '.join(map(str, i.networks))}")
        for net in i.networks:
            broadcast_ping(i.name, net)

    log("Listening for decoder broadcasts...")
    udp_senders = await listen_udp(2.0)
    own = {str(n.ip) for i in ifaces for n in i.networks}
    candidates: list[str] = sorted(udp_senders - own)
    neigh = [(ip, mac) for i in ifaces for ip, mac in neighbours(i.name)]
    candidates += [ip for ip, mac in neigh if mac.startswith(AMB_OUI) and ip not in candidates]
    candidates += [ip for ip, _ in neigh if ip not in candidates]
    for ip, mac in neigh:
        tag = "  <- MYLAPS/AMB hardware" if mac.startswith(AMB_OUI) else ""
        log(f"  neighbour {ip:15} {mac}{tag}")

    if candidates:
        found = await probe_many(candidates, port)
        if found:
            return found

    if not full_scan:
        return []
    found: list[str] = []
    for i in ifaces:
        for net in i.networks:
            network = net.network
            if network.prefixlen < MAX_SCAN_PREFIX:
                log(f"Skipping scan of {network}: larger than /{MAX_SCAN_PREFIX}")
                continue
            hosts = [str(h) for h in network.hosts() if str(h) not in own]
            log(f"Scanning {network} ({len(hosts)} addresses) for TCP port {port}...")
            found += await probe_many(hosts, port, timeout=0.4 if network.prefixlen < 22 else 0.8)
    return found


async def identify(host: str, port: int = DEFAULT_PORT, timeout: float = 2.0) -> dict | None:
    """Ask what answers on host:port. {"host", "description", "version", "decoder_id"} (empty description and
    no id if it does not reply like a P3 decoder); None if the port does not accept a connection."""
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (OSError, TimeoutError):
        return None
    info = {"host": host, "description": "", "version": "", "decoder_id": None}
    frames = FrameReader()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    try:
        writer.write(version_request())
        await writer.drain()
        while (left := deadline - loop.time()) > 0:
            data = await asyncio.wait_for(reader.read(4096), left)
            if not data:
                break
            for frame in frames.feed(data):
                try:
                    record = decode_frame(frame)
                except ProtocolError:
                    continue
                info["decoder_id"] = info["decoder_id"] or record.fields.get("decoder_id")
                if record.tor == TOR.VERSION:
                    info["description"] = str(record.fields.get("description", ""))
                    info["version"] = str(record.fields.get("version", ""))
                    return info
    except (OSError, TimeoutError):
        pass
    finally:
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()
    return info


async def find_decoders(port: int = DEFAULT_PORT, log=lambda text: None) -> list[dict]:
    """Every P3 device on the wired network, identified (see `identify`)."""
    hosts = await discover(None, port, full_scan=True, log=log)
    return [info for info in await asyncio.gather(*(identify(h, port) for h in hosts)) if info]


def main_discover(iface: str | None, port: int) -> int:
    found = asyncio.run(discover(iface, port))
    if not found:
        print("No decoder found. Read the IP shown on the decoder screen (menu: network / Active IP address)")
        print("and run:  python -m p3decoder listen <IP>")
        return 1
    for host in found:
        print(f"Decoder found: {host}:{port}")
    return 0
