"""ATM-P0-004 H1·L2 수정의 회귀 테스트 (PostgreSQL).

- 청산이 기다리는 동안 다른 경로가 퓨즈를 끈 경우, 다음 claim은 외부 호출 없이 실패 종결한다.
  인증 실패 차단 event가 남은 뒤 rollout이 다시 켜졌어도, event 없이 rollout만 꺼졌어도 같다.
- 취소 행의 첫 재시도 시각은 앱 시계로 기록한다. DB 시계가 앞서도 첫 claim에서 취소가 나간다.
"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
import test_liquidation_contract_worker_postgres as worker
from sqlalchemy import select, update

from app.db.live_order_control_repository import (
    LIVE_ORDER_MODE_BLOCK_ALL,
    LiveOrderControlRepository,
)
from app.db.repository import LIVE_ORDER_V2_ENABLED_KEY
from app.models.domain import LiquidationOperation, SystemConfig
from app.services.trading import liquidation_v2
from app.services.trading.live_order_control import (
    AuthFailureBlockCommand,
    LiveOrderControlService,
)
from app.services.trading.live_order_submission_barrier import LiveOrderSubmissionBarrier

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

pg = worker.pg


async def _canceling_operation(pg_ns):
    """취소가 확인되지 않아 CANCELING_ORDERS에서 다음 재시도를 기다리는 operation."""
    broker = worker._ScriptedBroker(balances={"BTC": ("0", "0.1")})
    broker.add_open_order("waiting-open", volume="0.1")
    broker.default_cancel = "ignore"
    coordinator = worker._coordinator(pg_ns, broker)
    started = await worker._start(coordinator)
    await worker._drive_until(
        coordinator, pg_ns, started.id, lambda: broker.deletes_for("waiting-open") >= 1
    )
    return coordinator, broker, started.id


async def _set_rollout(pg_ns, value: str) -> None:
    async with pg_ns.factory() as db, db.begin():
        await db.execute(
            update(SystemConfig)
            .where(SystemConfig.config_key == LIVE_ORDER_V2_ENABLED_KEY)
            .values(config_value=value)
        )


async def _operation(pg_ns, operation_id: int) -> LiquidationOperation:
    async with pg_ns.factory() as db:
        operation = await db.scalar(
            select(LiquidationOperation).where(LiquidationOperation.id == operation_id)
        )
        await db.commit()
    assert operation is not None
    return operation


async def _assert_failed_without_new_calls(coordinator, broker, pg_ns, operation_id, code):
    before = await _operation(pg_ns, operation_id)
    assert before.status == "IN_PROGRESS"
    assert before.phase == "CANCELING_ORDERS"
    calls_before = list(broker.calls)

    await coordinator.refresh_operation(operation_id)
    await coordinator.refresh_in_progress_operations()

    after = await _operation(pg_ns, operation_id)
    assert broker.calls == calls_before
    assert after.status == "FAILED"
    assert after.phase == "TERMINAL"
    assert after.verification_status == "ERROR"
    assert after.next_run_at is None
    assert after.error_summary is not None and after.error_summary.startswith(code)
    async with pg_ns.factory() as db:
        control = await LiveOrderControlRepository().get_control(db)
        await db.commit()
    assert control is not None
    assert control.mode == LIVE_ORDER_MODE_BLOCK_ALL
    assert control.active_liquidation_operation_id is None


async def test_auth_failure_event_from_other_path_fails_waiting_operation_even_if_rollout_reenabled(
    pg,
) -> None:
    coordinator, broker, operation_id = await _canceling_operation(pg)
    # 주문 reconcile job 같은 다른 경로가 인증 실패로 퓨즈를 끈다.
    await LiveOrderControlService(
        barrier=LiveOrderSubmissionBarrier(pg.engine)
    ).trip_on_auth_failure(
        AuthFailureBlockCommand(
            request_id=uuid4(),
            reason_code="UPBIT_AUTH_FAILURE",
            reason_text="다른 경로의 Upbit 인증 오류로 실주문을 차단합니다.",
            actor_ref="pytest",
        )
    )
    # 청산 worker가 다시 돌기 전에 운영자가 퓨즈를 다시 켠다.
    await _set_rollout(pg, "true")

    await _assert_failed_without_new_calls(
        coordinator, broker, pg, operation_id, "UPBIT_AUTH_FAILURE"
    )


async def test_rollout_disabled_without_event_fails_waiting_operation(pg) -> None:
    """차단 서비스가 실패해 rollout만 끈 fallback 경우."""
    coordinator, broker, operation_id = await _canceling_operation(pg)
    await _set_rollout(pg, "false")

    await _assert_failed_without_new_calls(
        coordinator, broker, pg, operation_id, "LIVE_ORDER_V2_DISABLED"
    )


async def test_first_cancel_is_sent_when_db_clock_is_ahead_of_app_clock(
    pg,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_utcnow = liquidation_v2.utcnow
    # DB now()가 앱 시계보다 5초 앞선 상황을 앱 시계를 늦춰 만든다.
    monkeypatch.setattr(liquidation_v2, "utcnow", lambda: real_utcnow() - timedelta(seconds=5))
    await worker._seed_position(pg, "KRW-BTC", "0.1")
    broker = worker._ScriptedBroker(balances={"BTC": ("0", "0.1")})
    broker.add_open_order("clock-open", volume="0.1")
    coordinator = worker._coordinator(pg, broker)
    started = await worker._start(coordinator)

    response = await coordinator.refresh_operation(started.id)

    assert broker.deletes_for("clock-open") == 1
    assert response.status == "COMPLETED"
