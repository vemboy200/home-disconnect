"""The appliance's features as live objects: current value, access, availability, writes.

Each feature of the profile (see `profile`) becomes an entity. The appliance keeps them up to
date through `/ro/values` (values) and `/ro/descriptionChange` (access, availability, range);
the layer that receives those messages calls `Entity.update()` and then `run_callbacks()`.

Values:

- The appliance sends JSON-typed values, so most need no conversion.
- Enums arrive as numbers; `value` gives the name, `value_raw` the number.
- Booleans (content type 1) can arrive as `0`/`1`; `value` is always a `bool`.
- The profile's own values (`default`, `min`, `max`, `initValue`) are strings in the XML and
  are parsed here: numbers, booleans and quoted strings become Python values.

Writes go through a `Requester` (normally `Session.request`): `/ro/values` for values,
`/ro/selectedProgram` and `/ro/activeProgram` for programs (see hcpy, MIT,
THIRD_PARTY_NOTICES.md, for both message formats).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from enum import StrEnum
from itertools import chain
from typing import TYPE_CHECKING, Any, ClassVar

from .errors import HomeDisconnectError
from .keys import CommandKey, OptionKey, StatusKey
from .messages import Action, Message
from .profile import FeatureKind

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Iterator

    from .profile import DeviceProfile, Feature, ProgramOption
    from .profile import Program as ProgramProfile

_LOGGER = logging.getLogger(__name__)

BOOLEAN_CONTENT_TYPE = 0x01

# Options that set when a program runs. Their last value can belong to the previous program
# (a washer kept a 3.5 h finish time after its program was changed on the appliance, upstream
# issue chris-mc1/homeconnect_local_hass#599), so a start only sends them when asked to.
DELAY_OPTION_NAMES = frozenset(
    {OptionKey.BSH_COMMON_START_IN_RELATIVE, OptionKey.BSH_COMMON_FINISH_IN_RELATIVE}
)

type Requester = Callable[[Message], Awaitable[Message]]
type EntityCallback = Callable[["Entity"], Awaitable[None]]


class AccessError(HomeDisconnectError):
    """The entity can't be written in its current access state."""


class NoProgramSelectedError(AccessError):
    """The call needs a selected program, and the appliance has none selected."""


class RemoteStartNotAllowedError(AccessError):
    """The appliance doesn't allow starting a program remotely right now.

    Remote start has to be turned on at the appliance, on many models for each start
    (`BSH.Common.Status.RemoteControlStartAllowed`).
    """


class InvalidValueError(HomeDisconnectError, ValueError):
    """A value isn't one the entity accepts."""


class DelayTooLongError(InvalidValueError):
    """A start delay ends later than the appliance allows.

    `maximum` is the longest value, in seconds, the appliance takes for the option the delay
    goes into (`StartInRelative`, or `FinishInRelative` with the program's duration).
    """

    def __init__(self, message: str, maximum: int) -> None:
        """Keep the maximum for the caller's own message."""
        super().__init__(message)
        self.maximum = maximum


class ProgramDurationUnknownError(HomeDisconnectError):
    """A start delay needs the program's duration, and the appliance hasn't reported it."""


class Access(StrEnum):
    """What can be done with an entity right now."""

    NONE = "none"
    READ = "read"
    # Read-only and fixed: the appliance doesn't change it at runtime (e.g. an oven cavity's
    # size and position, the temperature unit on some appliances).
    READ_STATIC = "readstatic"
    READ_WRITE = "readwrite"
    WRITE_ONLY = "writeonly"

    @classmethod
    def parse(cls, value: str | None) -> Access | None:
        """Parse the profile's or the appliance's spelling (`readWrite`, `READ`, ...)."""
        if value is None:
            return None
        try:
            return cls(value.lower())
        except ValueError:
            _LOGGER.debug("Unknown access %r", value)
            return None

    @property
    def readable(self) -> bool:
        """Whether the entity has a value to read."""
        return self in (Access.READ, Access.READ_STATIC, Access.READ_WRITE)

    @property
    def writable(self) -> bool:
        """Whether a write is allowed."""
        return self in (Access.READ_WRITE, Access.WRITE_ONLY)


class Execution(StrEnum):
    """How a program is run."""

    NONE = "none"
    SELECT_ONLY = "selectonly"
    START_ONLY = "startonly"
    SELECT_AND_START = "selectandstart"

    @classmethod
    def parse(cls, value: str | None) -> Execution | None:
        """Parse the profile's spelling (`selectAndStart`, ...)."""
        if value is None:
            return None
        try:
            return cls(value.lower())
        except ValueError:
            return None


