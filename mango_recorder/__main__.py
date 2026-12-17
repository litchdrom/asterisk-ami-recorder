"""Command line entry point.

    python -m mango_recorder --config config.yaml          # run the service
    python -m mango_recorder --config config.yaml --check  # validate everything
    python -m mango_recorder --config config.yaml --dump-table
    python -m mango_recorder --config config.yaml --migrate-calls
    python -m mango_recorder --config config.yaml --users   # the MANGO staff list
    python -m mango_recorder --config config.yaml --user 307
    python -m mango_recorder --config config.yaml --check-crmid
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import List, Optional

from panoramisk import Manager

from .config import AppConfig, ConfigError, MangoConfig, mango_config_from_file
from .detection import DetectionTable
from .diagnose import doctor
from .mango_api import MangoApiError, MangoClient
from .service import RecorderService, mixmonitor_problem
from .users import (
    check_crmids,
    fetch_users,
    format_crmid_report,
    format_crmid_sql,
    format_users_table,
)


def setup_logging(cfg: AppConfig) -> logging.Logger:
    # The standard output of a service is a pipe (the journal of systemd,
    # the output of nohup): without this the lines stay in the buffer of
    # Python and appear much later - or never.
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, OSError, ValueError):
        pass

    handlers: List[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if cfg.log_file:
        path = Path(cfg.log_file)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handlers.append(logging.FileHandler(path, encoding="utf-8"))
        except OSError as exc:
            print(f"cannot open the log file {path}: {exc}", file=sys.stderr)

    level = getattr(logging, cfg.log_level.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )
    log = logging.getLogger("mango_recorder")
    # Where the lines go: the log of a service that shows nothing is
    # useless.
    log.info("log level: %s", logging.getLevelName(level))
    log.info(
        "log file: %s", cfg.log_file or "- (the standard output only)"
    )
    return log


def _check_database(cfg: AppConfig, log: logging.Logger) -> int:
    table = DetectionTable(cfg, log)
    try:
        count = table.reload()
    except Exception as exc:
        log.error("cannot read %s.%s: %s", cfg.mysql.database, cfg.mysql.table, exc)
        return 1

    log.info("detection table rows: %d", count)
    for row in table.rows:
        log.info(
            "  channel=%-40s crmid=%s direction=%s member_id=%s",
            row.channel,
            row.crmid,
            row.direction or "-",
            row.member_id if row.member_id is not None else "-",
        )
    return 0


def _check_recording_dirs(cfg: AppConfig, log: logging.Logger) -> int:
    """Where the recordings are written and where they are looked for."""

    import os

    from .service import asterisk_monitored_dir

    directories = [cfg.recording.directory, *(cfg.recording.extra_directories or ())]
    if cfg.recording.asterisk_conf:
        monitored = asterisk_monitored_dir(cfg.recording.asterisk_conf)
        if monitored:
            log.info("asterisk monitored directory: %s", monitored)
            directories.append(monitored)
        else:
            log.warning(
                "the monitored directory of Asterisk is unknown: %s could not be read",
                cfg.recording.asterisk_conf,
            )

    log.info("recording directory: %s", cfg.recording.directory)
    if cfg.recording.use_absolute_paths:
        log.info(
            "Asterisk writes the recordings into %s (the full path is given to "
            "the MixMonitor action)",
            cfg.recording.directory,
        )

    status = 0
    seen = []
    for path in directories:
        if not path or path in seen:
            continue
        seen.append(path)
        directory = Path(path)
        if not directory.is_dir():
            log.error("the directory %s does not exist", directory)
            status = 1
        elif not os.access(directory, os.W_OK):
            log.error("the directory %s cannot be written by this user", directory)
            status = 1
        else:
            log.info("the directory %s is ready", directory)
    return status


def _check_calls_table(cfg: AppConfig, log: logging.Logger, config: str = "") -> int:
    """The calls table: its columns, its last rows and a write test.

    The write test is the important part: it proves that the MySQL user may
    write into the table - without that, no call ever shows up there.
    """

    from .calls import CallStore

    store = CallStore(cfg, log)
    log.info("calls table: %s", store.table_name)
    if not store.check():
        log.error(
            "the calls table %s is not usable - the calls are NOT stored",
            store.table_name,
        )
        return 1

    missing = store.missing_columns()
    if missing:
        log.warning(
            "the calls table %s does not have the column(s) %s - they are not "
            "written; add them with: python -m mango_recorder --config %s "
            "--migrate-calls",
            store.table_name,
            ", ".join(missing),
            config or "config.yaml",
        )

    rows = store.last_rows(5)
    if rows:
        log.info("the last rows of %s:", store.table_name)
        for row in rows:
            log.info(
                "  #%s %s crmid=%s %s %s %s",
                row.get("id"),
                row.get("channel"),
                row.get("crmid"),
                row.get("direction"),
                row.get("started_at"),
                row.get("status"),
            )
    else:
        log.info("%s is empty", store.table_name)

    ok, message = store.self_test()
    if ok:
        log.info("the calls table can be written: %s", message)
    else:
        log.error("the calls table cannot be written: %s", message)
        return 1
    return 0


def _migrate_calls_table(cfg: AppConfig, log: logging.Logger) -> int:
    """Add the columns that the calls table does not have yet."""

    from .calls import CallStore

    store = CallStore(cfg, log)
    if not store.check():
        log.error("the calls table %s is not usable", store.table_name)
        return 1
    added, failed = store.migrate()
    if added:
        log.info(
            "the column(s) %s were added to %s",
            ", ".join(added),
            store.table_name,
        )
    else:
        log.info("%s has every column the recorder needs", store.table_name)
    for message in failed:
        log.error("%s", message)
    return 1 if failed else 0


async def _check_ami(cfg: AppConfig, log: logging.Logger) -> int:
    loop = asyncio.get_running_loop()
    manager = Manager(
        host=cfg.ami.host,
        port=cfg.ami.port,
        username=cfg.ami.username,
        secret=cfg.ami.secret,
        ssl=cfg.ami.ssl,
        events=cfg.ami.events,
        loop=loop,
    )
    connected = asyncio.Event()
    manager.on_connect = lambda mgr: connected.set()
    manager.connect(run_forever=False)

    try:
        await asyncio.wait_for(connected.wait(), timeout=15)
    except asyncio.TimeoutError:
        log.error(
            "cannot connect to AMI %s:%s (check ami.conf / manager.conf)",
            cfg.ami.host,
            cfg.ami.port,
        )
        manager.close()
        return 1

    try:
        response = await asyncio.wait_for(
            manager.send_action({"Action": "ListCommands"}), timeout=15
        )
        problem = mixmonitor_problem(response)
        if not problem:
            log.info("AMI MixMonitor action is available")
        else:
            log.error("%s", problem)
            return 1
    except Exception as exc:
        log.error("ListCommands failed: %s", exc)
        return 1
    finally:
        manager.close()
    return 0


def _print_users(cfg: AppConfig, log: logging.Logger, extension: Optional[str]) -> int:
    """The MANGO staff list, with the user_id of every employee."""

    client = MangoClient(cfg.mango, log)
    try:
        users = fetch_users(client, extension=extension, log=log)
    except MangoApiError as exc:
        log.error("cannot read the MANGO staff list: %s", exc)
        return 1

    if not users:
        if extension:
            log.error("MANGO does not know the extension %r", extension)
        else:
            log.error("MANGO returned an empty staff list")
        return 1

    print(format_users_table(users))
    return 0


def _check_crmid(cfg: AppConfig, log: logging.Logger) -> int:
    """Check the crmid column of the detection table against the MANGO ids."""

    table = DetectionTable(cfg, log)
    try:
        table.reload()
    except Exception as exc:
        log.error(
            "cannot read %s.%s: %s", cfg.mysql.database, cfg.mysql.table, exc
        )
        return 1

    client = MangoClient(cfg.mango, log)
    try:
        users = fetch_users(client, log=log)
    except MangoApiError as exc:
        log.error("cannot read the MANGO staff list: %s", exc)
        return 1

    if not users:
        log.error("MANGO returned an empty staff list")
        return 1

    checks = check_crmids(table.rows, users)
    print(format_crmid_report(checks))

    qualified = f"`{cfg.mysql.database}`.`{cfg.mysql.table}`"
    sql = format_crmid_sql(
        checks, qualified, cfg.detection.crmid_column, cfg.detection.channel_column
    )
    if sql:
        print()
        print(sql)
    return 0


def _doctor(cfg: MangoConfig, args) -> int:
    """One signed request to the MANGO API, with the whole answer."""

    if not cfg.api_key or (not cfg.api_salt and not cfg.sign):
        print(
            "mango.api_key and mango.api_salt are required "
            "(MANGO_API_KEY / MANGO_API_SALT in the environment or the .env file)",
            file=sys.stderr,
        )
        return 2

    payload = None
    if args.payload:
        try:
            payload = json.loads(args.payload)
        except ValueError as exc:
            print(f"--payload is not valid JSON: {exc}", file=sys.stderr)
            return 2

    endpoint = "recognition" if args.wav else "users"
    return doctor(
        cfg,
        endpoint=endpoint,
        payload=payload,
        wav_path=args.wav,
        timeout=args.timeout,
        tls_max=args.tls_max,
        wait=args.wait,
        send=not args.no_request,
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="mango-recorder",
        description="Record selected Asterisk calls and send them to MANGO OFFICE",
    )
    parser.add_argument("-c", "--config", default="config.yaml", help="config file")
    parser.add_argument(
        "--env-file",
        metavar="PATH",
        help=".env file with the secrets (default: .env next to the config file)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="check the config, the detection table and the AMI connection, then exit",
    )
    parser.add_argument(
        "--dump-table", action="store_true", help="print the detection table and exit"
    )
    parser.add_argument(
        "--migrate-calls",
        action="store_true",
        help="add the columns that the calls table does not have yet, then exit",
    )
    parser.add_argument(
        "--users",
        action="store_true",
        help="print the MANGO staff list with the user_id of every employee",
    )
    parser.add_argument(
        "--user",
        metavar="EXTENSION",
        help="print one MANGO employee (its internal extension)",
    )
    parser.add_argument(
        "--check-crmid",
        action="store_true",
        help="check the crmid column of the detection table against the MANGO ids",
    )
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="diagnose the MANGO API: one signed request, the whole answer",
    )
    parser.add_argument(
        "--wav",
        metavar="FILE",
        help="with --doctor: test the upload endpoint with this WAV",
    )
    parser.add_argument(
        "--payload",
        metavar="JSON",
        help="with --doctor: the body of the request (the default is the staff list)",
    )
    parser.add_argument(
        "--wait",
        type=int,
        default=0,
        metavar="SECONDS",
        help="with --doctor: wait before the request (to get past the 401 block)",
    )
    parser.add_argument(
        "--tls-max",
        default="",
        metavar="VERSION",
        help="with --doctor: cap the TLS version (1.2)",
    )
    parser.add_argument(
        "--timeout", type=int, default=20, help="with --doctor: timeout in seconds"
    )
    parser.add_argument(
        "--no-request",
        action="store_true",
        help="with --doctor: only the local checks, no request",
    )
    args = parser.parse_args(argv)

    if args.doctor:
        # The diagnosis only needs the MANGO settings: the other sections
        # may wait for variables that are not set.
        try:
            mango_cfg = mango_config_from_file(args.config, args.env_file)
        except ConfigError as exc:
            print(f"configuration error: {exc}", file=sys.stderr)
            return 2
        return _doctor(mango_cfg, args)

    try:
        cfg = AppConfig.from_yaml(args.config, args.env_file)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2

    log = setup_logging(cfg)

    # An option that is written twice in the config file: the last value is
    # used, the first line is dead.
    for message in getattr(cfg, "warnings", []):
        log.warning("%s", message)

    if args.env_file and not cfg.env_file:
        log.warning("the environment file %s does not exist", args.env_file)
    elif cfg.env_file:
        log.info("environment file: %s", cfg.env_file)

    if args.users or args.user:
        return _print_users(cfg, log, args.user)

    if args.doctor:
        return _doctor(cfg, args)

    if args.check_crmid:
        return _check_crmid(cfg, log)

    if args.migrate_calls:
        return _migrate_calls_table(cfg, log)

    if args.check or args.dump_table:
        status = _check_database(cfg, log)
        if status != 0:
            return status
        if args.dump_table and not args.check:
            return 0
        dirs = _check_recording_dirs(cfg, log)
        calls = _check_calls_table(cfg, log, args.config)
        ami = _run_ami_check(cfg, log)
        return ami or calls or dirs

    service = RecorderService(cfg, log)
    try:
        asyncio.run(service.run())
    except KeyboardInterrupt:
        log.info("stopped by the user")
    return 0


def _run_ami_check(cfg: AppConfig, log: logging.Logger) -> int:
    return asyncio.run(_check_ami(cfg, log))


if __name__ == "__main__":
    sys.exit(main())
