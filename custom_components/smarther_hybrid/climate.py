"""Climate entity combining a HomeKit (local) and a Netatmo (cloud) Smarther entity.

State and setpoint come from HomeKit, which pushes changes locally.
Presets and the schedule come from Netatmo, the only source that knows them.

Modes:
- Auto: Netatmo is in charge. Choosing Auto re-sends the last preset chosen
  (schedule, away, boost or frost guard; schedule at first), so the
  thermostat gets it again. Presets can be changed while in Auto.
- Heat: hold. The setpoint chosen here is kept against the schedule: it is
  re-sent when the thermostat falls back to the schedule and, as a safety
  net, every few hours. A change made on the thermostat or in the app is
  adopted instead of overridden.
- Off: the thermostat's real off, which the Smarther treats as frost
  protection (7 °C). Only sent when explicitly requested.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.components.climate import (
    ATTR_HVAC_ACTION,
    ATTR_MAX_TEMP,
    ATTR_MIN_TEMP,
    ATTR_PRESET_MODE,
    DOMAIN as CLIMATE_DOMAIN,
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_PRESET_MODE,
    SERVICE_SET_TEMPERATURE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import (
    ACCEPTED_TIMEOUT_SECONDS,
    ATTR_HOLD_ACTIVE,
    ATTR_HOLD_TEMPERATURE,
    ATTR_LAST_PRESET,
    ATTR_OFF_REQUESTED,
    ATTR_PENDING,
    ATTR_SYNC_STATE,
    ATTR_SYNCED,
    CONF_HOLD_REFRESH_HOURS,
    CONF_HOMEKIT_ENTITY,
    CONF_HUMIDITY_ENTITY,
    CONF_NETATMO_ENTITY,
    DEFAULT_HOLD_REFRESH_HOURS,
    DEFAULT_MAX_TEMP,
    DEFAULT_MIN_TEMP,
    FROST_GUARD_TEMP,
    HOLD_MIN_REAPPLY_SECONDS,
    HOLD_SETTLE_SECONDS,
    NETATMO_ATTR_SELECTED_SCHEDULE,
    NETATMO_COMMAND_INTERVAL,
    NETATMO_DOMAIN,
    NETATMO_PRESET_ALIASES,
    NETATMO_OFF_PRESETS,
    NETATMO_PRESET_HOME,
    NETATMO_SERVICE_CLEAR_TEMPERATURE_SETTING,
    OFF_SETTLE_SECONDS,
    PRESET_AWAY,
    PRESET_BOOST,
    PRESET_FROST_GUARD,
    PRESET_SCHEDULE,
    SETTABLE_PRESETS,
    STUCK_WARNING_SECONDS,
    TEMP_STEP,
    TEMP_TOLERANCE,
    TURN_ON_SETTLE_SECONDS,
)
from .device import device_info
from .sync import SyncState

_LOGGER = logging.getLogger(__name__)

ATTR_CURRENT_TEMPERATURE = "current_temperature"

# Netatmo presets that end a hold when chosen elsewhere (app, thermostat).
HOLD_BREAKING_PRESETS = {PRESET_AWAY, PRESET_BOOST, PRESET_FROST_GUARD}


def _usable(state: State | None) -> bool:
    return state is not None and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the hybrid climate entity."""
    async_add_entities([SmartherHybridClimate(entry, entry.runtime_data)])