def parse_profile_value(text: str | None) -> Any:  # noqa: ANN401 - the type depends on the feature
    """Turn a value from the profile XML into a Python value.

    `"12"` -> 12, `"0.5"` -> 0.5, `"false"` -> False, `'"RNA"'` -> "RNA", and anything that
    isn't JSON (like `NA`) stays the string it is.
    """
    if text is None:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _parse_bool(value: Any) -> bool | None:  # noqa: ANN401
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "on")
    return None


class Entity:
    """One feature of the appliance with its live state."""

    # Whether the appliance locks this kind of entity read-only (instead of hiding it) while it
    # can't be changed, e.g. options while a program runs or the selected program while a
    # delayed start is armed. The official app shows those as visible but disabled.
    lockable: ClassVar[bool] = False

    def __init__(self, feature: Feature, requester: Requester) -> None:
        """Start from the profile's values; the appliance's messages update them."""
        self.feature = feature
        self.uid = feature.uid
        self.name = feature.name
        self._requester = requester
        self._callbacks: list[EntityCallback] = []
        self.access = Access.parse(feature.access)
        self.available = feature.available
        self.min = parse_profile_value(feature.min)
        self.max = parse_profile_value(feature.max)
        self.step = parse_profile_value(feature.step)
        self.default = parse_profile_value(feature.default)
        self.enum: dict[int, str] | None = (
            dict(feature.enumeration.values) if feature.enumeration else None
        )
        self._reverse_enum = {name: value for value, name in (self.enum or {}).items()}
        self.value_raw: Any = parse_profile_value(feature.init_value)
        self._value_shadow: Any = None

    def __repr__(self) -> str:
        """Show the name and state, for debugging."""
        return f"<{type(self).__name__} {self.name} value={self.value!r} access={self.access}>"

    @property
    def value(self) -> Any:  # noqa: ANN401 - the type depends on the feature
        """The current value: an enum's name, a bool for booleans, else the raw value."""
        return self._convert(self.value_raw)

    def _convert(self, raw: Any) -> Any:  # noqa: ANN401
        if raw is None:
            return None
        if self.enum is not None:
            try:
                return self.enum.get(int(raw))
            except (TypeError, ValueError):
                return None
        if self.feature.content_type == BOOLEAN_CONTENT_TYPE:
            return _parse_bool(raw)
        return raw

    def update(self, data: Mapping[str, Any]) -> bool:
        """Apply one item of `/ro/values` or `/ro/descriptionChange`. Returns whether it changed."""
        before = self._state()
        if "value" in data:
            self.value_raw = data["value"]
            self._value_shadow = data["value"]
        if "access" in data:
            self.access = Access.parse(data["access"])
        if "available" in data:
            self.available = _parse_bool(data["available"])
        if "min" in data:
            self.min = data["min"]
        if "max" in data:
            self.max = data["max"]
        if "stepSize" in data:
            self.step = data["stepSize"]
        if "default" in data:
            self.default = data["default"]
        return self._state() != before

    def _state(self) -> tuple[Any, ...]:
        return (self.value_raw, self.access, self.available, self.min, self.max, self.step,
                self.default)  # fmt: skip

    def register_callback(self, callback: EntityCallback) -> None:
        """Call `callback(entity)` after every change."""
        self._callbacks.append(callback)

    def unregister_callback(self, callback: EntityCallback) -> None:
        """Stop calling `callback`."""
        if callback in self._callbacks:
            self._callbacks.remove(callback)

    async def run_callbacks(self) -> None:
        """Call every registered callback. One that raises doesn't stop the others."""
        for callback in list(self._callbacks):
            try:
                await callback(self)
            except Exception:
                _LOGGER.exception("Error in callback for %s", self.name)

    def to_raw(self, value: Any) -> Any:  # noqa: ANN401
        """Convert a value (an enum name, a bool, a number) into what the appliance expects."""
        if self.enum is not None:
            if isinstance(value, str) and value in self._reverse_enum:
                return self._reverse_enum[value]
            if isinstance(value, int) and not isinstance(value, bool) and value in self.enum:
                return value
            msg = f"{value!r} isn't one of {list(self._reverse_enum)} for {self.name}"
            raise InvalidValueError(msg)
        if self.feature.content_type == BOOLEAN_CONTENT_TYPE:
            if not isinstance(value, bool):
                msg = f"{self.name} takes true or false, not {value!r}"
                raise InvalidValueError(msg)
            return value
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            self._check_range(value)
        return value

    def _check_range(self, value: float) -> None:
        low, high = self.min, self.max
        if isinstance(low, (int, float)) and value < low:
            msg = f"{value} is below the minimum {low} of {self.name}"
            raise InvalidValueError(msg)
        if isinstance(high, (int, float)) and value > high:
            msg = f"{value} is above the maximum {high} of {self.name}"
            raise InvalidValueError(msg)

    @property
    def locked(self) -> bool:
        """Whether the entity is locked read-only right now (lockable and access `READ`).

        `READ` means "readable, just not writable right now"; `NONE` means "doesn't apply at
        the moment", which isn't a lock.
        """
        return self.lockable and self.access is Access.READ

    def ensure_writable(self) -> None:
        """Raise `AccessError` unless the entity can be written right now."""
        if self.access is None or not self.access.writable:
            msg = f"{self.name} isn't writable (access {self.access})"
            raise AccessError(msg)
        if self.available is False:
            msg = f"{self.name} isn't available right now"
            raise AccessError(msg)

    async def wait_until_writable(self) -> None:
        """Wait until the appliance reports the entity writable.

        Some appliances only open short write windows: a dryer's active program, for one,
        flips to read-write for a moment roughly every 30 seconds. There's no timeout here;
        wrap the call in `asyncio.timeout`.
        """
        if self.access is not None and self.access.writable:
            return
        writable = asyncio.Event()

        async def on_change(_: Entity) -> None:
            if self.access is not None and self.access.writable:
                writable.set()

        self.register_callback(on_change)
        try:
            await writable.wait()
        finally:
            self.unregister_callback(on_change)

    async def set_value(self, value: Any) -> None:  # noqa: ANN401
        """Write a value (an enum name, a bool, a number) after checking access and range."""
        self.ensure_writable()
        await self.set_value_raw(self.to_raw(value))

    async def set_value_raw(self, value: Any) -> None:  # noqa: ANN401
        """Write a raw value without any checks."""
        await self._requester(
            Message("/ro/values", Action.POST, [{"uid": self.uid, "value": value}])
        )
        self._value_shadow = value

    @property
    def value_shadow(self) -> Any:  # noqa: ANN401 - the type depends on the feature
        """The last raw value the appliance reported or that was written successfully.

        Appliances don't always report a value back after a write (options often don't while
        no program runs), so `value_raw` can stay behind. This is the value to send again,
        e.g. when starting a program with the current options.
        """
        return self._value_shadow

    def dump(self) -> dict[str, Any]:
        """Return the entity's state, for diagnostics."""
        return {
            "uid": self.uid,
            "name": self.name,
            "type": type(self).__name__,
            "value": self.value,
            "value_raw": self.value_raw,
            "value_shadow": self.value_shadow,
            "access": self.access,
            "available": self.available,
            "min": self.min,
            "max": self.max,
            "step": self.step,
            "default": self.default,
            "enum": self.enum,
        }


