"""Connection manager for the Kramer VP-727 presentation switcher.

Maintains a persistent TCP connection to the hardware, handles keep-alives,
retries with exponential backoff, parses incoming Protocol 2000 lines, and
notifies registered status subscribers of state updates.
"""

import logging
from typing import Awaitable, Callable, List, Optional
import anyio
import anyio.abc
from config import AppConfig

logger = logging.getLogger("kramer.connection")


class ScalerConnection:
    """Manages the lifecycle of a persistent TCP connection to the scaler."""

    def __init__(self, config: AppConfig) -> None:
        """Initialize the connection manager.

        Args:
            config: Loaded configuration settings.
        """
        self.config = config
        self.status: str = "disconnected"  # "disconnected", "connecting", "connected"
        self.firmware_generation: Optional[int] = None
        self.program_source: Optional[int] = None
        self.preview_source: Optional[int] = None
        self.program_input_type: Optional[int] = None
        self.preview_input_type: Optional[int] = None
        self.program_resolution: Optional[int] = None
        self.preview_resolution: Optional[int] = None
        self.program_aspect_ratio: Optional[int] = None
        self.preview_aspect_ratio: Optional[int] = None
        self.panel_locked: bool = True  # Default to True as per example status response

        # Picture adjustments
        self.program_contrast: Optional[int] = None
        self.preview_contrast: Optional[int] = None
        self.program_brightness: Optional[int] = None
        self.preview_brightness: Optional[int] = None
        self.program_saturation: Optional[int] = None
        self.preview_saturation: Optional[int] = None
        self.program_tint: Optional[int] = None
        self.preview_tint: Optional[int] = None
        self.program_sharpness: Optional[int] = None
        self.preview_sharpness: Optional[int] = None

        # Calibration positioning
        self.program_h_position: Optional[int] = None
        self.preview_h_position: Optional[int] = None
        self.program_v_position: Optional[int] = None
        self.preview_v_position: Optional[int] = None

        # Zoom adjustments
        self.program_zoom_ratio: Optional[int] = None
        self.preview_zoom_ratio: Optional[int] = None
        self.program_zoom_h_pan: Optional[int] = None
        self.preview_zoom_h_pan: Optional[int] = None
        self.program_zoom_v_pan: Optional[int] = None
        self.preview_zoom_v_pan: Optional[int] = None

        self._stream: Optional[anyio.abc.ByteStream] = None
        self._write_lock = anyio.Lock()
        self._subscribers: List[Callable[[], Awaitable[None]]] = []
        self._tg: Optional[anyio.abc.TaskGroup] = None
        self._reconnect_event = anyio.Event()

    def subscribe(self, callback: Callable[[], Awaitable[None]]) -> None:
        """Register a callback to be invoked when application state changes.

        Args:
            callback: Async callback function.
        """
        if callback not in self._subscribers:
            self._subscribers.append(callback)

    def unsubscribe(self, callback: Callable[[], Awaitable[None]]) -> None:
        """Unregister a state subscriber callback.

        Args:
            callback: The callback function to remove.
        """
        if callback in self._subscribers:
            self._subscribers.remove(callback)

    async def _notify_subscribers(self) -> None:
        """Invoke all registered subscribers concurrently."""
        for callback in list(self._subscribers):
            try:
                await callback()
            except Exception as e:
                logger.error("Error invoking state subscriber callback: %s", e)

    def _set_status(self, new_status: str) -> None:
        """Update connection status and notify subscribers if changed.

        Args:
            new_status: The new status string.
        """
        if self.status != new_status:
            logger.info("Connection status changed: %s -> %s", self.status, new_status)
            self.status = new_status
            # Schedule notification in the active task group if available
            if self._tg is not None:
                self._tg.start_soon(self._notify_subscribers)

    async def run_loop(self) -> None:
        """Persistent worker loop managing TCP connection life-cycle and retries."""
        backoff = 1.0
        max_backoff = 60.0

        while True:
            self._reconnect_event = anyio.Event()
            self._set_status("connecting")
            try:
                logger.info(
                    "Connecting to Kramer VP-727 at %s:%d...",
                    self.config.hardware.scaler_ip,
                    self.config.hardware.scaler_port,
                )
                with anyio.fail_after(self.config.hardware.connection_timeout_seconds):
                    stream = await anyio.connect_tcp(
                        self.config.hardware.scaler_ip,
                        self.config.hardware.scaler_port,
                    )

                logger.info("Connected to Kramer VP-727.")
                self._stream = stream
                self._set_status("connected")
                backoff = 1.0  # Reset backoff on successful connection

                # Manage read loop and keepalive tasks together
                async with anyio.create_task_group() as tg:
                    self._tg = tg
                    tg.start_soon(self._read_loop, stream)
                    tg.start_soon(self._keepalive_loop)
                    tg.start_soon(self._startup_query)

            except (
                anyio.EndOfStream,
                anyio.BrokenResourceError,
                OSError,
                TimeoutError,
            ) as e:
                logger.warning("Connection issue: %s. Reconnecting...", e)
            except Exception as e:
                logger.exception("Unexpected error in connection loop: %s", e)
            finally:
                # Cleanup stream
                if self._stream is not None:
                    try:
                        await self._stream.aclose()
                    except Exception:
                        pass
                    self._stream = None
                self._tg = None
                self._set_status("disconnected")

            # Exponential backoff sleep
            logger.info("Waiting %.2f seconds before retry...", backoff)
            with anyio.move_on_after(backoff):
                await self._reconnect_event.wait()
            if self._reconnect_event.is_set():
                backoff = 1.0
            else:
                backoff = min(backoff * 2.0, max_backoff)

    async def _send_queries_sequentially(self, cmds: List[str]) -> None:
        """Send a list of query commands sequentially with brief pauses to prevent hardware overload."""
        for cmd in cmds:
            try:
                await self.send_command(cmd)
                await anyio.sleep(0.25)
            except Exception as e:
                logger.warning("Query failed in sequential sender (%s): %s", cmd, e)

    async def _startup_query(self) -> None:
        """Send initialization queries to sync state with the physical unit."""
        await anyio.sleep(0.5)  # Let connection stabilize briefly
        queries = [
            "Y 1 57",
            "Y 1 94",
            "Y 1 42",
            "Y 1 43",
            "Y 1 95",
            "Y 1 130",
            "Y 1 78",
            "Y 1 117",
            "Y 1 65",
            "Y 1 45",  # Preview Contrast
            "Y 1 97",  # Program Contrast
            "Y 1 46",  # Preview Brightness
            "Y 1 98",  # Program Brightness
            "Y 1 49",  # Preview Saturation
            "Y 1 101", # Program Saturation
            "Y 1 54",  # Preview Tint
            "Y 1 106", # Program Tint
            "Y 1 55",  # Preview Sharpness
            "Y 1 107", # Program Sharpness
            "Y 1 47",  # Preview H-Position
            "Y 1 99",  # Program H-Position
            "Y 1 48",  # Preview V-Position
            "Y 1 100", # Program V-Position
            "Y 1 62",  # Preview Zoom Ratio
            "Y 1 114", # Program Zoom Ratio
            "Y 1 63",  # Preview Zoom H-Pan
            "Y 1 115", # Program Zoom H-Pan
            "Y 1 64",  # Preview Zoom V-Pan
            "Y 1 116"  # Program Zoom V-Pan
        ]
        logger.info("Querying hardware properties sequentially...")
        await self._send_queries_sequentially(queries)

    async def _read_loop(self, stream: anyio.abc.ByteStream) -> None:
        """Continuously reads bytes from stream, parsing carriage-return lines."""
        buffer = b""
        while True:
            chunk = await stream.receive(1024)
            if not chunk:
                raise anyio.EndOfStream("TCP connection closed by remote scaler.")
            buffer += chunk
            while b"\r" in buffer:
                line_bytes, buffer = buffer.split(b"\r", 1)
                line = line_bytes.decode("ascii", errors="ignore").strip()
                if line:
                    await self._parse_line(line)

    async def _keepalive_loop(self) -> None:
        """Periodically sends a non-destructive query to prevent connection timeouts."""
        interval = self.config.hardware.keepalive_interval_seconds
        while True:
            await anyio.sleep(interval)
            logger.debug("Sending keepalive query to scaler...")
            try:
                await self.send_command("Y 1 94")
            except Exception as e:
                logger.warning("Failed to send keep-alive: %s", e)
                raise  # Raise to propagate and trigger connection teardown/restart

    async def send_command(self, cmd: str) -> None:
        """Sends an ASCII string command formatted for Kramer Protocol 2000.

        Args:
            cmd: Command string (e.g. 'Y 0 91'). Appends '\r' and sends.

        Raises:
            ConnectionError: If connection is not established.
        """
        if self._stream is None:
            raise ConnectionError("No active TCP connection to Kramer VP-727 scaler.")

        formatted = f"{cmd.strip()}\r".encode("ascii")
        async with self._write_lock:
            logger.debug("Writing to socket: %r", formatted)
            await self._stream.send(formatted)

    async def _parse_line(self, line: str) -> None:
        """Parses a Protocol 2000 ASCII line response from the physical hardware."""
        logger.debug("Received line from socket: %r", line)
        parts = line.split()
        if not parts:
            return

        # Responses from hardware start with 'Z'
        if parts[0] != "Z":
            return

        logger.info("Received Z line: %r", line)

        if len(parts) < 3:
            return

        # parts[1] is typically Machine Number (usually '0')
        cmd = parts[2]
        state_changed = False

        if cmd == "57" and len(parts) >= 4:
            # Query firmware response: Z 0 57 <generation>
            try:
                val = int(parts[3])
                if self.firmware_generation != val:
                    self.firmware_generation = val
                    state_changed = True
            except ValueError:
                pass

        elif cmd == "42" and len(parts) >= 4:
            # Preview input source response: Z 0 42 <channel> or Z 1 42 <channel>
            try:
                val = int(parts[3]) + 1
                if self.preview_source != val:
                    self.preview_source = val
                    state_changed = True
            except ValueError:
                pass

        elif cmd == "94" and len(parts) >= 4:
            # Program input source response: Z 0 94 <channel> or Z 1 94 <channel>
            try:
                val = int(parts[3]) + 1
                if self.program_source != val:
                    self.program_source = val
                    state_changed = True
            except ValueError:
                pass

        elif cmd == "43" and len(parts) >= 4:
            # Preview input type response: Z 0 43 <type>
            try:
                val = int(parts[3])
                if self.preview_input_type != val:
                    self.preview_input_type = val
                    state_changed = True
            except ValueError:
                pass

        elif cmd == "95" and len(parts) >= 4:
            # Program input type response: Z 0 95 <type>
            try:
                val = int(parts[3])
                if self.program_input_type != val:
                    self.program_input_type = val
                    state_changed = True
            except ValueError:
                pass

        elif cmd == "130" and len(parts) >= 4:
            # Program output resolution response: Z 0 130 <res_id>
            try:
                val = int(parts[3])
                if self.program_resolution != val:
                    self.program_resolution = val
                    state_changed = True
            except ValueError:
                pass

        elif cmd == "78" and len(parts) >= 4:
            # Preview output resolution response: Z 0 78 <res_id>
            try:
                val = int(parts[3])
                if self.preview_resolution != val:
                    self.preview_resolution = val
                    state_changed = True
            except ValueError:
                pass

        elif cmd == "117" and len(parts) >= 4:
            # Program scale aspect ratio response: Z 0 117 <aspect_ratio_id>
            try:
                val = int(parts[3])
                if self.program_aspect_ratio != val:
                    self.program_aspect_ratio = val
                    state_changed = True
            except ValueError:
                pass

        elif cmd == "65" and len(parts) >= 4:
            # Preview scale aspect ratio response: Z 0 65 <aspect_ratio_id>
            try:
                val = int(parts[3])
                if self.preview_aspect_ratio != val:
                    self.preview_aspect_ratio = val
                    state_changed = True
            except ValueError:
                pass

        elif cmd in ("45", "97") and len(parts) >= 4:
            # Contrast (45 for Preview, 97 for Program)
            try:
                val = int(parts[3])
                if cmd == "97":
                    if self.program_contrast != val:
                        self.program_contrast = val
                        state_changed = True
                else:
                    if self.preview_contrast != val:
                        self.preview_contrast = val
                        state_changed = True
            except ValueError:
                pass

        elif cmd in ("46", "98") and len(parts) >= 4:
            # Brightness (46 for Preview, 98 for Program)
            try:
                val = int(parts[3])
                if cmd == "98":
                    if self.program_brightness != val:
                        self.program_brightness = val
                        state_changed = True
                else:
                    if self.preview_brightness != val:
                        self.preview_brightness = val
                        state_changed = True
            except ValueError:
                pass

        elif cmd in ("49", "101") and len(parts) >= 4:
            # Saturation (49 for Preview, 101 for Program)
            try:
                val = int(parts[3])
                if cmd == "101":
                    if self.program_saturation != val:
                        self.program_saturation = val
                        state_changed = True
                else:
                    if self.preview_saturation != val:
                        self.preview_saturation = val
                        state_changed = True
            except ValueError:
                pass

        elif cmd in ("54", "106") and len(parts) >= 4:
            # Tint (54 for Preview, 106 for Program)
            try:
                val = int(parts[3])
                if cmd == "106":
                    if self.program_tint != val:
                        self.program_tint = val
                        state_changed = True
                else:
                    if self.preview_tint != val:
                        self.preview_tint = val
                        state_changed = True
            except ValueError:
                pass

        elif cmd in ("55", "107") and len(parts) >= 4:
            # Sharpness (55 for Preview, 107 for Program)
            try:
                val = int(parts[3])
                if cmd == "107":
                    if self.program_sharpness != val:
                        self.program_sharpness = val
                        state_changed = True
                else:
                    if self.preview_sharpness != val:
                        self.preview_sharpness = val
                        state_changed = True
            except ValueError:
                pass

        elif cmd in ("47", "99") and len(parts) >= 4:
            # H-Position (47 for Preview, 99 for Program)
            try:
                val = int(parts[3])
                if cmd == "99":
                    if self.program_h_position != val:
                        self.program_h_position = val
                        state_changed = True
                else:
                    if self.preview_h_position != val:
                        self.preview_h_position = val
                        state_changed = True
            except ValueError:
                pass

        elif cmd in ("48", "100") and len(parts) >= 4:
            # V-Position (48 for Preview, 100 for Program)
            try:
                val = int(parts[3])
                if cmd == "100":
                    if self.program_v_position != val:
                        self.program_v_position = val
                        state_changed = True
                else:
                    if self.preview_v_position != val:
                        self.preview_v_position = val
                        state_changed = True
            except ValueError:
                pass

        elif cmd in ("62", "114") and len(parts) >= 4:
            # Zoom Ratio (62 for Preview, 114 for Program)
            try:
                val = int(parts[3])
                if cmd == "114":
                    if self.program_zoom_ratio != val:
                        self.program_zoom_ratio = val
                        state_changed = True
                else:
                    if self.preview_zoom_ratio != val:
                        self.preview_zoom_ratio = val
                        state_changed = True
            except ValueError:
                pass

        elif cmd in ("63", "115") and len(parts) >= 4:
            # Zoom H-Pan (63 for Preview, 115 for Program)
            try:
                val = int(parts[3])
                if cmd == "115":
                    if self.program_zoom_h_pan != val:
                        self.program_zoom_h_pan = val
                        state_changed = True
                else:
                    if self.preview_zoom_h_pan != val:
                        self.preview_zoom_h_pan = val
                        state_changed = True
            except ValueError:
                pass

        elif cmd in ("64", "116") and len(parts) >= 4:
            # Zoom V-Pan (64 for Preview, 116 for Program)
            try:
                val = int(parts[3])
                if cmd == "116":
                    if self.program_zoom_v_pan != val:
                        self.program_zoom_v_pan = val
                        state_changed = True
                else:
                    if self.preview_zoom_v_pan != val:
                        self.preview_zoom_v_pan = val
                        state_changed = True
            except ValueError:
                pass

        elif cmd == "16" and len(parts) >= 5:
            # Take command execution acknowledgment: Z 0 16 3 1
            # A TAKE swaps the staged preview onto program.
            # To ensure full consistency, update state and query program source.
            if self.program_source is not None and self.preview_source is not None:
                # Perform immediate local swap
                self.program_source, self.preview_source = (
                    self.preview_source,
                    self.program_source,
                )
                state_changed = True

            # Also swap local input types if known
            if self.program_input_type is not None and self.preview_input_type is not None:
                self.program_input_type, self.preview_input_type = (
                    self.preview_input_type,
                    self.program_input_type,
                )
                state_changed = True

            # Also swap local resolutions if known
            if self.program_resolution is not None and self.preview_resolution is not None:
                self.program_resolution, self.preview_resolution = (
                    self.preview_resolution,
                    self.program_resolution,
                )
                state_changed = True

            # Also swap local aspect ratios if known
            if self.program_aspect_ratio is not None and self.preview_aspect_ratio is not None:
                self.program_aspect_ratio, self.preview_aspect_ratio = (
                    self.preview_aspect_ratio,
                    self.program_aspect_ratio,
                )
                state_changed = True

            # Fire off queries to verify program/preview state
            if self._tg is not None:
                queries = [
                    "Y 1 94",
                    "Y 1 42",
                    "Y 1 43",
                    "Y 1 95",
                    "Y 1 130",
                    "Y 1 78",
                    "Y 1 117",
                    "Y 1 65"
                ]
                self._tg.start_soon(self._send_queries_sequentially, queries)

        elif cmd == "161":
            # Custom resolution timings written: Z 0 161 1
            logger.info(
                "Custom resolution timings written and synchronized successfully."
            )

        if state_changed:
            await self._notify_subscribers()

    async def update_scaler_settings(self, ip: str, port: int) -> None:
        """Update scaler connection settings and force reconnect if changed."""
        changed = (self.config.hardware.scaler_ip != ip) or (self.config.hardware.scaler_port != port)
        if changed:
            logger.info(
                "Updating scaler settings to %s:%d (was %s:%d)",
                ip,
                port,
                self.config.hardware.scaler_ip,
                self.config.hardware.scaler_port,
            )
            self.config.hardware.scaler_ip = ip
            self.config.hardware.scaler_port = port

            # Force close the stream if connected to trigger immediate reconnection
            if self._stream is not None:
                logger.info("Closing active stream to trigger reconnect to new IP...")
                try:
                    await self._stream.aclose()
                except Exception as e:
                    logger.debug("Error closing stream during settings update: %s", e)

            # Set the event to wake up the retry sleep if currently backing off
            self._reconnect_event.set()
