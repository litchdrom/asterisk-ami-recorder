"""Reading and matching of the `asterisk`.`detectionm` MySQL table.

The table maps a channel (or a channel pattern) to a CRM id (`crmid`).
Optional columns (direction, member id, enabled) are auto-detected through
information_schema so the script also works with a schema it has never seen.
"""

from __future__ import annotations

import fnmatch
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pymysql

from .config import AppConfig

# Asterisk appends the id of the channel to its name: "SIP/1010-0000363c".
# The id is a counter in **hex**, so it can end with a letter (a-f) - a
# suffix of digits only would hide every channel whose id has one.
_UNIQUE_SUFFIX = re.compile(r"-[0-9a-f]{8,}$", re.IGNORECASE)


def base_channel(name: str) -> str:
    """Return the channel name without its trailing uniqueid."""

    return _UNIQUE_SUFFIX.sub("", name or "")


def channel_extension(name: str) -> str:
    """The extension part of a channel name.

    ``PJSIP/7001-00000001`` -> ``7001``
    ``Local/8001@detection`` -> ``8001``
    ``SIP/trunk-00000009``   -> ``trunk``

    It is used to find the MANGO employee of a channel.
    """

    base = base_channel(name)
    if "/" in base:
        base = base.rsplit("/", 1)[1]
    if "@" in base:
        base = base.split("@", 1)[0]
    return base.strip()


def channel_number(name: str) -> Optional[str]:
    """The digits of a channel name, as they are written.

    ``SIP/00607-00000009`` -> ``"00607"`` (the leading zeros are kept, they
    are part of the numbering plan), ``SIP/isp0`` -> ``None``.
    """

    extension = channel_extension(name)
    return extension if extension.isdigit() else None


def parse_number_ranges(spec: Any) -> List[Tuple[str, str]]:
    """Parse ``"101-599"`` / ``"00401-00999"`` into digit string ranges.

    The length is part of the range: ``101-599`` are the three digit numbers
    101..599, and ``00401-00999`` are the five digit numbers 00401..00999.
    That is what keeps an extension (307) apart from a peer (00607) whose
    digits are the same but with a trunk access code in front of them.
    """

    if spec is None:
        return []
    if isinstance(spec, (list, tuple)):
        parts = [str(item) for item in spec]
    else:
        parts = str(spec).split(",")

    ranges: List[Tuple[str, str]] = []
    for part in parts:
        text = part.strip()
        if not text:
            continue
        low, separator, high = text.partition("-")
        low = low.strip()
        high = high.strip() if separator else low
        if low.isdigit() and high.isdigit():
            ranges.append((low, high))
    return ranges


def number_in_ranges(number: str, ranges: Sequence[Tuple[str, str]]) -> bool:
    """True when ``number`` is inside one of the digit string ranges."""

    for low, high in ranges:
        if len(number) != len(low) or len(number) != len(high):
            continue
        if low <= number <= high:
            return True
    return False


@dataclass
class DetectionRow:
    """One row of the detection table."""

    channel: str
    crmid: int
    direction: Optional[str] = None
    member_id: Optional[int] = None
    enabled: bool = True
    # The extension of the employee behind the channel.  It is not always
    # the number in the channel name: the peer 00607 belongs to 307.
    extension: Optional[str] = None


