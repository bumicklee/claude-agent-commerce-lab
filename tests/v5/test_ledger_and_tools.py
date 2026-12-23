"""v5: 배분 계산, 암호화, 결제 번호, 멱등성 키, 결제사 설정."""

from __future__ import annotations

import uuid

import pytest

from moa import config, crypto, errors
from moa.services import idempotency, ledger, payments


@pytest.mark.parametrize(
    "quantity, buyer, seller, fee_bps, expect",
    [
        (60, 24_000, 24_000, 350, {"SELLER_PAYABLE": 1_389_600, "PLATFORM_FEE": 50_400, "PLATFORM_SPREAD": 0}),
        (40, 24_000, 23_200, 350, {"SELLER_PAYABLE": 894_400, "PLATFORM_FEE": 33_600, "PLATFORM_SPREAD": 32_000}),
        (1, 9_999, 9_999, 350, {"SELLER_PAYABLE": 9_650, "PLATFORM_FEE": 349, "PLATFORM_SPREAD": 0}),  # 349.965원은 349원으로 내린다
        (3, 100, 100, 0, {"SELLER_PAYABLE": 300, "PLATFORM_FEE": 0, "PLATFORM_SPREAD": 0}),
        (7, 13_333, 12_001, 3000, {"SELLER_PAYABLE": 56_008, "PLATFORM_FEE": 27_999, "PLATFORM_SPREAD": 9_324}),
    ],
)
def test_allocation_always_sums_to_what_the_buyer_paid(quantity, buyer, seller, fee_bps, expect):
    got = ledger.allocation(quantity, buyer, seller, fee_bps)
    assert got == expect and sum(got.values()) == quantity * buyer


def test_reduce_takes_from_seller_first_and_never_goes_negative():
    current = {"SELLER_PAYABLE": 1_000, "PLATFORM_FEE": 100, "PLATFORM_SPREAD": 50}
    assert ledger.reduce(current, 300) == {"SELLER_PAYABLE": 700, "PLATFORM_FEE": 100, "PLATFORM_SPREAD": 50}
    assert ledger.reduce(current, 1_120) == {"SELLER_PAYABLE": 0, "PLATFORM_FEE": 0, "PLATFORM_SPREAD": 30}
    with pytest.raises(ValueError):
        ledger.reduce(current, 1_151)


def test_payment_id_is_deterministic():
    part = uuid.UUID("11111111-2222-3333-4444-555555555555")
    assert payments.payment_id_for(part, 7) == payments.payment_id_for(str(part), 7) == "moa-11111111222233334444555555555555-v7"
    assert payments.payment_id_for(part, 8) != payments.payment_id_for(part, 7)


def test_seal_roundtrip_and_wrong_key():
    cipher = crypto.seal("FAKE-data-key-a", "FAKE-billing-key-0001")
    assert "FAKE-billing-key" not in cipher and crypto.unseal("FAKE-data-key-a", cipher) == "FAKE-billing-key-0001"
    with pytest.raises(ValueError):
        crypto.unseal("FAKE-data-key-b", cipher)


def test_idempotency_rules(rt):
    calls = []

    def work():
        calls.append(1)
        return {"n": len(calls)}

    run = lambda key, request, fn=work: idempotency.execute(rt.db, scope="test", key=key, request=request, fn=fn)  # noqa: E731
    assert run("key-00000001", {"a": 1}) == (200, {"n": 1}, False)
    assert run("key-00000001", {"a": 1}) == (200, {"n": 1}, True)  # 같은 키, 같은 요청: 처음의 답
    with pytest.raises(errors.MoaError) as reused:
        run("key-00000001", {"a": 2})  # 같은 키, 다른 요청
    assert reused.value.code == "idempotency_key_reused" and len(calls) == 1
    assert idempotency.execute(rt.db, scope="other", key="key-00000001", request={"a": 2}, fn=work)[1] == {"n": 2}  # 범위가 다르면 다른 키
    for bad in (None, "", "short", "공백 있는 키 값입니다"):
        with pytest.raises(errors.MoaError):
            run(bad, {})

    # 업무 규칙 오류(4xx)는 저장한다: 다시 보내도 같은 오류가 온다
    def refuse():
        calls.append(1)
        raise errors.conflict("nope", "안 됩니다")

    assert run("key-00000002", {}, refuse)[0] == 409
    before = len(calls)
    assert run("key-00000002", {}, refuse) == (409, {"error": "nope", "message": "안 됩니다"}, True) and len(calls) == before

    # 서버 쪽 실패는 저장하지 않는다: 같은 키로 다시 시도할 수 있다
    def crash():
        raise RuntimeError("일시적인 장애")

    with pytest.raises(RuntimeError):
        run("key-00000003", {}, crash)
    assert run("key-00000003", {})[2] is False


