from __future__ import annotations

import math
import re
import time
from threading import Event
from typing import Final

import serial


class SquidCommunicationError(RuntimeError):
    """Raised when the SQUID serial line fails or returns invalid data."""


class SquidReadCancelled(SquidCommunicationError):
    """Acquisition stopped before a complete sample."""


def _check_stop(stop: Event | None) -> None:
    if stop is not None and stop.is_set():
        raise SquidReadCancelled("Acquisition stopped.")


def _delay(seconds: float, stop: Event | None) -> None:
    if stop is None:
        if seconds:
            time.sleep(seconds)
    elif stop.wait(seconds):
        raise SquidReadCancelled("Acquisition stopped.")


class SimulatedSquidClient:
    """Generate an in-memory decay signal for VRM practice."""

    is_connected = True
    _baseline = (0.40, -0.25, 1.10)

    def __init__(self) -> None:
        self._started_at: float | None = None

    def take_baseline(self) -> tuple[float, float, float]:
        self._started_at = None
        return self._baseline

    def read_xyz_volts(self) -> tuple[float, float, float]:
        now = time.monotonic()
        if self._started_at is None:
            self._started_at = now
        decay = math.exp(-(now - self._started_at) / 12.0)
        x, y, z = self._baseline
        return x + 0.12 * decay, y - 0.09 * decay, z + 0.04 * decay


FLOAT_RE: Final[re.Pattern[str]] = re.compile(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?")


class SquidSerialClient:
    def __init__(self, *, read_delay_s: float = 1.0) -> None:
        self._serial: serial.Serial | None = None
        self.read_delay_s = read_delay_s

    @property
    def is_connected(self) -> bool:
        return self._serial is not None and self._serial.is_open

    def connect(
        self,
        port: str,
        baudrate: int = 1200,
        bytesize: int = serial.EIGHTBITS,
        parity: str = serial.PARITY_NONE,
        stopbits: float = serial.STOPBITS_ONE,
        timeout: float = 1.0,
    ) -> None:
        if self._serial is not None:
            self.disconnect()

        self._serial = serial.Serial(
            port=port,
            baudrate=baudrate,
            bytesize=bytesize,
            parity=parity,
            stopbits=stopbits,
            timeout=min(timeout, 0.1),
            write_timeout=timeout,
        )
        self._serial.reset_input_buffer()
        self._serial.reset_output_buffer()

    def disconnect(self) -> None:
        if self._serial is not None:
            self._serial.close()
            if self._serial.is_open:
                raise SquidCommunicationError("The SQUID serial port is still open.")
            self._serial = None

    def _require_port(self) -> serial.Serial:
        if self._serial is None or not self._serial.is_open:
            raise SquidCommunicationError("SQUID serial port is not connected.")
        return self._serial

    def _send_command(self, command: str, stop: Event | None = None) -> None:
        _check_stop(stop)
        ser = self._require_port()
        ser.rts = True
        ser.reset_output_buffer()
        payload = f"\r{command}\r".encode("ascii")
        if ser.write(payload) != len(payload):
            raise SquidCommunicationError(f"Short SQUID write for {command!r}.")
        if stop is None:
            ser.flush()
        else:
            deadline = time.monotonic() + 1.0
            while ser.out_waiting:
                _delay(0.01, stop)
                if time.monotonic() >= deadline:
                    raise SquidCommunicationError("Timed out sending the SQUID command.")

    def _read_response(self, timeout_s: float = 1.0, *, stop: Event | None = None) -> str:
        ser = self._require_port()
        deadline = time.monotonic() + timeout_s
        chunks = bytearray()

        while time.monotonic() < deadline:
            _check_stop(stop)
            byte = ser.read(1)
            if not byte:
                continue
            if byte == b"\r":
                if not chunks:
                    break
                try:
                    return chunks.decode("ascii").strip()
                except UnicodeDecodeError as exc:
                    raise SquidCommunicationError("SQUID response is not ASCII.") from exc
            chunks.extend(byte)
        raise SquidCommunicationError("Timed out waiting for a complete SQUID response.")

    def _query_float(self, command: str, stop: Event | None = None) -> float:
        _check_stop(stop)
        self._require_port().reset_input_buffer()
        self._send_command(command, stop)
        response = self._read_response(stop=stop)
        match = FLOAT_RE.match(response)
        if not match:
            raise SquidCommunicationError(
                f"No numeric value in SQUID response for {command!r}: {response!r}"
            )
        value = float(match.group(0))
        if not math.isfinite(value):
            raise SquidCommunicationError(f"Non-finite SQUID response for {command!r}: {response!r}")
        return value

    def _latch_all_axes(self, stop: Event | None = None) -> None:
        self._send_command("ALC", stop)
        _delay(0.10, stop)
        self._send_command("ALD", stop)
        _delay(0.12, stop)

    def read_axis_volts(self, axis: str, *, stop: Event | None = None) -> float:
        axis = axis.upper()
        count = self._query_float(f"{axis}SC", stop)
        data = self._query_float(f"{axis}SD", stop)
        return -(data + count)

    def read_xyz_volts(self, *, stop: Event | None = None) -> tuple[float, float, float]:
        self._require_port()
        delay = float(self.read_delay_s)
        if not math.isfinite(delay) or delay < 0:
            raise SquidCommunicationError("SQUID ReadDelay must be finite and nonnegative.")
        _delay(delay, stop)
        self._latch_all_axes(stop)
        x = self.read_axis_volts("X", stop=stop)
        y = self.read_axis_volts("Y", stop=stop)
        z = self.read_axis_volts("Z", stop=stop)
        return x, y, z

    def read_xyz_cancellable(self, stop: Event) -> tuple[float, float, float]:
        return self.read_xyz_volts(stop=stop)
