#!/usr/bin/env python
"""Connections to the configured instruments."""

import logging
import threading
from typing import Any, Callable, Optional, TypeVar

from SCPI import SCPI

from .config import Config, InstrumentConfig
from .registry import Command, commands

logger = logging.getLogger(__name__)

T = TypeVar("T")


# Commands without an error check: a query would block until a started
# measurement is triggered, return the instrument to remote mode, or take
# entries of the error queue the command is meant to return
UNCHECKED = {
    "initiate",
    "digitize",
    "trigger",
    "local",
    "system_local",
    "system_error",
    "system_errors",
    "status_queue_next",
}


class InstrumentError(Exception):
    pass


class BinaryResponseError(ValueError):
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

    # s to wait for the error queue after a timeout
    ERROR_TIMEOUT = 1.0

    def __init__(self, config: InstrumentConfig, cls: type[SCPI]):
        self.config = config
        self.cls = cls
        self._lock = threading.Lock()
        self._driver: Optional[SCPI] = None
        self.identification: Optional[str] = None
        # a late response may arrive on the next connection
        self._synchronize = False
        # the error queue may hold errors of something else than the last command
        self._stale_errors = True
        # the last command was not checked and may still be running: reading
        # the queue before the next command could block (e.g. the 34401A holds
        # DSR low while it measures), so check only after it
        self._after_unchecked = False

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
        self._stale_errors = True
        self._after_unchecked = False

    def _reset(self):
        """Disconnect after an error and synchronize on the next connection."""
        self._disconnect()
        self._synchronize = True

    def _errors_after_timeout(self, driver: SCPI, e: OSError) -> list[str]:
        """Read the error queue after a timeout, it usually tells why a query
        wasn't answered. Returns [] if that isn't possible."""
        if (
            not isinstance(e, TimeoutError)
            or not self.config.check_errors
            or "system_error" in driver.UNSUPPORTED
        ):
            return []
        try:
            with driver.device.use_timeout(self.ERROR_TIMEOUT):
                return read_errors(driver, 5)
        except Exception as error:
            # still busy, or a late response instead of an error
            logger.info("no error queue after the timeout on %s: %s", self.name, error)
            return []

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
            except OSError as e:
                # timeouts and serial/socket errors leave the connection in an
                # unknown state (e.g. a late response still in the buffer)
                logger.warning("communication error on %s, resetting", self.name)
                errors = self._errors_after_timeout(driver, e)
                self._reset()
                if errors:
                    raise TimeoutError(f"{e}; error queue: {'; '.join(errors)}") from e
                raise
            except UnicodeDecodeError as e:
                # the rest of a binary response is still coming
                self._reset()
                raise BinaryResponseError(
                    f"response is not text ({e}); the connection was reset"
                ) from None
        finally:
            self._lock.release()

    def raw(self, fn: Callable[[SCPI], T]) -> T:
        """Like `run()` for raw SCPI access, which is not checked for errors."""

        def access(driver):
            self._stale_errors = True
            return fn(driver)

        return self.run(access)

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
            self._stale_errors = len(errors) >= limit
            return errors

        return self.run(read)

    def call(
        self, command: Command, kwargs: dict, timeout: Optional[float] = None
    ) -> tuple[Any, list[str]]:
        """Run `command` and check the error queue of the instrument.

        `timeout` raises the timeout of the connection for this call. Raises
        InstrumentError if the command caused errors. Returns the result and
        errors that were queued before the command.
        """
        if timeout is not None and timeout <= 0:
            raise ValueError(f"timeout must be positive (got {timeout})")

        def check(driver, when: str) -> list[str]:
            try:
                return read_errors(driver)
            except (OSError, ValueError) as e:
                logger.warning("error check on %s failed: %s", self.name, e)
                self._reset()
                if when == "before":
                    raise InstrumentError(
                        f"{command.name} was not sent, the error check before it "
                        f"failed ({e}); the connection was reset"
                    ) from None
                raise InstrumentError(
                    f"{command.name} was sent, but the error check failed ({e}); the "
                    "result is not reliable, the connection was reset"
                ) from None

        def call(driver):
            stale, self._stale_errors = self._stale_errors, True
            checked = (
                self.config.check_errors
                and "system_error" not in driver.UNSUPPORTED
                and command.name not in UNCHECKED
            )
            earlier = []
            if checked and stale and not self._after_unchecked:
                # empty the queue first, so that errors found after the command
                # can only be caused by it
                earlier = check(driver, "before")
                stale = len(earlier) >= 20
            messages = driver.device.messages
            try:
                result = command.function(driver, **kwargs)
            except ValueError:
                # invalid arguments, or a response that couldn't be parsed because
                # it belongs to an earlier query
                if driver.device.messages != messages:
                    self._reset()
                else:
                    self._stale_errors = stale
                raise
            if not checked:
                if command.name in UNCHECKED:
                    self._after_unchecked = True
                return result, []
            errors = check(driver, "after")
            self._stale_errors = False
            self._after_unchecked = False
            if errors and not stale:
                message = (
                    f"{self.name} reported errors after {command.name}: "
                    + "; ".join(errors)
                )
                if earlier:
                    message += " (queued before it: " + "; ".join(earlier) + ")"
                raise InstrumentError(message)
            return result, earlier + errors

        def call_with_timeout(driver):
            with driver.device.minimum_timeout(timeout):
                return call(driver)

        return self.run(call if timeout is None else call_with_timeout)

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