class Status(Entity):
    """A read-only state reported by the appliance, like the door state."""


class Setting(Entity):
    """An appliance setting, like the power state or child lock."""

    lockable = True


class Event(Entity):
    """An event, like "salt nearly empty". Its value is usually Off/Present/Confirmed."""

    def __init__(self, feature: Feature, requester: Requester, entities: Entities) -> None:
        """Keep the other entities, to find the acknowledge/reject commands."""
        super().__init__(feature, requester)
        self._entities = entities
        # Profiles give events no access attribute; they're read-only states. A
        # /ro/descriptionChange can still change it.
        if self.access is None:
            self.access = Access.READ

    async def acknowledge(self) -> None:
        """Acknowledge the event on the appliance, as its panel or the app would."""
        await self._run_event_command(CommandKey.BSH_COMMON_ACKNOWLEDGE_EVENT)

    async def reject(self) -> None:
        """Reject the event, for events that ask for a decision."""
        await self._run_event_command(CommandKey.BSH_COMMON_REJECT_EVENT)

    async def _run_event_command(self, name: str) -> None:
        command = self._entities.get(name)
        if not isinstance(command, Command):
            msg = f"This appliance has no {name}"
            raise AccessError(msg)
        await command.execute(value=self.uid)

    @property
    def level(self) -> str | None:
        """How serious the event is (`hint`, `warning`, `alert`, `critical`)."""
        return self.feature.extra.get("level")

    @property
    def handling(self) -> str | None:
        """What the user is expected to do (`none`, `acknowledge`, `decision`)."""
        return self.feature.extra.get("handling")


