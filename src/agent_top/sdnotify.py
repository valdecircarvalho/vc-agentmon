"""Minimal sd_notify(3): tells systemd the service is ready and alive."""

from __future__ import annotations

import os
import socket


def sd_notify(message: str) -> None:
    """No-op unless systemd set NOTIFY_SOCKET (Type=notify)."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):  # abstract socket
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(address)
            s.sendall(message.encode())
    except OSError:
        pass
