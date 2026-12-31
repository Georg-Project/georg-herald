"""Shared mock Telnyx API transport for auto-configuration UI tests."""

from __future__ import annotations

import httpx


def autoconfigure_transport(
    *,
    existing: bool = False,
    with_did: bool = True,
    fail_status: int | None = None,
    order_status: int | None = None,
    order_state: str = "success",
    pending_orders: bool = False,
) -> tuple[httpx.AsyncClient, list[httpx.Request]]:
    """Mock Telnyx API for auto-configuration.

    ``existing`` simulates a second run where same-named applications already
    exist; ``fail_status`` fails every request with that status code.
    """
    requests: list[httpx.Request] = []

    ovp_id = "ovp-1"
    cc_id = "cc-app-1"
    texml_id = "texml-app-1"

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if fail_status is not None:
            return httpx.Response(fail_status, json={"errors": [{"detail": "x"}]})
        path = request.url.path
        method = request.method
        if path == "/v2/outbound_voice_profiles":
            if method == "GET":
                rows = [{"id": ovp_id, "name": "Georg Herald Outbound"}] if existing else []
                return httpx.Response(200, json={"data": rows})
            return httpx.Response(200, json={"data": {"id": ovp_id}})
        if path == f"/v2/outbound_voice_profiles/{ovp_id}":
            return httpx.Response(200, json={"data": {"id": ovp_id}})
        if path == "/v2/call_control_applications":
            if method == "GET":
                rows = (
                    [{"id": cc_id, "application_name": "Georg Herald Voice"}] if existing else []
                )
                return httpx.Response(200, json={"data": rows})
            return httpx.Response(200, json={"data": {"id": cc_id}})
        if path == f"/v2/call_control_applications/{cc_id}":
            return httpx.Response(200, json={"data": {"id": cc_id}})
        if path == "/v2/texml_applications":
            if method == "GET":
                rows = (
                    [
                        {
                            "id": texml_id,
                            "friendly_name": "Georg Herald Dial-In",
                            "voice_url": "https://lambda.example.org/telnyx/answer",
                        }
                    ]
                    if existing
                    else []
                )
                return httpx.Response(200, json={"data": rows})
            return httpx.Response(200, json={"data": {"id": texml_id}})
        if path == f"/v2/texml_applications/{texml_id}":
            return httpx.Response(200, json={"data": {"id": texml_id}})
        if path == "/v2/phone_numbers" and method == "GET":
            rows = (
                [{"id": "pn-1", "phone_number": "+12025550143"}] if with_did else []
            )
            return httpx.Response(200, json={"data": rows})
        if path == "/v2/phone_numbers/pn-1":
            return httpx.Response(200, json={"data": {"id": "pn-1"}})
        if path == "/v2/available_phone_numbers" and method == "GET":
            return httpx.Response(
                200, json={"data": [{"phone_number": "+15125550199"}]}
            )
        if path == "/v2/number_orders" and method == "GET":
            rows = (
                [{"id": "order-pending-1", "status": "pending", "connection_id": texml_id}]
                if pending_orders
                else []
            )
            return httpx.Response(200, json={"data": rows})
        if path == "/v2/number_orders" and method == "POST":
            if order_status is not None:
                return httpx.Response(order_status, json={"errors": [{"detail": "secret-detail"}]})
            return httpx.Response(200, json={"data": {"id": "order-1", "status": order_state}})
        if path == "/v2/public_key" and method == "GET":
            return httpx.Response(200, json={"data": {"public": "fetched-ed25519-public-key"}})
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), requests


