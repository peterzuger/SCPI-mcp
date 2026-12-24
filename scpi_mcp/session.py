#!/usr/bin/env python
"""Connections to the configured instruments."""

import logging
import threading
from typing import Callable, Optional, TypeVar

from SCPI import SCPI

from .config import Config, InstrumentConfig
from .registry import Command, commands

logger = logging.getLogger(__name__)

T = TypeVar("T")


class InstrumentError(Exception):
    pass


def read_errors(driver: SCPI, limit: int = 20) -> list[str]:
    """Read and clear the error queue of the instrument."""
    return [f'{code},"{message}"' for code, message in driver.system_errors(limit)]


class Instrument:
    """A configured instrument, connected on first use.

    Calls are serialized with a lock because the underlying serial/TCP
    connections can't handle concurrent requests. On a communication error the
    connection is closed so the next call starts from a clean state.
    """

    def __init__(self, config: InstrumentConfig, cls: type[SCPI]):
        self.config = config
        self.cls = cls
        self._lock = threading.Lock()
        self._driver: Optional[SCPI] = None
        self.identification: Optional[str] = None
        # a late response may arrive on the next connection
        self._synchronize = False

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def connected(self) -> bool:
        return self._driver is not None

    def commands(self) -> dict[str, Command]:
        return {
            name: command
            for name, command in commands(self.cls).items()
            if self.config.permits(name)
        }

    def command(self, name: str) -> Command:
        command = commands(self.cls).get(name)
        if command is None:
            raise InstrumentError(
                f"{self.cls.__name__} has no command {name!r}, see list_commands"
            )
        if not self.config.permits(name):
            raise InstrumentError(f"command {name!r} is disabled for {self.name}")
        return command

    def _connect(self) -> SCPI:
        if self._driver is None:
            logger.info(
                "connecting %s (%s at %s)",
                self.name,
                self.cls.__name__,
                self.config.address,
            )
            self._driver = self.cls(self.config.address, **self.config.connect_kwargs())
        return self._driver

    def _disconnect(self):
        if self._driver is not None:
            try:
                self._driver.device.close()
            except Exception as e:
                logger.warning("closing %s failed: %s", self.name, e)
            self._driver = None

    def _reset(self):
        """Disconnect after an error and synchronize on the next connection."""
        self._disconnect()
        self._synchronize = True

    def run(self, fn: Callable[[SCPI], T]) -> T:
        """Run `fn(driver)` while holding the instrument lock."""
        if not self._lock.acquire(timeout=self.config.lock_timeout):
            raise InstrumentError(f"{self.name} is busy, try again later")
        try:
            driver = self._connect()
            try:
                if self._synchronize:
                    driver.synchronize()
                    self._synchronize = False
                return fn(driver)
            except OSError:
                # timeouts and serial/socket errors leave the connection in an
                # unknown state (e.g. a late response still in the buffer)
                logger.warning("communication error on %s, resetting", self.name)
                self._reset()
                raise
        finally:
            self._lock.release()

    def call(self, command: Command, kwargs: dict):
        return self.run(lambda driver: command.function(driver, **kwargs))

    def errors(self, limit: int = 20) -> list[str]:
        """Read and clear the error queue."""

        def read(driver):
            messages = driver.device.messages
            try:
                errors = read_errors(driver, limit)
            except ValueError:
                # not an error but the response to an earlier query
                if driver.device.messages != messages:
                    self._reset()
                raise
            return errors

        return self.run(read)

    def identify(self) -> str:
        self.identification = self.run(lambda driver: driver.identification())
        return self.identification

    def close(self):
        with self._lock:
            self._disconnect()


class Bench:
    """All configured instruments by name."""

    def __init__(self, config: Config, classes: dict[str, type]):
        self.instruments = {}
        for name, inst in config.instruments.items():
            cls = classes.get(inst.cls)
            if cls is None:
                raise InstrumentError(
                    f"instrument {name}: unknown driver class {inst.cls!r}"
                )
            self.instruments[name] = Instrument(inst, cls)

    def __getitem__(self, name: str) -> Instrument:
        try:
            return self.instruments[name]
        except KeyError:
            raise InstrumentError(
                f"unknown instrument {name!r}, configured: {list(self.instruments)}"
            ) from None

    def close(self):
        for instrument in self.instruments.values():
            instrument.close()
