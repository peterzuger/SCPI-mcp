#!/usr/bin/env python
"""MCP tools and HTTP application."""

import hmac
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Optional

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ResourceNotFoundError, ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response

from . import __version__
from .captures import CaptureError, CaptureStore
from .config import LOOPBACK_HOSTS, Config
from .registry import driver_constants, driver_doc
from .schema import bind_arguments, command_schema, return_schema, to_json
from .session import Bench, BinaryResponseError, Instrument, InstrumentError

logger = logging.getLogger(__name__)

INSTRUCTIONS = """\
Controls the lab instruments on an electronics bench through SCPI.

Workflow:
1. list_instruments to see what is connected.
   Always call describe_instruments once before using the instruments: it
   returns the instrument specific instructions of their drivers.
2. list_commands / describe_command to find a driver command and its parameters.
3. call to run it. Driver commands validate ranges and convert units/enums.
Many commands are getters and setters at once: omit the value parameter to
query the instrument, pass it to change the setting.

Some commands take bulk data (e.g. arbitrary waveform points) from a file:
their `file` parameter is a path on the server, so generate the values with
code instead of passing them inline; describe_command shows the format.

If no driver command exists, use scpi_query / scpi_write with raw SCPI from the
instrument's programming manual, then check scpi_errors.

Instruments with "waveforms": true in list_instruments can capture waveforms
with capture_waveform. It stores the full capture on the server and returns a
summary (min/max/rms/frequency); inspect details with get_capture, which
returns a time window reduced to a manageable number of points.

Values are SI units (V, A, W, Hz, s, Ohm) unless a docstring says otherwise.
Commands that switch outputs or change voltages/currents act on real hardware:
check the current state first and confirm with the user before enabling outputs.

An output often needs time to settle after its voltage or current changes.
Use the sleep tool between a setting call and the following measurement.
"""

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITES = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, open_world_hint=False
)
# not marked read-only, clients may run read-only tools in parallel
SLEEPS = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, open_world_hint=False
)


def _fail(e: Exception) -> ToolError:
    if isinstance(e, ToolError):
        return e
    if isinstance(e, TimeoutError):
        return ToolError(
            f"instrument did not answer in time ({e}); the connection was reset"
        )
    if isinstance(e, (InstrumentError, CaptureError, ValueError)):
        return ToolError(str(e))
    logger.exception("tool failed")
    return ToolError(f"{type(e).__name__}: {e}")


def _raw_instrument(bench: Bench, name: str) -> Instrument:
    instrument = bench[name]
    if not instrument.config.allow_raw:
        raise InstrumentError(f"raw SCPI access is disabled for {name}")
    return instrument


def _sleep(config: Config, seconds: float):
    """Sleep `seconds`, rejecting durations above `sleep_max`."""
    maximum = config.server.sleep_max
    if seconds <= 0:
        raise ValueError(f"seconds must be positive (got {seconds})")
    if seconds > maximum:
        raise ValueError(f"seconds must be at most {maximum} (got {seconds})")
    time.sleep(seconds)


