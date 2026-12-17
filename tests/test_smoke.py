"""Smoke tests for the MANGO OFFICE recorder.

Run with:  python -m pytest tests/test_smoke.py
or simply: python tests/test_smoke.py
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import struct
import sys
import tempfile
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from panoramisk.message import Message

from mango_recorder import audio
from mango_recorder.config import AppConfig
from mango_recorder.detection import DetectionRow, DetectionTable
from mango_recorder.mango_api import CallMeta, UploadResult
from mango_recorder.service import RecorderService

LOG = logging.getLogger("test")


def _header(message, key: str, default: str = "") -> str:
    value = message.get(key, default)
    if value is None:
        return default
    return str(value)


def _config(directory: Path) -> AppConfig:
    cfg = AppConfig()
    cfg.mysql.user = "test"
    cfg.mysql.password = "test"
    cfg.mango.api_key = "key"
    cfg.mango.api_salt = "salt"
    cfg.recording.directory = str(directory)
    cfg.audit_log = str(directory / "audit.jsonl")
    cfg.recording.wait_for_file_seconds = 5
    cfg.recording.min_duration_seconds = 0.0  # the fixtures are very short
    cfg.calls.enabled = False  # the tests do not touch MySQL
    return cfg


class FakeManager:
    """Stand-in for panoramisk.Manager."""

    def __init__(self) -> None:
        self.actions = []
        # The queries of the PBX are not recorder actions: they are kept
        # apart, so that they do not disturb the order of the actions of
        # the recorder.
        self.queries = []

    def register_event(self, *args, **kwargs):
        return None

    def connect(self, *args, **kwargs):
        return None

    def close(self):
        return None

    async def send_action(self, action, as_list=None):
        if action.get("Action") == "CoreShowChannels":
            # the query of the PBX is not a recorder action
            self.queries.append(dict(action))
            messages = [
                Message(
                    {
                        "Event": "CoreShowChannel",
                        "Channel": "SIP/00687-0000809f",
                        "Context": "karex_170",
                        "Exten": "387",
                        "Uniqueid": "1797511007.61938",
                        "Linkedid": "1797511007.61937",
                        "BridgeId": "bridge-1",
                        "CallerIDNum": "84992363467",
                        "ConnectedLineNum": "74955892709",
                        "Application": "Dial",
                        "ApplicationData": "SIP/sev_porno/84992363467",
                    }
                ),
                Message(
                    {
                        "Event": "CoreShowChannel",
                        "Channel": "SIP/sev_porno-00008048",
                        "Context": "sev_porno_in",
                        "Exten": "1",
                        # the trunk is the oldest channel of the call: its
                        # uniqueid is the linkedid
                        "Uniqueid": "1797511007.61937",
                        "Linkedid": "1797511007.61937",
                        "BridgeId": "bridge-1",
                        "CallerIDNum": "84992363467",
                    }
                ),
                Message({"Event": "CoreShowChannelsComplete"}),
            ]
            return messages if as_list else messages[0]
        self.actions.append(dict(action))
        if action.get("Action") == "MixMonitor":
            # Asterisk answers with the id of the recorder when the "i"
            # option is used
            return Message(
                {
                    "Response": "Success",
                    "Message": "Started monitoring",
                    "MixMonitorID": "0x55f1a2b3c4d5",
                }
            )
        return Message({"Response": "Success", "Message": "Started"})


def test_the_pbx_snapshot_groups_the_channels_of_a_call() -> None:
    """The linkedid groups the channels of a call, the bridge the peers.

    The recorder asks Asterisk for the channels of the PBX (the
    "CoreShowChannels" action): the answer says for every channel its
    exten, its context, its bridge and its linkedid.  The linkedid is the
    main id of a call - it groups the channels into the calls.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()

            messages = await service._send_action(
                {"Action": "CoreShowChannels", "ActionID": "1"}, as_list=True
            )
            service._read_snapshot(messages)

            # the channels of the PBX are known
            assert "SIP/00687-0000809f" in service.channels, service.channels
            # the exten of the channel is the extension of the employee
            assert service.channels["SIP/00687-0000809f"]["exten"] == "387"
            # the linkedid groups the channels into the call
            channels = service._call_channels("1797511007.61937")
            assert len(channels) == 2, channels
            # the bridge says who talks to whom
            assert (
                service._bridge_partner("SIP/00687-0000809f")
                == "SIP/sev_porno-00008048"
            )
            # the action went to Asterisk
            assert service.manager.queries[-1]["Action"] == "CoreShowChannels"

            # the linkedid is the uniqueid of the oldest channel: that is
            # the leg the call came from
            assert (
                service._origin_channel(
                    "1797511007.61937", ["SIP/00687-0000809f"]
                )
                == "SIP/sev_porno-00008048"
            ), "the trunk is the oldest channel of the call"

    asyncio.run(scenario())
    print("ok  the pbx snapshot groups the channels of a call")


