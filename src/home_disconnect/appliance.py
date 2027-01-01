"""One appliance: its session, its entities, and keeping them in step.

After every connect and reconnect, the appliance's full state is read again
(`/ro/allDescriptionChanges`, then `/ro/allMandatoryValues`), so nothing that changed while
the connection was down stays stale. Only once that has worked is the appliance reported as
connected. If it fails after a reconnect, the connection is dropped and retried with backoff,
instead of showing the old values as if they were current.

While connected, the appliance's NOTIFY messages on `/ro/values` and `/ro/descriptionChange`
update the entities, and each changed entity's callbacks run once per message.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from .entities import (
    AccessError,
    DelayTooLongError,
    Entities,
    Execution,
    InvalidValueError,
    NoProgramSelectedError,
    ProgramDurationUnknownError,
    RemoteStartNotAllowedError,
)
from .errors import AlreadyConnectedError, HomeDisconnectError
from .keys import OptionKey, ProgramKey, SettingKey, StatusKey
from .messages import Action, Message, ResponseError
from .session import RECONNECT_MAX_DELAY, ConnectErrorCallback, ConnectionState, Session
from .transport import DEFAULT_HEARTBEAT

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping
    from datetime import datetime

    import aiohttp

    from .entities import (
        Command,
        Entity,
        Event,
        Option,
        Program,
        SelectedProgram,
        Setting,
        Status,
    )
    from .profile import DeviceProfile

_LOGGER = logging.getLogger(__name__)

_UPDATE_RESOURCES = ("/ro/values", "/ro/descriptionChange")
WS_CLOSE_NORMAL = 1000

CUSTOM_COLOR = "CustomColor"
# After a write, the appliance reports which ambient light settings it now offers in a
# descriptionChange (about 60 ms on a Siemens LC91KWW60/04, upstream #477).
AMBIENT_SETTINGS_TIMEOUT = 2.0
POWER_OFF_NAMES = ("Off", "MainsOff")
FAN_LEVELS = (
    OptionKey.COOKING_COMMON_HOOD_VENTING_LEVEL,
    OptionKey.COOKING_COMMON_HOOD_INTENSIVE_LEVEL,
)
# Roughly one broadcast cycle of the dryer in fork issue #384, which reports its active program
# as writable for a moment about every 30 seconds.
ACTIVE_PROGRAM_WINDOW = 35
_FINISH_IN_FALLBACK_CODES = (501, 541)
# ProcessStateNotCompliant: the combined finish-in write refused as well (fork issue #146).
_PROCESS_STATE_NOT_COMPLIANT = 541

type ConnectionCallback = Callable[[ConnectionState], Awaitable[None]]


class Appliance:
    """A Home Connect appliance on the local network."""

    def __init__(
        self,
        client_session: aiohttp.ClientSession,
        host: str,
        profile: DeviceProfile,
        psk64: str,
        iv64: str | None = None,
        *,
        app_name: str,
        app_id: str,
        on_connection_state: ConnectionCallback | None = None,
        on_connect_error: ConnectErrorCallback | None = None,
        reconnect: bool = True,
        reconnect_max_delay: float = RECONNECT_MAX_DELAY,
        port: int | None = None,
        heartbeat: float | None = DEFAULT_HEARTBEAT,
        info: dict[str, Any] | None = None,
    ) -> None:
        """Set up the appliance. Nothing connects until `connect()` or `start()`.

        `on_connect_error`, `reconnect` and `reconnect_max_delay` work as in `Session`.

        `heartbeat` is the WebSocket ping interval in seconds; `None` turns it off.
        `info` seeds `self.info` (e.g. values stored from an earlier connection); the
        appliance's `/ci/info` or `/iz/info` answer updates it on every connect.
        """
        self.profile = profile
        self.session = Session(
            client_session,
            host,
            psk64,
            iv64,
            app_name=app_name,
            app_id=app_id,
            on_message=self._on_message,
            on_state_change=self._on_session_state,
            on_connect_error=on_connect_error,
            reconnect=reconnect,
            reconnect_max_delay=reconnect_max_delay,
            port=port,
            heartbeat=heartbeat,
            name=(info or {}).get("vib"),
        )
        self.entities = Entities(profile, self.session.request)
        self._on_connection_state = on_connection_state
        self._connecting = False
        self.state = ConnectionState.DISCONNECTED
        self.info: dict[str, Any] = {
            key: value
            for key, value in (
                ("type", profile.info.type),
                ("brand", profile.info.brand),
                ("vib", profile.info.model),
            )
            if value is not None
        }
        self.info.update(info or {})

    def __repr__(self) -> str:
        """Show the model and state, for debugging."""
        return f"<Appliance {self.info.get('vib')} {self.state}>"

    @property
    def connected(self) -> bool:
        """Whether the appliance is connected and its state has been read."""
        return self.state is ConnectionState.CONNECTED

    @property
    def closed_cleanly(self) -> bool | None:
        """Whether the last connection ended with a normal WebSocket close (code 1000).

        `None` while connected and before any connection has closed. Washers and dryers close
        cleanly when they're switched off and turn their Wi-Fi off; other closes (a dropped
        network, a missed heartbeat) are faults.
        """
        if self.session.connected:
            return None
        code = self.session.close_code
        return None if code is None else code == WS_CLOSE_NORMAL

    # Shortcuts to the entities, with the names Home Connect Local uses.
    @property
    def status(self) -> dict[str, Status]:
        """Statuses by name."""
        return self.entities.status

    @property
    def settings(self) -> dict[str, Setting]:
        """Settings by name."""
        return self.entities.settings

    @property
    def events(self) -> dict[str, Event]:
        """Events by name."""
        return self.entities.events

    @property
    def commands(self) -> dict[str, Command]:
        """Commands by name."""
        return self.entities.commands

    @property
    def options(self) -> dict[str, Option]:
        """Options by name."""
        return self.entities.options

    @property
    def programs(self) -> dict[str, Program]:
        """Programs by name."""
        return self.entities.programs

    def group_ids(self, prefix: str) -> list[str]:
        """List the numbered groups under `prefix`; see `Entities.group_ids()`."""
        return self.entities.group_ids(prefix)

    @property
    def active_program(self) -> Program | None:
        """The program that's running, if any; the entity is `entities.active_program`."""
        root = self.entities.active_program
        return root.program if root is not None else None

    @property
    def selected_program(self) -> Program | None:
        """The selected program, if any; the entity is `entities.selected_program`."""
        root = self.entities.selected_program
        return root.program if root is not None else None

    async def start_program(
        self,
        program: Program | None = None,
        options: Mapping[Entity | str | int, Any] | None = None,
        *,
        include_current_options: bool = True,
        delay: int = 0,
    ) -> None:
        """Start a program (by default the selected one) with the right set of options.

        On appliances that want every option in a program write (`full_option_set`), that's
        the complete set; otherwise the options with a known value, except the start and finish
        delays, which can be left over from the previous program. `options` go on top (e.g.
        `{"BSH.Common.Option.FinishInRelative": 3600}` for a delayed start).
        `include_current_options=False` sends only `options` on appliances that don't need a
        full set (a hood's fan, for one, starts its venting program without them).

        `delay` (seconds) starts the program that much later, the way the appliance takes a
        delay: as `StartInRelative` where it has one, otherwise as `FinishInRelative` set to
        the program's duration plus the delay. Some appliances only accept a delay this way,
        as part of the start (fork issue #146). Raises `DelayTooLongError` when the result is
        above the option's maximum, and `ProgramDurationUnknownError` when a finish time is
        needed and the duration isn't known.

        Raises `RemoteStartNotAllowedError` when the appliance reports that remote start is off,
        instead of sending a start it would reject, and `NoProgramSelectedError` when no
        `program` is given and none is selected.
        """
        program = program or self.selected_program
        if program is None:
            msg = "No program is selected"
            raise NoProgramSelectedError(msg)
        remote_start = self.entities.get(StatusKey.BSH_COMMON_REMOTE_CONTROL_START_ALLOWED)
        if remote_start is not None and remote_start.value is False:
            msg = "Remote start is turned off on the appliance"
            raise RemoteStartNotAllowedError(msg)
        if delay:
            options = {**(options or {}), **self._delay_option(delay, options or {})}
        await self._start(program, options, include_current_options=include_current_options)

    async def _start(
        self,
        program: Program,
        options: Mapping[Entity | str | int, Any] | None,
        *,
        include_current_options: bool = True,
    ) -> None:
        """Start `program` with the option set it needs, without the remote start check.

        A hood's fan is controlled through program starts too, and its remote start status
        isn't known to gate that.
        """
        if program.full_option_set:
            current = program.full_option_values()
        elif include_current_options:
            current = program.start_option_values()
        else:
            current = {}
        await program.start(options, raw_options=current)

    def _delay_option(
        self, delay: int, options: Mapping[Entity | str | int, Any]
    ) -> dict[Entity | str | int, Any]:
        """Return the option that delays a start by `delay` seconds."""
        start_in = self.entities.get(OptionKey.BSH_COMMON_START_IN_RELATIVE)
        finish_in = self.entities.get(OptionKey.BSH_COMMON_FINISH_IN_RELATIVE)
        if start_in is not None:
            target, value = start_in, delay
        elif finish_in is not None:
            target, value = finish_in, self._program_duration(finish_in, options) + delay
        else:
            msg = "This appliance has no start delay"
            raise AccessError(msg)
        if target.max is not None and value > target.max:
            msg = f"{target.name} would be {value} s, above the maximum of {target.max} s"
            raise DelayTooLongError(msg, int(target.max))
        return {target: value}

    def _program_duration(
        self, finish_in: Entity, options: Mapping[Entity | str | int, Any]
    ) -> int:
        """Return the program's duration in seconds, for a finish time.

        `EstimatedTotalProgramTime` first: `FinishInRelative` may already hold a finish time set
        earlier, and adding the delay to it would count that twice. With a program selected,
        appliances that have both report the duration in each (a Siemens WM16XKH2EU washer,
        fork issue #146), so `FinishInRelative` is the fallback for appliances without the
        estimate. A value in `options` counts over the appliance's.
        """
        given = {option.uid: value for option, value in self.entities.resolve_options(options)}
        for source in (
            self.entities.get(OptionKey.BSH_COMMON_ESTIMATED_TOTAL_PROGRAM_TIME),
            finish_in,
        ):
            if source is None or source.available is False:
                continue
            duration = given.get(source.uid, source.value)
            if duration is not None:
                return int(duration)
        msg = "The program's duration isn't known, so a finish time can't be worked out"
        raise ProgramDurationUnknownError(msg)

    async def select_program(self, program: Program) -> None:
        """Select a program the way the appliance expects it.

        - Appliances whose selected program wants a full option set get the program with a
          complete option set. A select-only program is selected; otherwise it's started,
          because such appliances reject a bare select. Only the selected program's own flag
          counts here: a coffee maker that flags just its active program would otherwise brew
          on every selection.
        - Otherwise a program that can be selected is selected without options, so the
          appliance applies its own defaults instead of a value left over from another program
          that may be out of range for this one (fork issue #9).
        - A start-only program is started with its known option values.
        """
        root = self.entities.selected_program
        if root is not None and root.full_option_set:
            options = program.full_option_values()
            if program.execution is Execution.SELECT_ONLY:
                self._ensure_selectable(root)
                await program.select(raw_options=options)
            else:
                await program.start(raw_options=options)
        elif program.execution in (Execution.SELECT_ONLY, Execution.SELECT_AND_START):
            self._ensure_selectable(root)
            await program.select()
        elif program.execution is Execution.START_ONLY:
            await program.start(raw_options=program.start_option_values())
        else:
            msg = f"{program.name} can't be selected or started (execution {program.execution})"
            raise AccessError(msg)

    async def get_network_info(self) -> list[dict[str, Any]]:
        """Ask the appliance for its network details again (`/ni/info`).

        One item per interface, e.g. `{"interfaceID": 0, "type": "WiFi", "rssi": -58,
        "ipV4": {"ipAddress": ...}, ...}`. The handshake already reads it once
        (`session.network_info`); values like the WiFi signal only change on a new request.
        Raises `AccessError` for appliances without the `ni` service.
        """
        if "ni" not in self.session.service_versions:
            msg = "This appliance has no network information service"
            raise AccessError(msg)
        response = await self.session.request(Message("/ni/info"))
        self.session.network_info = response.data or []
        return self.session.network_info

    async def set_values(self, values: Mapping[Entity | str | int, Any]) -> None:
        """Write several values in one message, each converted and checked like `set_value()`.

        Entities can be given as entities, names or UIDs. Some appliances reject a write that
        combines certain values (a hood's ambient light refuses a power-on together with a
        color), so write those one at a time instead.
        """
        data: list[dict[str, Any]] = []
        for key, value in values.items():
            entity = self._entity_for(key)
            entity.ensure_writable()
            data.append({"uid": entity.uid, "value": entity.to_raw(value)})
        if data:
            await self.session.request(Message("/ro/values", Action.POST, data))

    @property
    def cloud_connection_allowed(self) -> bool | None:
        """Whether the appliance may connect to the Home Connect cloud (`None` if unknown)."""
        setting = self.entities.get(SettingKey.BSH_COMMON_ALLOW_BACKEND_CONNECTION)
        return None if setting is None else setting.value

    @property
    def cloud_connected(self) -> bool | None:
        """Whether the appliance is connected to the Home Connect cloud right now."""
        status = self.entities.get(StatusKey.BSH_COMMON_BACKEND_CONNECTED)
        return None if status is None else status.value

    async def set_cloud_connection(self, *, allowed: bool) -> None:
        """Allow or block the appliance's connection to the Home Connect cloud.

        This is the "disconnect" in home-disconnect: with `allowed=False` the appliance stops
        talking to BSH's servers, and the local connection keeps working. Raises
        `AccessError` on appliances without the `AllowBackendConnection` setting.
        """
        await self._entity_for(SettingKey.BSH_COMMON_ALLOW_BACKEND_CONNECTION).set_value(allowed)

    async def set_values_raw(self, values: Mapping[Entity | str | int, Any]) -> None:
        """Write several raw values in one message, without converting or checking them.

        For callers that already hold the appliance's raw values (e.g. a color as the
        appliance encodes it). Prefer `set_values()` otherwise.
        """
        data = [{"uid": self._entity_for(key).uid, "value": value} for key, value in values.items()]
        if data:
            await self.session.request(Message("/ro/values", Action.POST, data))

    async def set_datetime(self, when: datetime) -> None:
        """Set the appliance's clock (`BSH.Common.Setting.ApplianceDateTime`).

        Appliances without it have `BSH.Common.Setting.LocalTime` instead, which takes the same
        value. The appliance wants its local time as a naive ISO 8601 timestamp, so pass the
        local time; a time zone on `when` is dropped, not converted.
        """
        clock_name = SettingKey.BSH_COMMON_APPLIANCE_DATE_TIME
        if clock_name not in self.entities:
            # A NEFF C28MT23H0 oven, upstream PR #504
            clock_name = SettingKey.BSH_COMMON_LOCAL_TIME
        clock = self._entity_for(clock_name)
        await clock.set_value(when.replace(tzinfo=None, microsecond=0).isoformat())

    async def set_start_in(self, seconds: int) -> None:
        """Delay the selected program's start by `seconds` (`StartInRelative`)."""
        await self._entity_for(OptionKey.BSH_COMMON_START_IN_RELATIVE).set_value(seconds)

    async def set_finish_in(self, seconds: int) -> None:
        """Make the selected program finish in `seconds` (`FinishInRelative`).

        Some appliances refuse `FinishInRelative` on its own (a Siemens dryer, fork issue
        #384, answers 501 or 541) and only accept it together with the active program, while
        the active program is briefly writable. For those two codes this waits for that
        window (up to `ACTIVE_PROGRAM_WINDOW` seconds) and writes both in one message.

        Others refuse that too and only take the finish time as an option of the program
        start (a Siemens WM16XKH2EU washer, fork issue #146). As a last resort, when no window
        opens or the combined write is refused with 541, this starts the selected program
        with the finish time, so on those appliances the program starts (delayed).

        The fallback raises `NoProgramSelectedError` when no program is selected, and an
        `AccessError` when the appliance has no `ActiveProgram` to write the finish time with.
        """
        finish_in = self._entity_for(OptionKey.BSH_COMMON_FINISH_IN_RELATIVE)
        try:
            await finish_in.set_value(seconds)
        except ResponseError as err:
            if err.code not in _FINISH_IN_FALLBACK_CODES:
                raise
        else:
            return
        program = self.selected_program
        if program is None:
            msg = "No program is selected"
            raise NoProgramSelectedError(msg) from None
        root = self.entities.active_program
        if root is None:
            msg = "The appliance has no ActiveProgram to set the finish time with"
            raise AccessError(msg) from None
        try:
            async with asyncio.timeout(ACTIVE_PROGRAM_WINDOW):
                await root.wait_until_writable()
        except TimeoutError:
            msg = "The appliance didn't open a window to set the finish time"
            no_window = AccessError(msg)
            try:
                await self.start_program(program, {finish_in: seconds})
            except ResponseError:
                # The start doesn't need the window; if it's refused as well, the missing
                # window is the problem to report.
                raise no_window from None
            return
        try:
            await self.session.request(
                Message(
                    "/ro/values",
                    Action.POST,
                    [
                        {"uid": finish_in.uid, "value": finish_in.to_raw(seconds)},
                        {"uid": root.uid, "value": program.uid},
                    ],
                )
            )
        except ResponseError as err:
            if err.code != _PROCESS_STATE_NOT_COMPLIANT:
                raise
            await self.start_program(program, {finish_in: seconds})

    async def set_ambient_light(
        self,
        *,
        color: tuple[int, int, int] | None = None,
        brightness: int | None = None,
    ) -> None:
        """Turn the ambient light on, and set a custom color or the preset color's brightness.

        - `color` is the exact custom color to show, as (red, green, blue) from 0 to 255. Its
          brightness is part of the color: (128, 0, 0) is a dimmer red than (255, 0, 0). The
          light is switched to `CustomColor` if a preset color is selected.
        - `brightness` (`AmbientLightBrightness`, usually 1 to 100) dims a preset color.
        - Neither just turns the light on; the appliance restores its last color itself.

        What hoods need (upstream #477, a Siemens LC91KWW60/04): turning the light on is its
        own write, since a message that also carries a color is rejected. The color settings
        only become available once the light is on, and the custom color only once
        `CustomColor` is selected, so this waits briefly for each. If one never becomes
        available, the write raises `AccessError`.
        """
        if color is not None and brightness is not None:
            msg = "Pass a color or a brightness, not both: a custom color's brightness is in it"
            raise InvalidValueError(msg)
        enabled = self._entity_for(SettingKey.BSH_COMMON_AMBIENT_LIGHT_ENABLED)
        powered_on = enabled.value is not True
        if powered_on:
            await enabled.set_value(True)
        if brightness is not None:
            setting = self._entity_for(SettingKey.BSH_COMMON_AMBIENT_LIGHT_BRIGHTNESS)
            if powered_on:
                await _wait_for(lambda: _can_write(setting), [setting])
            await setting.set_value(brightness)
            return
        if color is not None:
            await self._set_ambient_color(color, powered_on=powered_on)

    async def _set_ambient_color(self, color: tuple[int, int, int], *, powered_on: bool) -> None:
        custom = self._entity_for(SettingKey.BSH_COMMON_AMBIENT_LIGHT_CUSTOM_COLOR)
        mode = self.entities.get(SettingKey.BSH_COMMON_AMBIENT_LIGHT_COLOR)
        watched = [custom] if mode is None else [custom, mode]

        def mode_to_switch() -> bool:
            return mode is not None and _can_write(mode) and mode.value != CUSTOM_COLOR

        if powered_on:
            await _wait_for(lambda: _can_write(custom) or mode_to_switch(), watched)
        if not _can_write(custom) and mode is not None and mode_to_switch():
            await mode.set_value(CUSTOM_COLOR)
            await _wait_for(lambda: _can_write(custom), watched)
        if any(not 0 <= channel <= 255 for channel in color):  # noqa: PLR2004
            msg = f"{color} isn't a color: each channel goes from 0 to 255"
            raise InvalidValueError(msg)
        values: dict[Entity | str | int, Any] = {custom: "#{:02x}{:02x}{:02x}".format(*color)}
        if mode is not None and mode.value != CUSTOM_COLOR:
            values[mode] = CUSTOM_COLOR
        await self.set_values(values)

    async def power_off(self) -> None:
        """Switch the appliance off (`PowerState`), to `Off` or else `MainsOff`.

        Only a state the appliance accepts is used: some declare more power states than their
        range lets you write. Raises `AccessError` when neither can be written. For a hood this
        is also the only way to stop the fan: it has no command to abort its program.
        """
        power = self._entity_for(SettingKey.BSH_COMMON_POWER_STATE)
        low, high = power.min, power.max
        writable = {
            name
            for raw, name in (power.enum or {}).items()
            if low is None or high is None or low <= raw <= high
        }
        off = next((name for name in POWER_OFF_NAMES if name in writable), None)
        if off is None:
            msg = f"{self.info.get('vib')} has no power state that switches it off"
            raise AccessError(msg)
        await power.set_value(off)

    def fan_program(self) -> Program:
        """Return the program a hood's fan runs in: the running one, else `Venting`."""
        program = self.active_program or self.programs.get(ProgramKey.COOKING_COMMON_HOOD_VENTING)
        if program is None:
            msg = "This appliance has no venting program"
            raise AccessError(msg)
        return program

    async def start_fan(self) -> None:
        """Start a hood's fan at the level the hood picks itself."""
        await self._start(self.fan_program(), None, include_current_options=False)

    async def set_fan_level(self, level: Entity | str | int, value: int | str) -> None:
        """Run a hood's fan at one stage.

        `level` is `VentingLevel` or `IntensiveLevel`, and `value` one of its stages (a name
        such as `"FanStage02"`, or the raw number). Only one of them runs at a time, so the
        other is sent as off (0). Only levels the program takes right now are sent.
        """
        program = self.fan_program()
        target = self._entity_for(level)
        levels = [option for option in program.writable_options() if option.name in FAN_LEVELS]
        if target not in levels:
            msg = f"{program.name} doesn't take {target.name} right now"
            raise AccessError(msg)
        options: dict[Entity | str | int, Any] = {
            option: 0 for option in levels if option.enum is None or 0 in option.enum
        }
        options[target] = value
        await self._start(program, options)

    async def set_boost(self, *, on: bool) -> None:
        """Turn a hood's boost on or off.

        Boost is started as the `Venting` program with both levels off and `Boost` on, and
        ended by starting `Venting` again without options. The hood ends boost by itself after
        its own timer.
        """
        venting = self.programs.get(ProgramKey.COOKING_COMMON_HOOD_VENTING)
        if venting is None:
            msg = "This appliance has no venting program"
            raise AccessError(msg)
        options: dict[Entity | str | int, Any] = {}
        if on:
            options = {
                self._entity_for(OptionKey.COOKING_COMMON_HOOD_VENTING_LEVEL): 0,
                self._entity_for(OptionKey.COOKING_COMMON_HOOD_BOOST): True,
            }
            intensive = self.entities.get(OptionKey.COOKING_COMMON_HOOD_INTENSIVE_LEVEL)
            if intensive is not None:
                options[intensive] = 0
        await venting.start(options)

    def _entity_for(self, key: Entity | str | int) -> Entity:
        if isinstance(key, int):
            entity = self.entities.by_uid.get(key)
        elif isinstance(key, str):
            entity = self.entities.get(key)
        else:
            entity = key
        if entity is None:
            msg = f"This appliance has no {key}"
            raise AccessError(msg)
        return entity

    @staticmethod
    def _ensure_selectable(root: SelectedProgram | None) -> None:
        if root is not None and root.locked:
            msg = (
                "The appliance isn't accepting a program selection right now (the selected "
                "program is read-only, e.g. while it's off or a delayed start is armed)"
            )
            raise AccessError(msg)

    async def connect(self) -> None:
        """Connect, run the handshake and read the appliance's full state.

        Raises when any of it fails; nothing is left connected in that case.
        """
        if self.state in (
            ConnectionState.CONNECTING,
            ConnectionState.CONNECTED,
            ConnectionState.RECONNECTING,
        ):
            msg = f"Appliance is already {self.state}"
            raise AlreadyConnectedError(msg)
        self._connecting = True
        await self._set_state(ConnectionState.CONNECTING)
        try:
            await self.session.connect()
            await self._refresh()
        except BaseException:
            await self.session.close()
            await self._set_state(ConnectionState.DISCONNECTED)
            raise
        finally:
            self._connecting = False
        await self._set_state(ConnectionState.CONNECTED)

    async def start(self) -> None:
        """Connect in the background and keep trying until it works. See `Session.start()`.

        The appliance's state is read once it connects, as after a reconnect.
        """
        await self.session.start()

    async def close(self) -> None:
        """Disconnect and stop reconnecting."""
        await self.session.close()
        await self._set_state(ConnectionState.CLOSED)

    def retry_now(self) -> None:
        """Reconnect now instead of waiting out the backoff. See `Session.retry_now()`."""
        self.session.retry_now()

    async def refresh(self) -> None:
        """Read the appliance's full state again."""
        await self._refresh()

    async def _refresh(self) -> None:
        self.info.update(self.session.device_info)
        # Access and availability first, so values land on up-to-date entities.
        for resource in ("/ro/allDescriptionChanges", "/ro/allMandatoryValues"):
            response = await self.session.request(Message(resource))
            await self._apply(response.data or [])

    async def _apply(self, items: Iterable[dict[str, Any]]) -> None:
        for changed in self.entities.apply(items):
            await changed.run_callbacks()

    async def _on_message(self, message: Message) -> None:
        if message.action is Action.NOTIFY and message.resource in _UPDATE_RESOURCES:
            await self._apply(message.data or [])
        else:
            _LOGGER.debug("Ignoring %s %s", message.action, message.resource)

    async def _on_session_state(self, state: ConnectionState) -> None:
        if self._connecting:
            # connect() reads the state and reports the result itself.
            return
        if state is ConnectionState.CONNECTED:
            try:
                await self._refresh()
            except (HomeDisconnectError, TimeoutError) as err:
                reason = (
                    f"error {err.code}" if isinstance(err, ResponseError) else type(err).__name__
                )
                _LOGGER.warning(
                    "Reconnected to %s but couldn't read its state (%s); retrying",
                    self.info.get("vib"),
                    reason,
                )
                # Not straight back in 5 s: a sleeping appliance can accept connections for hours
                # without answering.
                await self.session.drop(backoff=True)
                return
        await self._set_state(state)

    async def _set_state(self, state: ConnectionState) -> None:
        if state is self.state:
            return
        self.state = state
        if self._on_connection_state is not None:
            try:
                await self._on_connection_state(state)
            except Exception:
                _LOGGER.exception("Error in connection state callback for %s", state)

    def get(self, name: str) -> Entity | None:
        """Look up an entity by name."""
        return self.entities.get(name)

    def dump(self) -> dict[str, Any]:
        """Return the appliance's state, for diagnostics."""
        return {
            "info": self.info,
            "state": self.state,
            "service_versions": self.session.service_versions,
            **self.entities.dump(),
        }


def _can_write(entity: Entity) -> bool:
    """Whether the appliance currently takes a write to `entity`."""
    return entity.access is not None and entity.access.writable and entity.available is not False


async def _wait_for(condition: Callable[[], bool], entities: Iterable[Entity]) -> None:
    """Wait until `condition()` holds, checking whenever one of `entities` changes.

    Gives up quietly after `AMBIENT_SETTINGS_TIMEOUT`; the write that follows checks again.
    """
    if condition():
        return
    met = asyncio.Event()

    async def on_change(_: Entity) -> None:
        if condition():
            met.set()

    watched = list(entities)
    for entity in watched:
        entity.register_callback(on_change)
    try:
        async with asyncio.timeout(AMBIENT_SETTINGS_TIMEOUT):
            await met.wait()
    except TimeoutError:
        pass
    finally:
        for entity in watched:
            entity.unregister_callback(on_change)
