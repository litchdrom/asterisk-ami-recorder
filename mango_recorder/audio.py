"""Audio helpers: turn Asterisk MixMonitor output into a stereo WAV.

Two sources are supported:

* ``interleave`` - the MixMonitor ``D`` option writes one ``.raw`` file with
  the received and the transmitted audio interleaved (16 bit signed linear,
  8 kHz by default).  ``raw_to_wav`` just adds a WAV header.
* ``split`` - the MixMonitor ``r()`` / ``t()`` options write two mono WAV
  files (received / transmitted).  ``merge_stereo`` interleaves them into a
  single stereo WAV.  The sample rate is taken from the WAV headers, so no
  assumption about Asterisk's internal format is needed.
"""

from __future__ import annotations

import array
import sys
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple


class AudioError(RuntimeError):
    """Raised when the recorded audio cannot be turned into a valid WAV."""


@dataclass
class WavInfo:
    """Summary of a WAV file."""

    channels: int
    sample_width: int
    sample_rate: int
    frames: int
    path: Path

    @property
    def duration(self) -> float:
        if not self.sample_rate:
            return 0.0
        return self.frames / float(self.sample_rate)

    @property
    def size_bytes(self) -> int:
        return self.path.stat().st_size if self.path.exists() else 0


def probe_wav(path: str | Path) -> WavInfo:
    """Read the header of a WAV file."""

    path = Path(path)
    try:
        with wave.open(str(path), "rb") as handle:
            return WavInfo(
                channels=handle.getnchannels(),
                sample_width=handle.getsampwidth(),
                sample_rate=handle.getframerate(),
                frames=handle.getnframes(),
                path=path,
            )
    except (wave.Error, OSError) as exc:
        raise AudioError(f"cannot read WAV {path}: {exc}") from exc


def wav_is_complete(path: str | Path) -> bool:
    """True when Asterisk has closed the WAV file.

    Asterisk writes the header of a MixMonitor file when it opens it, but
    the sizes in that header are only filled in when the file is closed
    (``update_header()`` in ``formats/format_wav.c``).  A file that is still
    being written therefore has a data length of 0 - it looks like an empty
    recording and must not be read yet.

    A file that is not a WAV file at all (the ``.raw`` of the ``D`` option)
    cannot be checked this way; the size of the file decides then.
    """

    path = Path(path)
    try:
        size = path.stat().st_size
        with open(path, "rb") as handle:
            header = handle.read(44)
    except OSError:
        return False

    if size == 0:
        # An empty file: not a single frame was written.  Asterisk writes
        # the header of a MixMonitor file with the first frame, so an empty
        # file is a recorder that never got any media - it is not a
        # finished recording.
        return False
    if len(header) < 44:
        # the header is not written yet (or the file is not a WAV file)
        return header[:4] != b"RIFF"
    if header[:4] != b"RIFF" or header[8:12] != b"WAVE":
        # not a WAV file: nothing to check
        return True

    data_length = int.from_bytes(header[40:44], "little")
    # the data of a MixMonitor file starts 44 bytes in
    return data_length + 44 == size


def raw_to_wav(
    raw_path: str | Path,
    wav_path: str | Path,
    sample_rate: int = 8000,
    channels: int = 2,
    sample_width: int = 2,
) -> WavInfo:
    """Wrap an interleaved raw PCM stream into a WAV file."""

    raw_path = Path(raw_path)
    wav_path = Path(wav_path)
    data = raw_path.read_bytes()
    frame_size = channels * sample_width
    if frame_size <= 0:
        raise AudioError("invalid audio format")
    remainder = len(data) % frame_size
    if remainder:
        # A partially written frame at the end of the file: drop it.
        data = data[: len(data) - remainder]
    if not data:
        raise AudioError(f"empty recording: {raw_path}")

    with wave.open(str(wav_path), "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(sample_width)
        out.setframerate(sample_rate)
        out.writeframes(data)
    return probe_wav(wav_path)


def _read_mono(handle: "wave.Wave_read", frames: int, width: int) -> bytes:
    """Read ``frames`` frames, padding with silence when the file is short."""

    data = handle.readframes(frames)
    needed = frames * width
    if len(data) < needed:
        data = data + b"\x00" * (needed - len(data))
    return data


def _interleave(left: bytes, right: bytes, width: int) -> bytes:
    """Interleave two mono streams into one stereo stream."""

    if width == 1:
        out = bytearray(len(left) + len(right))
        out[0::2] = left
        out[1::2] = right
        return bytes(out)
    if width == 2:
        a = array.array("h")
        a.frombytes(left)
        b = array.array("h")
        b.frombytes(right)
        if sys.byteorder == "big":
            a.byteswap()
            b.byteswap()
        out = array.array("h", bytes(2 * (len(a) + len(b))))
        out[0::2] = a
        out[1::2] = b
        if sys.byteorder == "big":
            out.byteswap()
        return out.tobytes()
    raise AudioError(f"unsupported sample width: {width}")


def merge_stereo(
    rx_path: str | Path,
    tx_path: str | Path,
    out_path: str | Path,
    rx_first: bool = True,
) -> WavInfo:
    """Merge the received/transmitted mono WAVs into one stereo WAV.

    ``rx_first`` controls the track order: True -> track 1 = received
    (what the described channel hears), track 2 = transmitted (what it says).
    """

    rx_path = Path(rx_path)
    tx_path = Path(tx_path)
    out_path = Path(out_path)

    for path in (rx_path, tx_path):
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise AudioError(f"cannot read the recording {path}: {exc}") from exc
        if size == 0:
            # An empty file: the recorder never got a single frame.  It
            # happens when the channel had no media at all.
            raise AudioError(f"the recording file is empty: {path}")

    try:
        rx, tx = wave.open(str(rx_path), "rb"), wave.open(str(tx_path), "rb")
    except (EOFError, wave.Error, OSError) as exc:
        # A file that is not a WAV file (an empty or a truncated one)
        raise AudioError(f"cannot read the recording: {exc}") from exc

    with rx, tx:
        if rx.getnchannels() != 1 or tx.getnchannels() != 1:
            raise AudioError("rx/tx recordings must be mono")
        rate = rx.getframerate()
        width = rx.getsampwidth()
        if tx.getframerate() != rate or tx.getsampwidth() != width:
            raise AudioError(
                "rx/tx format mismatch: "
                f"rx={rx.getframerate()}Hz/{width}B tx={tx.getframerate()}Hz/{tx.getsampwidth()}B"
            )
        frames = max(rx.getnframes(), tx.getnframes())
        rx_data = _read_mono(rx, frames, width)
        tx_data = _read_mono(tx, frames, width)

    payload = _interleave(rx_data, tx_data, width) if rx_first else _interleave(
        tx_data, rx_data, width
    )
    with wave.open(str(out_path), "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(width)
        out.setframerate(rate)
        out.writeframes(payload)
    return probe_wav(out_path)


def is_stable(path: str | Path, previous_size: Optional[int]) -> bool:
    """True when the file exists and did not grow since the previous check."""

    path = Path(path)
    if not path.exists():
        return False
    if previous_size is None:
        return False
    return path.stat().st_size == previous_size
