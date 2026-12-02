"""The MANGO OFFICE staff list: extension -> MANGO user_id.

Endpoint (MANGO OFFICE API, section 3.7.1):

    POST /vpbx/config/users/request
    application/x-www-form-urlencoded:
        vpbx_api_key = <api key>
        sign         = <signature>
        json         = {"extension": "307"}
                     or {"ext_fields": ["general.user_id", "general.sips", "groups"]}

The answer is a JSON object with a ``users`` mapping.  Every employee has a
``general`` part (name, email, department, position) and a ``telephony`` part
(extension, outgoing line, numbers).  ``general.user_id`` - the id that the
recognition endpoint expects in the ``user_id`` field of the payload - is only
present when it was asked for in ``ext_fields``, so it must be requested
explicitly.

Without ``extension`` the endpoint answers with the whole staff list.

This module answers the question "which MANGO user_id belongs to this
extension?" and checks the ``crmid`` column of the detection table against
the ids that MANGO really knows.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .detection import channel_extension
from .mango_api import MangoClient

# The extra fields the recorder needs: the MANGO id and the SIP accounts.
DEFAULT_EXT_FIELDS: Sequence[str] = (
    "general.user_id",
    "general.sips",
    "groups",
)


@dataclass
class MangoUser:
    """One employee of the MANGO OFFICE staff list."""

    extension: str = ""
    user_id: Optional[int] = None
    name: str = ""
    email: str = ""
    department: str = ""
    position: str = ""
    sips: List[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        """Something that identifies the employee in a log line."""

        return self.name or self.extension or "?"


@dataclass
class CrmidCheck:
    """The result of checking one detection row against the staff list."""

    channel: str
    crmid: int
    extension: str
    matched: Optional[MangoUser] = None
    suggested: Optional[MangoUser] = None
    ambiguous: bool = False

    @property
    def ok(self) -> bool:
        """The stored crmid is a user_id that MANGO knows."""

        return self.matched is not None

    @property
    def status(self) -> str:
        if self.ok:
            return "ok"
        if self.suggested is not None:
            return "wrong"
        return "unknown"


# --------------------------------------------------------------------- parsing


def _as_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value)


def _find_users(body: Any) -> Dict[str, Any]:
    """The mapping of employees, whatever shape the answer has."""

    if isinstance(body, list):
        return {
            str(index): item for index, item in enumerate(body) if isinstance(item, dict)
        }
    if not isinstance(body, dict):
        return {}

    users = body.get("users")
    if isinstance(users, dict):
        return users
    if isinstance(users, list):
        return {
            str(index): item for index, item in enumerate(users) if isinstance(item, dict)
        }

    # some installations nest the answer one level deeper
    for value in body.values():
        if isinstance(value, dict):
            found = _find_users(value)
            if found:
                return found
    return {}


def _parse_sips(raw: Any) -> List[str]:
    sips: List[str] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                value = (
                    item.get("number")
                    or item.get("sip")
                    or item.get("user")
                    or item.get("username")
                    or ""
                )
            else:
                value = item
            text = _as_text(value)
            if text:
                sips.append(text)
    elif isinstance(raw, str):
        text = raw.strip()
        if text:
            sips.append(text)
    return sips


def _parse_user(record: Dict[str, Any], fallback_extension: str = "") -> MangoUser:
    general = record.get("general")
    general = general if isinstance(general, dict) else {}
    telephony = record.get("telephony")
    telephony = telephony if isinstance(telephony, dict) else {}

    extension = (
        _as_text(telephony.get("extension"))
        or _as_text(record.get("extension"))
        or fallback_extension
    )

    return MangoUser(
        extension=extension,
        user_id=_as_int(general.get("user_id")),
        name=_as_text(general.get("name")),
        email=_as_text(general.get("email")),
        department=_as_text(general.get("department")),
        position=_as_text(general.get("position")),
        sips=_parse_sips(general.get("sips")),
    )


def parse_users(body: Any, fallback_extension: str = "") -> List[MangoUser]:
    """Turn the answer of the staff list endpoint into a list of employees."""

    container = _find_users(body)
    users = [
        _parse_user(record, fallback_extension)
        for record in container.values()
        if isinstance(record, dict)
    ]
    users.sort(key=lambda user: (user.extension, user.user_id or 0))
    return users


# --------------------------------------------------------------------- request


def request_users(
    client: MangoClient,
    extension: Optional[str] = None,
    ext_fields: Optional[Sequence[str]] = DEFAULT_EXT_FIELDS,
) -> Dict[str, Any]:
    """The raw answer of the staff list endpoint."""

    payload: Dict[str, Any] = {}
    if extension:
        payload["extension"] = str(extension)
    if ext_fields:
        payload["ext_fields"] = list(ext_fields)
    return client.post_signed(client.users_url, payload)


def fetch_users(
    client: MangoClient,
    extension: Optional[str] = None,
    ext_fields: Optional[Sequence[str]] = DEFAULT_EXT_FIELDS,
    log: Optional[logging.Logger] = None,
) -> List[MangoUser]:
    """Ask MANGO for the staff list, or for one employee."""

    body = request_users(client, extension, ext_fields)
    users = parse_users(body, fallback_extension=str(extension or ""))

    if not users and not extension and ext_fields:
        # some installations only answer the empty body with the whole list
        if log:
            log.warning("the staff list came back empty, retrying without ext_fields")
        body = request_users(client, extension=None, ext_fields=None)
        users = parse_users(body)

    return users


# --------------------------------------------------------------------- indexing


def index_by_extension(users: Iterable[MangoUser]) -> Dict[str, List[MangoUser]]:
    """extension -> employees.  Several employees may share an extension."""

    index: Dict[str, List[MangoUser]] = {}
    for user in users:
        if user.extension:
            index.setdefault(user.extension, []).append(user)
    return index


def index_by_user_id(users: Iterable[MangoUser]) -> Dict[int, MangoUser]:
    """MANGO user_id -> employee."""

    index: Dict[int, MangoUser] = {}
    for user in users:
        if user.user_id is not None and user.user_id not in index:
            index[user.user_id] = user
    return index


# ------------------------------------------------------------------- the check


def check_crmids(rows: Iterable[Any], users: Iterable[MangoUser]) -> List[CrmidCheck]:
    """Compare the ``crmid`` of the detection table with the MANGO ids.

    ``rows`` are ``DetectionRow`` objects: anything with a ``channel`` and a
    ``crmid`` attribute works.
    """

    user_list = list(users)
    by_id = index_by_user_id(user_list)
    by_extension = index_by_extension(user_list)

    checks: List[CrmidCheck] = []
    for row in rows:
        channel = _as_text(getattr(row, "channel", ""))
        try:
            crmid = int(getattr(row, "crmid"))
        except (TypeError, ValueError):
            continue

        # The employee behind the channel.  The extension column wins over
        # the number in the channel name: the peer 00607 belongs to 307.
        extension = _as_text(getattr(row, "extension", "")) or channel_extension(channel)

        matched = by_id.get(crmid)

        candidates = by_extension.get(extension, [])
        suggested: Optional[MangoUser] = None
        ambiguous = False
        if matched is None and candidates:
            # the extension is known, so the employee can be pointed at
            different = [item for item in candidates if item.user_id != crmid]
            suggested = (different or candidates)[0]
            ambiguous = len(candidates) > 1

        checks.append(
            CrmidCheck(
                channel=channel,
                crmid=crmid,
                extension=extension,
                matched=matched,
                suggested=suggested,
                ambiguous=ambiguous,
            )
        )
    return checks


# ------------------------------------------------------------------- reporting


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    def line(cells: Sequence[str]) -> str:
        return "  ".join(
            cell.ljust(widths[index]) for index, cell in enumerate(cells)
        ).rstrip()

    out = [line(headers), "  ".join("-" * width for width in widths)]
    out.extend(line(row) for row in rows)
    return "\n".join(out)


def format_users_table(users: Sequence[MangoUser]) -> str:
    """The staff list as a readable table."""

    if not users:
        return "MANGO returned no employees."

    rows = []
    for user in users:
        rows.append(
            [
                user.extension or "-",
                str(user.user_id) if user.user_id is not None else "-",
                user.name or "-",
                user.department or "-",
                user.position or "-",
                user.email or "-",
            ]
        )
    return _table(
        ["extension", "user_id", "name", "department", "position", "email"], rows
    )


def format_crmid_report(checks: Sequence[CrmidCheck]) -> str:
    """The comparison of the detection table with the MANGO staff list."""

    if not checks:
        return "the detection table is empty."

    rows = []
    for check in checks:
        if check.ok:
            status = "ok"
            mango_id = str(check.matched.user_id) if check.matched else "-"
            name = check.matched.label if check.matched else "-"
        elif check.suggested is not None:
            status = "wrong"
            mango_id = (
                str(check.suggested.user_id)
                if check.suggested.user_id is not None
                else "-"
            )
            name = check.suggested.label
        else:
            status = "unknown"
            mango_id = "-"
            name = "-"
        if check.ambiguous:
            status += "?"
        rows.append(
            [
                check.channel,
                str(check.crmid),
                check.extension or "-",
                status,
                mango_id,
                name,
            ]
        )

    broken = [check for check in checks if not check.ok]
    out = [
        _table(
            ["channel", "crmid", "extension", "status", "mango user_id", "name"],
            rows,
        ),
        "",
        f"{len(checks) - len(broken)}/{len(checks)} crmid value(s) are known to MANGO.",
    ]
    if broken:
        out.append("")
        out.append("the rows marked 'wrong' can be fixed with the SQL below.")
    return "\n".join(out)


def _sql_text(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


def format_crmid_sql(
    checks: Sequence[CrmidCheck],
    qualified_table: str,
    crmid_column: str,
    channel_column: str = "channel",
) -> str:
    """The UPDATE statements that repair the detection table."""

    statements = []
    for check in checks:
        if check.ok or check.suggested is None:
            continue
        if check.suggested.user_id is None:
            continue
        statements.append(
            f"UPDATE {qualified_table} SET `{crmid_column}` = "
            f"{check.suggested.user_id} WHERE `{channel_column}` = "
            f"{_sql_text(check.channel)};"
        )
    if not statements:
        return ""
    return "\n".join(statements)
