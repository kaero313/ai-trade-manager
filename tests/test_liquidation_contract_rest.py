"""ATM-P0-004 전량청산 REST 계약 독립 테스트.

계약 원본: docs/plans/p0-004-liquidation-proof.md §2(REST), docs/OPERATIONS.md §6.5.
HTTP 경계에서 관측 가능한 결과(상태 코드, 응답 본문, coordinator·worker 호출 여부)만 단언한다.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid1, uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.api.dependencies import require_admin_token
from app.api.routes import status as status_route
from app.core import scheduler as scheduler_module
from app.db.session import get_db
from app.models.schemas import LiquidationOperationResponse, LiveOrderGateStatus
from app.services.brokers.upbit import UpbitAPIError, UpbitBroker
from app.services.trading.live_order_control import LiveOrderControlPolicyError

NOW = datetime(2026, 7, 12, 9, 0, tzinfo=UTC)
VALID_BODY = {
    "scope": "ACCOUNT_ALL",
    "confirmation": "CANCEL_OPEN_ORDERS_AND_LIQUIDATE_ALL",
}


def _operation(
    *,
    operation_id: int = 41,
    status: str = "IN_PROGRESS",
    phase: str = "DISCOVERING_ORDERS",
    verification_status: str = "PENDING",
    key: str | None = None,
) -> LiquidationOperationResponse:
    return LiquidationOperationResponse(
        id=operation_id,
        idempotency_key=key or str(uuid4()),
        contract_version=2,
        cancel_scope="ACCOUNT_ALL",
        phase=phase,
        verification_status=verification_status,
        status=status,
        created_at=NOW,
        updated_at=NOW,
        completed_at=NOW if phase == "TERMINAL" else None,
    )


def _gate(active_operation_id: int | None = None) -> LiveOrderGateStatus:
    return LiveOrderGateStatus(
        mode="BLOCK_ALL",
        generation=5,
        version=9,
        reason_code="EMERGENCY_LIQUIDATION_PREPARE",
        reason="청산 준비",
        source="REST",
        changed_at=NOW,
        active_liquidation_operation_id=active_operation_id,
        rollout_enabled=True,
        state_available=True,
    )


class _RecordingCoordinator:
    """route가 coordinator에 무엇을 요청했는지만 기록한다."""

    def __init__(
        self,
        *,
        execute_result: LiquidationOperationResponse | None = None,
        execute_error: Exception | None = None,
        active: LiquidationOperationResponse | None = None,
        lookup: dict[int, LiquidationOperationResponse] | None = None,
    ) -> None:
        self.execute_result = execute_result
        self.execute_error = execute_error
        self.active = active
        self.lookup = lookup or {}
        self.calls: list[tuple[str, Any]] = []

    async def execute(self, idempotency_key: str, **kwargs: Any):
        self.calls.append(("execute", (idempotency_key, kwargs)))
        if self.execute_error is not None:
            raise self.execute_error
        assert self.execute_result is not None
        return self.execute_result

    async def get_operation(self, operation_id: int):
        self.calls.append(("get_operation", operation_id))
        if operation_id not in self.lookup:
            raise LookupError(f"없음: {operation_id}")
        return self.lookup[operation_id]

    async def get_active_operation(self):
        self.calls.append(("get_active_operation", None))
        return self.active

    async def refresh_operation(self, operation_id: int):
        self.calls.append(("refresh_operation", operation_id))
        raise AssertionError("REST 경로가 worker(refresh)를 직접 실행하면 안 됩니다.")

    async def refresh_in_progress_operations(self, *_args, **_kwargs):
        self.calls.append(("refresh_in_progress_operations", None))
        raise AssertionError("REST 경로가 worker를 직접 실행하면 안 됩니다.")


class _Harness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.coordinator: _RecordingCoordinator | None = None
        self.coordinator_builds = 0
        self.trigger_calls = 0
        self.gate = _gate()

        def build_coordinator():
            self.coordinator_builds += 1
            assert self.coordinator is not None, "coordinator가 준비되지 않았습니다."
            return self.coordinator

        def trigger() -> None:
            self.trigger_calls += 1

        async def fake_gate(_db, **_kwargs):
            return self.gate

        monkeypatch.setattr(status_route, "_liquidation_coordinator", build_coordinator)
        monkeypatch.setattr(
            scheduler_module, "trigger_live_order_reconciliation_now", trigger
        )
        monkeypatch.setattr(status_route, "get_live_order_gate_status", fake_gate)

        app = FastAPI()
        app.include_router(status_route.router, prefix="/api")

        async def fake_db():
            yield object()

        async def fake_admin() -> None:
            return None

        app.dependency_overrides[get_db] = fake_db
        app.dependency_overrides[require_admin_token] = fake_admin
        self.app = app

    async def post(
        self,
        body: object,
        *,
        key: str | None = "__default__",
    ) -> httpx.Response:
        headers: dict[str, str] = {}
        if key == "__default__":
            headers["Idempotency-Key"] = str(uuid4())
        elif key is not None:
            headers["Idempotency-Key"] = key
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post("/api/bot/liquidate", json=body, headers=headers)

    async def get(self, operation_id: int) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(f"/api/bot/liquidations/{operation_id}")


# ---------------------------------------------------------------------------
# 요청 형식: 옛 LIQUIDATE_ALL 계약과 잘못된 본문은 coordinator에 닿기 전에 422
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"confirmation": "LIQUIDATE_ALL"},
        {"scope": "ACCOUNT_ALL", "confirmation": "LIQUIDATE_ALL"},
        {"scope": "APPLICATION_ONLY", "confirmation": "CANCEL_OPEN_ORDERS_AND_LIQUIDATE_ALL"},
        {"scope": "account_all", "confirmation": "CANCEL_OPEN_ORDERS_AND_LIQUIDATE_ALL"},
        {"scope": "ACCOUNT_ALL", "confirmation": "cancel_open_orders_and_liquidate_all"},
        {"scope": "ACCOUNT_ALL"},
        {"confirmation": "CANCEL_OPEN_ORDERS_AND_LIQUIDATE_ALL"},
        {**VALID_BODY, "markets": ["KRW-BTC"]},
        {},
    ],
)
async def test_legacy_or_malformed_body_is_422_without_creating_operation(
    monkeypatch: pytest.MonkeyPatch,
    body: dict[str, object],
) -> None:
    harness = _Harness(monkeypatch)
    harness.coordinator = _RecordingCoordinator(execute_result=_operation())

    response = await harness.post(body)

    assert response.status_code == 422
    assert harness.coordinator_builds == 0
    assert harness.coordinator.calls == []
    assert harness.trigger_calls == 0


@pytest.mark.asyncio
async def test_missing_idempotency_key_is_rejected_without_side_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(monkeypatch)
    harness.coordinator = _RecordingCoordinator(execute_result=_operation())

    response = await harness.post(VALID_BODY, key=None)

    assert response.status_code == 422
    assert harness.coordinator_builds == 0
    assert harness.trigger_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key",
    [
        "not-a-uuid",
        "",
        "   ",
        str(uuid1()),
        "00000000-0000-0000-0000-000000000000",
        # v4 자리 표시만 있고 variant가 RFC 4122가 아닌 값
        "11111111-1111-4111-c111-111111111111",
        "11111111-1111-3111-8111-111111111111",
    ],
)
async def test_non_uuid4_idempotency_key_is_rejected_before_coordinator(
    monkeypatch: pytest.MonkeyPatch,
    key: str,
) -> None:
    """계약 §2: Idempotency-Key는 UUID v4 필수. 상태 코드는 4xx 거부만 단언한다."""
    harness = _Harness(monkeypatch)
    harness.coordinator = _RecordingCoordinator(execute_result=_operation())

    response = await harness.post(VALID_BODY, key=key)

    assert 400 <= response.status_code < 500
    assert harness.coordinator_builds == 0
    assert harness.trigger_calls == 0


# ---------------------------------------------------------------------------
# 상태 코드: 진행 중 202 + worker 깨움, terminal 재요청 200 + 외부 동작 없음
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phase",
    [
        "BLOCKING",
        "DISCOVERING_ORDERS",
        "CANCELING_ORDERS",
        "SUBMITTING",
        "WAITING_FILLS",
        "VERIFYING",
    ],
)
async def test_in_progress_operation_is_202_and_wakes_worker_once(
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    harness = _Harness(monkeypatch)
    operation = _operation(status="IN_PROGRESS", phase=phase)
    harness.coordinator = _RecordingCoordinator(execute_result=operation)

    response = await harness.post(VALID_BODY)

    assert response.status_code == 202
    assert response.json()["id"] == operation.id
    assert response.json()["status"] == "IN_PROGRESS"
    assert harness.trigger_calls == 1
    assert [name for name, _ in harness.coordinator.calls] == ["execute"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "verification_status"),
    [
        ("COMPLETED", "VERIFIED"),
        ("NO_ASSETS", "VERIFIED"),
        ("PARTIAL", "VERIFIED"),
        ("PARTIAL", "ERROR"),
        ("FAILED", "ERROR"),
    ],
)
async def test_terminal_replay_is_200_without_waking_worker(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    verification_status: str,
) -> None:
    harness = _Harness(monkeypatch)
    operation = _operation(
        status=status,
        phase="TERMINAL",
        verification_status=verification_status,
    )
    harness.coordinator = _RecordingCoordinator(execute_result=operation)

    response = await harness.post(VALID_BODY, key=operation.idempotency_key)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == status
    assert body["verification_status"] == verification_status
    assert harness.trigger_calls == 0
    assert [name for name, _ in harness.coordinator.calls] == ["execute"]


@pytest.mark.asyncio
async def test_post_passes_account_all_scope_and_matching_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.trading.liquidation_v2 import build_liquidation_request_fingerprint

    harness = _Harness(monkeypatch)
    harness.coordinator = _RecordingCoordinator(execute_result=_operation())
    key = str(uuid4())

    response = await harness.post(VALID_BODY, key=key.upper())

    assert response.status_code == 202
    ((name, (sent_key, kwargs)),) = harness.coordinator.calls
    assert name == "execute"
    # 대소문자만 다른 같은 UUID는 같은 멱등 키여야 한다.
    assert sent_key == key
    assert kwargs["scope"] == "ACCOUNT_ALL"
    assert kwargs["request_fingerprint"] == build_liquidation_request_fingerprint(
        "ACCOUNT_ALL"
    )


# ---------------------------------------------------------------------------
# 409: 멱등 충돌과 활성 operation 존재
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_idempotency_conflict_is_409_without_waking_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(monkeypatch)
    harness.coordinator = _RecordingCoordinator(
        execute_error=LiveOrderControlPolicyError(
            "같은 Idempotency-Key에 다른 청산 요청이 연결되어 있습니다.",
            error_code="LIQUIDATION_IDEMPOTENCY_CONFLICT",
        )
    )

    response = await harness.post(VALID_BODY)

    assert response.status_code == 409
    assert response.json()["detail"]["error_code"] == "LIQUIDATION_IDEMPOTENCY_CONFLICT"
    assert harness.trigger_calls == 0


@pytest.mark.asyncio
async def test_active_liquidation_conflict_returns_existing_operation_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v2는 취소 단계 동안 Gate가 BLOCK_ALL이라 gate에 활성 ID가 없다.

    그래도 409 응답에는 기존 operation 상세가 있어야 한다(계약 §2).
    """
    harness = _Harness(monkeypatch)
    harness.gate = _gate(active_operation_id=None)
    active = _operation(operation_id=88, phase="CANCELING_ORDERS")
    harness.coordinator = _RecordingCoordinator(
        execute_error=LiveOrderControlPolicyError(
            "다른 계정 전체 청산 작업이 이미 진행 중입니다.",
            error_code="ACTIVE_LIQUIDATION_EXISTS",
        ),
        active=active,
    )

    response = await harness.post(VALID_BODY)

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["error_code"] == "ACTIVE_LIQUIDATION_EXISTS"
    assert detail["active_liquidation_operation"]["id"] == 88
    assert detail["active_liquidation_operation"]["phase"] == "CANCELING_ORDERS"
    assert harness.trigger_calls == 0


