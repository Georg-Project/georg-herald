from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class MpcCallResult:
    call_uuid: str
    mpc_name: str


@dataclass(frozen=True)
class SmsResult:
    message_uuid: str


@dataclass(frozen=True)
class DndBlockedSmsRecord:
    to_number: str
    message_time: datetime
    message_uuid: str = ""
    from_number: str = ""


@dataclass(frozen=True)
class CallerIdVerificationResult:
    verification_id: str


@dataclass(frozen=True)
class TenDlcReadiness:
    ready: bool
    status: str
    missing_requirements: tuple[str, ...] = ()


@dataclass(frozen=True)
class WebhookSignatureResult:
    valid: bool


class TelephonyProvider(Protocol):
    """Telephony seam isolating BYO Plivo from future managed sub-accounts."""

    async def start_mpc_call(
        self,
        to_e164: str,
        caller_id: str,
        answer_url: str,
        stay_alone: bool = True,
    ) -> MpcCallResult: ...

    async def play_mpc_audio(self, mpc_name: str, call_uuid: str, audio_url: str) -> None: ...

    async def stop_mpc_audio(self, mpc_name: str, call_uuid: str) -> None: ...

    async def end_mpc(self, mpc_name: str) -> None: ...

    async def send_sms(self, to_e164: str, from_number: str, body: str) -> SmsResult: ...

    async def list_dnd_blocked_messages(
        self, since: datetime, from_number: str | None = None
    ) -> list[DndBlockedSmsRecord]: ...

    async def initiate_caller_id_verification(
        self, phone_e164: str, method: str = "call", extension: str | None = None
    ) -> CallerIdVerificationResult: ...

    async def verify_caller_id_otp(self, verification_id: str, otp: str) -> bool: ...

    async def check_10dlc_readiness(self, from_number: str) -> TenDlcReadiness: ...

    def verify_webhook_signature(
        self, url: str, body: bytes, signature: str | None, auth_token: str
    ) -> bool: ...


class MockTelephonyProvider:
    """Deterministic offline provider used in tests and local development."""

    def __init__(self) -> None:
        self.calls: list[dict[str, str | bool]] = []
        self.messages: list[dict[str, str]] = []
        self.dnd_blocked_messages: list[DndBlockedSmsRecord] = []
        self._counter = 0

    def _next(self, prefix: str) -> str:
        self._counter += 1
        return f"mock-{prefix}-{self._counter}"

    async def start_mpc_call(
        self, to_e164: str, caller_id: str, answer_url: str, stay_alone: bool = True
    ) -> MpcCallResult:
        call_uuid = self._next("call")
        mpc_name = self._next("mpc")
        self.calls.append(
            {
                "to": to_e164,
                "caller_id": caller_id,
                "answer_url": answer_url,
                "stay_alone": stay_alone,
                "call_uuid": call_uuid,
                "mpc_name": mpc_name,
            }
        )
        return MpcCallResult(call_uuid=call_uuid, mpc_name=mpc_name)

    async def play_mpc_audio(self, mpc_name: str, call_uuid: str, audio_url: str) -> None:
        return None

    async def stop_mpc_audio(self, mpc_name: str, call_uuid: str) -> None:
        return None

    async def end_mpc(self, mpc_name: str) -> None:
        return None

    async def send_sms(self, to_e164: str, from_number: str, body: str) -> SmsResult:
        message_uuid = self._next("message")
        self.messages.append({"to": to_e164, "from": from_number, "body": body})
        return SmsResult(message_uuid=message_uuid)

    async def list_dnd_blocked_messages(
        self, since: datetime, from_number: str | None = None
    ) -> list[DndBlockedSmsRecord]:
        return sorted(
            (
                record
                for record in self.dnd_blocked_messages
                if record.message_time > since
                and (
                    from_number is None
                    or not record.from_number
                    or record.from_number.lstrip("+") == from_number.lstrip("+")
                )
            ),
            key=lambda record: (record.message_time, record.message_uuid),
        )

    async def initiate_caller_id_verification(
        self, phone_e164: str, method: str = "call", extension: str | None = None
    ) -> CallerIdVerificationResult:
        return CallerIdVerificationResult(verification_id=self._next("verification"))

    async def verify_caller_id_otp(self, verification_id: str, otp: str) -> bool:
        return bool(verification_id and otp)

    async def check_10dlc_readiness(self, from_number: str) -> TenDlcReadiness:
        return TenDlcReadiness(
            ready=False, status="unconfigured", missing_requirements=("brand", "campaign")
        )

    def verify_webhook_signature(
        self, url: str, body: bytes, signature: str | None, auth_token: str
    ) -> bool:
        return signature == "valid"
