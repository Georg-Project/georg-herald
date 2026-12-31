"""Unit and template-parity tests for the optional Lambda EC2 wake-up kit."""

import base64
import hashlib
import hmac
import importlib.util
import json
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from _phones import SYNTHETIC_PHONE

REPO_ROOT = Path(__file__).resolve().parent.parent
HANDLER_PATH = REPO_ROOT / "deploy" / "lambda-wake" / "handler.py"
TEMPLATE_PATH = REPO_ROOT / "deploy" / "lambda-wake" / "template.yaml"
POLICY_PATH = REPO_ROOT / "deploy" / "lambda-wake" / "iam-policy.json"

spec = importlib.util.spec_from_file_location("lambda_wake_handler", HANDLER_PATH)
assert spec is not None and spec.loader is not None
lambda_wake = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = lambda_wake
spec.loader.exec_module(lambda_wake)
ORIGINAL_PROBE_HEALTHZ = lambda_wake._probe_healthz


class FakeEC2:
    def __init__(self, state: str = "stopped") -> None:
        self.state = state
        self.start_calls: list[list[str]] = []
        self.describe_calls = 0

    def describe_instances(self, InstanceIds: list[str]) -> dict[str, Any]:  # noqa: N802
        self.describe_calls += 1
        return {
            "Reservations": [
                {"Instances": [{"InstanceId": InstanceIds[0], "State": {"Name": self.state}}]}
            ]
        }

    def start_instances(self, InstanceIds: list[str]) -> dict[str, Any]:  # noqa: N802
        self.start_calls.append(InstanceIds)
        self.state = "pending"
        return {"StartingInstances": []}


