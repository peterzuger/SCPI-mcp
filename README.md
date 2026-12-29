# scpi-mcp

An [MCP](https://modelcontextprotocol.io) server that makes the lab instruments
supported by the [SCPI](https://github.com/peterzuger/SCPI) library available
to LLM clients over HTTP. It is meant to run on a small computer next to the
bench (e.g. a Raspberry Pi) with the instruments attached.

Instruments are listed in a config file. All driver classes of the SCPI library
are discovered automatically, so a new driver is usable without changes here.

## Tools

| Tool                   | Purpose                                                    |
|:-----------------------|:-----------------------------------------------------------|
| `list_instruments`     | Configured instruments, optionally with `*IDN?`            |
| `describe_instruments` | Driver documentation with instrument specific instructions |
| `list_commands`        | Driver commands of an instrument, filterable               |
| `describe_command`     | Documentation and JSON schema of a command's parameters    |
| `call`                 | Run a driver command                                       |
| `scpi_query`           | Raw SCPI query (text or binary block)                      |
| `scpi_write`           | Raw SCPI command                                           |
| `scpi_errors`          | Read and clear the error queue (`SYST:ERR?`)               |
| `capture_waveform`     | Capture and store a waveform, returns a summary            |
| `get_capture`          | Samples of a stored capture, windowed and decimated        |
| `list_captures`        | Stored captures with their summaries                       |
| `sleep`                | Sleep between calls, e.g. to wait for an output to settle  |
| `disconnect`           | Close an instrument connection, the next call reconnects   |

Calls to the same instrument are serialized. After a timeout or communication
error the connection is closed and reopened by the next call. Before that the
error queue is read once, the error message then says why the instrument didn't
answer (e.g. `-113,"Undefined header"` for an unknown query). `call` takes an
optional `timeout` for commands that need longer than the connection timeout
(e.g. a slow `wait`). The multimeters' `read`, `measure` and `fetch` have
their own `timeout` argument; `read` and `measure` wait at least 20 s by
default, enough for a single reading.

Outputs often need time to settle after a voltage or current change. Use
`sleep` between a setting call and the following measurement; its duration is
capped by `sleep_max` in `[server]` (default 60 s).

## Waveforms

Drivers with a `read_waveform()` method (currently the HP 54600 series) can
capture waveforms. Captures are stored in `capture_dir` (default `captures/`,
the newest `capture_keep` are kept) as CSV with a JSON summary: min, max,
peak to peak, mean, RMS and a frequency/duty cycle estimate.

The model gets the summary from `capture_waveform` and can zoom in with
`get_capture`, which reduces large windows to min/max pairs per interval so
peaks survive. The full data is available as the MCP resource
`capture://<id>` and as a download from `http://<host>:8000/captures/<id>.csv`
(same bearer token).

## Installation

```sh
python3 -m venv .venv
.venv/bin/pip install -e .
```

For development against a local checkout of the SCPI library:

```sh
.venv/bin/pip install -e ../SCPI -e .
```

The user running the server needs access to the serial ports (`dialout` group)
and USB-TMC devices.

## Configuration

```sh
cp bench.example.toml bench.toml
```

Each instrument needs a `class` (a driver class name like `Keithley2000` or
`DP832`) and an `address` (serial port, `/dev/usbtmc*`, or a host name or IP
address, optionally with the port as `host:5025`). Use
`/dev/serial/by-id/...` paths so the ports don't change between reboots.

Per instrument, `deny`/`allow` restrict the callable driver commands and
`allow_raw = false` disables raw SCPI access. The error queue is read after every
driver command and errors fail the call; if it may hold older errors (after raw
SCPI access, an error or reconnecting) it is read before the command too, and
these are returned as `earlier_errors`. Instruments without an error queue and
commands that start or trigger a measurement (`initiate`, `digitize`,
`trigger`, ...) are not checked; their errors show up with the next call.
`check_errors = false` disables this.

Validate the config without connecting to anything:

```sh
.venv/bin/scpi-mcp --config bench.toml --check
```

## Running

Clients authenticate with a bearer token taken from an environment variable
(`SCPI_MCP_TOKEN` by default). The server refuses to listen on a network
address without one.

```sh
export SCPI_MCP_TOKEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
.venv/bin/scpi-mcp --config bench.toml
```

The MCP endpoint is `http://<host>:8000/mcp`. Set `allowed_hosts` in `[server]`
to the host names clients use (e.g. `["raspberrypi.local:*"]`) to enable DNS
rebinding protection. For access outside the local network use a VPN
(WireGuard, Tailscale) or a TLS reverse proxy, don't expose the port directly.

## Connecting a client

OpenCode (`opencode.json`):

```json
{
  "mcp": {
    "bench": {
      "type": "remote",
      "url": "http://raspberrypi.local:8000/mcp",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

Claude Code:

```sh
claude mcp add --transport http bench http://raspberrypi.local:8000/mcp \
    --header "Authorization: Bearer <token>"
```
