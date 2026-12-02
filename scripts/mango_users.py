#!/usr/bin/env python3
"""Look up the MANGO OFFICE user_id of an employee.

The recognition endpoint wants the MANGO ``user_id`` of the employee in the
``user_id`` field of the payload, and the detection table stores exactly that
id in its ``crmid`` column.  This tool reads the staff list of the VPBX and
shows which id belongs to which extension - and it checks the ``crmid``
column of the detection table against the ids that MANGO really knows.

Usage:

    # the whole staff list
    MANGO_API_KEY=... MANGO_API_SALT=... python3 scripts/mango_users.py

    # one employee
    MANGO_API_KEY=... MANGO_API_SALT=... python3 scripts/mango_users.py 307

    # check the crmid column of asterisk.detectionm
    MANGO_API_KEY=... MANGO_API_SALT=... \\
        python3 scripts/mango_users.py --check-crmid --config config.yaml

    # the raw answer of the API
    MANGO_API_KEY=... MANGO_API_SALT=... python3 scripts/mango_users.py --json

MANGO_API_KEY  = «Уникальный код вашей АТС»
MANGO_API_SALT = «Ключ для создания подписи» (it is never sent, it only signs)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mango_recorder.config import AppConfig, ConfigError, MangoConfig
from mango_recorder.detection import DetectionTable
from mango_recorder.env import apply_env_file, find_env_file
from mango_recorder.mango_api import MangoApiError, MangoClient
from mango_recorder.users import (
    check_crmids,
    fetch_users,
    format_crmid_report,
    format_crmid_sql,
    format_users_table,
    request_users,
)

LOG = logging.getLogger("mango_users")


def mango_config_from_env() -> MangoConfig:
    """A MANGO configuration from the environment only."""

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


def check_crmid(app_cfg: AppConfig, mango_cfg: MangoConfig) -> int:
    """Compare the detection table with the MANGO staff list."""

    table = DetectionTable(app_cfg, LOG)
    try:
        table.reload()
    except Exception as exc:
        print(f"cannot read {app_cfg.mysql.database}.{app_cfg.mysql.table}: {exc}",
              file=sys.stderr)
        return 1

    client = MangoClient(mango_cfg, LOG)
    try:
        users = fetch_users(client, log=LOG)
    except MangoApiError as exc:
        print(f"cannot read the MANGO staff list: {exc}", file=sys.stderr)
        return 1

    if not users:
        print("MANGO returned an empty staff list", file=sys.stderr)
        return 1

    checks = check_crmids(table.rows, users)
    print(format_crmid_report(checks))

    qualified = f"`{app_cfg.mysql.database}`.`{app_cfg.mysql.table}`"
    sql = format_crmid_sql(
        checks, qualified, app_cfg.detection.crmid_column, app_cfg.detection.channel_column
    )
    if sql:
        print()
        print(sql)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="mango_users.py",
        description="Look up the MANGO OFFICE user_id of an employee",
    )
    parser.add_argument(
        "extension",
        nargs="?",
        help="internal extension of one employee (without it: the whole staff list)",
    )
    parser.add_argument(
        "--config", help="config file; needed for --check-crmid (MySQL settings)"
    )
    parser.add_argument(
        "--env-file",
        metavar="PATH",
        help=".env file with the secrets (default: .env next to the config file)",
    )
    parser.add_argument(
        "--check-crmid",
        action="store_true",
        help="check the crmid column of the detection table against the MANGO ids",
    )
    parser.add_argument(
        "--json", action="store_true", help="print the raw answer of the API"
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    # The .env file is read before the secrets are taken from the environment.
    env_path = find_env_file(args.config, args.env_file)
    if env_path:
        apply_env_file(env_path)
        LOG.info("environment file: %s", env_path)
    elif args.env_file:
        LOG.warning("the environment file %s does not exist", args.env_file)

    app_cfg: AppConfig | None = None
    if args.config:
        try:
            app_cfg = AppConfig.from_yaml(args.config)
        except ConfigError as exc:
            print(f"configuration error: {exc}", file=sys.stderr)
            return 2
        mango_cfg = app_cfg.mango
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

    if args.check_crmid:
        if app_cfg is None:
            print(
                "--check-crmid needs --config (the MySQL settings of the "
                "detection table)",
                file=sys.stderr,
            )
            return 2
        return check_crmid(app_cfg, mango_cfg)

    client = MangoClient(mango_cfg, LOG)

    if args.json:
        try:
            body = request_users(client, args.extension)
        except MangoApiError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(body, indent=2, ensure_ascii=False))
        return 0

    try:
        users = fetch_users(client, extension=args.extension, log=LOG)
    except MangoApiError as exc:
        print(f"cannot read the MANGO staff list: {exc}", file=sys.stderr)
        return 1

    if not users:
        if args.extension:
            print(f"MANGO does not know the extension {args.extension!r}",
                  file=sys.stderr)
        else:
            print("MANGO returned an empty staff list", file=sys.stderr)
        return 1

    print(format_users_table(users))
    return 0


if __name__ == "__main__":
    sys.exit(main())
