#!/usr/bin/env python3
"""Safe Minecraft idle shutdown controller.

Runs as a short-lived systemd service, normally from a systemd timer.
Fails safe: a Docker/RCON/parse error never counts as zero players.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None


PLAYER_COUNT_PATTERNS = [
    re.compile(
        r"There are\s+(\d+)\s+of\s+a\s+max(?:imum)?\s+of\s+(\d+)\s+players?", re.I
    ),
    re.compile(r"There are\s+(\d+)\s+players?\s+online", re.I),
]


def log(message: str):
    print(message, flush=True)


def get_env(key: str, default: str | None = None, required: bool = False) -> str:
    value = os.environ.get(key, default)
    if required and not value:
        log(f"ERROR missing required environment variable: {key}")
        raise SystemExit(1)
    return value or ""


def command_timeout() -> int:
    try:
        value = int(os.environ.get("RCON_TIMEOUT_SECONDS", "15"))
        return max(1, value)
    except ValueError:
        return 15


DOCKER = CONTAINER = RCON_PASSWORD = ""
TIMESTAMP = Path("/run/mc-server-regulator-timestamp")
IDLE_TIMEOUT = 1800
SAVE_SETTLE = 5
POWEROFF_COMMAND = "systemctl poweroff"
RCON_SOCKET_TIMEOUT = 15
LOCK_PATH = Path("/run/mc-server-regulator.lock")


def load_config(env_path: str | None = None):
    global DOCKER, CONTAINER, RCON_PASSWORD, TIMESTAMP
    global IDLE_TIMEOUT, SAVE_SETTLE, POWEROFF_COMMAND, RCON_SOCKET_TIMEOUT, LOCK_PATH

    if env_path:
        if load_dotenv is None:
            log("python-dotenv is not installed")
            raise SystemExit(1)
        load_dotenv(env_path, override=False)

    DOCKER = get_env("SERVER_DOCKER_DIR", "/snap/bin/docker")
    CONTAINER = get_env("SERVER_DOCKER_CONTAINER", required=True)
    RCON_PASSWORD = get_env("SERVER_MC_RCON_PASSWORD", "")
    TIMESTAMP = Path(
        get_env("TIMESTAMP_FILE_PATH", "/run/mc-server-regulator-timestamp")
    )
    LOCK_PATH = Path(get_env("LOCK_FILE_PATH", "/run/mc-server-regulator.lock"))

    try:
        IDLE_TIMEOUT = max(60, int(get_env("IDLE_TIMEOUT_SECONDS", "1800")))
    except ValueError:
        IDLE_TIMEOUT = 1800

    try:
        SAVE_SETTLE = max(0, int(get_env("SAVE_SETTLE_SECONDS", "5")))
    except ValueError:
        SAVE_SETTLE = 5

    POWEROFF_COMMAND = get_env("POWEROFF_COMMAND", "systemctl poweroff")

    try:
        RCON_SOCKET_TIMEOUT = max(1, int(get_env("RCON_TIMEOUT_SECONDS", "15")))
    except ValueError:
        RCON_SOCKET_TIMEOUT = 15


class SingleInstance:
    def __init__(self, path: Path):
        self.path = path
        self.file = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("w")
        try:
            fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(0)
        return self

    def __exit__(self, *_args):
        if self.file:
            fcntl.flock(self.file, fcntl.LOCK_UN)
            self.file.close()


def rcon(command: str) -> subprocess.CompletedProcess:
    args = [DOCKER, "exec", CONTAINER, "rcon-cli"]
    if RCON_PASSWORD:
        args += ["--password", RCON_PASSWORD]
    args.append(command)

    # Deliberately do not log args: RCON_PASSWORD may be on the command line.
    return subprocess.run(
        args, capture_output=True, text=True, timeout=RCON_SOCKET_TIMEOUT
    )


def get_player_count() -> int | None:
    try:
        result = rcon("list")
    except subprocess.TimeoutExpired:
        log("RCON list timed out; idle timer reset")
        return None
    except OSError as exc:
        log(f"RCON execution failed: {exc}; idle timer reset")
        return None

    if result.returncode != 0:
        log(f"RCON list failed: {result.stderr.strip()}; idle timer reset")
        return None

    output = result.stdout.strip()
    if not output:
        log("RCON list returned empty output; idle timer reset")
        return None

    for pattern in PLAYER_COUNT_PATTERNS:
        match = pattern.search(output)
        if match:
            return int(match.group(1))

    log(f"Could not parse player count from RCON output: {output!r}; idle timer reset")
    return None


def clear_idle_timer():
    try:
        TIMESTAMP.unlink()
    except FileNotFoundError:
        pass


def read_idle_start() -> int | None:
    try:
        return int(TIMESTAMP.read_text(encoding="utf-8").strip())
    except (FileNotFoundError, ValueError, OSError):
        return None


def write_idle_start(timestamp: int):
    TIMESTAMP.parent.mkdir(parents=True, exist_ok=True)
    temporary = TIMESTAMP.with_suffix(TIMESTAMP.suffix + ".tmp")
    temporary.write_text(str(timestamp), encoding="utf-8")
    temporary.replace(TIMESTAMP)


def final_player_check() -> int | None:
    """Require a fresh successful player query immediately before shutdown."""
    count = get_player_count()
    if count is None:
        return None
    return count


def graceful_shutdown() -> bool:
    log("idle timeout reached; final player check")
    count = final_player_check()
    if count is None or count > 0:
        log("shutdown cancelled by final check")
        return False

    try:
        result = rcon("save-all")
        if result.returncode != 0:
            log(f"save-all failed: {result.stderr.strip()}; shutdown cancelled")
            return False
    except subprocess.TimeoutExpired:
        log("save-all timed out; shutdown cancelled")
        return False
    except OSError as exc:
        log(f"save-all failed: {exc}; shutdown cancelled")
        return False

    if SAVE_SETTLE:
        time.sleep(SAVE_SETTLE)

    # Stop Minecraft cleanly before powering off the OS.
    try:
        result = rcon("stop")
        if result.returncode != 0:
            log(f"Minecraft stop failed: {result.stderr.strip()}; shutdown cancelled")
            return False
    except subprocess.TimeoutExpired:
        log("Minecraft stop timed out; shutdown cancelled")
        return False
    except OSError as exc:
        log(f"Minecraft stop failed: {exc}; shutdown cancelled")
        return False

    log("Minecraft stop requested; powering off host")
    subprocess.run(shlex.split(POWEROFF_COMMAND), check=False)
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env", help="Optional .env file for manual execution")
    args = parser.parse_args()
    load_config(args.env)

    with SingleInstance(LOCK_PATH):
        count = get_player_count()

        # A failure means we cannot prove the server is empty. Never shut down.
        if count is None:
            clear_idle_timer()
            return

        if count > 0:
            clear_idle_timer()
            log(f"{count} player(s) online; idle timer cleared")
            return

        now = int(time.time())
        idle_start = read_idle_start()

        if idle_start is None:
            write_idle_start(now)
            log("server empty; idle timer started")
            return

        idle_seconds = max(0, now - idle_start)
        log(f"server empty for {idle_seconds} seconds")

        if idle_seconds >= IDLE_TIMEOUT:
            if graceful_shutdown():
                return

            # Keep the existing timestamp only if the server is still confirmed
            # empty; otherwise the next successful query will clear it.
            write_idle_start(now)


if __name__ == "__main__":
    main()