def test_idempotency_same_key_at_the_same_time(rt):
    import threading

    from helpers import run_together

    gate, calls = threading.Event(), []

    def slow():
        calls.append(1)
        gate.wait(timeout=5)
        return {"ok": True}

    def first():
        return idempotency.execute(rt.db, scope="race", key="key-race-0001", request={}, fn=slow)

    def second():
        try:
            while not calls:
                pass
            return idempotency.execute(rt.db, scope="race", key="key-race-0001", request={}, fn=slow)
        finally:
            gate.set()

    a, b = run_together([first, second])
    assert a == (200, {"ok": True}, False)
    assert isinstance(b, errors.MoaError) and b.code == "request_in_progress" and len(calls) == 1


def settings(**over):
    base = dict(env="development", database_url="x", data_key="FAKE-k", payment_provider="fake", fake_webhook_secret=config.DEV_WEBHOOK_SECRET, llm="fake", llm_model="m", fee_bps=350)
    base.update(over)
    return config.Settings(**base)


def test_make_provider_modes():
    provider = payments.make_provider(settings())
    try:
        cfg = provider.checkout_config()
        assert cfg["provider"] == "fake" and cfg["mock_checkout_url"].startswith("http://127.0.0.1:")
    finally:
        provider.fake_server.stop()
    with pytest.raises(RuntimeError) as missing:
        payments.make_provider(settings(payment_provider="portone", portone_api_secret="FAKE-portone-api-secret", portone_store_id="store-abc"))
    assert "PORTONE_API_SECRET" in str(missing.value) and "PORTONE_STORE_ID" not in str(missing.value)
    with pytest.raises(RuntimeError):
        payments.make_provider(settings(env="production"))
    with pytest.raises(RuntimeError):
        payments.make_provider(settings(payment_provider="other"))
    real = payments.make_provider(settings(payment_provider="portone", portone_api_secret="test-secret-value", portone_store_id="store-abc", portone_channel_key="channel-key-abc", portone_webhook_secret="whsec_dGVzdA=="))
    assert real.checkout_config() == {"provider": "portone", "browser_sdk_url": "https://cdn.portone.io/v2/browser-sdk.js", "store_id": "store-abc", "channel_key": "channel-key-abc", "mock_checkout_url": None}
    assert real.base_url == "https://api.portone.io"  # 만들기만 하고 부르지 않는다


def test_portone_check_tool(rt, fake_portone, monkeypatch, capsys):
    """make portone-check: 키가 없으면 아무것도 보내지 않고 안내한다. 키가 있으면 조회 1번으로 연결을 확인한다."""
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("portone_check", Path(__file__).resolve().parents[2] / "tools" / "portone_check.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)

    for name in ("PORTONE_API_SECRET", "PORTONE_STORE_ID", "PORTONE_CHANNEL_KEY", "PORTONE_WEBHOOK_SECRET"):
        monkeypatch.setenv(name, "FAKE-value")
    calls_before = len(fake_portone.gateway.calls)
    assert tool.main() == 2
    printed = capsys.readouterr().out
    assert "PORTONE_API_SECRET" in printed and "FAKE-value" not in printed and len(fake_portone.gateway.calls) == calls_before

    assert tool.check(rt.provider) == (True, tool.check(rt.provider)[1])
    wrong = fake_portone.provider(api_secret="wrong-secret-for-test")
    passed, message = tool.check(wrong)
    assert passed is False and "인증 실패" in message