class SmartherHybridClimate(ClimateEntity, RestoreEntity):
    """Smarther thermostat: HomeKit for state and setpoint, Netatmo for presets."""

    _attr_should_poll = False
    _attr_translation_key = "smarther"
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = TEMP_STEP
    _attr_hvac_modes = [HVACMode.AUTO, HVACMode.HEAT, HVACMode.OFF]
    _attr_preset_modes = SETTABLE_PRESETS
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.PRESET_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )

    def __init__(self, entry: ConfigEntry, sync: SyncState) -> None:
        """Initialize from the config entry."""
        self._sync = sync
        self._homekit_id: str = entry.data[CONF_HOMEKIT_ENTITY]
        self._netatmo_id: str = entry.data[CONF_NETATMO_ENTITY]
        self._humidity_id: str | None = entry.data.get(CONF_HUMIDITY_ENTITY)
        self._refresh_hours = float(
            entry.options.get(CONF_HOLD_REFRESH_HOURS, DEFAULT_HOLD_REFRESH_HOURS)
        )
        self._attr_name = entry.title
        self._attr_unique_id = entry.entry_id
        self._attr_device_info = device_info(entry)

        self._hold_temperature: float | None = None
        self._last_preset: str = PRESET_SCHEDULE
        self._off_requested = False
        self._off_since: datetime | None = None
        self._last_reapply: datetime | None = None
        self._unsub_settle: CALLBACK_TYPE | None = None
        self._netatmo_last_sent: datetime | None = None
        self._netatmo_pending: str | None = None
        self._unsub_netatmo: CALLBACK_TYPE | None = None
        self._unsub_accepted: CALLBACK_TYPE | None = None
        self._unsub_stuck: CALLBACK_TYPE | None = None
        # Who sent the last command, for the log.
        self._last_by = "unknown"

    # -- lifecycle -----------------------------------------------------------

    async def async_added_to_hass(self) -> None:
        """Restore hold and last preset, then follow the sources instead of polling."""
        if (last := await self.async_get_last_state()) is not None:
            if last.attributes.get(ATTR_HOLD_ACTIVE):
                self._hold_temperature = _as_float(
                    last.attributes.get(ATTR_HOLD_TEMPERATURE)
                )
            if last.attributes.get(ATTR_LAST_PRESET) in SETTABLE_PRESETS:
                self._last_preset = last.attributes[ATTR_LAST_PRESET]
            self._off_requested = bool(last.attributes.get(ATTR_OFF_REQUESTED))

        self.async_on_remove(
            async_track_state_change_event(
                self.hass, [self._homekit_id], self._homekit_changed
            )
        )
        self.async_on_remove(
            async_track_state_change_event(
                self.hass, [self._netatmo_id], self._netatmo_changed
            )
        )
        if self._humidity_id:
            self.async_on_remove(
                async_track_state_change_event(
                    self.hass, [self._humidity_id], self._source_changed
                )
            )
        if self._refresh_hours > 0:
            self.async_on_remove(
                async_track_time_interval(
                    self.hass,
                    self._periodic_refresh,
                    timedelta(hours=self._refresh_hours),
                )
            )
        self.async_on_remove(self._cancel_settle)
        self.async_on_remove(self._cancel_netatmo_queue)
        self.async_on_remove(self._cancel_accepted_timeout)
        self.async_on_remove(self._cancel_stuck_warning)

        # Catch up on anything that happened while Home Assistant was down.
        if self._hold_temperature is not None:
            self._schedule_settle()

    # -- source helpers ------------------------------------------------------

    @property
    def _homekit(self) -> State | None:
        return self.hass.states.get(self._homekit_id)

    @property
    def _netatmo(self) -> State | None:
        return self.hass.states.get(self._netatmo_id)

    def _is_off(self) -> bool:
        """Off for the user: HomeKit off, Netatmo off, or frost after Off here.

        After an off the Smarther may report itself on with a 7 °C setpoint,
        which is still its off.
        """
        if not _usable(self._homekit):
            return False
        if not self._homekit_on():
            return True
        if self._netatmo_preset(aliases=False) in NETATMO_OFF_PRESETS:
            return True
        return self._off_requested and self._frost_on_homekit()

    def _turned_on_elsewhere(self) -> bool:
        """After Off here, the thermostat clearly runs again (app, keypad)."""
        if "hvac" in self._sync.pending or self._frost_on_homekit():
            return False
        if self._netatmo_preset(aliases=False) in NETATMO_OFF_PRESETS:
            return False
        # Readings right after Off can still carry the old setpoint.
        return (
            self._off_since is None
            or (dt_util.utcnow() - self._off_since).total_seconds() > OFF_SETTLE_SECONDS
        )

    def _frost_on_homekit(self) -> bool:
        """HomeKit shows frost protection: off, or a frost-level setpoint."""
        if not _usable(self._homekit):
            return False
        target = self.native_target_temperature
        return not self._homekit_on() or (
            target is not None and target <= FROST_GUARD_TEMP
        )

    def _homekit_on(self) -> bool:
        state = self._homekit
        return _usable(state) and state.state != HVACMode.OFF

    def _netatmo_preset(self, aliases: bool = True) -> str | None:
        """Netatmo's preset; with `aliases`, other names mapped to ours."""
        state = self._netatmo
        if not _usable(state):
            return None
        preset = state.attributes.get(ATTR_PRESET_MODE)
        if aliases:
            return NETATMO_PRESET_ALIASES.get(preset, preset)
        return PRESET_SCHEDULE if preset == NETATMO_PRESET_HOME else preset

    # -- state ---------------------------------------------------------------

    @property
    def available(self) -> bool:
        """Available as long as the local HomeKit entity is."""
        return _usable(self._homekit)

    @callback
    def async_write_ha_state(self) -> None:
        """Check which commands are now confirmed before writing the state."""
        self._reconcile()
        super().async_write_ha_state()

    # -- sync ----------------------------------------------------------------

    @callback
    def _reconcile(self) -> None:
        """Drop the commands the sources now confirm."""
        pending = self._sync.pending
        if "temperature" in pending:
            target = self.native_target_temperature
            if target is not None and abs(target - pending["temperature"]) < TEMP_TOLERANCE:
                self._sync.forget("temperature")
        if "hvac" in pending and _usable(self._homekit):
            if pending["hvac"] == HVACMode.OFF:
                # The Smarther may come back "on" at 7 °C: that is off too.
                if self._frost_on_homekit():
                    self._sync.forget("hvac")
            elif self._homekit_on():
                self._sync.forget("hvac")
        # Only once the cloud accepted it: before that the old preset may match.
        accepted = self._sync.accepted.get("preset")
        preset = self._netatmo_preset()
        if preset is not None and accepted == preset:
            self._sync.forget("preset")
        self._sync.available = self.available
        self._sync.notify()
        if self._sync.synced:
            self._cancel_stuck_warning()
        elif self._unsub_stuck is None:
            self._unsub_stuck = async_call_later(
                self.hass, STUCK_WARNING_SECONDS, self._warn_stuck
            )

    @callback
    def _cancel_stuck_warning(self) -> None:
        if self._unsub_stuck is not None:
            self._unsub_stuck()
            self._unsub_stuck = None

    @callback
    def _warn_stuck(self, _now: Any) -> None:
        self._unsub_stuck = None
        if self._sync.synced:
            return
        _LOGGER.warning(
            "%s: still waiting for confirmation after %d minutes: %s "
            "(last command by %s; Netatmo preset %s, HomeKit setpoint %s)",
            self.entity_id,
            STUCK_WARNING_SECONDS // 60,
            {**self._sync.pending, **self._sync.accepted},
            self._last_by,
            self._netatmo_preset(aliases=False),
            self.native_target_temperature,
        )

    async def _log_command(self, what: str) -> None:
        """Debug-log a command with who sent it (a user, or an automation)."""
        context = self._context
        who = "an automation or script"
        if context is not None and context.user_id:
            user = await self.hass.auth.async_get_user(context.user_id)
            who = user.name if user and user.name else context.user_id
        self._last_by = who
        _LOGGER.debug("%s: %s, by %s", self.entity_id, what, who)

    @staticmethod
    def _expectation(service: str, data: dict[str, Any]) -> tuple[str, Any]:
        if service == SERVICE_SET_TEMPERATURE:
            return "temperature", float(data[ATTR_TEMPERATURE])
        if service == SERVICE_SET_HVAC_MODE:
            return "hvac", HVACMode.OFF if data["hvac_mode"] == HVACMode.OFF else HVACMode.HEAT
        return "preset", data["preset_mode"]

    async def _command(self, service: str, entity_id: str, **data: Any) -> None:
        """Send a HomeKit command and wait for HomeKit to report the value.

        A refused command stays pending (red) until a new one replaces it.
        """
        key, expected = self._expectation(service, data)
        self._sync.forget(key)
        if key == "temperature" or expected == HVACMode.OFF:
            # A new setpoint or Off makes a preset sent before moot: Netatmo
            # will report "manual" or "off", never that preset.
            self._sync.forget("preset")
        self._sync.pending[key] = expected
        try:
            await self._call(service, entity_id, **data)
        finally:
            self.async_write_ha_state()

    async def _netatmo_apply(self, preset_mode: str) -> None:
        """Send a preset to Netatmo; accepted once the cloud call succeeds."""
        _LOGGER.debug("%s: sending preset %s to Netatmo", self.entity_id, preset_mode)
        self._sync.forget("preset")
        self._sync.pending["preset"] = preset_mode
        try:
            await self._call(
                SERVICE_SET_PRESET_MODE, self._netatmo_id, preset_mode=preset_mode
            )
            if preset_mode == PRESET_SCHEDULE:
                # The preset only sets the home mode: a manual change on the
                # room (e.g. from HomeKit) survives it. Cancel that as well.
                await self._call(
                    NETATMO_SERVICE_CLEAR_TEMPERATURE_SETTING,
                    self._netatmo_id,
                    domain=NETATMO_DOMAIN,
                )
        except Exception:
            self.async_write_ha_state()
            raise
        self._sync.pending.pop("preset", None)
        self._sync.accepted["preset"] = preset_mode
        self._start_accepted_timeout(preset_mode)
        self.async_write_ha_state()

    @callback
    def _cancel_accepted_timeout(self) -> None:
        if self._unsub_accepted is not None:
            self._unsub_accepted()
            self._unsub_accepted = None

    @callback
    def _start_accepted_timeout(self, preset_mode: str) -> None:
        """Stop waiting for Netatmo to report an accepted preset after a while.

        If something changed the room meanwhile, Netatmo never reports it and
        the sync dot would stay orange forever.
        """
        self._cancel_accepted_timeout()

        @callback
        def _expired(_now: Any) -> None:
            self._unsub_accepted = None
            if self._sync.accepted.get("preset") == preset_mode:
                self._sync.forget("preset")
                self.async_write_ha_state()

        self._unsub_accepted = async_call_later(
            self.hass, ACCEPTED_TIMEOUT_SECONDS, _expired
        )

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Off (also as frost protection), Heat while holding, otherwise Auto."""
        if not _usable(self._homekit):
            return None
        if self._is_off():
            return HVACMode.OFF
        return HVACMode.HEAT if self._hold_temperature is not None else HVACMode.AUTO

    @property
    def hvac_action(self) -> HVACAction | None:
        """Heating or idle, as reported by HomeKit."""
        state = self._homekit
        if not _usable(state):
            return None
        if self._is_off():
            return HVACAction.OFF
        action = state.attributes.get(ATTR_HVAC_ACTION)
        return HVACAction.HEATING if action == HVACAction.HEATING else HVACAction.IDLE

    @property
    def native_current_temperature(self) -> float | None:
        """Measured temperature from HomeKit."""
        state = self._homekit
        if not _usable(state):
            return None
        return _as_float(state.attributes.get(ATTR_CURRENT_TEMPERATURE))

    @property
    def native_target_temperature(self) -> float | None:
        """Heating setpoint from HomeKit."""
        state = self._homekit
        if not _usable(state):
            return None
        return _as_float(state.attributes.get(ATTR_TEMPERATURE))

    @property
    def current_humidity(self) -> float | None:
        """Humidity from the optional sensor."""
        if not self._humidity_id:
            return None
        state = self.hass.states.get(self._humidity_id)
        return _as_float(state.state) if _usable(state) else None

    @property
    def min_temp(self) -> float:
        """Lower setpoint limit advertised by HomeKit."""
        state = self._homekit
        value = _as_float(state.attributes.get(ATTR_MIN_TEMP)) if state else None
        return value if value is not None else DEFAULT_MIN_TEMP

    @property
    def max_temp(self) -> float:
        """Upper setpoint limit advertised by HomeKit."""
        state = self._homekit
        value = _as_float(state.attributes.get(ATTR_MAX_TEMP)) if state else None
        return value if value is not None else DEFAULT_MAX_TEMP

    @property
    def preset_mode(self) -> str | None:
        """The preset just chosen until Netatmo confirms it, then Netatmo's.

        None while off: frost protection is the Off mode, not a preset.
        """
        for waiting in (self._sync.pending, self._sync.accepted):
            if "preset" in waiting:
                return waiting["preset"]
        if self._is_off():
            return None
        return self._netatmo_preset()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the hold, the active schedule and the source entities."""
        netatmo = self._netatmo
        return {
            ATTR_HOLD_ACTIVE: self._hold_temperature is not None,
            ATTR_HOLD_TEMPERATURE: self._hold_temperature,
            ATTR_LAST_PRESET: self._last_preset,
            ATTR_OFF_REQUESTED: self._off_requested,
            ATTR_SYNCED: self._sync.synced,
            ATTR_SYNC_STATE: self._sync.state,
            ATTR_PENDING: self._sync.waiting,
            NETATMO_ATTR_SELECTED_SCHEDULE: (
                netatmo.attributes.get(NETATMO_ATTR_SELECTED_SCHEDULE)
                if _usable(netatmo)
                else None
            ),
            "netatmo_available": _usable(netatmo),
            "homekit_entity": self._homekit_id,
            "netatmo_entity": self._netatmo_id,
        }

    # -- hold ----------------------------------------------------------------

    def _stop_hold(self, reason: str) -> None:
        if self._hold_temperature is not None:
            _LOGGER.debug(
                "%s: hold at %s° ended: %s", self.entity_id, self._hold_temperature, reason
            )
        self._hold_temperature = None
        self._cancel_settle()

    @callback
    def _cancel_settle(self) -> None:
        if self._unsub_settle is not None:
            self._unsub_settle()
            self._unsub_settle = None

    @callback
    def _schedule_settle(self) -> None:
        """Decide after Netatmo has had time to explain a setpoint change."""
        self._cancel_settle()
        self._unsub_settle = async_call_later(
            self.hass, HOLD_SETTLE_SECONDS, self._settle
        )

    async def _settle(self, _now: Any) -> None:
        self._unsub_settle = None
        if self._hold_temperature is None or not self._homekit_on():
            return
        target = self.native_target_temperature
        if target is None or target == self._hold_temperature:
            return
        if target <= FROST_GUARD_TEMP:
            # Frost protection was chosen somewhere else: never hold it.
            self._stop_hold(f"frost setpoint {target}° set elsewhere")
            self.async_write_ha_state()
        elif self._netatmo_preset() == PRESET_SCHEDULE:
            # The manual change expired and the schedule took over.
            await self._reapply_hold()
        else:
            # Changed on the thermostat or in the app (or Netatmo can't
            # tell us): respect the person and keep their value instead.
            self._hold_temperature = target
            self.async_write_ha_state()

    async def _reapply_hold(self) -> None:
        now = dt_util.utcnow()
        if (
            self._last_reapply is not None
            and (now - self._last_reapply).total_seconds() < HOLD_MIN_REAPPLY_SECONDS
        ):
            return
        self._last_reapply = now
        await self._command(
            SERVICE_SET_TEMPERATURE, self._homekit_id, temperature=self._hold_temperature
        )

    async def _periodic_refresh(self, _now: Any) -> None:
        """Re-send the held setpoint so the manual change never expires."""
        if self._hold_temperature is not None and self._homekit_on():
            await self._reapply_hold()

    # -- source events -------------------------------------------------------

    @callback
    def _source_changed(self, event: Event[EventStateChangedData]) -> None:
        self.async_write_ha_state()

    @callback
    def _homekit_changed(self, event: Event[EventStateChangedData]) -> None:
        if self._off_requested and self._turned_on_elsewhere():
            self._off_requested = False
        if self._hold_temperature is not None:
            if not self._homekit_on():
                # Turned off somewhere else: the hold no longer applies.
                if _usable(self._homekit):
                    self._stop_hold("HomeKit reports the thermostat off")
            elif self.native_target_temperature != self._hold_temperature:
                self._schedule_settle()
        self.async_write_ha_state()

    @callback
    def _netatmo_changed(self, event: Event[EventStateChangedData]) -> None:
        # Raw value: "off" must not be remembered as frost guard for Auto.
        preset = self._netatmo_preset(aliases=False)
        # Remember presets chosen in the app too, but not the schedule
        # fallback that a hold is fighting.
        if preset in SETTABLE_PRESETS and not (
            self._hold_temperature is not None and preset == PRESET_SCHEDULE
        ):
            self._last_preset = preset
        if self._hold_temperature is not None:
            if self._netatmo_preset() in HOLD_BREAKING_PRESETS:
                self._stop_hold(f"Netatmo reports preset {preset}")
            elif (
                self._netatmo_preset() == PRESET_SCHEDULE
                and self.native_target_temperature != self._hold_temperature
            ):
                self._schedule_settle()
        self.async_write_ha_state()

    # -- Netatmo command queue ----------------------------------------------

    @callback
    def _cancel_netatmo_queue(self) -> None:
        if self._unsub_netatmo is not None:
            self._unsub_netatmo()
            self._unsub_netatmo = None
        self._netatmo_pending = None
        # Superseded: an unconfirmed preset no longer matters.
        self._sync.forget("preset")

    async def _send_netatmo_preset(self, preset_mode: str) -> None:
        """Send now, or queue it if the previous command went out too recently.

        Only the latest queued preset is sent.
        """
        now = dt_util.utcnow()
        wait = (
            0.0
            if self._netatmo_last_sent is None
            else NETATMO_COMMAND_INTERVAL
            - (now - self._netatmo_last_sent).total_seconds()
        )
        if wait <= 0 and self._unsub_netatmo is None:
            self._netatmo_last_sent = now
            await self._netatmo_apply(preset_mode)
            return
        self._netatmo_pending = preset_mode
        self._sync.forget("preset")
        self._sync.pending["preset"] = preset_mode
        if self._unsub_netatmo is None:
            self._unsub_netatmo = async_call_later(
                self.hass, max(wait, 0.0), self._flush_netatmo
            )

    async def _flush_netatmo(self, _now: Any) -> None:
        self._unsub_netatmo = None
        preset_mode, self._netatmo_pending = self._netatmo_pending, None
        if preset_mode is None:
            return
        self._netatmo_last_sent = dt_util.utcnow()
        try:
            await self._netatmo_apply(preset_mode)
        except HomeAssistantError as err:
            _LOGGER.error("Queued Netatmo preset %s failed: %s", preset_mode, err)

    # -- commands ------------------------------------------------------------

    async def _call(
        self, service: str, entity_id: str, domain: str = CLIMATE_DOMAIN, **data: Any
    ) -> None:
        await self.hass.services.async_call(
            domain,
            service,
            {ATTR_ENTITY_ID: entity_id, **data},
            blocking=True,
            context=self._context,
        )

    async def _ensure_homekit_on(self) -> bool:
        """Turn the thermostat on if needed; return True if it was off."""
        if self._homekit_on():
            return False
        await self._command(
            SERVICE_SET_HVAC_MODE, self._homekit_id, hvac_mode=HVACMode.HEAT
        )
        return True

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set the setpoint locally through HomeKit.

        In Heat the new value becomes the held one. In Auto it is a normal
        manual change that expires as configured in the Netatmo app.
        """
        if (hvac_mode := kwargs.get("hvac_mode")) is not None:
            await self.async_set_hvac_mode(hvac_mode)
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is None:
            return
        await self._log_command(
            f"setpoint {temperature}° ({'hold' if self._hold_temperature is not None else 'manual change'})"
        )
        if self._hold_temperature is not None:
            self._hold_temperature = float(temperature)
            self._cancel_settle()
        await self._command(
            SERVICE_SET_TEMPERATURE, self._homekit_id, temperature=temperature
        )
        self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Auto (last preset, via Netatmo), Heat (hold) or Off (frost protection)."""
        await self._log_command(f"mode {hvac_mode}")
        if hvac_mode == HVACMode.OFF:
            self._stop_hold("Off chosen")
            self._cancel_netatmo_queue()
            self._off_requested = True
            self._off_since = dt_util.utcnow()
            await self._command(
                SERVICE_SET_HVAC_MODE, self._homekit_id, hvac_mode=HVACMode.OFF
            )
        elif hvac_mode == HVACMode.AUTO:
            if not _usable(self._netatmo):
                raise HomeAssistantError(
                    "Netatmo is unavailable: Auto needs the Netatmo cloud"
                )
            self._stop_hold("Auto chosen")
            self._off_requested = False
            await self._ensure_homekit_on()
            # Always re-send, so the thermostat gets the preset again.
            await self._send_netatmo_preset(self._last_preset)
        elif hvac_mode == HVACMode.HEAT:
            self._cancel_netatmo_queue()
            was_off = self._is_off()
            self._off_requested = False
            if await self._ensure_homekit_on():
                # Coming from off, HomeKit still reports the frost setpoint.
                await asyncio.sleep(TURN_ON_SETTLE_SECONDS)
            elif was_off and _usable(self._netatmo):
                # On at 7 °C is still frost protection: back to the schedule
                # first, then hold the setpoint it brings.
                await self._netatmo_apply(PRESET_SCHEDULE)
                await asyncio.sleep(TURN_ON_SETTLE_SECONDS)
            target = self.native_target_temperature
            if target is not None and target > FROST_GUARD_TEMP:
                self._hold_temperature = target
                # Turn the current value into a manual change.
                await self._command(
                    SERVICE_SET_TEMPERATURE, self._homekit_id, temperature=target
                )
        else:
            raise HomeAssistantError(f"Unsupported HVAC mode: {hvac_mode}")
        self.async_write_ha_state()

    async def async_turn_on(self) -> None:
        """Turn on (heat, keeping the current setpoint)."""
        await self.async_set_hvac_mode(HVACMode.HEAT)

    async def async_turn_off(self) -> None:
        """Turn off (frost protection)."""
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set a preset through Netatmo (needs the cloud). Ends any hold."""
        if not _usable(self._netatmo):
            raise HomeAssistantError(
                "Netatmo is unavailable: presets need the Netatmo cloud"
            )
        await self._log_command(f"preset {preset_mode}")
        self._stop_hold(f"preset {preset_mode} chosen")
        self._off_requested = False
        self._last_preset = preset_mode
        await self._ensure_homekit_on()
        await self._send_netatmo_preset(preset_mode)
        self.async_write_ha_state()
