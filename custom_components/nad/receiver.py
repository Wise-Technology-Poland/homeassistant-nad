"""Python 3.13-compatible NAD receiver transports.

The original ``nad_receiver`` library relied on ``telnetlib``, which was
removed in Python 3.13. This module vendors a minimal, dependency-free
replacement for the transport used by NAD receivers over Telnet (e.g. the
T785), so the integration keeps working on current Home Assistant versions.
"""
from __future__ import annotations

import socket


class NADTelnetTransport:
    """Speak the NAD telnet protocol: send ``<LF><cmd><CR>``, read until ``<CR>``."""

    def __init__(self, host: str, port: int, timeout: float = 2.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock: socket.socket | None = None

    def _connect(self) -> bool:
        if self._sock is not None:
            return True
        try:
            self._sock = socket.create_connection((self.host, self.port), timeout=5)
            self._sock.settimeout(self.timeout)
            # Some NAD firmwares push a greeting line on connect; drain it once.
            try:
                while self._sock.recv(4096):
                    pass
            except (OSError, socket.timeout):
                pass
            return True
        except OSError:
            self.close()
            return False

    def communicate(self, command: str) -> str:
        """Send a command and return the raw reply (may be empty on failure)."""
        if not self._connect():
            return ""
        try:
            self._sock.sendall(("\n" + command + "\r").encode())
            data = b""
            # NAD replies end with \r
            while b"\r" not in data:
                chunk = self._sock.recv(4096)
                if not chunk:
                    break
                data += chunk
            return data.decode("utf-8", errors="replace")
        except (OSError, socket.timeout, UnicodeDecodeError):
            self.close()
            return ""

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:
            pass
        self._sock = None


def _parse_response(response: str):
    """Return the value after ``Command=`` in a NAD reply."""
    if response and "=" in response:
        return response.split("=", 1)[1].strip()
    return None


class NADReceiverTelnet:
    """NAD receiver over Telnet (used by the T785)."""

    def __init__(self, host: str, port: int) -> None:
        self.transport = NADTelnetTransport(host, port)

    def main_model(self, operator: str = "?"):
        return _parse_response(self.transport.communicate("Main.Model" + operator))

    def main_version(self, operator: str = "?"):
        return _parse_response(self.transport.communicate("Main.Version" + operator))


class NADReceiver:
    """NAD receiver over RS-232 (not used by this T785 setup)."""

    def __init__(self, serial_port: str) -> None:
        self.transport = None

    def main_model(self, operator: str = "?") -> None:
        raise RuntimeError("Serial transport is not implemented in this fork")


class NADReceiverTCP:
    """NAD receiver over raw TCP (not used by this T785 setup)."""

    def __init__(self, host: str) -> None:
        self.transport = None

    def main_model(self, operator: str = "?") -> None:
        raise RuntimeError("TCP transport is not implemented in this fork")