def test_the_pbx_is_asked_on_demand_and_never_polled() -> None:
    """The channels of the PBX are asked for when they are needed.

    The recorder asks Asterisk for the channels of the PBX when a
    monitored channel enters a bridge - that is the moment it needs to
    know who the other end of the call is.  The PBX is not polled.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [
                DetectionRow(channel="SIP/00687-0000809f", crmid=406797983)
            ]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            await event(
                Event="Newchannel",
                Channel="SIP/00687-0000809f",
                CallerIDNum="84992363467",
                ConnectedLineNum="74955892709",
                Context="karex_170",
                Exten="387",
                Uniqueid="1797511007.61938",
                Linkedid="1797511007.61937",
            )
            await event(
                Event="BridgeCreate",
                BridgeUniqueid="bridge-1",
                BridgeType="basic",
            )
            await event(
                Event="BridgeEnter",
                BridgeUniqueid="bridge-1",
                Channel="SIP/00687-0000809f",
            )
            session = service.sessions["SIP/00687-0000809f"]
            await asyncio.sleep(0)
            await service._wait_for_the_picture(session)

            # Asterisk was asked for the channels of the PBX
            assert len(service.manager.queries) == 1, service.manager.queries

            # the answer groups the channels of the call by their linkedid
            picture = service.picture.get("1797511007.61937") or {}
            assert set(picture) == {
                "SIP/00687-0000809f",
                "SIP/sev_porno-00008048",
            }, picture
            # the trunk is the oldest channel of the call: the leg it came
            # from
            assert (
                service._origin_channel(
                    "1797511007.61937", ["SIP/00687-0000809f"]
                )
                == "SIP/sev_porno-00008048"
            )

            # the same bridge is not asked for twice
            await event(
                Event="BridgeEnter",
                BridgeUniqueid="bridge-1",
                Channel="SIP/00687-0000809f",
            )
            await asyncio.sleep(0)
            await service._wait_for_the_picture(session)
            assert len(service.manager.queries) == 1, service.manager.queries

            # the PBX is not polled
            assert not hasattr(service, "_snapshot_loop")

    asyncio.run(scenario())
    print("ok  the pbx is asked on demand and never polled")


def test_the_numbers_of_a_call_are_not_taken_from_another_call() -> None:
    """The dial edges of another call must not decide the numbers.

    The recorder sees the dial edges of the whole PBX.  An inbound call
    that follows an outbound one took the number the outbound call
    dialled as its own "to" number - the customer called himself.
    """

    from mango_recorder.service import CallSession

    cfg = _config(Path("."))
    service = RecorderService(cfg, LOG)
    service.table.rows = [
        DetectionRow(channel="SIP/1010", crmid=406843260, extension="387")
    ]
    row = service.table.rows[0]
    now = datetime.now(timezone.utc)

    # the employee calls out, the customer calls in
    out = CallSession(
        channel="SIP/1010-000000b0",
        row=row,
        created_at=now,
        linkedid="1797532434.367",
        caller_id="78126007007",
        from_number="8126007007",
        to_number="89110840162",
    )
    incoming = CallSession(
        channel="SIP/1010-000000b3",
        row=row,
        created_at=now,
        linkedid="1797532581.370",
        caller_id="78126007007",
        from_number="89110840162",
        to_number="78126007007",
    )
    service.sessions[out.channel] = out
    service.sessions[incoming.channel] = incoming

    # the channels of the two calls
    service.call_legs["1797532434.367"] = ["SIP/1010-000000b0", "SIP/sev_porno-a"]
    service.call_legs["1797532581.370"] = ["SIP/1010-000000b3", "SIP/sev_porno-b"]
    service.channel_info["SIP/sev_porno-a"] = {"linkedid": "1797532434.367"}
    service.channel_info["SIP/sev_porno-b"] = {"linkedid": "1797532581.370"}

    # the dial edges of the whole PBX
    service.dial_edges = [
        (
            "SIP/1010-000000b0",
            "SIP/sev_porno-a",
            "8126007007",
            "89110840162",
            "sev_porno/89110840162",
        ),
        (
            "SIP/sev_porno-b",
            "SIP/1010-000000b3",
            "89110840162",
            "78126007007",
            "",
        ),
    ]

    # the outbound call: the number that was dialled
    assert service._resolve_numbers(out) == ("8126007007", "89110840162")

    # the inbound call: the number that was dialled is our own extension,
    # not the number the former call dialled
    assert service._resolve_numbers(incoming) == ("89110840162", "78126007007")

    # the call to one of our own lines was placed by our own line
    assert service._placed_by_us(out, "89110840162") is True
    assert service._placed_by_us(incoming, "89110840162") is False

    print("ok  the numbers of a call are not taken from another call")


def test_raw_to_wav() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / "call.raw"
        frames = b"".join(struct.pack("<hh", i * 100, -i * 100) for i in range(100))
        raw.write_bytes(frames)
        wav = Path(tmp) / "call.wav"

        info = audio.raw_to_wav(raw, wav, sample_rate=8000, channels=2, sample_width=2)
        assert info.channels == 2 and info.sample_width == 2
        assert info.sample_rate == 8000 and info.frames == 100
        with wave.open(str(wav), "rb") as handle:
            assert handle.readframes(100) == frames
    print("ok  raw_to_wav")


def test_merge_stereo() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        rx = Path(tmp) / "rx.wav"
        tx = Path(tmp) / "tx.wav"

        def write_mono(path: Path, values) -> None:
            with wave.open(str(path), "wb") as handle:
                handle.setnchannels(1)
                handle.setsampwidth(2)
                handle.setframerate(8000)
                handle.writeframes(b"".join(struct.pack("<h", v) for v in values))

        write_mono(rx, [1, 2, 3, 4, 5])
        write_mono(tx, [10, 20, 30, 40, 50])

        out = Path(tmp) / "stereo.wav"
        info = audio.merge_stereo(rx, tx, out, rx_first=True)
        assert info.channels == 2 and info.frames == 5
        with wave.open(str(out), "rb") as handle:
            values = struct.unpack("<10h", handle.readframes(5))
        assert values == (1, 10, 2, 20, 3, 30, 4, 40, 5, 50), values

        swapped = Path(tmp) / "swapped.wav"
        audio.merge_stereo(rx, tx, swapped, rx_first=False)
        with wave.open(str(swapped), "rb") as handle:
            values = struct.unpack("<10h", handle.readframes(5))
        assert values == (10, 1, 20, 2, 30, 3, 40, 4, 50, 5), values
    print("ok  merge_stereo")


def test_channel_matching() -> None:
    cfg = _config(Path("."))
    table = DetectionTable(cfg, LOG)
    table.rows = [
        DetectionRow(channel="PJSIP/7001", crmid=11),
        DetectionRow(channel="Local/8001@detection", crmid=22),
        DetectionRow(channel="PJSIP/trunk-*", crmid=33),
    ]

    assert table.match("PJSIP/7001-00000001").crmid == 11
    assert table.match("PJSIP/7001-00000002").crmid == 11
    assert table.match("Local/8001@detection-00000001").crmid == 22
    assert table.match("PJSIP/trunk-00000009").crmid == 33
    assert table.match("PJSIP/9999-00000001") is None
    print("ok  channel matching")


def test_payload() -> None:
    from datetime import datetime, timezone

    meta = CallMeta(
        crmid=4242,
        direction="OUT",
        from_number="7001",
        to_number="375291234567",
        created=datetime(2026, 12, 1, 21, 39, 58, tzinfo=timezone.utc),
        member_channel=-1,
        diarization=False,
    )
    payload = meta.to_payload("user_id")
    assert payload["user_id"] == 4242
    assert payload["direction"] == "OUT"
    assert payload["created"] == "2026-12-01 21:39:58"
    assert payload["member_channel"] == -1
    assert payload["diarization"] is False
    assert "from" in payload and "to" in payload
    print("ok  mango payload")


def test_service_flow() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="PJSIP/7001", crmid=11)]

            uploads = []

            def fake_upload(path, meta=None, payload=None, json_body=None):
                wav = Path(path)
                # the file must still exist while it is uploaded
                assert wav.exists(), "the WAV must exist at upload time"
                assert wav.suffix == ".wav"
                assert len(wav.name) <= 64 and wav.name.isascii()
                with wave.open(str(wav), "rb") as handle:
                    assert handle.getnchannels() == 2
                    values = struct.unpack("<16h", handle.readframes(8))
                assert values == (1, 10, 2, 20, 3, 30, 4, 40, 5, 50, 6, 60, 7, 70, 8, 80)
                uploads.append((wav, json_body))
                return UploadResult(ok=True, result_code=1000, request_id=4242)

            service.mango.upload = fake_upload  # type: ignore[assignment]

            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Newchannel",
                        "Channel": "PJSIP/7001-00000001",
                        "CallerIDNum": "7001",
                        "ConnectedLineNum": "375291234567",
                        "Uniqueid": "1699999999.7",
                    }
                ),
            )
            assert "PJSIP/7001-00000001" in service.sessions

            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Newstate",
                        "Channel": "PJSIP/7001-00000001",
                        "ChannelState": "4",
                        "ChannelStateDesc": "Up",
                    }
                ),
            )
            await asyncio.sleep(0)

            actions = service.manager.actions
            assert len(actions) == 1, actions
            action = actions[0]
            assert action["Action"] == "MixMonitor"
            assert action["Channel"] == "PJSIP/7001-00000001"
            assert "r(" in action["Options"] and "t(" in action["Options"]
            # the full path is given to Asterisk: the files land exactly in
            # the directory of the recorder
            assert "r(" + str(directory) in action["Options"], action
            assert "mango_11_" in action["Options"], action

            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Dial",
                        "Source": "PJSIP/7001-00000001",
                        "Destination": "PJSIP/trunk-00000003",
                        "CallerIDNum": "7001",
                        "ConnectedLineNum": "375291234567",
                        "SubEvent": "Begin",
                    }
                ),
            )
            session = service.sessions["PJSIP/7001-00000001"]
            assert session.dial_direction == "OUT"
            assert session.from_number == "7001"
            assert session.to_number == "375291234567"

            # Asterisk writes the two mono files
            base = "mango_11_1699999999.7"

            def write_mono(path: Path, values) -> None:
                with wave.open(str(path), "wb") as handle:
                    handle.setnchannels(1)
                    handle.setsampwidth(2)
                    handle.setframerate(8000)
                    handle.writeframes(
                        b"".join(struct.pack("<h", v) for v in values)
                    )

            write_mono(directory / f"{base}-rx.wav", [1, 2, 3, 4, 5, 6, 7, 8])
            write_mono(directory / f"{base}-tx.wav", [10, 20, 30, 40, 50, 60, 70, 80])

            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Hangup",
                        "Channel": "PJSIP/7001-00000001",
                        "Cause": "0",
                        "Uniqueid": "1699999999.7",
                    }
                ),
            )
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

            assert len(uploads) == 1, uploads
            wav_path, json_body = uploads[0]
            payload = json.loads(json_body)
            assert payload["user_id"] == 11
            assert payload["direction"] == "OUT"
            assert payload["from"] == "7001"
            assert payload["to"] == "375291234567"
            assert payload["member_channel"] == -1  # employee_side = tx -> second track
            assert payload["diarization"] is False

            # debug mode off -> the files are gone
            assert not wav_path.exists()
            assert not (directory / f"{base}-rx.wav").exists()
            assert not (directory / f"{base}-tx.wav").exists()

            audit = (directory / "audit.jsonl").read_text(encoding="utf-8").strip()
            assert '"direction": "OUT"' in audit
            assert '"request_id": 4242' in audit
            assert '"member_channel": -1' in audit

    asyncio.run(scenario())
    print("ok  service flow")


def test_panoramisk_dispatch_contract() -> None:
    """The real Panoramisk Manager must accept our callback signature."""

    async def scenario() -> None:
        from panoramisk import Manager

        # the Manager must know the loop, exactly like RecorderService does
        manager = Manager(loop=asyncio.get_running_loop())
        seen = []

        async def callback(mgr, message):
            seen.append(_header(message, "Event"))

        manager.register_event("*", callback)
        manager.dispatch(Message({"Event": "Newchannel", "Channel": "PJSIP/1-00000001"}))
        await asyncio.sleep(0)
        assert seen == ["Newchannel"], seen

    asyncio.run(scenario())
    print("ok  panoramisk dispatch")


def test_service_flow_interleave() -> None:
    """recording.mode = interleave: MixMonitor 'D' -> .raw -> stereo WAV."""

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            cfg.recording.mode = "interleave"
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="PJSIP/7001", crmid=11)]

            uploads = []

            def fake_upload(path, meta=None, payload=None, json_body=None):
                wav = Path(path)
                assert wav.exists()
                with wave.open(str(wav), "rb") as handle:
                    assert handle.getnchannels() == 2
                    assert handle.getframerate() == 8000
                    values = struct.unpack("<8h", handle.readframes(4))
                assert values == (1, 10, 2, 20, 3, 30, 4, 40), values
                uploads.append((wav, json_body))
                return UploadResult(ok=True, result_code=1000, request_id=7)

            service.mango.upload = fake_upload  # type: ignore[assignment]

            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Newchannel",
                        "Channel": "PJSIP/7001-00000001",
                        "CallerIDNum": "7001",
                        "ConnectedLineNum": "375291234567",
                        "Uniqueid": "1699999999.7",
                    }
                ),
            )
            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Newstate",
                        "Channel": "PJSIP/7001-00000001",
                        "ChannelState": "4",
                    }
                ),
            )
            await asyncio.sleep(0)

            action = service.manager.actions[0]
            assert action["Action"] == "MixMonitor"
            assert action["File"].endswith(".raw"), action
            # the "i" option: Asterisk answers with the id of the recorder.
            # No comma: Asterisk would cut the options off there.
            assert action["Options"] == "Di(MANGO_MIXMONITOR_ID)", action

            raw_name = action["File"]
            (directory / raw_name).write_bytes(
                b"".join(
                    struct.pack("<hh", rx, tx)
                    for rx, tx in ((1, 10), (2, 20), (3, 30), (4, 40))
                )
            )

            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Dial",
                        "Source": "PJSIP/7001-00000001",
                        "Destination": "PJSIP/trunk-00000003",
                        "CallerIDNum": "7001",
                        "ConnectedLineNum": "375291234567",
                        "SubEvent": "Begin",
                    }
                ),
            )
            await service.on_event(
                service.manager,
                Message({"Event": "Hangup", "Channel": "PJSIP/7001-00000001", "Cause": "0"}),
            )
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

            assert len(uploads) == 1, uploads
            assert json.loads(uploads[0][1])["direction"] == "OUT"
            assert not uploads[0][0].exists()
            assert not (directory / raw_name).exists()

    asyncio.run(scenario())
    print("ok  service flow (interleave)")


def test_direction_origin_rule() -> None:
    """An inbound call through a Local channel must resolve to IN."""

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="Local/8001@detection", crmid=22)]

            # the trunk that received the call from the network
            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Newchannel",
                        "Channel": "SIP/trunk-00000009",
                        "CallerIDNum": "375298765432",
                        "Uniqueid": "1699999999.1",
                    }
                ),
            )
            # the Local channel of the detection
            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Newchannel",
                        "Channel": "Local/8001@detection-00000001",
                        "CallerIDNum": "375298765432",
                        "Uniqueid": "1699999999.2",
                    }
                ),
            )
            # the trunk dialled into the Local channel
            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Dial",
                        "Source": "SIP/trunk-00000009",
                        "Destination": "Local/8001@detection-00000001",
                        "CallerIDNum": "375298765432",
                        "ConnectedLineNum": "8001",
                        "SubEvent": "Begin",
                    }
                ),
            )
            # the other half of the Local pair dialled the agent
            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Dial",
                        "Source": "Local/8001@detection-00000002",
                        "Destination": "PJSIP/7001-00000005",
                        "CallerIDNum": "8001",
                        "ConnectedLineNum": "7001",
                        "SubEvent": "Begin",
                    }
                ),
            )

            session = service.sessions["Local/8001@detection-00000001"]
            direction, source = service._resolve_direction(session)
            assert direction == "IN", (direction, source)
            assert source == "ami:origin:network", source

            from_number, to_number = service._resolve_numbers(session)
            assert from_number == "375298765432", from_number
            assert to_number == "7001", to_number

    asyncio.run(scenario())
    print("ok  direction (origin rule)")


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, args=()):
        self.connection.statements.append((" ".join(sql.split()), args))
        if sql.strip().upper().startswith("INSERT"):
            self.connection.lastrowid = 42
        self.connection.result = self.connection.rows

    def fetchall(self):
        return self.connection.result or []

    @property
    def lastrowid(self):
        return self.connection.lastrowid


class FakeConnection:
    def __init__(self, rows=None):
        self.statements = []
        self.rows = rows
        self.result = None
        self.lastrowid = 0
        self.closed = False

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        self.closed = True


def test_calls_store() -> None:
    """The calls table: insert, finish and pick up the failed calls."""

    from datetime import datetime, timezone

    from mango_recorder.calls import CallStore
    from mango_recorder.mango_api import MangoClient

    class Row:
        crmid = 11
        member_id = None

    class Session:
        channel = "PJSIP/7001-00000001"
        uniqueid = "1699999999.7"
        row = Row()
        started_at = datetime(2026, 12, 1, 21, 39, 58, tzinfo=timezone.utc)
        stopped_at = datetime(2026, 12, 1, 21, 40, 11, tzinfo=timezone.utc)
        duration = 13.0
        direction_source = "ami:origin:internal"

    cfg = _config(Path("."))
    cfg.calls.enabled = True
    connection = FakeConnection()
    store = CallStore(cfg, LOG, connect=lambda: connection)

    assert store.check() is True

    meta = CallMeta(
        crmid=11,
        direction="OUT",
        from_number="7001",
        to_number="375291234567",
        created=Session.started_at,
        member_channel=-1,
    )
    client = MangoClient(cfg.mango, LOG)
    json_body = client.serialize(meta.to_payload("user_id"))

    call_id = store.create(Session(), meta, json_body, "mango_11_1699999999.7.wav")
    assert call_id == 42, call_id
    insert = [s for s in connection.statements if s[0].upper().startswith("INSERT")]
    assert len(insert) == 1
    assert "`asterisk`.`detectionm_calls`" in insert[0][0]
    assert insert[0][1][4] == 11  # crmid
    assert insert[0][1][14] == "pending"  # status
    assert insert[0][1][13] == "mango_11_1699999999.7.wav"  # wav_file
    assert insert[0][1][15] == json_body  # the exact signed body

    store.finish(call_id, UploadResult(ok=True, result_code=1000, request_id=4242))
    update = [s for s in connection.statements if s[0].upper().startswith("UPDATE")]
    assert len(update) == 1
    assert update[0][1][0] == "done"
    assert update[0][1][2] == 4242  # request_id

    # a failed call is picked up again
    connection.rows = [
        {
            "id": 43,
            "channel": "PJSIP/7001-00000002",
            "wav_file": "mango_11_16999999998.wav",
            "attempts": 1,
            "payload": '{"user_id": 11, "direction": "OUT"}',
        }
    ]
    pending = store.pending()
    assert len(pending) == 1
    assert pending[0].id == 43
    assert pending[0].payload == '{"user_id": 11, "direction": "OUT"}'
    print("ok  calls store")


def test_mango_signature() -> None:
    """sign = sha256(vpbx_api_key + json + vpbx_api_salt)."""

    import hashlib

    from mango_recorder.mango_api import MangoClient

    cfg = _config(Path("."))
    cfg.mango.api_key = "5f4dcc3b5aa765d61d8327deb882cf99"
    cfg.mango.api_salt = "0987654321asdfgh"
    cfg.mango.sign = ""
    client = MangoClient(cfg.mango, LOG)

    payload = {"user_id": 11, "direction": "OUT", "from": "7001"}
    body = client.serialize(payload)
    assert body == '{"user_id":11,"direction":"OUT","from":"7001"}', body

    expected = hashlib.sha256(
        (cfg.mango.api_key + body + cfg.mango.api_salt).encode("utf-8")
    ).hexdigest()
    assert client.sign(body) == expected
    assert len(client.sign(body)) == 64

    # a static signature overrides the calculation
    cfg.mango.sign = "static"
    assert client.sign(body) == "static"
    print("ok  mango signature")


def test_multipart_signature_roundtrip() -> None:
    """The sign must match the json that is really transmitted."""

    import hashlib
    import threading
    from email.parser import BytesParser
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from mango_recorder.mango_api import MangoClient

    captured = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server API
            length = int(self.headers["Content-Length"])
            captured["content_type"] = self.headers["Content-Type"]
            captured["body"] = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"result":1000,"request_id":99}')

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]

    cfg = _config(Path("."))
    cfg.mango.url = f"http://127.0.0.1:{port}/vpbx/offline_record/recognize"
    cfg.mango.api_key = "KEY"
    cfg.mango.api_salt = "SALT"
    client = MangoClient(cfg.mango, LOG)

    meta = CallMeta(
        crmid=11,
        direction="OUT",
        from_number="7001",
        to_number="375291234567",
        created=datetime(2026, 12, 1, 21, 39, 58, tzinfo=timezone.utc),
        member_channel=-1,
    )

    try:
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "mango_11_1699999999.7.wav"
            with wave.open(str(wav), "wb") as handle:
                handle.setnchannels(2)
                handle.setsampwidth(2)
                handle.setframerate(8000)
                handle.writeframes(b"\x00\x00" * 32)
            result = client.upload(wav, meta=meta)
    finally:
        server.shutdown()
        server.server_close()

    assert result.ok and result.result_code == 1000 and result.request_id == 99

    # parse the multipart body the way the server would
    raw = (
        f"Content-Type: {captured['content_type']}\r\n\r\n".encode()
        + captured["body"]
    )
    message = BytesParser().parsebytes(raw)
    fields = {}
    filenames = {}
    for part in message.walk():
        if part.get_content_maintype() == "multipart":
            continue
        name = part.get_param("name", header="content-disposition")
        if name:
            fields[name] = part.get_payload(decode=True)
            filenames[name] = part.get_filename()

    assert set(fields) == {"vpbx_api_key", "sign", "json", "file"}, sorted(fields)
    assert fields["vpbx_api_key"] == b"KEY"

    json_field = fields["json"].decode("utf-8")
    expected = hashlib.sha256(
        ("KEY" + json_field + "SALT").encode("utf-8")
    ).hexdigest()
    assert fields["sign"].decode("utf-8") == expected
    assert json.loads(json_field)["user_id"] == 11
    assert filenames["file"] == "mango_11_1699999999.7.wav", filenames
    print("ok  multipart signature roundtrip")


def test_users_parsing() -> None:
    """The staff list answer of MANGO OFFICE (API 3.7.1)."""

    from mango_recorder.users import parse_users

    body = {
        "users": {
            "111": {
                "general": {
                    "name": "Ivan",
                    "email": "john@mango-office.com",
                    "department": "IT",
                    "position": "lead developer",
                    "user_id": 300052407,
                    "sips": ["sip:ivan@apidomain.mangosip.ru"],
                },
                "telephony": {
                    "extension": "1234",
                    "outgoingline": "749512345678",
                    "numbers": [
                        {
                            "number": "sip:ivan@apidomain.mangosip.ru",
                            "protocol": "sip",
                            "order": "0",
                            "wait_sec": "12",
                            "status": "on",
                        }
                    ],
                },
            },
            "222": {
                "general": {"name": "Pavel", "user_id": 300052408},
                "telephony": {"extension": "307"},
            },
        }
    }

    users = parse_users(body)
    assert len(users) == 2

    ivan = [user for user in users if user.extension == "1234"][0]
    assert ivan.user_id == 300052407
    assert ivan.name == "Ivan"
    assert ivan.email == "john@mango-office.com"
    assert ivan.sips == ["sip:ivan@apidomain.mangosip.ru"]

    pavel = [user for user in users if user.extension == "307"][0]
    assert pavel.user_id == 300052408

    # a list shaped answer, and an employee without a general part
    listed = parse_users(
        {"users": [{"general": {"user_id": 7}, "telephony": {"extension": "9"}}]}
    )
    assert len(listed) == 1 and listed[0].user_id == 7
    assert parse_users({"users": {"1": {"telephony": {"extension": "5"}}}})[0].user_id is None
    assert parse_users({}) == []
    print("ok  users parsing")


def test_users_endpoint_signature() -> None:
    """The staff list request must be signed like every other request."""

    import hashlib
    import threading
    import urllib.parse
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from mango_recorder.mango_api import MangoClient
    from mango_recorder.users import fetch_users

    captured = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server API
            length = int(self.headers["Content-Length"])
            captured["path"] = self.path
            captured["body"] = self.rfile.read(length).decode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                b'{"users":{"1":{"general":{"name":"Ivan","user_id":300052407},'
                b'"telephony":{"extension":"1234"}}}}'
            )

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]

    cfg = _config(Path("."))
    cfg.mango.url = f"http://127.0.0.1:{port}/vpbx/offline_record/recognize"
    cfg.mango.api_key = "KEY"
    cfg.mango.api_salt = "SALT"
    client = MangoClient(cfg.mango, LOG)

    try:
        # the staff list endpoint is derived from the recognition url
        assert client.users_url == (
            f"http://127.0.0.1:{port}/vpbx/config/users/request"
        ), client.users_url
        users = fetch_users(client)
    finally:
        server.shutdown()
        server.server_close()

    assert captured["path"] == "/vpbx/config/users/request"

    fields = dict(urllib.parse.parse_qsl(captured["body"]))
    assert fields["vpbx_api_key"] == "KEY"
    assert json.loads(fields["json"])["ext_fields"] == [
        "general.user_id",
        "general.sips",
        "groups",
    ]

    expected = hashlib.sha256(
        ("KEY" + fields["json"] + "SALT").encode("utf-8")
    ).hexdigest()
    assert fields["sign"] == expected

    assert len(users) == 1
    assert users[0].extension == "1234"
    assert users[0].user_id == 300052407
    print("ok  users endpoint signature")


def test_crmid_check() -> None:
    """The crmid column of the detection table against the MANGO ids."""

    from mango_recorder.users import (
        MangoUser,
        check_crmids,
        format_crmid_report,
        format_crmid_sql,
    )

    users = [
        MangoUser(extension="7001", user_id=300052407, name="Ivan"),
        MangoUser(extension="8001", user_id=300052408, name="Pavel"),
    ]
    rows = [
        DetectionRow(channel="PJSIP/7001", crmid=300052407),  # ok
        DetectionRow(channel="PJSIP/8001", crmid=999999),  # known extension, wrong id
        DetectionRow(channel="PJSIP/trunk-1", crmid=12345),  # unknown to MANGO
    ]

    checks = check_crmids(rows, users)
    assert [check.status for check in checks] == ["ok", "wrong", "unknown"]
    assert checks[1].suggested.user_id == 300052408
    assert checks[2].suggested is None

    report = format_crmid_report(checks)
    assert "1/3 crmid value(s) are known to MANGO." in report, report

    sql = format_crmid_sql(checks, "`asterisk`.`detectionm`", "crmid", "channel")
    assert sql == (
        "UPDATE `asterisk`.`detectionm` SET `crmid` = 300052408 "
        "WHERE `channel` = 'PJSIP/8001';"
    ), sql
    print("ok  crmid check")


def test_env_parsing() -> None:
    """The .env file: the usual formats."""

    from mango_recorder.env import parse_env

    values = parse_env(
        "\n".join(
            [
                "# a comment",
                "",
                "MANGO_API_KEY=abc123",
                "  export AMI_SECRET='sec ret'  ",
                'MYSQL_PASSWORD="a value with spaces"',
                "EMPTY=",
                'QUOTED="line\\nbreak"',
                "NO_EQUALS_SIGN",
                "HASH=# not a comment",
                "WITH_COMMENT=value # trailing",
            ]
        )
    )

    assert values["MANGO_API_KEY"] == "abc123"
    assert values["AMI_SECRET"] == "sec ret"
    assert values["MYSQL_PASSWORD"] == "a value with spaces"
    assert values["EMPTY"] == ""
    assert values["QUOTED"] == "line\nbreak"
    assert values["HASH"] == "# not a comment"
    assert values["WITH_COMMENT"] == "value"
    assert "NO_EQUALS_SIGN" not in values
    print("ok  env parsing")


def test_env_file_does_not_override() -> None:
    """A variable that is already set wins over the .env file."""

    import os

    from mango_recorder.env import apply_env_file

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / ".env"
        path.write_text(
            "AMR_TEST_ALREADY=from_file\nAMR_TEST_NEW=from_file\n", encoding="utf-8"
        )

        os.environ["AMR_TEST_ALREADY"] = "from_environment"
        try:
            applied = apply_env_file(path)
            assert os.environ["AMR_TEST_ALREADY"] == "from_environment"
            assert os.environ["AMR_TEST_NEW"] == "from_file"
            assert "AMR_TEST_ALREADY" not in applied
            assert applied["AMR_TEST_NEW"] == "from_file"
        finally:
            os.environ.pop("AMR_TEST_ALREADY", None)
            os.environ.pop("AMR_TEST_NEW", None)
    print("ok  env file does not override")


def test_config_reads_the_env_file() -> None:
    """The secrets of the config file can come from a .env file."""

    import os

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        (tmp_path / ".env").write_text(
            "AMR_MYSQL_PASSWORD=from_env_file\nAMR_MANGO_KEY=key_from_env\n",
            encoding="utf-8",
        )
        (tmp_path / "config.yaml").write_text(
            "\n".join(
                [
                    "mysql:",
                    "  user: test",
                    '  password: "${AMR_MYSQL_PASSWORD}"',
                    "mango:",
                    '  api_key: "${AMR_MANGO_KEY}"',
                    '  api_salt: "${AMR_MANGO_SALT}"',
                ]
            ),
            encoding="utf-8",
        )

        os.environ["AMR_MANGO_SALT"] = "salt_from_environment"
        try:
            cfg = AppConfig.from_yaml(tmp_path / "config.yaml")
            assert cfg.mysql.password == "from_env_file"
            assert cfg.mango.api_key == "key_from_env"
            assert cfg.mango.api_salt == "salt_from_environment"
            assert Path(cfg.env_file).name == ".env"
            assert Path(cfg.env_file).is_file()
        finally:
            for name in (
                "AMR_MYSQL_PASSWORD",
                "AMR_MANGO_KEY",
                "AMR_MANGO_SALT",
            ):
                os.environ.pop(name, None)
    print("ok  config reads the env file")


def test_an_option_that_is_set_twice_is_reported() -> None:
    """A key that is written twice: the last value wins, and it is said.

    YAML takes the last value of a key that is written twice and says
    nothing about it.  A config that sets ``direction_rule`` twice is a
    mistake - the first line is dead and the reader does not know it.
    """

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        (tmp_path / "config.yaml").write_text(
            "\n".join(
                [
                    "mysql:",
                    "  user: test",
                    "  password: test",
                    "detection:",
                    "  direction_rule: origin",
                    "  direction_rule: linkedid",
                    "mango:",
                    "  api_key: key",
                    "  api_salt: salt",
                ]
            ),
            encoding="utf-8",
        )

        cfg = AppConfig.from_yaml(tmp_path / "config.yaml")
        # the last value is the one that counts
        assert cfg.detection.direction_rule == "linkedid", (
            cfg.detection.direction_rule
        )
        # and the recorder says that the first line is dead
        assert cfg.warnings, cfg.warnings
        assert "direction_rule" in cfg.warnings[0], cfg.warnings
    print("ok  an option that is set twice is reported")


def test_trunk_recognised_by_context() -> None:
    """A trunk named after the number it dialled (SIP/00607) is a trunk."""

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            cfg.detection.network_contexts = ("from-trunk",)
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="PJSIP/307", crmid=11)]

            # the trunk leg: named after the number, created in from-trunk
            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Newchannel",
                        "Channel": "SIP/00607-00000009",
                        "CallerIDNum": "375298765432",
                        "Context": "from-trunk",
                        "Uniqueid": "1699999999.1",
                    }
                ),
            )
            # the employee that was called
            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Newchannel",
                        "Channel": "PJSIP/307-00000010",
                        "CallerIDNum": "375298765432",
                        "ConnectedLineNum": "307",
                        "Context": "from-internal",
                        "Uniqueid": "1699999999.2",
                    }
                ),
            )
            # the trunk dialled into the extension
            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Dial",
                        "Source": "SIP/00607-00000009",
                        "Destination": "PJSIP/307-00000010",
                        "CallerIDNum": "375298765432",
                        "ConnectedLineNum": "307",
                        "SubEvent": "Begin",
                    }
                ),
            )

            session = service.sessions["PJSIP/307-00000010"]
            direction, source = service._resolve_direction(session)
            assert direction == "IN", (direction, source)
            assert source == "ami:origin:network", source

            from_number, to_number = service._resolve_numbers(session)
            assert from_number == "375298765432", from_number
            assert to_number == "307", to_number

            # without the context the name pattern cannot match SIP/00607
            cfg.detection.network_contexts = ()
            direction, source = service._resolve_direction(session)
            assert direction == "OUT", (direction, source)
            assert source == "ami:origin:internal", source

    asyncio.run(scenario())
    print("ok  trunk recognised by context")


def test_calls_table_schema() -> None:
    """The calls table can live in its own schema."""

    from mango_recorder.calls import CallStore

    cfg = _config(Path("."))
    cfg.mysql.database = "asterisk"

    cfg.calls.database = ""
    cfg.calls.table = "detectionm_calls"
    store = CallStore(cfg, LOG, connect=lambda: FakeConnection())
    assert store._table == "`asterisk`.`detectionm_calls`", store._table

    cfg.calls.database = "audit"
    store = CallStore(cfg, LOG, connect=lambda: FakeConnection())
    assert store._table == "`audit`.`detectionm_calls`", store._table

    cfg.calls.table = "calls_history"
    store = CallStore(cfg, LOG, connect=lambda: FakeConnection())
    assert store._table == "`audit`.`calls_history`", store._table
    print("ok  calls table schema")


def test_the_calls_table_columns_match_the_sql_file() -> None:
    """The migration and sql/create_tables.sql describe the same table."""

    from mango_recorder.calls import CALL_COLUMNS

    sql = (
        Path(__file__).resolve().parents[1] / "sql" / "create_tables.sql"
    ).read_text(encoding="utf-8")
    for name in CALL_COLUMNS:
        assert f"`{name}`" in sql, name
    print("ok  the calls table columns match the sql file")


def test_number_ranges() -> None:
    """The numbering plan: extensions 101-599, peers 00401-00999."""

    from mango_recorder.detection import (
        channel_number,
        number_in_ranges,
        parse_number_ranges,
    )

    ranges = parse_number_ranges(("101-599", "00401-00999"))
    assert ranges == [("101", "599"), ("00401", "00999")]

    assert channel_number("SIP/00607-00000009") == "00607"
    assert channel_number("SIP/307-00000001") == "307"
    assert channel_number("SIP/isp0-00000001") is None

    extensions = parse_number_ranges(("101-599",))
    assert number_in_ranges("307", extensions) is True
    assert number_in_ranges("101", extensions) is True
    assert number_in_ranges("599", extensions) is True
    # the same digits with a trunk access code in front are a peer
    assert number_in_ranges("00607", extensions) is False
    assert number_in_ranges("607", extensions) is False
    # a trunk number is not an extension either
    assert number_in_ranges("1000", extensions) is False

    peers = parse_number_ranges(("00401-00999",))
    assert number_in_ranges("00607", peers) is True
    assert number_in_ranges("307", peers) is False
    print("ok  number ranges")


def test_direction_by_numbering_plan() -> None:
    """The numbering plan alone decides the direction of a call."""

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            # no name pattern, no context: only the numbering plan
            cfg.detection.network_channel_patterns = ()
            cfg.detection.network_contexts = ()
            cfg.detection.extension_number_ranges = ("101-599",)

            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="SIP/307", crmid=11)]

            async def new_channel(channel: str, uniqueid: str, caller: str) -> None:
                await service.on_event(
                    service.manager,
                    Message(
                        {
                            "Event": "Newchannel",
                            "Channel": channel,
                            "CallerIDNum": caller,
                            "ConnectedLineNum": "307",
                            "Context": "from-internal",
                            "Uniqueid": uniqueid,
                        }
                    ),
                )

            async def dial(source: str, destination: str, connected: str) -> None:
                await service.on_event(
                    service.manager,
                    Message(
                        {
                            "Event": "Dial",
                            "Source": source,
                            "Destination": destination,
                            "CallerIDNum": "307",
                            "ConnectedLineNum": connected,
                            "SubEvent": "Begin",
                        }
                    ),
                )

            # ---- outbound: 307 calls the peer 00607 -------------------
            await new_channel("SIP/307-00000001", "1699999999.1", "307")
            await new_channel("SIP/00607-00000002", "1699999999.2", "307")
            await dial("SIP/307-00000001", "SIP/00607-00000002", "00607")

            session = service.sessions["SIP/307-00000001"]
            direction, source = service._resolve_direction(session)
            assert direction == "OUT", (direction, source)
            assert source == "ami:origin:internal", source

            from_number, to_number = service._resolve_numbers(session)
            assert from_number == "307", from_number
            assert to_number == "00607", to_number

            # ---- inbound: the peer 00607 calls 307 --------------------
            service.sessions.clear()
            service.dial_edges.clear()

            await new_channel("SIP/00607-00000009", "1699999999.3", "00607")
            await new_channel("SIP/307-00000010", "1699999999.4", "00607")
            await dial("SIP/00607-00000009", "SIP/307-00000010", "307")

            session = service.sessions["SIP/307-00000010"]
            direction, source = service._resolve_direction(session)
            assert direction == "IN", (direction, source)
            assert source == "ami:origin:network", source

    asyncio.run(scenario())
    print("ok  direction by numbering plan")


def test_peer_decision_table() -> None:
    """The rules of the peer: the dialled number decides."""

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            cfg.detection.network_channel_patterns = ("SIP/isp*",)
            cfg.detection.extension_number_ranges = ("101-599",)
            cfg.detection.peer_number_ranges = ("00401-00999",)
            cfg.detection.peer_outbound_digit_lengths = (7, 10)
            cfg.detection.peer_internal_digit_lengths = (3, 4)

            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [
                DetectionRow(channel="SIP/00607", crmid=22),
                DetectionRow(channel="SIP/isp0", crmid=33),
                DetectionRow(channel="SIP/307", crmid=11),
            ]

            async def new_channel(channel: str, uniqueid: str, caller: str) -> None:
                await service.on_event(
                    service.manager,
                    Message(
                        {
                            "Event": "Newchannel",
                            "Channel": channel,
                            "CallerIDNum": caller,
                            "Uniqueid": uniqueid,
                        }
                    ),
                )

            async def dial(source: str, destination: str, connected: str) -> None:
                await service.on_event(
                    service.manager,
                    Message(
                        {
                            "Event": "Dial",
                            "Source": source,
                            "Destination": destination,
                            "CallerIDNum": "307",
                            "ConnectedLineNum": connected,
                            "SubEvent": "Begin",
                        }
                    ),
                )

            # ---- the peer 00607 dials a 10 digit number: OUT ----------
            await new_channel("SIP/00607-00000001", "1699999999.1", "307")
            await new_channel("SIP/3752912345-00000002", "1699999999.2", "307")
            await dial("SIP/00607-00000001", "SIP/3752912345-00000002", "3752912345")

            session = service.sessions["SIP/00607-00000001"]
            direction, source = service._resolve_direction(session)
            assert direction == "OUT", (direction, source)
            assert source == "ami:origin:peer:outbound", source
            assert session.skip is False

            # ---- the peer 00607 dials a 7 digit number: OUT -----------
            service.sessions.clear()
            service.dial_edges.clear()
            await new_channel("SIP/00607-00000003", "1699999999.3", "307")
            await new_channel("SIP/1234567-00000004", "1699999999.4", "307")
            await dial("SIP/00607-00000003", "SIP/1234567-00000004", "1234567")

            session = service.sessions["SIP/00607-00000003"]
            direction, source = service._resolve_direction(session)
            assert direction == "OUT", (direction, source)
            assert source == "ami:origin:peer:outbound", source
            assert session.skip is False

            # ---- the peer 00607 dials a 3 digit number: internal -----
            service.sessions.clear()
            service.dial_edges.clear()
            await new_channel("SIP/00607-00000005", "1699999999.5", "307")
            await new_channel("SIP/307-00000006", "1699999999.6", "307")
            await dial("SIP/00607-00000005", "SIP/307-00000006", "307")

            session = service.sessions["SIP/00607-00000005"]
            direction, source = service._resolve_direction(session)
            assert source == "ami:origin:peer:internal", source
            assert session.skip is True, "the internal call must be skipped"
            assert "internal call" in session.skip_reason

            # ---- a trunk: IN -----------------------------------------
            service.sessions.clear()
            service.dial_edges.clear()
            await new_channel("SIP/isp0-00000009", "1699999999.9", "375298765432")
            await new_channel("SIP/307-00000010", "1699999999.10", "375298765432")
            await dial("SIP/isp0-00000009", "SIP/307-00000010", "307")

            session = service.sessions["SIP/isp0-00000009"]
            direction, source = service._resolve_direction(session)
            assert direction == "IN", (direction, source)
            assert source == "ami:origin:network", source

            # ---- an extension: OUT ------------------------------------
            service.sessions.clear()
            service.dial_edges.clear()
            await new_channel("SIP/307-00000011", "1699999999.11", "307")
            await new_channel("SIP/00607-00000012", "1699999999.12", "307")
            await dial("SIP/307-00000011", "SIP/00607-00000012", "00607")

            session = service.sessions["SIP/307-00000011"]
            direction, source = service._resolve_direction(session)
            assert direction == "OUT", (direction, source)
            assert source == "ami:origin:internal", source

    asyncio.run(scenario())
    print("ok  peer decision table")


def test_internal_call_is_skipped() -> None:
    """An internal call is detected, but never uploaded."""

    class FakeStore:
        def __init__(self):
            self.rows = []

        def create(self, session, meta, json_body, wav_file, status="pending", leg=None):
            self.rows.append((session.channel, meta.direction, status))
            return 7

        def finish(self, *args, **kwargs):
            pass

        def mark_skipped(self, *args, **kwargs):
            pass

        def pending(self, limit=20):
            return []

        def mark_failed(self, *args, **kwargs):
            pass

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            cfg.detection.extension_number_ranges = ("101-599",)
            cfg.detection.peer_number_ranges = ("00401-00999",)
            cfg.detection.peer_outbound_digit_lengths = (7, 10)
            cfg.detection.peer_internal_digit_lengths = (3, 4)

            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="SIP/00607", crmid=22)]
            store = FakeStore()
            service.store = store  # type: ignore[assignment]

            def fake_upload(*args, **kwargs):
                raise AssertionError("an internal call must not be uploaded")

            service.mango.upload = fake_upload  # type: ignore[assignment]

            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Newchannel",
                        "Channel": "SIP/00607-00000001",
                        "CallerIDNum": "307",
                        "Uniqueid": "1699999999.1",
                    }
                ),
            )
            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Newstate",
                        "Channel": "SIP/00607-00000001",
                        "ChannelState": "4",
                    }
                ),
            )
            await asyncio.sleep(0)

            action = service.manager.actions[0]
            assert action["Action"] == "MixMonitor", action
            rx_name = action["Options"].split("r(")[1].split(")")[0]
            tx_name = action["Options"].split("t(")[1].split(")")[0]
            for name in (rx_name, tx_name):
                (directory / name).write_bytes(
                    b"".join(struct.pack("<hh", rx, tx) for rx, tx in ((1, 10), (2, 20)))
                )

            # the peer dials a 3 digit number: an internal call
            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Dial",
                        "Source": "SIP/00607-00000001",
                        "Destination": "SIP/307-00000002",
                        "CallerIDNum": "307",
                        "ConnectedLineNum": "307",
                        "SubEvent": "Begin",
                    }
                ),
            )
            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Hangup",
                        "Channel": "SIP/00607-00000001",
                        "Cause": "0",
                    }
                ),
            )
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

            # nothing was uploaded, the recording files are gone
            # the call is tracked: the row says that it was skipped
            assert len(store.rows) == 1, store.rows
            assert store.rows[0][2] == "skipped", store.rows
            assert not (directory / rx_name).exists()
            assert not (directory / tx_name).exists()

            # the audit log says that the call was skipped
            audit = Path(cfg.audit_log).read_text(encoding="utf-8").strip()
            record = json.loads(audit)
            assert record["skipped"] is True, record
            assert record["direction_source"] == "ami:origin:peer:internal", record
            assert record["upload"]["ok"] is False, record

    asyncio.run(scenario())
    print("ok  internal call is skipped")


def test_a_call_to_one_of_our_own_lines_is_internal() -> None:
    """A call to one of our own numbers is an internal call.

    The office forwards the calls of an employee to his cellphone: the
    number that is dialled is one of ours (``detection.internal_numbers``).
    The call is not a customer call - it is not uploaded - but it is
    tracked in the calls table.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            cfg.detection.internal_numbers = ("78126454050",)
            cfg.detection.extension_number_ranges = ("101-599",)
            cfg.detection.peer_number_ranges = ("00401-00999",)

            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [
                DetectionRow(channel="00607", crmid=406797983, extension="307"),
            ]
            store = RowStore()
            service.store = store

            uploads = []

            def fake_upload(path, meta=None, payload=None, json_body=None):
                uploads.append(Path(path).name)
                return UploadResult(ok=True, result_code=1000, request_id=1)

            service.mango.upload = fake_upload  # type: ignore[assignment]

            async def event(**fields) -> None:
                await service.on_event(
                    service.manager,
                    Message({"Event": fields.pop("event"), **fields}),
                )
                if service._tasks:
                    await asyncio.gather(
                        *list(service._tasks), return_exceptions=True
                    )

            # the peer 00607 (the employee 307) calls the mobile of a
            # colleague: the office forwards the call to it
            await event(
                event="Newchannel",
                Channel="SIP/00607-00008040",
                CallerIDNum="74955892709",
                Uniqueid="1797510673.61793",
                Linkedid="1797510673.61793",
            )
            await event(
                event="Newstate", Channel="SIP/00607-00008040", ChannelState="4"
            )
            await event(
                event="Newchannel",
                Channel="SIP/sev_porno-00008048",
                CallerIDNum="74955892709",
                Uniqueid="1797510673.61794",
                Linkedid="1797510673.61793",
            )
            await event(
                event="DialBegin",
                Channel="SIP/00607-00008040",
                DestChannel="SIP/sev_porno-00008048",
                CallerIDNum="74955892709",
                DestCallerIDNum="78126454050",
                DialString="sev_porno/78126454050",
            )
            await event(
                event="Hangup", Channel="SIP/00607-00008040", Cause="16"
            )

            # the call was not uploaded
            assert uploads == [], uploads
            # it is tracked in the calls table: the row says why
            assert len(store.rows) == 1, store.rows
            assert store.rows[0][2] == "skipped", store.rows
            assert store.skipped, store.skipped
            assert "78126454050" in store.skipped[0][1], store.skipped

            audit = Path(cfg.audit_log).read_text(encoding="utf-8").strip()
            record = json.loads(audit)
            assert record["skipped"] is True, record
            assert record["direction"] == "OUT", record
            assert record["direction_source"] == "ami:number:internal", record
            assert record["upload"]["ok"] is False, record

    asyncio.run(scenario())
    print("ok  a call to one of our own lines is internal")


