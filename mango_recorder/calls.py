"""Persistent log of the monitored calls.

The table is optional: without it the recorder still works and keeps the
JSONL audit log.  With it you get three extra things:

* a queryable history of every detected call (start/stop, direction, numbers)
* the state of the upload, so a failed upload is retried instead of lost
* the MANGO ``request_id``, so the recognition result can be looked up later
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pymysql

from .config import AppConfig

STATUS_PENDING = "pending"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"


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

    # ----------------------------------------------------------------- API

    def check(self) -> bool:
        """Check that the table exists. Never raises."""

        if not self.cfg.calls.enabled:
            return False
        try:
            self._run(f"SELECT 1 FROM {self._table} LIMIT 1", fetch=True)
        except Exception as exc:
            self._degrade(exc)
            return False
        self.available = True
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

        if not self.available and not self.check():
            return None
        try:
            started = getattr(leg, "started_at", None) or session.started_at
            started = started or session.created_at
            stopped = getattr(leg, "stopped_at", None) or session.stopped_at
            row_id = self._run(
                f"""
                INSERT INTO {self._table}
                  (`channel`, `uniqueid`, `linkedid`, `leg`, `crmid`, `member_id`,
                   `direction`, `direction_source`, `from_number`, `to_number`,
                   `started_at`, `stopped_at`, `duration_s`, `wav_file`, `status`,
                   `payload`)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    session.channel,
                    session.uniqueid or None,
                    getattr(session, "linkedid", "") or None,
                    getattr(leg, "index", None) or getattr(session, "leg", 1),
                    session.row.crmid,
                    getattr(session.row, "member_id", None),
                    meta.direction,
                    session.direction_source,
                    meta.from_number,
                    meta.to_number,
                    started.replace(tzinfo=None) if started else None,
                    stopped.replace(tzinfo=None) if stopped else None,
                    _duration(started, stopped),
                    wav_file,
                    status,
                    json_body,
                ),
            )
            return int(row_id)
        except Exception as exc:
            self._degrade(exc)
            return None

    def finish(self, call_id: Optional[int], result, error: str = "") -> None:
        """Store the outcome of the upload."""

        if not call_id or not self.available:
            return
        status = STATUS_DONE if (result is not None and result.ok) else STATUS_FAILED
        message = error or (result.error if result is not None else "not uploaded")
        try:
            self._run(
                f"""
                UPDATE {self._table}
                   SET `status` = %s,
                       `mango_result` = %s,
                       `request_id` = %s,
                       `http_status` = %s,
                       `error` = %s,
                       `attempts` = `attempts` + 1
                 WHERE `id` = %s
                """,
                (
                    status,
                    result.result_code if result is not None else None,
                    result.request_id if result is not None else None,
                    result.http_status if result is not None else 0,
                    str(message)[:512],
                    call_id,
                ),
            )
        except Exception as exc:
            self._degrade(exc)

    def pending(self, limit: int = 20) -> List[StoredCall]:
        """Calls that still have to be uploaded."""

        if not self.available:
            return []
        try:
            rows = self._run(
                f"""
                SELECT `id`, `channel`, `wav_file`, `attempts`, `payload`
                  FROM {self._table}
                 WHERE `status` IN (%s, %s)
                   AND `attempts` < %s
                 ORDER BY `id`
                 LIMIT %s
                """,
                (STATUS_PENDING, STATUS_FAILED, self.cfg.calls.max_attempts, limit),
                fetch=True,
            )
        except Exception as exc:
            self._degrade(exc)
            return []

        stored: List[StoredCall] = []
        for row in rows:
            payload = row["payload"]
            if isinstance(payload, bytes):
                payload = payload.decode("utf-8", "replace")
            stored.append(
                StoredCall(
                    id=int(row["id"]),
                    channel=str(row["channel"]),
                    wav_file=str(row["wav_file"] or ""),
                    attempts=int(row["attempts"] or 0),
                    payload=str(payload or ""),
                )
            )
        return stored

    def mark_failed(self, call_id: int, error: str) -> None:
        """Mark a call as failed without an upload attempt."""

        if not self.available:
            return
        try:
            self._run(
                f"""
                UPDATE {self._table}
                   SET `status` = %s, `error` = %s, `attempts` = `attempts` + 1
                 WHERE `id` = %s
                """,
                (STATUS_FAILED, str(error)[:512], call_id),
            )
        except Exception as exc:
            self._degrade(exc)