@pytest.fixture()
def wake(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("HERALD_BASE_URL", "https://herald.example.test")
    monkeypatch.setenv("EC2_INSTANCE_ID", "i-0123456789abcdef0")
    monkeypatch.delenv("PLIVO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("HERALD_ORIGIN_URL", raising=False)
    monkeypatch.setattr(lambda_wake, "_ec2_client", FakeEC2())
    monkeypatch.setattr(lambda_wake, "_probe_healthz", lambda: False)
    return lambda_wake


def event(
    method: str = "GET",
    path: str = "/",
    query: str = "",
    body: bytes = b"",
    host: str = "wake.lambda-url.example.test",
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    merged_headers = {"host": host, "x-forwarded-proto": "https", **(headers or {})}
    return {
        "version": "2.0",
        "rawPath": path,
        "rawQueryString": query,
        "requestContext": {"http": {"method": method, "path": path}},
        "headers": merged_headers,
        "body": body.decode() if body else "",
        "isBase64Encoded": False,
    }


def response_xml(response: dict[str, Any]) -> ET.Element:
    assert response["headers"]["Content-Type"].startswith("application/xml")
    return ET.fromstring(response["body"])


def test_web_stopped_starts_instance_and_returns_waking_page(wake: Any) -> None:
    result = wake.lambda_handler(event(query="next=/drop/abc"), None)

    assert result["statusCode"] == 200
    assert wake._ec2_client.start_calls == [["i-0123456789abcdef0"]]
    assert result["headers"]["Cache-Control"] == "no-store"
    assert "Waking up Herald" in result["body"]
    assert 'http-equiv="refresh"' in result["body"]
    assert 'searchParams.set("status", "1")' in result["body"]


@pytest.mark.parametrize("state", ["pending", "running", "stopping"])
def test_web_booting_or_stopping_never_duplicate_starts(wake: Any, state: str) -> None:
    wake._ec2_client.state = state

    result = wake.lambda_handler(event(), None)

    assert result["statusCode"] == 200
    assert wake._ec2_client.start_calls == []
    assert "Waking up Herald" in result["body"]


def test_web_awake_redirects_to_safe_next_path(wake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wake, "_probe_healthz", lambda: True)

    result = wake.lambda_handler(event(query="next=/drop/recording%3Ftoken%3Dabc"), None)

    assert result["statusCode"] == 302
    assert result["headers"]["Location"] == (
        "https://herald.example.test/drop/recording?token=abc"
    )
    assert result["headers"]["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "hostile",
    ["//evil.com", "https://evil.com", "\\\\evil.com", "/\nevil.example"],
)
def test_web_open_redirects_are_sanitized_to_root(
    wake: Any, monkeypatch: pytest.MonkeyPatch, hostile: str
) -> None:
    monkeypatch.setattr(wake, "_probe_healthz", lambda: True)
    query = urllib.parse.urlencode({"next": hostile})

    result = wake.lambda_handler(event(query=query), None)

    assert result["statusCode"] == 302
    assert result["headers"]["Location"] == "https://herald.example.test/"


def test_status_json_reports_ready(wake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wake, "_probe_healthz", lambda: True)

    result = wake.lambda_handler(event(query="status=1"), None)

    assert result["statusCode"] == 200
    assert result["headers"]["Cache-Control"] == "no-store"
    assert json.loads(result["body"]) == {"ready": True, "state": "ready"}


@pytest.mark.parametrize("state", ["stopped", "pending", "stopping"])
def test_status_json_reports_booting_states(wake: Any, state: str) -> None:
    wake._ec2_client.state = state

    result = wake.lambda_handler(event(query="status=1"), None)

    assert json.loads(result["body"]) == {"ready": False, "state": state}


def test_health_probe_uses_configured_timeout(wake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: dict[str, Any] = {}

    class HealthyResponse:
        status = 200

        def __enter__(self) -> "HealthyResponse":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_urlopen(request: Any, timeout: int) -> HealthyResponse:
        calls["url"] = request.full_url
        calls["timeout"] = timeout
        return HealthyResponse()

    monkeypatch.setenv("WAKE_HEALTHZ_TIMEOUT_SECONDS", "2")
    monkeypatch.setattr(wake, "_probe_healthz", ORIGINAL_PROBE_HEALTHZ)
    monkeypatch.setattr(wake.urllib.request, "urlopen", fake_urlopen)

    assert wake._probe_healthz() is True
    assert calls == {"url": "https://herald.example.test/healthz", "timeout": 2}


def test_health_probe_failure_is_not_ready(wake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_urlopen(request: Any, timeout: int) -> None:
        raise OSError("synthetic network failure")

    monkeypatch.setattr(wake, "_probe_healthz", ORIGINAL_PROBE_HEALTHZ)
    monkeypatch.setattr(wake.urllib.request, "urlopen", failing_urlopen)

    assert wake._probe_healthz() is False


def test_plivo_awake_immediately_redirects_to_herald(
    wake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wake, "_probe_healthz", lambda: True)

    result = wake.lambda_handler(event("POST", "/plivo/answer"), None)
    root = response_xml(result)

    redirect = root.find("Redirect")
    assert redirect is not None
    assert redirect.attrib["method"] == "POST"
    assert redirect.text == (
        "https://herald.example.test/webhooks/plivo/voice/record/answer"
    )
    assert root.find("Speak") is None
    assert root.find("Wait") is None


def test_plivo_stopped_starts_and_holds_to_attempt_two(wake: Any) -> None:
    result = wake.lambda_handler(event("POST", "/plivo/answer"), None)
    root = response_xml(result)

    assert wake._ec2_client.start_calls == [["i-0123456789abcdef0"]]
    assert root.find("Speak") is not None
    assert "Waking up your church's recording system" in (root.findtext("Speak") or "")
    wait = root.find("Wait")
    assert wait is not None and wait.attrib == {"length": "20"}
    redirect = root.find("Redirect")
    assert redirect is not None
    assert redirect.text == "https://wake.lambda-url.example.test/plivo/answer?attempt=2"


def test_plivo_attempt_two_waits_without_repeating_intro(wake: Any) -> None:
    wake._ec2_client.state = "pending"

    result = wake.lambda_handler(event("POST", "/plivo/answer", "attempt=2"), None)
    root = response_xml(result)

    assert wake._ec2_client.start_calls == []
    assert root.find("Speak") is None
    assert root.find("Wait") is not None
    redirect = root.find("Redirect")
    assert redirect is not None and redirect.text is not None
    assert redirect.text.endswith("?attempt=3")


def test_plivo_attempt_three_hangs_up_politely(wake: Any) -> None:
    wake._ec2_client.state = "pending"

    result = wake.lambda_handler(event("POST", "/plivo/answer", "attempt=3"), None)
    root = response_xml(result)

    assert wake._ec2_client.start_calls == []
    assert "taking longer than expected" in (root.findtext("Speak") or "")
    assert root.find("Hangup") is not None
    assert root.find("Redirect") is None


def plivo_signature(
    url: str,
    body: bytes,
    token: str,
    nonce: str,
) -> str:
    """Sign with Plivo's documented V3 canonicalization (independent reimplementation)."""
    parsed = urllib.parse.urlsplit(url)
    base = urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, urllib.parse.unquote(parsed.path), "", "")
    )
    query_map = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    query_pairs = "&".join(
        f"{key}={query_map[key][0]}" for key in sorted(query_map)
    )
    params = dict(urllib.parse.parse_qsl(body.decode(), keep_blank_values=True))
    if query_pairs or params:
        base += f"?{query_pairs}"
    if query_pairs and params:
        base += "."
    for key in sorted(params):
        base += f"{key}{params[key]}"
    base += f".{nonce}"
    digest = hmac.new(token.encode(), base.encode(), hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def signed_plivo_event(
    token: str,
    *,
    signature: str | None = None,
    nonce: str = "nonce-123",
    query: str = "attempt=1",
) -> dict[str, Any]:
    body = urllib.parse.urlencode({"CallUUID": "call-1", "From": SYNTHETIC_PHONE}).encode()
    host = "wake.lambda-url.example.test"
    url = f"https://{host}/plivo/answer"
    if query:
        url += f"?{query}"
    valid_signature = signature or plivo_signature(url, body, token, nonce)
    return event(
        "POST",
        "/plivo/answer",
        query,
        body,
        host,
        {
            "content-type": "application/x-www-form-urlencoded",
            "x-plivo-signature-v3": valid_signature,
            "x-plivo-signature-v3-nonce": nonce,
        },
    )


def test_plivo_configured_token_accepts_valid_v3_signature(
    wake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "test-only-plivo-token"
    monkeypatch.setenv("PLIVO_AUTH_TOKEN", token)

    result = wake.lambda_handler(signed_plivo_event(token), None)

    assert result["statusCode"] == 200
    assert response_xml(result).find("Redirect") is not None


def test_plivo_configured_token_accepts_documented_v3_separators(
    wake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "test-only-plivo-token"
    nonce = "nonce-123"
    monkeypatch.setenv("PLIVO_AUTH_TOKEN", token)
    body = urllib.parse.urlencode({"CallUUID": "call-1", "From": SYNTHETIC_PHONE}).encode()
    params = dict(urllib.parse.parse_qsl(body.decode(), keep_blank_values=True))
    base = "https://wake.lambda-url.example.test/plivo/answer?"
    for key in sorted(params):
        base += f"{key}{params[key]}"
    base += f".{nonce}"
    digest = hmac.new(token.encode(), base.encode(), hashlib.sha256).digest()
    signature = base64.b64encode(digest).decode()
    signed = signed_plivo_event(token, signature=signature, nonce=nonce, query="")

    result = wake.lambda_handler(signed, None)

    assert result["statusCode"] == 200
    assert response_xml(result).find("Redirect") is not None


def test_plivo_configured_token_accepts_comma_separated_signature_list(
    wake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "test-only-plivo-token"
    monkeypatch.setenv("PLIVO_AUTH_TOKEN", token)
    unsigned = signed_plivo_event(token)
    valid_signature = unsigned["headers"]["x-plivo-signature-v3"]
    unsigned["headers"]["x-plivo-signature-v3"] = f"other-signature, {valid_signature}"

    result = wake.lambda_handler(unsigned, None)

    assert result["statusCode"] == 200


def test_plivo_configured_token_rejects_missing_signature(
    wake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PLIVO_AUTH_TOKEN", "test-only-plivo-token")

    result = wake.lambda_handler(event("POST", "/plivo/answer"), None)

    assert result["statusCode"] == 403


def test_plivo_configured_token_rejects_bad_signature(
    wake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "test-only-plivo-token"
    monkeypatch.setenv("PLIVO_AUTH_TOKEN", token)
    forged = signed_plivo_event(token, signature="bad-signature")

    result = wake.lambda_handler(forged, None)

    assert result["statusCode"] == 403


def test_plivo_configured_token_rejects_legacy_concatenation_signature(
    wake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Herald's pre-fix concatenation (no separators) must not validate."""
    token = "test-only-plivo-token"
    nonce = "nonce-123"
    monkeypatch.setenv("PLIVO_AUTH_TOKEN", token)
    body = urllib.parse.urlencode({"CallUUID": "call-1", "From": SYNTHETIC_PHONE}).encode()
    params = dict(urllib.parse.parse_qsl(body.decode(), keep_blank_values=True))
    url = "https://wake.lambda-url.example.test/plivo/answer?attempt=1"
    legacy_base = url
    for key in sorted(params):
        legacy_base += f"{key}{params[key]}"
    legacy_base += nonce
    digest = hmac.new(token.encode(), legacy_base.encode(), hashlib.sha256).digest()
    legacy_signature = base64.b64encode(digest).decode()
    forged = signed_plivo_event(token, signature=legacy_signature, nonce=nonce)

    result = wake.lambda_handler(forged, None)

    assert result["statusCode"] == 403


def test_plivo_mode_query_uses_plivo_flow(wake: Any) -> None:
    result = wake.lambda_handler(event("POST", "/", "mode=plivo"), None)
    root = response_xml(result)

    assert root.tag == "Response"
    redirect = root.find("Redirect")
    assert redirect is not None
    assert redirect.text == "https://wake.lambda-url.example.test/?mode=plivo&attempt=2"


def test_plivo_invalid_or_negative_attempt_restarts_at_first_attempt(wake: Any) -> None:
    for attempt in ("not-a-number", "-2"):
        result = wake.lambda_handler(event("POST", "/plivo/answer", f"attempt={attempt}"), None)
        redirect = response_xml(result).find("Redirect")

        assert redirect is not None
        assert redirect.text is not None and redirect.text.endswith("?attempt=2")


def test_configured_wait_and_health_timeout_are_bounded(wake: Any, monkeypatch) -> None:
    monkeypatch.setenv("WAKE_PLIVO_WAIT_SECONDS", "17")
    monkeypatch.setenv("WAKE_HEALTHZ_TIMEOUT_SECONDS", "not-an-int")

    assert wake._env_int("WAKE_PLIVO_WAIT_SECONDS", 20) == 17
    assert wake._env_int("WAKE_HEALTHZ_TIMEOUT_SECONDS", 3) == 3


def handler_env_names() -> set[str]:
    source = HANDLER_PATH.read_text()
    direct = re.findall(r'os\.environ\.get\("([A-Z0-9_]+)"', source)
    through_helper = re.findall(r'_env_int\("([A-Z0-9_]+)"', source)
    return set(direct + through_helper)


def validate_wake_template(template: str) -> list[str]:
    errors: list[str] = []
    start_match = re.search(
        r"Action:\s*ec2:StartInstances\s*\n\s*Resource:\s*(.+)",
        template,
    )
    if start_match is None:
        errors.append("missing scoped ec2:StartInstances statement")
    else:
        resource = start_match.group(1)
        if resource.strip() == "'*'" or resource.strip() == "*":
            errors.append("ec2:StartInstances must not use wildcard resource")
        if "instance/${InstanceId}" not in resource:
            errors.append("ec2:StartInstances must scope to the InstanceId instance ARN")

    for env_name in handler_env_names():
        if f"{env_name}:" not in template:
            errors.append(f"template missing environment variable {env_name}")
    if "Runtime: python3.12" not in template:
        errors.append("template must use Python 3.12")
    if "Code: handler.py" not in template:
        errors.append("template must package handler.py as the function artifact")
    if "AuthType: NONE" not in template:
        errors.append("template must create a public Function URL")
    return errors


def validate_iam_policy(policy: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    start_statements = []
    for statement in policy.get("Statement", []):
        actions = statement.get("Action", [])
        if isinstance(actions, str):
            actions = [actions]
        if "ec2:StartInstances" in actions:
            start_statements.append(statement)
    if not start_statements:
        return ["missing ec2:StartInstances statement"]
    for statement in start_statements:
        resource = str(statement.get("Resource", ""))
        if resource == "*":
            errors.append("ec2:StartInstances must not use wildcard resource")
        if not resource.startswith("arn:aws:ec2:REGION:ACCOUNT_ID:instance/INSTANCE_ID"):
            errors.append("ec2:StartInstances must use the placeholder instance ARN")
    return errors


def test_cloudformation_template_scopes_start_and_matches_handler_env() -> None:
    assert validate_wake_template(TEMPLATE_PATH.read_text()) == []


def test_cloudformation_template_exposes_plivo_answer_output() -> None:
    template = TEMPLATE_PATH.read_text()

    assert "PlivoAnswerUrl:" in template
    assert "plivo/answer" in template
    assert "FunctionName: herald-wake" in template


def test_cloudformation_template_grants_both_function_url_invoke_permissions() -> None:
    template = TEMPLATE_PATH.read_text()

    assert "Action: lambda:InvokeFunctionUrl" in template
    assert "Action: lambda:InvokeFunction\n" in template
    assert template.count("InvokedViaFunctionUrl: true") == 2


def test_manual_iam_policy_scopes_start_to_placeholder_instance() -> None:
    assert validate_iam_policy(json.loads(POLICY_PATH.read_text())) == []


def test_template_wildcard_start_drift_is_caught() -> None:
    drifted = TEMPLATE_PATH.read_text().replace(
        "Resource: !Sub 'arn:aws:ec2:${AWS::Region}:${AWS::AccountId}:instance/${InstanceId}'",
        "Resource: '*'",
        1,
    )

    errors = validate_wake_template(drifted)

    assert any("wildcard" in error for error in errors)


def test_template_missing_env_var_drift_is_caught() -> None:
    drifted = TEMPLATE_PATH.read_text().replace(
        "          HERALD_BASE_URL: !Ref HeraldBaseUrl\n", ""
    )

    errors = validate_wake_template(drifted)

    assert any("HERALD_BASE_URL" in error for error in errors)


def test_template_missing_timeout_env_var_drift_is_caught() -> None:
    drifted = TEMPLATE_PATH.read_text().replace(
        "          WAKE_HEALTHZ_TIMEOUT_SECONDS: !Ref WakeHealthzTimeoutSeconds\n", ""
    )

    errors = validate_wake_template(drifted)

    assert any("WAKE_HEALTHZ_TIMEOUT_SECONDS" in error for error in errors)


def test_manual_policy_wildcard_start_drift_is_caught() -> None:
    policy = json.loads(POLICY_PATH.read_text())
    policy["Statement"][0]["Resource"] = "*"

    errors = validate_iam_policy(policy)

    assert any("wildcard" in error for error in errors)


# -- Telnyx TeXML wake endpoint ----------------------------------------------


def telnyx_event(
    path: str = "/telnyx/answer",
    query: str = "",
    body: bytes = b"",
    headers: dict[str, str] | None = None,
):
    return event(method="POST", path=path, query=query, body=body, headers=headers)


def test_telnyx_awake_redirects_to_herald(wake, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lambda_wake, "_probe_healthz", lambda: True)
    response = lambda_wake.lambda_handler(telnyx_event(), None)
    assert response["statusCode"] == 200
    root = ET.fromstring(response["body"])
    redirect = root.find("Redirect")
    assert redirect is not None
    assert redirect.text == (
        "https://herald.example.test/webhooks/telnyx/voice/record/answer"
    )
    assert redirect.get("method") == "POST"


def test_telnyx_booting_pauses_and_retries(wake) -> None:
    response = lambda_wake.lambda_handler(telnyx_event(), None)
    assert response["statusCode"] == 200
    root = ET.fromstring(response["body"])
    say = root.find("Say")
    assert say is not None and "Waking up" in (say.text or "")
    pause = root.find("Pause")
    assert pause is not None and pause.get("length")
    redirect = root.find("Redirect")
    assert redirect is not None and "attempt=2" in (redirect.text or "")
    assert wake._ec2_client.start_calls  # instance start was requested


def test_telnyx_attempt_3_gives_up(wake) -> None:
    response = lambda_wake.lambda_handler(telnyx_event(query="attempt=3"), None)
    root = ET.fromstring(response["body"])
    say = root.find("Say")
    assert say is not None and "longer than expected" in (say.text or "")
    assert root.find("Hangup") is not None
    assert root.find("Redirect") is None


def test_telnyx_mode_query_param(wake) -> None:
    response = lambda_wake.lambda_handler(
        telnyx_event(path="/", query="mode=telnyx"), None
    )
    root = ET.fromstring(response["body"])
    redirect = root.find("Redirect")
    assert redirect is not None
    assert "mode=telnyx" in (redirect.text or "")


def test_telnyx_signature_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("cryptography")
    import time as _time

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    private = Ed25519PrivateKey.generate()
    public_b64 = base64.b64encode(
        private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode()
    monkeypatch.setenv("HERALD_BASE_URL", "https://herald.example.test")
    monkeypatch.setenv("EC2_INSTANCE_ID", "i-0123456789abcdef0")
    monkeypatch.setenv("TELNYX_PUBLIC_KEY", public_b64)
    monkeypatch.setattr(lambda_wake, "_ec2_client", FakeEC2())
    monkeypatch.setattr(lambda_wake, "_probe_healthz", lambda: True)

    body = b"CallSid=ca-1"
    ts = str(int(_time.time()))
    signature = base64.b64encode(private.sign(f"{ts}|".encode() + body)).decode()
    good = telnyx_event(
        body=body,
        headers={"telnyx-signature-ed25519": signature, "telnyx-timestamp": ts},
    )
    good["body"] = body.decode()
    response = lambda_wake.lambda_handler(good, None)
    assert response["statusCode"] == 200

    missing = telnyx_event(body=body)
    missing["body"] = body.decode()
    assert lambda_wake.lambda_handler(missing, None)["statusCode"] == 403

    wrong_key = Ed25519PrivateKey.generate()
    bad_sig = base64.b64encode(wrong_key.sign(f"{ts}|".encode() + body)).decode()
    bad = telnyx_event(
        body=body,
        headers={"telnyx-signature-ed25519": bad_sig, "telnyx-timestamp": ts},
    )
    bad["body"] = body.decode()
    assert lambda_wake.lambda_handler(bad, None)["statusCode"] == 403

    stale_ts = str(int(_time.time()) - 400)
    stale_sig = base64.b64encode(private.sign(f"{stale_ts}|".encode() + body)).decode()
    stale = telnyx_event(
        body=body,
        headers={"telnyx-signature-ed25519": stale_sig, "telnyx-timestamp": stale_ts},
    )
    stale["body"] = body.decode()
    assert lambda_wake.lambda_handler(stale, None)["statusCode"] == 403


def test_telnyx_template_output() -> None:
    template = TEMPLATE_PATH.read_text()
    assert "TelnyxAnswerUrl" in template
    assert "telnyx/answer" in template
    assert "TelnyxPublicKey" in template


# -- DEC-006: reserved /_georg_wake path -------------------------------------


def test_georg_wake_returns_503_html_and_starts_stopped_instance(wake) -> None:
    response = wake.lambda_handler(event(path="/_georg_wake"), None)

    assert response["statusCode"] == 503
    assert response["headers"]["Cache-Control"] == "no-store"
    assert response["headers"]["Content-Type"].startswith("text/html")
    assert '<meta http-equiv="refresh" content="5">' in response["body"]
    assert "Starting Georg Herald; this takes about a minute." in response["body"]
    assert "<script" not in response["body"]
    assert wake._ec2_client.start_calls == [["i-0123456789abcdef0"]]


def test_georg_wake_prefixed_paths_are_routed(wake) -> None:
    response = wake.lambda_handler(event(path="/_georg_wake/extra"), None)

    assert response["statusCode"] == 503
    assert "Starting Georg Herald" in response["body"]


def test_georg_wake_status_param_returns_200(wake) -> None:
    response = wake.lambda_handler(event(path="/_georg_wake", query="status=1"), None)

    assert response["statusCode"] == 200
    assert "Starting Georg Herald" in response["body"]


def test_georg_wake_pending_instance_is_not_restarted(wake) -> None:
    wake._ec2_client.state = "pending"

    response = wake.lambda_handler(event(path="/_georg_wake"), None)

    assert response["statusCode"] == 503
    assert wake._ec2_client.start_calls == []


# -- DEC-006: HERALD_ORIGIN_URL health-probe anti-loop ------------------------


def test_health_probe_prefers_origin_url_over_base_url(
    wake, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: dict[str, Any] = {}

    class HealthyResponse:
        status = 200

        def __enter__(self) -> "HealthyResponse":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_urlopen(request: Any, timeout: int) -> HealthyResponse:
        calls["url"] = request.full_url
        return HealthyResponse()

    monkeypatch.setenv("HERALD_ORIGIN_URL", "https://origin-herald.example.test/")
    monkeypatch.setattr(wake, "_probe_healthz", ORIGINAL_PROBE_HEALTHZ)
    monkeypatch.setattr(wake.urllib.request, "urlopen", fake_urlopen)

    assert wake._probe_healthz() is True
    assert calls["url"] == "https://origin-herald.example.test/healthz"


def test_health_probe_falls_back_to_base_url_when_origin_unset(
    wake, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: dict[str, Any] = {}

    class HealthyResponse:
        status = 200

        def __enter__(self) -> "HealthyResponse":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_urlopen(request: Any, timeout: int) -> HealthyResponse:
        calls["url"] = request.full_url
        return HealthyResponse()

    monkeypatch.setattr(wake, "_probe_healthz", ORIGINAL_PROBE_HEALTHZ)
    monkeypatch.setattr(wake.urllib.request, "urlopen", fake_urlopen)

    assert wake._probe_healthz() is True
    assert calls["url"] == "https://herald.example.test/healthz"


def test_telnyx_redirect_targets_base_url_even_with_origin_url(
    wake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERALD_ORIGIN_URL", "https://origin-herald.example.test")
    monkeypatch.setattr(wake, "_probe_healthz", lambda: True)

    response = wake.lambda_handler(telnyx_event(), None)
    redirect = ET.fromstring(response["body"]).find("Redirect")

    assert redirect is not None
    assert redirect.text == (
        "https://herald.example.test/webhooks/telnyx/voice/record/answer"
    )


def test_telnyx_booting_redirect_is_absolute_through_cloudfront_host(wake) -> None:
    """A CloudFront-fronted /telnyx/answer passes the public host header through,
    so the self-redirect stays on the public hostname for bounded retries."""
    response = wake.lambda_handler(
        telnyx_event(headers={"host": "herald.example.test"}), None
    )
    redirect = ET.fromstring(response["body"]).find("Redirect")

    assert redirect is not None
    assert redirect.text == "https://herald.example.test/telnyx/answer?attempt=2"


# -- DEC-006: CloudFront template parity --------------------------------------


def test_template_cloudfront_custom_error_responses_match_dec006() -> None:
    template = TEMPLATE_PATH.read_text()

    for code in ("502", "503", "504"):
        match = re.search(
            rf"ErrorCode:\s*{code}\s*\n\s*ResponsePagePath:\s*(.+)\n\s*ResponseCode:\s*(\d+)\s*\n\s*ErrorCachingMinTTL:\s*(\d+)",
            template,
        )
        assert match is not None, f"missing CustomErrorResponses entry for {code}"
        assert match.group(1).strip() == "/_georg_wake"
        assert match.group(2) == "503"
        assert match.group(3) == "0"


def test_template_cloudfront_uses_managed_caching_disabled_and_all_viewer_policies() -> None:
    template = TEMPLATE_PATH.read_text()

    assert "4135ea2d-6df8-44a3-9df3-4b5a84be39ad" in template  # CachingDisabled
    assert "b689b0a8-53d0-40ab-baf2-68738e2966ac" in template  # AllViewerExceptHostHeader


def test_template_cloudfront_wake_path_behaviors() -> None:
    template = TEMPLATE_PATH.read_text()

    assert "PathPattern: '/_georg_wake*'" in template
    telnyx = re.search(
        r"PathPattern: '/telnyx/answer\*'.*?AllowedMethods:(.*?)CachePolicyId:",
        template,
        re.DOTALL,
    )
    assert telnyx is not None
    assert "POST" in telnyx.group(1)
    plivo = re.search(
        r"PathPattern: '/plivo/answer\*'.*?AllowedMethods:(.*?)CachePolicyId:",
        template,
        re.DOTALL,
    )
    assert plivo is not None
    assert "POST" in plivo.group(1)
    georg_wake = re.search(
        r"PathPattern: '/_georg_wake\*'.*?AllowedMethods:(.*?)CachePolicyId:",
        template,
        re.DOTALL,
    )
    assert georg_wake is not None
    assert "POST" not in georg_wake.group(1)


def test_template_cloudfront_is_conditional_and_origin_is_https_only() -> None:
    template = TEMPLATE_PATH.read_text()

    assert "Condition: EnableCloudFront" in template
    assert "EnableCloudFront:" in template
    assert "OriginProtocolPolicy: https-only" in template
    assert re.search(r"Type: AWS::CloudFront::Distribution", template) is not None


def test_template_passes_herald_origin_url_env() -> None:
    template = TEMPLATE_PATH.read_text()

    assert "HeraldOriginUrl:" in template
    assert "HERALD_ORIGIN_URL: !Ref HeraldOriginUrl" in template


# -- DEC-006: boot-DNS ephemeral-IP publisher ---------------------------------

BOOT_DNS_SCRIPT = REPO_ROOT / "deploy" / "herald-boot-dns.sh"
BOOT_DNS_SERVICE = REPO_ROOT / "deploy" / "herald-boot-dns.service"
BOOT_DNS_POLICY = REPO_ROOT / "deploy" / "boot-dns-iam-policy.json"


def test_boot_dns_script_syntax_and_dec006_shape() -> None:
    import subprocess

    result = subprocess.run(
        ["bash", "-n", str(BOOT_DNS_SCRIPT)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr

    script = BOOT_DNS_SCRIPT.read_text()
    assert "/latest/api/token" in script  # IMDSv2 token
    assert "/latest/meta-data/public-ipv4" in script
    assert "change-resource-record-sets" in script
    assert '"TTL": 60' in script
    assert "/etc/default/herald-boot-dns" in script
    assert "HERALD_ROUTE53_ZONE_ID" in script
    assert "HERALD_ORIGIN_HOSTNAME" in script


def test_boot_dns_service_runs_once_after_network() -> None:
    service = BOOT_DNS_SERVICE.read_text()

    assert "Type=oneshot" in service
    assert "After=network-online.target" in service
    assert "Wants=network-online.target" in service


def test_boot_dns_iam_policy_is_least_privilege() -> None:
    policy = json.loads(BOOT_DNS_POLICY.read_text())

    upsert_statements = []
    for statement in policy.get("Statement", []):
        actions = statement.get("Action", [])
        if isinstance(actions, str):
            actions = [actions]
        if "route53:ChangeResourceRecordSets" in actions:
            upsert_statements.append(statement)
    assert len(upsert_statements) == 1
    statement = upsert_statements[0]
    assert statement["Resource"].startswith("arn:aws:route53:::hostedzone/")
    condition = statement.get("Condition", {}).get("ForAllValues:StringEquals", {})
    assert condition.get("route53:ChangeResourceRecordSetsNormalizedRecordNames"), (
        "route53:ChangeResourceRecordSets must be scoped by normalized record name"
    )
    assert condition.get("route53:ChangeResourceRecordSetsRecordTypes") == ["A"]