def test_the_numbers_of_our_own_lines_are_learned() -> None:
    """The recorder learns the numbers of your lines from the calls it sees.

    The office forwards the calls of an employee to his cellphone: the
    number that is dialled is one of ours.  Those numbers change, they
    cannot be written into the config file - the recorder remembers the
    number every one of our channels presents.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            cfg.detection.extension_number_ranges = ("101-599",)
            cfg.detection.peer_number_ranges = ("00401-00999",)

            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [
                DetectionRow(channel="00607", crmid=406797983, extension="307"),
            ]
            store = RowStore()
            service.store = store

            uploads = []

            def fake_upload(path, meta=None, payload=None, json_body=None):
                uploads.append(Path(path).name)
                return UploadResult(ok=True, result_code=1000, request_id=1)

            service.mango.upload = fake_upload  # type: ignore[assignment]

            async def event(**fields) -> None:
                await service.on_event(
                    service.manager,
                    Message({"Event": fields.pop("event"), **fields}),
                )
                if service._tasks:
                    await asyncio.gather(
                        *list(service._tasks), return_exceptions=True
                    )

            # the colleague 00993 (the access code of the extension 593)
            # presents the number of his mobile
            await event(
                event="Newchannel",
                Channel="SIP/00993-00003370",
                CallerIDNum="78126454050",
                Uniqueid="1796821039.24873",
                Linkedid="1796821039.24873",
            )
            # the trunk presents the number of the caller - that is the
            # number of the customer and not one of our lines
            await event(
                event="Newchannel",
                Channel="SIP/sev_porno-00003380",
                CallerIDNum="89110840162",
                Uniqueid="1796821039.24880",
                Linkedid="1796821039.24880",
            )
            assert "78126454050" in service._our_numbers, service._our_numbers
            assert "89110840162" not in service._our_numbers, service._our_numbers

            # the peer 00607 (the employee 307) calls the mobile of the
            # colleague: the office forwards the call to it
            await event(
                event="Newchannel",
                Channel="SIP/00607-00008040",
                CallerIDNum="74955892709",
                Uniqueid="1797510673.61793",
                Linkedid="1797510673.61793",
            )
            await event(
                event="Newstate", Channel="SIP/00607-00008040", ChannelState="4"
            )
            await event(
                event="Newchannel",
                Channel="SIP/sev_porno-00008048",
                CallerIDNum="74955892709",
                Uniqueid="1797510673.61794",
                Linkedid="1797510673.61793",
            )
            await event(
                event="DialBegin",
                Channel="SIP/00607-00008040",
                DestChannel="SIP/sev_porno-00008048",
                CallerIDNum="74955892709",
                DestCallerIDNum="78126454050",
                DialString="sev_porno/78126454050",
            )
            await event(
                event="Hangup", Channel="SIP/00607-00008040", Cause="16"
            )

            # the call was not uploaded, it is tracked in the calls table
            assert uploads == [], uploads
            assert len(store.rows) == 1, store.rows
            assert store.rows[0][2] == "skipped", store.rows

    asyncio.run(scenario())
    print("ok  the numbers of our own lines are learned")


def test_a_customer_that_calls_our_own_number_is_not_internal() -> None:
    """A customer that calls one of our numbers calls a customer call.

    The number is one of our own lines, but the call was placed by the
    trunk: it is not an internal call and it is uploaded.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            cfg.detection.internal_numbers = ("78126454050",)
            cfg.detection.extension_number_ranges = ("101-599",)
            cfg.detection.peer_number_ranges = ("00401-00999",)

            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [
                DetectionRow(channel="00607", crmid=406797983, extension="307"),
            ]
            store = RowStore()
            service.store = store

            uploads = []

            def fake_upload(path, meta=None, payload=None, json_body=None):
                uploads.append(Path(path).name)
                return UploadResult(ok=True, result_code=1000, request_id=1)

            service.mango.upload = fake_upload  # type: ignore[assignment]

            async def event(**fields) -> None:
                await service.on_event(
                    service.manager,
                    Message({"Event": fields.pop("event"), **fields}),
                )
                if service._tasks:
                    await asyncio.gather(
                        *list(service._tasks), return_exceptions=True
                    )

            # the trunk calls our line: a customer calls the mobile of a
            # colleague
            await event(
                event="Newchannel",
                Channel="SIP/sev_porno-00008048",
                CallerIDNum="89161153071",
                Uniqueid="1797510673.61794",
                Linkedid="1797510673.61794",
            )
            await event(
                event="Newchannel",
                Channel="SIP/00607-00008040",
                CallerIDNum="78126454050",
                Uniqueid="1797510673.61793",
                Linkedid="1797510673.61794",
            )
            await event(
                event="DialBegin",
                Channel="SIP/sev_porno-00008048",
                DestChannel="SIP/00607-00008040",
                CallerIDNum="89161153071",
                DestCallerIDNum="78126454050",
                DialString="sev_porno/78126454050",
            )
            await event(
                event="Hangup", Channel="SIP/00607-00008040", Cause="16"
            )

            # the call is a customer call: it is uploaded
            assert len(store.rows) == 1, store.rows
            assert store.rows[0][2] == "pending", store.rows

    asyncio.run(scenario())
    print("ok  a customer that calls our own number is not internal")


def test_an_internal_call_can_be_uploaded() -> None:
    """A call between two of our own channels can be uploaded.

    Every bridge of the call gets its own recording: the employee of the
    detection table talks to a colleague, the call is transferred and the
    colleague comes back.  The speech recognition then hears the colleague
    as well - that is what ``detection.upload_internal_calls`` is for.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            cfg.detection.direction_rule = "linkedid"
            cfg.detection.extension_number_ranges = ("101-599",)
            cfg.detection.peer_number_ranges = ("00401-00999",)
            cfg.detection.upload_internal_calls = True

            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="SIP/00607", crmid=22)]
            store = RowStore()
            service.store = store

            uploads = []

            def fake_upload(path, meta=None, payload=None, json_body=None):
                uploads.append(Path(path).name)
                return UploadResult(ok=True, result_code=1000, request_id=1)

            service.mango.upload = fake_upload  # type: ignore[assignment]

            async def event(**fields) -> None:
                await service.on_event(
                    service.manager,
                    Message({"Event": fields.pop("event"), **fields}),
                )
                if service._tasks:
                    await asyncio.gather(
                        *list(service._tasks), return_exceptions=True
                    )

            def write_files(action) -> None:
                options = action["Options"]
                rx = options.split("r(")[1].split(")")[0]
                tx = options.split("t(")[1].split(")")[0]
                for name, values in ((rx, [1, 2, 3, 4]), (tx, [10, 20, 30, 40])):
                    with wave.open(str(directory / name), "wb") as handle:
                        handle.setnchannels(1)
                        handle.setsampwidth(2)
                        handle.setframerate(8000)
                        handle.writeframes(
                            b"".join(struct.pack("<h", value) for value in values)
                        )

            # the employee of the detection table and a colleague: both are
            # our own channels, the call stays inside the PBX
            await event(
                event="Newchannel",
                Channel="SIP/00607-00000001",
                CallerIDNum="307",
                Uniqueid="1699999999.1",
                Linkedid="1699999999.1",
            )
            await event(
                event="Newchannel",
                Channel="SIP/00618-00000002",
                CallerIDNum="307",
                Uniqueid="1699999999.2",
                Linkedid="1699999999.1",
            )
            await event(
                event="Newstate", Channel="SIP/00607-00000001", ChannelState="4"
            )
            await asyncio.sleep(0)
            write_files(service.manager.actions[0])

            await event(
                event="Hangup", Channel="SIP/00607-00000001", Cause="16"
            )
            await asyncio.sleep(0)
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

            # the call was stored and uploaded
            assert len(store.rows) == 1, store.rows
            assert len(uploads) == 1, uploads
            assert store.rows[0][1].endswith(".wav"), store.rows

            audit = Path(cfg.audit_log).read_text(encoding="utf-8").strip()
            record = json.loads(audit)
            assert record["skipped"] is False, record
            assert record["upload"]["ok"] is True, record
            assert record["direction"] == "OUT", record
            assert record["direction_source"] == "ami:linkedid:internal", record

    asyncio.run(scenario())
    print("ok  an internal call can be uploaded")


def test_every_target_of_a_transfer_chain_is_recorded() -> None:
    """A transfer chain: every target channel of the call is recorded.

    The customer (a trunk) calls the target 00687, the call is transferred
    to a channel that is not a target (00605) and then to another target
    (00608).  The customer side is recorded twice: once for 00687 and once
    for 00608.  The bridge with 00605 is not recorded - no target is on it.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            cfg.detection.direction_rule = "linkedid"
            cfg.detection.extension_number_ranges = ("101-599",)
            cfg.detection.peer_number_ranges = ("00401-00999",)
            cfg.detection.network_channel_patterns = ("SIP/eut*",)
            cfg.recording.split_on_transfer = True

            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [
                DetectionRow(channel="SIP/00687", crmid=406843260),
                DetectionRow(channel="SIP/00608", crmid=406843260),
            ]
            store = RowStore()
            service.store = store

            uploads = []

            def fake_upload(path, meta=None, payload=None, json_body=None):
                uploads.append(Path(path).name)
                return UploadResult(ok=True, result_code=1000, request_id=1)

            service.mango.upload = fake_upload  # type: ignore[assignment]

            async def event(**fields) -> None:
                await service.on_event(
                    service.manager,
                    Message({"Event": fields.pop("event"), **fields}),
                )
                if service._tasks:
                    await asyncio.gather(
                        *list(service._tasks), return_exceptions=True
                    )

            def write_files(action) -> None:
                options = action["Options"]
                rx = options.split("r(")[1].split(")")[0]
                tx = options.split("t(")[1].split(")")[0]
                for name, values in ((rx, [1, 2, 3, 4]), (tx, [10, 20, 30, 40])):
                    with wave.open(str(directory / name), "wb") as handle:
                        handle.setnchannels(1)
                        handle.setsampwidth(2)
                        handle.setframerate(8000)
                        handle.writeframes(
                            b"".join(struct.pack("<h", value) for value in values)
                        )

            linkedid = "1797426216.49277"

            # the customer calls the first target
            await event(
                event="Newchannel",
                Channel="SIP/eutmsk-trunk-00000001",
                CallerIDNum="11221212112",
                Uniqueid="1797426216.1",
                Linkedid=linkedid,
            )
            await event(
                event="Newchannel",
                Channel="SIP/00687-00000002",
                CallerIDNum="11221212112",
                Uniqueid="1797426216.2",
                Linkedid=linkedid,
            )
            await event(
                event="Newstate", Channel="SIP/00687-00000002", ChannelState="4"
            )
            await asyncio.sleep(0)
            write_files(service.manager.actions[0])

            # the call is transferred away from the first target
            await event(
                event="Bridge",
                Bridgestate="Unlink",
                Channel1="SIP/00687-00000002",
                Channel2="SIP/eutmsk-trunk-00000001",
                Uniqueid2="1797426216.1",
                BridgeID="bridge-1",
            )
            await event(
                event="Hangup", Channel="SIP/00687-00000002", Cause="16"
            )
            await asyncio.sleep(0)
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

            # the first target was recorded
            assert len(uploads) == 1, uploads
            assert len(store.rows) == 1, store.rows
            assert store.rows[0][0] == "SIP/00687-00000002", store.rows

            # the call goes to a channel that is not a target: nothing is
            # recorded for it
            await event(
                event="Newchannel",
                Channel="SIP/00605-00000003",
                CallerIDNum="11221212112",
                Uniqueid="1797426216.3",
                Linkedid=linkedid,
            )
            await event(
                event="Newstate", Channel="SIP/00605-00000003", ChannelState="4"
            )
            await asyncio.sleep(0)
            assert len(uploads) == 1, uploads

            # the customer is transferred to another target: it is recorded
            await event(
                event="Newchannel",
                Channel="SIP/00608-00000004",
                CallerIDNum="11221212112",
                Uniqueid="1797426216.4",
                Linkedid=linkedid,
            )
            await event(
                event="Newstate", Channel="SIP/00608-00000004", ChannelState="4"
            )
            await asyncio.sleep(0)
            write_files(service.manager.actions[-1])
            await event(
                event="Hangup", Channel="SIP/00608-00000004", Cause="16"
            )
            await asyncio.sleep(0)
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

            # the second target was recorded as well
            assert len(uploads) == 2, uploads
            assert len(store.rows) == 2, store.rows
            assert store.rows[1][0] == "SIP/00608-00000004", store.rows

    asyncio.run(scenario())
    print("ok  every target of a transfer chain is recorded")


def test_extension_column() -> None:
    """The extension column: the peer 00607 belongs to the employee 307."""

    from mango_recorder.users import MangoUser, check_crmids

    rows = [DetectionRow(channel="SIP/00607", crmid=300052407, extension="307")]
    users = [MangoUser(extension="307", user_id=300052407, name="Ivan")]

    checks = check_crmids(rows, users)
    assert checks[0].extension == "307", checks[0].extension
    assert checks[0].ok is True
    assert checks[0].matched is not None
    assert checks[0].matched.name == "Ivan"

    # without the column the number of the channel is used
    rows = [DetectionRow(channel="SIP/307", crmid=300052407)]
    checks = check_crmids(rows, users)
    assert checks[0].extension == "307", checks[0].extension
    assert checks[0].ok is True

    # a wrong crmid with a known extension -> the fix is suggested
    rows = [DetectionRow(channel="SIP/00607", crmid=999999, extension="307")]
    checks = check_crmids(rows, users)
    assert checks[0].ok is False
    assert checks[0].suggested is not None
    assert checks[0].suggested.user_id == 300052407
    print("ok  extension column")


def test_direction_from_the_table() -> None:
    """With the extension column the detection table decides the direction."""

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            cfg.detection.peer_outbound_digit_lengths = (7, 10)
            cfg.detection.peer_internal_digit_lengths = (3, 4)

            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [
                DetectionRow(channel="SIP/00607", crmid=22, extension="307"),
                DetectionRow(channel="SIP/isp0", crmid=33),
                DetectionRow(channel="SIP/307", crmid=11, extension="307"),
            ]
            # the table has the extension column: it decides
            service.table.columns = {"extension": "extension"}

            async def new_channel(channel: str, uniqueid: str, caller: str) -> None:
                await service.on_event(
                    service.manager,
                    Message(
                        {
                            "Event": "Newchannel",
                            "Channel": channel,
                            "CallerIDNum": caller,
                            "Uniqueid": uniqueid,
                        }
                    ),
                )

            async def dial(source: str, destination: str, connected: str) -> None:
                await service.on_event(
                    service.manager,
                    Message(
                        {
                            "Event": "Dial",
                            "Source": source,
                            "Destination": destination,
                            "CallerIDNum": "307",
                            "ConnectedLineNum": connected,
                            "SubEvent": "Begin",
                        }
                    ),
                )

            # the peer 00607 belongs to 307: the dialled number decides
            await new_channel("SIP/00607-00000001", "1699999999.1", "307")
            await new_channel("SIP/3752912345-00000002", "1699999999.2", "307")
            await dial("SIP/00607-00000001", "SIP/3752912345-00000002", "3752912345")

            session = service.sessions["SIP/00607-00000001"]
            direction, source = service._resolve_direction(session)
            assert direction == "OUT", (direction, source)
            assert source == "ami:origin:peer:outbound", source

            # the trunk has no employee behind it: IN
            service.sessions.clear()
            service.dial_edges.clear()
            await new_channel("SIP/isp0-00000003", "1699999999.3", "375298765432")
            await new_channel("SIP/307-00000004", "1699999999.4", "375298765432")
            await dial("SIP/isp0-00000003", "SIP/307-00000004", "307")

            session = service.sessions["SIP/isp0-00000003"]
            direction, source = service._resolve_direction(session)
            assert direction == "IN", (direction, source)
            assert source == "ami:origin:network", source

            # the extension 307: OUT
            service.sessions.clear()
            service.dial_edges.clear()
            await new_channel("SIP/307-00000005", "1699999999.5", "307")
            await new_channel("SIP/00607-00000006", "1699999999.6", "307")
            await dial("SIP/307-00000005", "SIP/00607-00000006", "00607")

            session = service.sessions["SIP/307-00000005"]
            direction, source = service._resolve_direction(session)
            assert direction == "OUT", (direction, source)
            assert source == "ami:origin:internal", source

    asyncio.run(scenario())
    print("ok  direction from the table")


