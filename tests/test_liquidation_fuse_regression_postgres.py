"""ATM-P0-004 L2 수정의 회귀 테스트 (PostgreSQL).

- 취소 행의 첫 재시도 시각은 앱 시계로 기록한다. DB 시계가 앞서도 첫 claim에서 취소가 나간다.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
import test_liquidation_contract_worker_postgres as worker

from app.services.trading import liquidation_v2

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

pg = worker.pg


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
