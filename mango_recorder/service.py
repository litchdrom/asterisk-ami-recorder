"""AMI event handling: detect the call, record it, ship it to MANGO OFFICE.

Flow
----
1. ``Newchannel`` arrives for a channel that matches a row of
   ``asterisk`.`detectionm`` -> a call session is opened.
2. When the channel is answered (``Newstate`` state 4, ``Dial``/``Bridge``
   event) the AMI ``MixMonitor`` action is used to attach a recorder to the
   *running* channel.  ``D`` writes one interleaved ``.raw`` file, the
   ``r()``/``t()`` options write two mono WAV files.
3. On ``Hangup`` of the detected channel the recording is converted into a
   stereo WAV, uploaded to MANGO OFFICE and (unless debug mode is on) removed
   from disk.  Every call is appended to the audit log as JSON lines.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from panoramisk import Manager

from . import audio
from .calls import STATUS_PENDING, STATUS_SKIPPED, CallStore
from .config import AppConfig, resolve_timezone, to_local
from .detection import (
    DetectionTable,
    base_channel,
    channel_extension,
    channel_number,
    number_in_ranges,
    parse_number_ranges,
)
from .mango_api import CallMeta, MangoClient, UploadResult

_SAFE_NAME = re.compile(r"[^A-Za-z0-9_-]")
# The ids of Asterisk ("1797241094.19578") keep their dot: a search for
# the id in the log of Asterisk has to find the files of the call with the
# same search.
_SAFE_ID = re.compile(r"[^A-Za-z0-9_.-]")
# The longest name of a file, without the extension.
_MAX_BASE_NAME = 60
# The longest id that is written into the name.
_MAX_ID_LENGTH = 24
_MAX_SESSION_SECONDS = 4 * 3600

# The channel variable that carries the id of our MixMonitor.  Asterisk
# answers the MixMonitor action with that id, and StopMixMonitor needs it
# to stop *our* recorder and not another one of the channel (the dialplan
# may run a MixMonitor of its own).
MIXMONITOR_ID_VAR = "MANGO_MIXMONITOR_ID"

# The places where the asterisk.conf of a PBX usually is.
_ASTERISK_CONF_CANDIDATES = (
    "/etc/asterisk/asterisk.conf",
    "/usr/local/etc/asterisk/asterisk.conf",
    "/opt/asterisk/etc/asterisk.conf",
    "/etc/asterisk/asterisk.conf.orig",
)

# The headers of an AMI answer that are no commands.
_AMI_META_HEADERS = {
    "response",
    "actionid",
    "message",
    "timestamp",
    "privilege",
    "event",
    "content",
}


def _utcnow() -> datetime:
    """The moment, in UTC.  It is written in the timezone of the recorder."""

    return datetime.now(timezone.utc)


def _size(value: Optional[int]) -> str:
    """A size in a readable form: 196K, 1.2M."""

    if not value:
        return "0 B"
    if value < 1024:
        return f"{value} B"
    if value < 1024 * 1024:
        return f"{value / 1024:.0f}K"
    return f"{value / (1024 * 1024):.1f}M"


def _duration(start: Optional[datetime], stop: Optional[datetime]) -> Optional[float]:
    """The length of a leg in seconds."""

    if not start or not stop:
        return None
    return (stop - start).total_seconds()


def _split_options(text: str) -> List[str]:
    """Split a list of MixMonitor options at its commas.

    Asterisk splits the arguments of the MixMonitor application at every
    comma that is not inside brackets.  A comma between two options would
    therefore cut the options off: everything behind it becomes the
    *command* of the application.  The options are sent without commas,
    this function only splits the options of the configuration.
    """

    parts: List[str] = []
    current: List[str] = []
    depth = 0
    for char in text or "":
        if char in "([":
            depth += 1
        elif char in ")]":
            depth = max(0, depth - 1)
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    parts.append("".join(current))
    return [part.strip() for part in parts if part.strip()]


def _header(message, key: str, default: str = "") -> str:
    """Read a header from an AMI message, tolerating lists and missing keys."""

    value = None
    if hasattr(message, "get"):
        value = message.get(key, default)
    if value is None:
        value = getattr(message, key, default)
    if value is None:
        return default
    if isinstance(value, (list, tuple)):
        value = value[0] if value else default
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    return str(value)


def _clean(value: str) -> str:
    """Asterisk writes "<unknown>" when it does not know a value."""

    value = (value or "").strip()
    return "" if value == "<unknown>" else value


def asterisk_monitored_dir(path: str) -> str:
    """The monitored directory of the PBX, read from its asterisk.conf.

    Asterisk writes the files of MixMonitor into the directory that is
    configured as ``monitored``::

        [directories]
        monitored => /var/spool/asterisk/monitor

    The recorder has to know it: otherwise it looks for the files in the
    wrong place and the call is never uploaded.
    """

    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()
    except OSError:
        return ""

    section = ""
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith((";", "#")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            continue
        if section != "directories":
            continue
        if "=>" in line:
            key, value = line.split("=>", 1)
        elif "=" in line:
            key, value = line.split("=", 1)
        else:
            continue
        if key.strip().lower() == "monitored":
            return value.strip().strip('"').strip("'")
    return ""


def _header_any(message, *keys: str) -> str:
    """The first header that is present.

    Asterisk is not consistent in the case of its headers: the bridge state
    arrives as "Bridgestate" or as "BridgeState", depending on the version.
    """

    for key in keys:
        value = _header(message, key, "")
        if value:
            return value
    return ""


def ami_command_names(response) -> Set[str]:
    """The names of the AMI actions this Asterisk knows.

    Asterisk answers ListCommands in two different ways:

    * newer versions send one comma separated header
      (``CommandList: ListCommands,Originate,...``)
    * older versions send **one header per command**
      (``MixMonitor='MixMonitor a channel. (Priv: system,all)'``)

    Panoramisk keeps the header values as they are, so the first case has
    to be split and the second case is read from the names of the headers.
    """

    raw = response.get("CommandList") or ""
    if isinstance(raw, (list, tuple)):
        parts: List[str] = []
        for entry in raw:
            parts.extend(str(entry).split(","))
    else:
        parts = str(raw).split(",")
    names = {part.strip().lower() for part in parts if part.strip()}
    if names:
        return names

    # the old format: every command is a header of its own
    for key in response.keys():
        name = str(key).strip().lower()
        if name and name not in _AMI_META_HEADERS:
            names.add(name)
    return names


def mixmonitor_problem(response) -> str:
    """Why the MixMonitor action cannot be used (empty string: it can).

    Two very different reasons are told apart:

    * Asterisk did not answer with a command list at all - the AMI user is
      not allowed to run ListCommands
    * the list is there and MixMonitor is missing - this Asterisk is older
      than 11.0.0, the action did not exist yet
    """

    names = ami_command_names(response)
    if "mixmonitor" in names:
        return ""
    if not names:
        message = (
            response.get("Message")
            or response.get("Response")
            or "no answer at all"
        )
        return (
            f"Asterisk did not answer ListCommands with a command list "
            f"({message}) - the AMI user is probably not allowed to run it"
        )
    return (
        f"this Asterisk does not expose the MixMonitor AMI action "
        f"({len(names)} actions are available) - Asterisk 11.0.0 or newer is "
        f'required; check it with: asterisk -rx "manager show command MixMonitor"'
    )


@dataclass
class CallLeg:
    """One bridged part of a call.

    A transfer breaks the bridge and forms a new one: that is a new leg, a
    new recording and a new record in the calls table.
    """

    index: int = 1
    bridge_key: str = ""
    peer: Optional[str] = None
    started_at: Optional[datetime] = None
    stopped_at: Optional[datetime] = None
    files: Dict[str, str] = field(default_factory=dict)
    file_paths: Dict[str, Path] = field(default_factory=dict)
    wav_path: Optional[str] = None
    recording: bool = False
    # What went wrong with **this** leg.  The errors of the legs are kept
    # apart: the record of a leg must not show the errors of another one.
    errors: List[str] = field(default_factory=list)


@dataclass
class CallSession:
    """State of one detected call."""

    channel: str
    row: object
    created_at: datetime
    caller_id: str = ""
    connected_line: str = ""
    uniqueid: str = ""
    account_code: str = ""
    context: str = ""
    exten: str = ""
    linkedid: str = ""
    peer: Optional[str] = None
    direction: Optional[str] = None
    direction_source: str = ""
    dial_direction: Optional[str] = None
    dial_direction_source: str = ""
    origin: Optional[str] = None
    from_number: str = ""
    to_number: str = ""
    started_at: Optional[datetime] = None
    stopped_at: Optional[datetime] = None
    hangup_cause: str = ""
    recording: bool = False
    # The id of our MixMonitor (Asterisk generates it).  It is needed to
    # stop our recorder and not another one of the channel.
    mixmonitor_id: str = ""
    # The MixMonitor action is on its way to Asterisk.
    starting: bool = False
    # The recorder has to be stopped as soon as the MixMonitor action is
    # answered: the leg of the call may be closed while the action is on
    # its way, and Asterisk writes the header of the WAV files only when
    # the recorder is stopped.
    stop_pending: bool = False
    # The leg has to be closed as soon as the MixMonitor action is
    # answered: the names of the files of the leg are only known then.
    finish_pending: bool = False
    # Set when the MixMonitor action is answered.  The tasks that wait for
    # the recorder wait for this event.
    start_event: Optional[asyncio.Event] = None
    files: Dict[str, str] = field(default_factory=dict)
    # Where the files really are (they do not always land in the configured
    # directory).
    file_paths: Dict[str, Path] = field(default_factory=dict)
    wav_path: Optional[str] = None
    errors: List[str] = field(default_factory=list)
    # An internal call: it is detected, but it is not uploaded.
    skip: bool = False
    skip_reason: str = ""
    # The number of the current leg and the bridge it belongs to.  A
    # transfer starts a new leg.
    leg: int = 1
    bridge_key: str = ""
    # The bridge the picture of the call was already asked for: Asterisk
    # is not asked twice for the same bridge.
    asked_bridge: str = ""
    # The peer of the current leg: the channel the monitored channel is
    # bridged with.
    leg_peer: str = ""
    legs: List[CallLeg] = field(default_factory=list)
    # The legs that are already uploaded.  The bridge can end and the
    # channel hang up in the same moment: the leg must not be uploaded
    # twice.
    finalized_legs: Set[int] = field(default_factory=set)

    @property
    def duration(self) -> Optional[float]:
        if not self.started_at or not self.stopped_at:
            return None
        return (self.stopped_at - self.started_at).total_seconds()


class RecorderService:
    """The service itself: AMI listener, recorder trigger and uploader."""

    def __init__(self, cfg: AppConfig, log: logging.Logger) -> None:
        self.cfg = cfg
        self.log = log
        self.table = DetectionTable(cfg, log)
        self.mango = MangoClient(cfg.mango, log)
        self.store = CallStore(cfg, log)
        self.manager: Optional[Manager] = None
        self.sessions: Dict[str, CallSession] = {}
        self.channel_info: Dict[str, Dict[str, str]] = {}
        self.leg_direction: Dict[str, Tuple[str, str]] = {}
        # every Dial edge of the PBX: (source, destination, caller id, connected line)
        self.dial_edges: List[Tuple[str, str, str, str]] = []
        # bridge id -> the channels that are in it (the newer Asterisk names
        # the bridge and lets the channels join one by one)
        self.bridges: Dict[str, Set[str]] = {}
        # The channels of every call, in the order they appeared, grouped
        # by the linkedid: the first one is the leg the call came from.
        self.call_legs: Dict[str, List[str]] = {}
        # The directory Asterisk writes the recordings into.
        self.monitored_dir: str = ""
        # The timezone the timestamps are written in: the local time of the
        # server, or the one of the configuration.
        self.tz = resolve_timezone(getattr(cfg, "timezone", ""), log)
        # When the service was started: the files of the former calls are
        # older than this.
        self.started_at = time.time()
        # The calls that are being uploaded right now: the retry loop must
        # not pick them up, the call would be uploaded twice.
        self._in_flight: Set[int] = set()
        # The numbers of our own lines: the recorder learns them from the
        # calls it sees (the number an employee presents).  The office
        # forwards the calls of an employee to his cellphone - the number
        # that is dialled is one of ours and the call is internal.
        self._our_numbers: Set[str] = set()
        # What Asterisk says about the channels of the PBX: the exten,
        # the context, the bridge and the linkedid of every channel.  It
        # is not polled: the recorder asks for it when a monitored channel
        # enters a bridge.
        self.channels: Dict[str, Dict[str, str]] = {}
        # The picture of the calls: the linkedid of a call groups its
        # channels, and every channel carries its exten, its context, its
        # bridge, its uniqueid and the number it presents.  The picture of
        # a finished call is kept: it is the one the call is decided with.
        self.picture: Dict[str, Dict[str, Dict[str, str]]] = {}
        # The query that is on its way to Asterisk, and the flag that says
        # that a new one is needed as soon as it is answered.
        self._pbx_query: Optional[asyncio.Task] = None
        self._pbx_again = False
        self._tasks: set = set()

    # ------------------------------------------------------------- lifecycle

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        self.manager = Manager(
            host=self.cfg.ami.host,
            port=self.cfg.ami.port,
            username=self.cfg.ami.username,
            secret=self.cfg.ami.secret,
            ssl=self.cfg.ami.ssl,
            events=self.cfg.ami.events,
            ping_interval=self.cfg.ami.ping_interval,
            reconnect_timeout=self.cfg.ami.reconnect_timeout,
            loop=loop,
        )
        self.manager.register_event("*", self.on_event)
        self.manager.on_connect = self._on_connect
        self.manager.on_login = self._on_login
        self.manager.on_disconnect = self._on_disconnect
        self.manager.connect(run_forever=False)

        try:
            count = await asyncio.to_thread(self.table.reload)
            self.log.info("%d detection row(s) loaded", count)
            # the rows are printed: the channel of the table has to be the
            # name that Asterisk gives the channel, not the device id
            for row in self.table.rows:
                self.log.info(
                    "  detection row: channel=%-32s crmid=%-12s extension=%s",
                    row.channel,
                    row.crmid,
                    row.extension or "-",
                )
        except Exception as exc:
            self.log.error("cannot load the detection table: %s", exc)

        self._check_directories()
        self._clean_stale_files()

        if self.cfg.calls.enabled:
            if await asyncio.to_thread(self.store.check):
                self.log.info("calls table %s is ready", self.store._table)
            else:
                self.log.warning(
                    "the calls table is not available, the uploads cannot be retried"
                )

        worker = asyncio.ensure_future(self._maintenance_loop())
        retry_worker = asyncio.ensure_future(self._retry_loop())
        if int(self.cfg.detection.snapshot_interval) > 0:
            # the option is not used any more: the recorder asks Asterisk
            # for the channels of the PBX on demand.
            self.log.warning(
                "the option 'detection.snapshot_interval' is not used any "
                "more: the recorder asks Asterisk for the channels of the "
                "PBX when a monitored channel enters a bridge"
            )
        try:
            while True:
                await asyncio.sleep(3600)
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            worker.cancel()
            retry_worker.cancel()
            await self._drain()
            if self.manager is not None:
                self.manager.close()

    def _on_connect(self, manager: Manager) -> None:
        self.log.info(
            "AMI socket connected: %s:%s", self.cfg.ami.host, self.cfg.ami.port
        )

    def _on_login(self, manager: Manager) -> None:
        self.log.info(
            "AMI login ok: %s@%s:%s",
            self.cfg.ami.username,
            self.cfg.ami.host,
            self.cfg.ami.port,
        )
        self._spawn(self._check_capabilities())

    def _on_disconnect(self, manager: Manager, exc: Exception) -> None:
        self.log.warning("AMI connection lost: %s", exc)

    async def _check_capabilities(self) -> None:
        """Warn early when this Asterisk has no MixMonitor AMI action."""

        if self.manager is None:
            return
        try:
            response = await self.manager.send_action({"Action": "ListCommands"})
        except Exception as exc:
            self.log.warning("ListCommands failed: %s", exc)
            return
        problem = mixmonitor_problem(response)
        if not problem:
            self.log.info("AMI MixMonitor action is available")
        else:
            self.log.warning("%s - recording will not work", problem)

    async def _drain(self) -> None:
        """Finalize the calls that are still open when the service stops."""

        for session in list(self.sessions.values()):
            self.sessions.pop(session.channel, None)
            session.stopped_at = session.stopped_at or _utcnow()
            try:
                await self._finalize(session)
            except Exception:
                self.log.exception("error while finalizing %s", session.channel)
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # ------------------------------------------------------------- AMI events

    async def on_event(self, manager: Manager, message) -> None:
        event = _header(message, "Event")
        try:
            if event == "Newchannel":
                self._on_new_channel(message)
            elif event == "Newstate":
                await self._on_new_state(message)
            elif event in ("Dial", "DialBegin", "DialState", "DialEnd"):
                await self._on_dial(message, event)
            elif event in ("Bridge", "Link", "Unlink"):
                await self._on_bridge(event, message)
            elif event in ("BridgeCreate", "BridgeEnter", "BridgeLeave", "BridgeDestroy"):
                await self._on_bridge_modern(event, message)
            elif event in ("HangupRequest", "SoftHangupRequest"):
                # The channel is still alive here: this is the last moment
                # to stop the recorder, so that Asterisk writes the header
                # of the WAV files.
                await self._on_hangup_request(message, event)
            elif event == "Hangup":
                await self._on_hangup(message)
            elif event == "Cdr":
                # The CDR of a finished call.  It is the last event of a
                # call: it closes a leg whose Hangup event was lost.
                await self._on_cdr(message)
        except Exception:
            self.log.exception("unhandled error while processing AMI event %s", event)

    def _remember_channel(self, channel: str, message) -> None:
        if not channel:
            return
        info = self.channel_info.setdefault(channel, {})
        for key, header in (
            ("caller_id", "CallerIDNum"),
            ("connected_line", "ConnectedLineNum"),
            ("caller_name", "CallerIDName"),
            ("context", "Context"),
            ("exten", "Exten"),
            ("linkedid", "Linkedid"),
        ):
            value = _clean(_header(message, header))
            if value:
                info[key] = value
        if "our_line" not in info:
            # the verdict is asked for every event of every channel: it is
            # kept with the channel
            info["our_line"] = self._is_our_line(channel)
        self._learn_our_number(channel, info.get("caller_id", ""))

    def _learn_our_number(self, channel: str, caller_id: str) -> None:
        """Remember the number one of our own lines presents.

        The office forwards the calls of an employee to his cellphone: the
        number that is dialled is one of ours.  Those numbers are not
        written in the config file - the recorder learns them from the
        calls it sees.

        A trunk is not one of our lines: it presents the number of the
        caller, and that is the number of the customer.
        """

        if not caller_id or not caller_id.isdigit():
            return
        if caller_id in self._our_numbers:
            return
        info = self.channel_info.get(channel) or {}
        if not info.get("our_line"):
            return
        self._our_numbers.add(caller_id)
        self.log.info(
            "the number %s is one of our own lines (the channel %s presents it)",
            caller_id,
            channel,
        )

    def _is_our_line(self, channel: str) -> bool:
        """The channel belongs to one of the lines of the PBX.

        A trunk does not: it carries the calls of the network and presents
        the number of the caller - the number of the customer, not one of
        ours.
        """

        if not channel:
            return False
        info = self.channel_info.get(channel)
        if info is not None and "our_line" in info:
            return bool(info["our_line"])
        if self._looks_like_network(channel) is True:
            return False
        row = self.table.match(channel)
        if row is not None:
            # a row of the detection table: with an extension it is one of
            # our lines, without one it is a trunk
            return bool(getattr(row, "extension", ""))
        number = channel_number(channel)
        if not number:
            return False
        ranges = parse_number_ranges(self.cfg.detection.extension_number_ranges)
        ranges += parse_number_ranges(self.cfg.detection.peer_number_ranges)
        return number_in_ranges(number, ranges)

    def _remember_call_leg(self, channel: str, linkedid: str) -> None:
        """The channels of a call, in the order in which they appeared.

        The first channel of a call is the leg the call came from: a
        network channel means the call came in from the network, any
        other channel means the employee placed the call.  The linkedid
        is what connects the channels of one call.
        """

        if not linkedid:
            return
        legs = self.call_legs.setdefault(linkedid, [])
        if channel not in legs:
            legs.append(channel)
        if len(self.call_legs) > 512:
            # the calls of yesterday are forgotten
            for key in list(self.call_legs)[:128]:
                self.call_legs.pop(key, None)

    def _on_new_channel(self, message) -> None:
        channel = _header(message, "Channel")
        if not channel:
            return
        self._remember_channel(channel, message)
        self._remember_call_leg(channel, _clean(_header(message, "Linkedid")))
        self._update_local_peers()

        row = self.table.match(channel)
        if row is None:
            self.log.debug(
                "channel %s matches no row of the detection table (rows: %s)",
                channel,
                ", ".join(item.channel for item in self.table.rows) or "none",
            )
            return
        if channel in self.sessions:
            return

        info = self.channel_info.get(channel, {})
        session = CallSession(
            channel=channel,
            row=row,
            created_at=_utcnow(),
            caller_id=info.get("caller_id", "")
            or _clean(_header(message, "CallerIDNum")),
            connected_line=info.get("connected_line", "")
            or _clean(_header(message, "ConnectedLineNum")),
            uniqueid=_header(message, "Uniqueid"),
            account_code=_header(message, "AccountCode"),
            context=_header(message, "Context"),
            exten=_header(message, "Exten"),
            # the linkedid is taken from this event, but it may also have
            # come with an earlier one (the name of the files carries it)
            linkedid=_header(message, "Linkedid") or info.get("linkedid", ""),
        )
        self.sessions[channel] = session
        self.log.info(
            "call detected on %s (crmid=%s, caller=%s, extension=%s, kind=%s, "
            "linkedid=%s)",
            channel,
            row.crmid,
            session.caller_id or "?",
            getattr(row, "extension", "") or "-",
            self._row_kind(row, channel),
            session.linkedid or "-",
        )

        peer = self._local_peer(channel)
        if peer:
            session.peer = peer

        if self.cfg.recording.start_on == "created":
            self._spawn(self._start_recording(session))

    async def _on_new_state(self, message) -> None:
        channel = _header(message, "Channel")
        self._remember_channel(channel, message)
        session = self.sessions.get(channel)
        if session is None:
            return
        state = _header(message, "ChannelState")
        desc = _header(message, "ChannelStateDesc").lower()
        if state == "4" or desc == "up":
            if self.cfg.recording.start_on != "bridged":
                # The recorder is attached right away: a call that ends in
                # the same moment must not be lost.  With the "bridged"
                # rule the recorder waits for the bridge instead.
                await self._start_recording(session)

    async def _on_dial(self, message, event: str = "Dial") -> None:
        """A dial edge of the PBX.

        Older Asterisk versions send one ``Dial`` event with a ``SubEvent``
        (Begin, Answer, ...).  Newer ones split it into ``DialBegin``,
        ``DialState`` and ``DialEnd`` and name the legs ``Channel`` and
        ``DestChannel``.
        """

        source = _header_any(message, "Source", "Channel")
        destination = _header_any(message, "Destination", "DestChannel")
        caller = _header(message, "CallerIDNum")
        connected = _header_any(
            message, "DestCallerIDNum", "ConnectedLineNum"
        )
        # The number that was dialled.  Asterisk puts it into the
        # DialString of the event: "1010" for Dial(SIP/1010) and
        # "sev_porno/89110840162" for Dial(SIP/sev_porno/89110840162).
        dialstring = _clean(_header(message, "DialString"))
        sub_event = _header(message, "SubEvent") or _header(message, "DialStatus")
        # the edge itself is only remembered once
        is_begin = event in ("Dial", "DialBegin")

        # Remember every Dial edge of the PBX: the direction of the call is
        # derived from the leg the call came from, and a Local channel is never
        # that leg (it is only the middle of the call).
        if source and destination:
            if is_begin:
                self.dial_edges.append(
                    (source, destination, caller, connected, dialstring)
                )
            self.leg_direction[source] = ("OUT", f"dial:{sub_event or 'Begin'}")
            self.leg_direction[destination] = ("IN", f"dial:{sub_event or 'Begin'}")

        for channel, direction, peer in (
            (destination, "IN", source),
            (source, "OUT", destination),
        ):
            session = self.sessions.get(channel)
            if session is None:
                continue
            if peer and not session.peer:
                session.peer = peer
            if session.dial_direction is None:
                session.dial_direction = direction
                session.dial_direction_source = f"ami:dial:{sub_event or 'Begin'}"
                session.from_number = _clean(caller) or session.caller_id
                session.to_number = _clean(connected) or session.connected_line
                self.log.info(
                    "dial role %s for %s (from=%s to=%s)",
                    direction,
                    channel,
                    session.from_number or "?",
                    session.to_number or "?",
                )
            if sub_event.lower() == "answer" and (
                self.cfg.recording.start_on != "bridged"
            ):
                await self._start_recording(session)

    async def _on_bridge(self, event: str, message) -> None:
        channel1 = _header(message, "Channel1")
        channel2 = _header(message, "Channel2")
        if not channel1 or not channel2:
            return
        uid1 = _header(message, "Uniqueid1")
        uid2 = _header(message, "Uniqueid2")
        bridge_id = _header(message, "BridgeID")
        # Asterisk sends "Bridgestate", some versions "BridgeState"
        state = _header_any(message, "Bridgestate", "BridgeState").lower()

        for first, second, second_uid in (
            (channel1, channel2, uid2),
            (channel2, channel1, uid1),
        ):
            session = self.sessions.get(first)
            if session is None:
                continue
            if second and not session.peer:
                session.peer = second
            # The identity of the bridge: the BridgeID when the Asterisk
            # version sends it, otherwise the peer with its uniqueid.
            key = (
                f"bridge:{bridge_id}"
                if bridge_id
                else f"peer:{second}:{second_uid}"
            )
            await self._bridge_leg(session, second, key, state)

    async def _on_bridge_modern(self, event: str, message) -> None:
        """The bridge events of the newer Asterisk versions.

        ``BridgeCreate`` names the bridge (a UUID), ``BridgeEnter`` and
        ``BridgeLeave`` tell which channel joined it, ``BridgeDestroy``
        closes it.  The old ``Bridge`` event with its ``Bridgestate`` and
        its ``Channel1``/``Channel2`` is not sent any more.
        """

        bridge_id = _header_any(
            message, "BridgeUniqueid", "BridgeUniqueId", "BridgeID"
        )
        if not bridge_id:
            return
        key = f"bridge:{bridge_id}"

        if event == "BridgeCreate":
            self.bridges[bridge_id] = set()
            return
        if event == "BridgeDestroy":
            self.bridges.pop(bridge_id, None)
            return

        channel = _header(message, "Channel")
        if not channel:
            return
        channels = self.bridges.setdefault(bridge_id, set())

        if event == "BridgeEnter":
            channels.add(channel)
            session = self.sessions.get(channel)
            if session is None:
                return
            peer = next((item for item in channels if item != channel), "")
            if peer and not session.peer:
                session.peer = peer
            await self._bridge_leg(session, peer, key, "link")
            return

        if event == "BridgeLeave":
            # the other channel of the bridge: it is the peer of the
            # channel that leaves it
            peer = next((item for item in channels if item != channel), "")
            channels.discard(channel)
            session = self.sessions.get(channel)
            if session is None:
                return
            await self._bridge_leg(session, peer, key, "unlink")

    async def _bridge_leg(
        self, session: CallSession, peer: str, key: str, state: str
    ) -> None:
        """One leg of the call: the time the channel is bridged.

        A transfer breaks the bridge and forms a new one - that is a new
        leg, a new recording and a new record.

        **Only a peer we care about ends a leg**: a channel of the
        detection table (an employee) or a channel of the network (a
        trunk).  The Local channels of a transfer (Asterisk makes two of
        them and swaps them to connect the ends of a call) are the middle
        of the call: they are neither a leg boundary nor a peer.

        The recorder is stopped here, while the channel still exists: the
        AMI action is sent right away, not in a task, because Asterisk
        destroys the channel a few milliseconds after the bridge is left.
        """

        # the peer of the current leg: it is the channel the monitored
        # channel is bridged with
        far = peer or session.leg_peer

        if state == "link":
            if session.starting:
                # The recorder of the current leg is still being attached.
                # The leg has to be closed (and the recorder stopped)
                # before the next one begins: two recorders on one
                # channel write two sets of files and only one of them
                # can be stopped.
                await self._wait_for_start(session)
            if (
                self.cfg.recording.split_on_transfer
                and session.bridge_key
                and session.bridge_key != key
                and self._is_real_peer(far)
            ):
                # a transfer: the current leg ends, a new one begins
                self.log.info(
                    "transfer on %s: leg %d ends, leg %d begins",
                    session.channel,
                    session.leg,
                    session.leg + 1,
                )
                await self._stop_recording(session)
                session.stopped_at = session.stopped_at or _utcnow()
                leg = self._snapshot_leg(session)
                if self._claim_leg(session, leg):
                    self._spawn(self._finalize_leg(session, leg))
                # the next leg starts with a clean slate
                session.leg = leg.index + 1
                session.files = {}
                session.file_paths = {}
                session.started_at = None
                session.stopped_at = None
                session.recording = False
                session.errors = []
            elif session.stopped_at:
                # The bridge was left before (the channel was unbridged and
                # is bridged again): the previous leg is over, this is a new
                # one.  The stop of the previous leg must not stop the
                # recorder of the new one - the guard of _start_recording
                # would refuse it ("session.stopped_at").  The recorder is
                # attached again even when the new peer is a Local channel:
                # the channel is in the table, the call must be recorded.
                self.log.info(
                    "the channel %s is bridged again: leg %d begins",
                    session.channel,
                    session.leg + 1,
                )
                # The recorder of the previous leg is stopped first: a
                # channel that carries two MixMonitors writes two sets of
                # files, and the second one gets no media at all - its
                # files stay empty.
                await self._stop_recording(session)
                # The previous leg is written: its recording is uploaded and
                # its files are removed.  A leg that is only thrown away
                # would leave its files in the recording directory and its
                # call would never reach MANGO.
                leg = self._snapshot_leg(session)
                if self._claim_leg(session, leg):
                    self._spawn(self._finalize_leg(session, leg))
                # the next leg starts with a clean slate
                session.leg = leg.index + 1
                session.files = {}
                session.file_paths = {}
                session.started_at = None
                session.stopped_at = None
                session.recording = False
                session.errors = []
            session.bridge_key = key
            # the peer of the current bridge: it is needed when the bridge
            # is left and the event does not name the other channel
            session.leg_peer = far
            await self._start_recording(session)
            # Asterisk is asked about the channels of the PBX now: the
            # picture of the call is needed when the leg is written.  The
            # query runs in the background - the recorder must be attached
            # to the channel without a delay.
            self._ask_for_the_picture(session, key)
            return

        if state == "unlink":
            if session.bridge_key and session.bridge_key != key:
                # the bridge of an older leg - not ours
                return
            if not self.cfg.recording.split_on_transfer:
                # The whole call is one recording: the leg goes on, also
                # when the call is transferred.
                self.log.info(
                    "the channel %s leaves the bridge of %s: the recording goes on",
                    session.channel,
                    far,
                )
                return
            if far and not self._is_real_peer(far):
                # the middle of the call (the Local channels of a
                # transfer): the leg goes on, the recording is not stopped
                self.log.info(
                    "the channel %s leaves the bridge of %s: the leg goes on",
                    session.channel,
                    far,
                )
                session.bridge_key = ""
                return
            session.stopped_at = session.stopped_at or _utcnow()
            # The channel is still alive here: stopping the recorder now
            # flushes the files.
            await self._stop_recording(session)
            leg = self._snapshot_leg(session)
            if self._claim_leg(session, leg):
                self._spawn(self._finalize_leg(session, leg))
            session.bridge_key = ""

    def _snapshot_leg(self, session: CallSession) -> CallLeg:
        """A copy of the state of the current leg.

        The upload takes seconds, the call goes on.  The leg is therefore
        copied before it is handed over to the upload, so that a transfer
        that happens in the meantime does not mix the two legs.
        """

        return CallLeg(
            index=session.leg,
            bridge_key=session.bridge_key,
            peer=session.peer,
            started_at=session.started_at,
            stopped_at=session.stopped_at,
            files=dict(session.files),
            wav_path=session.wav_path,
            recording=session.recording,
            # the errors that happened up to now belong to this leg
            errors=list(session.errors),
        )

    async def _send_action(self, action: Dict[str, str], as_list: bool = False):
        """Send an AMI action and wait for the answer of Asterisk.

        With ``as_list`` the answer is the list of the messages of the
        action - an action that answers with a series of events (the
        channels of the PBX) needs it.
        """

        if self.manager is None:
            raise RuntimeError("no AMI connection")
        timeout = max(1.0, float(self.cfg.ami.action_timeout))
        if as_list:
            return await asyncio.wait_for(
                self.manager.send_action(action, as_list=True), timeout=timeout
            )
        return await asyncio.wait_for(self.manager.send_action(action), timeout=timeout)

    async def _stop_recording(self, session: CallSession) -> None:
        """Stop the MixMonitor of the current leg - it flushes the file.

        The action is best effort: when the channel is already gone,
        Asterisk closes the recorder with the channel and writes the files
        all the same.  The only thing that must not happen is a stop with an
        **empty** MixMonitorID: Asterisk would then stop the *first*
        MixMonitor of the channel, and that may be the one of the dialplan.
        """

        if session.starting:
            # The MixMonitor action is still on its way to Asterisk: there
            # is no recorder to stop yet.  The stop happens as soon as
            # Asterisk answers - a stop now would stop nothing at all (or
            # the recorder of the dialplan).
            session.stop_pending = True
            self.log.info(
                "the recorder of %s is stopped as soon as Asterisk answers",
                session.channel,
            )
            return
        if not session.recording or self.manager is None:
            return
        session.recording = False
        try:
            # The Channel is mandatory: without it Asterisk answers
            # "No channel specified" and the file is never flushed.  The
            # MixMonitorID is the id of *our* recorder - Asterisk looks the
            # monitor up with it and stops that one.  It must not be the
            # uniqueid of the channel: Asterisk knows the monitor under
            # its own id, and the stop would be answered with "Could not
            # stop monitoring channel".
            action = {
                "Action": "StopMixMonitor",
                "Channel": session.channel,
            }
            if session.mixmonitor_id:
                action["MixMonitorID"] = session.mixmonitor_id
            elif session.uniqueid:
                # Asterisk did not answer with the id of the recorder.  The
                # uniqueid of the channel is the id of the monitor on the
                # older Asterisk versions; on the newer ones the lookup
                # fails and nothing is stopped - which is the safe way:
                # the recorder of the dialplan keeps running.
                action["MixMonitorID"] = session.uniqueid
                self.log.info(
                    "the id of the recorder of %s is unknown, the uniqueid of "
                    "the channel is sent instead (Asterisk stops the recorder "
                    "only when it knows it under that id)",
                    session.channel,
                )
            else:
                self.log.warning(
                    "neither the id of the recorder nor the uniqueid of %s are "
                    "known: the recorder is not stopped by hand, Asterisk closes "
                    "it with the channel",
                    session.channel,
                )
                return
            response = await self._send_action(action)
            if getattr(response, "success", False):
                self.log.info(
                    "recording stopped on %s (leg %d)", session.channel, session.leg
                )
            else:
                message = _header(response, "Message") or str(response)
                lowered = message.lower()
                if "no such channel" in lowered:
                    # The channel is already gone.  Asterisk closes the
                    # recorder with the channel and writes the files.
                    self.log.info(
                        "the channel %s was already destroyed, Asterisk flushes "
                        "the recording itself",
                        session.channel,
                    )
                elif "could not stop monitoring" in lowered:
                    # Asterisk did not find our recorder under that id: it
                    # closes the recorder with the channel all the same.
                    self.log.info(
                        "Asterisk did not find the recorder of %s (it closes it "
                        "with the channel)",
                        session.channel,
                    )
                else:
                    self.log.warning(
                        "StopMixMonitor rejected on %s: %s",
                        session.channel,
                        message,
                    )
        except asyncio.TimeoutError:
            self.log.error(
                "StopMixMonitor timed out on %s after %ds",
                session.channel,
                self.cfg.ami.action_timeout,
            )
        except Exception as exc:
            self.log.error(
                "StopMixMonitor failed on %s: %s", session.channel, exc
            )

    async def _on_hangup_request(self, message, event: str = "HangupRequest") -> None:
        """The channel is about to hang up: stop the recorder now.

        ``HangupRequest`` and ``SoftHangupRequest`` are sent before the
        channel is destroyed.  That is the only moment in which the
        recorder can still be stopped by hand, and the only moment in
        which Asterisk writes the header of the WAV files.

        The same events are sent for the **far end** of the call.  That is
        even earlier: when the peer hangs up, our channel is torn down in
        the same moment, and the recorder is stopped while the channel is
        still alive.

        A ``HangupRequest`` means that the channel is really going away:
        the leg of the call is over and its row is written **now**.  The
        order in which Asterisk tears a call down must not decide whether
        a call shows up in the calls table: the far end that hangs up and
        the channel that is destroyed give the same result.
        """

        final = event == "HangupRequest"
        channel = _header(message, "Channel")
        session = self.sessions.get(channel)
        if session is not None:
            if not session.recording:
                if final:
                    self._finish_leg(session)
                return
            self.log.info(
                "the channel %s hangs up, stopping the recorder", channel
            )
            await self._stop_recording(session)
            if final:
                self._finish_leg(session)
            return

        linkedid = _header(message, "Linkedid")
        if channel.lower().startswith("local/"):
            # The Local channels of a transfer are the middle of the call:
            # Asterisk destroys them and makes new ones when the call is
            # transferred.  Their hangup is not the end of the call - the
            # leg of the monitored channel goes on.  (A Local channel of
            # the detection table was handled above: it is our own
            # channel.)
            self.log.info(
                "the local channel %s is gone, the leg of the call goes on",
                channel,
            )
            return
        # The dict is copied: the Hangup event of the channel is handled
        # while this handler waits for the answer of Asterisk, and it takes
        # the session out of the dict.  Iterating over the dict itself
        # would end in "dictionary changed size during iteration".
        for candidate in list(self.sessions.values()):
            if candidate.peer != channel and not (
                linkedid and candidate.linkedid and candidate.linkedid == linkedid
            ):
                continue
            if candidate.recording:
                self.log.info(
                    "the far end %s hangs up, stopping the recorder of %s",
                    channel,
                    candidate.channel,
                )
                await self._stop_recording(candidate)
            if final:
                self._finish_leg(candidate)

    async def _on_hangup(self, message) -> None:
        channel = _header(message, "Channel")
        session = self.sessions.pop(channel, None)
        if session is None:
            return
        session.stopped_at = session.stopped_at or _utcnow()
        session.hangup_cause = _header(message, "Cause")
        self.log.info(
            "call on %s ended (cause %s)", channel, session.hangup_cause or "?"
        )
        # The channel is usually already destroyed here, but the recorder
        # is stopped anyway: on some Asterisk versions the channel still
        # exists when the Hangup event is sent.
        await self._stop_recording(session)
        self._finish_leg(session)

    async def _on_cdr(self, message) -> None:
        """The CDR of a finished call: the last event of a call.

        It closes a leg whose Hangup event was lost - the AMI connection
        dropped, the channel was destroyed in a way Asterisk does not
        report.  Without it the call would stay open until the reaper
        finds it, hours later.
        """

        channel = _header(message, "Channel")
        session = self.sessions.get(channel)
        if session is None:
            return
        # The CDR is what Asterisk thinks of the call: it is the
        # calibration of the numbers and of the direction.
        self.log.info(
            "the CDR of %s: src=%s dst=%s exten=%s context=%s linkedid=%s "
            "disposition=%s duration=%s",
            channel,
            _header_any(message, "Source", "CallerIDNum") or "?",
            _header_any(message, "Destination", "Called") or "?",
            _header(message, "Exten") or "?",
            _header(message, "Context") or "?",
            _header(message, "Linkedid") or "?",
            _header(message, "Disposition") or "?",
            _header(message, "Duration") or "?",
        )
        self.log.info("the CDR of %s arrived, the call is over", channel)
        await self._stop_recording(session)
        self._finish_leg(session)

    # -------------------------------------------------------------- recording

    def _clean_stale_files(self) -> None:
        """Remove the files of the calls that were recorded before.

        A call whose recorder was not stopped leaves its files behind:
        they are useless (Asterisk never closed them) and the recording
        directory grows without bound.  Only the files of the recorder
        itself are touched - they all begin with the prefix of the
        configuration - and only the ones that are older than the start
        of the service: a file of a call that is running now is kept.
        """

        if not self.cfg.recording.cleanup_stale_files:
            return
        prefix = _SAFE_NAME.sub("", self.cfg.recording.filename_prefix or "mango")
        if not prefix:
            return
        removed = 0
        for directory in self._recording_dirs():
            try:
                entries = sorted(directory.glob(prefix + "_*"))
            except OSError as exc:
                self.log.warning("cannot read %s: %s", directory, exc)
                continue
            for path in entries:
                try:
                    if not path.is_file():
                        continue
                    if path.stat().st_mtime >= self.started_at:
                        # a file of a call that is running now
                        continue
                    path.unlink()
                    removed += 1
                except OSError as exc:
                    self.log.warning("cannot delete %s: %s", path, exc)
        if removed:
            self.log.info(
                "%d file(s) of the former calls are removed from the recording "
                "directory",
                removed,
            )

    def _check_directories(self) -> None:
        """Tell where the recordings are written and where they are looked for.

        The recorder only uses the directories of its configuration: it
        writes its files there (with the full path) and looks for them
        there.  The monitored directory of Asterisk is only read when a
        path to an asterisk.conf is configured.
        """

        self.monitored_dir = self._read_monitored_dir()
        self.log.info(
            "recording directory: %s", self.cfg.recording.directory
        )
        if self.cfg.recording.use_absolute_paths:
            self.log.info(
                "Asterisk writes the recordings into %s (the full path is "
                "given to the MixMonitor action)",
                self.cfg.recording.directory,
            )
        if self.monitored_dir:
            self.log.info(
                "asterisk monitored directory: %s", self.monitored_dir
            )
        elif self.cfg.recording.asterisk_conf:
            self.log.warning(
                "the monitored directory of Asterisk is unknown: %s could not "
                "be read - the recordings are only looked for in %s and in the "
                "directories of recording.extra_directories",
                self.cfg.recording.asterisk_conf,
                self.cfg.recording.directory,
            )

        for directory in self._recording_dirs():
            if not directory.exists():
                self.log.warning(
                    "the directory %s does not exist", directory
                )
            elif not os.access(directory, os.W_OK):
                self.log.warning(
                    "the directory %s cannot be written by this user", directory
                )

    def _read_monitored_dir(self) -> str:
        """The monitored directory of the PBX, from its asterisk.conf.

        Only when a path to an asterisk.conf is configured: the recorder
        does not go looking for one.
        """

        configured = self.cfg.recording.asterisk_conf
        if not configured:
            return ""
        monitored = asterisk_monitored_dir(configured)
        if monitored:
            return monitored
        for path in _ASTERISK_CONF_CANDIDATES:
            if path == configured:
                continue
            monitored = asterisk_monitored_dir(path)
            if monitored:
                self.log.info("the asterisk.conf of the PBX is %s", path)
                return monitored
        return ""

    def _base_name(self, session: CallSession, leg_index: Optional[int] = None) -> str:
        """The name of the files of a leg.

        The name carries the ids of the call, so that a file is found again
        in the log of Asterisk with a search for the id of the call::

            mango_<crmid>_<uniqueid>_<linkedid>[_<leg>]

        The ids are written the way Asterisk writes them
        (``1797241094.19578``): a search for the linkedid in the log of
        Asterisk finds the files of the call in the recording directory
        with the same search::

            grep 1797241076.19570 /var/log/asterisk/messages
            ls /var/spool/asterisk/monitor/dan/ | grep 1797241076.19570
        """

        unique = _SAFE_ID.sub("", session.uniqueid or "").lstrip(".")
        if not unique:
            unique = uuid.uuid4().hex[:12]
        unique = unique[:_MAX_ID_LENGTH]
        linked = _SAFE_ID.sub("", session.linkedid or "").lstrip(".")[:_MAX_ID_LENGTH]
        prefix = _SAFE_NAME.sub("", self.cfg.recording.filename_prefix) or "mango"
        index = session.leg if leg_index is None else leg_index
        # the second leg of a transferred call needs its own name
        suffix = f"_{index}" if index > 1 else ""

        head = f"{prefix}_{session.row.crmid}_{unique}"
        if not linked:
            return (head + suffix)[:_MAX_BASE_NAME]
        name = f"{head}_{linked}{suffix}"
        if len(name) <= _MAX_BASE_NAME:
            return name
        # the name is too long: the linkedid is cut - the uniqueid and the
        # leg must always be there
        room = _MAX_BASE_NAME - len(head) - len(suffix) - 1
        if room < 4:
            return (head + suffix)[:_MAX_BASE_NAME]
        return f"{head}_{linked[:room]}{suffix}"

    async def _start_recording(self, session: CallSession) -> None:
        """Attach a MixMonitor recorder to the running channel."""

        if (
            session.recording
            or session.starting
            or session.stopped_at
            or self.manager is None
        ):
            return
        session.starting = True
        # The answer of Asterisk wakes the tasks that wait for the
        # recorder: the leg of the call can be closed while the action is
        # on its way.
        event = asyncio.Event()
        session.start_event = event

        base = self._base_name(session)
        directory = Path(self.cfg.recording.directory)
        # Asterisk writes a relative name into its monitored directory,
        # which is not always the directory of the recorder.  The full path
        # makes both the same.
        absolute = self.cfg.recording.use_absolute_paths
        options: List[str] = []
        action: Dict[str, str] = {
            "Action": "MixMonitor",
            "Channel": session.channel,
        }

        if self.cfg.recording.mode == "interleave":
            raw_name = f"{base}.raw"
            session.files["raw"] = raw_name
            action["File"] = str(directory / raw_name) if absolute else raw_name
            options.append("D")
        else:
            rx_name = f"{base}-rx.wav"
            tx_name = f"{base}-tx.wav"
            session.files["rx"] = rx_name
            session.files["tx"] = tx_name
            options.append(f"r({directory / rx_name if absolute else rx_name})")
            options.append(f"t({directory / tx_name if absolute else tx_name})")

        if self.cfg.recording.mixmonitor_options:
            options.extend(_split_options(self.cfg.recording.mixmonitor_options))
        if self.cfg.recording.request_mixmonitor_id:
            # Asterisk stores the id of the recorder in this channel
            # variable and answers the action with it.
            options.append(f"i({MIXMONITOR_ID_VAR})")
        # The options are NOT separated by commas.  Asterisk splits the
        # arguments of the MixMonitor application at every comma that is not
        # inside brackets: with "r(a),t(b)" the application would see
        # "r(a)" as its options and "t(b)" as its *command* - the transmit
        # file would never be written and every option behind the comma
        # (the id of the recorder) would be lost.
        action["Options"] = "".join(options)

        try:
            response = await self._send_action(action)
        except asyncio.TimeoutError:
            session.starting = False
            event.set()
            self.log.error(
                "MixMonitor timed out for %s after %ds",
                session.channel,
                self.cfg.ami.action_timeout,
            )
            session.errors.append("mixmonitor timeout")
            await self._after_start(session)
            return
        except Exception as exc:
            session.starting = False
            event.set()
            self.log.error("MixMonitor action failed for %s: %s", session.channel, exc)
            session.errors.append(f"mixmonitor exception: {exc}")
            await self._after_start(session)
            return

        session.starting = False
        event.set()
        if getattr(response, "success", False):
            session.recording = True
            session.started_at = _utcnow()
            # The id of our recorder.  Without it Asterisk would stop the
            # first MixMonitor of the channel - that may be the one of the
            # dialplan.
            session.mixmonitor_id = _header(response, "MixMonitorID")
            self.log.info(
                "recording started on %s (leg %d) -> %s",
                session.channel,
                session.leg,
                ", ".join(session.files.values()),
            )
            if not session.mixmonitor_id:
                self.log.warning(
                    "Asterisk did not answer with the id of the recorder on %s "
                    "(the 'i' option is not supported?): the uniqueid of the "
                    "channel is sent to StopMixMonitor instead, so no other "
                    "MixMonitor of the channel is stopped",
                    session.channel,
                )
        else:
            message = _header(response, "Message") or str(response)
            self.log.error("MixMonitor rejected for %s: %s", session.channel, message)
            session.errors.append(f"mixmonitor: {message}")

        # The leg of the call may have been closed while the action was on
        # its way: the recorder has to be stopped and the leg written now.
        await self._after_start(session)

    async def _wait_for_start(self, session: CallSession) -> None:
        """Wait until Asterisk has answered the MixMonitor action.

        The recorder of a leg is attached while the leg is running: a
        transfer that happens in the same moment must not start the next
        leg before the recorder of the current one is known - two
        recorders on one channel would write two sets of files and only
        one of them could be stopped.
        """

        event = session.start_event
        if event is None or not session.starting:
            return
        await event.wait()

    async def _after_start(self, session: CallSession) -> None:
        """What has to be done when the MixMonitor action is answered.

        The leg of the call can be closed while the action is on its way
        (the far end hangs up in the same moment).  The recorder is then
        stopped right away - Asterisk writes the header of the WAV files
        only when the recorder is stopped - and the leg is written.
        """

        if session.stop_pending or session.finish_pending:
            session.stop_pending = False
            await self._stop_recording(session)
        if session.finish_pending:
            session.finish_pending = False
            self._finish_leg(session)

    # -------------------------------------------------------------- finalize

    def _claim_leg(self, session: CallSession, leg: CallLeg) -> bool:
        """Take a leg for the finalization.

        The leg is claimed **now**, not in the task that does the work: the
        far end can hang up and the channel be destroyed in the same
        moment, and both events would write a row for the same leg.
        """

        if leg.index in session.finalized_legs:
            return False
        session.finalized_legs.add(leg.index)
        return True

    def _finish_leg(self, session: CallSession) -> None:
        """Close the current leg of a call: write its row and upload it.

        It is called when the call is over - the channel hangs up, the far
        end hangs up or the CDR of the call arrives.  The row of a call
        must not depend on the order in which Asterisk tears the call down.
        """

        if session.starting:
            # The MixMonitor action is still on its way to Asterisk.  The
            # leg is closed when the answer arrives: the names of the
            # files are only known then, and the recorder has to be
            # stopped before the files are read.
            session.finish_pending = True
            self.log.info(
                "the leg %d of %s is closed as soon as the recorder has "
                "started",
                session.leg,
                session.channel,
            )
            return
        session.finish_pending = False
        session.stopped_at = session.stopped_at or _utcnow()
        leg = self._snapshot_leg(session)
        if not leg.files and session.legs:
            # every leg is already closed - there is nothing left to do
            return
        if not self._claim_leg(session, leg):
            return
        self._spawn(self._finalize_leg(session, leg))

    async def _finalize(self, session: CallSession) -> None:
        """The channel is gone: stop the recorder and finish the leg."""

        await self._stop_recording(session)
        self._finish_leg(session)

    async def _store_call(
        self,
        session: CallSession,
        meta,
        json_body: str,
        wav_name: str,
        leg: Optional[CallLeg] = None,
        status: str = STATUS_PENDING,
    ) -> Optional[int]:
        """Write the call into the calls table.

        A call that cannot be written is reported: the calls table is the
        history of the monitored calls, a call that is missing there is lost.
        """

        call_id = await asyncio.to_thread(
            self.store.create, session, meta, json_body, wav_name, status, leg
        )
        if call_id is None:
            self.log.error(
                "the call %s is NOT in the calls table %s - see the error above",
                session.channel,
                getattr(self.store, "table_name", "detectionm_calls"),
            )
        else:
            # The row is written **before** the upload: the retry loop must
            # not pick it up while the call is being uploaded, the call
            # would be uploaded twice.
            self._in_flight.add(call_id)
        return call_id

    async def _finalize_leg(
        self, session: CallSession, leg: Optional[CallLeg] = None
    ) -> None:
        """Finish the current leg: merge, upload, store and delete.

        The leg is claimed by the caller (see ``_claim_leg``): two events
        can close the same leg - the far end hangs up and the channel is
        destroyed in the same moment - and only one of them may write the
        row.
        """

        leg = leg or self._snapshot_leg(session)

        wav_path: Optional[Path] = None
        result: Optional[UploadResult] = None
        call_id: Optional[int] = None
        keep_wav = False
        try:
            # The picture of the call is waited for: it says which channels
            # the call has and which one it came from.
            await self._wait_for_the_picture(session)
            self._log_call_picture(session)
            # The direction is resolved first: an internal call is detected,
            # but it is never uploaded.
            try:
                direction, source = self._resolve_direction(session)
            except Exception as exc:
                # A direction that cannot be resolved is a warning, not a
                # lost call: the row of the call is written all the same.
                self.log.exception(
                    "cannot resolve the direction of %s", session.channel
                )
                leg.errors.append(f"direction: {exc}")
                direction = self.cfg.detection.default_direction.upper()
                source = "default"
            session.direction = direction
            session.direction_source = source

            meta = self._safe_meta(session, leg)
            json_body = self._safe_payload(meta)

            if session.skip:
                self.log.info(
                    "%s is skipped: %s", session.channel, session.skip_reason
                )
                leg.errors.append(session.skip_reason)
                # The call is tracked: the row of the calls table says why
                # it was not uploaded.  An internal call is not a customer
                # call: it does not belong into the diary of MANGO.
                call_id = await self._store_call(
                    session, meta, json_body, "", leg, status=STATUS_SKIPPED
                )
                await asyncio.to_thread(
                    self.store.mark_skipped, call_id, session.skip_reason
                )
                self.log.info(
                    "%s is an internal call - it is not uploaded, but it is "
                    "tracked in the calls table",
                    session.channel,
                )
                return

            if not leg.files:
                self.log.warning(
                    "no recording was started for %s (leg %d): the recorder was "
                    "never attached to the channel",
                    session.channel,
                    leg.index,
                )
                call_id = await self._store_call(session, meta, json_body, "", leg)
                await asyncio.to_thread(
                    self.store.finish,
                    call_id,
                    None,
                    "no recording was started",
                )
                return

            # The call is stored before the recording is looked for: a call
            # that cannot be uploaded has to be visible in the table all the
            # same.
            wav_name = f"{self._base_name(session, leg.index)}.wav"
            call_id = await self._store_call(
                session, meta, json_body, wav_name, leg
            )

            sources = await self._wait_for_files(session, leg)
            if not sources:
                self.log.warning(
                    "recording of %s is not ready after %ds",
                    session.channel,
                    self.cfg.recording.wait_for_file_seconds,
                )
                self._log_missing_files(session, leg)
                leg.errors.append("recording files not ready")
                await asyncio.to_thread(
                    self.store.finish,
                    call_id,
                    None,
                    "the recording files were not found",
                )
                return

            wav_path = self._build_stereo(session, leg)
            if wav_path is None:
                # The errors of the leg are written into the row: they say
                # why the recording could not be built.
                reason = "; ".join(leg.errors) or "the recording could not be built"
                await asyncio.to_thread(
                    self.store.finish,
                    call_id,
                    None,
                    reason,
                )
                return

            result = await asyncio.to_thread(
                self.mango.upload, wav_path, None, None, json_body
            )
            if result.ok:
                self.log.info(
                    "upload ok for %s (leg %d, request_id=%s, result=%s, %s)",
                    session.channel,
                    leg.index,
                    result.request_id,
                    result.result_code,
                    _size(self._file_size(wav_path)),
                )
            else:
                self.log.error(
                    "upload failed for %s (leg %d): %s (http %s)",
                    session.channel,
                    leg.index,
                    result.error,
                    result.http_status,
                )
                leg.errors.append(f"upload: {result.error}")
                keep_wav = self.cfg.recording.keep_failed_files
                if keep_wav:
                    self.log.info(
                        "keeping %s for a later retry", wav_path.name
                    )
            await asyncio.to_thread(self.store.finish, call_id, result)
        except Exception as exc:
            self.log.exception("error while finalizing %s", session.channel)
            # the type of the exception is written too: an exception without
            # a message ("finalize: ") does not say anything.
            leg.errors.append(f"finalize: {type(exc).__name__}: {exc}")
            if call_id:
                await asyncio.to_thread(self.store.finish, call_id, result, str(exc))
        finally:
            # The call is not being uploaded any more: the retry loop may
            # take its row now (it is "done" or "failed" by then).
            if call_id is not None:
                self._in_flight.discard(call_id)
            self._cleanup(session, leg, wav_path, keep_wav=keep_wav)
            self._audit(session, leg, result, call_id)
            self._close_leg(session, leg)

    def _close_leg(self, session: CallSession, leg: CallLeg) -> None:
        """The leg is done: remember it and get ready for the next one."""

        session.legs.append(leg)
        if session.leg <= leg.index:
            # the session still stands on this leg: it is reset for the
            # next one.  A leg that was already closed by a transfer does
            # not touch the state of the new leg.
            session.leg = leg.index + 1
            session.bridge_key = ""
            session.files = {}
            session.file_paths = {}
            session.wav_path = None
            session.started_at = None
            session.stopped_at = None
            session.recording = False
            session.starting = False
            # the errors of the closed leg do not belong to the next one
            session.errors = []

    # ------------------------------------------------------- the recordings

    def _recording_dirs(self) -> List[Path]:
        """The directories that hold the recordings.

        Only the directories of the configuration are used: the recorder
        writes its files there (with the full path) and looks for them
        there.
        """

        dirs: List[Path] = []
        candidates = [
            self.cfg.recording.directory,
            *(self.cfg.recording.extra_directories or ()),
        ]
        if self.monitored_dir:
            candidates.append(self.monitored_dir)
        for path in candidates:
            if not path:
                continue
            directory = Path(path)
            if directory not in dirs:
                dirs.append(directory)
        return dirs

    @staticmethod
    def _find_in_directory(directory: Path, name: str) -> Optional[Path]:
        """The file in a directory, exactly or with an added extension."""

        candidate = directory / name
        if candidate.is_file():
            return candidate
        # Asterisk may add an extension: name.wav -> name.wav.wav
        try:
            matches = sorted(directory.glob(name + "*"))
        except OSError:
            return None
        for match in matches:
            if match.is_file():
                return match
        return None

    def _find_file(self, name: str) -> Optional[Path]:
        """Where the file of Asterisk really is.

        Only the directories of the configuration are looked at.
        """

        if not name:
            return None
        for directory in self._recording_dirs():
            path = self._find_in_directory(directory, name)
            if path is not None:
                return path
        if self.cfg.recording.search_spool:
            return self._search_spool(name)
        return None

    def _search_spool(self, name: str) -> Optional[Path]:
        """The last resort: the whole spool of Asterisk is searched."""

        root = Path("/var/spool/asterisk")
        if not root.is_dir():
            return None
        visited = 0
        for dirpath, _dirnames, filenames in os.walk(root):
            visited += 1
            if visited > 2000:
                self.log.warning("the spool of Asterisk is too big to search")
                return None
            for filename in filenames:
                if filename.startswith(name):
                    return Path(dirpath) / filename
        return None

    def _resolve_files(self, files: Dict[str, str]) -> Dict[str, Path]:
        """Find every recording file, wherever Asterisk has put it."""

        found: Dict[str, Path] = {}
        for key, name in files.items():
            path = self._find_file(name)
            if path is not None:
                found[key] = path
        return found

    def _log_missing_files(self, session: CallSession, leg: CallLeg) -> None:
        """Tell where the files were looked for - and what is there."""

        expected = ", ".join(leg.files.values()) or "-"
        self.log.warning(
            "the recording files of %s (leg %d) are not there: %s",
            session.channel,
            leg.index,
            expected,
        )
        for name in leg.files.values():
            path = self._find_file(name)
            if path is None:
                self.log.warning("  %s: not found", name)
                continue
            size = self._file_size(path)
            try:
                complete = audio.wav_is_complete(path)
            except OSError:
                complete = False
            if not size:
                self.log.warning(
                    "  %s: empty - the recorder got no media at all", name
                )
                continue
            self.log.warning(
                "  %s: %s, the header is %s",
                name,
                _size(size),
                "complete" if complete else "not complete - Asterisk did not "
                "close the file (the recorder was not stopped?)",
            )
        for directory in self._recording_dirs():
            try:
                names = sorted(item.name for item in directory.iterdir())
            except OSError as exc:
                self.log.warning("  %s: cannot be read (%s)", directory, exc)
                continue
            self.log.warning(
                "  %s: %d file(s)%s",
                directory,
                len(names),
                (": " + ", ".join(names[:10])) if names else "",
            )

    async def _wait_for_files(
        self, session: CallSession, leg: CallLeg
    ) -> List[Path]:
        """Wait until every recording file exists and is finished.

        A file is finished when it does not grow any more **and** Asterisk has
        closed it: the sizes in the WAV header are only filled in when the
        file is closed.  A file that is read too early looks like an empty
        recording.
        """

        deadline = time.monotonic() + self.cfg.recording.wait_for_file_seconds
        expected = len(leg.files)
        previous: Dict[str, Optional[int]] = {}
        while time.monotonic() < deadline:
            leg.file_paths = await asyncio.to_thread(
                self._resolve_files, leg.files
            )
            sizes: Dict[str, Optional[int]] = {}
            for key, path in leg.file_paths.items():
                try:
                    sizes[key] = path.stat().st_size
                except OSError:
                    sizes[key] = None
            if len(leg.file_paths) == expected and all(
                value is not None for value in sizes.values()
            ):
                if previous and all(
                    sizes[key] == previous.get(key) for key in sizes
                ):
                    if await asyncio.to_thread(self._files_are_finished, leg.file_paths):
                        self.log.info(
                            "the recording files of %s (leg %d) are ready: %s",
                            session.channel,
                            leg.index,
                            ", ".join(
                                f"{key}={path.name} ({_size(sizes.get(key))})"
                                for key, path in sorted(leg.file_paths.items())
                            ),
                        )
                        return list(leg.file_paths.values())
            previous = sizes
            await asyncio.sleep(0.5)
        return []

    @staticmethod
    def _files_are_finished(paths: Dict[str, Path]) -> bool:
        """True when Asterisk closed every file (the WAV header is final)."""

        for path in paths.values():
            try:
                if not audio.wav_is_complete(path):
                    return False
            except OSError:
                return False
        return True

    def _build_stereo(self, session: CallSession, leg: CallLeg) -> Optional[Path]:
        """Convert the MixMonitor output into a stereo WAV."""

        directory = Path(self.cfg.recording.directory)
        base = self._base_name(session, leg.index)
        out_path = directory / f"{base}.wav"
        rx_first = self.cfg.recording.stereo_order != "tx_rx"

        try:
            if self.cfg.recording.mode == "interleave":
                info = audio.raw_to_wav(
                    leg.file_paths["raw"],
                    out_path,
                    sample_rate=self.cfg.recording.raw_sample_rate,
                    channels=2,
                    sample_width=2,
                )
            else:
                info = audio.merge_stereo(
                    leg.file_paths["rx"],
                    leg.file_paths["tx"],
                    out_path,
                    rx_first=rx_first,
                )
        except audio.AudioError as exc:
            self.log.error("cannot build the stereo WAV for %s: %s", session.channel, exc)
            leg.errors.append(str(exc))
            return None
        except KeyError as exc:
            self.log.error(
                "the recording of %s is incomplete: %s", session.channel, exc
            )
            leg.errors.append(f"missing recording file: {exc}")
            return None

        if info.duration < self.cfg.recording.min_duration_seconds:
            self.log.info(
                "recording of %s is too short (%.2fs), not uploaded",
                session.channel,
                info.duration,
            )
            session.errors.append("recording too short")
            return None
        if info.size_bytes > self.cfg.recording.max_upload_bytes:
            self.log.error(
                "recording of %s is %d bytes, over the %d byte limit",
                session.channel,
                info.size_bytes,
                self.cfg.recording.max_upload_bytes,
            )
            session.errors.append("recording too large")
            return None

        leg.wav_path = str(out_path)
        self.log.info(
            "stereo wav ready for %s (leg %d): %s (%d frames, %.2fs, %d Hz, %s)",
            session.channel,
            leg.index,
            out_path.name,
            info.frames,
            info.duration,
            info.sample_rate,
            _size(info.size_bytes),
        )
        return out_path

    # ------------------------------------------------------------- direction

    def _leg(self, channel: str) -> str:
        """Logical leg of a channel: both halves of a Local pair share it."""

        if channel.lower().startswith("local/"):
            return "local:" + base_channel(channel)
        return channel

    def _leg_upstream(self, leg: str, edges=None) -> set:
        """The legs that dialled this leg."""

        parents = set()
        for source, destination, _caller, _connected, _dialstring in (
            self.dial_edges if edges is None else edges
        ):
            if self._leg(destination) == leg:
                parents.add(self._leg(source))
        return parents

    def _find_origin(self, session: CallSession) -> Optional[str]:
        """Walk the call graph upstream to the leg the call came from."""

        leg = self._leg(session.channel)
        edges = self._call_edges(session)
        visited = set()
        current = leg
        while current and current not in visited:
            visited.add(current)
            parents = self._leg_upstream(current, edges)
            if not parents:
                return current
            current = sorted(parents)[0]
        return None

    def _origin_is_network(self, origin: str) -> Optional[bool]:
        """True when the origin leg looks like a network (trunk) channel."""

        if origin.startswith("local:"):
            return None
        base = base_channel(origin)
        for pattern in self.cfg.detection.network_channel_patterns:
            if fnmatch.fnmatch(origin, pattern) or fnmatch.fnmatch(base, pattern):
                return True

        # A trunk that is named after the number that was dialled
        # (SIP/00607-00000001) cannot be recognised by its name.  The Asterisk
        # context it was created in tells a trunk from an extension.
        contexts = self.cfg.detection.network_contexts
        if contexts:
            context = self.channel_info.get(origin, {}).get("context", "")
            if context:
                for pattern in contexts:
                    if fnmatch.fnmatch(context, pattern):
                        return True

        # The numbering plan decides it: a number inside the extension ranges
        # is an internal extension, every other number (00607) is a network
        # leg.  The length is part of the range, so 007 is not 7.
        ranges = parse_number_ranges(self.cfg.detection.extension_number_ranges)
        number = channel_number(origin)
        if ranges and number is not None:
            return not number_in_ranges(number, ranges)

        if number is None:
            # A leg without a number - a named peer like "SIP/sev_porno" -
            # can be neither: the same peer carries the calls in and out.
            # The direction is then decided by the role of the described
            # channel in the Dial event (it was called => IN).
            return None

        return False

    def _row_kind(self, row, channel: str) -> str:
        """What the detection table says about a channel.

        extension - the channel is the extension of the employee
        peer      - the channel is a peer that belongs to the employee
                    (the peer 00607 belongs to 307)
        network   - the channel is a trunk, there is no employee behind it
        unknown   - the table has no extension column
        """

        if row is None or "extension" not in self.table.columns:
            return "unknown"
        extension = (getattr(row, "extension", "") or "").strip()
        if not extension:
            return "network"
        number = channel_number(channel)
        if number is None or number == extension:
            return "extension"
        return "peer"

    def _classify_origin(self, origin: str) -> str:
        """What kind of leg the call came from.

        extension - one of your extensions: the employee placed the call
        peer      - an extension peer (00401-00999): the number that was
                    dialled decides then, see _peer_decision
        network   - a trunk: the call came in from the network
        unknown   - nothing is known about the leg
        """

        detection = self.cfg.detection
        number = channel_number(origin)

        # The detection table knows best: a row with an extension that is not
        # the number of the channel is a peer (00607 belongs to 307), a row
        # without an extension is a trunk.
        kind = self._row_kind(self.table.match(origin), origin)
        if kind != "unknown":
            return kind

        extension_ranges = parse_number_ranges(detection.extension_number_ranges)
        peer_ranges = parse_number_ranges(detection.peer_number_ranges)

        if number is not None and extension_ranges:
            if number_in_ranges(number, extension_ranges):
                return "extension"
        if number is not None and peer_ranges:
            if number_in_ranges(number, peer_ranges):
                return "peer"
        if number is not None and (extension_ranges or peer_ranges):
            # the numbering plan is configured: every other number belongs to
            # the network
            return "network"

        # no numbering plan, or no number in the name: the name patterns and
        # the Asterisk context decide
        is_network = self._origin_is_network(origin)
        if is_network is True:
            return "network"
        if is_network is False:
            return "extension"
        return "unknown"

    def _call_edges(self, session: CallSession) -> List[Tuple[str, str, str, str, str]]:
        """The dial edges that belong to the call of the session.

        The recorder sees the dial edges of the whole PBX.  The edges of
        another call must not decide the numbers of this one: the "to"
        number of an inbound call was the number an earlier call dialled.
        """

        channel = self._leg(session.channel)
        own = [
            edge
            for edge in self.dial_edges
            if self._leg(edge[0]) == channel or self._leg(edge[1]) == channel
        ]
        linkedid = session.linkedid or ""
        if not linkedid:
            return own
        legs = set(self.call_legs.get(linkedid) or [])
        edges: List[Tuple[str, str, str, str, str]] = []
        for edge in self.dial_edges:
            source, destination = edge[0], edge[1]
            if source in legs or destination in legs:
                edges.append(edge)
                continue
            for name in (source, destination):
                info = self.channel_info.get(name) or {}
                if info.get("linkedid", "") == linkedid:
                    edges.append(edge)
                    break
        # Nothing is known about the call: the edges of the channel
        # itself are the best that is known.
        return edges or own

    def _dialled_number(self, session: CallSession) -> str:
        """The number that was dialled to reach the far end of the call.

        The ``DialString`` of the Dial event carries the number that was
        dialled - the number the callee sees is something else (the PBX
        may present another caller id).  When the dialplan dials the
        access code of the channel, the extension behind that code is the
        number that was dialled.
        """

        dialled = self._dialled_extension(session)
        if dialled:
            return dialled
        terminal = self._terminal_connected(session)
        if terminal:
            return terminal
        # The channel that placed the call: the far end of that edge is the
        # number that was dialled (DestCallerIDNum of the dial event).
        for source, _destination, _caller, connected, _dialstring in self._call_edges(
            session
        ):
            if self._leg(source) == self._leg(session.channel) and connected:
                return connected
        return session.connected_line or ""

    def _dialled_extension(self, session: CallSession) -> str:
        """The extension that was dialled to reach the described channel.

        The ``DialString`` of the Dial event carries the number that was
        dialled: ``1010`` for ``Dial(SIP/1010)`` and ``89110840162`` for
        ``Dial(SIP/sev_porno/89110840162)``.  When that number is the access
        code of the channel itself, the extension behind the code is the
        number that was dialled: the peer ``00607`` belongs to the
        extension ``307``.
        """

        channel = self._leg(session.channel)
        for source, destination, _caller, _connected, dialstring in reversed(
            self._call_edges(session)
        ):
            if not dialstring:
                continue
            if (
                self._leg(destination) != channel
                and self._leg(source) != channel
            ):
                continue
            number = dialstring.rsplit("/", 1)[-1].strip()
            if not number.isdigit() and number != channel_extension(session.channel):
                # neither a number nor the name of the channel
                continue
            if number == (channel_extension(session.channel) or ""):
                # the access code of the channel: the extension behind it
                row = self.table.match(session.channel)
                extension = (getattr(row, "extension", "") or "").strip()
                if extension:
                    return extension
            return number
        return ""

    def _is_our_extension(self, number: str) -> bool:
        """The number is one of the extensions of the PBX.

        The detection table knows them: the ``extension`` column of a row is
        the extension of the employee behind the channel.  The numbering
        plan knows them too.
        """

        if not number:
            return False
        ranges = parse_number_ranges(self.cfg.detection.extension_number_ranges)
        if ranges and number_in_ranges(number, ranges):
            return True
        for row in self.table.rows:
            extension = (getattr(row, "extension", "") or "").strip()
            if extension and extension == number:
                return True
        return False

    def _is_our_channel(self, channel: str) -> bool:
        """True when the channel belongs to one of our extensions.

        The detection table knows them (a row of the table is a channel of
        ours), the numbering plan knows them (the ranges of the extensions
        and of their peers).

        A channel that is neither is the middle of the call - it must not
        decide whether the call left the PBX.
        """

        if not channel:
            return False
        if self.table.match(channel) is not None:
            return True
        number = channel_number(channel)
        if not number:
            return False
        if self._is_our_extension(number):
            return True
        peers = parse_number_ranges(self.cfg.detection.peer_number_ranges)
        return bool(peers) and number_in_ranges(number, peers)

    def _internal_call(self, session: CallSession) -> Optional[Tuple[str, str]]:
        """The call goes from one of our extensions to another one.

        The employee called a colleague: the call is internal.  It is not
        uploaded and it does not belong into the calls table - unless
        ``detection.upload_internal_calls`` is on, then it is recorded and
        uploaded like every other call.
        """

        origin = session.origin or self._find_origin(session)
        if not origin:
            return None
        # The call must come from one of our extensions.  A trunk that
        # dials one of our extensions is a customer call, not an internal
        # one.
        if self._classify_origin(origin) != "extension":
            return None
        dialled = self._dialled_extension(session)
        if not dialled or not self._is_our_extension(dialled):
            return None
        # the number that was dialled is the far end of the call
        session.to_number = dialled
        if not self.cfg.detection.upload_internal_calls:
            session.skip = True
            session.skip_reason = (
                f"internal call: the dialled number {dialled} is one of our extensions"
            )
            return "IN", "ami:origin:internal:internal"
        # the call is uploaded all the same: the employee placed the call
        # to a colleague
        return "OUT", "ami:origin:internal"

    def _peer_decision(self, session: CallSession) -> Optional[Tuple[str, str]]:
        """The direction of a call whose first channel is an extension peer.

        The number that was dialled decides: 7 or 10 digits means the call
        went out, 3 or 4 digits an internal call that is not uploaded.
        """

        detection = self.cfg.detection
        dialled = self._dialled_number(session)
        length = len(dialled)

        if length and length in detection.peer_outbound_digit_lengths:
            return "OUT", "ami:origin:peer:outbound"

        if length and length in detection.peer_internal_digit_lengths:
            if not detection.upload_internal_calls:
                session.skip = True
                session.skip_reason = (
                    f"internal call: the dialled number {dialled} has {length} digits"
                )
                return "IN", "ami:origin:peer:internal"
            # the call is uploaded all the same: the employee placed the call
            return "OUT", "ami:origin:peer:internal"

        if not session.direction_source:
            self.log.warning(
                "the peer %s dialled %s (%d digits): the direction is unknown",
                session.origin or session.channel,
                dialled or "?",
                length,
            )
        return None

    def _far_end(self, session: CallSession) -> str:
        """The channel at the other end of the call.

        The middle of a call - a Local channel, a leg that somebody else
        dialled - is not the far end: the call went through it.
        """

        channel = self._leg(session.channel)
        edges = self._call_edges(session)
        dialled = {
            self._leg(destination)
            for _source, destination, _caller, _connected, _dialstring in edges
        }
        far = ""
        for source, destination, _caller, _connected, _dialstring in edges:
            if self._leg(source) == channel:
                candidate = destination
            elif self._leg(destination) == channel:
                candidate = source
            else:
                continue
            if self._leg(candidate) in dialled:
                # a leg that somebody dialled: the middle of the call
                continue
            far = candidate
        return far

    def _looks_like_network(self, channel: str) -> Optional[bool]:
        """True when the channel carries the calls of the network.

        Only the name patterns and the Asterisk context decide - the
        numbering plan is not used here: it would call every number that
        is not an extension a network channel, and the far end of a call
        that stays inside the PBX is just such a number.
        """

        if not channel:
            return None
        if channel.lower().startswith("local/"):
            return None
        base = base_channel(channel)
        for pattern in self.cfg.detection.network_channel_patterns:
            if fnmatch.fnmatch(channel, pattern) or fnmatch.fnmatch(base, pattern):
                return True
        contexts = self.cfg.detection.network_contexts
        if contexts:
            context = self.channel_info.get(channel, {}).get("context", "")
            if context:
                for pattern in contexts:
                    if fnmatch.fnmatch(context, pattern):
                        return True
        return None

    @staticmethod
    def _is_real_peer(channel: str) -> bool:
        """True when the channel is the other end of the call.

        A Local channel is not: Asterisk makes two of them and swaps them
        to connect the ends of a transferred call - they are the middle of
        the call, not its far end.
        """

        if not channel:
            return False
        return not channel.lower().startswith("local/")

    def _channel_decision(self, session: CallSession) -> Optional[Tuple[str, str]]:
        """The direction and the kind of a call, decided by the channels.

        The role of the described channel in the Dial event says where the
        call came from: it was the source, the employee called out; it was
        the destination, the call came in.  The far end of the call says
        whether the call left the PBX: a network channel means it did, any
        other channel means the call stayed inside - an internal call,
        which is never uploaded.
        """

        role = session.dial_direction
        if not role:
            return None
        far = self._far_end(session)
        if far and far.lower().startswith("local/"):
            # the far end is the middle of the call: the channels do not say
            return None
        if far and self._looks_like_network(far) is not True:
            # the call did not leave the PBX: it is an internal call
            if not self.cfg.detection.upload_internal_calls:
                session.skip = True
                session.skip_reason = (
                    f"internal call: the far end {far} is not a network channel"
                )
                return "IN", "ami:channel:internal"
            # the call is uploaded all the same: the role of the described
            # channel says where it came from
            return role, "ami:channel:role"
        return role, "ami:channel:role"

    def _origin_channel(self, linkedid: str, ends: List[str]) -> str:
        """The channel the call came from.

        The linkedid of a call is the uniqueid of its **oldest** channel:
        the channel whose uniqueid is the linkedid is the leg the call
        came from.  Without the picture of the PBX the first channel of
        the events is the best guess - the events of two channels do not
        always arrive in the order the channels appeared.
        """

        if linkedid:
            for channel, fields in (self.picture.get(linkedid) or {}).items():
                if fields.get("uniqueid") == linkedid:
                    return channel
        return ends[0] if ends else ""

    def _linkedid_decision(self, session: CallSession) -> Optional[Tuple[str, str]]:
        """The direction and the kind of a call, decided by its channels.

        The linkedid connects the channels of one call.  The first of them
        is the leg the call came from: a network channel means the call
        came in from the network, any other channel means the employee
        placed the call.  The far end says whether the call left the PBX:
        a network channel means it did, a channel of the detection table
        means the call stayed inside - an internal call, which is not
        uploaded (``detection.upload_internal_calls`` turns that off).

        **Only the channels we care about count**: the ones of the
        detection table and the ones of the network.  The Local channels
        of a transfer are the middle of the call, and a channel that only
        appears in the dialplan must not turn a call to a trunk into an
        internal one.

        No Dial event is needed for it.
        """

        legs = self.call_legs.get(session.linkedid) or []
        if not legs:
            return None
        # the Local channels are the middle of a call, never its ends
        ends = [leg for leg in legs if not leg.lower().startswith("local/")]
        if not ends:
            return None

        # where the call came from: the first channel of the call
        origin = self._origin_channel(session.linkedid, ends)

        # the far end: a trunk means the call left the PBX, a channel of
        # ours means it stayed inside.  Every other channel is the middle
        # of the call and is ignored.
        network = ""
        internal = ""
        for leg in ends:
            if leg == session.channel:
                continue
            if self._looks_like_network(leg) is True:
                network = leg
                break
            if not internal and self._is_our_channel(leg):
                internal = leg

        if network:
            # the call left the PBX
            if self._looks_like_network(origin) is True:
                return "IN", "ami:linkedid:network"
            return "OUT", "ami:linkedid:extension"

        if internal:
            # the call did not leave the PBX: it is an internal call
            if not self.cfg.detection.upload_internal_calls:
                session.skip = True
                session.skip_reason = (
                    f"internal call: the far end {internal} is not a network channel"
                )
                return "IN", "ami:linkedid:internal"
            # the call is uploaded all the same: the direction comes from
            # the leg the call came from
            self.log.info(
                "%s is an internal call (the far end %s is one of our own "
                "channels): it is recorded and uploaded all the same",
                session.channel,
                internal,
            )
            if self._looks_like_network(origin) is True:
                return "IN", "ami:linkedid:internal"
            return "OUT", "ami:linkedid:internal"

        if self._looks_like_network(origin) is True:
            return "IN", "ami:linkedid:network"
        return "OUT", "ami:linkedid:extension"

    def _internal_number(self, session: CallSession) -> Optional[Tuple[str, str]]:
        """The call goes to one of our own lines.

        The office forwards the calls of an employee to his cellphone: the
        number that is dialled is one of ours.  The call is internal - it
        does not belong into the diary of the customer calls - but it is
        tracked in the calls table.

        The numbers are learned from the calls the recorder sees (the
        number an employee presents) and may be written in the config file
        (``detection.internal_numbers``).

        **Only a call that one of our own channels placed is internal**: a
        customer that calls one of our numbers calls from the trunk, and
        that call is a customer call.
        """

        ranges = parse_number_ranges(self.cfg.detection.internal_numbers)
        if not ranges and not self._our_numbers:
            return None
        dialled = self._dialled_number(session)
        if not dialled:
            return None
        if dialled not in self._our_numbers and not number_in_ranges(dialled, ranges):
            return None
        if not self._placed_by_us(session, dialled):
            # somebody else dialled that number: a customer called us
            return None
        session.skip = True
        session.skip_reason = (
            f"internal call: the dialled number {dialled} is one of our own lines"
        )
        self.log.info(
            "%s calls %s: that number is one of our own lines, the call is "
            "internal and it is not uploaded",
            session.channel,
            dialled,
        )
        return "OUT", "ami:number:internal"

    def _placed_by_us(self, session: CallSession, dialled: str) -> bool:
        """True when one of our own lines placed the call to that number.

        The Dial event says who dialled it: one of our lines means the
        office placed the call (a forward), the trunk means a customer
        called us.
        """

        channel = self._leg(session.channel)
        for source, _destination, _caller, connected, _dialstring in reversed(
            self._call_edges(session)
        ):
            if connected != dialled:
                continue
            if self._leg(source) != channel:
                # another leg dialled that number: it is not our call
                continue
            return self._is_our_line(source)
        # no Dial event: the role of the channel in the call decides
        return self._is_our_line(session.channel) and session.dial_direction == "OUT"

    def _resolve_direction(self, session: CallSession) -> Tuple[str, str]:
        """Return (direction, source) for the call."""

        # A call to one of our own lines is an internal call: it is never a
        # customer call, whatever the channel or the rule says.
        internal = self._internal_number(session)
        if internal:
            return internal

        row_direction = getattr(session.row, "direction", None)
        if row_direction:
            return row_direction, "db"

        if self.cfg.detection.direction_rule == "linkedid":
            decision = self._linkedid_decision(session)
            if decision:
                return decision
            self.log.warning(
                "the channels of %s do not say where the call came from: "
                "using %s",
                session.channel,
                self.cfg.detection.default_direction.upper(),
            )
            return self.cfg.detection.default_direction.upper(), "default"

        if self.cfg.detection.direction_rule == "channel":
            decision = self._channel_decision(session)
            if decision:
                return decision
            self.log.warning(
                "the channels of %s do not say where the call came from: "
                "using %s",
                session.channel,
                self.cfg.detection.default_direction.upper(),
            )
            return self.cfg.detection.default_direction.upper(), "default"

        if self.cfg.detection.direction_rule == "origin":
            origin = self._find_origin(session)
            if origin:
                session.origin = origin
                kind = self._classify_origin(origin)

                if kind == "network":
                    return "IN", "ami:origin:network"
                if kind == "extension":
                    # The call comes from one of our extensions.  When the
                    # number that was dialled is one of ours as well, the
                    # employee called a colleague: an internal call, which
                    # is never uploaded.
                    internal = self._internal_call(session)
                    if internal:
                        return internal
                    return "OUT", "ami:origin:internal"
                if kind == "peer":
                    decision = self._peer_decision(session)
                    if decision:
                        return decision
                elif kind == "unknown" and origin.startswith("local:"):
                    self.log.warning(
                        "the origin of %s is a Local channel, direction is not clear",
                        session.channel,
                    )
                # unknown: the dial rule below decides

        # A call between two of our extensions is internal, whatever the rule
        # that decided the direction.
        internal = self._internal_call(session)
        if internal:
            return internal

        if session.dial_direction:
            return session.dial_direction, session.dial_direction_source

        return self.cfg.detection.default_direction.upper(), "default"

    def _terminal_connected(self, session: CallSession) -> Optional[str]:
        """The connected line of the far end of the call."""

        edges = self._call_edges(session)
        with_outgoing = {self._leg(source) for source, _, _, _, _ in edges}
        terminal = None
        for _source, destination, _caller, connected, _dialstring in edges:
            if self._leg(destination) in with_outgoing:
                continue
            if self._leg(destination) == self._leg(session.channel):
                continue
            terminal = connected or terminal
        return terminal

    def _resolve_numbers(self, session: CallSession) -> Tuple[str, str]:
        """Return (from, to) for the call."""

        from_number = session.from_number or ""
        to_number = session.to_number or ""

        origin = session.origin
        if origin and not origin.startswith("local:"):
            origin_info = self.channel_info.get(origin, {})
            if origin_info.get("caller_id"):
                from_number = origin_info["caller_id"]

        terminal = self._terminal_connected(session)
        if terminal:
            to_number = terminal
        if not to_number:
            # nothing else is known: the number that was dialled to reach
            # the described channel is its own number
            to_number = channel_number(session.channel) or ""

        return from_number or session.caller_id or "", to_number or session.connected_line or ""

    def _member_channel(self) -> int:
        """Which stereo track carries the employee (MANGO: 1 or -1)."""

        raw = str(self.cfg.mango.member_channel)
        if raw in ("1", "-1"):
            return int(raw)
        # auto: track 1 = received, track 2 = transmitted
        return 1 if self.cfg.mango.employee_side == "rx" else -1

    def _build_meta(
        self, session: CallSession, leg: Optional[CallLeg] = None
    ) -> CallMeta:
        if session.direction and session.direction_source:
            direction, source = session.direction, session.direction_source
        else:
            direction, source = self._resolve_direction(session)
        session.direction = direction
        session.direction_source = source

        if session.dial_direction and session.dial_direction != direction:
            self.log.info(
                "direction of %s is %s (%s), its Dial role says %s",
                session.channel,
                direction,
                source,
                session.dial_direction,
            )
        if source == "default":
            self.log.warning(
                "direction of %s is unknown, using %s",
                session.channel,
                direction,
            )

        from_number, to_number = self._resolve_numbers(session)
        started_at = session.started_at if leg is None else leg.started_at
        return CallMeta(
            crmid=session.row.crmid,
            member_id=getattr(session.row, "member_id", None),
            direction=direction,
            from_number=from_number,
            to_number=to_number,
            # MANGO gets the time of the server, not the time of Greenwich
            created=to_local(started_at or session.created_at, self.tz),
            member_channel=self._member_channel(),
            diarization=self.cfg.mango.diarization,
        )

    def _safe_meta(
        self, session: CallSession, leg: Optional[CallLeg] = None
    ) -> CallMeta:
        """The meta of a call, even when something in it goes wrong.

        The meta carries the direction and the numbers of the call.  When
        it cannot be built, a reduced one is used: the row of the call is
        more important than the direction of the call.
        """

        try:
            return self._build_meta(session, leg)
        except Exception as exc:
            self.log.exception("cannot build the meta of %s", session.channel)
            if leg is not None:
                leg.errors.append(f"meta: {exc}")
            else:
                session.errors.append(f"meta: {exc}")
            started = leg.started_at if leg is not None else session.started_at
            return CallMeta(
                crmid=session.row.crmid,
                member_id=getattr(session.row, "member_id", None),
                direction=session.direction
                or self.cfg.detection.default_direction.upper(),
                from_number=session.from_number or session.caller_id,
                to_number=session.to_number or session.connected_line,
                created=to_local(started or session.created_at, self.tz),
                member_channel=self._member_channel(),
                diarization=self.cfg.mango.diarization,
            )

    def _safe_payload(self, meta: CallMeta) -> str:
        """The JSON body of a call, even when it cannot be serialized.

        The body is signed and sent, and stored unchanged, so that a retry
        sends byte for byte the same request.
        """

        try:
            return self.mango.serialize(meta.to_payload(self.cfg.mango.id_field))
        except Exception as exc:
            self.log.exception("cannot serialize the body of the call")
            return ""

    @staticmethod
    def _file_size(path: Optional[Path]) -> Optional[int]:
        """The size of a file, or None when it cannot be read."""

        if path is None:
            return None
        try:
            return path.stat().st_size
        except OSError:
            return None

    def _cleanup(
        self,
        session: CallSession,
        leg: CallLeg,
        wav_path: Optional[Path],
        keep_wav: bool = False,
    ) -> None:
        """Remove the recording files (debug mode keeps them).

        Both the files that were found and the files that are expected are
        removed: a leg that failed before the files were looked up must not
        leave anything behind, or the recording directory grows without
        bound.

        The files are also looked for by their name: a leg that was closed
        before the recorder was attached does not know the names of its
        files, and Asterisk has written them all the same.
        """

        if self.cfg.recording.keep_files:
            self.log.info("debug mode: keeping the files of %s", session.channel)
            return

        directory = Path(self.cfg.recording.directory)
        targets: List[Path] = list(leg.file_paths.values())
        for name in leg.files.values():
            targets.append(directory / name)
        if wav_path is not None and not keep_wav:
            targets.append(wav_path)

        # Everything that belongs to this leg: the name of the leg is the
        # beginning of the name of its files.  The files of the next leg
        # have another name ("..._2-rx.wav"), they are not touched.
        try:
            base = self._base_name(session, leg.index)
        except Exception:  # pragma: no cover - the row is always there
            base = ""
        for place in self._recording_dirs() if base else ():
            for pattern in (base + "-*", base + ".*"):
                try:
                    targets.extend(sorted(place.glob(pattern)))
                except OSError as exc:
                    self.log.warning(
                        "cannot look for %s in %s: %s", pattern, place, exc
                    )

        # The merged WAV of a failed upload is kept: it is the file of the
        # retry.
        kept = {wav_path} if (wav_path is not None and keep_wav) else set()
        removed = 0
        for target in targets:
            if target in kept:
                continue
            try:
                if target.exists():
                    target.unlink()
                    removed += 1
            except OSError as exc:
                self.log.warning("cannot delete %s: %s", target, exc)
        self.log.info(
            "the files of %s (leg %d) are removed (%d file(s))",
            session.channel,
            leg.index,
            removed,
        )

    # ---------------------------------------------------------------- audit

    def _local_iso(self, moment: Optional[datetime]) -> Optional[str]:
        """A moment in the timezone of the recorder, with its offset."""

        if moment is None:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(self.tz).isoformat()

    def _audit(
        self,
        session: CallSession,
        leg: CallLeg,
        result: Optional[UploadResult],
        call_id: Optional[int] = None,
    ) -> None:
        record = {
            "ts": self._local_iso(_utcnow()),
            "call_id": call_id,
            "channel": session.channel,
            "peer": session.peer,
            "uniqueid": session.uniqueid,
            "linkedid": session.linkedid,
            "leg": leg.index,
            "crmid": session.row.crmid,
            "member_id": getattr(session.row, "member_id", None),
            "direction": session.direction,
            "direction_source": session.direction_source,
            "dial_direction": session.dial_direction,
            "origin": session.origin,
            "skipped": session.skip,
            "skip_reason": session.skip_reason,
            "from": session.from_number or session.caller_id,
            "to": session.to_number or session.connected_line,
            "start": self._local_iso(leg.started_at),
            "stop": self._local_iso(leg.stopped_at),
            "duration_s": _duration(leg.started_at, leg.stopped_at),
            "stereo": {
                "order": self.cfg.recording.stereo_order,
                "employee_side": self.cfg.mango.employee_side,
                "member_channel": self._member_channel(),
            },
            "files": dict(leg.files),
            "wav": leg.wav_path,
            "upload": {
                "ok": result.ok if result else False,
                "result": result.result_code if result else None,
                "request_id": result.request_id if result else None,
                "http_status": result.http_status if result else 0,
                "error": result.error if result else "not uploaded",
            },
            "errors": leg.errors,
        }

        path = Path(self.cfg.audit_log)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            self.log.warning("cannot write the audit log %s: %s", path, exc)

    # ------------------------------------------------------------- helpers

    def _local_peer(self, channel: str) -> Optional[str]:
        """The other half of a Local channel pair, if it is already known."""

        if not channel.lower().startswith("local/"):
            return None
        base = base_channel(channel)
        for other in self.channel_info:
            if other != channel and base_channel(other) == base:
                return other
        return None

    def _update_local_peers(self) -> None:
        # The dict is copied: every AMI event is handled in its own task,
        # and the Newchannel handler adds its session to the dict while
        # another task walks through it.  Iterating over the dict itself
        # would end in "dictionary changed size during iteration" - and the
        # call would never be detected.
        for session in list(self.sessions.values()):
            if not session.peer:
                peer = self._local_peer(session.channel)
                if peer:
                    session.peer = peer

    async def _retry_loop(self) -> None:
        """Upload the calls whose upload failed earlier."""

        while True:
            try:
                await asyncio.sleep(max(30, self.cfg.calls.retry_interval))
                await self._retry_pending()
            except asyncio.CancelledError:
                return
            except Exception:
                self.log.exception("error in the retry loop")

    def _row_age_seconds(self, row) -> Optional[float]:
        """How old the row of a call is, in seconds.

        The row is written in the timezone of the recorder - the same
        timezone the recorder writes its own timestamps in.  A table
        without the column gives no age: the row is then treated as an
        old one.
        """

        created = getattr(row, "created_at", None)
        if created is None:
            return None
        if isinstance(created, str):
            try:
                created = datetime.fromisoformat(created)
            except ValueError:
                return None
        if not isinstance(created, datetime):
            return None
        if created.tzinfo is None:
            created = created.replace(tzinfo=self.tz)
        return (datetime.now(self.tz) - created).total_seconds()

    async def _retry_pending(self) -> None:
        """Retry every pending or failed call that still has its WAV."""

        if not self.store.available:
            return
        if self.mango.is_blocked():
            self.log.warning(
                "MANGO is blocking this client for another %d s (too many invalid "
                "requests) - the retry is postponed",
                self.mango.blocked_seconds(),
            )
            return
        rows = await asyncio.to_thread(
            self.store.pending, self.cfg.calls.retry_batch
        )
        for row in rows:
            if row.id in self._in_flight:
                # The call is being uploaded right now: a second upload of
                # the same call puts it into the diary twice.
                self.log.info(
                    "the call %s is being uploaded right now, it is not retried",
                    row.id,
                )
                continue

            age = self._row_age_seconds(row)
            if age is not None and age < self.cfg.calls.retry_min_age_seconds:
                # The row of a call is written **before** the upload: a row
                # that is younger than that belongs to a call that is
                # being uploaded right now (or to one that has just
                # failed - it will be retried in the next round).
                self.log.info(
                    "the call %s is %d s old, it is not retried yet",
                    row.id,
                    int(age),
                )
                continue

            wav = Path(self.cfg.recording.directory) / row.wav_file
            if not row.wav_file or not wav.exists():
                # The call cannot be uploaded: the file is gone.  The error
                # of the row is kept - it says why the upload failed in the
                # first place ("the recording files were not found", ...).
                message = row.error or "the recording file is gone"
                self.log.warning(
                    "the recording of the call %s is gone, it cannot be uploaded "
                    "(%s)",
                    row.id,
                    message,
                )
                await asyncio.to_thread(self.store.mark_failed, row.id, message)
                continue

            self.log.info(
                "retrying the upload of the call %s (%s)", row.id, row.channel
            )
            # The row is marked as being uploaded: another round of the
            # retry must not take it again.
            self._in_flight.add(row.id)
            try:
                result = await asyncio.to_thread(
                    self.mango.upload, wav, None, None, row.payload
                )
                await asyncio.to_thread(self.store.finish, row.id, result)
            finally:
                self._in_flight.discard(row.id)
            if result.ok:
                self.log.info(
                    "retry ok for the call %s (request_id=%s)", row.id, result.request_id
                )
                try:
                    wav.unlink()
                except OSError as exc:
                    self.log.warning("cannot delete %s: %s", wav, exc)
            else:
                self.log.error("retry failed for the call %s: %s", row.id, result.error)

    def _ask_for_the_picture(self, session: CallSession, key: str) -> None:
        """Ask Asterisk about the channels of the PBX - on demand.

        The recorder does not poll the PBX: it asks when a monitored
        channel enters a bridge, because that is the moment it needs to
        know who the other end of the call is.  The answer (the
        "CoreShowChannel" events) says for every channel its exten, its
        context, its bridge and its linkedid - the linkedid groups the
        channels into the calls and the bridge says who talks to whom.

        The query runs in the background: the recorder has to be attached
        to the channel without a delay, and the answer is needed a moment
        later, when the leg is written.
        """

        if session.asked_bridge == key:
            # the picture of this bridge is already asked for
            return
        session.asked_bridge = key
        task = self._pbx_query
        if task is not None and not task.done():
            # a query is on its way: the new one is sent as soon as the
            # old one is answered
            self._pbx_again = True
            return
        self._pbx_again = False
        self._pbx_query = self._spawn(self._ask_the_pbx())

    async def _ask_the_pbx(self) -> None:
        """Ask Asterisk what the channels of the PBX look like right now."""

        try:
            messages = await self._send_action(
                {"Action": "CoreShowChannels", "ActionID": uuid.uuid4().hex},
                as_list=True,
            )
        except asyncio.TimeoutError:
            self.log.warning(
                "Asterisk did not answer the query of the channels of the PBX "
                "in time"
            )
            return
        except Exception as exc:
            self.log.warning("cannot ask Asterisk about the channels: %s", exc)
            return

        count = self._read_snapshot(messages)
        self.log.debug("the PBX has %d channel(s)", count)
        if self._pbx_again:
            # a channel entered a bridge while the query was on its way:
            # the answer of that bridge is asked for now
            self._pbx_again = False
            self._pbx_query = self._spawn(self._ask_the_pbx())

    async def _wait_for_the_picture(self, session: CallSession) -> None:
        """Wait for the answer about the channels of the PBX.

        The query is sent when a monitored channel enters a bridge; the
        answer is needed when the leg is written - that is where the
        direction of the call and the group of its channels are decided.
        """

        task = self._pbx_query
        if task is None or task.done():
            return
        timeout = max(1.0, float(self.cfg.ami.action_timeout))
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.TimeoutError:
            self.log.warning(
                "the answer about the channels of the PBX did not come in %ds",
                int(timeout),
            )
        except Exception:
            self.log.exception("the query about the channels of the PBX failed")

    def _read_snapshot(self, messages) -> int:
        """The channels of the PBX, as Asterisk sees them right now.

        An answer that is not complete is not used: a half written answer
        is worse than the former one.
        """

        channels: Dict[str, Dict[str, str]] = {}
        complete = False
        for message in messages or ():
            event = _header(message, "Event")
            if event == "CoreShowChannelsComplete":
                complete = True
                continue
            if event != "CoreShowChannel":
                continue
            channel = _clean(_header(message, "Channel"))
            if not channel:
                continue
            channels[channel] = {
                "caller_id": _clean(_header(message, "CallerIDNum")),
                "connected_line": _clean(_header(message, "ConnectedLineNum")),
                "context": _clean(_header(message, "Context")),
                "exten": _clean(_header(message, "Exten")),
                "uniqueid": _header(message, "Uniqueid"),
                "linkedid": _header(message, "Linkedid"),
                "bridge": _header_any(message, "BridgeId", "BridgedChannelUniqueID"),
                "bridged": _clean(_header_any(message, "BridgedChannel", "BridgeName")),
                "application": _clean(_header(message, "Application")),
                "application_data": _clean(_header(message, "ApplicationData")),
                "state": _header(message, "ChannelState"),
            }
        if not complete:
            # an incomplete answer: the old snapshot is better than a
            # half written one
            return len(self.channels)
        self.channels = channels
        # the calls of the answer: the linkedid groups the channels of a
        # call together
        picture: Dict[str, Dict[str, Dict[str, str]]] = {}
        for channel, fields in channels.items():
            linkedid = fields.get("linkedid") or ""
            if not linkedid:
                continue
            picture.setdefault(linkedid, {})[channel] = fields
        # A call that is not in the answer any more (it is over) keeps its
        # picture: it is the one the call was decided with.
        for linkedid, group in self.picture.items():
            if linkedid not in picture:
                picture[linkedid] = group
        # the calls of yesterday are forgotten
        if len(picture) > 512:
            for key in list(picture)[:128]:
                picture.pop(key, None)
        self.picture = picture
        return len(channels)

    def _call_channels(self, linkedid: str) -> List[str]:
        """All the channels of a call.

        The events show the channels the recorder happens to see, the
        answer of Asterisk shows all of them: the **linkedid** groups
        them into the calls.
        """

        channels = list(self.call_legs.get(linkedid) or [])
        for channel in (self.picture.get(linkedid) or {}):
            if channel not in channels:
                channels.append(channel)
        return channels

    def _bridge_partner(self, channel: str, linkedid: str = "") -> str:
        """The other channel of the bridge the given channel is in."""

        group = self.picture.get(linkedid) if linkedid else None
        fields = (group or {}).get(channel) or self.channels.get(channel) or {}
        bridge = fields.get("bridge") or ""
        if bridge:
            peers = group if group is not None else self.channels
            for other, other_fields in peers.items():
                if other != channel and other_fields.get("bridge") == bridge:
                    return other
        return fields.get("bridged") or ""

    def _log_call_picture(self, session: CallSession) -> None:
        """What Asterisk says about the channels of the call.

        Every channel of the call with its exten, its context, the number
        it presents and the bridge it is in - the picture that tells a
        forwarded call from a customer call.
        """

        channel = session.channel
        fields = self.channels.get(channel) or {}
        linkedid = session.linkedid or fields.get("linkedid", "")
        group = self.picture.get(linkedid) or {}
        if not group:
            self.log.info(
                "the picture of the call %s (linkedid %s) is not known: "
                "Asterisk was not asked about it",
                channel,
                linkedid or "?",
            )
            return
        self.log.info(
            "the picture of the call %s (linkedid %s): %d channel(s)",
            channel,
            linkedid or "?",
            len(group),
        )
        for name, info in group.items():
            self.log.info(
                "  %s: uniqueid=%s exten=%s context=%s caller=%s connected=%s "
                "bridge=%s app=%s state=%s",
                name,
                info.get("uniqueid") or "?",
                info.get("exten") or "?",
                info.get("context") or "?",
                info.get("caller_id") or "-",
                info.get("connected_line") or "-",
                info.get("bridge") or "-",
                info.get("application") or "-",
                info.get("state") or "-",
            )
        partner = self._bridge_partner(channel, linkedid)
        if partner:
            self.log.info(
                "  the other side of the bridge of %s is %s", channel, partner
            )

    async def _maintenance_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(30)
                await asyncio.to_thread(self.table.reload_if_due)
                self._reap()
            except asyncio.CancelledError:
                return
            except Exception:
                self.log.exception("error in the maintenance loop")

    def _reap(self) -> None:
        """Finalize sessions whose Hangup event was never received."""

        now = _utcnow()
        stale = [
            session
            for session in self.sessions.values()
            if (now - session.created_at).total_seconds() > _MAX_SESSION_SECONDS
        ]
        for session in stale:
            self.sessions.pop(session.channel, None)
            session.stopped_at = now
            self.log.warning(
                "session %s was never closed, finalizing it now", session.channel
            )
            self._spawn(self._finalize(session))

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task
