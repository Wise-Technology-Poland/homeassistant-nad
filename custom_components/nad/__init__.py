"""The NAD Receiver component."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Callable, Optional

import homeassistant.helpers.config_validation as cv
import serial
import voluptuous as vol
from homeassistant.components.media_player.const import MediaPlayerState
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_DEVICE_ID,
    CONF_HOST,
    CONF_NAME,
    CONF_PORT,
    CONF_TYPE,
    Platform,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from nad_receiver import NADReceiver, NADReceiverTCP, NADReceiverTelnet

from .const import (
    CONF_SERIAL_PORT,
    CONF_TYPE_SERIAL,
    CONF_TYPE_TCP,
    CONF_TYPE_TELNET,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.MEDIA_PLAYER,
    Platform.NUMBER,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.SENSOR,
]


class CommandNotSupportedError(Exception):
    """Error to indicate a command is not supported."""


class NADReceiverCoordinator(DataUpdateCoordinator):
    """NAD Receiver Data Update Coordinator."""

    receiver: NADReceiver = None

    unique_id = None
    model: str = None
    version: str = None
    device_info: DeviceInfo = None

    power_state = None

    _listener_commands = []

    def __init__(self, hass, entry: ConfigEntry):
        """Initialize NAD Receiver Data Update Coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            # Name of the data. For logging purposes.
            name=__name__,
            # Polling interval. Will only be polled if there are subscribers.
            update_interval=timedelta(seconds=5),
        )

        self.config = entry.data
        self.options = entry.options
        self.unique_id = entry.entry_id
        self._listener_commands = []
        self._consecutive_failures = 0

        self.receiver = self._build_receiver()

    def _build_receiver(self) -> NADReceiver:
        """Create a transport for the configured receiver type."""
        config_type = self.config[CONF_TYPE]

        if config_type == CONF_TYPE_SERIAL:
            serial_port = self.config[CONF_SERIAL_PORT]
            return NADReceiver(serial_port)
        if config_type == CONF_TYPE_TELNET:
            host = self.config[CONF_HOST]
            port = self.config[CONF_PORT]
            return NADReceiverTelnet(host, port)
        if config_type == CONF_TYPE_TCP:
            host = self.config[CONF_HOST]
            return NADReceiverTCP(host)

        raise ConfigEntryNotReady("Unsupported NAD connection type")

    def _reconnect_receiver(self) -> None:
        """Re-create the receiver transport after a network disconnect."""
        transport = getattr(self.receiver, "transport", None)
        close = getattr(transport, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                _LOGGER.debug(
                    "Ignoring error while closing NAD transport", exc_info=True
                )

        self.receiver = self._build_receiver()

    async def connect(self) -> bool:
        if not self.model:
            # Open the connection by requesting the model
            try:
                self.model = self.exec_command("Main.Model", "?")
                self.version = self.exec_command("Main.Version", "?")
            except CommandNotSupportedError:
                return False

            identifiers = {(DOMAIN, self.unique_id)}
            if self.config[CONF_TYPE] == CONF_TYPE_SERIAL:
                identifiers.add((DOMAIN, self.config[CONF_SERIAL_PORT]))

            self.device_info = DeviceInfo(
                identifiers=identifiers,
                name=f"NAD {self.model}",
                model=self.model,
                manufacturer="NAD",
                sw_version=self.version,
            )

            self.sources = self.get_sources()

            return True

    async def disconnect(self):
        pass

    @callback
    def async_add_listener(
        self, update_callback: CALLBACK_TYPE, context: Any = None
    ) -> Callable[[], None]:
        remove_listener = super().async_add_listener(update_callback, context)

        _LOGGER.debug("Adding listener for %s", context)
        if context:
            self.add_listener_command(context)

        return remove_listener

    def add_listener_command(self, command):
        _LOGGER.debug("Adding command %s", command)
        if command not in self._listener_commands:
            self._listener_commands.append(command)

    def get_sources(self) -> {}:
        sources = {}

        for i in range(1, 13):
            try:
                response = self.exec_command(f"Source{i}.Enabled", "?")
                if response is not None and response.lower() == "yes":
                    response = self.exec_command(f"Source{i}.Name", "?")
                    sources[i] = response
            except CommandNotSupportedError:
                break

        return sources

    def supports_command(self, command: str):
        try:
            response = self.exec_command(command, "?")
        except CommandNotSupportedError:
            _LOGGER.debug("%s not supported", command)
            return False

        _LOGGER.debug("%s supported", command)
        if not self.data:
            self.data = {}
        self.data[command] = response

        return True

    @staticmethod
    def _parse_command_response(command: str, msg: str) -> str | None:
        """Return the value for a command from a possibly multi-line reply."""
        prefix = f"{command}=".lower()
        for line in msg.replace("\r", "\n").splitlines():
            line = line.strip()
            if line.lower().startswith(prefix):
                return line.split("=", 1)[1].strip()

        return None

    def exec_command(self, command: str, operator: str, value: Optional = None):
        cmd = f"{command}{operator}"
        if value is not None:
            cmd = f"{cmd}{value}"

        allow_retry = self.config[CONF_TYPE] != CONF_TYPE_SERIAL
        attempt = 0
        last_error: Exception | None = None

        while True:
            attempt += 1
            if self.config[CONF_TYPE] == CONF_TYPE_SERIAL:
                self.receiver.transport.ser.reset_input_buffer()

            try:
                msg = self.receiver.transport.communicate(cmd)
                _LOGGER.debug("sent: '%s' reply: '%s'", command, msg)

                if not msg:
                    if allow_retry and attempt == 1:
                        _LOGGER.debug(
                            "NAD returned no reply for '%s', reconnecting once",
                            command,
                        )
                        self._reconnect_receiver()
                        continue
                    if operator != "?":
                        return None
                    raise CommandNotSupportedError()

                if response := self._parse_command_response(command, msg):
                    return response
            except UnicodeDecodeError as ex:
                _LOGGER.error(ex)
                return None
            except (IOError, OSError, serial.SerialException) as ex:
                last_error = ex
                if not allow_retry or attempt > 1:
                    raise

                _LOGGER.warning(
                    "NAD transport error during '%s', reconnecting once: %s",
                    command,
                    ex,
                )
                self._reconnect_receiver()
                continue

            if last_error is not None:
                raise last_error

            return None

    async def _async_update_data(self):
        """Fetch data from NAD Receiver."""
        try:
            power_state = self.exec_command("Main.Power", "?")
        except CommandNotSupportedError:
            _LOGGER.debug("NAD receiver does not support Main.Power")
            return self.data or {}
        except (IOError, OSError, serial.SerialException) as ex:
            self._consecutive_failures += 1
            _LOGGER.warning(
                "Error communicating with NAD Receiver, keeping last state: %s", ex
            )
            return self.data or {}

        _LOGGER.debug("power_state: %s", power_state)
        if not power_state:
            self._consecutive_failures += 1
            _LOGGER.debug("NAD receiver returned no power state, keeping last state")
            return self.data or {}

        self._consecutive_failures = 0

        if power_state.lower() == "on":
            self.power_state = MediaPlayerState.ON
        else:
            self.power_state = MediaPlayerState.OFF

        data = {}
        data["Main.Power"] = power_state

        for command in self._listener_commands:
            if command in data:
                continue
            try:
                data[command] = self.exec_command(command, "?")
            except CommandNotSupportedError:
                _LOGGER.debug("NAD receiver does not support %s, skipping", command)
                continue

        return data


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up NAD Receiver from a config entry."""

    @callback
    def _async_migrate_entity_entry(
        registry_entry: entity_registry.RegistryEntry,
    ) -> dict[str, Any] | None:
        """
        Migrates old unique ID to the new unique ID.
        """
        if entry.data[CONF_TYPE] == CONF_TYPE_SERIAL:
            if registry_entry.unique_id.startswith(f"{entry.data[CONF_SERIAL_PORT]}-"):
                new_unique_id = registry_entry.unique_id.replace(
                    f"{entry.data[CONF_SERIAL_PORT]}-",
                    f"{registry_entry.config_entry_id}-",
                )
                _LOGGER.debug("Migrating entity unique id to %s", new_unique_id)
                return {"new_unique_id": new_unique_id}

        # No migration needed
        return None

    await entity_registry.async_migrate_entries(
        hass, entry.entry_id, _async_migrate_entity_entry
    )

    try:
        receiver_coordinator = NADReceiverCoordinator(hass, entry)

        # Open the connection.
        if not await receiver_coordinator.connect():
            raise ConfigEntryNotReady(f"Unable to connect to NAD receiver")

        _LOGGER.info("NAD receiver is available")
    except (serial.SerialException, OSError, IOError) as ex:
        raise ConfigEntryNotReady(f"Unable to connect to NAD receiver") from ex

    entry.runtime_data = receiver_coordinator
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = receiver_coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(update_listener))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    receiver_coordinator: NADReceiverCoordinator = getattr(
        entry, "runtime_data", hass.data[DOMAIN][entry.entry_id]
    )
    await receiver_coordinator.disconnect()

    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok


async def update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle options update."""
    _LOGGER.debug("Configuration options updated, reloading NAD receiver integration")
    hass.config_entries.async_schedule_reload(entry.entry_id)(entry.entry_id)
