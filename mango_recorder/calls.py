"""Persistent log of the monitored calls.

The table is optional: without it the recorder still works and keeps the
JSONL audit log.  With it you get three extra things:

* a queryable history of every detected call (start/stop, direction, numbers)
* the state of the upload, so a failed upload is retried instead of lost
* the MANGO ``request_id``, so the recognition result can be looked up later

The recorder writes a row for **every** detected call - also for the calls
whose recording cannot be uploaded.  The row is written before the upload
starts, so a call is never lost, whatever happens with the audio.

The table is created by ``sql/create_tables.sql``.  A table that was made
with an older version of that file keeps working: the recorder reads the
columns that really exist and writes only those.  ``--migrate-calls`` adds
the columns that are missing.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import pymysql

from .config import AppConfig, resolve_timezone, to_local

STATUS_PENDING = "pending"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"

# The columns of the calls table.  They are also used by --migrate-calls to
# add the columns that an older table does not have yet.
CALL_COLUMNS: Dict[str, str] = {
    "id": "BIGINT UNSIGNED NOT NULL AUTO_INCREMENT",
    "channel": "VARCHAR(255) NOT NULL",
    "uniqueid": "VARCHAR(64) NULL",
    "linkedid": "VARCHAR(64) NULL",
    "leg": "INT NOT NULL DEFAULT 1",
    "crmid": "INT NOT NULL",
    "member_id": "INT NULL",
    "direction": "VARCHAR(4) NULL",
    "direction_source": "VARCHAR(64) NULL",
    "from_number": "VARCHAR(64) NULL",
    "to_number": "VARCHAR(64) NULL",
    "started_at": "DATETIME NULL",
    "stopped_at": "DATETIME NULL",
    "duration_s": "DECIMAL(10,3) NULL",
    "wav_file": "VARCHAR(255) NULL",
    "status": "ENUM('pending','done','failed','skipped') NOT NULL DEFAULT 'pending'",
    "payload": "LONGTEXT NULL",
    "mango_result": "INT NULL",
    "request_id": "BIGINT NULL",
    "http_status": "INT NULL",
    "error": "VARCHAR(512) NULL",
    "attempts": "INT NOT NULL DEFAULT 0",
    "created_at": "DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP",
    "updated_at": "DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP",
}

# The columns of an INSERT, in the order of the values.
INSERT_COLUMNS: Tuple[str, ...] = (
    "channel",
    "uniqueid",
    "linkedid",
    "leg",
    "crmid",
    "member_id",
    "direction",
    "direction_source",
    "from_number",
    "to_number",
    "started_at",
    "stopped_at",
    "duration_s",
    "wav_file",
    "status",
    "payload",
    "created_at",
)

# The columns of the UPDATE that stores the outcome of the upload.
FINISH_COLUMNS: Tuple[str, ...] = (
    "status",
    "mango_result",
    "request_id",
    "http_status",
    "error",
    "attempts",
    "updated_at",
)


def _duration(start, stop) -> Optional[float]:
    """The length of a call in seconds."""

    if not start or not stop:
        return None
    return (stop - start).total_seconds()


@dataclass
class StoredCall:
    """One row of the calls table."""

    id: int
    channel: str
    wav_file: str
    attempts: int
    payload: str  # the exact JSON body that was signed and sent
    error: str = ""  # why the call was not uploaded
    created_at: object = None  # when the row was written


class CallStore:
    """Read/write access to the calls table."""

    def __init__(
        self,
        cfg: AppConfig,
        log: logging.Logger,
        connect: Optional[Callable[[], Any]] = None,
    ) -> None:
        self.cfg = cfg
        self.log = log
        self._connect_factory = connect or self._default_connect
        self.available = False
        self._warned = False
        self.failures = 0
        # The timezone the timestamps are written in: the local time of the
        # server, or the one of the configuration.
        self.tz = resolve_timezone(getattr(cfg, "timezone", ""), log)
        # The columns the table really has (None = not known yet).
        self._columns: Optional[Set[str]] = None

    # ------------------------------------------------------------- plumbing

    def _default_connect(self):
        mysql = self.cfg.mysql
        return pymysql.connect(
            host=mysql.host,
            port=mysql.port,
            user=mysql.user,
            password=mysql.password,
            database=mysql.database,
            charset=mysql.charset,
            connect_timeout=mysql.connect_timeout,
            cursorclass=pymysql.cursors.DictCursor,
            autocommit=True,
        )

    @property
    def _table(self) -> str:
        """The qualified name of the calls table.

        Its schema is ``calls.database``; when that is empty the calls table
        lives in the schema of the detection table.
        """

        db = (self.cfg.calls.database or self.cfg.mysql.database).replace("`", "")
        table = self.cfg.calls.table.replace("`", "")
        return f"`{db}`.`{table}`"

    @property
    def table_name(self) -> str:
        """The qualified name of the calls table."""

        return self._table

    def _run(self, sql: str, args: tuple = (), fetch: bool = False):
        connection = self._connect_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(sql, args)
                if fetch:
                    return cursor.fetchall()
                return getattr(cursor, "lastrowid", 0)
        finally:
            try:
                connection.close()
            except Exception:  # pragma: no cover - best effort
                pass

    def _degrade(self, exc: Exception) -> None:
        """The table is unusable: say it loudly, the first time and then every 10."""

        self.failures += 1
        if self._warned and self.failures % 10:
            self.log.debug("calls table error #%d: %s", self.failures, exc)
            return
        self._warned = True
        self.log.error(
            "the calls table %s is not usable (error #%d): %s -- the recorder keeps "
            "working with the audit log, but the calls are NOT stored and the "
            "uploads are NOT retried",
            self._table,
            self.failures,
            exc,
        )
        self.available = False

    # ------------------------------------------------------------- columns

    def columns(self, refresh: bool = False) -> Optional[Set[str]]:
        """The columns the calls table really has.

        None means "not known": the table could not be read.  Then every
        column of the schema is used, and MySQL tells us what is wrong.
        """

        if self._columns is not None and not refresh:
            return self._columns
        try:
            rows = self._run(f"SHOW COLUMNS FROM {self._table}", fetch=True)
        except Exception as exc:
            self.log.debug("cannot read the columns of %s: %s", self._table, exc)
            return None
        names: Set[str] = set()
        for row in rows or ():
            name = None
            if isinstance(row, dict):
                name = row.get("Field") or row.get("field")
            elif isinstance(row, (list, tuple)) and row:
                name = row[0]
            if name:
                names.add(str(name).strip().lower())
        self._columns = names or None
        return self._columns

    def _usable(self, names: Sequence[str]) -> List[str]:
        """The names of the columns that the table really has.

        When the columns are not known, all of them are used: MySQL answers
        with a precise error instead of a guess.
        """

        available = self.columns()
        if not available:
            return list(names)
        return [name for name in names if name in available]

    def missing_columns(self) -> List[str]:
        """The columns of the schema that the table does not have."""

        available = self.columns()
        if not available:
            return []
        return [name for name in CALL_COLUMNS if name not in available]

    # ----------------------------------------------------------------- API

    def check(self) -> bool:
        """Check that the table exists. Never raises."""

        if not self.cfg.calls.enabled:
            self.log.warning(
                "the calls table is disabled (calls.enabled: false) - the calls "
                "are NOT stored"
            )
            return False
        try:
            self._run(f"SELECT 1 FROM {self._table} LIMIT 1", fetch=True)
        except Exception as exc:
            self._degrade(exc)
            return False
        self.available = True
        self._warned = False
        self.failures = 0
        columns = self.columns(refresh=True)
        if columns:
            missing = self.missing_columns()
            self.log.info(
                "calls table %s is ready (%d column(s))", self._table, len(columns)
            )
            if missing:
                self.log.warning(
                    "the calls table %s does not have the column(s) %s - they are "
                    "not written; add them with: python -m mango_recorder "
                    "--config %s --migrate-calls",
                    self._table,
                    ", ".join(missing),
                    self.cfg.env_file or "config.yaml",
                )
        else:
            self.log.info("calls table %s is ready", self._table)
        return True

    def create(
        self,
        session,
        meta,
        json_body: str,
        wav_file: str,
        status: str = STATUS_PENDING,
        leg=None,
    ) -> Optional[int]:
        """Insert the call as pending and return its row id.

        The leg is the copy of the call that is uploaded.  It is passed
        separately, because the call may already have gone on to its next
        leg while the upload is running.
        """

        channel = getattr(session, "channel", "?")
        if not self.cfg.calls.enabled:
            self.log.error(
                "the call %s is NOT stored: the calls table is disabled "
                "(calls.enabled: false)",
                channel,
            )
            return None
        if not self.available and not self.check():
            self.log.error("the call %s is NOT stored", channel)
            return None

        started = getattr(leg, "started_at", None) or session.started_at
        started = started or session.created_at
        stopped = getattr(leg, "stopped_at", None) or session.stopped_at
        # The times are written in the timezone of the recorder: the local
        # time of the server, not the time of Greenwich.
        tz = self.tz
        now = datetime.now(timezone.utc)
        values: Dict[str, Any] = {
            "channel": session.channel,
            "uniqueid": session.uniqueid or None,
            "linkedid": getattr(session, "linkedid", "") or None,
            "leg": getattr(leg, "index", None) or getattr(session, "leg", 1),
            "crmid": session.row.crmid,
            "member_id": getattr(session.row, "member_id", None),
            "direction": meta.direction,
            "direction_source": session.direction_source,
            "from_number": meta.from_number,
            "to_number": meta.to_number,
            "started_at": to_local(started, tz),
            "stopped_at": to_local(stopped, tz),
            "duration_s": _duration(started, stopped),
            "wav_file": wav_file,
            "status": status,
            "payload": json_body,
            "created_at": to_local(now, tz),
        }

        columns = self._usable(INSERT_COLUMNS)
        if not columns:
            self.log.error(
                "the call %s is NOT stored: the calls table %s has none of the "
                "columns the recorder needs",
                channel,
                self._table,
            )
            return None

        placeholders = ", ".join(["%s"] * len(columns))
        names = ", ".join(f"`{name}`" for name in columns)
        try:
            row_id = self._run(
                f"INSERT INTO {self._table} ({names}) VALUES ({placeholders})",
                tuple(values[name] for name in columns),
            )
            row_id = int(row_id)
            self.available = True
            self.log.info(
                "call #%d stored in %s (%s, %s)",
                row_id,
                self._table,
                status,
                channel,
            )
            return row_id
        except Exception as exc:
            self._degrade(exc)
            self._explain_insert_error(exc)
            return None

    def _explain_insert_error(self, exc: Exception) -> None:
        """Turn a MySQL error into something that can be fixed."""

        text = str(exc)
        if "Unknown column" in text:
            self.log.error(
                "the calls table %s does not have every column the recorder "
                "writes - add the missing ones with: python -m mango_recorder "
                "--config %s --migrate-calls",
                self._table,
                self.cfg.env_file or "config.yaml",
            )
        elif "command denied" in text or "denied to user" in text:
            self.log.error(
                "the MySQL user %r may not write into %s - grant it: "
                "GRANT SELECT, INSERT, UPDATE ON %s TO '%s'@'%%'",
                self.cfg.mysql.user,
                self._table,
                self._table,
                self.cfg.mysql.user,
            )
        elif "doesn't exist" in text or "Unknown database" in text:
            self.log.error(
                "the calls table %s does not exist - create it with "
                "sql/create_tables.sql",
                self._table,
            )

    def finish(self, call_id: Optional[int], result, error: str = "") -> None:
        """Store the outcome of the upload."""

        if not call_id:
            return
        if not self.available and not self.check():
            return
        status = STATUS_DONE if (result is not None and result.ok) else STATUS_FAILED
        message = error or (result.error if result is not None else "not uploaded")
        tz = self.tz
        values: Dict[str, Any] = {
            "status": status,
            "mango_result": result.result_code if result is not None else None,
            "request_id": result.request_id if result is not None else None,
            "http_status": result.http_status if result is not None else 0,
            "error": str(message)[:512],
            "updated_at": to_local(datetime.now(timezone.utc), tz),
        }

        columns = self._usable(FINISH_COLUMNS)
        sets: List[str] = []
        args: List[Any] = []
        for name in columns:
            if name == "attempts":
                sets.append("`attempts` = `attempts` + 1")
                continue
            sets.append(f"`{name}` = %s")
            args.append(values[name])
        if not sets:
            return
        args.append(call_id)
        try:
            self._run(
                f"UPDATE {self._table} SET {', '.join(sets)} WHERE `id` = %s",
                tuple(args),
            )
            self.available = True
        except Exception as exc:
            self._degrade(exc)

    def pending(self, limit: int = 20) -> List[StoredCall]:
        """Calls that still have to be uploaded."""

        if not self.available:
            return []
        wanted = ("id", "channel", "wav_file", "attempts", "payload", "error", "created_at")
        columns = self._usable(wanted)
        if "id" not in columns:
            return []
        try:
            select = ", ".join(f"`{name}`" for name in columns)
            sql = f"SELECT {select} FROM {self._table}"
            args: List[Any] = []
            if "status" in self._usable(("status",)):
                sql += " WHERE `status` IN (%s, %s)"
                args.extend([STATUS_PENDING, STATUS_FAILED])
                if "attempts" in columns:
                    sql += " AND `attempts` < %s"
                    args.append(self.cfg.calls.max_attempts)
            elif "attempts" in columns:
                sql += " WHERE `attempts` < %s"
                args.append(self.cfg.calls.max_attempts)
            sql += " ORDER BY `id` LIMIT %s"
            args.append(limit)
            rows = self._run(sql, tuple(args), fetch=True)
        except Exception as exc:
            self._degrade(exc)
            return []

        stored: List[StoredCall] = []
        for row in rows or ():
            payload = row.get("payload")
            if isinstance(payload, bytes):
                payload = payload.decode("utf-8", "replace")
            stored.append(
                StoredCall(
                    id=int(row.get("id") or 0),
                    channel=str(row.get("channel") or ""),
                    wav_file=str(row.get("wav_file") or ""),
                    attempts=int(row.get("attempts") or 0),
                    payload=str(payload or ""),
                    error=str(row.get("error") or ""),
                    created_at=row.get("created_at"),
                )
            )
        return stored

    def mark_skipped(self, call_id: Optional[int], reason: str) -> None:
        """Mark a call as skipped: it is tracked, but it is not uploaded.

        The call was never sent to MANGO: the row says why.  The counter of
        the upload attempts is not touched - there was no attempt.
        """

        if not call_id:
            return
        if not self.available and not self.check():
            return
        columns = self._usable(("status", "error", "updated_at"))
        sets: List[str] = []
        args: List[Any] = []
        values = {
            "status": STATUS_SKIPPED,
            "error": str(reason)[:512],
            "updated_at": to_local(datetime.now(timezone.utc), self.tz),
        }
        for name in columns:
            sets.append(f"`{name}` = %s")
            args.append(values[name])
        if not sets:
            return
        args.append(call_id)
        try:
            self._run(
                f"UPDATE {self._table} SET {', '.join(sets)} WHERE `id` = %s",
                tuple(args),
            )
        except Exception as exc:
            self._degrade(exc)

    def mark_failed(self, call_id: int, error: str) -> None:
        """Mark a call as failed without an upload attempt."""

        if not self.available:
            return
        columns = self._usable(("status", "error", "attempts", "updated_at"))
        sets: List[str] = []
        args: List[Any] = []
        tz = self.tz
        values = {
            "status": STATUS_FAILED,
            "error": str(error)[:512],
            "updated_at": to_local(datetime.now(timezone.utc), tz),
        }
        for name in columns:
            if name == "attempts":
                sets.append("`attempts` = `attempts` + 1")
                continue
            sets.append(f"`{name}` = %s")
            args.append(values[name])
        if not sets:
            return
        args.append(call_id)
        try:
            self._run(
                f"UPDATE {self._table} SET {', '.join(sets)} WHERE `id` = %s",
                tuple(args),
            )
        except Exception as exc:
            self._degrade(exc)

    # ------------------------------------------------------------ diagnosis

    def last_rows(self, limit: int = 5) -> List[Dict[str, Any]]:
        """The last rows of the calls table (for --check)."""

        wanted = (
            "id",
            "channel",
            "crmid",
            "direction",
            "started_at",
            "stopped_at",
            "status",
            "error",
        )
        columns = self._usable(wanted)
        if "id" not in columns:
            return []
        select = ", ".join(f"`{name}`" for name in columns)
        try:
            rows = self._run(
                f"SELECT {select} FROM {self._table} ORDER BY `id` DESC LIMIT %s",
                (int(limit),),
                fetch=True,
            )
        except Exception as exc:
            self._degrade(exc)
            return []
        return [dict(row) for row in rows or ()]

    def self_test(self) -> Tuple[bool, str]:
        """Write a row, read it back and remove it again.

        This proves that the MySQL user may write into the calls table - the
        one thing that has to work for the calls to show up there.
        """

        if not self.cfg.calls.enabled:
            return False, "the calls table is disabled (calls.enabled: false)"
        if not self.check():
            return False, "the calls table cannot be read"

        marker = f"self-test-{int(time.time())}"
        columns = self._usable(("channel", "crmid", "status"))
        if "channel" not in columns or "crmid" not in columns:
            return False, "the table has neither a channel nor a crmid column"
        values: Dict[str, Any] = {
            "channel": marker,
            "crmid": 0,
            "status": STATUS_FAILED,
        }
        names = ", ".join(f"`{name}`" for name in columns)
        placeholders = ", ".join(["%s"] * len(columns))
        try:
            row_id = int(
                self._run(
                    f"INSERT INTO {self._table} ({names}) VALUES ({placeholders})",
                    tuple(values[name] for name in columns),
                )
            )
        except Exception as exc:
            self._degrade(exc)
            self._explain_insert_error(exc)
            return False, f"the row could not be written: {exc}"

        try:
            rows = self._run(
                f"SELECT `id`, `channel` FROM {self._table} WHERE `id` = %s",
                (row_id,),
                fetch=True,
            )
            found = bool(rows)
        except Exception as exc:
            self._degrade(exc)
            return False, f"the row could not be read back: {exc}"

        try:
            self._run(f"DELETE FROM {self._table} WHERE `id` = %s", (row_id,))
        except Exception as exc:
            self._degrade(exc)
            return False, f"the test row could not be removed: {exc}"

        if not found:
            return False, "the row was written but could not be read back"
        return True, f"row #{row_id} was written, read back and removed again"

    def migrate(self) -> Tuple[List[str], List[str]]:
        """Add the columns that the table is missing.

        Returns (added, failed).  The call is idempotent: a column that is
        already there is left alone.
        """

        available = self.columns(refresh=True)
        if not available:
            return [], ["the columns of the table could not be read"]

        added: List[str] = []
        failed: List[str] = []
        for name, definition in CALL_COLUMNS.items():
            if name == "id" or name in available:
                continue
            try:
                self._run(
                    f"ALTER TABLE {self._table} ADD COLUMN `{name}` {definition}"
                )
                added.append(name)
            except Exception as exc:
                failed.append(f"{name}: {exc}")
        self.columns(refresh=True)
        return added, failed
