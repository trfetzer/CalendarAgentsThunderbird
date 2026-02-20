#!/usr/bin/env python3
"""Native messaging host that bridges CalendarAgents drafts into Thunderbird."""

from __future__ import annotations

import json
import os
import socket
import struct
import sys
import threading
import time
from pathlib import Path


def _read_exact(stream, n: int) -> bytes | None:
    data = b""
    while len(data) < n:
        chunk = stream.read(n - len(data))
        if not chunk:
            return None
        data += chunk
    return data


def _read_native_message() -> dict | None:
    raw_len = _read_exact(sys.stdin.buffer, 4)
    if raw_len is None:
        return None
    msg_len = struct.unpack("<I", raw_len)[0]
    raw_msg = _read_exact(sys.stdin.buffer, msg_len)
    if raw_msg is None:
        return None
    try:
        return json.loads(raw_msg.decode("utf-8"))
    except json.JSONDecodeError:
        return None


def _send_native_message(payload: dict) -> None:
    raw = json.dumps(payload).encode("utf-8")
    sys.stdout.buffer.write(struct.pack("<I", len(raw)))
    sys.stdout.buffer.write(raw)
    sys.stdout.buffer.flush()


def _recv_all(conn: socket.socket, n: int) -> bytes | None:
    data = b""
    while len(data) < n:
        chunk = conn.recv(n - len(data))
        if not chunk:
            return None
        data += chunk
    return data


def _read_socket_message(conn: socket.socket) -> dict | None:
    raw_len = _recv_all(conn, 4)
    if raw_len is None:
        return None
    msg_len = struct.unpack("<I", raw_len)[0]
    raw_msg = _recv_all(conn, msg_len)
    if raw_msg is None:
        return None
    try:
        return json.loads(raw_msg.decode("utf-8"))
    except json.JSONDecodeError:
        return None


def _log(message: str) -> None:
    sys.stderr.write(f"[calendaragents-native] {message}\n")
    sys.stderr.flush()


def main() -> int:
    socket_path = Path(os.environ.get("CALENDARAGENTS_NATIVE_SOCKET", "/tmp/calendaragents_thunderbird.sock"))
    stop_event = threading.Event()

    def stdin_watcher() -> None:
        while not stop_event.is_set():
            msg = _read_native_message()
            if msg is None:
                stop_event.set()
                break

    watcher = threading.Thread(target=stdin_watcher, daemon=True)
    watcher.start()

    if socket_path.parent and not socket_path.parent.exists():
        socket_path.parent.mkdir(parents=True, exist_ok=True)

    if socket_path.exists():
        try:
            socket_path.unlink()
        except OSError as exc:
            _log(f"Failed to remove stale socket: {exc}")

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(socket_path))
        server.listen(5)
        server.settimeout(0.5)
        _log(f"Listening on {socket_path}")

        while not stop_event.is_set():
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except OSError as exc:
                _log(f"Accept failed: {exc}")
                time.sleep(0.5)
                continue

            with conn:
                payload = _read_socket_message(conn)
                if payload is None:
                    _log("Received empty payload")
                    continue
                _send_native_message(payload)

    try:
        if socket_path.exists():
            socket_path.unlink()
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