def build_server(config: Config, bench: Bench) -> MCPServer:
    @asynccontextmanager
    async def lifespan(server: MCPServer) -> AsyncIterator[dict]:
        try:
            yield {}
        finally:
            bench.close()

    store = CaptureStore(config.server.capture_dir, config.server.capture_keep)

    mcp = MCPServer(
        "scpi-bench",
        version=__version__,
        instructions=INSTRUCTIONS,
        lifespan=lifespan,
        log_level=config.server.log_level.upper(),
    )

    @mcp.tool(annotations=READ_ONLY)
    def list_instruments(identify: bool = False) -> list[dict[str, Any]]:
        """List the configured instruments.

        Each entry has name, driver class, description, address, `allow_raw`
        (raw SCPI tools permitted), `waveforms` (capture_waveform supported) and
        `connected` (the server has the connection open; false before the first
        use and after an error or `disconnect`, the next call reconnects).

        With `identify` every instrument is queried for its *IDN? string, which
        also verifies that it is reachable; one that doesn't answer gets `error`
        instead, after its timeout. Without `identify` the `identification` of
        the last successful query is repeated, it doesn't show that the
        instrument is reachable now.
        """
        result = []
        for instrument in bench.instruments.values():
            entry = {
                "name": instrument.name,
                "class": instrument.cls.__name__,
                "description": instrument.config.description,
                "address": instrument.config.address,
                "allow_raw": instrument.config.allow_raw,
                "waveforms": hasattr(instrument.cls, "read_waveform"),
            }
            if identify:
                try:
                    instrument.identify()
                except Exception as e:
                    entry["error"] = str(_fail(e))
            if instrument.identification:
                entry["identification"] = instrument.identification
            entry["connected"] = instrument.connected
            result.append(entry)
        return result

    @mcp.tool(annotations=READ_ONLY)
    def describe_instruments(instrument: Optional[str] = None) -> list[dict[str, Any]]:
        """Show the driver documentation of the instruments.

        Contains instrument specific instructions, read it once before using an
        instrument. `constants` has the driver tables that docstrings refer to
        by name, e.g. RANGES, THRESHOLD_RANGES, UNITS and READ_TIMEOUT (keys
        and members of enums by name). `instrument` limits the result to one
        instrument.
        """
        try:
            instruments = (
                [bench[instrument]] if instrument else bench.instruments.values()
            )
        except Exception as e:
            raise _fail(e) from None
        return [
            {
                "name": inst.name,
                "class": inst.cls.__name__,
                "description": inst.config.description,
                "doc": driver_doc(inst.cls),
                "constants": to_json(driver_constants(inst.cls)),
            }
            for inst in instruments
        ]

    @mcp.tool(annotations=READ_ONLY)
    def list_commands(instrument: str, filter: Optional[str] = None) -> list[str]:
        """List the driver commands of an instrument as "name: summary".

        `filter` keeps only commands whose name or summary contains it
        (case-insensitive), e.g. "voltage" or "trigger".
        """
        try:
            commands = bench[instrument].commands()
        except Exception as e:
            raise _fail(e) from None
        needle = (filter or "").lower()
        return [
            f"{name}: {command.summary}"
            for name, command in commands.items()
            if needle in name.lower() or needle in command.summary.lower()
        ]

    @mcp.tool(annotations=READ_ONLY)
    def describe_command(instrument: str, command: str) -> dict[str, Any]:
        """Show the documentation, parameter schema and return type of a command."""
        try:
            cmd = bench[instrument].command(command)
        except Exception as e:
            raise _fail(e) from None
        return {
            "name": cmd.name,
            "signature": f"{cmd.name}{cmd.signature}".replace("(self, ", "(").replace(
                "(self)", "()"
            ),
            "doc": cmd.doc,
            "parameters": command_schema(cmd),
            "returns": return_schema(cmd),
        }

    @mcp.tool(annotations=WRITES)
    def call(
        instrument: str,
        command: str,
        args: Optional[dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        """Run a driver command on an instrument.

        `args` maps parameter names to JSON values as described by
        describe_command; enums are passed by member name, flags as a list of
        member names, bytes as a base64 string. Returns
        {"result": <converted return value>}: enums by member name, flags as a
        list of member names, tuples as lists, dataclasses as objects and bytes
        as {"encoding": "base64", "length": n, "data": "..."}. A setter returns
        the value it was given, not what the instrument made of it (ranges are
        rounded up, values may be clamped): query again to check.

        `timeout` (s) raises the time the server waits for answers in this call
        above the timeout of the connection (usually 5 s), e.g. for a `wait`
        that takes longer. Commands with their own `timeout` parameter (e.g.
        the multimeters' read, measure and fetch) take it in `args` instead;
        read and measure already wait long enough for a single reading. After a
        timeout the connection is reset, which on some instruments aborts the
        running measurement.

        The error queue is read after the command: errors it caused fail the
        call. If the queue may hold older errors (after raw SCPI access, an
        error or reconnecting) it is read before the command as well; these
        are returned as "earlier_errors". Not checked: instruments without an
        error queue (scpi_errors tells), and commands that start or
        trigger a measurement, return to local or read the queue themselves
        (initiate, digitize, trigger, local, system_local, system_error,
        system_errors, status_queue_next); their errors appear as
        "earlier_errors" of the next call.

        Readings of 9.9e37, -9.9e37 or 9.91e37 mean overload or no valid
        measurement.
        """
        try:
            inst = bench[instrument]
            cmd = inst.command(command)
            kwargs = bind_arguments(cmd, args or {})
            result, errors = inst.call(cmd, kwargs, timeout)
            response = {"result": to_json(result)}
            if errors:
                response["earlier_errors"] = errors
            return response
        except Exception as e:
            raise _fail(e) from None

    @mcp.tool(annotations=WRITES)
    def scpi_query(instrument: str, command: str, binary: bool = False) -> Any:
        """Send a raw SCPI query and return the response.

        Use `binary` for queries answering with an IEEE-488.2 binary block
        (e.g. waveform data), the result is then base64 encoded.
        """
        try:
            inst = _raw_instrument(bench, instrument)
            if binary:
                return to_json(inst.raw(lambda d: d.scpi_query_binary(command)))
            return inst.raw(lambda d: d.scpi_query(command))
        except BinaryResponseError as e:
            raise ToolError(f"{e}, use binary=true for binary responses") from None
        except Exception as e:
            raise _fail(e) from None

    @mcp.tool(annotations=WRITES)
    def scpi_write(instrument: str, command: str) -> str:
        """Send a raw SCPI command that has no response. Check scpi_errors after."""
        try:
            inst = _raw_instrument(bench, instrument)
            inst.raw(lambda d: d.scpi_write(command))
            return "ok"
        except Exception as e:
            raise _fail(e) from None

    @mcp.tool(annotations=READ_ONLY)
    def scpi_errors(instrument: str, limit: int = 20) -> list[str]:
        """Read up to `limit` entries of the instrument error queue (SYST:ERR?),
        oldest first, and remove them.

        An empty list means no errors; if `limit` entries are returned there may
        be more.
        """
        try:
            if limit < 1:
                raise ValueError(f"limit must be at least 1 (got {limit})")
            return _raw_instrument(bench, instrument).errors(limit)
        except Exception as e:
            raise _fail(e) from None

    @mcp.tool(annotations=WRITES)
    def capture_waveform(
        instrument: str, args: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        """Capture a waveform and store it on the server.

        `args` are passed to the driver's read_waveform command, e.g.
        {"channel": 1} or {"channel": 2, "points": 2000}; see
        describe_command(instrument, "read_waveform"). Returns the capture id,
        time base, a CSV `download` path and a summary: points, duration, min,
        max, peak_to_peak, mean, rms, ac_rms and, if a periodic signal was
        found, frequency, period, duty_cycle (%) and periods_measured
        (otherwise frequency is null and a note says why, e.g. only noise).
        Use get_capture to look at the samples. "earlier_errors" has the same
        meaning as for call.
        """
        try:
            inst = bench[instrument]
            if not hasattr(inst.cls, "read_waveform"):
                raise InstrumentError(
                    f"{instrument} can't capture waveforms "
                    '("waveforms": false in list_instruments)'
                )
            cmd = inst.command("read_waveform")
            kwargs = bind_arguments(cmd, args or {})
            waveform, errors = inst.call(cmd, kwargs)
            meta = store.save(instrument, waveform)
        except Exception as e:
            raise _fail(e) from None
        response = {**meta, "download": f"/captures/{meta['id']}.csv"}
        if errors:
            response["earlier_errors"] = errors
        return response

    @mcp.tool(annotations=READ_ONLY)
    def get_capture(
        capture_id: str,
        start: Optional[float] = None,
        stop: Optional[float] = None,
        max_points: int = 500,
    ) -> dict[str, Any]:
        """Return the samples of a stored capture as [time, value] pairs.

        `start`/`stop` select a time window (in the capture's x unit, usually s).
        Windows with more than `max_points` samples (at most 5000) are reduced
        keeping the minimum and maximum of each interval, so peaks and glitches
        stay visible; fewer than `max_points` samples may be returned. The
        summary covers the selected window.
        """
        try:
            if max_points < 2:
                raise ValueError(f"max_points must be at least 2 (got {max_points})")
            return store.window(capture_id, start, stop, min(max_points, 5000))
        except Exception as e:
            raise _fail(e) from None

    @mcp.tool(annotations=READ_ONLY)
    def list_captures(limit: int = 20) -> list[dict[str, Any]]:
        """List the newest `limit` stored captures, newest first, with their
        summaries."""
        if limit < 0:
            raise ToolError(f"limit must not be negative (got {limit})")
        return store.list()[:limit]

    @mcp.resource("capture://{capture_id}", mime_type="text/csv")
    def capture_csv(capture_id: str) -> str:
        """Full samples of a capture as CSV (time,value)."""
        try:
            return store.csv_path(capture_id).read_text()
        except CaptureError as e:
            raise ResourceNotFoundError(str(e)) from None

    @mcp.custom_route("/captures/{capture_id}.csv", methods=["GET"])
    async def download_capture(request: Request) -> Response:
        try:
            path = store.csv_path(request.path_params["capture_id"])
        except CaptureError as e:
            return JSONResponse({"error": str(e)}, status_code=404)
        return FileResponse(path, media_type="text/csv", filename=path.name)

    @mcp.tool(annotations=SLEEPS)
    def sleep(seconds: float) -> dict[str, Any]:
        """Sleep `seconds` to wait between calls.

        Instruments often need time to settle after a setting changes, e.g. a
        power supply output after a voltage change: sleep between the setting
        call and the following measurement. At most `sleep_max` seconds
        ([server] config, default 60).
        """
        try:
            _sleep(config, seconds)
        except Exception as e:
            raise _fail(e) from None
        return {"slept": seconds}

    @mcp.tool(annotations=READ_ONLY)
    def disconnect(instrument: str) -> str:
        """Close the connection to an instrument, the next call reconnects.

        Useful after communication errors or when the instrument was power cycled.
        """
        try:
            bench[instrument].close()
            return "disconnected"
        except Exception as e:
            raise _fail(e) from None

    return mcp


class BearerTokenMiddleware:
    """Reject HTTP requests without `Authorization: Bearer <token>`."""

    def __init__(self, app, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            if not hmac.compare_digest(
                headers.get(b"authorization", b""), self.expected
            ):
                response = JSONResponse(
                    {"error": "unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _transport_security(config: Config) -> Optional[TransportSecuritySettings]:
    server = config.server
    if server.allowed_hosts:
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=server.allowed_hosts
        )
    if server.host in LOOPBACK_HOSTS:
        return None  # SDK default: only localhost
    # listening on the network without an allowlist, the token protects it
    return TransportSecuritySettings(enable_dns_rebinding_protection=False)


def build_app(config: Config, mcp: MCPServer):
    app = mcp.streamable_http_app(
        streamable_http_path=config.server.path,
        transport_security=_transport_security(config),
    )
    token = config.server.token
    if token is None:
        logger.warning(
            "no token set in $%s, the server is unprotected", config.server.token_env
        )
        return app
    return BearerTokenMiddleware(app, token)