def test_detection_table_extension_column() -> None:
    """The extension column is auto detected and read."""

    from mango_recorder.detection import DetectionTable

    cfg = _config(Path("."))
    cfg.mysql.database = "asterisk"
    cfg.mysql.table = "detectionm"

    class ColumnCursor(FakeCursor):
        def execute(self, sql, args=()):
            self.connection.statements.append((" ".join(sql.split()), args))
            if "information_schema" in sql:
                self.connection.result = [
                    {"COLUMN_NAME": "channel"},
                    {"COLUMN_NAME": "crmid"},
                    {"COLUMN_NAME": "extension"},
                    {"COLUMN_NAME": "direction"},
                ]
            else:
                self.connection.result = self.connection.rows
            self.connection.lastrowid = 0

    class ColumnConnection(FakeConnection):
        def cursor(self):
            return ColumnCursor(self)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    connection = ColumnConnection(
        rows=[
            {
                "channel": "SIP/00607",
                "crmid": 300052407,
                "extension": "307",
                "direction": None,
            },
            {
                "channel": "SIP/isp0",
                "crmid": 300052408,
                "extension": None,
                "direction": None,
            },
        ]
    )

    table = DetectionTable(cfg, LOG)
    table._connect = lambda: connection  # type: ignore[assignment]

    assert table.reload() == 2
    assert table.columns.get("extension") == "extension"
    assert table.columns.get("direction") == "direction"

    rows = {row.channel: row for row in table.rows}
    assert rows["SIP/00607"].extension == "307", rows["SIP/00607"]
    assert rows["SIP/00607"].crmid == 300052407
    assert rows["SIP/isp0"].extension is None

    # the column is part of the query
    selects = [s[0] for s in connection.statements if s[0].upper().startswith("SELECT")]
    assert any("`extension`" in statement for statement in selects), selects
    print("ok  detection table extension column")


def test_transfer_makes_two_legs() -> None:
    """A transfer breaks the bridge: every leg is recorded on its own."""

    class FakeStore:
        def __init__(self):
            self.rows = []

        def create(self, session, meta, json_body, wav_file, status="pending", leg=None):
            self.rows.append(
                (
                    session.channel,
                    meta.direction,
                    status,
                    getattr(leg, "index", None) or session.leg,
                    wav_file,
                )
            )
            return len(self.rows)

        def finish(self, *args, **kwargs):
            pass

        def mark_skipped(self, *args, **kwargs):
            pass

        def pending(self, limit=20):
            return []

        def mark_failed(self, *args, **kwargs):
            pass

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="PJSIP/7001", crmid=11)]
            store = FakeStore()
            service.store = store  # type: ignore[assignment]

            uploads = []

            def fake_upload(path, meta=None, payload=None, json_body=None):
                uploads.append((Path(path).name, json_body))
                return UploadResult(ok=True, result_code=1000, request_id=1)

            service.mango.upload = fake_upload  # type: ignore[assignment]

            def write_files(action) -> None:
                """The MixMonitor files of the leg that just started."""
                options = action["Options"]
                rx = options.split("r(")[1].split(")")[0]
                tx = options.split("t(")[1].split(")")[0]
                for name, values in ((rx, [1, 2, 3, 4]), (tx, [10, 20, 30, 40])):
                    with wave.open(str(directory / name), "wb") as handle:
                        handle.setnchannels(1)
                        handle.setsampwidth(2)
                        handle.setframerate(8000)
                        handle.writeframes(
                            b"".join(struct.pack("<h", value) for value in values)
                        )

            async def event(**fields) -> None:
                await service.on_event(
                    service.manager, Message({"Event": fields.pop("event"), **fields})
                )
                if service._tasks:
                    await asyncio.gather(
                        *list(service._tasks), return_exceptions=True
                    )

            # the call starts
            await event(
                event="Newchannel",
                Channel="PJSIP/7001-00000001",
                CallerIDNum="7001",
                ConnectedLineNum="375291234567",
                Uniqueid="1699999999.7",
                Linkedid="1699999999.7",
            )
            await event(
                event="Newstate", Channel="PJSIP/7001-00000001", ChannelState="4"
            )
            assert len(service.manager.actions) == 1
            assert service.manager.actions[0]["Action"] == "MixMonitor"
            write_files(service.manager.actions[0])
            leg1_files = service.manager.actions[0]["Options"]

            # the first bridge
            await event(
                event="Bridge",
                Bridgestate="Link",
                Channel1="PJSIP/7001-00000001",
                Channel2="SIP/trunk-00000003",
                Uniqueid2="1699999999.3",
            )
            # no new recording: the leg is already running
            assert len(service.manager.actions) == 1, service.manager.actions

            # the transfer: a new bridge with another peer
            await event(
                event="Bridge",
                Bridgestate="Link",
                Channel1="PJSIP/7001-00000001",
                Channel2="SIP/other-00000004",
                Uniqueid2="1699999999.4",
            )

            # the first leg is uploaded, the second one starts
            assert len(uploads) == 1, uploads
            # MixMonitor, StopMixMonitor, MixMonitor
            assert len(service.manager.actions) == 3, service.manager.actions
            assert service.manager.actions[1]["Action"] == "StopMixMonitor"
            # the id of our recorder, not the uniqueid of the channel:
            # Asterisk knows the monitor under its own id
            assert service.manager.actions[1]["MixMonitorID"] == "0x55f1a2b3c4d5"
            assert service.manager.actions[2]["Action"] == "MixMonitor"
            assert "_2-rx.wav" in service.manager.actions[2]["Options"]
            write_files(service.manager.actions[2])

            # the old bridge ends: it belongs to the first leg, it is ignored
            await event(
                event="Bridge",
                Bridgestate="Unlink",
                Channel1="PJSIP/7001-00000001",
                Channel2="SIP/trunk-00000003",
                Uniqueid2="1699999999.3",
            )
            assert len(uploads) == 1, uploads

            # the second bridge ends: the second leg is uploaded
            await event(
                event="Bridge",
                Bridgestate="Unlink",
                Channel1="PJSIP/7001-00000001",
                Channel2="SIP/other-00000004",
                Uniqueid2="1699999999.4",
            )
            assert len(uploads) == 2, uploads

            # the channel is gone
            await event(
                event="Hangup", Channel="PJSIP/7001-00000001", Cause="0"
            )
            assert len(uploads) == 2, uploads

            # one record per leg
            assert len(store.rows) == 2, store.rows
            assert store.rows[0][3] == 1, store.rows[0]
            assert store.rows[1][3] == 2, store.rows[1]
            assert store.rows[0][4] != store.rows[1][4], store.rows

            # the audit log has one line per leg
            lines = Path(cfg.audit_log).read_text(encoding="utf-8").strip().splitlines()
            assert len(lines) == 2, lines
            first = json.loads(lines[0])
            second = json.loads(lines[1])
            assert first["leg"] == 1, first
            assert second["leg"] == 2, second
            assert first["linkedid"] == "1699999999.7", first
            assert second["linkedid"] == "1699999999.7", second

            # the files of both legs are gone
            assert not (directory / leg1_files.split("r(")[1].split(")")[0]).exists()

    asyncio.run(scenario())
    print("ok  transfer makes two legs")


def test_a_leg_that_is_bridged_again_is_recorded() -> None:
    """The second leg of a call must be recorded, whatever the order of the
    bridge events of Asterisk.

    Asterisk does not always send the events of a transfer in the same
    order: the channel can leave the old bridge **before** it joins the new
    one.  The stop of the previous leg must not stop the recorder of the
    next one - otherwise the second leg of the call is never recorded and
    never uploaded.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="PJSIP/7001", crmid=11)]
            store = RowStore()
            service.store = store  # type: ignore[assignment]

            uploads = []

            def fake_upload(path, meta=None, payload=None, json_body=None):
                uploads.append(Path(path).name)
                return UploadResult(ok=True, result_code=1000, request_id=1)

            service.mango.upload = fake_upload  # type: ignore[assignment]

            def write_files(action) -> None:
                options = action["Options"]
                rx = options.split("r(")[1].split(")")[0]
                tx = options.split("t(")[1].split(")")[0]
                for name, values in ((rx, [1, 2, 3, 4]), (tx, [10, 20, 30, 40])):
                    with wave.open(str(directory / name), "wb") as handle:
                        handle.setnchannels(1)
                        handle.setsampwidth(2)
                        handle.setframerate(8000)
                        handle.writeframes(
                            b"".join(struct.pack("<h", value) for value in values)
                        )

            async def event(**fields) -> None:
                await service.on_event(
                    service.manager, Message({"Event": fields.pop("event"), **fields})
                )
                if service._tasks:
                    await asyncio.gather(
                        *list(service._tasks), return_exceptions=True
                    )

            await event(
                event="Newchannel",
                Channel="PJSIP/7001-00000001",
                CallerIDNum="7001",
                ConnectedLineNum="375291234567",
                Uniqueid="1699999999.7",
                Linkedid="1699999999.7",
            )
            await event(
                event="Newstate", Channel="PJSIP/7001-00000001", ChannelState="4"
            )
            assert len(service.manager.actions) == 1
            write_files(service.manager.actions[0])

            # the first bridge
            await event(
                event="Bridge",
                Bridgestate="Link",
                Channel1="PJSIP/7001-00000001",
                Channel2="SIP/trunk-00000003",
                Uniqueid2="1699999999.3",
            )
            # the bridge ends before the channel is bridged again: this is
            # the order Asterisk sends when the call is transferred
            await event(
                event="Bridge",
                Bridgestate="Unlink",
                Channel1="PJSIP/7001-00000001",
                Channel2="SIP/trunk-00000003",
                Uniqueid2="1699999999.3",
            )
            assert len(uploads) == 1, uploads

            # the channel is bridged again: the second leg must be recorded
            await event(
                event="Bridge",
                Bridgestate="Link",
                Channel1="PJSIP/7001-00000001",
                Channel2="SIP/other-00000004",
                Uniqueid2="1699999999.4",
            )
            actions = service.manager.actions
            monitors = [a for a in actions if a["Action"] == "MixMonitor"]
            assert len(monitors) == 2, actions
            assert "_2-rx.wav" in monitors[1]["Options"], monitors[1]
            write_files(monitors[1])

            # the second bridge ends: the second leg is uploaded
            await event(
                event="Bridge",
                Bridgestate="Unlink",
                Channel1="PJSIP/7001-00000001",
                Channel2="SIP/other-00000004",
                Uniqueid2="1699999999.4",
            )
            assert len(uploads) == 2, uploads

            # one record per leg
            assert len(store.rows) == 2, store.rows
            assert store.rows[0][3] == 1, store.rows[0]
            assert store.rows[1][3] == 2, store.rows[1]

    asyncio.run(scenario())
    print("ok  a leg that is bridged again is recorded")


def test_the_files_of_a_failed_leg_are_removed() -> None:
    """A leg that fails must not leave its files behind.

    The recording directory is on the disk of the PBX: every leftover is a
    megabyte that nobody will ever look at again.
    """

    from mango_recorder.service import CallLeg, CallSession

    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        cfg = _config(directory)
        service = RecorderService(cfg, LOG)

        # the files of Asterisk are there, but the leg never found them
        rx = directory / "mango_11_1699999999.7-rx.wav"
        tx = directory / "mango_11_1699999999.7-tx.wav"
        for path in (rx, tx):
            path.write_bytes(b"RIFF")

        session = CallSession(
            channel="PJSIP/7001-00000001",
            row=object(),
            created_at=datetime.now(timezone.utc),
        )
        leg = CallLeg(index=1, files={"rx": rx.name, "tx": tx.name})
        service._cleanup(session, leg, None)

        assert not rx.exists(), rx
        assert not tx.exists(), tx

    print("ok  the files of a failed leg are removed")


def test_error_keeps_the_body() -> None:
    """The body of the answer is the real reason - it must not be swallowed."""

    from mango_recorder.mango_api import MangoApiError, MangoClient

    class FakeResponse:
        status_code = 401
        ok = False
        text = (
            '{"name":"Unauthorized","message":"You are requesting with an '
            'invalid credential.","code":0,"status":401}'
        )

        def json(self):
            return json.loads(self.text)

    cfg = _config(Path("."))
    client = MangoClient(cfg.mango, LOG)
    try:
        client._json_body(FakeResponse(), "https://app.mango-office.ru/vpbx/x")
    except MangoApiError as exc:
        assert "HTTP 401" in str(exc), str(exc)
        assert "invalid credential" in str(exc), str(exc)
        assert exc.status == 401
        assert "invalid credential" in exc.body
    else:
        raise AssertionError("a 401 must raise MangoApiError")


def test_error_keeps_the_fields() -> None:
    """A 3xxx answer names the parameter that is wrong - keep it."""

    from mango_recorder.mango_api import MangoApiError, MangoClient

    class FakeResponse:
        status_code = 200
        ok = True
        text = '{"result":3100,"fields":{"member_channel":3104,"file":3104}}'

        def json(self):
            return json.loads(self.text)

    cfg = _config(Path("."))
    client = MangoClient(cfg.mango, LOG)
    try:
        client._json_body(FakeResponse(), "https://app.mango-office.ru/vpbx/x")
    except MangoApiError as exc:
        assert "member_channel=3104" in str(exc), str(exc)
        assert "file=3104" in str(exc), str(exc)
        assert exc.code == 3100
    else:
        raise AssertionError("a 3100 must raise MangoApiError")


def test_unauthorized_blocks_the_client() -> None:
    """After a 401 the client waits instead of making the block last longer."""

    from mango_recorder.mango_api import MangoClient

    class FakeResponse:
        status_code = 401
        ok = False
        text = '{"name":"Unauthorized","message":"invalid credential"}'

        def json(self):
            return json.loads(self.text)

    class FakeSession:
        def __init__(self):
            self.calls = 0

        def post(self, *args, **kwargs):
            self.calls += 1
            return FakeResponse()

    cfg = _config(Path("."))
    cfg.mango.unauthorized_block_seconds = 120
    client = MangoClient(cfg.mango, LOG)
    session = FakeSession()
    client.session = session  # type: ignore[assignment]

    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "call.wav"
        wav.write_bytes(b"RIFF0000WAVEfmt ")

        result = client.upload(wav, payload={"user_id": 11})
        assert result.ok is False
        assert result.http_status == 401
        assert "invalid credential" in (result.error or ""), result.error
        assert client.is_blocked() is True
        assert 0 < client.blocked_seconds() <= 120

        # the second attempt does not reach the API at all
        again = client.upload(wav, payload={"user_id": 11})
        assert session.calls == 1, session.calls
        assert "blocking" in (again.error or ""), again.error
    print("ok  the 401 blocks the client")


def test_verdicts() -> None:
    """The doctor tells the three reasons of a 401 apart."""

    from mango_recorder import diagnose

    unauthorized = diagnose.Probe(
        url="https://app.mango-office.ru/vpbx/config/users/request",
        status=401,
        reason="Unauthorized",
        body=(
            '{"name":"Unauthorized","message":"You are requesting with an '
            'invalid credential.","code":0,"status":401}'
        ),
        local_ip="203.0.113.7",
    )
    verdict = diagnose.classify(unauthorized)
    assert verdict.code == "unauthorized", verdict.code
    steps = " ".join(verdict.steps)
    assert "203.0.113.7" in steps, steps
    assert "2 minutes" in steps, steps

    invalid = diagnose.Probe(
        status=200,
        reason="OK",
        body='{"result":3100,"fields":{"member_channel":3104}}',
    )
    verdict = diagnose.classify(invalid)
    assert verdict.code == "invalid_request", verdict.code
    assert "member_channel=3104" in " ".join(verdict.details), verdict.details

    connector = diagnose.Probe(status=200, reason="OK", body='{"result":5201}')
    assert diagnose.classify(connector).code == "connector"

    good = diagnose.Probe(status=200, reason="OK", body='{"result":1000}')
    assert diagnose.classify(good).code == "ok"

    broken = diagnose.Probe(status=0, error="ConnectionRefusedError: refused")
    assert diagnose.classify(broken).code == "transport"


def test_fingerprint_hides_the_secret() -> None:
    """The doctor prints the secrets only as a hash."""

    from mango_recorder import diagnose

    text = diagnose.fingerprint("s3cr3t-value")
    assert "s3cr3t" not in text, text
    assert "sha256:" in text, text
    assert diagnose.fingerprint("") == "(empty)"


def test_doctor_reads_the_env_file() -> None:
    """The doctor finds the secrets and writes its report while it runs."""

    import os

    from mango_recorder.config import mango_config_from_file
    from mango_recorder.diagnose import doctor

    saved = dict(os.environ)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "config.yaml").write_text(
                "mango:\n"
                '  api_key: "${MANGO_API_KEY}"\n'
                '  api_salt: "${MANGO_API_SALT}"\n',
                encoding="utf-8",
            )
            (directory / ".env").write_text(
                "MANGO_API_KEY=test-key\nMANGO_API_SALT=test-salt\n", encoding="utf-8"
            )

            cfg = mango_config_from_file(directory / "config.yaml")
            assert cfg.api_key == "test-key", cfg.api_key
            assert cfg.api_salt == "test-salt", cfg.api_salt

            # the report is written while it happens, not at the very end
            lines = []
            status = doctor(cfg, send=False, write=lines.append)
            assert status == 0
            assert any("MANGO OFFICE API diagnosis" in line for line in lines), lines
            # the secrets never appear in the report
            assert not any("test-key" in line for line in lines), lines

            # without a mango section the environment is used
            (directory / "plain.yaml").write_text(
                "mysql:\n  user: recorder\n", encoding="utf-8"
            )
            os.environ["MANGO_API_KEY"] = "env-key"
            cfg = mango_config_from_file(directory / "plain.yaml")
            assert cfg.api_key == "env-key", cfg.api_key
    finally:
        os.environ.clear()
        os.environ.update(saved)
    print("ok  doctor reads the env file")


def test_ami_command_list() -> None:
    """Asterisk sends ListCommands as one comma separated header."""

    from mango_recorder.service import ami_command_names, mixmonitor_problem

    response = Message(
        {
            "Response": "Success",
            "CommandList": "ListCommands,Originate,MixMonitor,StopMixMonitor,Status",
        }
    )
    names = ami_command_names(response)
    assert "mixmonitor" in names, names
    assert "stopmixmonitor" in names, names
    assert mixmonitor_problem(response) == ""

    # an older Asterisk: the action does not exist yet
    old = Message(
        {
            "Response": "Success",
            "CommandList": "ListCommands,Originate,Status,ShowChannel",
        }
    )
    problem = mixmonitor_problem(old)
    assert "MixMonitor" in problem, problem
    assert "manager show command MixMonitor" in problem, problem

    # no command list at all: the AMI user may not run ListCommands
    denied = Message({"Response": "Error", "Message": "Permission denied"})
    problem = mixmonitor_problem(denied)
    assert "Permission denied" in problem, problem
    assert "not allowed" in problem, problem

    # the old format: one header per command
    old_style = Message(
        {
            "Response": "Success",
            "ActionID": "action/1/2",
            "ListCommands": "List available manager commands.  (Priv: <none>)",
            "MixMonitor": "MixMonitor a channel.  (Priv: system,all)",
            "Originate": "Originate a call.  (Priv: originate,all)",
        }
    )
    names = ami_command_names(old_style)
    assert "mixmonitor" in names, names
    assert "response" not in names, names
    assert "actionid" not in names, names
    assert mixmonitor_problem(old_style) == ""
    print("ok  the AMI command list is parsed")


def test_modern_ami_events() -> None:
    """Asterisk 13+: DialBegin/DialState and BridgeCreate/BridgeEnter.

    The event names of the newer Asterisk versions are different from the
    old ones, and the headers of the dial events too.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="SIP/sev_porno", crmid=22)]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            # the employee dials the peer
            await event(
                Event="Newchannel",
                Channel="SIP/1010-00002066",
                CallerIDNum="78126007007",
                ConnectedLineNum="<unknown>",
                Context="tech_unite",
                Exten="89110840162",
                Uniqueid="1796319272.15219",
                Linkedid="1796319272.15219",
            )
            await event(
                Event="Newchannel",
                Channel="SIP/sev_porno-00002067",
                CallerIDNum="89110840162",
                ConnectedLineNum="78126007007",
                Context="sev_porno_in",
                Exten="s",
                Uniqueid="1796319272.15220",
                Linkedid="1796319272.15219",
            )
            assert "SIP/sev_porno-00002067" in service.sessions, service.sessions

            # DialBegin: Channel -> DestChannel
            await event(
                Event="DialBegin",
                Channel="SIP/1010-00002066",
                DestChannel="SIP/sev_porno-00002067",
                CallerIDNum="8126007007",
                ConnectedLineNum="<unknown>",
                DestCallerIDNum="89110840162",
                DestConnectedLineNum="8126007007",
                DialString="sev_porno/89110840162",
                Uniqueid="1796319272.15219",
            )
            assert service.dial_edges, service.dial_edges
            source, destination, caller, connected, dialstring = service.dial_edges[0]
            assert source == "SIP/1010-00002066", source
            assert destination == "SIP/sev_porno-00002067", destination
            assert connected == "89110840162", connected
            # the number that was dialled
            assert dialstring == "sev_porno/89110840162", dialstring

            # the direction of the peer leg: it was dialled, so it is IN
            session = service.sessions["SIP/sev_porno-00002067"]
            assert session.dial_direction == "IN", session.dial_direction
            assert session.peer == "SIP/1010-00002066", session.peer

            # DialState must not add the same edge again
            await event(
                Event="DialState",
                Channel="SIP/1010-00002066",
                DestChannel="SIP/sev_porno-00002067",
                DialStatus="RINGING",
            )
            assert len(service.dial_edges) == 1, service.dial_edges

            # the bridge: create, both channels enter, both leave
            await event(
                Event="BridgeCreate",
                BridgeUniqueid="e409f898-5b54-48d8-845b-ccbfdd50db64",
                BridgeType="basic",
            )
            await event(
                Event="BridgeEnter",
                BridgeUniqueid="e409f898-5b54-48d8-845b-ccbfdd50db64",
                Channel="SIP/sev_porno-00002067",
                BridgeNumChannels="1",
            )
            await event(
                Event="BridgeEnter",
                BridgeUniqueid="e409f898-5b54-48d8-845b-ccbfdd50db64",
                Channel="SIP/1010-00002066",
                BridgeNumChannels="2",
            )
            await asyncio.sleep(0)  # the recorder is attached in a task
            await event(
                Event="BridgeLeave",
                BridgeUniqueid="e409f898-5b54-48d8-845b-ccbfdd50db64",
                Channel="SIP/1010-00002066",
            )
            await event(
                Event="BridgeLeave",
                BridgeUniqueid="e409f898-5b54-48d8-845b-ccbfdd50db64",
                Channel="SIP/sev_porno-00002067",
            )
            await event(
                Event="BridgeDestroy",
                BridgeUniqueid="e409f898-5b54-48d8-845b-ccbfdd50db64",
            )
            await asyncio.sleep(0)  # the recorder is stopped in a task

            # the peer leg was bridged, so a recorder was attached to it
            actions = service.manager.actions
            assert actions, "no MixMonitor action was sent"
            assert actions[0]["Action"] == "MixMonitor", actions
            assert actions[0]["Channel"] == "SIP/sev_porno-00002067", actions

            # the monitor is stopped with the channel - without it Asterisk
            # answers "No channel specified" and the file is never flushed
            stops = [
                item for item in actions if item["Action"] == "StopMixMonitor"
            ]
            assert stops, actions
            assert stops[0].get("Channel") == "SIP/sev_porno-00002067", stops

    asyncio.run(scenario())
    print("ok  the modern AMI events are understood")


