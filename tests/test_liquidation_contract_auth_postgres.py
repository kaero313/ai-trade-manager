"""ATM-P0-004 취소 단계 밖의 인증 실패 계약 테스트 (PostgreSQL).

계약: docs/plans/p0-004-liquidation-proof.md §4 마지막 문단, docs/OPERATIONS.md §6.5
"인증·권한·허용 IP·HTTP 418은 rollout 퓨즈 OFF, BLOCK_ALL, 치명 로그를 적용하고 청산을 실패 종결".

검토 기록 docs/reviews/2026-12-22-p0-004-liquidation-independent-review.md의 H1·M1을 실행으로 재현한다.

- H1: 관리 주문 정리(RECONCILING_CANCELED_ORDERS)·체결 대기(WAITING_FILLS)의 identifier 조회 인증 실패
- M1: 매도 POST(SUBMITTING)의 인증·권한 거부

H1은 운영 진입점 refresh_in_progress_operations로 돌린다. 이 진입점은 due 시각(next_run_at)과
contract_version을 거른다. 청산 모듈의 시계(liquidation_v2.utcnow)를 monkeypatch로 앞당겨
due 시각을 실제로 지나게 한다. 주문 서비스·제어 서비스는 실제 시계를 그대로 쓴다.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
import test_liquidation_contract_worker_postgres as worker
from sqlalchemy import select, update

from app.db.live_order_control_repository import (
    LIVE_ORDER_MODE_BLOCK_ALL,
    LiveOrderControlRepository,
)
from app.db.repository import LIVE_ORDER_V2_ENABLED_KEY
from app.models.domain import LiquidationOperation, OrderIntent, SystemConfig
from app.services.trading import liquidation_v2
from app.services.trading.live_order_control import INITIAL_EMERGENCY_REVOCATION_REASON

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

# 같은 PostgreSQL 픽스처(live, rollout ON, Gate ARMED, 런타임 활성)를 쓴다.
pg = worker.pg

RECONCILING = "RECONCILING_CANCELED_ORDERS"
WAITING_FILLS = "WAITING_FILLS"
MANAGED_IDENTIFIER = "9" * 32

AUTH_FAILURES = [
    pytest.param(401, "invalid_access_key", id="401"),
    pytest.param(403, "out_of_scope", id="403"),
    pytest.param(418, "blocked", id="418"),
]
H1_PHASES = [
    pytest.param(RECONCILING, id="reconciling"),
    pytest.param(WAITING_FILLS, id="waiting-fills"),
]


# ---------------------------------------------------------------------------
# 대역: identifier 조회와 매도 POST에 인증 오류를 주입한다
# ---------------------------------------------------------------------------


class _AuthBroker(worker._ScriptedBroker):
    """identifier 조회·매도 POST의 인증 오류를 주입하는 대본형 대역.

    identifier_error가 있으면 청산 operation이 identifier_error_phase에 들어선 뒤의
    identifier 조회부터 계속 그 오류를 낸다(키 폐기처럼 지속되는 장애). None으로 되돌리면
    운영자가 키를 복구한 상황이다.
    """

    def __init__(self, pg_ns: SimpleNamespace, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._pg = pg_ns
        self.identifier_error: tuple[int, str] | None = None
        self.identifier_error_phase: str | None = None
        self.identifier_error_started = False
        self.auth_phases: list[str | None] = []
        self.post_steps: list[tuple[int, str] | None] = []

    async def _current_phase(self) -> str | None:
        async with self._pg.factory() as db:
            phase = await db.scalar(
                select(LiquidationOperation.phase)
                .order_by(LiquidationOperation.id.desc())
                .limit(1)
            )
            await db.commit()
        return phase

    async def get_order(self, uuid_: str | None = None, identifier: str | None = None):
        if identifier is not None and self.identifier_error is not None:
            phase = await self._current_phase()
            if self.identifier_error_started or phase == self.identifier_error_phase:
                self.identifier_error_started = True
                self.calls.append(("get_order", identifier))
                self.auth_phases.append(phase)
                raise worker._auth_error(*self.identifier_error)
        return await super().get_order(uuid_=uuid_, identifier=identifier)

    async def create_order(
        self,
        market: str,
        side: str,
        ord_type: str,
        volume: str | None = None,
        price: str | None = None,
        identifier: str | None = None,
    ):
        if self.post_steps:
            step = self.post_steps.pop(0)
            if step is not None:
                self.calls.append(("post", market, volume))
                raise worker._auth_error(*step)
        return await super().create_order(
            market=market,
            side=side,
            ord_type=ord_type,
            volume=volume,
            price=price,
            identifier=identifier,
        )

    def cancels(self) -> int:
        return sum(1 for call in self.calls if call[0] == "cancel")

    def fill_open_sells(self) -> None:
        """대기 중인 청산 매도가 거래소에서 전량 체결된 상황을 만든다."""
        for order in self.orders.values():
            if order.get("external") or order["state"] not in {"wait", "watch"}:
                continue
            volume = Decimal(order["volume"])
            price = Decimal(self.prices.get(order["market"], worker.BTC_PRICE))
            currency = order["market"].split("-", 1)[1]
            self.balances[currency][0] -= volume
            order.update(
                state="done",
                executed_volume=format(volume, "f"),
                remaining_volume="0",
                trades=[
                    {
                        "price": format(price, "f"),
                        "volume": format(volume, "f"),
                        "funds": format(volume * price, "f"),
                    }
                ],
            )


# ---------------------------------------------------------------------------
# 시계·worker·관측 helper
# ---------------------------------------------------------------------------


class _Clock:
    """청산 모듈 시계. DB 기본값 시계(now())보다 앞서도록 1분 앞에서 시작한다."""

    def __init__(self) -> None:
        self.now = datetime.now(UTC) + timedelta(minutes=1)

    def __call__(self) -> datetime:
        return self.now


def _install_clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(liquidation_v2, "utcnow", clock)
    return clock


async def _tick(coordinator, clock: _Clock, advance: timedelta) -> int:
    """시계를 advance만큼 옮기고 운영 worker 진입점을 한 번 실행한다."""
    clock.now += advance
    return await coordinator.refresh_in_progress_operations()


async def _run_until_identifier_auth_failure(
    coordinator, broker: _AuthBroker, clock: _Clock, *, ticks: int = 6
) -> None:
    for _ in range(ticks):
        await _tick(coordinator, clock, timedelta(seconds=16))
        if broker.auth_phases:
            return
    pytest.fail(
        "시나리오 전제 실패: identifier 조회 인증 오류가 주입되지 않았습니다. "
        f"calls={Counter(broker.names())}"
    )


async def _snapshot(pg_ns, operation_id: int) -> SimpleNamespace:
    state = await worker._state(pg_ns, operation_id)
    async with pg_ns.factory() as db:
        state.gate = await LiveOrderControlRepository().get_submission_gate_snapshot(db)
        state.liquidation_intents = list(
            (
                await db.scalars(
                    select(OrderIntent)
                    .where(OrderIntent.liquidation_operation_id == operation_id)
                    .order_by(OrderIntent.id)
                )
            ).all()
        )
        await db.commit()
    return state


def _observed(state: SimpleNamespace, broker: _AuthBroker, **extra: Any) -> str:
    op = state.operation
    return (
        f"status={op.status} phase={op.phase} verification={op.verification_status} "
        f"auth={op.emergency_authorization_status}/{op.emergency_revocation_reason} "
        f"rollout={state.rollout} gate={state.control.mode}/"
        f"{state.control.active_liquidation_operation_id} retry={op.retry_count} "
        f"error={op.error_summary!r} calls={dict(Counter(broker.names()))} "
        f"posts={broker.posts()} auth_phases={broker.auth_phases} "
        + " ".join(f"{key}={value}" for key, value in extra.items())
    )


def _assert_failed_with_fuse_off_and_authorization_closed(
    state: SimpleNamespace, observed: str
) -> None:
    """§4: 실패 종결 + rollout 퓨즈 OFF + BLOCK_ALL + 청산 권한 닫힘·회수."""
    op = state.operation
    assert op.status == "FAILED", observed
    assert op.phase == "TERMINAL", observed
    assert op.verification_status != "VERIFIED", observed
    assert op.completed_at is not None, observed
    assert op.next_run_at is None, observed
    assert state.rollout is False, observed
    assert state.control.mode == LIVE_ORDER_MODE_BLOCK_ALL, observed
    assert state.control.active_liquidation_operation_id is None, observed
    # 권한은 CLOSED이거나 실제로 회수된 REVOKED여야 한다.
    # 승인 전 placeholder(FAIL_CLOSED_NOT_AUTHORIZED)는 terminal 정리가 끝나지 않은 상태다.
    assert op.emergency_authorization_status in {"CLOSED", "REVOKED"}, observed
    if op.emergency_authorization_status == "REVOKED":
        assert op.emergency_revocation_reason != INITIAL_EMERGENCY_REVOCATION_REASON, observed
    assert state.gate.emergency_submission_allowed(op.id) is False, observed
    assert state.gate.general_submission_allowed is False, observed


async def _enable_rollout(pg_ns) -> None:
    """운영자가 키·IP를 복구한 뒤 rollout 퓨즈를 다시 켠 상황."""
    async with pg_ns.factory() as db, db.begin():
        await db.execute(
            update(SystemConfig)
            .where(SystemConfig.config_key == LIVE_ORDER_V2_ENABLED_KEY)
            .values(config_value="true")
        )


async def _h1_broker(pg_ns, phase: str, status_code: int, error_name: str) -> _AuthBroker:
    if phase == RECONCILING:
        # 봇이 낸 지정가 매도(관리 주문)가 열려 있다. 취소 확인 뒤 OrderIntent reconcile에서
        # identifier 조회가 인증 오류를 받는다.
        await worker._seed_position(pg_ns, "KRW-BTC", "0.1")
        now = datetime.now(UTC)
        async with pg_ns.factory() as db, db.begin():
            db.add(
                OrderIntent(
                    intent_key="9" * 64,
                    identifier=MANAGED_IDENTIFIER,
                    request_fingerprint="e" * 64,
                    source_type="TEST",
                    source_ref="managed-limit-sell",
                    execution_policy="GENERAL",
                    broker="UPBIT",
                    account_scope="primary",
                    market="KRW-BTC",
                    side="ask",
                    ord_type="limit",
                    requested_price=Decimal("100000000"),
                    requested_volume=Decimal("0.1"),
                    submission_status="ACCEPTED",
                    exchange_uuid="managed-1",
                    exchange_state="wait",
                    post_attempt_count=1,
                    submitted_at=now,
                )
            )
        broker = _AuthBroker(pg_ns, balances={"BTC": ("0", "0.1")})
        broker.add_open_order("managed-1", volume="0.1", identifier=MANAGED_IDENTIFIER)
        broker.orders["managed-1"]["external"] = False
        broker.own_identifiers[MANAGED_IDENTIFIER] = "managed-1"
    else:
        # 청산 매도가 접수만 되고 체결을 기다리는 동안 identifier 조회가 인증 오류를 받는다.
        broker = _AuthBroker(pg_ns, balances={"BTC": ("0.1", "0")})
        broker.sell_fill_ratio = Decimal("0")
        broker.sell_state = "wait"
    broker.identifier_error = (status_code, error_name)
    broker.identifier_error_phase = phase
    return broker


# ===========================================================================
# H1: identifier 조회 인증 실패 → 실패 종결, 이후 브로커 호출 없음
# ===========================================================================


@pytest.mark.parametrize("phase", H1_PHASES)
@pytest.mark.parametrize(("status_code", "error_name"), AUTH_FAILURES)
async def test_identifier_lookup_auth_failure_fails_operation_and_stops_worker(
    pg,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    status_code: int,
    error_name: str,
) -> None:
    clock = _install_clock(monkeypatch)
    broker = await _h1_broker(pg, phase, status_code, error_name)
    coordinator = worker._coordinator(pg, broker)
    started = await worker._start(coordinator)

    await _run_until_identifier_auth_failure(coordinator, broker, clock)
    at_failure = await _snapshot(pg, started.id)
    calls_at_failure = len(broker.calls)
    posts_at_failure = broker.posts()
    next_run_in = (
        (at_failure.operation.next_run_at - clock.now).total_seconds()
        if at_failure.operation.next_run_at is not None
        else None
    )

    # 키 장애가 계속되는 동안 운영 worker가 due 시각을 넘겨 여러 번 돈다.
    refreshed = []
    for advance in (
        timedelta(seconds=5),
        timedelta(seconds=16),
        timedelta(seconds=16),
        timedelta(minutes=16),
        timedelta(minutes=16),
    ):
        refreshed.append(await _tick(coordinator, clock, advance))
    final = await _snapshot(pg, started.id)
    late_calls = broker.calls[calls_at_failure:]
    observed = _observed(
        at_failure,
        broker,
        next_run_in_s=next_run_in,
        refreshed=refreshed,
        late_calls=dict(Counter(call[0] for call in late_calls)),
        final_status=final.operation.status,
        final_phase=final.operation.phase,
    )

    # 시나리오 전제: 인증 오류는 의도한 phase의 identifier 조회에서 처음 났다.
    assert broker.auth_phases[0] == phase, observed
    assert len(posts_at_failure) == (1 if phase == WAITING_FILLS else 0), observed

    _assert_failed_with_fuse_off_and_authorization_closed(at_failure, observed)
    # 종결된 operation은 due 대상이 아니다. 조회·취소·매도가 더 나가지 않는다.
    assert refreshed == [0, 0, 0, 0, 0], observed
    assert late_calls == [], observed
    assert broker.posts() == posts_at_failure, observed
    _assert_failed_with_fuse_off_and_authorization_closed(final, observed)


@pytest.mark.parametrize("phase", H1_PHASES)
@pytest.mark.parametrize(("status_code", "error_name"), AUTH_FAILURES)
async def test_stale_operation_never_resumes_after_rollout_is_reenabled(
    pg,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    status_code: int,
    error_name: str,
) -> None:
    """인증 실패 뒤 운영자가 키를 복구하고 퓨즈를 다시 켜도 오래된 operation은 재개되지 않는다."""
    clock = _install_clock(monkeypatch)
    broker = await _h1_broker(pg, phase, status_code, error_name)
    coordinator = worker._coordinator(pg, broker)
    started = await worker._start(coordinator)

    await _run_until_identifier_auth_failure(coordinator, broker, clock)
    posts_at_failure = broker.posts()
    cancels_at_failure = broker.cancels()

    broker.identifier_error = None
    if phase == WAITING_FILLS:
        broker.fill_open_sells()
    await _enable_rollout(pg)
    refreshed = []
    for advance in (
        timedelta(seconds=16),
        timedelta(minutes=16),
        timedelta(minutes=16),
        timedelta(minutes=16),
    ):
        refreshed.append(await _tick(coordinator, clock, advance))
    final = await _snapshot(pg, started.id)
    observed = _observed(final, broker, refreshed=refreshed)

    assert broker.auth_phases[0] == phase, observed
    assert final.rollout is True, observed  # 운영자가 다시 켠 상태가 유지된다
    # 가장 위험한 결과: 오래된 operation이 새 확인 없이 매도 POST를 보낸다.
    assert broker.posts() == posts_at_failure, observed
    assert broker.cancels() == cancels_at_failure, observed
    assert [intent.post_attempt_count for intent in final.liquidation_intents] == [
        1
    ] * len(posts_at_failure), observed
    # 재개되어 성공 판정으로 닫히지도 않는다.
    assert final.operation.status == "FAILED", observed
    assert final.operation.verification_status != "VERIFIED", observed
    assert final.control.mode == LIVE_ORDER_MODE_BLOCK_ALL, observed
    assert final.gate.emergency_submission_allowed(final.operation.id) is False, observed


# ===========================================================================
# M1: 매도 POST 인증·권한 거부 → 실패 종결
# ===========================================================================

POST_AUTH_FAILURES = [
    pytest.param(401, "invalid_access_key", id="post-401"),
    pytest.param(403, "out_of_scope", id="post-403"),
    pytest.param(418, "blocked", id="post-418"),
    pytest.param(400, "out_of_scope", id="post-400-out_of_scope"),
]


@pytest.mark.parametrize(("status_code", "error_name"), POST_AUTH_FAILURES)
async def test_sell_post_auth_rejection_fails_operation(
    pg,
    status_code: int,
    error_name: str,
) -> None:
    await worker._seed_position(pg, "KRW-BTC", "0.1")
    broker = _AuthBroker(pg, balances={"BTC": ("0.1", "0")})
    broker.post_steps = [(status_code, error_name)]
    coordinator = worker._coordinator(pg, broker)

    started = await worker._start(coordinator)
    await worker._drive(coordinator, pg, started.id)
    state = await _snapshot(pg, started.id)
    observed = _observed(state, broker)

    assert broker.posts() == [("KRW-BTC", "0.1")], observed
    _assert_failed_with_fuse_off_and_authorization_closed(state, observed)


@pytest.mark.parametrize(("status_code", "error_name"), POST_AUTH_FAILURES)
async def test_first_sell_post_auth_rejection_stops_remaining_targets(
    pg,
    status_code: int,
    error_name: str,
) -> None:
    broker = _AuthBroker(
        pg,
        balances={"BTC": ("0.1", "0"), "ETH": ("2", "0")},
        markets=("KRW-BTC", "KRW-ETH"),
        prices={"KRW-BTC": worker.BTC_PRICE, "KRW-ETH": "5000000"},
    )
    broker.post_steps = [(status_code, error_name)]
    coordinator = worker._coordinator(pg, broker)

    started = await worker._start(coordinator)
    await worker._drive(coordinator, pg, started.id)
    state = await _snapshot(pg, started.id)
    observed = _observed(state, broker)

    # 첫 POST가 인증 거부되면 나머지 대상에는 POST를 보내지 않는다.
    assert len(broker.posts()) == 1, observed
    _assert_failed_with_fuse_off_and_authorization_closed(state, observed)


@pytest.mark.parametrize(("status_code", "error_name"), POST_AUTH_FAILURES)
async def test_auth_rejection_after_a_filled_target_is_failure_and_keeps_fill_evidence(
    pg,
    status_code: int,
    error_name: str,
) -> None:
    broker = _AuthBroker(
        pg,
        balances={"BTC": ("0.1", "0"), "ETH": ("2", "0")},
        markets=("KRW-BTC", "KRW-ETH"),
        prices={"KRW-BTC": worker.BTC_PRICE, "KRW-ETH": "5000000"},
    )
    broker.post_steps = [None, (status_code, error_name)]  # 첫 대상은 전량 체결, 둘째는 거부
    coordinator = worker._coordinator(pg, broker)

    started = await worker._start(coordinator)
    final = await worker._drive(coordinator, pg, started.id)
    state = await _snapshot(pg, started.id)
    observed = _observed(state, broker)

    posts = broker.posts()
    assert len(posts) == 2, observed
    filled_market, filled_volume = posts[0]
    rejected_market = posts[1][0]

    assert final.status != "COMPLETED", observed
    assert not (final.status == "PARTIAL" and final.verification_status == "VERIFIED"), observed
    _assert_failed_with_fuse_off_and_authorization_closed(state, observed)

    # 앞서 체결된 대상의 증거는 지워지지 않는다.
    filled_items = [item for item in final.items if item.market == filled_market]
    assert len(filled_items) == 1, observed
    filled_item = filled_items[0]
    filled_intents = [i for i in state.liquidation_intents if i.market == filled_market]
    assert len(filled_intents) == 1, observed
    filled_intent = filled_intents[0]
    assert filled_item.intent_id == filled_intent.id, observed
    assert filled_intent.exchange_uuid is not None, observed
    assert filled_item.exchange_uuid == filled_intent.exchange_uuid, observed
    assert filled_item.submission_status == "ACCEPTED", observed
    assert filled_intent.submission_status == "ACCEPTED", observed
    assert filled_intent.exchange_state == "done", observed
    assert filled_intent.projection_status == "APPLIED", observed
    assert Decimal(str(filled_intent.executed_volume)) == Decimal(filled_volume), observed
    assert state.history_count == 1, observed
    # 거부된 대상은 청산된 것으로 표시되지 않는다.
    rejected_items = [item for item in final.items if item.market == rejected_market]
    assert all(item.result_code != "LIQUIDATED" for item in rejected_items), observed
