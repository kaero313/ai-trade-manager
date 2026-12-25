"""ATM-P0-004 인증 장애 복구 뒤 새 청산의 오탐 방지 계약 테스트 (PostgreSQL).

계약: docs/plans/p0-004-liquidation-proof.md §4, docs/OPERATIONS.md §6.5
"키·IP·권한을 복구하고 퓨즈 활성화와 재무장을 각각 다시 수행한다",
"operation 생성 뒤의 인증 실패 차단 event와 rollout 퓨즈를 확인한다".

검토 기록 docs/reviews/2026-12-22-p0-004-liquidation-independent-review.md §4 R1.
operation 생성 **전**의 인증 실패 기록은 새 청산을 실패시키면 안 된다. 기준을 잘못 잡으면
과거 기록 하나로 이후 모든 새 청산이 첫 claim에서 FAILED가 된다.

단언은 결과만 본다: status·verification_status·브로커 대역이 받은 호출·Gate·rollout·제어 event.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
import test_liquidation_contract_auth_postgres as auth
import test_liquidation_contract_worker_postgres as worker
from sqlalchemy import func, select

from app.db.live_order_control_repository import (
    CONTROL_SOURCE_AUTH_FAILURE,
    LIVE_ORDER_MODE_BLOCK_ALL,
)
from app.models.domain import LiveOrderControlEvent, OrderIntent
from app.services.trading.live_order_control import (
    AuthFailureBlockCommand,
    LiveOrderControlDrainPendingError,
    LiveOrderControlService,
)
from app.services.trading.live_order_submission_barrier import LiveOrderSubmissionBarrier

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

# 같은 PostgreSQL 픽스처(live, rollout ON, Gate ARMED, 런타임 활성)를 쓴다.
pg = worker.pg

DRAIN_SOURCE_REF = "inflight-before-auth-failure"


# ---------------------------------------------------------------------------
# helper
# ---------------------------------------------------------------------------


async def _auth_failure_event_ids(pg_ns) -> list[int]:
    async with pg_ns.factory() as db:
        ids = list(
            (
                await db.scalars(
                    select(LiveOrderControlEvent.id)
                    .where(LiveOrderControlEvent.source == CONTROL_SOURCE_AUTH_FAILURE)
                    .order_by(LiveOrderControlEvent.id)
                )
            ).all()
        )
        await db.commit()
    return ids


async def _max_control_event_id(pg_ns) -> int:
    async with pg_ns.factory() as db:
        value = await db.scalar(select(func.max(LiveOrderControlEvent.id)))
        await db.commit()
    return int(value or 0)


async def _trip_auth_failure_via_service(pg_ns) -> None:
    """다른 경로(주문 reconcile job 등)의 인증 실패를 실제 제어 서비스로 기록한다."""
    await LiveOrderControlService(
        barrier=LiveOrderSubmissionBarrier(pg_ns.engine)
    ).trip_on_auth_failure(
        AuthFailureBlockCommand(
            request_id=uuid4(),
            reason_code="UPBIT_AUTH_FAILURE",
            reason_text="과거 Upbit 인증 오류로 실주문을 차단합니다.",
            actor_ref="pytest",
        )
    )


async def _assert_past_auth_failure_recorded(pg_ns) -> list[int]:
    """시나리오 전제: 과거 AUTH_FAILURE event가 DB에 있고 퓨즈가 실제로 꺼졌다."""
    ids = await _auth_failure_event_ids(pg_ns)
    state = await worker._state(pg_ns)
    assert ids, "전제 실패: AUTH_FAILURE 제어 event가 기록되지 않았습니다."
    assert state.rollout is False, "전제 실패: 인증 실패 차단 뒤 rollout이 OFF가 아닙니다."
    assert state.control.mode == LIVE_ORDER_MODE_BLOCK_ALL
    return ids


async def _seed_submitting_intent(pg_ns) -> None:
    """인증 실패 시점에 POST 응답을 기다리던 일반 주문(drain 대상)."""
    async with pg_ns.factory() as db, db.begin():
        db.add(
            OrderIntent(
                intent_key="7" * 64,
                identifier="7" * 32,
                request_fingerprint="e" * 64,
                source_type="TEST",
                source_ref=DRAIN_SOURCE_REF,
                execution_policy="GENERAL",
                broker="UPBIT",
                account_scope="primary",
                market="KRW-ETH",
                side="ask",
                ord_type="market",
                requested_price=None,
                requested_volume=Decimal("0.01"),
                submission_status="SUBMITTING",
                post_attempt_count=1,
                submitted_at=datetime.now(UTC),
            )
        )


def _observed(state, broker, **extra) -> str:
    op = state.operation
    return (
        f"status={op.status} phase={op.phase} verification={op.verification_status} "
        f"error={op.error_summary!r} auth={op.emergency_authorization_status} "
        f"rollout={state.rollout} gate={state.control.mode}/"
        f"{state.control.active_liquidation_operation_id} "
        f"calls={broker.names()} posts={broker.posts()} "
        + " ".join(f"{key}={value}" for key, value in extra.items())
    )


async def _assert_completed_verified(pg_ns, operation_id: int, broker, **extra) -> None:
    """§5: 성공은 COMPLETED + VERIFIED뿐. 종결 뒤 권한 CLOSED, Gate BLOCK_ALL, 자동 재무장 없음."""
    state = await auth._snapshot(pg_ns, operation_id)
    observed = _observed(state, broker, **extra)
    op = state.operation
    assert op.status == "COMPLETED", observed
    assert op.verification_status == "VERIFIED", observed
    assert op.phase == "TERMINAL", observed
    assert op.completed_at is not None, observed
    assert op.emergency_authorization_status == "CLOSED", observed
    assert state.rollout is True, observed  # 운영자가 다시 켠 퓨즈가 유지된다
    assert state.control.mode == LIVE_ORDER_MODE_BLOCK_ALL, observed
    assert state.control.active_liquidation_operation_id is None, observed
    assert state.gate.emergency_submission_allowed(op.id) is False, observed
    assert state.gate.general_submission_allowed is False, observed
    assert [intent.submission_status for intent in state.liquidation_intents] == [
        "ACCEPTED"
    ], observed


# ===========================================================================
# 1. 다른 경로의 과거 인증 실패 → 퓨즈 재활성화 → 새 청산 성공
# ===========================================================================


@pytest.mark.parametrize("past_trips", [1, 2], ids=["one-past-trip", "two-past-trips"])
async def test_new_liquidation_after_past_auth_failure_and_rollout_reenable_completes(
    pg, past_trips: int
) -> None:
    for _ in range(past_trips):
        await _trip_auth_failure_via_service(pg)
        past_ids = await _assert_past_auth_failure_recorded(pg)
        await auth._enable_rollout(pg)
    assert len(past_ids) == past_trips
    events_before_start = await _max_control_event_id(pg)

    await worker._seed_position(pg, "KRW-BTC", "0.1")
    broker = worker._ScriptedBroker(balances={"BTC": ("0.1", "0")})
    coordinator = worker._coordinator(pg, broker)
    started = await worker._start(coordinator)
    # 청산 시작이 과거 인증 실패보다 뒤에 새 제어 event를 남겼다(과거·현재 구분의 전제).
    assert await _max_control_event_id(pg) > events_before_start >= max(past_ids)
    assert started.status != "FAILED"

    final = await worker._drive(coordinator, pg, started.id)

    assert broker.posts() == [("KRW-BTC", "0.1")]
    assert final.status == "COMPLETED"
    assert final.verification_status == "VERIFIED"
    await _assert_completed_verified(pg, started.id, broker)
    # 새 청산이 인증 실패를 새로 기록하지 않았다(오탐 차단 없음).
    assert await _auth_failure_event_ids(pg) == past_ids


async def test_worker_job_completes_new_liquidation_after_past_auth_failure(
    pg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """운영 진입점 refresh_in_progress_operations로 돌려도 첫 claim에서 실패하지 않는다."""
    clock = auth._install_clock(monkeypatch)
    await _trip_auth_failure_via_service(pg)
    past_ids = await _assert_past_auth_failure_recorded(pg)
    await auth._enable_rollout(pg)

    await worker._seed_position(pg, "KRW-BTC", "0.1")
    broker = worker._ScriptedBroker(balances={"BTC": ("0.1", "0")})
    coordinator = worker._coordinator(pg, broker)
    started = await worker._start(coordinator)

    refreshed = []
    for _ in range(8):
        refreshed.append(await auth._tick(coordinator, clock, timedelta(seconds=16)))
        state = await worker._state(pg, started.id)
        if state.operation.status in worker.TERMINAL:
            break

    assert refreshed[0] == 1, refreshed
    assert broker.posts() == [("KRW-BTC", "0.1")]
    await _assert_completed_verified(pg, started.id, broker, refreshed=refreshed)
    assert await _auth_failure_event_ids(pg) == past_ids


# ===========================================================================
# 2. 첫 청산이 인증 실패로 FAILED → 퓨즈 재활성화 → 새 키의 두 번째 청산 성공
# ===========================================================================


def _first_fails_on_initial_accounts(broker: auth._AuthBroker) -> None:
    # 청산 자신의 조회 경로가 인증 실패를 차단한다.
    broker.accounts_script = [worker._auth_error(401, "invalid_access_key")]


def _first_fails_on_sell_post(broker: auth._AuthBroker) -> None:
    # 중앙 주문 서비스의 매도 POST 경로가 인증 실패를 차단한다.
    broker.post_steps = [(401, "invalid_access_key")]


@pytest.mark.parametrize(
    ("first_failure", "first_posts"),
    [
        pytest.param(_first_fails_on_initial_accounts, 0, id="accounts-401"),
        pytest.param(_first_fails_on_sell_post, 1, id="sell-post-401"),
    ],
)
async def test_second_liquidation_with_new_key_completes_after_first_failed_on_auth(
    pg, first_failure, first_posts: int
) -> None:
    await worker._seed_position(pg, "KRW-BTC", "0.1")
    broker = auth._AuthBroker(pg, balances={"BTC": ("0.1", "0")})
    first_failure(broker)
    coordinator = worker._coordinator(pg, broker)
    first_key = str(uuid4())

    first = await worker._start(coordinator, first_key)
    first_final = await worker._drive(coordinator, pg, first.id, rounds=4)
    first_state = await worker._state(pg, first.id)

    assert first_final.status == "FAILED", first_final
    assert first_final.verification_status != "VERIFIED"
    assert len(broker.posts()) == first_posts
    past_ids = await _assert_past_auth_failure_recorded(pg)
    failed_snapshot = (
        first_state.operation.status,
        first_state.operation.verification_status,
        first_state.operation.error_summary,
        first_state.operation.completed_at,
        first_state.operation.version,
    )

    # 운영자가 키를 복구하고(대역의 오류 대본은 이미 소진) 퓨즈를 다시 켠다.
    await auth._enable_rollout(pg)
    second_key = str(uuid4())
    second = await worker._start(worker._coordinator(pg, broker), second_key)
    assert second.id != first.id
    second_final = await worker._drive(coordinator, pg, second.id)

    assert second_final.status == "COMPLETED"
    assert second_final.verification_status == "VERIFIED"
    # 첫 청산의 거부된 POST 뒤 두 번째 청산의 매도가 정확히 하나 더 나간다.
    assert broker.posts() == [("KRW-BTC", "0.1")] * (first_posts + 1)
    await _assert_completed_verified(pg, second.id, broker)
    assert await _auth_failure_event_ids(pg) == past_ids

    # 첫 operation은 FAILED 그대로이며 다시 열리지 않는다.
    first_after = await worker._state(pg, first.id)
    assert (
        first_after.operation.status,
        first_after.operation.verification_status,
        first_after.operation.error_summary,
        first_after.operation.completed_at,
        first_after.operation.version,
    ) == failed_snapshot
    assert first_after.operation_count == 2


# ===========================================================================
# 3. 준비 단계 drain(BLOCKING)에 머물다 이어지는 청산
# ===========================================================================


async def _blocking_operation_after_past_auth_failure(pg_ns):
    """인증 실패 시점에 SUBMITTING이던 POST가 남아 새 청산이 BLOCKING drain에 머문다."""
    await _seed_submitting_intent(pg_ns)
    # 차단은 커밋되고 drain 미확인만 예외로 알린다.
    with pytest.raises(LiveOrderControlDrainPendingError):
        await _trip_auth_failure_via_service(pg_ns)
    past_ids = await _assert_past_auth_failure_recorded(pg_ns)
    await auth._enable_rollout(pg_ns)

    await worker._seed_position(pg_ns, "KRW-BTC", "0.1")
    broker = worker._ScriptedBroker(balances={"BTC": ("0.1", "0")})
    coordinator = worker._coordinator(pg_ns, broker)
    started = await worker._start(coordinator)
    assert started.phase == "BLOCKING", started

    # drain이 끝나지 않았으므로 claim해도 BLOCKING에 머물고 브로커 호출이 없다.
    waiting = await coordinator.refresh_operation(started.id)
    assert waiting.phase == "BLOCKING", waiting
    assert waiting.status != "FAILED", waiting
    assert broker.calls == []
    return coordinator, broker, started.id, past_ids


async def test_blocking_drain_then_continue_is_not_failed_by_past_auth_failure(pg) -> None:
    coordinator, broker, operation_id, past_ids = (
        await _blocking_operation_after_past_auth_failure(pg)
    )

    # 기존 POST가 종결되면 drain이 끝나고 청산이 이어진다.
    await worker._resolve_intent(pg, DRAIN_SOURCE_REF)
    final = await worker._drive(coordinator, pg, operation_id)

    assert final.status == "COMPLETED"
    assert final.verification_status == "VERIFIED"
    assert broker.posts() == [("KRW-BTC", "0.1")]
    await _assert_completed_verified(pg, operation_id, broker)
    assert await _auth_failure_event_ids(pg) == past_ids


async def test_auth_failure_after_blocking_operation_creation_still_fails_it(pg) -> None:
    """대조군: 생성 **뒤**의 인증 실패는 퓨즈를 다시 켜도 실패 종결한다(위 테스트가 무조건 통과가 아님)."""
    coordinator, broker, operation_id, past_ids = (
        await _blocking_operation_after_past_auth_failure(pg)
    )

    with pytest.raises(LiveOrderControlDrainPendingError):
        await _trip_auth_failure_via_service(pg)
    assert len(await _auth_failure_event_ids(pg)) == len(past_ids) + 1
    await auth._enable_rollout(pg)
    await worker._resolve_intent(pg, DRAIN_SOURCE_REF)
    final = await worker._drive(coordinator, pg, operation_id)
    state = await worker._state(pg, operation_id)

    assert final.status == "FAILED"
    assert final.verification_status != "VERIFIED"
    assert state.operation.error_summary is not None
    assert state.operation.error_summary.startswith("UPBIT_AUTH_FAILURE")
    assert broker.mutations() == []
    assert state.control.mode == LIVE_ORDER_MODE_BLOCK_ALL