def test_a_leg_is_uploaded_once() -> None:
    """The bridge ends and the channel hangs up: one upload, not two."""

    from mango_recorder.service import CallSession

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            session = CallSession(
                channel="SIP/1010-00000001",
                row=DetectionRow(channel="SIP/1010", crmid=11),
                created_at=datetime(2026, 12, 3, 21, 7, 40, tzinfo=timezone.utc),
            )
            session.files = {"rx": "a.wav", "tx": "b.wav"}
            built = []

            async def fake_wait(sess, leg):
                return [Path("a.wav")]

            def fake_build(sess, leg):
                built.append(leg.index)
                return None

            service._wait_for_files = fake_wait  # type: ignore[assignment]
            service._build_stereo = fake_build  # type: ignore[assignment]

            await service._finalize_leg(session)
            await service._finalize_leg(session)
            assert built == [1], built

    asyncio.run(scenario())
    print("ok  a leg is uploaded once")


def test_channel_matching_by_number() -> None:
    """The table may name a channel by its number only ("1010")."""

    cfg = _config(Path("."))
    table = DetectionTable(cfg, LOG)
    table.rows = [
        DetectionRow(channel="00607", crmid=11, extension="307"),
        DetectionRow(channel="1010", crmid=22, extension="1010"),
    ]

    # the number of the channel is enough
    assert table.match("SIP/1010-00002068").crmid == 22
    assert table.match("PJSIP/00607-00000009").crmid == 11
    assert table.match("Local/1010@detection-00000001").crmid == 22

    # a channel with another number belongs to nobody
    assert table.match("SIP/307-00000001") is None
    assert table.match("SIP/sev_porno-00002069") is None
    print("ok  channel matching by number")


def test_unknown_is_not_a_number() -> None:
    """Asterisk writes "<unknown>" when it does not know the number."""

    from mango_recorder.service import RecorderService

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="SIP/1010", crmid=11)]

            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Newchannel",
                        "Channel": "SIP/1010-00000001",
                        "CallerIDNum": "<unknown>",
                        "ConnectedLineNum": "<unknown>",
                        "Uniqueid": "1699999999.7",
                    }
                ),
            )
            session = service.sessions["SIP/1010-00000001"]
            assert session.caller_id == "", session.caller_id
            assert session.connected_line == "", session.connected_line

    asyncio.run(scenario())
    print("ok  <unknown> is not a number")


def test_the_recorder_is_stopped_while_the_channel_lives() -> None:
    """The recorder is stopped at the hangup request, not at the hangup.

    Asterisk destroys the channel a few milliseconds after the bridge is
    left.  A StopMixMonitor that is sent afterwards is answered with "No
    such channel" and the recording is never flushed.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="SIP/1010", crmid=11)]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            await event(
                Event="Newchannel",
                Channel="SIP/1010-00000001",
                CallerIDNum="1010",
                Uniqueid="1699999999.7",
            )
            await event(
                Event="Newstate",
                Channel="SIP/1010-00000001",
                ChannelState="4",
                ChannelStateDesc="Up",
            )
            await asyncio.sleep(0)
            assert service.manager.actions[-1]["Action"] == "MixMonitor"

            # the channel asks to hang up: this is the last moment in which
            # the recorder can be stopped
            await event(
                Event="SoftHangupRequest",
                Channel="SIP/1010-00000001",
                Cause="16",
            )

            stops = [
                item
                for item in service.manager.actions
                if item["Action"] == "StopMixMonitor"
            ]
            assert len(stops) == 1, service.manager.actions
            assert stops[0]["Channel"] == "SIP/1010-00000001", stops

            # the channel is gone now: nothing is stopped a second time
            await event(
                Event="Hangup",
                Channel="SIP/1010-00000001",
                Cause="16",
            )
            stops = [
                item
                for item in service.manager.actions
                if item["Action"] == "StopMixMonitor"
            ]
            assert len(stops) == 1, service.manager.actions
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

    asyncio.run(scenario())
    print("ok  the recorder is stopped while the channel lives")


def test_the_recorder_is_stopped_when_the_far_end_hangs_up() -> None:
    """The peer hangs up: our channel dies in the same moment.

    The recorder is stopped then - it is the earliest moment at which the
    channel is still alive.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="SIP/1010", crmid=11)]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            await event(
                Event="Newchannel",
                Channel="SIP/1010-00000001",
                CallerIDNum="1010",
                Uniqueid="1699999999.7",
                Linkedid="1699999999.7",
            )
            await event(
                Event="Newstate",
                Channel="SIP/1010-00000001",
                ChannelState="4",
            )
            await asyncio.sleep(0)
            assert service.manager.actions[-1]["Action"] == "MixMonitor"

            # the far end of the call asks to hang up
            await event(
                Event="HangupRequest",
                Channel="SIP/sev_porno-00000002",
                Cause="16",
                Linkedid="1699999999.7",
            )

            stops = [
                item
                for item in service.manager.actions
                if item["Action"] == "StopMixMonitor"
            ]
            assert len(stops) == 1, service.manager.actions
            assert stops[0]["Channel"] == "SIP/1010-00000001", stops

    asyncio.run(scenario())
    print("ok  the recorder is stopped when the far end hangs up")


def test_the_files_are_written_into_the_recording_directory() -> None:
    """Asterisk gets the full path of the files.

    A relative name lands in the monitored directory of the PBX, which is
    not always the directory of the recorder.  With the full path the
    recorder writes and looks in the same place.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recorder = root / "recorder"
            recorder.mkdir()

            cfg = _config(recorder)
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="SIP/1010", crmid=11)]

            uploads = []

            def fake_upload(path, meta=None, payload=None, json_body=None):
                uploads.append(Path(path))
                return UploadResult(ok=True, result_code=1000, request_id=1)

            service.mango.upload = fake_upload  # type: ignore[assignment]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            await event(
                Event="Newchannel",
                Channel="SIP/1010-00000001",
                CallerIDNum="1010",
                Uniqueid="1699999999.7",
            )
            await event(
                Event="Newstate",
                Channel="SIP/1010-00000001",
                ChannelState="4",
            )
            await asyncio.sleep(0)

            action = service.manager.actions[-1]
            assert action["Action"] == "MixMonitor", action
            names = re.findall(r"[rt]\(([^)]*)\)", action["Options"])
            assert len(names) == 2, action["Options"]
            for name in names:
                # the full path, inside the directory of the recorder
                assert str(recorder) in name, name
                assert Path(name).is_absolute(), name

            def write_mono(path: Path, values) -> None:
                with wave.open(str(path), "wb") as handle:
                    handle.setnchannels(1)
                    handle.setsampwidth(2)
                    handle.setframerate(8000)
                    handle.writeframes(
                        b"".join(struct.pack("<h", value) for value in values)
                    )

            write_mono(Path(names[0]), [1, 2, 3, 4])
            write_mono(Path(names[1]), [10, 20, 30, 40])

            await event(
                Event="SoftHangupRequest",
                Channel="SIP/1010-00000001",
                Cause="16",
            )
            await event(
                Event="Hangup",
                Channel="SIP/1010-00000001",
                Cause="16",
            )
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

            assert len(uploads) == 1, uploads
            assert uploads[0].parent == recorder, uploads[0]

    asyncio.run(scenario())
    print("ok  the files are written into the recording directory")


def test_the_monitored_directory_is_only_read_when_it_is_configured() -> None:
    """The recorder looks only where it was told to look."""

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        recorder = root / "recorder"
        recorder.mkdir()
        monitor = root / "monitor"
        monitor.mkdir()

        conf = root / "asterisk.conf"
        conf.write_text(
            "[directories]\n"
            f"monitored => {monitor}\n",
            encoding="utf-8",
        )

        # without a path to an asterisk.conf the monitored directory is
        # unknown - and the recorder does not go looking for one
        cfg = _config(recorder)
        service = RecorderService(cfg, LOG)
        service._check_directories()
        assert service.monitored_dir == "", service.monitored_dir
        assert service._recording_dirs() == [recorder], service._recording_dirs()

        # with a path it is read
        cfg = _config(recorder)
        cfg.recording.asterisk_conf = str(conf)
        service = RecorderService(cfg, LOG)
        service._check_directories()
        assert service.monitored_dir == str(monitor), service.monitored_dir
        assert recorder in service._recording_dirs()
        assert monitor in service._recording_dirs()

    print("ok  the monitored directory is only read when it is configured")


def test_the_monitored_directory_is_read_from_asterisk_conf() -> None:
    """The recorder reads the monitored directory of the PBX."""

    from mango_recorder.service import asterisk_monitored_dir

    with tempfile.TemporaryDirectory() as tmp:
        conf = Path(tmp) / "asterisk.conf"
        conf.write_text(
            "; the comment\n"
            "[directories]\n"
            "astetcdir => /var/lib/asterisk\n"
            "monitored => /var/spool/asterisk/monitor\n"
            "\n"
            "[options]\n"
            "verbose = 3\n",
            encoding="utf-8",
        )
        assert asterisk_monitored_dir(str(conf)) == "/var/spool/asterisk/monitor"

        other = Path(tmp) / "other.conf"
        other.write_text("[directories]\nmonitored=/srv/monitor\n", encoding="utf-8")
        assert asterisk_monitored_dir(str(other)) == "/srv/monitor"

        empty = Path(tmp) / "empty.conf"
        empty.write_text("[options]\nverbose = 3\n", encoding="utf-8")
        assert asterisk_monitored_dir(str(empty)) == ""
        assert asterisk_monitored_dir(str(Path(tmp) / "missing.conf")) == ""
        assert asterisk_monitored_dir("") == ""
    print("ok  the monitored directory is read from asterisk.conf")


def test_the_recorder_is_stopped_by_its_own_id() -> None:
    """The channel may carry more than one MixMonitor.

    The dialplan can run a MixMonitor of its own (the files then land in
    a subdirectory of the monitored directory).  Asterisk knows every
    recorder under its own id, so the recorder asks for that id and stops
    exactly its own recorder.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="SIP/1010", crmid=11)]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            await event(
                Event="Newchannel",
                Channel="SIP/1010-00000001",
                CallerIDNum="1010",
                Uniqueid="1699999999.7",
            )
            await event(
                Event="Newstate",
                Channel="SIP/1010-00000001",
                ChannelState="4",
            )

            start = service.manager.actions[0]
            assert start["Action"] == "MixMonitor", start
            assert "i(MANGO_MIXMONITOR_ID)" in start["Options"], start

            await event(
                Event="SoftHangupRequest",
                Channel="SIP/1010-00000001",
                Cause="16",
            )

            stop = service.manager.actions[1]
            assert stop["Action"] == "StopMixMonitor", stop
            # the id of the recorder, not the uniqueid of the channel
            assert stop["MixMonitorID"] == "0x55f1a2b3c4d5", stop
            assert stop["MixMonitorID"] != "1699999999.7", stop

    asyncio.run(scenario())
    print("ok  the recorder is stopped by its own id")


def test_a_call_without_files_is_stored_in_the_calls_table() -> None:
    """The calls table shows every detected call.

    A call whose recording cannot be found must not disappear: the row
    says what went wrong.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="SIP/1010", crmid=11)]

            class FakeStore:
                def __init__(self):
                    self.rows = []
                    self.finished = []

                def create(self, session, meta, json_body, wav_file, status="pending", leg=None):
                    self.rows.append((session.channel, wav_file, status))
                    return 7

                def finish(self, call_id, result=None, error=""):
                    self.finished.append((call_id, error))

            store = FakeStore()
            service.store = store  # type: ignore[assignment]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            await event(
                Event="Newchannel",
                Channel="SIP/1010-00000001",
                CallerIDNum="1010",
                Uniqueid="1699999999.7",
            )
            await event(
                Event="Newstate",
                Channel="SIP/1010-00000001",
                ChannelState="4",
            )
            await asyncio.sleep(0)

            # the files never arrive
            await event(
                Event="Hangup",
                Channel="SIP/1010-00000001",
                Cause="16",
            )
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

            assert len(store.rows) == 1, store.rows
            channel, wav_file, status = store.rows[0]
            assert channel == "SIP/1010-00000001", store.rows
            assert status == "pending", store.rows
            assert wav_file.endswith(".wav"), store.rows
            # the row says that the files were not found
            assert store.finished, store.finished
            assert "not found" in store.finished[0][1], store.finished

    asyncio.run(scenario())
    print("ok  a call without files is stored in the calls table")


class SlowManager(FakeManager):
    """A manager whose answer takes a moment.

    It reproduces what Panoramisk does: every event is handled in its own
    task, so the Hangup event of the channel is processed while the
    HangupRequest handler is still waiting for the answer of Asterisk.
    """

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()

    async def send_action(self, action):
        self.actions.append(dict(action))
        if action.get("Action") == "MixMonitor":
            return Message(
                {
                    "Response": "Success",
                    "Message": "Started monitoring",
                    "MixMonitorID": "0x55f1a2b3c4d5",
                }
            )
        await self.release.wait()
        return Message({"Response": "Success", "Message": "Stopped"})


class LogCollector(logging.Handler):
    """Keeps the log records of a test."""

    def __init__(self) -> None:
        super().__init__()
        self.records: List[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def messages(self) -> List[str]:
        return [record.getMessage() for record in self.records]


class ColumnConnection(FakeConnection):
    """A connection that answers SHOW COLUMNS with a list of columns."""

    def __init__(self, columns, rows=None):
        super().__init__(rows)
        self.columns = columns

    def cursor(self):
        connection = self

        class Cursor(FakeCursor):
            def execute(self, sql, args=()):
                FakeCursor.execute(self, sql, args)
                if sql.strip().upper().startswith("SHOW COLUMNS"):
                    self.connection.result = [
                        {"Field": name} for name in connection.columns
                    ]
                else:
                    self.connection.result = connection.rows

        return Cursor(self)


def test_the_options_of_mixmonitor_have_no_commas() -> None:
    """Asterisk splits the arguments of MixMonitor at every comma.

    ``manager_mixmonitor`` builds ``file,options,command`` and
    ``mixmonitor_exec`` cuts that string into three parts at every comma
    that is not inside brackets.  With ``r(a),t(b),i(VAR)`` the application
    would see ``r(a)`` as its options, ``t(b)`` as its *command* and would
    lose the id of the recorder: the transmit file would never be written
    and Asterisk would not answer with a MixMonitorID.
    """

    from mango_recorder.service import _split_options

    assert _split_options("b,S") == ["b", "S"]
    assert _split_options("b, S , p") == ["b", "S", "p"]
    # a comma inside an argument belongs to the argument
    assert _split_options("m(1111@default,2222@default)") == [
        "m(1111@default,2222@default)"
    ]
    assert _split_options("") == []

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            cfg.recording.mixmonitor_options = "b,S"
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="SIP/1010", crmid=11)]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            await event(
                Event="Newchannel",
                Channel="SIP/1010-00000001",
                CallerIDNum="1010",
                Uniqueid="1699999999.7",
            )
            await event(
                Event="Newstate",
                Channel="SIP/1010-00000001",
                ChannelState="4",
            )
            await asyncio.sleep(0)

            action = service.manager.actions[-1]
            assert action["Action"] == "MixMonitor", action
            options = action["Options"]
            # no comma: Asterisk would cut the options off there
            assert "," not in options, options
            # every option is there
            assert "r(" in options, options
            assert "t(" in options, options
            assert "i(MANGO_MIXMONITOR_ID)" in options, options
            assert "b" in options and "S" in options, options

    asyncio.run(scenario())
    print("ok  the options of mixmonitor have no commas")


def test_a_channel_with_a_hex_id_is_detected() -> None:
    """Asterisk names a channel "SIP/1010-0000363c" - the id is hex.

    A suffix of digits only would hide every channel whose id ends with a
    letter (a-f): about two of every five calls.
    """

    from mango_recorder.detection import base_channel, channel_number

    assert base_channel("SIP/1010-0000363c") == "SIP/1010"
    assert base_channel("SIP/sev_porno-0000363b") == "SIP/sev_porno"
    assert base_channel("SIP/1010-00002080") == "SIP/1010"
    assert base_channel("SIP/00607-00000009") == "SIP/00607"
    assert base_channel("SIP/1010") == "SIP/1010"
    assert base_channel("00607") == "00607"

    assert channel_number("SIP/1010-0000363c") == "1010"
    assert channel_number("SIP/00607-0000363c") == "00607"

    cfg = _config(Path("."))
    table = DetectionTable(cfg, LOG)
    table.rows = [
        DetectionRow(channel="00607", crmid=406797983, extension="307"),
        DetectionRow(channel="1010", crmid=406797983, extension="307"),
    ]
    assert table.match("SIP/1010-0000363c") is not None
    assert table.match("SIP/00607-0000363c") is not None
    assert table.match("SIP/sev_porno-0000363b") is None
    print("ok  a channel with a hex id is detected")


def test_an_inbound_call_through_a_named_peer_is_in() -> None:
    """A named peer (SIP/sev_porno) carries the calls in and out.

    The peer that received the call from the network is the origin of the
    extension, but it is not an internal extension: the direction is decided
    by the role of the described channel in the Dial event - it was called,
    so the call comes in.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            cfg.detection.extension_number_ranges = ("101-599",)
            cfg.detection.peer_number_ranges = ("00401-00999",)
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [
                DetectionRow(channel="1010", crmid=406797983, extension="307")
            ]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            # the peer receives the call from the network
            await event(
                Event="Newchannel",
                Channel="SIP/sev_porno-0000363b",
                CallerIDNum="89110840162",
                Context="sev_porno_in",
                Uniqueid="1796400063.25626",
            )
            # the employee that is called
            await event(
                Event="Newchannel",
                Channel="SIP/1010-0000363c",
                CallerIDNum="78126007007",
                Context="tech_unite",
                Uniqueid="1796400063.25627",
            )
            # the peer dials into the extension
            await event(
                Event="DialBegin",
                Source="SIP/sev_porno-0000363b",
                Destination="SIP/1010-0000363c",
                CallerIDNum="89110840162",
                ConnectedLineNum="<unknown>",
                DialStatus="<unknown>",
            )

            assert "SIP/1010-0000363c" in service.sessions, list(service.sessions)
            session = service.sessions["SIP/1010-0000363c"]
            direction, source = service._resolve_direction(session)
            assert direction == "IN", (direction, source)

            from_number, to_number = service._resolve_numbers(session)
            assert from_number == "89110840162", from_number
            assert to_number == "1010", to_number

    asyncio.run(scenario())
    print("ok  an inbound call through a named peer is IN")