class DetectionTable:
    """In-memory cache of the detection table with channel matching."""

    def __init__(self, cfg: AppConfig, log: logging.Logger) -> None:
        self.cfg = cfg
        self.log = log
        self.rows: List[DetectionRow] = []
        self.columns: Dict[str, str] = {}
        self._loaded_at: float = 0.0

    # ------------------------------------------------------------------ SQL

    @property
    def _qualified_table(self) -> str:
        db = self.cfg.mysql.database.replace("`", "")
        table = self.cfg.mysql.table.replace("`", "")
        return f"`{db}`.`{table}`"

    def _connect(self):
        return pymysql.connect(
            host=self.cfg.mysql.host,
            port=self.cfg.mysql.port,
            user=self.cfg.mysql.user,
            password=self.cfg.mysql.password,
            database=self.cfg.mysql.database,
            charset=self.cfg.mysql.charset,
            connect_timeout=self.cfg.mysql.connect_timeout,
            cursorclass=pymysql.cursors.DictCursor,
            autocommit=True,
        )

    def _detect_columns(self, cursor) -> Dict[str, str]:
        """Return {logical_name: real_column} for the optional columns."""

        cursor.execute(
            """
            SELECT COLUMN_NAME FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
            """,
            (self.cfg.mysql.database, self.cfg.mysql.table),
        )
        available = {row["COLUMN_NAME"].lower() for row in cursor.fetchall()}
        found: Dict[str, str] = {}

        wanted = {
            "direction": (
                self.cfg.detection.direction_column,
                self.cfg.detection.direction_candidates,
            ),
            "member_id": (
                self.cfg.detection.member_id_column,
                self.cfg.detection.member_id_candidates,
            ),
            "enabled": (
                self.cfg.detection.enabled_column,
                self.cfg.detection.enabled_candidates,
            ),
            "extension": (
                self.cfg.detection.extension_column,
                self.cfg.detection.extension_candidates,
            ),
        }
        for logical, (explicit, candidates) in wanted.items():
            if explicit:
                if explicit.lower() in available:
                    found[logical] = explicit
                else:
                    self.log.warning(
                        "detection table has no column %r (configured as %s.%s.%s)",
                        explicit,
                        self.cfg.mysql.database,
                        self.cfg.mysql.table,
                        explicit,
                    )
                continue
            for candidate in candidates:
                if candidate.lower() in available:
                    found[logical] = candidate
                    break
        return found

    def reload(self) -> int:
        """Reload the table. Returns the number of usable rows."""

        detection = self.cfg.detection
        channel_col = detection.channel_column
        crmid_col = detection.crmid_column

        with self._connect() as conn:
            with conn.cursor() as cursor:
                self.columns = self._detect_columns(cursor)

                select = [f"`{channel_col}`", f"`{crmid_col}`"]
                for logical in ("direction", "member_id", "enabled", "extension"):
                    column = self.columns.get(logical)
                    if column:
                        select.append(f"`{column}`")

                sql = (
                    f"SELECT {', '.join(select)} FROM {self._qualified_table}"
                )
                self.log.debug("detection query: %s", sql)
                cursor.execute(sql)
                records = cursor.fetchall()

        rows: List[DetectionRow] = []
        for record in records:
            channel = record.get(channel_col)
            crmid = record.get(crmid_col)
            if channel is None or crmid is None:
                continue
            try:
                crmid_int = int(crmid)
            except (TypeError, ValueError):
                self.log.warning("non numeric %s=%r, row skipped", crmid_col, crmid)
                continue

            direction = None
            raw_direction = record.get(self.columns.get("direction", ""))
            if raw_direction:
                direction = str(raw_direction).strip().upper() or None
                if direction not in ("IN", "OUT"):
                    direction = None

            member_id = None
            raw_member = record.get(self.columns.get("member_id", ""))
            if raw_member is not None:
                try:
                    member_id = int(raw_member)
                except (TypeError, ValueError):
                    member_id = None

            enabled = True
            raw_enabled = record.get(self.columns.get("enabled", ""))
            if raw_enabled is not None:
                enabled = str(raw_enabled).strip().lower() not in (
                    "0",
                    "false",
                    "no",
                    "off",
                    "disabled",
                )

            extension = None
            raw_extension = record.get(self.columns.get("extension", ""))
            if raw_extension is not None:
                extension = str(raw_extension).strip() or None

            rows.append(
                DetectionRow(
                    channel=str(channel).strip(),
                    crmid=crmid_int,
                    direction=direction,
                    member_id=member_id,
                    enabled=enabled,
                    extension=extension,
                )
            )

        self.rows = [row for row in rows if row.enabled]
        for row in rows:
            if not row.enabled:
                self.log.info(
                    "detection row %s is disabled and is not used", row.channel
                )
        self._loaded_at = time.time()
        self.log.info(
            "detection table %s loaded: %d row(s) (optional columns: %s)",
            self._qualified_table,
            len(self.rows),
            ", ".join(f"{k}={v}" for k, v in sorted(self.columns.items())) or "none",
        )
        return len(self.rows)

    def reload_if_due(self) -> None:
        """Reload when the configured interval has elapsed."""

        interval = max(5, self.cfg.detection.reload_interval)
        if time.time() - self._loaded_at < interval:
            return
        try:
            self.reload()
        except Exception as exc:  # keep the old cache on failure
            self.log.error("detection table reload failed: %s", exc)

    # -------------------------------------------------------------- matching

    def match(self, channel_name: str) -> Optional[DetectionRow]:
        """Find the detection row that owns ``channel_name``.

        Four ways to write the channel of a row, all of them work:

        * ``SIP/1010``  - the base name of ``SIP/1010-00000001``
        * ``1010``      - only the number of the channel
        * ``SIP/sev*``  - a glob
        * ``SIP/1010-00000001`` - exactly this channel
        """

        if not channel_name or not self.rows:
            return None

        channel = channel_name.strip()
        base = base_channel(channel)
        mode = self.cfg.detection.match_mode

        if mode in ("auto", "exact"):
            for row in self.rows:
                if row.channel == channel:
                    return row

        if mode in ("auto", "base"):
            for row in self.rows:
                if base_channel(row.channel) == base:
                    return row

        if mode in ("auto", "number"):
            # The table often names the channel by its number only ("1010",
            # "00607"), while Asterisk names it "SIP/1010-00000001".
            number = channel_number(channel)
            if number:
                for row in self.rows:
                    row_number = channel_number(row.channel)
                    if row_number and row_number == number:
                        return row
            # The name of the channel without its prefix: the row "307a"
            # belongs to the channel "SIP/307a-00001234" - a name is not
            # always a number.
            name = channel_extension(channel)
            if name:
                for row in self.rows:
                    row_name = channel_extension(row.channel)
                    if row_name and row_name == name:
                        return row

        if mode in ("auto", "glob"):
            for row in self.rows:
                if fnmatch.fnmatch(channel, row.channel):
                    return row
                if fnmatch.fnmatch(base, base_channel(row.channel)):
                    return row

        return None
