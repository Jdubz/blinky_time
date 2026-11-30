"""Thread-based serial transport for nRF52840 TinyUSB CDC devices.

Uses a blocking reader thread instead of asyncio's select/epoll-based reader.
This works around a platform issue where select() on Linux cdc-acm fds
doesn't report readable even when data is available (confirmed on Raspberry
Pi ARM + Python 3.13 + serial_asyncio_fast 0.16). Blocking serial.read()
works reliably; the thread dispatches lines to the asyncio event loop via
call_soon_threadsafe.
"""

import asyncio
import logging
import os
import termios
import threading
from collections.abc import Callable

import serial

from .base import Transport

log = logging.getLogger(__name__)

BAUD_RATE = 115200
INIT_DELAY_S = 2.0  # nRF52840 boot: SafeBootWatchdog + BLE + NN load takes 1-3s


class ConnectCancelledError(ConnectionError):
    """A connect() that a disconnect() overtook (a flash released the device meanwhile)."""


class SerialTransport(Transport):
    """Serial port transport with thread-based reader."""

    def __init__(self, port: str, baud: int = BAUD_RATE) -> None:
        super().__init__()
        self._port = port
        self._baud = baud
        self._serial: serial.Serial | None = None
        self._reader_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        # Bumped by every disconnect(), even of a port not yet open: a connect() in flight
        # (it awaits between opening the port for DTR and opening it for good) sees the bump
        # and stops before touching the port again, so a flash that released the device
        # never has the port reopened (and its DTR toggled) under its tool.
        self._connect_gen = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._line_callback: Callable[[str], None] | None = None
        self._connected = False
        self._ever_received = False

    def is_reader_alive(self) -> bool:
        """Check if the reader thread is alive (or not yet started)."""
        if self._reader_thread is None:
            return True  # No thread = not started yet
        return self._reader_thread.is_alive()

    async def connect(self) -> None:
        if self._connected:
            return
        gen = self._connect_gen

        # Clear HUPCL so closing doesn't drop DTR. TinyUSB needs DTR
        # asserted to transmit — without it, all output is silently dropped.
        try:
            raw = serial.Serial(self._port, self._baud, timeout=0.5)
            attrs = termios.tcgetattr(raw.fd)
            attrs[2] &= ~termios.HUPCL
            termios.tcsetattr(raw.fd, termios.TCSANOW, attrs)
            raw.dtr = True
            await asyncio.sleep(0.3)
            raw.close()  # DTR stays high (HUPCL cleared)
        except (OSError, serial.SerialException, termios.error) as e:
            log.debug("HUPCL/DTR setup failed on %s (non-fatal): %s", self._port, e)

        # Wait for device to finish booting
        await asyncio.sleep(INIT_DELAY_S)
        if self._connect_gen != gen:
            # A disconnect() (a flash releasing the device) overtook this connect: the port
            # is someone else's now. Stop before opening it (and toggling DTR) again.
            log.info("Serial connect to %s cancelled: the port was released meanwhile", self._port)
            raise ConnectCancelledError(f"connect to {self._port} cancelled: released meanwhile")

        # Open serial port for read/write
        self._serial = serial.Serial(self._port, self._baud, timeout=0.1)

        # Clear HUPCL on the persistent fd too
        try:
            attrs = termios.tcgetattr(self._serial.fd)
            attrs[2] &= ~termios.HUPCL
            termios.tcsetattr(self._serial.fd, termios.TCSANOW, attrs)
        except (OSError, termios.error) as e:
            log.debug("HUPCL clear failed on %s: %s", self._port, e)

        self._loop = asyncio.get_running_loop()
        self._connected = True
        self._stop_event.clear()

        # Start reader thread (blocking reads dispatched to asyncio loop)
        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            name=f"serial-reader-{self._port}",
            daemon=True,
        )
        self._reader_thread.start()

        # Drain boot messages, then stop stale streaming
        try:
            await self.write_line("stream off")
        except (OSError, serial.SerialException) as e:
            log.debug("Init 'stream off' failed on %s (non-fatal): %s", self._port, e)
        await asyncio.sleep(1.0)

        log.info("Serial connected: %s @ %d", self._port, self._baud)

    def _reader_loop(self) -> None:
        """Background thread: blocking read from serial, dispatch lines to asyncio."""
        buf = b""
        ser = self._serial
        if ser is None:
            return
        empty_reads = 0
        while not self._stop_event.is_set():
            try:
                waiting = ser.in_waiting
                if waiting is None:
                    break  # Port fd gone
                chunk = ser.read(waiting or 1)
                if not chunk:
                    if not waiting:
                        # Nothing was waiting and read(1) timed out: the device is quiet,
                        # which is normal (an unconfigured chip in safe mode prints nothing
                        # until asked; the old rule dropped and re-opened one every ~10 s).
                        # A quiet port is only a lost one if its device node has gone.
                        if not os.path.exists(self._port):
                            log.warning("Serial %s: device node gone, disconnecting", self._port)
                            break
                        empty_reads = 0
                        continue
                    # The driver reported bytes waiting but read() returned none: the dead-
                    # port symptom some USB drivers show during re-enumeration (ad53c802).
                    # Sustained, after the device has spoken, it means the port is gone.
                    empty_reads += 1
                    if empty_reads > 100 and self._ever_received:
                        log.warning(
                            "Serial %s: %d consecutive empty reads with bytes reported "
                            "waiting, treating as disconnect",
                            self._port,
                            empty_reads,
                        )
                        break
                    continue
                empty_reads = 0
                self._ever_received = True
                buf += chunk
                while b"\n" in buf:
                    line_bytes, buf = buf.split(b"\n", 1)
                    text = line_bytes.decode("utf-8", errors="replace").strip()
                    if text and self._loop:
                        self._loop.call_soon_threadsafe(self._dispatch_line, text)
            except (serial.SerialException, OSError, TypeError, ValueError) as e:
                # Serial port errors during USB disconnect manifest as various
                # exception types: SerialException (normal), OSError (fd gone),
                # TypeError (None fd), ValueError (closed port).
                if self._stop_event.is_set():
                    break
                log.warning("Serial read error on %s: %s", self._port, e)
                break

        # Reader loop exited — fire disconnect if still connected
        if self._connected and self._loop:
            self._connected = False
            self._loop.call_soon_threadsafe(self._fire_disconnect)

    async def disconnect(self) -> None:
        self._connect_gen += 1  # cancels a connect() in flight (see __init__)
        if not self._connected:
            return
        try:
            await self.write_line("stream off")
            await asyncio.sleep(0.1)
        except Exception:
            pass
        self._connected = False
        self._stop_event.set()
        if self._serial:
            self._serial.close()  # Unblocks blocking read() in the thread
        if self._reader_thread:
            self._reader_thread.join(timeout=2.0)
            if self._reader_thread.is_alive():
                log.warning("Reader thread did not exit for %s", self._port)
            self._reader_thread = None
        self._serial = None
        log.info("Serial disconnected: %s", self._port)

    async def write_line(self, line: str) -> None:
        if not self._serial or not self._serial.is_open:
            raise ConnectionError(f"Not connected to {self._port}")
        data = (line + "\n").encode("utf-8")
        await asyncio.get_running_loop().run_in_executor(None, self._serial.write, data)

    async def trigger_bootloader(self) -> None:
        """Enter UF2 bootloader via 1200-baud touch."""
        # Stop reader thread and close connection
        self._connected = False
        self._stop_event.set()
        if self._serial:
            self._serial.close()
        if self._reader_thread:
            self._reader_thread.join(timeout=2.0)
            self._reader_thread = None
        self._serial = None

        # 1200-baud touch (standard Arduino bootloader protocol)
        try:
            with serial.Serial(self._port, 1200, dsrdtr=False) as s:
                s.dtr = True
                await asyncio.sleep(0.05)
                s.dtr = False
        except Exception as e:
            log.debug("1200-baud touch: %s (expected if device reset fast)", e)

        log.info("1200-baud touch sent to %s", self._port)

    def on_line(self, callback: Callable[[str], None]) -> None:
        self._line_callback = callback

    def _dispatch_line(self, line: str) -> None:
        if self._line_callback:
            self._line_callback(line)

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def transport_type(self) -> str:
        return "serial"

    @property
    def address(self) -> str:
        return self._port
