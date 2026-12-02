#!/usr/bin/env python3
"""Find out which exact byte string a MANGO OFFICE signature was made of.

    MANGO_API_KEY=... MANGO_API_SALT=... python3 scripts/mango_check_sign.py \\
        '<the sign you got>' @body.json
    cat body.json | MANGO_API_KEY=... MANGO_API_SALT=... \\
        python3 scripts/mango_check_sign.py '<the sign you got>'

The signature is sha256(vpbx_api_key + json + vpbx_api_salt), so a mismatch
almost always means the body was formatted differently when it was signed
(extra spaces, a pretty printed JSON, a trailing newline...).
"""

from __future__ import annotations

import hashlib
import json
import os
import sys


def variants(body: str) -> list:
    """The usual ways the same JSON can be written down."""

    out = [("as given", body)]
    stripped = body.strip()
    if stripped != body:
        out.append(("stripped", stripped))

    try:
        parsed = json.loads(stripped)
    except (TypeError, ValueError):
        parsed = None
    if parsed is not None:
        out += [
            ("compact", json.dumps(parsed, ensure_ascii=True, separators=(",", ":"))),
            (
                "compact + spaces",
                json.dumps(parsed, ensure_ascii=True),
            ),
            (
                "compact + newline",
                json.dumps(parsed, ensure_ascii=True, separators=(",", ":")) + "\n",
            ),
            ("no spaces at all", "".join(json.dumps(parsed, ensure_ascii=True).split())),
        ]

    # keep the original order, drop the duplicates
    seen = set()
    unique = []
    for name, candidate in out:
        if candidate not in seen:
            seen.add(candidate)
            unique.append((name, candidate))
    return unique


def read_body(args: list) -> str:
    """The body: an argument, @file, or stdin.

    Reading it from a file or from stdin avoids the quoting problems of shells
    that eat double quotes when they pass arguments to a program.
    """

    if args:
        candidate = args[0]
        if candidate.startswith("@"):
            with open(candidate[1:], "r", encoding="utf-8") as handle:
                return handle.read()
        return candidate
    if not sys.stdin.isatty():
        return sys.stdin.read()
    print("give the body as an argument, as @file or on stdin", file=sys.stderr)
    raise SystemExit(2)


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2

    expected = sys.argv[1]
    api_key = os.environ.get("MANGO_API_KEY", "")
    api_salt = os.environ.get("MANGO_API_SALT", "")
    if not api_key or not api_salt:
        print("MANGO_API_KEY and MANGO_API_SALT must be set", file=sys.stderr)
        return 2

    body = read_body(sys.argv[2:])
    bodies = variants(body)

    print(f"api_key: {api_key}")
    print(f"sign:    {expected}\n")
    for name, body in bodies:
        digest = hashlib.sha256(
            (api_key + body + api_salt).encode("utf-8")
        ).hexdigest()
        mark = "  <== MATCH" if digest == expected else ""
        print(f"{name:<18} {digest}{mark}")
        if mark:
            print(f"\nthe signed body was: {body!r}")
            return 0

    print("\nnone of the variants matched - check api_key / api_salt")
    return 1


if __name__ == "__main__":
    sys.exit(main())
