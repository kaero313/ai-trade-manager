"""ATM-P0-004 청산 진행 중 실주문 재무장 차단 계약 테스트 (PostgreSQL).

계약(2026-12-22 사용자 결정, 검토 기록 M2):
- 미종결 청산 operation(PREPARING/IN_PROGRESS)이나 활성 청산 권한이 있으면 재무장은
  error_code="ACTIVE_LIQUIDATION_EXISTS" 정책 오류로 거부되고 Gate 상태가 바뀌지 않는다.
- 청산이 terminal이 되고 권한이 닫히면 다른 사전조건이 충족될 때 다시 재무장할 수 있다.
- 봇 시작(start_bot)은 막지 않는다. 그래서 여기서는 운영자가 봇을 다시 켠 상태에서 재무장을 시도한다.

실제 PostgreSQL과 LiveOrderControlService, 재무장 REST 라우트로 확인한다.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
import test_liquidation_contract_worker_postgres as worker
from fastapi import HTTPException
from sqlalchemy import update

from app.api.routes import status as status_route
from app.db.live_order_control_repository import (
    LIVE_ORDER_MODE_ARMED,
    LIVE_ORDER_MODE_BLOCK_ALL,
    LIVE_ORDER_MODE_EXIT_ONLY,
)
from app.models.domain import BotConfig, OrderIntent
from app.models.schemas import ArmLiveOrderGateRequest
from app.services.trading.live_order_control import (
    ARM_CONFIRMATION,
    ArmLiveOrdersCommand,
    LiveOrderControlPolicyError,
    LiveOrderControlService,
)
from app.services.trading.live_order_submission_barrier import LiveOrderSubmissionBarrier

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

# 같은 PostgreSQL 픽스처(live, rollout ON, Gate ARMED, 런타임 활성)를 쓴다.
pg = worker.pg

ARM_REASON = "운영자가 청산 결과와 주문 상태를 확인하고 재무장합니다."


def _service(pg_ns) -> LiveOrderControlService:
    return LiveOrderControlService(barrier=LiveOrderSubmissionBarrier(pg_ns.engine))


def _arm_command(control) -> ArmLiveOrdersCommand:
    return ArmLiveOrdersCommand(
        request_id=uuid4(),
        expected_generation=control.generation,
        expected_version=control.version,
        reason_code="OPERATOR_ARM",
        reason_text=ARM_REASON,
        source="REST",
        actor_ref="pytest",
        confirmation=ARM_CONFIRMATION,
    )


async def _set_bot_active(pg_ns, *, active: bool = True) -> None:
    """운영자가 봇 런타임을 다시 켠 상황(start_bot은 이번 계약에서 막지 않는다)."""
    async with pg_ns.factory() as db, db.begin():
        await db.execute(update(BotConfig).where(BotConfig.id == 1).values(is_active=active))


def _gate_tuple(state: SimpleNamespace) -> tuple:
    control = state.control
    return (
        control.mode,
        control.generation,
        control.version,
        control.active_liquidation_operation_id,
    )


# ---------------------------------------------------------------------------
# 미종결 청산 상태 만들기
# ---------------------------------------------------------------------------


async def _accepted_in_progress(pg_ns) -> int:
    """POST 접수 직후: IN_PROGRESS, Gate BLOCK_ALL, worker 실행 전."""
    broker = worker._ScriptedBroker(balances={"BTC": ("0.1", "0")})
    started = await worker._start(worker._coordinator(pg_ns, broker))
    return started.id


async def _canceling_in_progress(pg_ns) -> int:
    """취소가 확인되지 않아 CANCELING_ORDERS에 머무는 IN_PROGRESS operation."""
    broker = worker._ScriptedBroker(balances={"BTC": ("0", "0.1")})
    broker.add_open_order("rearm-open", volume="0.1")
    broker.default_cancel = "ignore"
    coordinator = worker._coordinator(pg_ns, broker)
    started = await worker._start(coordinator)
    await worker._drive_until(
        coordinator, pg_ns, started.id, lambda: broker.deletes_for("rearm-open") >= 1
    )
    return started.id


async def _preparing(pg_ns) -> int:
    """기존 POST drain 대기로 PREPARING에 머문 operation. drain 대상 intent는 뒤에 종결시킨다."""
    async with pg_ns.factory() as db, db.begin():
        db.add(
            OrderIntent(
                intent_key="f" * 64,
                identifier="a" * 32,
                request_fingerprint="e" * 64,
                source_type="TEST",
                source_ref="rearm-inflight",
                execution_policy="GENERAL",
                broker="UPBIT",
                account_scope="primary",
                market="KRW-BTC",
                side="ask",
                ord_type="market",
                requested_price=None,
                requested_volume=Decimal("0.01"),
                submission_status="SUBMITTING",
                post_attempt_count=1,
                submitted_at=datetime.now(UTC),
            )
        )
    broker = worker._ScriptedBroker(balances={"BTC": ("0.1", "0")})
    started = await worker._start(worker._coordinator(pg_ns, broker))
    # 재무장의 다른 사전조건(미해결 intent 없음)을 충족시켜 청산 조건만 남긴다.
    await worker._resolve_intent(pg_ns, "rearm-inflight")
    return started.id


IN_PROGRESS_CASES = [
    pytest.param(_accepted_in_progress, "IN_PROGRESS", id="in-progress-accepted"),
    pytest.param(_canceling_in_progress, "IN_PROGRESS", id="in-progress-canceling"),
    pytest.param(_preparing, "PREPARING", id="preparing"),
]


# ===========================================================================
# 서비스 경계
# ===========================================================================


@pytest.mark.parametrize(("make_operation", "expected_status"), IN_PROGRESS_CASES)
async def test_rearm_is_rejected_while_liquidation_is_unfinished(
    pg, make_operation, expected_status: str
) -> None:
    operation_id = await make_operation(pg)
    await _set_bot_active(pg)
    before = await worker._state(pg, operation_id)
    # 시나리오 전제: 청산은 미종결이고 재무장의 다른 사전조건은 충족돼 있다.
    assert before.operation.status == expected_status
    assert before.rollout is True
    assert before.bot.is_active is True
    assert before.control.mode == LIVE_ORDER_MODE_BLOCK_ALL

    error: LiveOrderControlPolicyError | None = None
    try:
        await _service(pg).arm(_arm_command(before.control))
    except LiveOrderControlPolicyError as exc:
        error = exc

    after = await worker._state(pg, operation_id)
    observed = (
        f"gate before={_gate_tuple(before)} after={_gate_tuple(after)} "
        f"operation={after.operation.status}/{after.operation.phase}"
    )
    assert error is not None, f"청산 진행 중 재무장이 거부되지 않았습니다: {observed}"
    assert error.error_code == "ACTIVE_LIQUIDATION_EXISTS", observed
    assert _gate_tuple(after) == _gate_tuple(before), observed
    assert after.control_event_count == before.control_event_count, observed
    assert after.operation.status == expected_status, observed


async def test_rearm_is_rejected_while_liquidation_holds_exit_only_authorization(pg) -> None:
    """활성 청산 권한(EXIT_ONLY)이 있는 동안 재무장되지 않는다.

    이 상태에는 청산 매도 intent가 미해결로 함께 있어 기존 사전조건(미해결 intent)도 거부 사유다.
    두 사유의 우선순위는 계약에 없으므로 error_code는 둘 중 하나를 허용한다.
    """
    broker = worker._ScriptedBroker(balances={"BTC": ("0.1", "0")})
    broker.sell_fill_ratio = Decimal("0")
    broker.sell_state = "wait"
    coordinator = worker._coordinator(pg, broker)
    started = await worker._start(coordinator)
    await worker._drive(coordinator, pg, started.id, rounds=3)
    await _set_bot_active(pg)
    before = await worker._state(pg, started.id)
    assert before.operation.status == "IN_PROGRESS"
    assert before.operation.emergency_authorization_status == "ACTIVE"
    assert before.control.mode == LIVE_ORDER_MODE_EXIT_ONLY
    assert before.control.active_liquidation_operation_id == started.id

    with pytest.raises(LiveOrderControlPolicyError) as raised:
        await _service(pg).arm(_arm_command(before.control))

    after = await worker._state(pg, started.id)
    assert raised.value.error_code in {"ACTIVE_LIQUIDATION_EXISTS", "LIVE_ORDER_GATE_BLOCKED"}
    assert _gate_tuple(after) == _gate_tuple(before)
    assert after.control_event_count == before.control_event_count
    assert after.operation.emergency_authorization_status == "ACTIVE"


async def test_rearm_is_allowed_again_after_liquidation_terminates_and_closes(pg) -> None:
    broker = worker._ScriptedBroker(balances={})
    coordinator = worker._coordinator(pg, broker)
    started = await worker._start(coordinator)
    final = await worker._drive(coordinator, pg, started.id)
    await _set_bot_active(pg)
    before = await worker._state(pg, started.id)
    assert final.status == "NO_ASSETS"
    assert before.operation.emergency_authorization_status == "CLOSED"
    assert before.control.mode == LIVE_ORDER_MODE_BLOCK_ALL
    assert before.control.active_liquidation_operation_id is None

    result = await _service(pg).arm(_arm_command(before.control))

    after = await worker._state(pg, started.id)
    assert result.control.mode == LIVE_ORDER_MODE_ARMED
    assert after.control.mode == LIVE_ORDER_MODE_ARMED
    assert after.control.active_liquidation_operation_id is None
    assert after.control_event_count == before.control_event_count + 1


# ===========================================================================
# REST 경계: POST /api/bot/order-gate/arm
# ===========================================================================


@pytest.mark.parametrize(("make_operation", "expected_status"), IN_PROGRESS_CASES)
async def test_rearm_rest_is_rejected_while_liquidation_is_unfinished(
    pg,
    monkeypatch: pytest.MonkeyPatch,
    make_operation,
    expected_status: str,
) -> None:
    operation_id = await make_operation(pg)
    await _set_bot_active(pg)
    before = await worker._state(pg, operation_id)
    assert before.operation.status == expected_status
    monkeypatch.setattr(status_route, "_live_order_control_service", lambda: _service(pg))

    http_error: HTTPException | None = None
    response = None
    async with pg.factory() as db:
        try:
            response = await status_route.arm_order_gate_endpoint(
                payload=ArmLiveOrderGateRequest(
                    expected_generation=before.control.generation,
                    expected_version=before.control.version,
                    reason=ARM_REASON,
                    confirmation="ENABLE_LIVE_ORDERS",
                ),
                idempotency_key=str(uuid4()),
                db=db,
                _admin=None,
            )
        except HTTPException as exc:
            http_error = exc
        await db.commit()

    after = await worker._state(pg, operation_id)
    observed = (
        f"response_mode={getattr(response, 'mode', None)} gate before={_gate_tuple(before)} "
        f"after={_gate_tuple(after)} operation={after.operation.status}/{after.operation.phase}"
    )
    assert http_error is not None, f"청산 진행 중 재무장 REST가 성공했습니다: {observed}"
    # 계약은 HTTP 코드를 정하지 않았다. 같은 라우터에서 이 error_code는 409(실주문 제어·청산)와
    # 423(거래 모드 전환)으로 쓰인다.
    assert http_error.status_code in {409, 423}, observed
    assert http_error.detail["error_code"] == "ACTIVE_LIQUIDATION_EXISTS", observed
    assert http_error.detail["order_gate"]["mode"] == LIVE_ORDER_MODE_BLOCK_ALL, observed
    assert _gate_tuple(after) == _gate_tuple(before), observed
    assert after.control_event_count == before.control_event_count, observed