class Command(Entity):
    """A command, like "abort program"."""

    async def execute(self, *, value: Any = True) -> None:  # noqa: ANN401
        """Trigger the command. Most commands take `True`."""
        await self.set_value(value)


class Option(Entity):
    """An option a program can take, like the duration or the temperature."""

    lockable = True


class Program:
    """A program the appliance can run."""

    def __init__(self, program: ProgramProfile, requester: Requester, entities: Entities) -> None:
        """Set up from the profile; availability updates through `update()`."""
        self.profile = program
        self.uid = program.uid
        self.name = program.name
        self.available = program.available
        # Profiles leave execution out on some appliances (every program of the dishwashers
        # seen so far); those programs are selected and started like selectAndStart ones.
        self.execution = Execution.parse(program.execution) or Execution.SELECT_AND_START
        self._requester = requester
        self._entities = entities
        self._callbacks: list[EntityCallback] = []

    def __repr__(self) -> str:
        """Show the name, for debugging."""
        return f"<Program {self.name} available={self.available}>"

    @property
    def full_option_set(self) -> bool:
        """Whether starting or selecting this program must send every option.

        A `fullOptionSet` flag on the program itself wins; otherwise the appliance-wide flag
        from the selected or active program applies.
        """
        own = _parse_bool(self.profile.extra.get("fullOptionSet"))
        if own is not None:
            return own
        return self._entities.full_option_set

    @property
    def option_settings(self) -> tuple[ProgramOption, ...]:
        """The options this program takes, with its own access, range and default."""
        return self.profile.options

    @property
    def options(self) -> list[Option]:
        """The option entities this program takes."""
        return [
            option
            for setting in self.profile.options
            if isinstance(option := self._entities.by_uid.get(setting.uid), Option)
        ]

    def update(self, data: Mapping[str, Any]) -> bool:
        """Apply a `/ro/descriptionChange` item for this program. Returns whether it changed."""
        before = (self.available, self.execution)
        if "available" in data:
            self.available = _parse_bool(data["available"])
        if "execution" in data:
            self.execution = Execution.parse(data["execution"]) or self.execution
        return (self.available, self.execution) != before

    def register_callback(self, callback: EntityCallback) -> None:
        """Call `callback(program)` after every change."""
        self._callbacks.append(callback)

    def unregister_callback(self, callback: EntityCallback) -> None:
        """Stop calling `callback`."""
        if callback in self._callbacks:
            self._callbacks.remove(callback)

    async def run_callbacks(self) -> None:
        """Call every registered callback."""
        for callback in list(self._callbacks):
            try:
                await callback(self)  # type: ignore[arg-type]
            except Exception:
                _LOGGER.exception("Error in callback for %s", self.name)

    def _payload(
        self,
        options: Mapping[Entity | str | int, Any] | None,
        raw_options: Mapping[int, Any] | None = None,
    ) -> list[dict[str, Any]]:
        item: dict[str, Any] = {"program": self.uid}
        if options is not None or raw_options is not None:
            values = dict(raw_options or {})
            for option, value in self._entities.resolve_options(options or {}):
                values[option.uid] = option.to_raw(value)
            item["options"] = [{"uid": uid, "value": value} for uid, value in values.items()]
        return [item]

    async def select(
        self,
        options: Mapping[Entity | str | int, Any] | None = None,
        *,
        raw_options: Mapping[int, Any] | None = None,
    ) -> None:
        """Select this program with exactly the given options (none if `None`).

        `options` values are converted and checked; `raw_options` ({uid: raw value}) are sent
        as they are, underneath `options`. `Appliance.select_program()` picks the options for
        you.
        """
        message = Message("/ro/selectedProgram", Action.POST, self._payload(options, raw_options))
        await self._requester(message)

    async def start(
        self,
        options: Mapping[Entity | str | int, Any] | None = None,
        *,
        raw_options: Mapping[int, Any] | None = None,
    ) -> None:
        """Start this program with exactly the given options (none if `None`).

        Like `select()`. `Appliance.start_program()` picks the options for you.
        """
        message = Message("/ro/activeProgram", Action.POST, self._payload(options, raw_options))
        await self._requester(message)

    def writable_options(self) -> list[Option]:
        """Return the options that may go into a write of this program right now.

        Leaves out options that aren't read-write, that the appliance doesn't offer at the
        moment (a coffee maker lists DisplayName on every beverage but never offers it, and
        sending any value rejects the whole write), and a meat probe setpoint while no probe is
        plugged in (which also rejects the whole write). An option this program itself lists as
        read-only is left out too, even when other programs can write it: a hood's Automatic
        program lists the fan level read-only, and a start that sets it gets a 400.
        """
        program_access = {s.uid: Access.parse(s.access) for s in self.profile.options}
        return [
            option
            for option in self.options
            if option.access is Access.READ_WRITE
            and program_access.get(option.uid) in (None, Access.READ_WRITE)
            and option.available is not False
            and not self._entities.is_unplugged_probe(option)
        ]

    def _in_program_range(self, option: Option, value: Any) -> bool:  # noqa: ANN401
        """Whether a value fits this program's own range for the option, when it has one.

        A shared option can allow different values per program; a value left over from another
        program can be out of range here, and the appliance rejects the whole write.
        """
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return True
        setting = next((s for s in self.profile.options if s.uid == option.uid), None)
        if setting is None:
            return True
        low, high = parse_profile_value(setting.min), parse_profile_value(setting.max)
        if isinstance(low, (int, float)) and value < low:
            return False
        return not (isinstance(high, (int, float)) and value > high)

    def known_option_values(self) -> dict[int, Any]:
        """Return the writable options' last known raw values, for a program write.

        Options without a known value are left out: sent as `null`, the appliance rejects the
        whole write. So are values outside this program's own range for the option.
        """
        values: dict[int, Any] = {}
        for option in self.writable_options():
            value = option.value_shadow
            if value is not None and self._in_program_range(option, value):
                values[option.uid] = value
        return values

    def start_option_values(self) -> dict[int, Any]:
        """Return the known values to send with a start, without the start and finish delays.

        A delay's last value can be left over from the previous program and would start this
        one delayed; delays go into a start only when given as options. Appliances that want a
        full option set get `full_option_values()` instead, which keeps them.
        """
        return {
            uid: value
            for uid, value in self.known_option_values().items()
            if self._entities.by_uid[uid].name not in DELAY_OPTION_NAMES
        }

    def full_option_values(self) -> dict[int, Any]:
        """Return a complete option set, for appliances that want every option in a program write.

        Starts from the known values, then fills the gaps with this program's own default for
        the option, then the option's own default, then its minimum. Options with none of those
        are left out rather than sent as `null`.
        """
        values = self.known_option_values()
        defaults = {s.uid: parse_profile_value(s.default) for s in self.profile.options}
        for option in self.writable_options():
            if option.uid in values:
                continue
            default = defaults.get(option.uid)
            if default is None:
                default = option.default
            if default is not None and self._in_program_range(option, default):
                values[option.uid] = default
            elif isinstance(option.min, (int, float)) and not isinstance(option.min, bool):
                values[option.uid] = int(option.min)
        return values


