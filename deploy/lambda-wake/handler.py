# SPDX-License-Identifier: AGPL-3.0-only
"""AWS Lambda entry point that wakes a self-hosted Herald EC2 instance."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import importlib
import json
import os
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any, Protocol, cast

boto3: Any
try:  # boto3 is pre-installed in the AWS Lambda Python runtime.
    boto3 = importlib.import_module("boto3")
except ImportError:  # pragma: no cover - exercised only outside AWS
    boto3 = None

# Lambda Python 3.12 stdlib has no Ed25519 implementation. When the optional
# ``cryptography`` package is not bundled into the deployment zip, Telnyx
# signature verification is skipped entirely (documented in ADR 0006); the
# wake endpoint itself carries no secrets and only redirects or pauses.
try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
except ImportError:  # pragma: no cover - depends on deployment packaging
    Ed25519PublicKey = None

DEFAULT_HEALTHZ_TIMEOUT_SECONDS = 3
DEFAULT_PLIVO_WAIT_SECONDS = 20
HERALD_ANSWER_PATH = "/webhooks/plivo/voice/record/answer"
HERALD_TELNYX_ANSWER_PATH = "/webhooks/telnyx/voice/record/answer"

Response = dict[str, Any]
Event = dict[str, Any]


class EC2Client(Protocol):
    def describe_instances(self, InstanceIds: list[str]) -> dict[str, Any]: ...  # noqa: N802

    def start_instances(self, InstanceIds: list[str]) -> dict[str, Any]: ...  # noqa: N802


_ec2_client: EC2Client | None = None


def _env_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return max(1, value)


def _herald_base_url() -> str:
    return os.environ.get("HERALD_BASE_URL", "").rstrip("/")


def _herald_origin_url() -> str:
    """Direct EC2 origin URL used for health probes.

    When CloudFront fronts ``HERALD_BASE_URL`` with ``CustomErrorResponses``
    pointing at ``/_georg_wake``, probing ``HERALD_BASE_URL/healthz`` would loop
    back into the wake Lambda itself. ``HERALD_ORIGIN_URL`` (the ephemeral-IP
    origin record, e.g. ``https://origin-herald.example.org``) bypasses
    CloudFront; it falls back to ``HERALD_BASE_URL`` when unset.
    """
    origin = os.environ.get("HERALD_ORIGIN_URL", "").rstrip("/")
    return origin or _herald_base_url()


def _instance_id() -> str:
    return os.environ.get("EC2_INSTANCE_ID", "")


def _ec2() -> EC2Client:
    global _ec2_client
    if _ec2_client is None:
        if boto3 is None:
            raise RuntimeError("boto3 is unavailable")
        _ec2_client = cast(EC2Client, boto3.client("ec2"))
    return _ec2_client


def _response(
    status_code: int,
    body: str,
    content_type: str = "text/plain; charset=utf-8",
    headers: dict[str, str] | None = None,
) -> Response:
    response_headers = {"Content-Type": content_type}
    if headers:
        response_headers.update(headers)
    return {
        "statusCode": status_code,
        "headers": response_headers,
        "body": body,
        "isBase64Encoded": False,
    }


def _redirect(location: str) -> Response:
    return _response(
        302,
        "",
        headers={"Location": location, "Cache-Control": "no-store"},
    )


def _xml_response(root: ET.Element, status_code: int = 200) -> Response:
    body = ET.tostring(root, encoding="unicode", xml_declaration=True)
    return _response(status_code, body, "application/xml; charset=utf-8")


def _probe_healthz() -> bool:
    base_url = _herald_origin_url()
    if not base_url:
        return False
    timeout = _env_int("WAKE_HEALTHZ_TIMEOUT_SECONDS", DEFAULT_HEALTHZ_TIMEOUT_SECONDS)
    request = urllib.request.Request(
        f"{base_url}/healthz",
        headers={"User-Agent": "herald-lambda-wake/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status) == 200
    except (OSError, ValueError):
        return False


def _instance_state() -> str:
    instance_id = _instance_id()
    if not instance_id:
        return "unknown"
    try:
        result = _ec2().describe_instances(InstanceIds=[instance_id])
        for reservation in result.get("Reservations", []):
            for instance in reservation.get("Instances", []):
                return str(instance.get("State", {}).get("Name", "unknown"))
    except Exception as exc:
        print("herald-wake describe_instances failed:", type(exc).__name__)
        return "unknown"
    return "unknown"


def _start_instance() -> None:
    instance_id = _instance_id()
    if not instance_id:
        return
    try:
        _ec2().start_instances(InstanceIds=[instance_id])
    except Exception as exc:
        # The waiting page retries safely; never expose operational details to callers.
        print("herald-wake start_instances failed:", type(exc).__name__)


def _query(event: Event) -> dict[str, list[str]]:
    raw_query = str(event.get("rawQueryString") or "")
    if not raw_query and "queryStringParameters" in event:
        return {
            str(key): [str(value)]
            for key, value in (event.get("queryStringParameters") or {}).items()
            if value is not None
        }
    return urllib.parse.parse_qs(raw_query, keep_blank_values=True)


def _first_query_value(query: dict[str, list[str]], name: str, default: str = "") -> str:
    values = query.get(name)
    return values[0] if values else default


def _method(event: Event) -> str:
    http = event.get("requestContext", {}).get("http", {})
    return str(http.get("method") or event.get("httpMethod") or "GET").upper()


def _path(event: Event) -> str:
    return str(event.get("rawPath") or event.get("path") or "/")


def _body(event: Event) -> bytes:
    body = event.get("body") or ""
    if isinstance(body, bytes):
        return body
    body_text = str(body)
    if event.get("isBase64Encoded"):
        return base64.b64decode(body_text)
    return body_text.encode()


def _safe_next_path(value: str) -> str:
    has_control_character = any(ord(character) < 32 or ord(character) == 127 for character in value)
    if (
        not value.startswith("/")
        or value.startswith("//")
        or "\\" in value
        or has_control_character
    ):
        return "/"
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme or parsed.netloc:
        return "/"
    return value


def _instance_status() -> tuple[bool, str]:
    if _probe_healthz():
        return True, "ready"
    return False, _instance_state()


def _waking_html(next_path: str) -> str:
    escaped_next = html.escape(next_path, quote=True)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="5">
  <title>Waking up Herald</title>
  <style>
    body {{ margin: 0; min-height: 100vh; display: grid; place-items: center;
      font-family: system-ui, sans-serif; background: #f6f1e8; color: #25313c; }}
    main {{ max-width: 34rem; padding: 2rem; text-align: center; }}
    .spinner {{ width: 3rem; height: 3rem; margin: 0 auto 1rem; border: .35rem solid #d8c9aa;
      border-top-color: #536c84; border-radius: 50%; animation: spin 1s linear infinite; }}
    @keyframes spin {{ to {{ transform: rotate(360deg); }} }}
  </style>
</head>
<body>
  <main>
    <div class="spinner" aria-hidden="true"></div>
    <h1>Waking up Herald</h1>
    <p>Your church's recording system is starting. This usually takes less than a minute.</p>
    <p>This page will continue automatically when Herald is ready.</p>
  </main>
  <script>
    const currentUrl = new URL(window.location.href);
    const statusUrl = new URL(window.location.href);
    statusUrl.searchParams.set("status", "1");
    async function checkReady() {{
      try {{
        const response = await fetch(statusUrl, {{cache: "no-store"}});
        if (response.ok) {{
          const status = await response.json();
          if (status.ready) {{
            currentUrl.searchParams.delete("status");
            window.location.replace(currentUrl.toString());
            return;
          }}
        }}
      }} catch (_error) {{}}
      window.setTimeout(checkReady, 3000);
    }}
    window.setTimeout(checkReady, 1000);
  </script>
  <noscript><p><a href="{escaped_next}">Continue once Herald has started</a></p></noscript>
</body>
</html>"""


def _waking_page(next_path: str) -> Response:
    return _response(
        200,
        _waking_html(next_path),
        "text/html; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


def _request_url(event: Event) -> str:
    headers = {str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()}
    host = headers.get("host", "")
    proto = headers.get("x-forwarded-proto", "https")
    raw_query = str(event.get("rawQueryString") or "")
    url = f"{proto}://{host}{_path(event)}"
    if raw_query:
        url += f"?{raw_query}"
    return url


def _sign_plivo_base(base: str, token: str) -> str:
    digest = hmac.new(token.encode(), base.encode(), hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def _canonical_plivo_v3_base(url: str, params: dict[str, list[str]]) -> str:
    """Build Plivo's documented V3 POST base string, including separators."""
    parsed = urllib.parse.urlsplit(url)
    decoded_path = urllib.parse.unquote(parsed.path)
    base = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, decoded_path, "", ""))

    query_params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    query_pairs = []
    for key in sorted(query_params):
        values = query_params[key]
        query_pairs.append(f"{key}={values[0] if values else ''}")
    query_string = "&".join(query_pairs)

    if query_string:
        base += f"?{query_string}"
    elif params:
        base += "?"
    if query_string and params:
        base += "."

    for key in sorted(params):
        for value in sorted(params[key]):
            base += f"{key}{value}"
    return base


def _verify_plivo_signature(event: Event, body: bytes) -> bool:
    token = os.environ.get("PLIVO_AUTH_TOKEN", "")
    if not token:
        return True
    headers = {str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()}
    signature_header = headers.get("x-plivo-signature-v3")
    if not signature_header:
        return False
    content_type = headers.get("content-type", "")
    params: dict[str, list[str]] = {}
    if body and "application/x-www-form-urlencoded" in content_type:
        try:
            pairs = urllib.parse.parse_qsl(body.decode(), keep_blank_values=True)
        except UnicodeDecodeError:
            return False
        for key, value in pairs:
            params.setdefault(key, []).append(value)

    url = _request_url(event)
    nonce = headers.get("x-plivo-signature-v3-nonce")
    expected: list[str] = []
    if nonce is not None:
        canonical_base = _canonical_plivo_v3_base(url, params) + f".{nonce}"
        expected.append(_sign_plivo_base(canonical_base, token))
    else:
        legacy_base = url
        legacy_params = {key: values[-1] for key, values in params.items() if values}
        for key in sorted(legacy_params):
            legacy_base += f"{key}{legacy_params[key]}"
        expected.append(_sign_plivo_base(legacy_base, token))

    signatures = [part.strip() for part in signature_header.split(",")]
    return any(
        hmac.compare_digest(candidate, signature)
        for candidate in expected
        for signature in signatures
    )


def _plivo_self_url(
    event: Event, attempt: int, include_mode: bool = False, mode: str = "plivo"
) -> str:
    headers = {str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()}
    host = headers.get("host", "")
    proto = headers.get("x-forwarded-proto", "https")
    query = f"attempt={attempt}"
    if include_mode:
        query = f"mode={mode}&{query}"
    return f"{proto}://{host}{_path(event)}?{query}"


def _plivo_response(event: Event, query: dict[str, list[str]]) -> Response:
    if not _verify_plivo_signature(event, _body(event)):
        return _response(403, "Forbidden")
    ready, state = _instance_status()
    base_url = _herald_base_url()
    root = ET.Element("Response")
    if ready:
        redirect = ET.SubElement(root, "Redirect", method="POST")
        redirect.text = f"{base_url}{HERALD_ANSWER_PATH}"
        return _xml_response(root)

    if state == "stopped":
        _start_instance()

    try:
        attempt = int(_first_query_value(query, "attempt", "1"))
    except ValueError:
        attempt = 1
    attempt = max(1, attempt)
    wait_seconds = str(_env_int("WAKE_PLIVO_WAIT_SECONDS", DEFAULT_PLIVO_WAIT_SECONDS))

    if attempt < 3:
        if attempt == 1:
            speak = ET.SubElement(root, "Speak")
            speak.text = "Waking up your church's recording system. Please hold."
        ET.SubElement(root, "Wait", length=wait_seconds)
        redirect = ET.SubElement(root, "Redirect", method="POST")
        redirect.text = _plivo_self_url(
            event, attempt + 1, include_mode=_first_query_value(query, "mode") == "plivo"
        )
    else:
        speak = ET.SubElement(root, "Speak")
        speak.text = (
            "The recording system is taking longer than expected to start. "
            "Please hang up and try again in one minute."
        )
        ET.SubElement(root, "Hangup")
    return _xml_response(root)


def _web_response(event: Event, query: dict[str, list[str]]) -> Response:
    next_path = _safe_next_path(_first_query_value(query, "next", "/"))
    ready, state = _instance_status()
    if _first_query_value(query, "status"):
        return _response(
            200,
            json.dumps({"ready": ready, "state": state}),
            "application/json",
            headers={"Cache-Control": "no-store"},
        )
    if ready:
        return _redirect(f"{_herald_base_url()}{next_path}")
    if state == "stopped":
        _start_instance()
    return _waking_page(next_path)


TELNYX_SIGNATURE_TOLERANCE_SECONDS = 300


def _verify_telnyx_signature(event: Event, body: bytes) -> bool:
    """Optional Telnyx Ed25519 webhook verification.

    Returns True (verification skipped) when TELNYX_PUBLIC_KEY is unset or the
    optional ``cryptography`` package is not bundled; fails closed otherwise.
    """
    public_key_b64 = os.environ.get("TELNYX_PUBLIC_KEY", "")
    if not public_key_b64 or Ed25519PublicKey is None:
        return True
    headers = {str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()}
    signature = headers.get("telnyx-signature-ed25519")
    timestamp = headers.get("telnyx-timestamp")
    if not signature or not timestamp:
        return False
    try:
        ts = int(timestamp.strip())
    except ValueError:
        return False
    import time as _time

    if abs(_time.time() - ts) > TELNYX_SIGNATURE_TOLERANCE_SECONDS:
        return False
    try:
        signature_bytes = base64.b64decode(signature, validate=True)
        key_bytes = base64.b64decode(public_key_b64, validate=True)
        public_key = Ed25519PublicKey.from_public_bytes(key_bytes)
        public_key.verify(signature_bytes, f"{timestamp}|".encode() + body)
    except Exception:
        return False
    return True


def _telnyx_response(event: Event, query: dict[str, list[str]]) -> Response:
    if not _verify_telnyx_signature(event, _body(event)):
        return _response(403, "Forbidden")
    ready, state = _instance_status()
    base_url = _herald_base_url()
    root = ET.Element("Response")
    if ready:
        redirect = ET.SubElement(root, "Redirect", method="POST")
        redirect.text = f"{base_url}{HERALD_TELNYX_ANSWER_PATH}"
        return _xml_response(root)

    if state == "stopped":
        _start_instance()

    try:
        attempt = int(_first_query_value(query, "attempt", "1"))
    except ValueError:
        attempt = 1
    attempt = max(1, attempt)
    wait_seconds = str(_env_int("WAKE_PLIVO_WAIT_SECONDS", DEFAULT_PLIVO_WAIT_SECONDS))

    if attempt < 3:
        if attempt == 1:
            say = ET.SubElement(root, "Say")
            say.text = "Waking up your church's recording system. Please hold."
        ET.SubElement(root, "Pause", length=wait_seconds)
        redirect = ET.SubElement(root, "Redirect", method="POST")
        redirect.text = _plivo_self_url(
            event,
            attempt + 1,
            include_mode=_first_query_value(query, "mode") == "telnyx",
            mode="telnyx",
        )
    else:
        say = ET.SubElement(root, "Say")
        say.text = (
            "The recording system is taking longer than expected to start. "
            "Please hang up and try again in one minute."
        )
        ET.SubElement(root, "Hangup")
    return _xml_response(root)


GEORG_WAKE_PATH = "/_georg_wake"


def _georg_wake_html() -> str:
    """Zero-JS wake page served through CloudFront CustomErrorResponses.

    CloudFront serves this body for the *original* browser URL on a 502/503/504
    origin error, so the ``meta refresh`` reloads exactly the page the visitor
    asked for. No JavaScript means it survives a strict Content-Security-Policy.
    """
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="5">
  <title>Starting Georg Herald</title>
</head>
<body>
  <p>Starting Georg Herald; this takes about a minute.</p>
</body>
</html>"""


def _georg_wake_response(query: dict[str, list[str]]) -> Response:
    _ready, state = _instance_status()
    if state == "stopped":
        _start_instance()
    status_code = 200 if _first_query_value(query, "status") else 503
    return _response(
        status_code,
        _georg_wake_html(),
        "text/html; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


def lambda_handler(event: Event, context: Any) -> Response:  # noqa: ARG001
    query = _query(event)
    if _path(event).startswith(GEORG_WAKE_PATH):
        return _georg_wake_response(query)
    is_plivo = _method(event) == "POST" and (
        _path(event) == "/plivo/answer" or _first_query_value(query, "mode") == "plivo"
    )
    if is_plivo:
        return _plivo_response(event, query)
    is_telnyx = _method(event) == "POST" and (
        _path(event) == "/telnyx/answer" or _first_query_value(query, "mode") == "telnyx"
    )
    if is_telnyx:
        return _telnyx_response(event, query)
    return _web_response(event, query)


handler = lambda_handler