def test_the_session_survives_a_hangup_during_the_stop() -> None:
    """The Hangup event arrives while the recorder is being stopped.

    Panoramisk handles every event in its own task.  The Hangup event takes
    the session out of the dict while the HangupRequest handler is still
    waiting for the answer of Asterisk - iterating over the dict itself
    would end in "dictionary changed size during iteration".
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            service.manager = SlowManager()
            service.table.rows = [DetectionRow(channel="SIP/1010", crmid=11)]

            collector = LogCollector()
            LOG.addHandler(collector)
            try:
                async def event(**headers):
                    await service.on_event(service.manager, Message(headers))

                await event(
                    Event="Newchannel",
                    Channel="SIP/1010-00000001",
                    CallerIDNum="1010",
                    Uniqueid="1699999999.7",
                    Linkedid="1699999999.7",
                )
                await event(
                    Event="Newstate",
                    Channel="SIP/1010-00000001",
                    ChannelState="4",
                )
                await asyncio.sleep(0)

                # the far end hangs up: the recorder is stopped, and the
                # answer of Asterisk takes a moment
                pending = asyncio.ensure_future(
                    service.on_event(
                        service.manager,
                        Message(
                            {
                                "Event": "HangupRequest",
                                "Channel": "SIP/sev_porno-00000002",
                                "Cause": "16",
                                "Linkedid": "1699999999.7",
                            }
                        ),
                    )
                )
                await asyncio.sleep(0)

                # meanwhile the channel is gone
                await event(
                    Event="Hangup",
                    Channel="SIP/1010-00000001",
                    Cause="16",
                )

                service.manager.release.set()
                await pending
                if service._tasks:
                    await asyncio.gather(*list(service._tasks), return_exceptions=True)
            finally:
                LOG.removeHandler(collector)

            broken = [
                text for text in collector.messages() if "unhandled error" in text
            ]
            assert not broken, broken
            stops = [
                item
                for item in service.manager.actions
                if item["Action"] == "StopMixMonitor"
            ]
            assert stops, service.manager.actions
            assert stops[0]["Channel"] == "SIP/1010-00000001", stops

    asyncio.run(scenario())
    print("ok  the session survives a hangup during the stop")


def test_the_stop_never_uses_an_empty_monitor_id() -> None:
    """An empty MixMonitorID would stop the first MixMonitor of the channel.

    That may be the one of the dialplan.  When the id of our recorder is
    unknown, the uniqueid of the channel is sent - and when that is unknown
    too, no action is sent at all.
    """

    class NoIdManager(FakeManager):
        async def send_action(self, action):
            self.actions.append(dict(action))
            if action.get("Action") == "MixMonitor":
                # this Asterisk does not answer with the id of the recorder
                return Message(
                    {"Response": "Success", "Message": "Started monitoring"}
                )
            return Message({"Response": "Success", "Message": "Stopped"})

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            service.manager = NoIdManager()
            service.table.rows = [DetectionRow(channel="SIP/1010", crmid=11)]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            await event(
                Event="Newchannel",
                Channel="SIP/1010-00000001",
                CallerIDNum="1010",
                Uniqueid="1699999999.7",
            )
            await event(
                Event="Newstate",
                Channel="SIP/1010-00000001",
                ChannelState="4",
            )
            await asyncio.sleep(0)
            await event(
                Event="SoftHangupRequest",
                Channel="SIP/1010-00000001",
                Cause="16",
            )

            stops = [
                item
                for item in service.manager.actions
                if item["Action"] == "StopMixMonitor"
            ]
            assert len(stops) == 1, service.manager.actions
            # the uniqueid is the fallback - never an empty id
            assert stops[0]["MixMonitorID"] == "1699999999.7", stops

            # a channel without a uniqueid: no action at all
            service.manager = NoIdManager()
            service.sessions.clear()
            await event(
                Event="Newchannel",
                Channel="SIP/1010-00000002",
                CallerIDNum="1010",
            )
            await event(
                Event="Newstate",
                Channel="SIP/1010-00000002",
                ChannelState="4",
            )
            await asyncio.sleep(0)
            await event(
                Event="SoftHangupRequest",
                Channel="SIP/1010-00000002",
                Cause="16",
            )
            stops = [
                item
                for item in service.manager.actions
                if item["Action"] == "StopMixMonitor"
            ]
            assert not stops, service.manager.actions

    asyncio.run(scenario())
    print("ok  the stop never uses an empty monitor id")


def test_a_wav_file_is_only_read_when_asterisk_closed_it() -> None:
    """Asterisk fills the sizes of the WAV header in when it closes the file.

    A file that is read too early has a data length of 0 and looks like an
    empty recording.
    """

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "call.wav"
        with wave.open(str(path), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(8000)
            handle.writeframes(b"\x00\x01" * 100)

        assert audio.wav_is_complete(path)

        # the header of a file that Asterisk has not closed yet
        raw = bytearray(path.read_bytes())
        raw[40:44] = (0).to_bytes(4, "little")
        path.write_bytes(bytes(raw))
        assert not audio.wav_is_complete(path)

        # a raw file (the D option) cannot be checked this way
        raw_file = Path(tmp) / "call.raw"
        raw_file.write_bytes(b"\x00\x01" * 100)
        assert audio.wav_is_complete(raw_file)

        # a file that does not exist
        assert not audio.wav_is_complete(Path(tmp) / "nothing.wav")
    print("ok  a wav file is only read when Asterisk closed it")


def test_the_calls_table_is_written_with_the_columns_it_has() -> None:
    """A calls table of an older version keeps working.

    Only the columns that the table really has are written - otherwise the
    INSERT fails with "Unknown column" and no call is stored at all.
    """

    from mango_recorder.calls import CallStore
    from mango_recorder.mango_api import CallMeta

    class Row:
        crmid = 11
        member_id = None

    class Session:
        channel = "SIP/1010-00000001"
        uniqueid = "1699999999.7"
        linkedid = "1699999999.8"
        row = Row()
        created_at = datetime(2026, 12, 1, 21, 39, 58, tzinfo=timezone.utc)
        started_at = None
        stopped_at = None
        leg = 1
        direction_source = "ami:origin:internal"

    cfg = _config(Path("."))
    cfg.calls.enabled = True
    connection = ColumnConnection(["channel", "crmid", "status", "wav_file"])
    store = CallStore(cfg, LOG, connect=lambda: connection)
    assert store.check() is True

    meta = CallMeta(
        crmid=11,
        direction="OUT",
        from_number="1010",
        to_number="375291234567",
        created=Session.created_at,
        member_channel=-1,
    )
    call_id = store.create(Session(), meta, "{}", "mango_11_x.wav")
    assert call_id == 42, call_id

    insert = [s for s in connection.statements if s[0].upper().startswith("INSERT")]
    assert len(insert) == 1, connection.statements
    sql = insert[0][0]
    assert "`leg`" not in sql, sql
    assert "`linkedid`" not in sql, sql
    assert "`status`" in sql and "`wav_file`" in sql, sql
    assert sql.count("%s") == 4, sql
    assert store.missing_columns(), store.missing_columns()
    print("ok  the calls table is written with the columns it has")


def test_the_calls_table_write_test() -> None:
    """--check writes a row, reads it back and removes it again."""

    from mango_recorder.calls import CallStore

    cfg = _config(Path("."))
    cfg.calls.enabled = True
    connection = ColumnConnection(
        ["id", "channel", "crmid", "status"],
        rows=[{"id": 42, "channel": "self-test"}],
    )
    store = CallStore(cfg, LOG, connect=lambda: connection)

    ok, message = store.self_test()
    assert ok, message
    inserts = [s for s in connection.statements if s[0].upper().startswith("INSERT")]
    deletes = [s for s in connection.statements if s[0].upper().startswith("DELETE")]
    assert len(inserts) == 1, connection.statements
    assert len(deletes) == 1, connection.statements
    print("ok  the calls table write test")


class TeardownManager(FakeManager):
    """A manager whose answer takes a moment, like Asterisk.

    Panoramisk handles every event in its own task: the Hangup event of the
    channel is processed while the HangupRequest handler is still waiting
    for the answer of Asterisk.  That is the order of a real teardown.
    """

    async def send_action(self, action):
        self.actions.append(dict(action))
        if action.get("Action") == "MixMonitor":
            return Message(
                {
                    "Response": "Success",
                    "Message": "Started monitoring",
                    "MixMonitorID": "0x55f1a2b3c4d5",
                }
            )
        await asyncio.sleep(0.005)
        return Message({"Response": "Error", "Message": "No such channel"})


class RowStore:
    """Records the rows that are written into the calls table."""

    def __init__(self) -> None:
        self.rows: List[tuple] = []
        self.finished: List[tuple] = []
        self.skipped: List[tuple] = []

    def create(self, session, meta, json_body, wav_file, status="pending", leg=None):
        self.rows.append(
            (session.channel, wav_file, status, leg.index if leg else None)
        )
        return len(self.rows)

    def finish(self, call_id, result=None, error=""):
        self.finished.append((call_id, error))

    def mark_skipped(self, call_id, reason):
        self.skipped.append((call_id, reason))


# The events of an outbound call: the extension 1010 calls the peer
# SIP/sev_porno, the call is answered and both legs are bridged.
OUTBOUND_CALL = [
    dict(Event="Newchannel", Channel="SIP/1010-00002080", CallerIDNum="78126007007",
         ConnectedLineNum="<unknown>", Uniqueid="1796327280.15258",
         Linkedid="1796327280.15258", Context="tech_unite"),
    dict(Event="Newstate", Channel="SIP/1010-00002080", ChannelState="4",
         CallerIDNum="78126007007", ConnectedLineNum="<unknown>",
         Uniqueid="1796327280.15258", Linkedid="1796327280.15258"),
    dict(Event="Newchannel", Channel="SIP/sev_porno-00002081", CallerIDNum="<unknown>",
         ConnectedLineNum="<unknown>", Uniqueid="1796327280.15259",
         Linkedid="1796327280.15258", Context="sev_porno_in"),
    dict(Event="DialBegin", Channel="SIP/1010-00002080",
         DestChannel="SIP/sev_porno-00002081", CallerIDNum="8126007007",
         ConnectedLineNum="89110840162", Uniqueid="1796327280.15259",
         Linkedid="1796327280.15258"),
    dict(Event="Newstate", Channel="SIP/sev_porno-00002081", ChannelState="6",
         CallerIDNum="89110840162", ConnectedLineNum="8126007007",
         Uniqueid="1796327280.15259", Linkedid="1796327280.15258"),
    dict(Event="DialEnd", Channel="SIP/1010-00002080",
         DestChannel="SIP/sev_porno-00002081", CallerIDNum="8126007007",
         ConnectedLineNum="89110840162", Uniqueid="1796327280.15259",
         Linkedid="1796327280.15258", DialStatus="ANSWER"),
    dict(Event="Newstate", Channel="SIP/1010-00002080", ChannelState="6",
         CallerIDNum="78126007007", ConnectedLineNum="<unknown>",
         Uniqueid="1796327280.15258", Linkedid="1796327280.15258"),
    dict(Event="BridgeCreate", Uniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec",
         BridgeUniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec"),
    dict(Event="BridgeEnter", Channel="SIP/sev_porno-00002081", ChannelState="6",
         CallerIDNum="89110840162", ConnectedLineNum="8126007007",
         Uniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec",
         Linkedid="1796327280.15258",
         BridgeUniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec"),
    dict(Event="BridgeEnter", Channel="SIP/1010-00002080", ChannelState="6",
         CallerIDNum="78126007007", ConnectedLineNum="<unknown>",
         Uniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec",
         Linkedid="1796327280.15258",
         BridgeUniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec"),
]

# The teardown of the call: the callee hangs up first.
CALLEE_HANGS_UP = [
    dict(Event="HangupRequest", Channel="SIP/sev_porno-00002081", Cause="16",
         CallerIDNum="89110840162", ConnectedLineNum="8126007007",
         Uniqueid="1796327280.15259", Linkedid="1796327280.15258"),
    dict(Event="BridgeLeave", Channel="SIP/sev_porno-00002081",
         Uniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec",
         Linkedid="1796327280.15258",
         BridgeUniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec"),
    dict(Event="Hangup", Channel="SIP/sev_porno-00002081", Cause="16",
         Uniqueid="1796327280.15259", Linkedid="1796327280.15258"),
    dict(Event="BridgeLeave", Channel="SIP/1010-00002080",
         Uniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec",
         Linkedid="1796327280.15258",
         BridgeUniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec"),
    dict(Event="BridgeDestroy", Uniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec",
         BridgeUniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec"),
    dict(Event="SoftHangupRequest", Channel="SIP/1010-00002080", Cause="16",
         Uniqueid="1796327280.15258", Linkedid="1796327280.15258"),
    dict(Event="Hangup", Channel="SIP/1010-00002080", Cause="16",
         Uniqueid="1796327280.15258", Linkedid="1796327280.15258"),
]

# The teardown of the call: our channel (the caller) hangs up first.
CALLER_HANGS_UP = [
    dict(Event="HangupRequest", Channel="SIP/1010-00002080", Cause="16",
         CallerIDNum="78126007007", ConnectedLineNum="<unknown>",
         Uniqueid="1796327280.15258", Linkedid="1796327280.15258"),
    dict(Event="BridgeLeave", Channel="SIP/1010-00002080",
         Uniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec",
         Linkedid="1796327280.15258",
         BridgeUniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec"),
    dict(Event="SoftHangupRequest", Channel="SIP/1010-00002080", Cause="16",
         Uniqueid="1796327280.15258", Linkedid="1796327280.15258"),
    dict(Event="Hangup", Channel="SIP/1010-00002080", Cause="16",
         Uniqueid="1796327280.15258", Linkedid="1796327280.15258"),
    dict(Event="BridgeLeave", Channel="SIP/sev_porno-00002081",
         Uniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec",
         Linkedid="1796327280.15258",
         BridgeUniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec"),
    dict(Event="BridgeDestroy", Uniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec",
         BridgeUniqueid="726f23ab-1fd5-498f-9338-02e94c2ce1ec"),
    dict(Event="Hangup", Channel="SIP/sev_porno-00002081", Cause="16",
         Uniqueid="1796327280.15259", Linkedid="1796327280.15258"),
]


async def _replay_outbound_call(teardown, directory: Path):
    """Replay an outbound call and return the rows of the calls table.

    Every event is handled in its own task, the way Panoramisk does it.
    """

    cfg = _config(directory)
    service = RecorderService(cfg, LOG)
    service.manager = TeardownManager()
    service.table.rows = [DetectionRow(channel="1010", crmid=406797983, extension="307")]
    store = RowStore()
    service.store = store  # type: ignore[assignment]

    async def event(**headers):
        await service.on_event(service.manager, Message(headers))

    for headers in OUTBOUND_CALL:
        asyncio.ensure_future(event(**headers))
    await asyncio.sleep(0.1)

    for headers in teardown:
        asyncio.ensure_future(event(**headers))
        await asyncio.sleep(0.002)

    await asyncio.sleep(0.1)
    if service._tasks:
        await asyncio.gather(*list(service._tasks), return_exceptions=True)
    return store


def test_the_call_is_stored_whatever_hangs_up_first() -> None:
    """The row of a call does not depend on the order of the teardown.

    When the callee hangs up, the far end is gone before our channel is
    destroyed; when the caller hangs up, it is the other way round.  Both
    calls have to show up in the calls table, with one row each.
    """

    for label, teardown in (
        ("the callee hangs up", CALLEE_HANGS_UP),
        ("the caller hangs up", CALLER_HANGS_UP),
    ):
        with tempfile.TemporaryDirectory() as tmp:
            store = asyncio.run(_replay_outbound_call(teardown, Path(tmp)))
            assert len(store.rows) == 1, (label, store.rows)
            channel, _wav, _status, leg = store.rows[0]
            assert channel == "SIP/1010-00002080", (label, store.rows)
            assert leg == 1, (label, store.rows)
    print("ok  the call is stored whatever hangs up first")


def test_the_far_end_hangup_writes_the_row_of_the_call() -> None:
    """The callee hangs up and our channel is never destroyed.

    The row of the call is written when the far end hangs up: the call
    must not depend on a Hangup event that may never arrive.
    """

    with tempfile.TemporaryDirectory() as tmp:
        store = asyncio.run(
            _replay_outbound_call(CALLEE_HANGS_UP[:1], Path(tmp))
        )
        assert len(store.rows) == 1, store.rows
        assert store.rows[0][0] == "SIP/1010-00002080", store.rows
    print("ok  the far end hangup writes the row of the call")


def test_a_call_that_starts_while_another_one_ends_is_detected() -> None:
    """A new call must be detected even when another call ends at the time.

    Every AMI event is handled in its own task: the Newchannel handler adds
    its session to the dict of the sessions while the handler of the Hangup
    event takes a session out of it.  Iterating over the dict itself would
    end in "dictionary changed size during iteration" - and the new call
    would never be detected, so it would never be recorded.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="1010", crmid=11)]

            class FakeSession:
                channel = "SIP/1010-00000009"
                peer = None

            # another task detects a call in the same moment
            def local_peer(channel):
                service.sessions["SIP/1010-00000010"] = FakeSession()
                return None

            service._local_peer = local_peer  # type: ignore[assignment]
            service.sessions["SIP/1010-00000009"] = FakeSession()

            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Newchannel",
                        "Channel": "SIP/1010-00000011",
                        "CallerIDNum": "1010",
                        "Uniqueid": "1699999999.7",
                    }
                ),
            )
            assert "SIP/1010-00000011" in service.sessions, service.sessions

    asyncio.run(scenario())
    print("ok  a call that starts while another one ends is detected")


def test_the_row_is_written_when_the_direction_cannot_be_resolved() -> None:
    """A call that cannot be classified is stored all the same.

    The direction of a call is a warning, not a lost call: the row of the
    call has to be written even when the direction cannot be found.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="1010", crmid=11)]
            store = RowStore()
            service.store = store  # type: ignore[assignment]

            def broken_direction(session):
                raise RuntimeError("the direction is not known")

            service._resolve_direction = broken_direction  # type: ignore[assignment]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            await event(
                Event="Newchannel",
                Channel="SIP/1010-00000001",
                CallerIDNum="1010",
                Uniqueid="1699999999.7",
            )
            await event(
                Event="Newstate", Channel="SIP/1010-00000001", ChannelState="4"
            )
            await asyncio.sleep(0)
            await event(
                Event="Hangup", Channel="SIP/1010-00000001", Cause="16"
            )
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

            assert len(store.rows) == 1, store.rows
            assert store.rows[0][0] == "SIP/1010-00000001", store.rows

    asyncio.run(scenario())
    print("ok  the row is written when the direction cannot be resolved")


def test_the_cdr_event_closes_a_call_whose_hangup_was_lost() -> None:
    """The CDR is the last event of a call.

    It closes the leg whose Hangup event was lost, so that the call shows
    up in the calls table all the same.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="1010", crmid=11)]
            store = RowStore()
            service.store = store  # type: ignore[assignment]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            await event(
                Event="Newchannel",
                Channel="SIP/1010-00000001",
                CallerIDNum="1010",
                Uniqueid="1699999999.7",
            )
            await event(
                Event="Newstate", Channel="SIP/1010-00000001", ChannelState="4"
            )
            await asyncio.sleep(0)

            # the Hangup event never arrives, only the CDR
            await event(
                Event="Cdr",
                Channel="SIP/1010-00000001",
                Uniqueid="1699999999.7",
            )
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

            assert len(store.rows) == 1, store.rows
            assert store.rows[0][0] == "SIP/1010-00000001", store.rows

    asyncio.run(scenario())
    print("ok  the CDR event closes a call whose hangup was lost")


def test_a_call_between_two_extensions_is_skipped() -> None:
    """An internal call is not a customer call: it is not stored at all.

    The extension 00993 calls the extension 307: the call lands on the peer
    00607, which belongs to the extension 307.  The number that was dialled
    is the one of our own extensions, so the call is internal - it is never
    uploaded and it does not belong into the calls table.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [
                DetectionRow(channel="00607", crmid=406797983, extension="307"),
                DetectionRow(channel="1010", crmid=406797983, extension="307"),
            ]
            store = RowStore()
            service.store = store  # type: ignore[assignment]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            # the extension 00993 calls the extension 307
            await event(
                Event="Newchannel",
                Channel="SIP/00993-00003370",
                CallerIDNum="78126454050",
                Uniqueid="1796821039.24873",
                Linkedid="1796821039.24873",
            )
            await event(
                Event="Newchannel",
                Channel="SIP/00607-00003371",
                CallerIDNum="74955892709",
                Uniqueid="1796821039.24874",
                Linkedid="1796821039.24873",
            )
            await event(
                Event="DialBegin",
                Channel="SIP/00993-00003370",
                DestChannel="SIP/00607-00003371",
                CallerIDNum="78126454050",
                DestCallerIDNum="74955892709",
                DialString="00607/307",
            )
            await event(
                Event="Hangup",
                Channel="SIP/00607-00003371",
                Cause="16",
            )
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

            # nothing was uploaded, the call is tracked in the calls table
            assert len(store.rows) == 1, store.rows
            assert store.rows[0][2] == "skipped", store.rows
            # nothing was stored and nothing was uploaded
            assert store.skipped, store.skipped

            audit = Path(cfg.audit_log).read_text(encoding="utf-8").strip()
            record = json.loads(audit)
            assert record["skipped"] is True, record
            assert "internal call" in record["skip_reason"], record
            assert record["direction"] == "IN", record
            assert record["to"] == "307", record

    asyncio.run(scenario())
    print("ok  a call between two extensions is skipped")


def test_a_call_to_an_access_code_is_skipped() -> None:
    """The access code of a peer belongs to the extension behind it.

    The dialplan dials the peer 00607, the extension that was dialled is
    the 307 - the call is internal.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [
                DetectionRow(channel="00607", crmid=406797983, extension="307"),
            ]
            store = RowStore()
            service.store = store  # type: ignore[assignment]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            await event(
                Event="Newchannel",
                Channel="SIP/00993-00003370",
                CallerIDNum="78126454050",
                Uniqueid="1796821039.24873",
                Linkedid="1796821039.24873",
            )
            await event(
                Event="Newchannel",
                Channel="SIP/00607-00003371",
                CallerIDNum="74955892709",
                Uniqueid="1796821039.24874",
                Linkedid="1796821039.24873",
            )
            # the dialplan dials the peer without the number
            await event(
                Event="DialBegin",
                Channel="SIP/00993-00003370",
                DestChannel="SIP/00607-00003371",
                CallerIDNum="78126454050",
                DestCallerIDNum="74955892709",
                DialString="00607",
            )
            await event(
                Event="Hangup",
                Channel="SIP/00607-00003371",
                Cause="16",
            )
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

            assert len(store.rows) == 1, store.rows
            assert store.rows[0][2] == "skipped", store.rows
            audit = Path(cfg.audit_log).read_text(encoding="utf-8").strip()
            record = json.loads(audit)
            assert record["skipped"] is True, record

    asyncio.run(scenario())
    print("ok  a call to an access code is skipped")


def test_a_call_out_of_an_extension_is_not_skipped() -> None:
    """An extension that calls out is a customer call.

    The number that was dialled is an external one: the call belongs into
    the calls table and is uploaded.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [
                DetectionRow(channel="1010", crmid=406797983, extension="307"),
            ]
            store = RowStore()
            service.store = store  # type: ignore[assignment]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            await event(
                Event="Newchannel",
                Channel="SIP/1010-00002080",
                CallerIDNum="78126007007",
                Uniqueid="1796327280.15258",
                Linkedid="1796327280.15258",
            )
            await event(
                Event="Newchannel",
                Channel="SIP/sev_porno-00002081",
                CallerIDNum="89110840162",
                Uniqueid="1796327280.15259",
                Linkedid="1796327280.15258",
            )
            await event(
                Event="DialBegin",
                Channel="SIP/1010-00002080",
                DestChannel="SIP/sev_porno-00002081",
                CallerIDNum="8126007007",
                DestCallerIDNum="89110840162",
                DialString="sev_porno/89110840162",
            )
            await event(
                Event="Hangup",
                Channel="SIP/1010-00002080",
                Cause="16",
            )
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

            assert len(store.rows) == 1, store.rows
            assert store.rows[0][0] == "SIP/1010-00002080", store.rows

            audit = Path(cfg.audit_log).read_text(encoding="utf-8").strip()
            record = json.loads(audit)
            assert record["skipped"] is False, record

    asyncio.run(scenario())
    print("ok  a call out of an extension is not skipped")


def test_an_inbound_call_to_an_extension_is_not_skipped() -> None:
    """A customer that calls one of our extensions is a customer call.

    The number that was dialled is one of ours, but the call comes from the
    network: it is not an internal call and it is stored.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            cfg.detection.network_channel_patterns = ("SIP/isp*",)
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [
                DetectionRow(channel="00607", crmid=406797983, extension="307"),
            ]
            store = RowStore()
            service.store = store  # type: ignore[assignment]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            await event(
                Event="Newchannel",
                Channel="SIP/isp0-0000363b",
                CallerIDNum="89110840162",
                Uniqueid="1796400063.25626",
                Linkedid="1796400063.25626",
            )
            await event(
                Event="Newchannel",
                Channel="SIP/00607-0000363c",
                CallerIDNum="78126007007",
                Uniqueid="1796400063.25627",
                Linkedid="1796400063.25626",
            )
            await event(
                Event="DialBegin",
                Channel="SIP/isp0-0000363b",
                DestChannel="SIP/00607-0000363c",
                CallerIDNum="89110840162",
                DestCallerIDNum="78126007007",
                DialString="00607/307",
            )
            await event(
                Event="Hangup",
                Channel="SIP/00607-0000363c",
                Cause="16",
            )
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

            assert len(store.rows) == 1, store.rows
            audit = Path(cfg.audit_log).read_text(encoding="utf-8").strip()
            record = json.loads(audit)
            assert record["skipped"] is False, record
            assert record["direction"] == "IN", record

    asyncio.run(scenario())
    print("ok  an inbound call to an extension is not skipped")


def test_a_channel_with_a_letter_in_its_name_is_detected() -> None:
    """A channel name is not always a number.

    The row "307a" belongs to the channel "SIP/307a-00001234": the matcher
    compares the name of the channel without its prefix, not only the
    digits of the name.
    """

    cfg = _config(Path("."))
    table = DetectionTable(cfg, LOG)
    table.rows = [
        DetectionRow(channel="00607", crmid=406797983, extension="307"),
        DetectionRow(channel="307a", crmid=406797983, extension="307"),
    ]

    row = table.match("SIP/307a-00003372")
    assert row is not None, "the row 307a must match its channel"
    assert row.channel == "307a", row

    # the numbers still work
    row = table.match("SIP/00607-00003371")
    assert row is not None and row.channel == "00607", row

    # and a name is not a number: 307a is not 307
    assert table.match("SIP/307-00003373") is None
    print("ok  a channel with a letter in its name is detected")