class _ProgramRoot(Entity):
    """The active or selected program. Its raw value is a program's UID."""

    def __init__(self, feature: Feature, requester: Requester, entities: Entities) -> None:
        super().__init__(feature, requester)
        self._entities = entities

    @property
    def program(self) -> Program | None:
        """The program this points to, or `None`."""
        raw = self.value_raw
        if raw is None or isinstance(raw, bool):
            return None
        try:
            return self._entities.programs_by_uid.get(int(raw))
        except (TypeError, ValueError):
            return None

    @property
    def value(self) -> str | None:
        """The program's name."""
        program = self.program
        return program.name if program else None

    @property
    def full_option_set(self) -> bool:
        """Whether the appliance wants every option sent with the program (from the profile)."""
        return _parse_bool(self.feature.extra.get("fullOptionSet")) is True


class ActiveProgram(_ProgramRoot):
    """The program that's running."""


class SelectedProgram(_ProgramRoot):
    """The program that's selected but not (yet) running."""

    # Locked while e.g. a delayed start is armed (fork issue #59).
    lockable = True


_ENTITY_CLASSES: dict[FeatureKind, type[Entity]] = {
    FeatureKind.STATUS: Status,
    FeatureKind.SETTING: Setting,
    FeatureKind.COMMAND: Command,
    FeatureKind.OPTION: Option,
}


