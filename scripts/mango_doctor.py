#!/usr/bin/env python3
"""Diagnose the MANGO OFFICE API - why does it answer HTTP 401?

The tool sends **exactly one** signed request and prints everything about
it: the status, the complete body, the negotiated TLS version and the IP
address this host uses to reach the API.  One request, because MANGO allows
only one invalid request per two minutes - the second one inside that
window is answered with HTTP 401 and every further request is rejected for
two minutes.

Usage:

    # the staff list endpoint (the cheapest request: it only checks the
    # credentials and the source IP)
    python3 scripts/mango_doctor.py --config config.yaml

    # wait out a block and then send exactly one request
    python3 scripts/mango_doctor.py --config config.yaml --wait 130

    # the upload endpoint with a real file
    python3 scripts/mango_doctor.py --config config.yaml --wav call.wav

    # without a config file: the environment is enough
    MANGO_API_KEY=... MANGO_API_SALT=... python3 scripts/mango_doctor.py

    # only the local checks, no request at all
    python3 scripts/mango_doctor.py --config config.yaml --no-request
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mango_recorder.config import (
    ConfigError,
    mango_config_from_env,
    mango_config_from_file,
)
from mango_recorder.diagnose import doctor
from mango_recorder.env import apply_env_file, find_env_file


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="mango_doctor.py",
        description="Diagnose the MANGO OFFICE API (one signed request)",
    )
    parser.add_argument(
        "--config",
        help="config file; without it the environment (MANGO_API_KEY / "
        "MANGO_API_SALT) is used",
    )
    parser.add_argument(
        "--env-file",
        metavar="PATH",
        help=".env file with the secrets (default: .env next to the config file)",
    )
    parser.add_argument(
        "--endpoint",
        choices=("users", "recognition"),
        default="users",
        help="which endpoint to test (default: the staff list)",
    )
    parser.add_argument(
        "--wav",
        metavar="FILE",
        help="the file for the upload endpoint (it switches to it)",
    )
    parser.add_argument(
        "--payload",
        metavar="JSON",
        help="the body of the request (the default is the staff list)",
    )
    parser.add_argument(
        "--wait",
        type=int,
        default=0,
        metavar="SECONDS",
        help="wait before the request, to get past the 401 block",
    )
    parser.add_argument(
        "--tls-max",
        default="",
        metavar="VERSION",
        help="cap the TLS version (1.2)",
    )
    parser.add_argument(
        "--timeout", type=int, default=20, help="timeout of the request in seconds"
    )
    parser.add_argument(
        "--no-request",
        action="store_true",
        help="only the local checks, no request",
    )
    args = parser.parse_args(argv)

    # The .env file is read before the secrets are taken from the environment.
    env_path = find_env_file(args.config, args.env_file)
    if env_path:
        apply_env_file(env_path)
    elif args.env_file:
        print(f"the environment file {args.env_file} does not exist", file=sys.stderr)

    if args.config:
        try:
            mango_cfg = mango_config_from_file(args.config, args.env_file)
        except ConfigError as exc:
            print(f"configuration error: {exc}", file=sys.stderr)
            return 2
    else:
        mango_cfg = mango_config_from_env()

    if not mango_cfg.api_key:
        print(
            "MANGO_API_KEY is required (Уникальный код вашей АТС)", file=sys.stderr
        )
        return 2
    if not mango_cfg.api_salt and not mango_cfg.sign:
        print(
            "MANGO_API_SALT is required (Ключ для создания подписи)", file=sys.stderr
        )
        return 2

    payload = None
    if args.payload:
        try:
            payload = json.loads(args.payload)
        except ValueError as exc:
            print(f"--payload is not valid JSON: {exc}", file=sys.stderr)
            return 2

    endpoint = "recognition" if args.wav else args.endpoint
    if endpoint == "recognition" and not args.wav:
        print(
            "the upload endpoint needs a file: --wav call.wav", file=sys.stderr
        )
        return 2

    lines, status = doctor(
        mango_cfg,
        endpoint=endpoint,
        payload=payload,
        wav_path=args.wav,
        timeout=args.timeout,
        tls_max=args.tls_max,
        wait=args.wait,
        send=not args.no_request,
    )
    print("\n".join(lines))
    return status


if __name__ == "__main__":
    sys.exit(main())