def test_the_peer_decision_uses_the_dialled_number() -> None:
    """The number that was dialled decides, not the caller id of the callee.

    The PBX presents another caller id to the callee (74955892709 here),
    so only the DialString of the Dial event says which number was
    dialled: 307 - an internal call.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            cfg.detection.extension_number_ranges = ("101-599",)
            cfg.detection.peer_number_ranges = ("00401-00999",)
            cfg.detection.peer_internal_digit_lengths = (3, 4)
            cfg.detection.peer_outbound_digit_lengths = (7, 10, 11)
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [
                DetectionRow(channel="00607", crmid=406797983, extension="307"),
            ]
            store = RowStore()
            service.store = store  # type: ignore[assignment]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            await event(
                Event="Newchannel",
                Channel="SIP/00993-00003370",
                CallerIDNum="78126454050",
                Uniqueid="1796821039.24873",
                Linkedid="1796821039.24873",
            )
            await event(
                Event="Newchannel",
                Channel="SIP/00607-00003371",
                CallerIDNum="74955892709",
                Uniqueid="1796821039.24874",
                Linkedid="1796821039.24873",
            )
            await event(
                Event="DialBegin",
                Channel="SIP/00993-00003370",
                DestChannel="SIP/00607-00003371",
                CallerIDNum="78126454050",
                DestCallerIDNum="74955892709",
                DialString="00607/307",
            )
            await event(
                Event="Hangup",
                Channel="SIP/00607-00003371",
                Cause="16",
            )
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

            # the number that was dialled is 307, not the caller id of the
            # callee: the call is internal
            assert len(store.rows) == 1, store.rows
            assert store.rows[0][2] == "skipped", store.rows
            audit = Path(cfg.audit_log).read_text(encoding="utf-8").strip()
            record = json.loads(audit)
            assert record["skipped"] is True, record

    asyncio.run(scenario())
    print("ok  the peer decision uses the dialled number")


def test_an_internal_call_to_a_channel_with_letters_is_skipped() -> None:
    """An access code with letters is an access code all the same.

    The dialplan dials the channel 307a, the extension behind it is the
    307 - the call is internal.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [
                DetectionRow(channel="00607", crmid=406797983, extension="307"),
                DetectionRow(channel="307a", crmid=406797983, extension="307"),
            ]
            store = RowStore()
            service.store = store  # type: ignore[assignment]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            await event(
                Event="Newchannel",
                Channel="SIP/00993-00003370",
                CallerIDNum="78126454050",
                Uniqueid="1796821039.24873",
                Linkedid="1796821039.24873",
            )
            await event(
                Event="Newchannel",
                Channel="SIP/307a-00003372",
                CallerIDNum="74955892709",
                Uniqueid="1796821039.24874",
                Linkedid="1796821039.24873",
            )
            await event(
                Event="DialBegin",
                Channel="SIP/00993-00003370",
                DestChannel="SIP/307a-00003372",
                CallerIDNum="78126454050",
                DestCallerIDNum="74955892709",
                DialString="307a",
            )
            await event(
                Event="Hangup",
                Channel="SIP/307a-00003372",
                Cause="16",
            )
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

            assert len(store.rows) == 1, store.rows
            assert store.rows[0][2] == "skipped", store.rows
            audit = Path(cfg.audit_log).read_text(encoding="utf-8").strip()
            record = json.loads(audit)
            assert record["skipped"] is True, record
            assert record["to"] == "307", record

    asyncio.run(scenario())
    print("ok  an internal call to a channel with letters is skipped")


def test_the_pure_channel_rule() -> None:
    """Everything is decided by the channels of the call.

    The role of the described channel in the Dial event says where the
    call came from, the far end of the call says whether it left the
    PBX.  No number, no extension column and no numbering plan are
    needed for it.
    """

    async def scenario() -> None:
        async def run(events, hangup):
            with tempfile.TemporaryDirectory() as tmp:
                cfg = _config(Path(tmp))
                cfg.detection.direction_rule = "channel"
                cfg.detection.network_channel_patterns = ("SIP/sev*",)
                service = RecorderService(cfg, LOG)
                service.manager = FakeManager()
                service.table.rows = [
                    DetectionRow(channel="00607", crmid=406797983, extension="307"),
                    DetectionRow(channel="307a", crmid=406797983, extension="307"),
                ]
                store = RowStore()
                service.store = store  # type: ignore[assignment]

                async def event(**headers):
                    await service.on_event(service.manager, Message(headers))

                for headers in events:
                    await event(**headers)
                await asyncio.sleep(0.02)
                await event(**hangup)
                await asyncio.sleep(0.02)
                if service._tasks:
                    await asyncio.gather(
                        *list(service._tasks), return_exceptions=True
                    )

                audit = Path(cfg.audit_log)
                record = {}
                if audit.exists():
                    record = json.loads(audit.read_text(encoding="utf-8").strip())
                return store.rows, record

        # the employee calls out: the far end is a network channel
        rows, record = await run(
            [
                dict(Event="Newchannel", Channel="SIP/00607-00002080",
                     CallerIDNum="78126007007", Uniqueid="1796327280.15258",
                     Linkedid="1796327280.15258"),
                dict(Event="Newchannel", Channel="SIP/sev_porno-00002081",
                     CallerIDNum="89110840162", Uniqueid="1796327280.15259",
                     Linkedid="1796327280.15258"),
                dict(Event="DialBegin", Channel="SIP/00607-00002080",
                     DestChannel="SIP/sev_porno-00002081", CallerIDNum="8126007007",
                     DestCallerIDNum="89110840162",
                     DialString="sev_porno/89110840162"),
            ],
            dict(Event="Hangup", Channel="SIP/00607-00002080", Cause="16"),
        )
        assert len(rows) == 1, rows
        assert record["skipped"] is False, record
        assert record["direction"] == "OUT", record
        assert record["direction_source"] == "ami:channel:role", record

        # a customer calls in: the far end is a network channel
        rows, record = await run(
            [
                dict(Event="Newchannel", Channel="SIP/sev_porno-0000363b",
                     CallerIDNum="89110840162", Uniqueid="1796400063.25626",
                     Linkedid="1796400063.25626"),
                dict(Event="Newchannel", Channel="SIP/00607-0000363c",
                     CallerIDNum="78126007007", Uniqueid="1796400063.25627",
                     Linkedid="1796400063.25626"),
                dict(Event="DialBegin", Channel="SIP/sev_porno-0000363b",
                     DestChannel="SIP/00607-0000363c", CallerIDNum="89110840162",
                     DestCallerIDNum="78126007007", DialString="00607/307"),
            ],
            dict(Event="Hangup", Channel="SIP/00607-0000363c", Cause="16"),
        )
        assert len(rows) == 1, rows
        assert record["skipped"] is False, record
        assert record["direction"] == "IN", record

        # an employee calls a colleague: the far end is not a network channel
        rows, record = await run(
            [
                dict(Event="Newchannel", Channel="SIP/00993-00003370",
                     CallerIDNum="78126454050", Uniqueid="1796821039.24873",
                     Linkedid="1796821039.24873"),
                dict(Event="Newchannel", Channel="SIP/00607-00003371",
                     CallerIDNum="74955892709", Uniqueid="1796821039.24874",
                     Linkedid="1796821039.24873"),
                dict(Event="DialBegin", Channel="SIP/00993-00003370",
                     DestChannel="SIP/00607-00003371", CallerIDNum="78126454050",
                     DestCallerIDNum="74955892709", DialString="00607/307"),
            ],
            dict(Event="Hangup", Channel="SIP/00607-00003371", Cause="16"),
        )
        assert len(rows) == 1, rows
        assert rows[0][2] == "skipped", rows
        assert record["skipped"] is True, record
        assert record["direction_source"] == "ami:channel:internal", record

    asyncio.run(scenario())
    print("ok  the pure channel rule")


def test_the_linkedid_rule() -> None:
    """The channels of a call decide, without a single Dial event.

    The linkedid connects the channels of one call: the first of them is
    the leg the call came from, the far end says whether the call left
    the PBX.  The recorder starts when the monitored channel joins the
    bridge.
    """

    async def scenario() -> None:
        async def run(legs, monitored, expect_rows, expect_direction, expect_skipped):
            with tempfile.TemporaryDirectory() as tmp:
                cfg = _config(Path(tmp))
                cfg.detection.direction_rule = "linkedid"
                cfg.detection.network_channel_patterns = ("SIP/sev*",)
                # the numbering plan of the PBX: 101-599 are the extensions,
                # 00401-00999 are their peers
                cfg.detection.extension_number_ranges = ("101-599",)
                cfg.detection.peer_number_ranges = ("00401-00999",)
                cfg.recording.start_on = "bridged"
                service = RecorderService(cfg, LOG)
                service.manager = FakeManager()
                service.table.rows = [
                    DetectionRow(channel="00607", crmid=406797983, extension="307"),
                    DetectionRow(channel="307a", crmid=406797983, extension="307"),
                ]
                store = RowStore()
                service.store = store  # type: ignore[assignment]

                async def event(**headers):
                    await service.on_event(service.manager, Message(headers))

                for headers in legs:
                    await event(**headers)
                    await asyncio.sleep(0.01)

                # the answer of the monitored channel
                await event(
                    Event="Newstate", Channel=monitored, ChannelState="6"
                )
                await asyncio.sleep(0.01)

                # the recorder waits for the bridge
                monitors = [
                    item
                    for item in service.manager.actions
                    if item["Action"] == "MixMonitor"
                ]
                assert not monitors, "the recorder must wait for the bridge"

                bridge = "726f23ab-1fd5-498f-9338-02e94c2ce1ec"
                await event(
                    Event="BridgeCreate", Uniqueid=bridge, BridgeUniqueid=bridge
                )
                for leg in legs:
                    await event(
                        Event="BridgeEnter",
                        Channel=leg["Channel"],
                        Uniqueid=bridge,
                        BridgeUniqueid=bridge,
                        Linkedid=leg.get("Linkedid", ""),
                    )
                await asyncio.sleep(0.01)
                monitors = [
                    item
                    for item in service.manager.actions
                    if item["Action"] == "MixMonitor"
                ]
                assert len(monitors) == 1, service.manager.actions

                await event(
                    Event="Hangup",
                    Channel=monitored,
                    Cause="16",
                )
                await asyncio.sleep(0.05)
                if service._tasks:
                    await asyncio.gather(
                        *list(service._tasks), return_exceptions=True
                    )

                audit = Path(cfg.audit_log)
                record = {}
                if audit.exists():
                    record = json.loads(audit.read_text(encoding="utf-8").strip())
                assert len(store.rows) == expect_rows, (store.rows, record)
                if expect_skipped and store.rows:
                    # the call is tracked, but it was not uploaded
                    assert store.rows[0][2] == "skipped", store.rows
                if record:
                    assert record["direction"] == expect_direction, record
                    assert record["skipped"] is expect_skipped, record
                return record

        LID = "1796327280.15258"

        # the employee calls out: the first channel of the call is not a
        # network channel -> OUT
        await run(
            [
                dict(Event="Newchannel", Channel="SIP/00607-00002080",
                     CallerIDNum="78126007007", Uniqueid=LID + ".1",
                     Linkedid=LID),
                dict(Event="Newchannel", Channel="SIP/sev_porno-00002081",
                     CallerIDNum="89110840162", Uniqueid=LID + ".2",
                     Linkedid=LID),
            ],
            "SIP/00607-00002080", 1, "OUT", False,
        )

        # a customer calls in: the first channel of the call is a trunk -> IN
        await run(
            [
                dict(Event="Newchannel", Channel="SIP/sev_porno-0000363b",
                     CallerIDNum="89110840162", Uniqueid="1796400063.25626",
                     Linkedid="1796400063.25626"),
                dict(Event="Newchannel", Channel="SIP/00607-0000363c",
                     CallerIDNum="78126007007", Uniqueid="1796400063.25627",
                     Linkedid="1796400063.25626"),
            ],
            "SIP/00607-0000363c", 1, "IN", False,
        )

        # an employee calls a colleague: the far end is not a trunk -> internal
        await run(
            [
                dict(Event="Newchannel", Channel="SIP/00993-00003370",
                     CallerIDNum="78126454050", Uniqueid="1796821039.24873",
                     Linkedid="1796821039.24873"),
                dict(Event="Newchannel", Channel="SIP/00607-00003371",
                     CallerIDNum="74955892709", Uniqueid="1796821039.24874",
                     Linkedid="1796821039.24873"),
            ],
            # the call is not uploaded, but it is tracked in the calls table
            "SIP/00607-00003371", 1, "IN", True,
        )

    asyncio.run(scenario())
    print("ok  the linkedid rule")


def test_the_timestamps_are_the_local_time() -> None:
    """The times are written in the local time of the server, not in UTC.

    The calls table, the body that is sent to MANGO and the audit log carry
    the time of the server the recorder runs on (UTC+3 for a server in
    Moscow).
    """

    from datetime import timedelta

    from mango_recorder import service as service_module
    from mango_recorder.calls import CallStore
    from mango_recorder.config import resolve_timezone, to_local

    moment = datetime(2026, 12, 1, 21, 39, 58, tzinfo=timezone.utc)

    # the forms of the option
    moscow = resolve_timezone("Europe/Moscow")
    assert moscow.utcoffset(moment) == timedelta(hours=3), moscow
    assert resolve_timezone("+03:00").utcoffset(moment) == timedelta(hours=3)
    assert resolve_timezone("UTC+3").utcoffset(moment) == timedelta(hours=3)
    assert resolve_timezone("-03:00").utcoffset(moment) == timedelta(hours=-3)

    # no name: the local time of this machine
    assert to_local(moment, resolve_timezone("")) == moment.astimezone().replace(
        tzinfo=None
    )

    # an unknown name does not stop the recorder
    assert resolve_timezone("nonsense") is not None

    # the local time is what is written
    assert to_local(moment, moscow) == datetime(2026, 12, 2, 0, 39, 58)

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            cfg.timezone = "Europe/Moscow"
            cfg.calls.enabled = True
            connection = FakeConnection()
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="PJSIP/7001", crmid=11)]
            service.store = CallStore(cfg, LOG, connect=lambda: connection)

            uploads = []

            def fake_upload(path, meta=None, payload=None, json_body=None):
                uploads.append((Path(path), json_body))
                return UploadResult(ok=True, result_code=1000, request_id=4242)

            service.mango.upload = fake_upload  # type: ignore[assignment]

            # the clock of the recorder: a fixed moment in UTC
            original = service_module._utcnow
            service_module._utcnow = lambda: moment
            try:
                await service.on_event(
                    service.manager,
                    Message(
                        {
                            "Event": "Newchannel",
                            "Channel": "PJSIP/7001-00000001",
                            "CallerIDNum": "7001",
                            "ConnectedLineNum": "375291234567",
                            "Uniqueid": "1699999999.7",
                        }
                    ),
                )
                await service.on_event(
                    service.manager,
                    Message(
                        {
                            "Event": "Newstate",
                            "Channel": "PJSIP/7001-00000001",
                            "ChannelState": "4",
                            "ChannelStateDesc": "Up",
                        }
                    ),
                )
                await asyncio.sleep(0)

                # Asterisk writes the two mono files
                base = "mango_11_1699999999.7"

                def write_mono(path: Path, values) -> None:
                    with wave.open(str(path), "wb") as handle:
                        handle.setnchannels(1)
                        handle.setsampwidth(2)
                        handle.setframerate(8000)
                        handle.writeframes(
                            b"".join(struct.pack("<h", v) for v in values)
                        )

                write_mono(directory / f"{base}-rx.wav", [1, 2, 3, 4])
                write_mono(directory / f"{base}-tx.wav", [10, 20, 30, 40])

                await service.on_event(
                    service.manager,
                    Message(
                        {
                            "Event": "Hangup",
                            "Channel": "PJSIP/7001-00000001",
                            "Cause": "0",
                            "Uniqueid": "1699999999.7",
                        }
                    ),
                )
                if service._tasks:
                    await asyncio.gather(*list(service._tasks), return_exceptions=True)
            finally:
                service_module._utcnow = original

            # MANGO gets the local time
            assert len(uploads) == 1, uploads
            payload = json.loads(uploads[0][1])
            assert payload["created"] == "2026-12-02 00:39:58", payload

            # the calls table gets the local time
            insert = [
                s for s in connection.statements if s[0].upper().startswith("INSERT")
            ]
            assert len(insert) == 1, connection.statements
            local = datetime(2026, 12, 2, 0, 39, 58)
            assert insert[0][1][10] == local, insert[0][1]  # started_at
            assert insert[0][1][11] == local, insert[0][1]  # stopped_at
            assert insert[0][1][16] is not None, insert[0][1]  # created_at
            assert insert[0][1][16].tzinfo is None, insert[0][1]

            # the audit log carries the local time with its offset
            record = json.loads(
                (directory / "audit.jsonl").read_text(encoding="utf-8").strip()
            )
            assert record["start"] == "2026-12-02T00:39:58+03:00", record
            assert record["stop"] == "2026-12-02T00:39:58+03:00", record
            assert record["ts"] == "2026-12-02T00:39:58+03:00", record

    asyncio.run(scenario())
    print("ok  the timestamps are the local time")


def test_the_file_name_carries_the_linkedid() -> None:
    """The name of a file must be found again in the log of Asterisk.

    The name carries the uniqueid **and** the linkedid of the call: the
    linkedid is what connects the channels of one call, so it is the id that
    is searched for in the events of Asterisk.  The ids are written the way
    Asterisk writes them, so that the same search finds the call in the log
    of Asterisk and its files in the recording directory.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="PJSIP/7001", crmid=11)]

            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Newchannel",
                        "Channel": "PJSIP/7001-00000001",
                        "CallerIDNum": "7001",
                        "Uniqueid": "1797241094.19578",
                        "Linkedid": "1797241076.19570",
                    }
                ),
            )
            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Newstate",
                        "Channel": "PJSIP/7001-00000001",
                        "ChannelState": "4",
                        "ChannelStateDesc": "Up",
                    }
                ),
            )
            await asyncio.sleep(0)

            options = service.manager.actions[0]["Options"]
            name = Path(options.split("r(")[1].split(")")[0]).name
            assert name == "mango_11_1797241094.19578_1797241076.19570-rx.wav", name
            assert (
                "mango_11_1797241094.19578_1797241076.19570-tx.wav" in options
            ), options
            # the name must stay short enough for Asterisk and for MANGO
            assert len(name) <= 64, name
            # the ids are found again with a search for the id of Asterisk
            assert "1797241076.19570" in name, name
            assert "1797241094.19578" in name, name

            # a call without a linkedid keeps the uniqueid
            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Newchannel",
                        "Channel": "PJSIP/7001-00000002",
                        "CallerIDNum": "7002",
                        "Uniqueid": "1699999999.7",
                    }
                ),
            )
            await service.on_event(
                service.manager,
                Message(
                    {
                        "Event": "Newstate",
                        "Channel": "PJSIP/7001-00000002",
                        "ChannelState": "4",
                        "ChannelStateDesc": "Up",
                    }
                ),
            )
            await asyncio.sleep(0)
            options = service.manager.actions[1]["Options"]
            assert "mango_11_1699999999.7-rx.wav" in options, options

    asyncio.run(scenario())
    print("ok  the file name carries the linkedid")


def test_the_local_channels_do_not_confuse_the_call() -> None:
    """The Local channels of a transfer are the middle of the call.

    Asterisk makes two Local channels and swaps them to connect the ends
    of a transferred call.  They are neither the origin nor the far end of
    the call, and a channel that only appears in the dialplan must not
    turn a call to a trunk into an internal one.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            cfg.detection.direction_rule = "linkedid"
            cfg.detection.network_channel_patterns = ("SIP/sev*",)
            cfg.recording.start_on = "bridged"
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [
                DetectionRow(channel="00607", crmid=406797983, extension="307"),
            ]
            store = RowStore()
            service.store = store  # type: ignore[assignment]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            LID = "1797241076.19570"
            trunk = dict(
                Event="Newchannel", Channel="SIP/sev_porno-00002881",
                CallerIDNum="89110840162", Uniqueid=LID + ".1", Linkedid=LID,
            )
            ours = dict(
                Event="Newchannel", Channel="SIP/00607-00002888",
                CallerIDNum="78126007007", Uniqueid=LID + ".2", Linkedid=LID,
            )
            # the transfer: two Local channels ...
            local1 = dict(
                Event="Newchannel", Channel="Local/8001@tech-00002889",
                CallerIDNum="78126007007", Uniqueid=LID + ".3", Linkedid=LID,
            )
            local2 = dict(
                Event="Newchannel", Channel="Local/8001@tech-00002890",
                CallerIDNum="78126007007", Uniqueid=LID + ".4", Linkedid=LID,
            )
            # ... and an employee of the dialplan who is not in the table
            stranger = dict(
                Event="Newchannel", Channel="SIP/00993-00002891",
                CallerIDNum="78126454050", Uniqueid=LID + ".5", Linkedid=LID,
            )

            for headers in (trunk, ours, local1, local2, stranger):
                await event(**headers)
            await asyncio.sleep(0.02)

            session = service.sessions["SIP/00607-00002888"]
            direction, source = service._resolve_direction(session)
            assert direction == "IN", (direction, source)
            assert source == "ami:linkedid:network", source
            assert session.skip is False, session.skip_reason

            # the same, but the employee of the dialplan comes first: the
            # call is still not an internal one
            service.call_legs[LID] = [
                "SIP/00993-00002891",
                "SIP/sev_porno-00002881",
                "SIP/00687-00002888",
            ]
            direction, source = service._resolve_direction(session)
            assert source != "ami:linkedid:internal", source
            assert session.skip is False, session.skip_reason

    asyncio.run(scenario())
    print("ok  the local channels do not confuse the call")


