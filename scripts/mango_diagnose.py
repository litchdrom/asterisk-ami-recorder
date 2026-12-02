#!/usr/bin/env python3
"""Diagnose a 401 "invalid credentials" from the MANGO OFFICE API.

The signature is  sign = sha256(vpbx_api_key + json + vpbx_api_salt),
so a rejected request means one of:

  1. the body that was signed is not the body that was sent (spaces,
     a pretty printed JSON, a trailing newline)
  2. the api key and the salt were swapped
  3. one of the two secrets is wrong / belongs to another account
  4. the request comes from an IP that is not allowed for the API connector

Usage:

    MANGO_API_KEY=... MANGO_API_SALT=... python3 scripts/mango_diagnose.py \\
        '<the sign you got>' @body.json

    cat body.json | MANGO_API_KEY=... MANGO_API_SALT=... \\
        python3 scripts/mango_diagnose.py '<the sign you got>'
"""

from __future__ import annotations

import hashlib
import json
import os
import sys


def read_body(args: list) -> str:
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


def body_variants(body: str) -> list:
    out = [("as given", body)]
    stripped = body.strip()
    if stripped != body:
        out.append(("stripped", stripped))
    try:
        parsed = json.loads(stripped)
    except (TypeError, ValueError):
        parsed = None
    if parsed is not None:
        compact = json.dumps(parsed, ensure_ascii=True, separators=(",", ":"))
        spaced = json.dumps(parsed, ensure_ascii=True)
        out += [
            ("compact", compact),
            ("compact + spaces", spaced),
            ("compact + newline", compact + "\n"),
            ("spaced + newline", spaced + "\n"),
            ("no spaces", "".join(spaced.split())),
        ]
    seen = set()
    unique = []
    for name, candidate in out:
        if candidate not in seen:
            seen.add(candidate)
            unique.append((name, candidate))
    return unique


def signatures(api_key: str, api_salt: str, body: str) -> dict:
    """Every plausible way the sign could have been made."""

    def sha(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def md5(text: str) -> str:
        return hashlib.md5(text.encode("utf-8")).hexdigest()

    return {
        "sha256(key+body+salt)  <- documented": sha(api_key + body + api_salt),
        "sha256(salt+body+key)": sha(api_salt + body + api_key),
        "sha256(key+salt+body)": sha(api_key + api_salt + body),
        "sha256(body+key+salt)": sha(body + api_key + api_salt),
        "sha256(key+body)": sha(api_key + body),
        "md5(key+body+salt)": md5(api_key + body + api_salt),
    }


def main() -> int:
    args = sys.argv[1:]
    if len(args) < 1:
        print(__doc__)
        return 2

    expected = args[0]
    api_key = os.environ.get("MANGO_API_KEY", "")
    api_salt = os.environ.get("MANGO_API_SALT", "")
    if not api_key or not api_salt:
        print("MANGO_API_KEY and MANGO_API_SALT must be set", file=sys.stderr)
        return 2

    body = read_body(args[1:])
    print(f"api_key: {api_key}")
    print(f"salt:    {api_salt}")
    print(f"sign:    {expected}\n")

    found = False
    for key_name, key, salt in (
        ("key / salt", api_key, api_salt),
        ("salt / key (swapped)", api_salt, api_key),
    ):
        for body_name, candidate in body_variants(body):
            for formula, digest in signatures(key, salt, candidate).items():
                if digest == expected:
                    found = True
                    print(f"MATCH  [{key_name}]  [{body_name}]  {formula}")
                    print(f"       the signed body was: {candidate!r}")

    if not found:
        print("no combination reproduced the sign.")
        print(
            "\n-> the body was different, or one of the two secrets is wrong.\n"
            "   In the personal account (ВАТС -> Интеграции -> API коннектор):\n"
            "   * «Уникальный код вашей АТС» -> MANGO_API_KEY\n"
            "   * «Ключ для создания подписи»  -> MANGO_API_SALT\n"
            "   They are different strings - do not mix them up."
        )
    return 0 if found else 1


if __name__ == "__main__":
    sys.exit(main())