@pytest.mark.asyncio
async def test_active_liquidation_conflict_with_exit_only_gate_uses_gate_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(monkeypatch)
    harness.gate = _gate(active_operation_id=91)
    active = _operation(operation_id=91, phase="SUBMITTING")
    harness.coordinator = _RecordingCoordinator(
        execute_error=LiveOrderControlPolicyError(
            "다른 계정 전체 청산 작업이 이미 진행 중입니다.",
            error_code="ACTIVE_LIQUIDATION_EXISTS",
        ),
        lookup={91: active},
    )

    response = await harness.post(VALID_BODY)

    assert response.status_code == 409
    assert response.json()["detail"]["active_liquidation_operation"]["id"] == 91
    assert ("refresh_operation", 91) not in harness.coordinator.calls


@pytest.mark.asyncio
async def test_trading_mode_not_live_is_rejected_without_waking_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(monkeypatch)
    harness.coordinator = _RecordingCoordinator(
        execute_error=LiveOrderControlPolicyError(
            "정상적인 live 거래 모드에서만 Upbit 전량청산을 생성할 수 있습니다.",
            error_code="TRADING_MODE_LIVE_REQUIRED",
        )
    )

    response = await harness.post(VALID_BODY)

    assert 400 <= response.status_code < 600
    assert response.status_code not in {200, 202}
    assert response.json()["detail"]["error_code"] == "TRADING_MODE_LIVE_REQUIRED"
    assert harness.trigger_calls == 0