def test_a_local_channel_does_not_split_the_leg() -> None:
    """A Local channel is the middle of the call, not a leg boundary.

    The recording of a call runs through the transfer: the channel of the
    detection table is recorded from the beginning to the end of the call,
    and the call is uploaded as one record.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(Path(tmp))
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="00607", crmid=406797983)]

            async def event(**fields) -> None:
                await service.on_event(
                    service.manager, Message({"Event": fields.pop("event"), **fields})
                )
                if service._tasks:
                    await asyncio.gather(
                        *list(service._tasks), return_exceptions=True
                    )

            await event(
                event="Newchannel",
                Channel="SIP/00607-00000001",
                CallerIDNum="78126007007",
                Uniqueid="1797241094.19578",
                Linkedid="1797241076.19570",
            )
            await event(
                event="Newstate", Channel="SIP/00607-00000001", ChannelState="4"
            )

            def monitors() -> int:
                return len(
                    [
                        item
                        for item in service.manager.actions
                        if item["Action"] == "MixMonitor"
                    ]
                )

            assert monitors() == 1, service.manager.actions

            # the first bridge: the trunk
            await event(
                event="Bridge",
                Bridgestate="Link",
                Channel1="SIP/00607-00000001",
                Channel2="SIP/sev_porno-00000003",
                Uniqueid2="1699999999.3",
            )
            assert monitors() == 1, service.manager.actions

            # the transfer: the channel is bridged with a Local channel
            await event(
                event="Bridge",
                Bridgestate="Link",
                Channel1="SIP/00607-00000001",
                Channel2="Local/8001@tech-00000004",
                Uniqueid2="1699999999.4",
            )
            # no new recording: the Local channel is the middle of the call
            assert monitors() == 1, service.manager.actions

            # the Local channel leaves: the leg goes on
            await event(
                event="Bridge",
                Bridgestate="Unlink",
                Channel1="SIP/00607-00000001",
                Channel2="Local/8001@tech-00000004",
                Uniqueid2="1699999999.4",
            )
            assert monitors() == 1, service.manager.actions
            # the recorder was not stopped: the recording runs on
            stops = [
                item
                for item in service.manager.actions
                if item["Action"] == "StopMixMonitor"
            ]
            assert not stops, service.manager.actions

    asyncio.run(scenario())
    print("ok  a local channel does not split the leg")


def test_the_leg_waits_for_the_recorder_to_start() -> None:
    """The leg of a call is closed when the recorder is known.

    The HangupRequest of the channel arrives while the MixMonitor action
    is still on its way to Asterisk.  The leg must not be closed then:
    the names of the files are only known when the action is answered,
    and the recorder has to be stopped - Asterisk writes the header of
    the WAV files only when the recorder is stopped.
    """

    class LateManager(FakeManager):
        """A manager whose MixMonitor answer takes a moment."""

        def __init__(self) -> None:
            super().__init__()
            self.release = asyncio.Event()

        async def send_action(self, action):
            self.actions.append(dict(action))
            if action.get("Action") == "MixMonitor":
                await self.release.wait()
                return Message(
                    {
                        "Response": "Success",
                        "Message": "Started monitoring",
                        "MixMonitorID": "0x55f1a2b3c4d5",
                    }
                )
            return Message({"Response": "Success", "Message": "Stopped"})

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            cfg.recording.wait_for_file_seconds = 1
            service = RecorderService(cfg, LOG)
            manager = LateManager()
            service.manager = manager
            service.table.rows = [DetectionRow(channel="SIP/1010", crmid=11)]

            rows = []

            class FakeStore:
                def create(
                    self, session, meta, json_body, wav_file, status="pending", leg=None
                ):
                    rows.append((wav_file, leg))
                    return 7

                def finish(self, call_id, result=None, error=""):
                    rows.append(("finished", error))

            service.store = FakeStore()  # type: ignore[assignment]

            async def event(**headers):
                await service.on_event(service.manager, Message(headers))

            await event(
                Event="Newchannel",
                Channel="SIP/1010-00000001",
                CallerIDNum="1010",
                Uniqueid="1699999999.7",
                Linkedid="1699999999.7",
            )
            # the bridge: the recorder is attached to the channel
            bridge = asyncio.ensure_future(
                event(
                    Event="BridgeEnter",
                    Channel="SIP/1010-00000001",
                    BridgeUniqueid="bridge-1",
                )
            )
            await asyncio.sleep(0)
            assert manager.actions[-1]["Action"] == "MixMonitor", manager.actions

            # the channel hangs up while the action is on its way
            await event(Event="HangupRequest", Channel="SIP/1010-00000001")
            await asyncio.sleep(0)
            # the leg is not closed yet: the recorder is not even known
            assert not rows, rows
            assert not any(
                item["Action"] == "StopMixMonitor" for item in manager.actions
            ), manager.actions

            # Asterisk answers
            manager.release.set()
            await bridge
            await asyncio.sleep(0)
            if service._tasks:
                await asyncio.gather(*list(service._tasks), return_exceptions=True)

            # the recorder is stopped: Asterisk closes the WAV files
            assert any(
                item["Action"] == "StopMixMonitor" for item in manager.actions
            ), manager.actions
            # the leg knows the names of its files
            assert rows, rows
            wav_file, leg = rows[0]
            assert wav_file.endswith(".wav"), rows
            assert leg is not None and leg.files, rows

    asyncio.run(scenario())
    print("ok  the leg waits for the recorder to start")


def test_the_files_of_a_leg_without_names_are_removed() -> None:
    """A leg that was closed before the recorder was attached still has
    files on the disk.

    Asterisk has written them all the same: the recorder has to remove
    them by their name, or the recording directory grows without bound.
    The files of the next leg have another name and must not be touched.
    """

    from mango_recorder.service import CallLeg, CallSession

    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        cfg = _config(directory)
        service = RecorderService(cfg, LOG)

        # the files of the first leg
        rx = directory / "mango_11_1699999999.7-rx.wav"
        tx = directory / "mango_11_1699999999.7-tx.wav"
        merged = directory / "mango_11_1699999999.7.wav"
        # the files of the next leg: they must not be touched
        rx2 = directory / "mango_11_1699999999.7_2-rx.wav"
        for path in (rx, tx, merged, rx2):
            path.write_bytes(b"RIFF")

        session = CallSession(
            channel="PJSIP/7001-00000001",
            row=DetectionRow(channel="PJSIP/7001", crmid=11),
            created_at=datetime.now(timezone.utc),
            uniqueid="1699999999.7",
        )
        # the leg does not know the names of its files
        leg = CallLeg(index=1, files={})
        service._cleanup(session, leg, None)

        assert not rx.exists(), rx
        assert not tx.exists(), tx
        assert not merged.exists(), merged
        assert rx2.exists(), rx2

    print("ok  the files of a leg without names are removed")


def test_the_chain_is_logged_at_info_level() -> None:
    """The whole chain of a call is written to the log.

    The recorder runs on the PBX: the log is the only way to see what
    happened to a call.  Every step of the chain - the detection, the
    recorder, the files, the conversion and the upload - has to be there.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="PJSIP/7001", crmid=11)]

            def fake_upload(path, meta=None, payload=None, json_body=None):
                return UploadResult(ok=True, result_code=1000, request_id=4242)

            service.mango.upload = fake_upload  # type: ignore[assignment]

            collector = LogCollector()
            LOG.addHandler(collector)
            try:

                async def event(**headers):
                    await service.on_event(service.manager, Message(headers))

                await event(
                    Event="Newchannel",
                    Channel="PJSIP/7001-00000001",
                    CallerIDNum="7001",
                    Uniqueid="1699999999.7",
                    Linkedid="1699999999.7",
                )
                await event(
                    Event="Newstate",
                    Channel="PJSIP/7001-00000001",
                    ChannelState="4",
                    ChannelStateDesc="Up",
                )
                await asyncio.sleep(0)

                session = service.sessions["PJSIP/7001-00000001"]
                base = service._base_name(session)

                def write_mono(path: Path, values) -> None:
                    with wave.open(str(path), "wb") as handle:
                        handle.setnchannels(1)
                        handle.setsampwidth(2)
                        handle.setframerate(8000)
                        handle.writeframes(
                            b"".join(struct.pack("<h", v) for v in values)
                        )

                write_mono(directory / f"{base}-rx.wav", [1, 2, 3, 4, 5, 6, 7, 8])
                write_mono(directory / f"{base}-tx.wav", [10, 20, 30, 40, 50, 60, 70, 80])

                await event(
                    Event="Hangup",
                    Channel="PJSIP/7001-00000001",
                    Cause="0",
                )
                if service._tasks:
                    await asyncio.gather(*list(service._tasks), return_exceptions=True)
            finally:
                LOG.removeHandler(collector)

            messages = collector.messages()
            for needle in (
                "call detected on PJSIP/7001-00000001",
                "recording started on PJSIP/7001-00000001",
                "recording stopped on PJSIP/7001-00000001",
                "the recording files of PJSIP/7001-00000001",
                "stereo wav ready for PJSIP/7001-00000001",
                "upload ok for PJSIP/7001-00000001",
                "the files of PJSIP/7001-00000001",
            ):
                assert any(needle in message for message in messages), (
                    needle,
                    messages,
                )

    asyncio.run(scenario())
    print("ok  the chain is logged at info level")


def test_the_files_of_the_former_calls_are_removed_at_the_start() -> None:
    """The recording directory of the PBX must not grow without bound.

    A call whose recorder was not stopped leaves its files behind: they
    are useless, because Asterisk never closed them.  The service removes
    them when it starts - but only the ones of the recorder itself, and
    only the ones of the former calls.
    """

    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        cfg = _config(directory)
        service = RecorderService(cfg, LOG)

        # a file of a former call
        old = directory / "mango_11_1699999999.7-rx.wav"
        old.write_bytes(b"RIFF")
        old_time = service.started_at - 3600
        os.utime(str(old), (old_time, old_time))
        # a file of another program: it must not be touched
        other = directory / "important.wav"
        other.write_bytes(b"RIFF")
        # the file of a call that is running now
        fresh = directory / "mango_11_1699999999.8-rx.wav"
        fresh.write_bytes(b"RIFF")

        service._clean_stale_files()

        assert not old.exists(), old
        assert other.exists(), other
        assert fresh.exists(), fresh

    print("ok  the files of the former calls are removed at the start")


def test_the_local_channel_of_a_transfer_does_not_end_the_leg() -> None:
    """A transfer destroys the Local channels and makes new ones.

    The hangup of a Local channel is not the end of the call: the leg of
    the monitored channel goes on, the recorder keeps running and the
    recording is not cut in the middle.  (A Local channel that is closed
    too early stops the recorder right away - the files stay empty and
    the call cannot be merged.)
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="SIP/00687", crmid=11)]
            store = RowStore()
            service.store = store

            uploads = []

            def fake_upload(path, meta=None, payload=None, json_body=None):
                uploads.append(Path(path).name)
                return UploadResult(ok=True, result_code=1000, request_id=1)

            service.mango.upload = fake_upload  # type: ignore[assignment]

            async def event(**fields) -> None:
                await service.on_event(
                    service.manager,
                    Message({"Event": fields.pop("event"), **fields}),
                )
                if service._tasks:
                    await asyncio.gather(
                        *list(service._tasks), return_exceptions=True
                    )

            await event(
                event="Newchannel",
                Channel="SIP/00687-00000001",
                CallerIDNum="1010",
                Uniqueid="1699999999.7",
                Linkedid="1699999999.7",
            )
            await event(
                event="Newstate", Channel="SIP/00687-00000001", ChannelState="4"
            )
            # the channel is bridged with a Local channel (a transfer)
            await event(
                event="Bridge",
                Bridgestate="Link",
                Channel1="SIP/00687-00000001",
                Channel2="Local/303@karex-00000002",
                Uniqueid2="1699999999.2",
                BridgeID="bridge-1",
            )
            assert len(service.manager.actions) == 1, service.manager.actions

            # the Local channel is destroyed: the leg goes on
            await event(
                event="HangupRequest",
                Channel="Local/303@karex-00000002;1",
                Linkedid="1699999999.7",
            )
            assert not store.rows, store.rows
            assert not uploads, uploads
            # the recorder still runs
            assert not [
                item
                for item in service.manager.actions
                if item["Action"] == "StopMixMonitor"
            ], service.manager.actions

            # the call itself ends
            await event(
                event="Hangup", Channel="SIP/00687-00000001", Cause="16"
            )
            assert len(store.rows) == 1, store.rows

    asyncio.run(scenario())
    print("ok  the local channel of a transfer does not end the leg")


def test_an_empty_recording_is_not_a_finished_one() -> None:
    """An empty file is not a recording.

    Asterisk writes the header of a MixMonitor file with the first frame:
    a file that is empty belongs to a recorder that never got any media.
    It must not be read as a finished (empty) recording, and the merge
    must say what is wrong instead of crashing.
    """

    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        rx = directory / "rx.wav"
        tx = directory / "tx.wav"
        rx.write_bytes(b"")
        tx.write_bytes(b"")

        assert not audio.wav_is_complete(rx)
        assert not audio.wav_is_complete(tx)

        try:
            audio.merge_stereo(rx, tx, directory / "out.wav")
        except audio.AudioError as exc:
            assert "empty" in str(exc), exc
        else:
            raise AssertionError("an empty recording must not be merged")

    print("ok  an empty recording is not a finished one")


def test_the_leg_that_is_bridged_again_is_written() -> None:
    """The leg that ends when the channel is bridged again is not lost.

    The recorder of the previous leg is stopped (a channel must not carry
    two MixMonitors) and the leg is written: its recording is uploaded and
    its files are removed.
    """

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            service = RecorderService(cfg, LOG)
            service.manager = FakeManager()
            service.table.rows = [DetectionRow(channel="PJSIP/7001", crmid=11)]
            store = RowStore()
            service.store = store

            uploads = []

            def fake_upload(path, meta=None, payload=None, json_body=None):
                uploads.append(Path(path).name)
                return UploadResult(ok=True, result_code=1000, request_id=1)

            service.mango.upload = fake_upload  # type: ignore[assignment]

            def write_files(action) -> None:
                options = action["Options"]
                rx = options.split("r(")[1].split(")")[0]
                tx = options.split("t(")[1].split(")")[0]
                for name, values in ((rx, [1, 2, 3, 4]), (tx, [10, 20, 30, 40])):
                    with wave.open(str(directory / name), "wb") as handle:
                        handle.setnchannels(1)
                        handle.setsampwidth(2)
                        handle.setframerate(8000)
                        handle.writeframes(
                            b"".join(struct.pack("<h", value) for value in values)
                        )

            async def event(**fields) -> None:
                await service.on_event(
                    service.manager,
                    Message({"Event": fields.pop("event"), **fields}),
                )
                if service._tasks:
                    await asyncio.gather(
                        *list(service._tasks), return_exceptions=True
                    )

            await event(
                event="Newchannel",
                Channel="PJSIP/7001-00000001",
                CallerIDNum="7001",
                Uniqueid="1699999999.7",
                Linkedid="1699999999.7",
            )
            await event(
                event="Newstate", Channel="PJSIP/7001-00000001", ChannelState="4"
            )
            write_files(service.manager.actions[0])

            # the first bridge
            await event(
                event="Bridge",
                Bridgestate="Link",
                Channel1="PJSIP/7001-00000001",
                Channel2="SIP/trunk-00000003",
                Uniqueid2="1699999999.3",
                BridgeID="bridge-1",
            )
            # the bridge is left and the channel is bridged again, without
            # an Unlink event in between: the leg is over, but nothing
            # wrote it
            session = service.sessions["PJSIP/7001-00000001"]
            session.stopped_at = session.started_at
            await event(
                event="Bridge",
                Bridgestate="Link",
                Channel1="PJSIP/7001-00000001",
                Channel2="SIP/other-00000004",
                Uniqueid2="1699999999.4",
                BridgeID="bridge-2",
            )

            # the previous leg was written and uploaded
            assert len(store.rows) == 1, store.rows
            assert store.rows[0][3] == 1, store.rows
            assert len(uploads) == 1, uploads
            # the recorder of the first leg was stopped before the second
            # one was attached
            actions = service.manager.actions
            stops = [i for i, a in enumerate(actions) if a["Action"] == "StopMixMonitor"]
            monitors = [i for i, a in enumerate(actions) if a["Action"] == "MixMonitor"]
            assert len(monitors) == 2, actions
            assert len(stops) == 1, actions
            assert stops[0] < monitors[1], actions

    asyncio.run(scenario())
    print("ok  the leg that is bridged again is written")


class PendingStore:
    """A calls table whose rows are waiting for their upload."""

    def __init__(self, rows) -> None:
        self.rows = rows
        self.available = True
        self.finished: List[tuple] = []

    def pending(self, limit: int = 20):
        return self.rows[:limit]

    def finish(self, call_id, result=None, error=""):
        self.finished.append((call_id, error))

    def mark_failed(self, call_id, error):
        self.finished.append((call_id, error))


def test_the_retry_does_not_upload_a_call_that_is_being_uploaded() -> None:
    """A call that is being uploaded is not uploaded a second time.

    The row of a call is written **before** the upload starts: the retry
    loop must not take such a row, the call would be in the diary twice.
    A row that is younger than ``calls.retry_min_age_seconds`` belongs to
    a call that is being uploaded right now.
    """

    from mango_recorder.calls import StoredCall

    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            cfg = _config(directory)
            service = RecorderService(cfg, LOG)

            def write_wav(name: str) -> None:
                with wave.open(str(directory / name), "wb") as handle:
                    handle.setnchannels(1)
                    handle.setsampwidth(2)
                    handle.setframerate(8000)
                    handle.writeframes(struct.pack("<h", 1))

            now = datetime.now(service.tz)
            for name in ("old.wav", "young.wav", "flying.wav"):
                write_wav(name)

            old = StoredCall(
                id=1,
                channel="SIP/1010-00000001",
                wav_file="old.wav",
                attempts=1,
                payload="{}",
                error="http 500",
                created_at=now - timedelta(minutes=10),
            )
            young = StoredCall(
                id=2,
                channel="SIP/1010-00000002",
                wav_file="young.wav",
                attempts=0,
                payload="{}",
                error="",
                created_at=now,
            )
            flying = StoredCall(
                id=3,
                channel="SIP/1010-00000003",
                wav_file="flying.wav",
                attempts=0,
                payload="{}",
                error="",
                created_at=now - timedelta(minutes=10),
            )
            store = PendingStore([old, young, flying])
            service.store = store
            # the call 3 is being uploaded right now
            service._in_flight.add(3)

            uploads: List[str] = []

            def fake_upload(path, meta=None, payload=None, json_body=None):
                uploads.append(Path(path).name)
                return UploadResult(ok=True, result_code=1000, request_id=1)

            service.mango.upload = fake_upload  # type: ignore[assignment]

            await service._retry_pending()

            # only the old row is uploaded: the young one and the one that
            # is in flight are left alone
            assert uploads == ["old.wav"], uploads
            assert store.finished == [(1, "")], store.finished
            # the retry released its own row, the call that is being
            # uploaded is still in flight
            assert 1 not in service._in_flight, service._in_flight
            assert 3 in service._in_flight, service._in_flight

    asyncio.run(scenario())
    print("ok  the retry does not upload a call that is being uploaded")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    test_raw_to_wav()
    test_the_numbers_of_a_call_are_not_taken_from_another_call()
    test_the_pbx_snapshot_groups_the_channels_of_a_call()
    test_the_pbx_is_asked_on_demand_and_never_polled()
    test_merge_stereo()
    test_channel_matching()
    test_payload()
    test_panoramisk_dispatch_contract()
    test_direction_origin_rule()
    test_trunk_recognised_by_context()
    test_number_ranges()
    test_direction_by_numbering_plan()
    test_peer_decision_table()
    test_internal_call_is_skipped()
    test_a_call_to_one_of_our_own_lines_is_internal()
    test_the_numbers_of_our_own_lines_are_learned()
    test_a_customer_that_calls_our_own_number_is_not_internal()
    test_an_internal_call_can_be_uploaded()
    test_every_target_of_a_transfer_chain_is_recorded()
    test_transfer_makes_two_legs()
    test_a_leg_that_is_bridged_again_is_recorded()
    test_the_files_of_a_failed_leg_are_removed()
    test_mango_signature()
    test_multipart_signature_roundtrip()
    test_users_parsing()
    test_users_endpoint_signature()
    test_crmid_check()
    test_env_parsing()
    test_env_file_does_not_override()
    test_config_reads_the_env_file()
    test_an_option_that_is_set_twice_is_reported()
    test_extension_column()
    test_detection_table_extension_column()
    test_direction_from_the_table()
    test_calls_store()
    test_calls_table_schema()
    test_the_calls_table_columns_match_the_sql_file()
    test_service_flow()
    test_service_flow_interleave()
    test_error_keeps_the_body()
    test_error_keeps_the_fields()
    test_unauthorized_blocks_the_client()
    test_verdicts()
    test_fingerprint_hides_the_secret()
    test_doctor_reads_the_env_file()
    test_ami_command_list()
    test_modern_ami_events()
    test_a_leg_is_uploaded_once()
    test_channel_matching_by_number()
    test_unknown_is_not_a_number()
    test_the_recorder_is_stopped_while_the_channel_lives()
    test_the_recorder_is_stopped_when_the_far_end_hangs_up()
    test_the_recorder_is_stopped_by_its_own_id()
    test_the_files_are_written_into_the_recording_directory()
    test_the_monitored_directory_is_only_read_when_it_is_configured()
    test_a_call_without_files_is_stored_in_the_calls_table()
    test_the_monitored_directory_is_read_from_asterisk_conf()
    test_the_session_survives_a_hangup_during_the_stop()
    test_the_options_of_mixmonitor_have_no_commas()
    test_a_channel_with_a_hex_id_is_detected()
    test_an_inbound_call_through_a_named_peer_is_in()
    test_the_stop_never_uses_an_empty_monitor_id()
    test_a_wav_file_is_only_read_when_asterisk_closed_it()
    test_the_calls_table_is_written_with_the_columns_it_has()
    test_the_calls_table_write_test()
    test_the_call_is_stored_whatever_hangs_up_first()
    test_the_far_end_hangup_writes_the_row_of_the_call()
    test_a_call_that_starts_while_another_one_ends_is_detected()
    test_the_row_is_written_when_the_direction_cannot_be_resolved()
    test_the_cdr_event_closes_a_call_whose_hangup_was_lost()
    test_a_call_between_two_extensions_is_skipped()
    test_a_call_to_an_access_code_is_skipped()
    test_a_call_out_of_an_extension_is_not_skipped()
    test_an_inbound_call_to_an_extension_is_not_skipped()
    test_a_channel_with_a_letter_in_its_name_is_detected()
    test_the_peer_decision_uses_the_dialled_number()
    test_an_internal_call_to_a_channel_with_letters_is_skipped()
    test_the_pure_channel_rule()
    test_the_linkedid_rule()
    test_the_local_channels_do_not_confuse_the_call()
    test_a_local_channel_does_not_split_the_leg()
    test_the_file_name_carries_the_linkedid()
    test_the_timestamps_are_the_local_time()
    test_the_leg_waits_for_the_recorder_to_start()
    test_the_files_of_a_leg_without_names_are_removed()
    test_the_files_of_the_former_calls_are_removed_at_the_start()
    test_the_chain_is_logged_at_info_level()
    test_the_local_channel_of_a_transfer_does_not_end_the_leg()
    test_an_empty_recording_is_not_a_finished_one()
    test_the_leg_that_is_bridged_again_is_written()
    test_the_retry_does_not_upload_a_call_that_is_being_uploaded()
    print("\nall smoke tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
