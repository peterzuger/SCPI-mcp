#!/usr/bin/env python
"""Loading and validation of the bench configuration file."""

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8000
    path: str = "/mcp"
    # environment variable holding the bearer token clients must send
    token_env: str = "SCPI_MCP_TOKEN"
    # allow running without a token on a non-loopback address
    insecure: bool = False
    # Host headers accepted by the HTTP transport, empty disables the check
    allowed_hosts: list[str] = field(default_factory=list)
    log_level: str = "INFO"
    # directory for captured waveforms and how many captures to keep
    capture_dir: str = "captures"
    capture_keep: int = 100
    # longest duration the sleep tool accepts, in seconds
    sleep_max: float = 60.0
    # extra modules to import so their SCPI subclasses become available
    modules: list[str] = field(default_factory=list)

    @property
    def token(self) -> Optional[str]:
        return os.environ.get(self.token_env) or None


@dataclass(frozen=True)
class InstrumentConfig:
    name: str
    cls: str
    address: str
    description: str = ""
    baudrate: Optional[int] = None
    port: Optional[int] = None
    timeout: float = 5.0
    # seconds to wait for another call on the same instrument to finish
    lock_timeout: float = 30.0
    allow_raw: bool = True
    # read the error queue after every driver command
    check_errors: bool = True
    # if non-empty only these driver methods can be called
    allow: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)
    # extra keyword arguments for the driver constructor
    options: dict[str, Any] = field(default_factory=dict)

    def connect_kwargs(self) -> dict[str, Any]:
        kwargs = dict(self.options)
        kwargs["timeout"] = self.timeout
        if self.baudrate is not None:
            kwargs["baudrate"] = self.baudrate
        if self.port is not None:
            kwargs["port"] = self.port
        return kwargs

    def permits(self, command: str) -> bool:
        if command in self.deny:
            return False
        return not self.allow or command in self.allow


@dataclass(frozen=True)
class Config:
    server: ServerConfig
    instruments: dict[str, InstrumentConfig]


def _check_keys(section: str, data: dict, allowed: set[str]):
    unknown = set(data) - allowed
    if unknown:
        raise ConfigError(f"[{section}]: unknown keys {sorted(unknown)}")


def _server(data: dict) -> ServerConfig:
    _check_keys("server", data, set(ServerConfig.__dataclass_fields__))
    try:
        server = ServerConfig(**data)
    except TypeError as e:
        raise ConfigError(f"[server]: {e}") from None
    if not server.path.startswith("/"):
        raise ConfigError("[server] path must start with '/'")
    if server.sleep_max <= 0:
        raise ConfigError("[server] sleep_max must be positive")
    return server


def _instrument(name: str, data: dict) -> InstrumentConfig:
    section = f"instruments.{name}"
    data = dict(data)
    if "class" not in data or "address" not in data:
        raise ConfigError(f"[{section}]: 'class' and 'address' are required")
    data["cls"] = data.pop("class")
    allowed = set(InstrumentConfig.__dataclass_fields__) - {"name"}
    _check_keys(section, data, allowed)
    try:
        return InstrumentConfig(name=name, **data)
    except TypeError as e:
        raise ConfigError(f"[{section}]: {e}") from None


def load(path: str | Path) -> Config:
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{path}: {e}") from None

    _check_keys("<root>", data, {"server", "instruments"})
    server = _server(data.get("server", {}))
    instruments = {
        name: _instrument(name, section)
        for name, section in data.get("instruments", {}).items()
    }
    if not instruments:
        raise ConfigError("no [instruments.<name>] sections configured")

    if server.token is None and server.host not in LOOPBACK_HOSTS:
        if not server.insecure:
            raise ConfigError(
                f"refusing to listen on {server.host} without a token: "
                f"set ${server.token_env} or 'insecure = true' in [server]"
            )

    return Config(server, instruments)
