"""Loading of a ``.env`` file.

The secrets do not have to be exported in every shell and repeated in the
systemd unit: they can live in a ``.env`` file next to the config file.

    MANGO_API_KEY=xxxx
    MANGO_API_SALT=yyyy
    MYSQL_PASSWORD="a value with spaces"

The rules are the usual ones:

* ``KEY=value``, ``export KEY=value`` and ``#`` comments are accepted
* the value may be quoted with ``"`` or ``'``, the quotes are removed
* inside a double quoted value ``\\n``, ``\\r``, ``\\t``, ``\\"`` and ``\\\\``
  are the usual escapes
* an unquoted value ends at the first ``#`` that follows a space
* a line without ``=`` is ignored

The file is only a **fallback**: an environment variable that is already set
wins, so a systemd ``EnvironmentFile``, a container ``env_file`` or a one-off
``MANGO_API_KEY=... ./run.sh`` still overrides what the file says.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, Optional

_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
_ESCAPE_RE = re.compile(r"\\(.)")


def _unquote(value: str) -> str:
    """Remove the quotes of a value and decode the escapes."""

    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        inner = value[1:-1]
        if value[0] == '"':
            inner = _ESCAPE_RE.sub(
                lambda match: _ESCAPES.get(match.group(1), match.group(1)), inner
            )
        return inner

    # an unquoted value ends at " #" (a "#" without a space is part of it)
    index = value.find(" #")
    if index >= 0:
        value = value[:index]
    return value.strip()


def parse_env(text: str) -> Dict[str, str]:
    """Parse the content of a .env file."""

    values: Dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()

        key, separator, value = line.partition("=")
        if not separator:
            continue
        key = key.strip()
        if not key:
            continue
        values[key] = _unquote(value.strip())
    return values


def load_env_file(path: str | Path) -> Dict[str, str]:
    """Read a .env file.  A missing file is not an error."""

    env_path = Path(path)
    if not env_path.is_file():
        return {}
    return parse_env(env_path.read_text(encoding="utf-8"))


def apply_env_file(
    path: str | Path, override: bool = False
) -> Dict[str, str]:
    """Put the values of a .env file into ``os.environ``.

    Without ``override`` the variables that are already set are kept - the
    file only fills the gaps.  Returns the values that were applied.
    """

    applied: Dict[str, str] = {}
    for key, value in load_env_file(path).items():
        if override or key not in os.environ:
            os.environ[key] = value
            applied[key] = value
    return applied


def find_env_file(
    config_path: str | Path | None = None,
    explicit: str | Path | None = None,
) -> Optional[Path]:
    """Locate the .env file.

    The order is: the file that was named explicitly, then the one that the
    config file points at, then ``.env`` next to the config file, then
    ``.env`` in the current directory.
    """

    if explicit:
        candidate = Path(explicit)
        return candidate if candidate.is_file() else None

    if config_path:
        candidate = Path(config_path).resolve().parent / ".env"
        if candidate.is_file():
            return candidate

    candidate = Path.cwd() / ".env"
    return candidate if candidate.is_file() else None