# ---------------------------------------------------------------------------
# GET: DB 결과만 읽는다
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_reads_operation_without_worker_or_wakeup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(monkeypatch)
    operation = _operation(operation_id=12, phase="CANCELING_ORDERS")
    harness.coordinator = _RecordingCoordinator(lookup={12: operation})

    response = await harness.get(12)

    assert response.status_code == 200
    assert response.json()["phase"] == "CANCELING_ORDERS"
    assert harness.coordinator.calls == [("get_operation", 12)]
    assert harness.trigger_calls == 0


@pytest.mark.asyncio
async def test_get_unknown_operation_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = _Harness(monkeypatch)
    harness.coordinator = _RecordingCoordinator()

    response = await harness.get(999)

    assert response.status_code == 404
    assert harness.trigger_calls == 0


# ---------------------------------------------------------------------------
# 브로커 계약: 취소 mutation은 blind retry 없음 (5xx·429 포함)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [429, 500, 502, 503, 504])
@pytest.mark.parametrize(
    "cancel",
    [
        lambda broker: broker.cancel_order(uuid_="order-1"),
        lambda broker: broker.cancel_orders_by_ids(["order-1", "order-2"]),
    ],
)
@pytest.mark.asyncio
async def test_cancel_mutation_is_single_request_on_retryable_http_errors(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    cancel,
) -> None:
    broker = UpbitBroker()
    request_count = 0

    async def fake_request(*_args, **_kwargs):
        nonlocal request_count
        request_count += 1
        raise UpbitAPIError(status_code, {"error": {"name": "server_error"}})

    monkeypatch.setattr(broker, "_request", fake_request)

    with pytest.raises(UpbitAPIError):
        await cancel(broker)

    assert request_count == 1