# Keys of a program scoped option change that aren't applied again when the program is
# selected later: the identifiers, and the value, which was only true when it was sent.
_NOT_REMEMBERED = frozenset({"uid", "parentUID", "value"})


class Entities(Mapping[str, Entity]):
    """Every entity and program of one appliance: a read-only mapping of name to entity.

    `entities["BSH.Common.Status.DoorState"]`, `name in entities`, `entities.get(name)`,
    and iterating gives the names, like a dict. `by_uid` has the same entities by UID, and
    `programs` / `programs_by_uid` the programs.
    """

    def __init__(self, profile: DeviceProfile, requester: Requester) -> None:
        """Create the entities for a profile. `requester` sends the writes."""
        self.by_uid: dict[int, Entity] = {}
        self.by_name: dict[str, Entity] = {}
        self.programs_by_uid: dict[int, Program] = {}
        self.programs: dict[str, Program] = {}
        self.active_program: ActiveProgram | None = None
        self.selected_program: SelectedProgram | None = None
        # Option description changes scoped to a program (parentUID), by program and option
        # UID. See apply().
        self._program_option_changes: dict[int, dict[int, dict[str, Any]]] = {}
        for feature in profile.features.values():
            entity: Entity
            if feature.kind is FeatureKind.EVENT:
                entity = Event(feature, requester, self)
            elif feature.kind is FeatureKind.ACTIVE_PROGRAM:
                entity = self.active_program = ActiveProgram(feature, requester, self)
            elif feature.kind is FeatureKind.SELECTED_PROGRAM:
                entity = self.selected_program = SelectedProgram(feature, requester, self)
            else:
                entity = _ENTITY_CLASSES[feature.kind](feature, requester)
            self.by_uid[entity.uid] = entity
            self.by_name[entity.name] = entity
        for program_profile in profile.programs.values():
            program = Program(program_profile, requester, self)
            self.programs_by_uid[program.uid] = program
            self.programs[program.name] = program

    def __iter__(self) -> Iterator[str]:
        """Iterate over the entities' names (programs not included)."""
        return iter(self.by_name)

    def __len__(self) -> int:
        """Count the entities."""
        return len(self.by_name)

    def __getitem__(self, name: str) -> Entity:
        """Look up an entity by name."""
        return self.by_name[name]

    def _of_type[T: Entity](self, kind: type[T]) -> dict[str, T]:
        return {e.name: e for e in self.by_uid.values() if isinstance(e, kind)}

    @property
    def status(self) -> dict[str, Status]:
        """Statuses by name."""
        return self._of_type(Status)

    @property
    def settings(self) -> dict[str, Setting]:
        """Settings by name."""
        return self._of_type(Setting)

    @property
    def events(self) -> dict[str, Event]:
        """Events by name."""
        return self._of_type(Event)

    @property
    def commands(self) -> dict[str, Command]:
        """Commands by name."""
        return self._of_type(Command)

    @property
    def options(self) -> dict[str, Option]:
        """Options by name."""
        return self._of_type(Option)

    def group_ids(self, prefix: str) -> list[str]:
        """List the numbered groups under `prefix`, such as an oven's cavities or a hob's zones.

        A group is every entity or program named `{prefix}.{number}` or `{prefix}.{number}.…`,
        so on a double oven `group_ids("Cooking.Oven.Status.Cavity")` gives `["001", "002"]`.
        The IDs are sorted and kept as the appliance writes them, leading zeros included.
        Appliances don't always have the same groups under every prefix (an oven can report a
        cavity's status without any of its settings), so ask for the prefix you need.
        """
        start = f"{prefix}."
        ids: set[str] = set()
        for name in chain(self.by_name, self.programs):
            if name.startswith(start):
                group = name[len(start) :].partition(".")[0]
                if group.isdigit():
                    ids.add(group)
        return sorted(ids)

    @property
    def full_option_set(self) -> bool:
        """Whether the appliance wants every option sent with a program.

        True when either the selected or the active program says so: appliances don't always
        put the flag on both.
        """
        return any(
            root is not None and root.full_option_set
            for root in (self.selected_program, self.active_program)
        )

    def is_unplugged_probe(self, option: Option) -> bool:
        """Whether an option is a meat probe setpoint while no probe is plugged in."""
        if "MeatProbeTemperature" not in option.name:
            return False
        plugged = self.by_name.get(StatusKey.COOKING_OVEN_MEATPROBE_PLUGGED)
        return plugged is None or plugged.value is not True

    def resolve_options(
        self, options: Mapping[Entity | str | int, Any]
    ) -> Iterable[tuple[Option, Any]]:
        """Turn `{option, name or UID: value}` into `(Option, value)` pairs."""
        for key, value in options.items():
            option: Entity | None
            if isinstance(key, Entity):
                option = key
            elif isinstance(key, int):
                option = self.by_uid.get(key)
            else:
                option = self.by_name.get(key)
            if not isinstance(option, Option):
                msg = f"{key!r} isn't an option of this appliance"
                raise InvalidValueError(msg)
            yield option, value

    def apply(self, items: Iterable[Mapping[str, Any]]) -> list[Entity | Program]:
        """Apply `/ro/values` or `/ro/descriptionChange` items. Returns what changed.

        Items for UIDs the profile doesn't know are skipped.

        An option's description change can be scoped to a program: its `parentUID` is that
        program's UID. It's only applied while that program is selected or active, otherwise
        e.g. a change for an unused favorite would make the option read-only or unavailable for
        every program. Its access, availability and range are remembered and applied when the
        program is selected or started later (`/ro/allDescriptionChanges` comes before
        `/ro/allMandatoryValues`, so the selected program isn't known yet when they arrive).
        """
        changed: list[Entity | Program] = []
        for item in items:
            try:
                uid = int(item["uid"])
            except (KeyError, TypeError, ValueError):
                _LOGGER.debug("Skipping an item without a valid uid: %s", item)
                continue
            target: Entity | Program | None = self.by_uid.get(uid) or self.programs_by_uid.get(uid)
            if target is None:
                _LOGGER.debug("Ignoring data for UID %s: it isn't in the appliance's profile", uid)
                continue
            if not self._apply_now(target, item):
                continue
            relevant_before = self._relevant_programs()
            if target.update(item) and target not in changed:
                changed.append(target)
            if isinstance(target, _ProgramRoot):
                for restored in self._restore_program_scope(target, relevant_before):
                    if restored not in changed:
                        changed.append(restored)
        return changed

    def _program_scope(self, target: Entity | Program, item: Mapping[str, Any]) -> int | None:
        """Return the UID of the program an option's change is scoped to, or `None`.

        Appliances also use other parents (an oven's cavity, for example); those aren't
        program scoped.
        """
        if not isinstance(target, Option):
            return None
        try:
            parent = int(item.get("parentUID") or 0)
        except (TypeError, ValueError):
            return None
        return parent if parent in self.programs_by_uid else None

    def _relevant_programs(self) -> set[int]:
        """Return the UIDs of the selected and the active program."""
        return {
            root.program.uid
            for root in (self.selected_program, self.active_program)
            if root is not None and root.program is not None
        }

    def _apply_now(self, target: Entity | Program, item: Mapping[str, Any]) -> bool:
        """Remember a program scoped option change; return whether to apply it now."""
        program_uid = self._program_scope(target, item)
        if program_uid is None:
            return True
        description = {k: v for k, v in item.items() if k not in _NOT_REMEMBERED}
        if description:
            changes = self._program_option_changes.setdefault(program_uid, {})
            changes.setdefault(target.uid, {}).update(description)
        if program_uid in self._relevant_programs():
            return True
        _LOGGER.debug("Not applying a change of %s for program %s", target.name, program_uid)
        return False

    def _restore_program_scope(self, root: _ProgramRoot, relevant_before: set[int]) -> list[Entity]:
        """Apply the remembered option changes of the program `root` now points to.

        Only when it wasn't selected or active yet: its changes already apply otherwise, and
        applying them again would undo anything newer, like a change without a program scope.
        """
        program = root.program
        if program is None or program.uid in relevant_before:
            return []
        restored: list[Entity] = []
        for uid, description in self._program_option_changes.get(program.uid, {}).items():
            option = self.by_uid[uid]
            if option.update(description):
                restored.append(option)
        return restored

    def dump(self) -> dict[str, Any]:
        """Every entity's and program's state, for diagnostics."""
        return {
            "entities": {e.name: e.dump() for e in self.by_uid.values()},
            "programs": {
                p.name: {"uid": p.uid, "available": p.available, "execution": p.execution}
                for p in self.programs_by_uid.values()
            },
        }
