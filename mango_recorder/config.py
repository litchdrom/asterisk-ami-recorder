"""Configuration model and loader for the Asterisk -> MANGO OFFICE recorder.

Python 3.9+ (developed against 3.11).

Secrets are never stored in the YAML file: every value may reference an
environment variable with ``${VAR}`` (mandatory) or ``${VAR:-default}``.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from .env import apply_env_file, find_env_file


def resolve_timezone(name: str, log=None) -> tzinfo:
    """The timezone the timestamps are written in.

    An empty name means the local time of the server the recorder runs on.
    A name is either a zone of the IANA database ("Europe/Moscow") or a
    fixed offset ("+03:00", "UTC+3").
    """

    text = (name or "").strip()
    if not text:
        # the local time of this server
        zone = _server_zone_name()
        if zone:
            found = _zone_info(zone)
            if found is not None:
                return found
        return _local_offset()

    offset = _fixed_offset(text)
    if offset is not None:
        return timezone(offset)

    found = _zone_info(text)
    if found is not None:
        return found

    if log is not None:
        log.warning(
            "the timezone %r is not known - the local time of the server is "
            "used instead",
            text,
        )
    return _local_offset()


def _zone_info(name: str) -> Optional[tzinfo]:
    """The zone of the IANA database, or None when it is unknown."""

    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        return None


def _local_offset() -> tzinfo:
    """The offset of this server at this moment."""

    return datetime.now().astimezone().tzinfo or timezone.utc


def _server_zone_name() -> str:
    """The name of the timezone of this machine ("Europe/Moscow").

    Linux keeps it in /etc/timezone or as the target of /etc/localtime.
    On other systems the name is unknown and the current offset is used.
    """

    try:
        text = Path("/etc/timezone").read_text(encoding="utf-8").strip()
        if text:
            return text
    except OSError:
        pass
    try:
        target = os.readlink("/etc/localtime")
    except OSError:
        return ""
    marker = "/zoneinfo/"
    index = target.find(marker)
    if index >= 0:
        return target[index + len(marker) :]
    return ""


def _fixed_offset(text: str) -> Optional[timedelta]:
    """The offset of "+03:00", "UTC+3", "-03:00" or "-3"."""

    value = text.upper().strip()
    if value.startswith("UTC"):
        value = value[3:].strip() or "+0"
    if not value:
        return None
    sign = 1
    if value[0] in "+-":
        sign = -1 if value[0] == "-" else 1
        value = value[1:].strip()
    if not value:
        return None
    hours = minutes = 0
    if ":" in value:
        parts = value.split(":")
        if len(parts) != 2 or not all(part.isdigit() for part in parts):
            return None
        hours, minutes = int(parts[0]), int(parts[1])
    elif value.isdigit():
        hours = int(value)
    else:
        return None
    return timedelta(hours=sign * hours, minutes=sign * minutes)


def to_local(moment: Optional[datetime], tz: tzinfo) -> Optional[datetime]:
    """A moment in the given timezone, without a zone (the database)."""

    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(tz).replace(tzinfo=None)


class ConfigError(RuntimeError):
    """Raised when the configuration file is missing or malformed."""


_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _expand_env(value: Any) -> Any:
    """Expand ``${VAR}`` / ``${VAR:-default}`` references from the environment."""

    if isinstance(value, str):

        def _repl(match: "re.Match[str]") -> str:
            name, default = match.group(1), match.group(2)
            env_value = os.environ.get(name)
            if env_value:
                return env_value
            if default is not None:
                return default
            raise ConfigError(
                f"environment variable {name!r} is not set and has no default"
            )

        return _ENV_RE.sub(_repl, value)
    if isinstance(value, dict):
        return {key: _expand_env(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    return value


def _section(cls, data: Optional[Dict[str, Any]]):
    """Build a dataclass from a mapping, rejecting unknown option names."""

    known = {item.name for item in fields(cls)}
    payload = dict(data or {})
    unknown = set(payload.keys()) - known
    if unknown:
        raise ConfigError(
            f"unknown option(s) for {cls.__name__}: {', '.join(sorted(unknown))}"
        )
    return cls(**payload)


def _read_yaml(path: Path) -> Tuple[Any, List[str]]:
    """Read a YAML file and report the keys that are written twice.

    YAML takes the **last** value of a key that is written twice and says
    nothing about it.  A config that sets ``direction_rule`` twice is a
    mistake - the first line is dead and the reader does not know it.
    """

    duplicates: List[str] = []

    class Loader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            self.flatten_mapping(node)
            mapping = {}
            for key_node, value_node in node.value:
                key = self.construct_object(key_node, deep=deep)
                if key in mapping:
                    duplicates.append(str(key))
                mapping[key] = self.construct_object(value_node, deep=deep)
            return mapping

    raw = yaml.load(path.read_text(encoding="utf-8"), Loader=Loader) or {}
    return raw, duplicates


@dataclass
class AmiConfig:
    """AMI connection settings (ami.conf / manager.conf)."""

    host: str = "127.0.0.1"
    port: int = 5038
    username: str = "manager"
    secret: str = ""
    ssl: bool = False
    events: str = "on"
    ping_interval: int = 10
    reconnect_timeout: int = 5
    # Seconds an AMI action may take before it is given up.  The recorder
    # waits for the answer of Asterisk while it holds the event loop.
    action_timeout: float = 5.0


@dataclass
class MySQLConfig:
    """MySQL connection settings for the `asterisk`.`detectionm` table."""

    host: str = "127.0.0.1"
    port: int = 3306
    user: str = ""
    password: str = ""
    database: str = "asterisk"
    table: str = "detectionm"
    charset: str = "utf8mb4"
    connect_timeout: int = 5


@dataclass
class DetectionConfig:
    """How the detection table is read and matched against AMI channels."""

    # Column names inside the detection table.
    channel_column: str = "channel"
    crmid_column: str = "crmid"
    # Optional columns; when left empty they are auto-detected in
    # information_schema (first hit wins among the candidate lists).
    direction_column: str = ""
    member_id_column: str = ""
    enabled_column: str = ""
    # The extension of the employee behind the channel.  A row
    # (00607, 307, 300052407) says: this channel is the peer 00607, it
    # belongs to extension 307, and 307 is the MANGO user 300052407.
    extension_column: str = ""
    direction_candidates: tuple = ("direction", "dir", "call_direction", "type", "kind")
    member_id_candidates: tuple = (
        "member_id",
        "memberid",
        "employee_id",
        "employeeid",
        "user_id",
    )
    enabled_candidates: tuple = ("enabled", "active", "is_active", "enable")
    extension_candidates: tuple = (
        "extension",
        "exten",
        "internal_extension",
        "employee_extension",
    )
    # "auto" tries exact match, then base-name match, then glob match.
    match_mode: str = "auto"
    # Seconds between two reloads of the detection table.
    reload_interval: int = 60
    # Used when the AMI events do not reveal the direction of the call.
    default_direction: str = "OUT"
    # How the direction is derived from the AMI events:
    #   "origin" -> follow the call upstream to the leg the call came from and
    #               classify it with network_channel_patterns (a Local channel
    #               is never the outer leg, so its own Dial role is useless)
    #   "dial"   -> the described channel is the Dial Source => OUT, else IN
    #   "channel"-> the channels of the call decide everything: the role of
    #               the described channel in the Dial event gives the
    #               direction, and a far end that is not a network channel
    #               means an internal call (skipped, never uploaded)
    direction_rule: str = "origin"
    # A call that stays inside the PBX (both ends are our own channels) is
    # an internal call: it is not written into the calls table and not
    # uploaded.  With this on it is recorded and uploaded like every other
    # call - the speech recognition then hears the colleague of the
    # employee as well.
    upload_internal_calls: bool = False
    # The numbers of your own lines: the mobiles the office forwards the
    # calls of an employee to, the numbers your colleagues are reached on.
    # A call to one of these numbers is an internal call - it does not
    # belong into the diary of the customer calls - but it is tracked in
    # the calls table.  A range is written as "78126454060-78126454070".
    internal_numbers: tuple = ()
    # NOT USED ANY MORE.  The recorder asks Asterisk for the channels of
    # the PBX (the "CoreShowChannels" action) on demand: when a monitored
    # channel enters a bridge.  The answer says for every channel its
    # exten, its context, its bridge and its linkedid - the linkedid
    # groups the channels into the calls.  The option is still accepted,
    # so that an old configuration file keeps working; a value that is
    # not 0 is only reported at the start of the service.
    snapshot_interval: int = 0
    # Channels that carry calls from the network.  Used by the "origin" rule.
    network_channel_patterns: tuple = (
        "SIP/trunk*",
        "PJSIP/trunk*",
        "IAX/trunk*",
        "SIP/pstn*",
        "PJSIP/pstn*",
    )
    # Asterisk contexts that belong to the network.  A leg that was created in
    # one of them is a trunk, even when the channel is named after the number
    # that was dialled (SIP/00607) and no name pattern can match it.
    network_contexts: tuple = ()
    # The numbers of your extensions, e.g. ("101-599",).  A channel whose
    # number is inside one of these ranges is an internal extension, every
    # other numbered channel (00607) is a network leg.  The length is part of
    # the range, so 101-599 and 00401-00999 do not overlap.
    extension_number_ranges: tuple = ()
    # The numbers of your extension peers, e.g. ("00401-00999",).  A first
    # channel that carries one of them is a peer, not a trunk: the number that
    # was dialled decides then whether the call went out or was internal.
    peer_number_ranges: tuple = ()
    # The length of the dialled number that means "the call went out".
    peer_outbound_digit_lengths: tuple = ()
    # The length of the dialled number that means "an internal call" - such a
    # call is not uploaded.
    peer_internal_digit_lengths: tuple = ()


@dataclass
class RecordingConfig:
    """Where and how the call audio is recorded."""

    # Asterisk monitor spool directory (asterisk.conf -> [directories] monitored).
    directory: str = "/var/spool/asterisk/monitor"
    # Give Asterisk the full path of the files.  A relative name lands in
    # the monitored directory of the PBX, which is not always the directory
    # of the recorder - with the full path both are always the same.
    use_absolute_paths: bool = True
    # The asterisk.conf of the PBX.  Empty (the default): the recorder does
    # not look for the monitored directory of Asterisk, it only uses the
    # directory of recording.directory.  Set it to a file to look there too.
    asterisk_conf: str = ""
    # Other directories that are searched for the recording files.
    extra_directories: tuple = ()
    # The last resort: the whole spool of Asterisk is searched for a file
    # that was not found in the directories above.  Off by default - the
    # recorder only looks where it was told to look.
    search_spool: bool = False
    # "split"  -> MixMonitor r()/t() files merged into a stereo WAV.
    # "interleave" -> MixMonitor D option (.raw) converted to a stereo WAV.
    mode: str = "split"
    # Sample rate of the interleaved .raw file (MixMonitor writes 8 kHz linear).
    raw_sample_rate: int = 8000
    # "answered" starts the recording when the channel reaches state Up,
    # "created" starts it as soon as the channel appears, "bridged" starts
    # it when the channel joins a bridge.
    start_on: str = "answered"
    # Extra MixMonitor options, e.g. "b" (only while bridged) or "p" (beep).
    # They may be written with commas here ("b,S"), but they are sent to
    # Asterisk **without** commas: Asterisk splits the arguments of the
    # MixMonitor application at every comma that is not inside brackets.
    mixmonitor_options: str = ""
    # Ask Asterisk for the id of our recorder ("i" option).  The id is
    # needed to stop *our* recorder: a channel can carry more than one
    # MixMonitor (the dialplan may run one of its own).
    request_mixmonitor_id: bool = True
    # Track order of the produced stereo file:
    #   "rx_tx" -> track 1 = what the described channel hears, track 2 = what it says
    #   "tx_rx" -> the other way round
    stereo_order: str = "rx_tx"
    # Debug switch: keep the uploaded WAV and the source files on disk.
    keep_files: bool = False
    # Keep the WAV when the upload failed, so that it can be retried later.
    keep_failed_files: bool = True
    # Seconds to wait for Asterisk to flush the recording after hangup.
    wait_for_file_seconds: int = 30
    # A transfer breaks the bridge and forms a new one.  With this on, every
    # leg of the call is recorded, uploaded and stored on its own; with it off
    # the recording runs through the transfer.
    split_on_transfer: bool = True
    # Calls shorter than this are not uploaded (silence / failed dials).
    min_duration_seconds: float = 1.0
    filename_prefix: str = "mango"
    # Remove the files of the former calls when the service starts.  A call
    # whose recorder was not stopped leaves its files behind: they are
    # useless (Asterisk never closed them) and the recording directory
    # grows without bound.  Only the files of the recorder itself are
    # touched, and only the ones that are older than the start of the
    # service.
    cleanup_stale_files: bool = True
    # Maximum accepted upload size (MANGO rejects > 100 MB with HTTP 413).
    max_upload_bytes: int = 100 * 1024 * 1024


@dataclass
class MangoConfig:
    """MANGO OFFICE offline recognition endpoint (3.10.1)."""

    url: str = "https://app.mango-office.ru/vpbx/offline_record/recognize"
    # The staff list endpoint (MANGO OFFICE API 3.7.1).  Empty = derived from
    # the url above, so both always point at the same installation.
    users_url: str = ""
    # «Уникальный код вашей АТС» - sent as vpbx_api_key.
    api_key: str = ""
    # «Ключ для создания подписи» - never sent, it only signs the request:
    # sign = sha256(vpbx_api_key + json + vpbx_api_salt)
    api_salt: str = ""
    # Optional static signature, only if your integration really uses one.
    # When it is empty the signature is calculated for every request.
    sign: str = ""
    # "user_id" (subscriber id) or "member_id" (deprecated employee id).
    id_field: str = "user_id"
    # Which track of the stereo file carries the employee:
    #   "tx" -> the audio the described channel transmits (channel B / 2nd track)
    #   "rx" -> the audio the described channel receives   (channel A / 1st track)
    employee_side: str = "tx"
    # "auto" derives member_channel from employee_side, otherwise 1 / -1.
    member_channel: str = "auto"
    # false for a two channel (stereo) file, true for a single channel file.
    diarization: bool = False
    timeout: int = 120
    retries: int = 2
    verify_tls: bool = True
    # MANGO allows one invalid request per two minutes.  The second one
    # inside that window is answered with HTTP 401 and every further request
    # is rejected for two minutes.  After a 401 the recorder waits this long
    # instead of making the block last longer.
    unauthorized_block_seconds: int = 120


@dataclass
class CallsConfig:
    """The table that keeps the history of the monitored calls."""

    enabled: bool = True
    # The schema of the table.  Empty = the schema of the detection table.
    database: str = ""
    table: str = "detectionm_calls"
    # Seconds between two attempts to upload the calls that failed.
    retry_interval: int = 300
    # How often a call may be uploaded before it is given up.
    max_attempts: int = 5
    # How many failed calls are retried in one round.
    retry_batch: int = 20
    # A call is only retried when its row is at least that old.  The row of
    # a call is written **before** the upload: a row that is younger than
    # that belongs to a call that is being uploaded right now, and it must
    # not be uploaded a second time.
    retry_min_age_seconds: int = 60


@dataclass
class AppConfig:
    """Root configuration."""

    ami: AmiConfig = field(default_factory=AmiConfig)
    mysql: MySQLConfig = field(default_factory=MySQLConfig)
    detection: DetectionConfig = field(default_factory=DetectionConfig)
    recording: RecordingConfig = field(default_factory=RecordingConfig)
    mango: MangoConfig = field(default_factory=MangoConfig)
    calls: CallsConfig = field(default_factory=CallsConfig)
    log_level: str = "INFO"
    log_file: str = ""
    audit_log: str = "/var/log/asterisk-ami-recorder/audit.jsonl"
    # The timezone the timestamps are written in: the calls table, the body
    # that is sent to MANGO and the audit log.  Empty = the local time of
    # the server the recorder runs on ("Europe/Moscow" for UTC+3).
    timezone: str = ""
    # The .env file the secrets were read from (empty = none).  It is set
    # automatically, it does not have to be written in the config file.
    env_file: str = ""

    @classmethod
    def from_yaml(
        cls, path: str | Path, env_file: str | Path | None = None
    ) -> "AppConfig":
        cfg_path = Path(path)
        if not cfg_path.is_file():
            raise ConfigError(f"config file not found: {cfg_path}")
        raw, duplicates = _read_yaml(cfg_path)
        if not isinstance(raw, dict):
            raise ConfigError("config root must be a mapping")

        # The .env file is read *before* the ${VAR} placeholders are expanded.
        named = ""
        if env_file:
            named = str(env_file)
        elif raw.get("env_file"):
            named = str(raw["env_file"])
            if not os.path.isabs(named):
                named = str(cfg_path.resolve().parent / named)
        env_path = find_env_file(cfg_path, named)
        if env_path:
            apply_env_file(env_path)

        raw = _expand_env(raw)

        known = {item.name for item in fields(cls)}
        unknown = set(raw.keys()) - known
        if unknown:
            raise ConfigError(f"unknown top level option(s): {', '.join(sorted(unknown))}")

        cfg = cls(
            ami=_section(AmiConfig, raw.get("ami")),
            mysql=_section(MySQLConfig, raw.get("mysql")),
            detection=_section(DetectionConfig, raw.get("detection")),
            recording=_section(RecordingConfig, raw.get("recording")),
            mango=_section(MangoConfig, raw.get("mango")),
            calls=_section(CallsConfig, raw.get("calls")),
            log_level=raw.get("log_level", "INFO"),
            log_file=raw.get("log_file", ""),
            audit_log=raw.get(
                "audit_log", "/var/log/asterisk-ami-recorder/audit.jsonl"
            ),
            timezone=raw.get("timezone", ""),
            env_file=str(env_path) if env_path else "",
        )
        cfg.validate()
        # An option that is written twice: the last value is used, the first
        # line is dead.  The recorder says so instead of silently ignoring it.
        cfg.warnings = [
            f"the option {name!r} is set twice in the config file - the last "
            "value is used, the first one is dead"
            for name in duplicates
        ]
        return cfg

    def validate(self) -> None:
        """Fail fast on obviously wrong configuration."""

        if not self.mysql.user:
            raise ConfigError("mysql.user is required")
        if not self.mysql.password:
            raise ConfigError("mysql.password is required")
        if not self.mango.api_key:
            raise ConfigError("mango.api_key is required (Уникальный код вашей АТС)")
        if not self.mango.api_salt and not self.mango.sign:
            raise ConfigError(
                "mango.api_salt is required (Ключ для создания подписи) "
                "unless a static mango.sign is configured"
            )
        if self.mango.id_field not in ("user_id", "member_id"):
            raise ConfigError("mango.id_field must be 'user_id' or 'member_id'")
        if self.mango.unauthorized_block_seconds < 0:
            raise ConfigError("mango.unauthorized_block_seconds must not be negative")
        if self.mango.employee_side not in ("rx", "tx"):
            raise ConfigError("mango.employee_side must be 'rx' or 'tx'")
        if self.mango.member_channel not in ("auto", "1", "-1"):
            raise ConfigError("mango.member_channel must be 'auto', '1' or '-1'")
        if self.recording.mode not in ("split", "interleave"):
            raise ConfigError("recording.mode must be 'split' or 'interleave'")
        if self.recording.start_on not in ("answered", "created", "bridged"):
            raise ConfigError(
                "recording.start_on must be 'answered', 'created' or 'bridged'"
            )
        if self.recording.stereo_order not in ("rx_tx", "tx_rx"):
            raise ConfigError("recording.stereo_order must be 'rx_tx' or 'tx_rx'")
        if not self.calls.table.strip():
            raise ConfigError("calls.table is required")
        if self.detection.default_direction.upper() not in ("IN", "OUT"):
            raise ConfigError("detection.default_direction must be 'IN' or 'OUT'")
        if self.detection.direction_rule not in ("origin", "dial", "channel", "linkedid"):
            raise ConfigError(
                "detection.direction_rule must be 'origin', 'dial', 'channel' "
                "or 'linkedid'"
            )


def mango_config_from_env() -> MangoConfig:
    """A MANGO configuration from the environment only.

    It is used by the tools that do not need the rest of the configuration
    (the staff list, the diagnosis of the API).
    """

    cfg = MangoConfig(
        api_key=os.environ.get("MANGO_API_KEY", ""),
        api_salt=os.environ.get("MANGO_API_SALT", ""),
    )
    base = os.environ.get("MANGO_BASE_URL", "").rstrip("/")
    if base:
        cfg.url = f"{base}/offline_record/recognize"
    users_url = os.environ.get("MANGO_USERS_URL", "")
    if users_url:
        cfg.users_url = users_url
    return cfg


def mango_config_from_file(
    path: str | Path, env_file: str | Path | None = None
) -> MangoConfig:
    """Only the ``mango`` section of a config file.

    The other sections may need variables that are not set (the MySQL
    password, the AMI secret), and the diagnosis of the API has to work
    anyway.
    """

    cfg_path = Path(path)
    if not cfg_path.is_file():
        raise ConfigError(f"config file not found: {cfg_path}")
    raw, _duplicates = _read_yaml(cfg_path)
    if not isinstance(raw, dict):
        raise ConfigError("config root must be a mapping")

    named = ""
    if env_file:
        named = str(env_file)
    elif raw.get("env_file"):
        named = str(raw["env_file"])
        if not os.path.isabs(named):
            named = str(cfg_path.resolve().parent / named)
    env_path = find_env_file(cfg_path, named)
    if env_path:
        apply_env_file(env_path)

    section = raw.get("mango") or {}
    if not isinstance(section, dict):
        raise ConfigError("the mango section of the config file must be a mapping")
    cfg = _section(MangoConfig, _expand_env(section))

    # The environment is the fallback: a config file without a mango section
    # still works when MANGO_API_KEY / MANGO_API_SALT are exported.
    if not cfg.api_key:
        cfg.api_key = os.environ.get("MANGO_API_KEY", "")
    if not cfg.api_salt:
        cfg.api_salt = os.environ.get("MANGO_API_SALT", "")
    base = os.environ.get("MANGO_BASE_URL", "").rstrip("/")
    if base and "url" not in section:
        cfg.url = f"{base}/offline_record/recognize"
    users_url = os.environ.get("MANGO_USERS_URL", "")
    if users_url and not cfg.users_url:
        cfg.users_url = users_url
    return cfg
