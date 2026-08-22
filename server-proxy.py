#!/usr/bin/env python3
"""Minecraft wake gatekeeper using a temporary IP alias.

Architecture intentionally remains the user's original design:

  asleep:
      Pi temporarily owns SERVER_IP and listens for Minecraft handshakes.
      Status pings are answered locally; login attempts wake the PC.

  waking:
      IMPORTANT: the Pi keeps SERVER_IP until the PC's real MAC is seen.
      This prevents the large handoff gap caused by releasing the alias
      immediately after sending Wake-on-LAN.

  awake:
      Pi removes the alias and the PC receives normal Minecraft traffic
      directly. No gameplay traffic is proxied through the Pi.

The script is deliberately conservative around IP ownership:
  - never claims SERVER_IP if another MAC answers ARP;
  - requires repeated confirmation that the expected server MAC is awake;
  - never removes an IP that it cannot confirm belongs to the alias;
  - cleans the alias on shutdown;
  - refuses to keep running if the configured IP appears to belong to a
    different machine.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Optional

import wakeonlan


STOP_REQUESTED = False


def log(event: str, **fields):
    payload = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "event": event,
        **fields,
    }
    print(json.dumps(payload, sort_keys=True), flush=True)


def stop_signal(signum, _frame):
    global STOP_REQUESTED
    STOP_REQUESTED = True
    log("stop_requested", signal=signum)


signal.signal(signal.SIGTERM, stop_signal)
signal.signal(signal.SIGINT, stop_signal)


def env_str(key: str, default: Optional[str] = None, required: bool = False) -> str:
    value = os.environ.get(key, default)
    if required and not value:
        log("missing_required_environment", key=key)
        raise SystemExit(1)
    return value or ""


def env_int(key: str, default: int, minimum: Optional[int] = None) -> int:
    raw = os.environ.get(key)
    if raw in (None, ""):
        value = default
    else:
        try:
            value = int(raw)
        except ValueError:
            log("invalid_integer_environment", key=key, value=raw, default=default)
            value = default
    if minimum is not None and value < minimum:
        log(
            "integer_below_minimum",
            key=key,
            value=value,
            minimum=minimum,
            default=default,
        )
        value = default
    return value


def env_float(key: str, default: float, minimum: Optional[float] = None) -> float:
    raw = os.environ.get(key)
    if raw in (None, ""):
        value = default
    else:
        try:
            value = float(raw)
        except ValueError:
            log("invalid_float_environment", key=key, value=raw, default=default)
            value = default
    if minimum is not None and value < minimum:
        log(
            "float_below_minimum",
            key=key,
            value=value,
            minimum=minimum,
            default=default,
        )
        value = default
    return value


def env_bool(key: str, default: bool) -> bool:
    raw = os.environ.get(key)
    if raw in (None, ""):
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


SERVER_IP = env_str("SERVER_IP", required=True)
SERVER_PORT = env_int("SERVER_PORT", 25565, minimum=1)
SERVER_DOMAIN = env_str("SERVER_DOMAIN", "")
SERVER_MAC_ADDRESS = env_str("SERVER_MAC_ADDRESS", required=True)
NETWORK_INTERFACE = env_str("NETWORK_INTERFACE", "")
SERVER_CIDR = env_str("SERVER_CIDR", "")
ALLOWED_HOSTS_RAW = env_str("ALLOWED_HOSTS", "")
ALLOW_SUBDOMAINS = env_bool("ALLOW_SUBDOMAINS", False)

CUSTOM_KICK_MESSAGE = env_str(
    "CUSTOM_KICK_MESSAGE",
    "§eThe server is waking up... §aPlease try again in 2 minutes!",
)
STATUS_SLEEPING_MESSAGE = env_str(
    "STATUS_SLEEPING_MESSAGE",
    "§eSleeping §7- join once to wake the server",
)

LISTEN_TIMEOUT = env_int("LISTEN_TIMEOUT", 60, minimum=1)
SOCKET_READ_TIMEOUT = env_float("SOCKET_READ_TIMEOUT", 1.0, minimum=0.1)

ARP_PROBES = env_int("ARP_PROBES", 2, minimum=1)
ARP_TIMEOUT_SECONDS = env_int("ARP_TIMEOUT_SECONDS", 2, minimum=1)
AWAKE_CONFIRMATIONS = env_int("AWAKE_CONFIRMATIONS", 2, minimum=1)
AWAKE_CHECK_INTERVAL = env_float("AWAKE_CHECK_INTERVAL", 2.0, minimum=0.1)
COOLDOWN_PERIOD = env_int("COOLDOWN_PERIOD", 10, minimum=1)
BOOT_TIMEOUT_SECONDS = env_int("BOOT_TIMEOUT_SECONDS", 300, minimum=10)

WAKE_PACKET_COUNT = env_int("WAKE_PACKET_COUNT", 3, minimum=1)
WAKE_PACKET_INTERVAL = env_float("WAKE_PACKET_INTERVAL", 1.0, minimum=0.1)
WAKE_COOLDOWN_SECONDS = env_int("WAKE_COOLDOWN_SECONDS", 20, minimum=1)

PORT_READY_TIMEOUT = env_float("PORT_READY_TIMEOUT", 2.0, minimum=0.1)
PORT_READY_RETRIES = env_int("PORT_READY_RETRIES", 5, minimum=1)
MINECRAFT_READY_WAIT_SECONDS = env_int("MINECRAFT_READY_WAIT_SECONDS", 120, minimum=1)

ALIAS_METRIC = env_int("ALIAS_METRIC", 200, minimum=1)


@dataclass(frozen=True)
class ArpProbe:
    answered: bool
    macs: tuple[str, ...]
    output: str


@dataclass(frozen=True)
class Handshake:
    protocol_version: int
    host: str
    port: int
    next_state: int


def run_cmd(args: list[str], check: bool = False) -> subprocess.CompletedProcess:
    result = subprocess.run(args, capture_output=True, text=True)
    if check and result.returncode != 0:
        log(
            "command_failed",
            command=" ".join(args),
            returncode=result.returncode,
            stdout=result.stdout.strip(),
            stderr=result.stderr.strip(),
        )
        raise subprocess.CalledProcessError(
            result.returncode, args, output=result.stdout, stderr=result.stderr
        )
    return result


def require_command(name: str):
    if shutil.which(name) is None:
        log("missing_command", command=name)
        raise SystemExit(1)


def normalize_mac(mac: str) -> str:
    compact = re.sub(r"[^0-9a-fA-F]", "", mac)
    if len(compact) != 12:
        return mac.strip().lower()
    return ":".join(compact[i : i + 2] for i in range(0, 12, 2)).lower()


EXPECTED_MAC = normalize_mac(SERVER_MAC_ADDRESS)


def derive_interface() -> str:
    if NETWORK_INTERFACE:
        return NETWORK_INTERFACE

    result = run_cmd(["ip", "route", "get", SERVER_IP])
    if result.returncode != 0:
        log("interface_detection_failed", stderr=result.stderr.strip())
        raise SystemExit(1)

    match = re.search(r"\bdev\s+(\S+)", result.stdout)
    if not match:
        log("interface_detection_failed", output=result.stdout.strip())
        raise SystemExit(1)

    return match.group(1)


def derive_cidr(interface: str) -> str:
    if SERVER_CIDR:
        return SERVER_CIDR

    result = run_cmd(["ip", "-o", "-4", "addr", "show", "dev", interface])
    if result.returncode != 0:
        log("cidr_detection_failed", interface=interface, stderr=result.stderr.strip())
        raise SystemExit(1)

    for match in re.finditer(r"\binet\s+(\d+\.\d+\.\d+\.\d+/\d+)", result.stdout):
        cidr = match.group(1)
        prefix = int(cidr.rsplit("/", 1)[1])
        if prefix >= 16:
            return f"{SERVER_IP}/{prefix}"

    log("cidr_detection_failed", interface=interface, output=result.stdout.strip())
    raise SystemExit(1)


INTERFACE = derive_interface()
ALIAS_CIDR = derive_cidr(INTERFACE)


def allowed_hosts() -> set[str]:
    values = []
    if SERVER_DOMAIN:
        values.append(SERVER_DOMAIN)
    if ALLOWED_HOSTS_RAW:
        values.extend(ALLOWED_HOSTS_RAW.split(","))
    values.append(SERVER_IP)
    return {normalize_host(value) for value in values if value.strip()}


def normalize_host(host: str) -> str:
    host = host.split("\x00", 1)[0].strip().rstrip(".").lower()
    return host


ALLOWED_HOST_SET = allowed_hosts()


def preflight():
    if os.geteuid() != 0:
        log("must_run_as_root")
        raise SystemExit(1)

    for command in ("ip", "arping"):
        require_command(command)

    if not ALLOWED_HOST_SET:
        log("no_allowed_hosts_configured")
        raise SystemExit(1)

    # Never allow a malformed MAC to be treated as a valid server identity.
    if not re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", EXPECTED_MAC):
        log("invalid_server_mac", mac=SERVER_MAC_ADDRESS)
        raise SystemExit(1)

    if not os.path.exists(f"/sys/class/net/{INTERFACE}"):
        log("network_interface_missing", interface=INTERFACE)
        raise SystemExit(1)

    log(
        "preflight_ok",
        server_ip=SERVER_IP,
        server_port=SERVER_PORT,
        server_mac=EXPECTED_MAC,
        interface=INTERFACE,
        alias_cidr=ALIAS_CIDR,
        allowed_hosts=sorted(ALLOWED_HOST_SET),
    )


def alias_present() -> bool:
    result = run_cmd(["ip", "-o", "-4", "addr", "show", "dev", INTERFACE])
    return bool(re.search(rf"\binet\s+{re.escape(ALIAS_CIDR)}\b", result.stdout))


def add_alias():
    if alias_present():
        return True

    result = run_cmd(
        ["ip", "addr", "add", ALIAS_CIDR, "dev", INTERFACE, "metric", str(ALIAS_METRIC)]
    )
    if result.returncode != 0:
        log(
            "alias_add_failed",
            returncode=result.returncode,
            stderr=result.stderr.strip(),
        )
        return False

    # Announce the temporary owner to the LAN.
    announce = run_cmd(["arping", "-U", "-c", "3", "-I", INTERFACE, SERVER_IP])
    if announce.returncode != 0:
        log(
            "alias_added_arp_announce_warning",
            returncode=announce.returncode,
            stderr=announce.stderr.strip(),
        )
    else:
        log("alias_added", cidr=ALIAS_CIDR, interface=INTERFACE)

    return True


def remove_alias() -> bool:
    if not alias_present():
        return True

    result = run_cmd(["ip", "addr", "del", ALIAS_CIDR, "dev", INTERFACE])
    if result.returncode == 0:
        log("alias_removed", cidr=ALIAS_CIDR, interface=INTERFACE)
        return True

    log(
        "alias_remove_failed",
        returncode=result.returncode,
        stderr=result.stderr.strip(),
    )
    return False


def arp_probe() -> ArpProbe:
    result = run_cmd(
        [
            "arping",
            "-c",
            str(ARP_PROBES),
            "-w",
            str(max(ARP_TIMEOUT_SECONDS, ARP_PROBES)),
            "-I",
            INTERFACE,
            SERVER_IP,
        ]
    )
    output = f"{result.stdout}\n{result.stderr}"

    # arping output is intentionally parsed loosely because distro versions vary.
    macs = set()
    for match in re.finditer(r"(?i)\b([0-9a-f]{2}(?::[0-9a-f]{2}){5})\b", output):
        macs.add(normalize_mac(match.group(1)))

    probe = ArpProbe(answered=bool(macs), macs=tuple(sorted(macs)), output=output)
    log("arp_probe", answered=probe.answered, macs=list(probe.macs))
    return probe


def server_is_awake() -> tuple[bool, bool]:
    """Returns (expected_server_seen, conflicting_mac_seen)."""
    probe = arp_probe()
    expected = EXPECTED_MAC in probe.macs
    conflicting = any(mac != EXPECTED_MAC for mac in probe.macs)
    return expected, conflicting


def confirm_server_awake(required: int | None = None) -> bool:
    required = required or AWAKE_CONFIRMATIONS
    consecutive = 0

    for _ in range(required * 2 - 1):
        if STOP_REQUESTED:
            return False

        expected, conflicting = server_is_awake()

        if conflicting:
            log("arp_conflict_detected", expected_mac=EXPECTED_MAC)
            consecutive = 0
        elif expected:
            consecutive += 1
            log("server_awake_confirmation", consecutive=consecutive, required=required)
            if consecutive >= required:
                return True
        else:
            consecutive = 0

        time.sleep(AWAKE_CHECK_INTERVAL)

    return False


def wait_for_server_ip_handoff(timeout_seconds: int) -> bool:
    """Wait until the real server MAC is repeatedly visible, then release alias."""
    deadline = time.monotonic() + timeout_seconds

    while not STOP_REQUESTED and time.monotonic() < deadline:
        if confirm_server_awake():
            log("server_nic_awake_handoff_ready")
            return remove_alias()
        time.sleep(AWAKE_CHECK_INTERVAL)

    log("server_wake_timeout", timeout_seconds=timeout_seconds)
    return False


def minecraft_port_ready() -> bool:
    try:
        with socket.create_connection(
            (SERVER_IP, SERVER_PORT), timeout=PORT_READY_TIMEOUT
        ):
            return True
    except OSError:
        return False


def wait_for_minecraft_ready(timeout_seconds: int) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while not STOP_REQUESTED and time.monotonic() < deadline:
        if minecraft_port_ready():
            log("minecraft_ready")
            return True
        time.sleep(AWAKE_CHECK_INTERVAL)

    log("minecraft_not_ready_within_timeout", timeout_seconds=timeout_seconds)
    return False


def send_wol():
    for packet in range(1, WAKE_PACKET_COUNT + 1):
        wakeonlan.send_magic_packet(SERVER_MAC_ADDRESS)
        log("wake_on_lan_sent", packet=packet, total=WAKE_PACKET_COUNT)
        if packet < WAKE_PACKET_COUNT:
            time.sleep(WAKE_PACKET_INTERVAL)


def read_exact(stream: io.BufferedReader, count: int) -> bytes:
    data = stream.read(count)
    if data is None or len(data) != count:
        raise IOError("unexpected end of stream")
    return data


def read_varint(stream: io.BufferedReader) -> int:
    value = 0
    for index in range(5):
        byte = read_exact(stream, 1)[0]
        value |= (byte & 0x7F) << (7 * index)
        if byte & 0x80 == 0:
            return value
    raise ValueError("VarInt exceeds five bytes")


def encode_varint(value: int) -> bytes:
    if value < 0:
        raise ValueError("negative VarInt")
    result = bytearray()
    while True:
        current = value & 0x7F
        value >>= 7
        if value:
            result.append(current | 0x80)
        else:
            result.append(current)
            return bytes(result)


def read_string(stream: io.BufferedReader, max_chars: int = 255) -> str:
    length = read_varint(stream)
    if length > max_chars * 4:
        raise ValueError("Minecraft string is too large")
    return read_exact(stream, length).decode("utf-8", errors="replace")


def read_packet(stream: io.BufferedReader) -> tuple[int, bytes]:
    length = read_varint(stream)
    if length <= 0 or length > 2 * 1024 * 1024:
        raise ValueError("invalid packet length")
    packet = io.BytesIO(read_exact(stream, length))
    packet_id = read_varint(packet)
    return packet_id, packet.read()


def parse_handshake(packet_id: int, body: bytes) -> Handshake:
    if packet_id != 0:
        raise ValueError("first packet was not a handshake")

    stream = io.BytesIO(body)
    protocol = read_varint(stream)
    host = read_string(stream)
    port = int.from_bytes(read_exact(stream, 2), "big")
    next_state = read_varint(stream)
    return Handshake(protocol, host, port, next_state)


def host_allowed(host: str) -> bool:
    normalized = normalize_host(host)
    if normalized in ALLOWED_HOST_SET:
        return True
    if ALLOW_SUBDOMAINS:
        return any(normalized.endswith("." + allowed) for allowed in ALLOWED_HOST_SET)
    return False


def send_packet(conn: socket.socket, packet_id: int, payload: bytes = b""):
    body = encode_varint(packet_id) + payload
    conn.sendall(encode_varint(len(body)) + body)


def send_disconnect(conn: socket.socket):
    reason = json.dumps({"text": CUSTOM_KICK_MESSAGE}, ensure_ascii=False).encode(
        "utf-8"
    )
    send_packet(conn, 0x00, encode_varint(len(reason)) + reason)


def send_status(conn: socket.socket, protocol: int):
    status = {
        "version": {"name": "Sleeping", "protocol": protocol},
        "players": {"max": 20, "online": 0},
        "description": {"text": STATUS_SLEEPING_MESSAGE},
    }
    payload = json.dumps(status, ensure_ascii=False).encode("utf-8")
    send_packet(conn, 0x00, encode_varint(len(payload)) + payload)


def handle_connection(conn: socket.socket, peer: tuple[str, int]) -> bool:
    conn.settimeout(SOCKET_READ_TIMEOUT)
    with conn:
        stream = conn.makefile("rb")
        packet_id, body = read_packet(stream)
        handshake = parse_handshake(packet_id, body)

        log(
            "minecraft_handshake",
            peer=f"{peer[0]}:{peer[1]}",
            host=normalize_host(handshake.host),
            port=handshake.port,
            state=handshake.next_state,
        )

        if not host_allowed(handshake.host):
            return False

        if handshake.next_state == 1:
            request_id, _ = read_packet(stream)
            if request_id != 0:
                raise ValueError("invalid status request")
            send_status(conn, handshake.protocol_version)
            try:
                ping_id, ping_payload = read_packet(stream)
                if ping_id == 1:
                    send_packet(conn, 1, ping_payload)
            except (socket.timeout, TimeoutError, IOError, ValueError):
                pass
            return False

        if handshake.next_state == 2:
            send_disconnect(conn)
            return True

        return False


def listen_until_wake_or_server(timeout_seconds: int) -> str:
    """Returns wake, server-awake, timeout, or stop."""
    deadline = time.monotonic() + timeout_seconds

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        listener.bind((SERVER_IP, SERVER_PORT))
        listener.listen(16)
        listener.settimeout(1.0)

        log("sleep_listener_started", ip=SERVER_IP, port=SERVER_PORT)

        while not STOP_REQUESTED and time.monotonic() < deadline:
            try:
                conn, peer = listener.accept()
            except socket.timeout:
                # Detect a manual/server boot even if nobody clicks Join.
                expected, conflicting = server_is_awake()
                if conflicting:
                    log("server_ip_conflict_while_sleeping")
                elif expected:
                    return "server-awake"
                continue

            try:
                if handle_connection(conn, peer):
                    return "wake"
            except (OSError, IOError, ValueError) as exc:
                log("connection_rejected", peer=f"{peer[0]}:{peer[1]}", error=str(exc))

    return "stop" if STOP_REQUESTED else "timeout"


def main():
    preflight()

    # Never start by assuming the Pi should own the IP. First establish whether
