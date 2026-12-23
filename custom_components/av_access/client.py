"""Client for the Telnet protocol of an AV Access HDMI matrix.

The matrix exposes a line based protocol on its Telnet port. Every command is
answered on the same connection, which the matrix closes afterwards, so one
connection per command is used. All communication with a matrix passes through
a single gate, which sends one command at a time and lets the commands of the
user go first.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import IntEnum
import heapq
import itertools
import logging
import re
from typing import Any, NamedTuple, TypedDict

from .const import (
    CLOSE_TIMEOUT,
    CONNECT_TIMEOUT,
    CONNECTION_RETRIES,
    CONNECTION_RETRY_DELAY,
    DEFAULT_INPUT_COUNT,
    DEFAULT_OUTPUT_COUNT,
    DISCARDED_COMMAND_RETRIES,
    GREETING_TIMEOUT,
    IDLE_TIMEOUT,
    MANUFACTURER,
    POLL_YIELD_TIMEOUT,
    READ_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)

COMMAND_VERSION = "GET VER"
COMMAND_IP_ADDRESS = "GET IPADDR"
COMMAND_IP_MODE = "GET IP MODE"
COMMAND_ROUTING_ALL = "GET MP all"
COMMAND_ROUTING = "GET MP hdmiout{output}"
COMMAND_SET_ROUTING = "SET SW hdmiin{input} hdmiout{output}"
COMMAND_EDID = "GET EDID hdmiin{input}"
COMMAND_SET_EDID = "SET EDID hdmiin{input} {edid}"
COMMAND_HDCP = "GET HDCP_S hdmiin{input}"
COMMAND_SET_HDCP = "SET HDCP_S hdmiin{input} {value}"
COMMAND_AUDIO_MUTE = "GET MUTE audioout{output}"
COMMAND_SET_AUDIO_MUTE = "SET MUTE audioout{output} {value}"
COMMAND_CEC_AUTO = "GET AUTOCEC_FN hdmiout{output}"
COMMAND_SET_CEC_AUTO = "SET AUTOCEC_FN hdmiout{output} {value}"
COMMAND_CEC_DELAY = "GET AUTOCEC_D hdmiout{output}"
COMMAND_SET_CEC_DELAY = "SET AUTOCEC_D hdmiout{output} {minutes}"
COMMAND_SET_CEC_POWER = "SET CEC_PWR hdmiout{output} {value}"

# The matrix greets every connection with its welcome line and answers a command
# it does not know with it, which is also the only place where it reports its
# model without being asked.
GREETING_PATTERN = re.compile(r"welcome\s+to\s+the\s+(\S+)\s+matrix", re.IGNORECASE)

# Depending on the firmware the routing is reported as "MP hdmiin2 hdmiout1",
# "MP in2 hdmiout1" or the other way round as "MP hdmiout1 in2".
MAPPING_PATTERN = re.compile(
    r"^MP\s+(?:hdmi)?in(\d+)\s+(?:hdmi)?out(\d+)\b",
    re.IGNORECASE,
)
REVERSE_MAPPING_PATTERN = re.compile(
    r"^MP\s+(?:hdmi)?out(\d+)\s+(?:hdmi)?in(\d+)\b",
    re.IGNORECASE,
)

SWITCH_PATTERN = re.compile(
    r"^SW\s+(?:hdmi)?in(\d+)\s+(?:hdmi)?out(\d+)\b",
    re.IGNORECASE,
)
EDID_PATTERN = re.compile(r"^EDID\s+hdmiin(\d+)\s+(\d+)\b", re.IGNORECASE)
HDCP_PATTERN = re.compile(
    r"^HDCP_S\s+hdmiin(\d+)\s+(on|off|enabled?|disabled?|1|0)\b",
    re.IGNORECASE,
)
AUDIO_MUTE_PATTERN = re.compile(
    r"^MUTE\s+audioout(\d+)\s+(on|off|enabled?|disabled?|1|0)\b",
    re.IGNORECASE,
)

# The command set documents "AUTOCEC_FN hdmiout1 on" as the answer, while its
# own example shows "AUTOCEC_FN on", so the port is accepted but not required.
CEC_AUTO_PATTERN = re.compile(
    r"^AUTOCEC_FN\s+(?:hdmiout(\d+)\s+)?(on|off|enabled?|disabled?|1|0)\b",
    re.IGNORECASE,
)
CEC_DELAY_PATTERN = re.compile(
    r"^AUTOCEC_D\s+(?:hdmiout(\d+)\s+)?(\d+)\b",
    re.IGNORECASE,
)
CEC_POWER_PATTERN = re.compile(
    r"^CEC_PWR\s+(?:hdmiout(\d+)|all)\s+(on|off)\b",
    re.IGNORECASE,
)

# "4KMX44-H2 VER 1.0, ARM VER 1.0"
VERSION_PATTERN = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9._-]*)\s+VER\s+(V?\d[\w.-]*)",
    re.IGNORECASE,
)

# "IPADDR IP:192.168.1.4 MASK:255.255.255.0 GATE:192.168.1.1"
IP_FIELD_PATTERN = re.compile(
    r"\b(IP|MASK|GATE)\s*:\s*(\d{1,3}(?:\.\d{1,3}){3})",
    re.IGNORECASE,
)
IP_MODE_PATTERN = re.compile(r"^IP\s+MODE\s+([A-Za-z]+)\b", re.IGNORECASE)

# The model name carries the port layout, for example 4KMX44-H2 is a 4x4 matrix.
MODEL_PORTS_PATTERN = re.compile(r"MX(\d+)", re.IGNORECASE)

ID_SANITIZE_PATTERN = re.compile(r"[^a-z0-9]+")

# Labels of GET VER that name a firmware instead of the model.
FIRMWARE_LABELS = frozenset({"MCU", "MASTER", "FW", "FIRMWARE"})

HDCP_ON_VALUES = frozenset({"on", "enable", "enabled", "1"})
AUDIO_MUTE_ON_VALUES = frozenset({"on", "enable", "enabled", "1"})
CEC_AUTO_ON_VALUES = frozenset({"on", "enable", "enabled", "1"})


class AVAccessStatus(TypedDict):
    """Current state of the matrix, keyed by port number."""

    outputs: dict[int, int]
    edid: dict[int, int]
    hdcp: dict[int, bool]
    audio_mute: dict[int, bool]
    cec_auto: dict[int, bool]
    cec_delay: dict[int, int]


class AVAccessError(Exception):
    """Base exception for all matrix errors."""


class AVAccessConnectionError(AVAccessError):
    """Exception raised when the matrix cannot be reached."""


class AVAccessTimeoutError(AVAccessConnectionError):
    """Exception raised when the matrix does not answer in time."""


class AVAccessProtocolError(AVAccessError):
    """Exception raised when the matrix returns an unexpected response."""


class VersionInfo(NamedTuple):
    """Model and firmware versions reported by ``GET VER``."""

    model: str | None = None
    sw_version: str | None = None
    arm_version: str | None = None


class NetworkInfo(NamedTuple):
    """Network settings reported by ``GET IPADDR``."""

    ip_address: str | None = None
    netmask: str | None = None
    gateway: str | None = None


@dataclass(frozen=True, kw_only=True)
class AVAccessDeviceInfo:
    """Static information the matrix reports about itself."""

    unique_id: str
    model: str | None = None
    manufacturer: str | None = None
    sw_version: str | None = None
    hw_version: str | None = None
    arm_version: str | None = None
    configuration_url: str | None = None
    ip_address: str | None = None
    netmask: str | None = None
    gateway: str | None = None
    ip_mode: str | None = None
    input_count: int = DEFAULT_INPUT_COUNT
    output_count: int = DEFAULT_OUTPUT_COUNT
    updated_at: datetime | None = None


def response_lines(response: str) -> list[str]:
    """Return the non-empty lines of a response.

    The matrix separates the lines of ``GET MP all`` with a single carriage
    return and only terminates the last one with CRLF.
    """
    return [line.strip() for line in response.splitlines() if line.strip()]


def parse_greeting_model(response: str) -> str | None:
    """Return the model from a welcome line, if the response carries one."""
    for line in response_lines(response):
        if match := GREETING_PATTERN.search(line):
            return match.group(1).strip("!.,")

    return None


def is_greeting_only(response: str) -> bool:
    """Return whether a response holds nothing but the welcome line."""
    return all(GREETING_PATTERN.search(line) for line in response_lines(response))


def parse_routing_response(
    response: str,
    input_count: int,
    output_count: int,
) -> dict[int, int]:
    """Return the input routed to every output reported by the response."""
    routing: dict[int, int] = {}

    for line in response_lines(response):
        if match := MAPPING_PATTERN.match(line):
            input_number, output = int(match.group(1)), int(match.group(2))

        elif match := REVERSE_MAPPING_PATTERN.match(line):
            output, input_number = int(match.group(1)), int(match.group(2))

        else:
            continue

        # A line reporting a port the matrix does not have is not trustworthy.
        if 1 <= input_number <= input_count and 1 <= output <= output_count:
            routing[output] = input_number

    return routing


def parse_switch_response(response: str, output: int) -> int | None:
    """Return the input the matrix confirmed for an output."""
    for line in response_lines(response):
        if (match := SWITCH_PATTERN.match(line)) and int(match.group(2)) == output:
            return int(match.group(1))

    return None


def parse_edid_response(response: str, input_number: int) -> int | None:
    """Return the EDID the matrix reports for an input."""
    for line in response_lines(response):
        if (match := EDID_PATTERN.match(line)) and int(match.group(1)) == input_number:
            return int(match.group(2))

    return None


def parse_hdcp_response(response: str, input_number: int) -> bool | None:
    """Return the HDCP state the matrix reports for an input."""
    for line in response_lines(response):
        if (match := HDCP_PATTERN.match(line)) and int(match.group(1)) == input_number:
            return match.group(2).lower() in HDCP_ON_VALUES

    return None


def parse_audio_mute_response(response: str, output: int) -> bool | None:
    """Return whether audio is muted for an output."""
    for line in response_lines(response):
        if (match := AUDIO_MUTE_PATTERN.match(line)) and int(match.group(1)) == output:
            return match.group(2).lower() in AUDIO_MUTE_ON_VALUES

    return None


def parse_cec_auto_response(response: str, output: int) -> bool | None:
    """Return whether automatic CEC power is enabled for an output."""
    for line in response_lines(response):
        if (match := CEC_AUTO_PATTERN.match(line)) and (
            match.group(1) is None or int(match.group(1)) == output
        ):
            return match.group(2).lower() in CEC_AUTO_ON_VALUES

    return None


def parse_cec_delay_response(response: str, output: int) -> int | None:
    """Return the automatic CEC power off delay of an output in minutes."""
    for line in response_lines(response):
        if (match := CEC_DELAY_PATTERN.match(line)) and (
            match.group(1) is None or int(match.group(1)) == output
        ):
            return int(match.group(2))

    return None


def parse_cec_power_response(response: str, output: int) -> bool | None:
    """Return the CEC power command the matrix confirmed for an output."""
    for line in response_lines(response):
        if (match := CEC_POWER_PATTERN.match(line)) and (
            match.group(1) is None or int(match.group(1)) == output
        ):
            return match.group(2).lower() == "on"

    return None


def parse_version_response(response: str) -> VersionInfo:
    """Return the model and the firmware versions from a ``GET VER`` response."""
    model: str | None = None
    sw_version: str | None = None
    arm_version: str | None = None

    for line in response_lines(response):
        for label, version in VERSION_PATTERN.findall(line):
            if label.upper() == "ARM":
                arm_version = arm_version or version

            elif label.upper() in FIRMWARE_LABELS:
                sw_version = sw_version or version

            else:
                # Anything else is the model, which reports its own firmware.
                model = model or label
                sw_version = sw_version or version

    return VersionInfo(model, sw_version, arm_version)


def parse_network_response(response: str) -> NetworkInfo:
    """Return the network settings from a ``GET IPADDR`` response."""
    fields: dict[str, str] = {}

    for line in response_lines(response):
        for field, value in IP_FIELD_PATTERN.findall(line):
            fields.setdefault(field.upper(), value)

    return NetworkInfo(
        ip_address=fields.get("IP"),
        netmask=fields.get("MASK"),
        gateway=fields.get("GATE"),
    )


def parse_ip_mode_response(response: str) -> str | None:
    """Return the addressing mode from a ``GET IP MODE`` response."""
    for line in response_lines(response):
        if match := IP_MODE_PATTERN.match(line):
            return match.group(1).lower()

    return None


def ports_from_model(model: str | None) -> tuple[int, int] | None:
    """Return the number of inputs and outputs a model name describes."""
    if not model:
        return None

    match = MODEL_PORTS_PATTERN.search(model)

    if match is None:
        return None

    # The digits hold the inputs followed by the outputs, for example MX44.
    digits = match.group(1)

    if len(digits) % 2:
        return None

    half = len(digits) // 2
    inputs, outputs = int(digits[:half]), int(digits[half:])

    if inputs < 1 or outputs < 1:
        return None

    return inputs, outputs


def build_unique_id(model: str | None, host: str) -> str:
    """Return an ID that stays the same as long as the matrix keeps its address.

    The command set of the matrix reports neither a serial number nor a MAC
    address, so the model and the configured address are the only stable parts.
    """
    base = f"{model}-{host}" if model else host

    return ID_SANITIZE_PATTERN.sub("-", base.lower()).strip("-")


def is_same_device(unique_id: str | None, model: str | None, host: str) -> bool:
    """Return whether a unique ID describes the given model at the given address.

    The ID of an entry also holds the address it was created with, so the model
    is compared against the ID the known address would produce.
    """
    if unique_id is None:
        return False

    return unique_id == build_unique_id(model, host)


class CommandPriority(IntEnum):
    """Order in which waiting commands are sent, the lowest value first."""

    # A command somebody is waiting for, such as switching an output.
    USER = 0

    # A command that reads the state in the background.
    POLL = 1


class _PollInterruptedError(Exception):
    """Raised when a hanging polling command made way for the user."""


class _CommandGate:
    """Send the commands to one matrix one at a time and decide which goes next.

    The matrix copes with commands back to back and even with several
    connections at once, which a load test of thousands of commands without any
    pause confirmed. One command at a time still costs next to nothing, as an
    answer takes less than a tenth of a second, and it lets a command of the
    user overtake the polling commands that are already waiting. Commands of
    the same priority keep the order in which they arrived.

    A polling command that is already running is left alone as long as it
    answers in the usual time. One that hangs is ended once a command of the
    user waits, which would otherwise wait for the timeouts of the poll.
    """

    def __init__(self) -> None:
        """Initialize an idle gate."""
        self._loop: asyncio.AbstractEventLoop | None = None

        # Set from the moment a command is granted until it is done without
        # another command waiting.
        self._busy = False

        self._waiters: list[tuple[int, int, asyncio.Future[None]]] = []
        self._sequence = itertools.count()

        # The time limit of the polling command that is running, and the time
        # from which it has to make way for a command of the user.
        self._poll_limit: asyncio.Timeout | None = None
        self._poll_yields_at = 0.0

    async def async_acquire(self, priority: CommandPriority) -> None:
        """Wait until the matrix may receive the next command."""
        loop = asyncio.get_running_loop()

        # The gate outlives a single client. A different loop, which only
        # happens in tests, cannot inherit the waiters of the previous one.
        if loop is not self._loop:
            self._loop = loop
            self._busy = False
            self._waiters.clear()
            self._poll_limit = None

        if not self._busy:
            self._busy = True
            return

        waiter: asyncio.Future[None] = loop.create_future()

        heapq.heappush(self._waiters, (priority, next(self._sequence), waiter))

        if priority is CommandPriority.USER:
            self._limit_poll()

        try:
            await waiter

        except asyncio.CancelledError:
            # The turn was granted right before the caller was cancelled, so it
            # passes on immediately instead of blocking the matrix for good.
            if waiter.done() and not waiter.cancelled():
                self._grant_next()

            raise

    async def async_run_poll(self, command: Coroutine[Any, Any, str]) -> str:
        """Run a polling command that makes way for the user once it hangs."""
        loop = asyncio.get_running_loop()

        try:
            async with asyncio.timeout(None) as limit:
                self._poll_limit = limit
                self._poll_yields_at = loop.time() + POLL_YIELD_TIMEOUT

                # A command of the user may have queued up right after this turn
                # was granted.
                if any(
                    priority is CommandPriority.USER and not waiter.done()
                    for priority, _, waiter in self._waiters
                ):
                    self._limit_poll()

                try:
                    return await command

                finally:
                    self._poll_limit = None

        except TimeoutError as err:
            raise _PollInterruptedError from err

    def _limit_poll(self) -> None:
        """Limit the time the running polling command has left."""
        if self._poll_limit is not None and not self._poll_limit.expired():
            self._poll_limit.reschedule(self._poll_yields_at)

    def release(self) -> None:
        """End the current turn and hand it to the next waiting command."""
        self._grant_next()

    def _grant_next(self) -> None:
        """Hand the turn to the waiting command with the highest priority."""
        while self._waiters:
            _, _, waiter = heapq.heappop(self._waiters)

            # A caller that gave up while waiting leaves a cancelled future.
            if not waiter.done():
                waiter.set_result(None)
                return

        self._busy = False


# Every client talking to the same matrix shares its gate. The configuration
# flow validates a matrix while its entry keeps polling it, and a reload creates
# a new client while the previous one may still be sending a command, so a gate
# per client would let commands overlap.
_GATES: dict[tuple[str, int], _CommandGate] = {}


def _command_gate(host: str, port: int) -> _CommandGate:
    """Return the gate shared by all clients of a matrix."""
    key = (host.strip().lower(), port)

    if (gate := _GATES.get(key)) is None:
        gate = _GATES[key] = _CommandGate()

    return gate


class AVAccessClient:
    """Talk to an AV Access HDMI matrix over TCP."""

    def __init__(self, host: str, port: int) -> None:
        """Initialize the client."""
        self._host = host
        self._port = port

        # Exactly one command may be in flight per matrix, so this gate guards
        # every single command, no matter which caller or client sends it.
        self._gate = _command_gate(host, port)

        self._input_count = DEFAULT_INPUT_COUNT
        self._output_count = DEFAULT_OUTPUT_COUNT

        self._bulk_routing_supported = True

        # Set once GET MP all was answered, after which a missing answer is
        # taken as lost instead of as a sign that the command is unknown.
        self._bulk_routing_confirmed = False

        self._hdcp_supported = True
        self._cec_supported = True

        # Whether the matrix greets a new connection before it reads a command,
        # unknown until the first connection tells.
        self._greets_on_connect: bool | None = None

        # Whether a matrix that seemed not to greet was given a second chance.
        self._greeting_rechecked = False

    async def async_send_command(
        self,
        command: str,
        *,
        priority: CommandPriority = CommandPriority.POLL,
    ) -> str:
        """Send a command to the matrix and return its raw response.

        This is the only place that performs I/O with the matrix.

        A matrix that greets every connection answers a command it discarded
        with nothing but the greeting, so such a command is sent again. Only a
        command that is answered like this every time reaches the caller that
        way, which then means the matrix does not know it.

        A command of the user is also sent again if its connection failed. All
        of them set a fixed value, so sending one twice does no harm. A poll is
        not worth it, as the next one follows anyway.
        """
        retries = DISCARDED_COMMAND_RETRIES
        connection_retries = (
            CONNECTION_RETRIES if priority is CommandPriority.USER else 0
        )

        while True:
            await self._gate.async_acquire(priority)

            try:
                if priority is CommandPriority.USER:
                    response = await self._async_execute_command(command)
                else:
                    response = await self._gate.async_run_poll(
                        self._async_execute_command(command)
                    )

            except _PollInterruptedError:
                _LOGGER.debug(
                    "The matrix at %s did not answer %r while a command of the "
                    "user was waiting, sending it again afterwards",
                    self._host,
                    command,
                )
                continue

            except AVAccessTimeoutError:
                raise

            except AVAccessConnectionError as err:
                if connection_retries <= 0:
                    raise

                connection_retries -= 1

                _LOGGER.debug("Sending %r again: %s", command, err)

            else:
                if retries <= 0 or not self._is_discarded(response):
                    return response

                retries -= 1

                _LOGGER.debug(
                    "The matrix at %s discarded %r, sending it again",
                    self._host,
                    command,
                )
                continue

            finally:
                self._gate.release()

            await asyncio.sleep(CONNECTION_RETRY_DELAY)

    def _is_discarded(self, response: str) -> bool:
        """Return whether the matrix discarded the command it answers.

        A matrix whose first greeting was slow, for example while it was still
        starting, looks like one that does not greet. Its commands are then
        sent too early and may be discarded, so the first answer that suggests
        so makes the next connection wait for a greeting once more.
        """
        if not is_greeting_only(response):
            # A greeting ahead of an answer can only come from a matrix that
            # greets its connections.
            if parse_greeting_model(response) is not None:
                self._greets_on_connect = True

            return False

        if self._greets_on_connect is False and not self._greeting_rechecked:
            self._greeting_rechecked = True
            self._greets_on_connect = None

            return True

        return bool(self._greets_on_connect)

    async def async_get_device_info(
        self,
        *,
        priority: CommandPriority = CommandPriority.POLL,
    ) -> AVAccessDeviceInfo:
        """Read the static information the matrix reports about itself.

        The configuration flow asks with the priority of the user, because
        somebody waits for the dialog while the entry may keep polling.
        """
        version_response = await self.async_send_command(
            COMMAND_VERSION,
            priority=priority,
        )
        version = parse_version_response(version_response)

        # A matrix that does not know GET VER answers with its welcome line,
        # which still names the model.
        model = version.model or parse_greeting_model(version_response)

        network = parse_network_response(
            await self.async_send_command(COMMAND_IP_ADDRESS, priority=priority)
        )
        ip_mode = parse_ip_mode_response(
            await self.async_send_command(COMMAND_IP_MODE, priority=priority)
        )

        if ports := ports_from_model(model):
            self._input_count, self._output_count = ports

        ip_address = network.ip_address or self._host

        return AVAccessDeviceInfo(
            unique_id=build_unique_id(model, self._host),
            model=model,
            manufacturer=MANUFACTURER,
            sw_version=version.sw_version,
            # The command set does not report a hardware revision.
            hw_version=None,
            arm_version=version.arm_version,
            configuration_url=f"http://{ip_address}",
            ip_address=network.ip_address,
            netmask=network.netmask,
            gateway=network.gateway,
            ip_mode=ip_mode,
            input_count=self._input_count,
            output_count=self._output_count,
            updated_at=datetime.now(UTC),
        )

    async def async_get_status(self) -> AVAccessStatus:
        """Return the complete state of the matrix.

        The commands are sent one after another on purpose. Running them
        concurrently would queue them behind the command gate anyway and must
        never be attempted.
        """
        outputs = await self.async_get_routing()
        edid = await self.async_get_edid()
        hdcp = await self.async_get_hdcp()
        audio_mute = await self.async_get_audio_mute()
        cec_auto = await self.async_get_cec_auto()
        cec_delay = await self.async_get_cec_delay()

        return {
            "outputs": outputs,
            "edid": edid,
            "hdcp": hdcp,
            "audio_mute": audio_mute,
            "cec_auto": cec_auto,
            "cec_delay": cec_delay,
        }

    async def async_get_routing(self) -> dict[int, int]:
        """Return the input that is routed to every output."""
        if self._bulk_routing_supported:
            routing = parse_routing_response(
                await self.async_send_command(COMMAND_ROUTING_ALL),
                input_count=self._input_count,
                output_count=self._output_count,
            )

            if routing:
                self._bulk_routing_confirmed = True
                return routing

            # An unsupported command is answered with the welcome line, and so
            # is a command the matrix discarded twice. A matrix that already
            # answered it once only lost this answer, so it is asked per output
            # this time and keeps getting the single command afterwards.
            if self._bulk_routing_confirmed:
                _LOGGER.debug(
                    "The matrix did not answer %s this time, querying every output",
                    COMMAND_ROUTING_ALL,
                )

            else:
                self._bulk_routing_supported = False

                _LOGGER.debug(
                    "The matrix does not support %s, querying every output",
                    COMMAND_ROUTING_ALL,
                )

        routing: dict[int, int] = {}

        for output in range(1, self._output_count + 1):
            routing.update(
                parse_routing_response(
                    await self.async_send_command(
                        COMMAND_ROUTING.format(output=output)
                    ),
                    input_count=self._input_count,
                    output_count=self._output_count,
                )
            )

        if not routing:
            raise AVAccessProtocolError("The matrix did not report its routing")

        return routing

    async def async_get_edid(self) -> dict[int, int]:
        """Return the EDID of every input."""
        edid: dict[int, int] = {}

        for input_number in range(1, self._input_count + 1):
            value = await self.async_get_input_edid(input_number)

            if value is not None:
                edid[input_number] = value

        return edid

    async def async_get_input_edid(self, input_number: int) -> int | None:
        """Return the EDID of a single input."""
        return parse_edid_response(
            await self.async_send_command(COMMAND_EDID.format(input=input_number)),
            input_number,
        )

    async def async_get_hdcp(self) -> dict[int, bool]:
        """Return the HDCP state of every input.

        A matrix without HDCP commands reports no state at all, which keeps the
        HDCP entities from being created.
        """
        if not self._hdcp_supported:
            return {}

        hdcp: dict[int, bool] = {}

        for input_number in range(1, self._input_count + 1):
            value = await self.async_get_input_hdcp(input_number)

            if value is not None:
                hdcp[input_number] = value

        # Unknown commands are answered with the welcome line, and so is a
        # command the matrix discarded twice. Only a matrix that answers on no
        # input at all lacks HDCP support, so one lost answer does not remove
        # the HDCP entities until the next reload.
        if not hdcp:
            self._hdcp_supported = False

            _LOGGER.debug("The matrix does not support HDCP commands")

        return hdcp

    async def async_get_input_hdcp(self, input_number: int) -> bool | None:
        """Return the HDCP state of a single input."""
        if not self._hdcp_supported:
            return None

        return parse_hdcp_response(
            await self.async_send_command(COMMAND_HDCP.format(input=input_number)),
            input_number,
        )

    async def async_set_output(self, output: int, input_number: int) -> int:
        """Route an HDMI input to an output and return the confirmed input."""
        response = await self.async_send_command(
            COMMAND_SET_ROUTING.format(input=input_number, output=output),
            priority=CommandPriority.USER,
        )

        confirmed = parse_switch_response(response, output)

        if confirmed is None:
            raise AVAccessProtocolError(
                f"The matrix did not confirm routing input {input_number} to "
                f"output {output}: {response!r}"
            )

        return confirmed

    async def async_set_edid(self, input_number: int, edid: int) -> int:
        """Set the EDID of an HDMI input and return the confirmed EDID."""
        response = await self.async_send_command(
            COMMAND_SET_EDID.format(input=input_number, edid=edid),
            priority=CommandPriority.USER,
        )

        confirmed = parse_edid_response(response, input_number)

        if confirmed is None:
            raise AVAccessProtocolError(
                f"The matrix did not confirm EDID {edid} for input "
                f"{input_number}: {response!r}"
            )

        return confirmed

    async def async_set_hdcp(self, input_number: int, enabled: bool) -> bool:
        """Switch HDCP support of an HDMI input and return the confirmed state."""
        response = await self.async_send_command(
            COMMAND_SET_HDCP.format(
                input=input_number,
                value="on" if enabled else "off",
            ),
            priority=CommandPriority.USER,
        )

        confirmed = parse_hdcp_response(response, input_number)

        if confirmed is None:
            raise AVAccessProtocolError(
                f"The matrix did not confirm the HDCP state of input "
                f"{input_number}: {response!r}"
            )

        return confirmed

    async def async_get_audio_mute(self) -> dict[int, bool]:
        """Return the mute state of every audio output."""
        audio_mute: dict[int, bool] = {}

        for output in range(1, self._output_count + 1):
            value = await self.async_get_output_audio_mute(output)

            if value is not None:
                audio_mute[output] = value

        return audio_mute

    async def async_get_output_audio_mute(self, output: int) -> bool | None:
        """Return whether audio is muted for an output."""
        return parse_audio_mute_response(
            await self.async_send_command(COMMAND_AUDIO_MUTE.format(output=output)),
            output,
        )

    async def async_set_audio_mute(self, output: int, muted: bool) -> bool:
        """Set the audio mute state of an output and return the confirmed state."""
        response = await self.async_send_command(
            COMMAND_SET_AUDIO_MUTE.format(
                output=output,
                value="on" if muted else "off",
            ),
            priority=CommandPriority.USER,
        )

        confirmed = parse_audio_mute_response(response, output)

        if confirmed is None:
            raise AVAccessProtocolError(
                f"The matrix did not confirm the audio mute state of output "
                f"{output}: {response!r}"
            )

        return confirmed

    async def async_get_cec_auto(self) -> dict[int, bool]:
        """Return the automatic CEC power state of every output.

        A matrix without CEC commands reports no state at all, which keeps the
        CEC entities from being created.
        """
        if not self._cec_supported:
            return {}

        cec_auto: dict[int, bool] = {}

        for output in range(1, self._output_count + 1):
            value = await self.async_get_output_cec_auto(output)

            if value is not None:
                cec_auto[output] = value

        # Like HDCP, only a matrix that answers on no output at all lacks CEC
        # support, so one lost answer does not remove the CEC entities.
        if not cec_auto:
            self._cec_supported = False

            _LOGGER.debug("The matrix does not support CEC commands")

        return cec_auto

    async def async_get_output_cec_auto(self, output: int) -> bool | None:
        """Return whether automatic CEC power is enabled for an output."""
        if not self._cec_supported:
            return None

        return parse_cec_auto_response(
            await self.async_send_command(COMMAND_CEC_AUTO.format(output=output)),
            output,
        )

    async def async_get_cec_delay(self) -> dict[int, int]:
        """Return the automatic CEC power off delay of every output."""
        if not self._cec_supported:
            return {}

        cec_delay: dict[int, int] = {}

        for output in range(1, self._output_count + 1):
            value = await self.async_get_output_cec_delay(output)

            if value is not None:
                cec_delay[output] = value

        return cec_delay

    async def async_get_output_cec_delay(self, output: int) -> int | None:
        """Return the automatic CEC power off delay of an output in minutes."""
        if not self._cec_supported:
            return None

        return parse_cec_delay_response(
            await self.async_send_command(COMMAND_CEC_DELAY.format(output=output)),
            output,
        )

    async def async_set_cec_auto(self, output: int, enabled: bool) -> bool:
        """Switch automatic CEC power of an output and return the confirmed state."""
        response = await self.async_send_command(
            COMMAND_SET_CEC_AUTO.format(
                output=output,
                value="on" if enabled else "off",
            ),
            priority=CommandPriority.USER,
        )

        confirmed = parse_cec_auto_response(response, output)

        if confirmed is None:
            raise AVAccessProtocolError(
                f"The matrix did not confirm the automatic CEC power state of "
                f"output {output}: {response!r}"
            )

        return confirmed

    async def async_set_cec_delay(self, output: int, minutes: int) -> int:
        """Set the CEC power off delay of an output and return the confirmed value."""
        response = await self.async_send_command(
            COMMAND_SET_CEC_DELAY.format(output=output, minutes=minutes),
            priority=CommandPriority.USER,
        )

        confirmed = parse_cec_delay_response(response, output)

        if confirmed is None:
            raise AVAccessProtocolError(
                f"The matrix did not confirm the CEC power off delay of output "
                f"{output}: {response!r}"
            )

        return confirmed

    async def async_set_cec_power(self, output: int, power_on: bool) -> bool:
        """Send a CEC power command to the sink of an output.

        The matrix only passes the command on to the sink and does not report
        its power state, so the confirmation is the only feedback there is.
        """
        response = await self.async_send_command(
            COMMAND_SET_CEC_POWER.format(
                output=output,
                value="on" if power_on else "off",
            ),
            priority=CommandPriority.USER,
        )

        confirmed = parse_cec_power_response(response, output)

        if confirmed is None:
            raise AVAccessProtocolError(
                f"The matrix did not confirm the CEC power command for output "
                f"{output}: {response!r}"
            )

        return confirmed

    async def _async_execute_command(self, command: str) -> str:
        """Open a connection, send one command and read the whole response."""
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                reader, writer = await asyncio.open_connection(self._host, self._port)

        except TimeoutError as err:
            raise AVAccessTimeoutError(
                f"Connecting to the AV Access matrix at {self._host}:{self._port} "
                f"timed out"
            ) from err

        except OSError as err:
            raise AVAccessConnectionError(
                f"Unable to connect to the AV Access matrix at "
                f"{self._host}:{self._port}: {err}"
            ) from err

        try:
            async with asyncio.timeout(READ_TIMEOUT):
                greeting = await self._async_read_greeting(reader)

                # A matrix that closed the connection right after its greeting
                # has nothing left to answer, which is retried like a discarded
                # command.
                if reader.at_eof():
                    raw = greeting

                else:
                    writer.write(f"{command}\r\n".encode())
                    await writer.drain()

                    # The matrix answers until it closes the connection, so the
                    # write side is closed to signal that nothing else follows.
                    if writer.can_write_eof():
                        writer.write_eof()

                    raw = greeting + await self._async_read_answer(reader)

        except TimeoutError as err:
            raise AVAccessTimeoutError(
                f"The AV Access matrix at {self._host}:{self._port} did not "
                f"answer {command!r} in time"
            ) from err

        except OSError as err:
            raise AVAccessConnectionError(
                f"Communication with the AV Access matrix at "
                f"{self._host}:{self._port} failed: {err}"
            ) from err

        finally:
            writer.close()

            # A matrix that keeps the connection open must not block the gate.
            with suppress(OSError, TimeoutError):
                async with asyncio.timeout(CLOSE_TIMEOUT):
                    await writer.wait_closed()

        response = raw.decode("utf-8", "replace").strip()

        if not response:
            raise AVAccessProtocolError(
                f"The AV Access matrix at {self._host}:{self._port} did not "
                f"answer {command!r}"
            )

        _LOGGER.debug(
            "The matrix at %s answered %r with %r",
            self._host,
            command,
            response,
        )

        return response

    async def _async_read_greeting(self, reader: asyncio.StreamReader) -> bytes:
        """Return the greeting the matrix sends as soon as a client connects.

        The matrix occasionally discards a command that arrives before its
        greeting, so the command waits for it. A firmware that does not greet
        is recognized on the first connection and not waited for again.
        """
        if self._greets_on_connect is False:
            return b""

        try:
            greeting = await asyncio.wait_for(
                reader.readuntil(b"\n"),
                timeout=GREETING_TIMEOUT,
            )

        except asyncio.IncompleteReadError as err:
            # The matrix closed the connection before it finished the line.
            greeting = err.partial

        except TimeoutError:
            # A matrix that greeted before keeps being expected to, a single
            # slow greeting does not change that.
            if self._greets_on_connect is None:
                self._greets_on_connect = False

                _LOGGER.debug(
                    "The matrix at %s does not greet new connections",
                    self._host,
                )

            return b""

        if greeting:
            self._greets_on_connect = True

        return greeting

    @staticmethod
    async def _async_read_answer(reader: asyncio.StreamReader) -> bytes:
        """Read the answer to a command until the matrix is done.

        A closing matrix ends the read with EOF right away. A firmware that
        keeps the connection open sends the answer in one burst, so a short
        pause after the received data marks its end instead of running into
        READ_TIMEOUT.
        """
        chunks: list[bytes] = []

        while True:
            try:
                chunk = await asyncio.wait_for(
                    reader.read(4096),
                    timeout=IDLE_TIMEOUT,
                )

            except TimeoutError:
                if chunks:
                    break

                continue

            if not chunk:
                break

            chunks.append(chunk)

        return b"".join(chunks)
