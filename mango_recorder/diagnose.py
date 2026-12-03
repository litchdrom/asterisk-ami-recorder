"""Why does the MANGO OFFICE API answer HTTP 401?

The MANGO OFFICE API answers a **wrong request** with a 3xxx code inside the
JSON body (``3100``, ``3103``, ``3104``, ...) and an HTTP code of the 2xx or
4xx class.  **HTTP 401 comes from the authorisation layer** and has three
possible reasons:

1. the api key, the salt or the signature do not match,
2. the source IP address is not allowed for the API connector,
3. the quota of invalid requests is exceeded: MANGO allows **one** invalid
   request per two minutes, the second one inside that window is answered
   with HTTP 401 and every further request is rejected for two minutes.

Only the body of the answer tells them apart - and a recorder that retries
hides the real error (the 3xxx code) behind the 401 of the block.

So this module sends **exactly one** signed request and reports everything
about it: the status, the complete body, the negotiated TLS version and the
IP address this host uses to reach the API.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import socket
import ssl
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode, urlsplit

from .config import MangoConfig
from .mango_api import MangoClient

DEFAULT_TIMEOUT = 20
BODY_LIMIT = 4000

# The result codes of MANGO that are worth naming.
RESULT_MESSAGES: Dict[int, str] = {
    1000: "success",
    3100: "malformed request",
    3103: "missing mandatory parameter",
    3104: "parameter has an invalid format",
    3109: "value is larger than expected",
    3129: "wrong number of audio channels",
    3300: "object does not exist (member_id / device_code not found)",
    4001: "the command is not supported",
    5000: "server error",
    5008: "the service is not available",
    5201: "the API connector is not connected to the VPBX",
    5228: "employee limit exceeded (5000 employees)",
}


@dataclass
class Probe:
    """Everything that is known about one signed request."""

    url: str = ""
    status: int = 0
    reason: str = ""
    body: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    elapsed: float = 0.0
    tls_version: str = ""
    tls_cipher: str = ""
    local_ip: str = ""
    error: str = ""

    @property
    def json(self) -> Dict[str, Any]:
        """The body as a dict (empty when it is not JSON)."""

        try:
            data = json.loads(self.body)
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {"body": data}

    @property
    def result(self) -> Optional[int]:
        """The MANGO result code of the answer."""

        raw = self.json.get("result")
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None


@dataclass
class Verdict:
    """What the answer of the API means."""

    code: str
    title: str
    details: List[str] = field(default_factory=list)
    steps: List[str] = field(default_factory=list)


# --------------------------------------------------------------------- helpers


def fingerprint(value: str) -> str:
    """A safe way to show a secret: its length and a short hash."""

    if not value:
        return "(empty)"
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
    return f"sha256:{digest}, {len(value)} characters"


def local_source_ip(host: str, port: int = 443) -> str:
    """The IP address this host uses to reach the API.

    A UDP socket is never really connected, so no packet leaves the host,
    but the kernel picks the outgoing interface exactly like a TCP connection
    to the same address would use.  That is the address MANGO sees.
    """

    try:
        infos = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_DGRAM)
    except OSError:
        return ""

    for family, socktype, proto, _canon, address in infos:
        try:
            sock = socket.socket(family, socktype, proto)
        except OSError:
            continue
        try:
            sock.connect(address)
            ip = sock.getsockname()[0]
            if ip:
                return str(ip)
        except OSError:
            continue
        finally:
            sock.close()
    return ""


def sign_body(api_key: str, api_salt: str, json_body: str) -> str:
    """sign = sha256(vpbx_api_key + json + vpbx_api_salt)."""

    return hashlib.sha256(
        f"{api_key}{json_body}{api_salt}".encode("utf-8")
    ).hexdigest()


def serialize(payload: Dict[str, Any]) -> str:
    """The canonical JSON body: compact, ASCII only (like PHP json_encode)."""

    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


def _ssl_context(tls_max: str = "") -> ssl.SSLContext:
    """The TLS context, optionally capped at TLS 1.2.

    MANGO documents TLS 1.2; OpenSSL negotiates it down on its own, but a
    server that rejects the TLS 1.3 hello can be reached with ``tls_max``
    set to ``1.2``.
    """

    context = ssl.create_default_context()
    try:  # the same bundle that requests uses
        import certifi

        context.load_verify_locations(cafile=certifi.where())
    except Exception:  # pragma: no cover - certifi is a dependency of requests
        pass
    if tls_max == "1.2":
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.maximum_version = ssl.TLSVersion.TLSv1_2
    return context


def _multipart(fields: Dict[str, str], file_path: str) -> Tuple[bytes, str]:
    """The body of a multipart/form-data request with one file."""

    boundary = "----amr" + hashlib.sha1(os.urandom(16)).hexdigest()
    chunks: List[bytes] = []
    for name, value in fields.items():
        chunks.append(
            (
                f'--{boundary}\r\n'
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    file_name = os.path.basename(file_path)
    with open(file_path, "rb") as handle:
        content = handle.read()
    chunks.append(
        (
            f'--{boundary}\r\n'
            f'Content-Disposition: form-data; name="file"; filename="{file_name}"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(content)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


# ---------------------------------------------------------------------- probe


def probe(
    url: str,
    api_key: str,
    api_salt: str,
    payload: Optional[Dict[str, Any]] = None,
    json_body: Optional[str] = None,
    file_path: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT,
    tls_max: str = "",
) -> Probe:
    """Send exactly one signed request and report everything about it.

    ``file_path`` turns the request into a multipart upload (the recognition
    endpoint), otherwise the body is ``application/x-www-form-urlencoded``
    (the staff list endpoint).
    """

    result = Probe(url=url)
    if json_body is None:
        json_body = serialize(payload or {})
    fields = {
        "vpbx_api_key": api_key,
        "sign": sign_body(api_key, api_salt, json_body),
        "json": json_body,
    }

    parts = urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"

    connection = None
    started = time.monotonic()
    try:
        if parts.scheme == "https":
            connection = http.client.HTTPSConnection(
                host, port, timeout=timeout, context=_ssl_context(tls_max)
            )
        else:
            connection = http.client.HTTPConnection(host, port, timeout=timeout)

        if file_path:
            body, content_type = _multipart(fields, file_path)
        else:
            body = urlencode(fields).encode("utf-8")
            content_type = "application/x-www-form-urlencoded"

        connection.request(
            "POST",
            path,
            body=body,
            headers={
                "Content-Type": content_type,
                "Content-Length": str(len(body)),
                "User-Agent": "asterisk-ami-recorder/diagnose",
            },
        )
        response = connection.getresponse()
        result.status = response.status
        result.reason = response.reason
        result.headers = {key.lower(): value for key, value in response.getheaders()}
        raw = response.read()
        result.body = raw.decode("utf-8", "replace")[:BODY_LIMIT]
        sock = getattr(connection, "sock", None)
        if sock is not None:
            result.tls_version = sock.version() or ""
            cipher = sock.cipher()
            result.tls_cipher = cipher[0] if cipher else ""
    except Exception as exc:
        result.error = f"{type(exc).__name__}: {exc}"
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:  # pragma: no cover - best effort
                pass

    result.elapsed = time.monotonic() - started
    result.local_ip = local_source_ip(host, port)
    return result


# --------------------------------------------------------------------- verdict


def classify(result: Probe) -> Verdict:
    """What the answer of the API means, and what to do next."""

    if result.error:
        return Verdict(
            code="transport",
            title="the request did not reach MANGO",
            details=[result.error],
            steps=[
                "check the DNS and the route to app.mango-office.ru",
                "the MANGO API speaks TLS 1.2 - try --tls-max 1.2",
                "a proxy or a firewall may drop the connection",
            ],
        )

    code = result.result
    body = result.json
    message = body.get("message") if isinstance(body.get("message"), str) else ""
    fields = body.get("fields") if isinstance(body.get("fields"), dict) else {}

    if result.status == 401:
        details = [f"HTTP 401 {result.reason}".strip()]
        if message:
            details.append(message)
        return Verdict(
            code="unauthorized",
            title="the authorisation layer refused the request",
            details=details,
            steps=[
                "wait 2 minutes without a single request: MANGO allows one "
                "invalid request per two minutes and answers the second one "
                "with 401 - if the first answer was a 3xxx code, this 401 is "
                "only the block",
                "check «Уникальный код вашей АТС» (mango.api_key) and "
                "«Ключ для создания подписи» (mango.api_salt) in "
                "ВАТС -> Интеграции -> API коннектор - they are different "
                "strings, do not mix them up",
                "check that the source IP address of this host is allowed for "
                f"the API connector (this host uses {result.local_ip or '?'}; "
                "behind a router the address MANGO sees is the one of the "
                "router)",
                "check that the api key belongs to this ВАТС and was not "
                "regenerated",
            ],
        )

    if result.status == 404:
        return Verdict(
            code="endpoint",
            title="the endpoint does not exist",
            details=[f"HTTP 404 {result.reason}".strip()],
            steps=[
                "check the path of the endpoint - the staff list is "
                "/vpbx/config/users/request, the upload is "
                "/vpbx/offline_record/recognize",
                "an API connector that was never connected to this ВАТС does "
                "not know the method (result 5201)",
            ],
        )

    if result.status == 413:
        return Verdict(
            code="too_large",
            title="the request is too large",
            details=[f"HTTP 413 {result.reason}".strip()],
            steps=["the WAV may not exceed 100 MB"],
        )

    if code == 5201:
        return Verdict(
            code="connector",
            title="the API connector is not connected",
            details=["result 5201"],
            steps=[
                "connect the API connector in the personal account: "
                "ВАТС -> Интеграции -> API коннектор",
            ],
        )

    if code is not None and code != 1000:
        details = [f"result {code}: {RESULT_MESSAGES.get(code, 'unknown code')}"]
        if fields:
            details.append(
                "the server named the wrong fields: "
                + ", ".join(f"{key}={value}" for key, value in sorted(fields.items()))
            )
        return Verdict(
            code="invalid_request",
            title="the request itself is invalid",
            details=details,
            steps=[
                "the credentials were accepted - the problem is the request",
                "check the fields the server named above",
                "the body that was signed is exactly the body that was sent - "
                "never reformat it between the signature and the request",
            ],
        )

    if 200 <= result.status < 300:
        return Verdict(
            code="ok",
            title="the API accepted the request",
            details=[f"HTTP {result.status} {result.reason}".strip()],
            steps=["the api key, the salt, the signature and the source IP are fine"],
        )

    return Verdict(
        code="error",
        title=f"unexpected answer: HTTP {result.status}",
        details=[result.reason or ""],
        steps=["the body of the answer says more:", result.body[:500]],
    )


# ---------------------------------------------------------------------- doctor


def doctor(
    cfg: MangoConfig,
    endpoint: str = "users",
    payload: Optional[Dict[str, Any]] = None,
    wav_path: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT,
    tls_max: str = "",
    wait: int = 0,
    send: bool = True,
    write: Optional[Any] = None,
) -> int:
    """The report of one signed request (and the local checks around it).

    Everything is written while it happens - the report must not wait for
    the end of the run, otherwise a long ``--wait`` looks like a hang.
    """

    def emit(text: str = "") -> None:
        if write is None:
            print(text, flush=True)
        else:
            write(text)

    users_url = MangoClient(cfg, logging.getLogger("mango_recorder.diagnose")).users_url

    emit("MANGO OFFICE API diagnosis")
    emit("===========================")
    emit(f"upload url:    {cfg.url}")
    emit(f"staff list:    {users_url}")
    emit(f"api key:       {fingerprint(cfg.api_key)}")
    emit(f"api salt:      {fingerprint(cfg.api_salt)}")
    emit(f"static sign:   {'yes' if cfg.sign else 'no (it is calculated)'}")

    if endpoint == "users":
        url = users_url
        body = payload if payload is not None else {"ext_fields": ["general.user_id"]}
    else:
        url = cfg.url
        body = payload if payload is not None else {}

    if not send:
        emit("")
        emit("no request was sent (--no-request).")
        return 0

    if wait > 0:
        emit("")
        emit(f"waiting {wait} s, so that the block of MANGO is over ...")
        emit("(Ctrl+C aborts - no request was sent yet)")
        time.sleep(wait)

    json_body = serialize(body)
    emit("")
    emit(f"request:       POST {url}")
    emit(f"body:          {json_body}")
    emit(
        "sign:          sha256(api_key + json + api_salt) = "
        f"{sign_body(cfg.api_key, cfg.api_salt, json_body)[:16]}..."
    )
    emit("sending ...")

    result = probe(
        url,
        cfg.api_key,
        cfg.api_salt,
        json_body=json_body,
        file_path=wav_path,
        timeout=timeout,
        tls_max=tls_max,
    )

    emit(f"elapsed:       {result.elapsed:.2f} s")
    if result.local_ip:
        emit(f"source ip:     {result.local_ip}")
    if result.tls_version:
        emit(f"tls:           {result.tls_version} {result.tls_cipher}".rstrip())
    emit(f"status:        HTTP {result.status} {result.reason}".rstrip())
    if result.body:
        emit(f"body:          {result.body}")

    verdict = classify(result)
    emit("")
    emit(f"-> {verdict.title} [{verdict.code}]")
    for item in verdict.details:
        if item:
            emit(f"   {item}")
    if verdict.steps:
        emit("")
        emit("what to do:")
        for step in verdict.steps:
            emit(f"   - {step}")

    return 0 if verdict.code == "ok" else 1
