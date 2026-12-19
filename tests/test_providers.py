from herald.providers.telephony import MockTelephonyProvider, TelephonyProvider


async def test_mock_telephony_provider() -> None:
    provider: TelephonyProvider = MockTelephonyProvider()
    call = await provider.start_mpc_call(
        "+15551234567", "+15557654321", "https://example.test/answer"
    )
    assert call.call_uuid.startswith("mock-call-")
    assert call.mpc_name.startswith("mock-mpc-")

    await provider.play_mpc_audio(call.mpc_name, call.call_uuid, "https://example.test/audio.mp3")
    await provider.stop_mpc_audio(call.mpc_name, call.call_uuid)
    await provider.end_mpc(call.mpc_name)

    message = await provider.send_sms("+15551234567", "+15557654321", "Hello")
    assert message.message_uuid.startswith("mock-message-")

    verification = await provider.initiate_caller_id_verification("+15557654321")
    assert await provider.verify_caller_id_otp(verification.verification_id, "123456")
    readiness = await provider.check_10dlc_readiness("+15557654321")
    assert not readiness.ready
    assert provider.verify_webhook_signature("https://example.test/hook", b"{}", "valid", "token")
