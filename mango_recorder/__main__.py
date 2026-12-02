"""Command line entry point.

    python -m mango_recorder --config config.yaml          # run the service
    python -m mango_recorder --config config.yaml --check  # validate everything
    python -m mango_recorder --config config.yaml --dump-table
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import List

from panoramisk import Manager

from .config import AppConfig, ConfigError
from .detection import DetectionTable
from .service import RecorderService


def setup_logging(cfg: AppConfig) -> logging.Logger:
    handlers: List[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if cfg.log_file:
        path = Path(cfg.log_file)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handlers.append(logging.FileHandler(path, encoding="utf-8"))
        except OSError as exc:
            print(f"cannot open the log file {path}: {exc}", file=sys.stderr)

    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )
    return logging.getLogger("mango_recorder")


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
        commands = response.get("CommandList") or []
        if isinstance(commands, str):
            commands = [commands]
        names = {str(command).strip().lower() for command in commands}
        if "mixmonitor" in names:
            log.info("AMI MixMonitor action is available")
        else:
            log.error(
                "this Asterisk does not expose the MixMonitor AMI action "
                "(Asterisk 11.0.0 or newer is required)"
            )
            return 1
    except Exception as exc:
        log.error("ListCommands failed: %s", exc)
        return 1
    finally:
        manager.close()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="mango-recorder",
        description="Record selected Asterisk calls and send them to MANGO OFFICE",
    )
    parser.add_argument("-c", "--config", default="config.yaml", help="config file")
    parser.add_argument(
        "--check",
        action="store_true",
        help="check the config, the detection table and the AMI connection, then exit",
    )
    parser.add_argument(
        "--dump-table", action="store_true", help="print the detection table and exit"
    )
    args = parser.parse_args(argv)

    try:
        cfg = AppConfig.from_yaml(args.config)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2

    log = setup_logging(cfg)

    if args.check or args.dump_table:
        status = _check_database(cfg, log)
        if status != 0:
            return status
        if args.dump_table and not args.check:
            return 0
        return _run_ami_check(cfg, log)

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
