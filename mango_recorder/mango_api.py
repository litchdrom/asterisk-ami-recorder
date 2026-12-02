"""Client for the MANGO OFFICE offline speech recognition endpoint.

Endpoint (MANGO OFFICE API, section 3.10.1):

    POST /vpbx/offline_record/recognize
    multipart/form-data:
        vpbx_api_key = <api key>
        sign         = <signature>
        json         = {"user_id": .., "from": .., "to": .., "direction": ..,
                        "created": "YYYY-MM-DD HH:MM:SS", "member_channel": ..,
                        "diarization": false}
        file         = <wav file>

The response contains ``result`` (1000 on success) and ``request_id``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

import requests

from .config import MangoConfig

# Result codes documented by MANGO OFFICE.
RESULT_MESSAGES: Dict[int, str] = {
    1000: "success",
    3100: "malformed request",
    3103: "missing mandatory parameter",
    3104: "parameter has an invalid format",
    3109: "value is larger than expected",
    3129: "wrong number of audio channels",
    3300: "object does not exist (member_id / device_code not found)",
    5000: "server error",
    5008: "service is not available",
    5228: "employee limit exceeded (5000 employees)",
}


class MangoApiError(RuntimeError):
    """The MANGO API refused the request."""



@dataclass
class CallMeta:
    """Everything MANGO needs to know about the call."""

    crmid: int
    direction: str
    from_number: str
    to_number: str
    created_utc: datetime
    member_channel: int
    diarization: bool = False
    member_id: Optional[int] = None

    def to_payload(self, id_field: str) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "from": self.from_number,
            "to": self.to_number,
            "direction": self.direction,
            "created": self.created_utc.strftime("%Y-%m-%d %H:%M:%S"),
            "member_channel": self.member_channel,
            "diarization": self.diarization,
        }
        if id_field == "member_id":
            payload["member_id"] = (
                self.member_id if self.member_id is not None else self.crmid
            )
        else:
            payload["user_id"] = self.crmid
        return payload


@dataclass
class UploadResult:
    """Outcome of one upload attempt."""

    ok: bool
    result_code: Optional[int] = None
    request_id: Optional[int] = None
    http_status: int = 0
    error: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict)


class MangoClient:
    """Thin multipart client for the MANGO OFFICE recognition API.

    Authentication (MANGO OFFICE API, "Уникальный код вашей АТС, ключ для
    создания подписи и параметр sign"):

        sign = sha256(vpbx_api_key + json + vpbx_api_salt)

    * ``vpbx_api_key``  - «Уникальный код вашей АТС»
    * ``vpbx_api_salt`` - «Ключ для создания подписи», it is **never** sent,
      it only signs the request
    * ``json``          - the exact body that is sent in the ``json`` field

    The signature is therefore calculated for every request; changing the body
    changes the signature.
    """

    def __init__(self, cfg: MangoConfig, log: logging.Logger) -> None:
        self.cfg = cfg
        self.log = log
        self.session = requests.Session()

    @staticmethod
    def serialize(payload: Dict[str, Any]) -> str:
        """The canonical JSON body: compact, ASCII only (like PHP json_encode)."""

        return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))

    def sign(self, json_body: str) -> str:
        """The electronic signature of the request."""

        if self.cfg.sign:
            # a static signature was configured explicitly
            return self.cfg.sign
        raw = f"{self.cfg.api_key}{json_body}{self.cfg.api_salt}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    @property
    def users_url(self) -> str:
        """The staff list endpoint (MANGO OFFICE API, section 3.7.1).

        It is derived from the recognition url so that both endpoints always
        point at the same installation, but it can be set explicitly.
        """

        if self.cfg.users_url:
            return self.cfg.users_url
        marker = "/vpbx/"
        index = self.cfg.url.find(marker)
        if index >= 0:
            return self.cfg.url[: index + len(marker)] + "config/users/request"
        return self.cfg.url.rsplit("/", 1)[0] + "/config/users/request"

    def post_signed(self, url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """POST a signed JSON body to a VPBX endpoint (without a file).

        The body is serialised once, so the bytes that are hashed are exactly
        the bytes that are sent and the signature always matches.
        """

        json_body = self.serialize(payload)
        data = {
            "vpbx_api_key": self.cfg.api_key,
            "sign": self.sign(json_body),
            "json": json_body,
        }
        try:
            response = self.session.post(
                url,
                data=data,
                timeout=self.cfg.timeout,
                verify=self.cfg.verify_tls,
            )
        except requests.RequestException as exc:
            raise MangoApiError(f"transport error: {exc}") from exc
        return self._json_body(response, url)

    def _json_body(self, response: "requests.Response", url: str) -> Dict[str, Any]:
        try:
            body = response.json()
        except ValueError:
            body = {"body": response.text[:500]}
        if not isinstance(body, dict):
            body = {"body": body}

        raw_code = body.get("result")
        try:
            code = int(raw_code)
        except (TypeError, ValueError):
            code = None

        if not response.ok:
            reason = RESULT_MESSAGES.get(code, f"HTTP {response.status_code}")
            raise MangoApiError(f"{reason} ({url})")
        if code is not None and code != 1000:
            raise MangoApiError(
                f"{RESULT_MESSAGES.get(code, f'unexpected result {raw_code!r}')} ({url})"
            )
        return body

    def upload(
        self,
        wav_path: str | Path,
        meta: Optional[CallMeta] = None,
        payload: Optional[Dict[str, Any]] = None,
        json_body: Optional[str] = None,
    ) -> UploadResult:
        """Send one WAV file to MANGO OFFICE.

        Either ``meta``, a ready made ``payload`` or the exact ``json_body``
        that was signed earlier must be given.
        """

        wav_path = Path(wav_path)
        if json_body is None:
            if payload is None:
                if meta is None:
                    raise ValueError("either meta, payload or json_body is required")
                payload = meta.to_payload(self.cfg.id_field)
            json_body = self.serialize(payload)

        data = {
            "vpbx_api_key": self.cfg.api_key,
            "sign": self.sign(json_body),
            "json": json_body,
        }

        last_error: Optional[str] = None
        for attempt in range(self.cfg.retries + 1):
            try:
                with open(wav_path, "rb") as handle:
                    response = self.session.post(
                        self.cfg.url,
                        files={"file": (wav_path.name, handle, "audio/wav")},
                        data=data,
                        timeout=self.cfg.timeout,
                        verify=self.cfg.verify_tls,
                    )
            except requests.RequestException as exc:
                last_error = f"transport error: {exc}"
                self.log.warning(
                    "mango upload attempt %d/%d failed: %s",
                    attempt + 1,
                    self.cfg.retries + 1,
                    exc,
                )
                time.sleep(min(2**attempt, 10))
                continue
            return self._parse(response)

        return UploadResult(
            ok=False,
            http_status=0,
            error=last_error or "upload failed",
        )

    def _parse(self, response: "requests.Response") -> UploadResult:
        if response.status_code == 413:
            return UploadResult(
                ok=False,
                http_status=413,
                error="HTTP 413: request entity too large (file or payload over the limit)",
                raw={},
            )

        try:
            body = response.json()
            if not isinstance(body, dict):
                body = {"body": body}
        except ValueError:
            body = {"body": response.text[:500]}

        raw_code = body.get("result")
        try:
            code = int(raw_code)
        except (TypeError, ValueError):
            code = None

        ok = response.ok and code == 1000
        error: Optional[str] = None
        if not ok:
            error = RESULT_MESSAGES.get(code, f"unexpected result {raw_code!r}")
            fields = body.get("fields")
            if isinstance(fields, dict):
                error += ": " + ", ".join(
                    f"{key}={value}" for key, value in sorted(fields.items())
                )
            if not response.ok:
                error = f"HTTP {response.status_code}: {error}"

        request_id = body.get("request_id")
        try:
            request_id = int(request_id)
        except (TypeError, ValueError):
            request_id = None

        return UploadResult(
            ok=ok,
            result_code=code,
            request_id=request_id,
            http_status=response.status_code,
            error=error,
            raw=body,
        )
