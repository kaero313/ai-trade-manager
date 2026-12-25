"""ATM-P0-004 전량청산 worker 계약 독립 테스트 (PostgreSQL).

계약 원본: docs/plans/p0-004-liquidation-proof.md §1·§2·§4·§5, docs/OPERATIONS.md §6.5.
실제 PostgreSQL과 대본형 브로커 대역으로 worker를 끝까지 돌리고, 관측 가능한 결과만 단언한다.

- 브로커 대역이 받은 호출(취소 DELETE, 주문 POST, 조회)과 POST 시점의 미체결 주문
- 저장된 operation의 status·phase·verification_status·result_code
- Gate mode, 청산 권한 상태, rollout 퓨즈
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException, Response
from sqlalchemy import func, null, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.routes import status as status_route
from app.db.live_order_control_repository import (
    CONTROL_ACTION_ARMED,
    CONTROL_SOURCE_REST,
    LIVE_ORDER_MODE_ARMED,
    LIVE_ORDER_MODE_BLOCK_ALL,
    LiveOrderControlRepository,
    build_control_request_fingerprint,
)
from app.db.repository import LIVE_ORDER_V2_ENABLED_KEY
from app.models.domain import (
    Asset,
    BotConfig,
    LiquidationOperation,
    LiquidationOperationEvent,
    LiquidationOrderCancellation,
    LiveOrderControl,
    LiveOrderControlEvent,
    OrderHistory,
    OrderIntent,
    Position,
    SystemConfig,
    TradingModeControl,
    TradingModeControlEvent,
)
from app.models.schemas import LiquidateAllRequest
from app.services.brokers.upbit import UpbitAPIError
from app.services.trading.liquidation import LiquidationCoordinator
from app.services.trading.liquidation_v2 import build_liquidation_request_fingerprint
from app.services.trading.live_order_control import LiveOrderControlPolicyError
from app.services.trading.live_order_submission_barrier import LiveOrderSubmissionBarrier

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

TERMINAL = {"COMPLETED", "PARTIAL", "FAILED", "NO_ASSETS"}
FINGERPRINT = build_liquidation_request_fingerprint("ACCOUNT_ALL")
BTC_PRICE = "100000000"
TASK_TIMEOUT_SECONDS = 30


# ---------------------------------------------------------------------------
# PostgreSQL 픽스처: live 모드, rollout ON, Gate ARMED, 런타임 활성에서 시작
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def pg(test_database_url: str):
    database_name = test_database_url.rsplit("/", maxsplit=1)[-1].split("?", 1)[0]
    if not database_name.endswith("_test"):
        pytest.fail("운영 DB 오접속 방지를 위해 테스트 DB 이름은 _test로 끝나야 합니다.")
    engine = create_async_engine(test_database_url, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    truncate = text(
        "TRUNCATE TABLE order_history, order_intents, live_order_control_events, "
        "live_order_controls, liquidation_operations, positions, assets, "
        "trading_mode_control_events, trading_mode_controls, bot_configs, "
        "system_configs RESTART IDENTITY CASCADE"
    )
    async with engine.begin() as connection:
        await connection.execute(truncate)
    async with factory() as session:
        now = datetime.now(UTC)
        session.add_all(
            [
                SystemConfig(
                    config_key=LIVE_ORDER_V2_ENABLED_KEY,
                    config_value="true",
                    description="청산 계약 테스트 rollout",
                ),
                SystemConfig(
                    config_key="trading_mode",
                    config_value="live",
                    description="청산 계약 테스트 거래 모드 mirror",
                ),
                BotConfig(id=1, config_json={}, is_active=True),
            ]
        )
        control = LiveOrderControl(
            broker="UPBIT",
            account_scope="primary",
            reason_code="TEST_INITIALIZED",
            reason_text="청산 계약 테스트 fail-closed 초기화",
            changed_source="SYSTEM",
            changed_actor_ref="pytest",
            blocked_at=now,
        )
        session.add(control)
        mode_control = TradingModeControl(
            id=1,
            mode="live",
            version=2,
            reason_code="TEST_LIVE_ENABLED",
            reason_text="청산 계약 테스트 live 모드",
            changed_source="REST",
            changed_actor_ref="pytest",
            changed_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(mode_control)
        await session.flush()
        session.add_all(
            [
                LiveOrderControlEvent(
                    control_id=control.id,
                    generation=control.generation,
                    request_id=None,
                    request_fingerprint=None,
                    action="INITIALIZED",
                    from_mode=None,
                    to_mode=LIVE_ORDER_MODE_BLOCK_ALL,
                    reason_code=control.reason_code,
                    reason_text=control.reason_text,
                    source="SYSTEM",
                    actor_ref="pytest",
                    liquidation_operation_id=None,
                    created_at=now,
                ),
                TradingModeControlEvent(
                    control_id=mode_control.id,
                    version=1,
                    request_id=None,
                    request_fingerprint=None,
                    reauth_jti=None,
                    action="INITIALIZED",
                    from_mode=None,
                    to_mode="paper",
                    reason_code="TEST_INITIALIZED",
                    reason_text="청산 계약 테스트 paper 초기화",
                    source="SYSTEM",
                    actor_ref="pytest",
                    legacy_raw_value="paper",
                    created_at=now,
                ),
                TradingModeControlEvent(
                    control_id=mode_control.id,
                    version=2,
                    request_id=str(uuid4()),
                    request_fingerprint="b" * 64,
                    reauth_jti=str(uuid4()),
                    action="LIVE_ENABLED",
                    from_mode="paper",
                    to_mode="live",
                    reason_code=mode_control.reason_code,
                    reason_text=mode_control.reason_text,
                    source="REST",
                    actor_ref="pytest",
                    legacy_raw_value=None,
                    created_at=now,
                ),
            ]
        )
        reason_code = "TEST_ARMED"
        reason_text = "청산 계약 테스트 일반 주문 승인"
        await LiveOrderControlRepository().transition_control(
            session,
            expected_generation=1,
            expected_version=1,
            target_mode=LIVE_ORDER_MODE_ARMED,
            active_liquidation_operation_id=None,
            action=CONTROL_ACTION_ARMED,
            request_id=uuid4(),
            request_fingerprint=build_control_request_fingerprint(
                action=CONTROL_ACTION_ARMED,
                expected_generation=1,
                expected_version=1,
                target_mode=LIVE_ORDER_MODE_ARMED,
                active_liquidation_operation_id=None,
                reason_code=reason_code,
                reason_text=reason_text,
                source=CONTROL_SOURCE_REST,
                actor_ref="pytest",
                confirmation="ENABLE_LIVE_ORDERS",
            ),
            reason_code=reason_code,
            reason_text=reason_text,
            source=CONTROL_SOURCE_REST,
            actor_ref="pytest",
            now=now,
        )
        await session.commit()
    try:
        yield SimpleNamespace(engine=engine, factory=factory)
    finally:
        async with engine.begin() as connection:
            await connection.execute(truncate)
        await engine.dispose()


# ---------------------------------------------------------------------------
# 대본형 Upbit 대역
# ---------------------------------------------------------------------------

PASS = object()  # accounts_script에서 "현재 잔고를 그대로 반환"


def _auth_error(status_code: int = 401, name: str = "invalid_access_key") -> UpbitAPIError:
    return UpbitAPIError(
        status_code,
        {"error": {"name": name, "message": "인증 실패"}},
        error_name=name,
        message="인증 실패",
    )


class _ScriptedBroker:
    """잔고·미체결 주문·취소·매도 체결을 상태로 들고 호출을 기록한다."""

    def __init__(
        self,
        *,
        balances: dict[str, tuple[str, str]] | None = None,
        markets: tuple[str, ...] = ("KRW-BTC",),
        prices: dict[str, str] | None = None,
    ) -> None:
        self.balances: dict[str, list[Decimal]] = {"KRW": [Decimal("10000"), Decimal("0")]}
        for currency, (balance, locked) in (balances or {}).items():
            self.balances[currency] = [Decimal(balance), Decimal(locked)]
        self.markets = list(markets)
        self.prices = dict(prices or {"KRW-BTC": BTC_PRICE})
        self.orders: dict[str, dict[str, Any]] = {}
        self.own_identifiers: dict[str, str] = {}
        self.calls: list[tuple[Any, ...]] = []
        self.accounts_script: list[Any] = []
        self.open_orders_script: list[Any] = []
        self.cancel_script: list[Any] = []
        self.default_cancel = "cancel"
        self.lookup_errors: dict[str, list[BaseException]] = {}
        self.partial_fill_on_cancel: dict[str, Decimal] = {}
        self.sell_fill_ratio = Decimal("1")
        self.sell_state = "done"
        self.after_post: Callable[[], None] | None = None
        self.post_script: list[BaseException] = []
        self.open_external_at_post: list[list[str]] = []
        self.cancel_entered: asyncio.Event | None = None
        self.cancel_release: asyncio.Event | None = None

    # -- 관측 helper --------------------------------------------------------

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]

    def posts(self) -> list[tuple[str, str]]:
        return [(call[1], call[2]) for call in self.calls if call[0] == "post"]

    def deletes_for(self, uuid_: str) -> int:
        return sum(1 for call in self.calls if call[0] == "cancel" and uuid_ in call[1])

    def mutations(self) -> list[tuple[Any, ...]]:
        return [call for call in self.calls if call[0] in {"cancel", "post"}]

    # -- 상태 조작 helper ---------------------------------------------------

    def add_open_order(
        self,
        uuid_: str,
        *,
        market: str = "KRW-BTC",
        side: str = "ask",
        volume: str = "0.1",
        state: str = "wait",
        identifier: str | None = None,
    ) -> None:
        self.orders[uuid_] = {
            "uuid": uuid_,
            "identifier": identifier,
            "market": market,
            "side": side,
            "ord_type": "limit",
            "state": state,
            "price": "100000000",
            "volume": volume,
            "executed_volume": "0",
            "remaining_volume": volume,
            "paid_fee": "0",
            "external": True,
        }

    def _apply_cancel(self, uuid_: str) -> None:
        order = self.orders.get(uuid_)
        if order is None or order["state"] not in {"wait", "watch"}:
            return
        currency = order["market"].split("-", 1)[1]
        volume = Decimal(order["volume"])
        filled = self.partial_fill_on_cancel.get(uuid_, Decimal("0"))
        remaining = volume - filled
        if order["side"] == "ask":
            account = self.balances.setdefault(currency, [Decimal("0"), Decimal("0")])
            account[1] -= volume
            account[0] += remaining
        order["executed_volume"] = format(filled, "f")
        order["remaining_volume"] = format(remaining, "f")
        order["state"] = "cancel"
        if filled > 0:
            price = Decimal(order["price"])
            order["trades"] = [
                {
                    "price": format(price, "f"),
                    "volume": format(filled, "f"),
                    "funds": format(filled * price, "f"),
                }
            ]

    # -- BaseBrokerClient 대역 ---------------------------------------------

    async def get_accounts(self):
        self.calls.append(("accounts",))
        if self.accounts_script:
            step = self.accounts_script.pop(0)
            if isinstance(step, BaseException):
                raise step
            if step is not PASS:
                return step
        return [
            {"currency": currency, "balance": format(values[0], "f"), "locked": format(values[1], "f")}
            for currency, values in self.balances.items()
        ]

    async def get_orders_open(self, states=None, page=1, limit=100, order_by="asc", **_kwargs):
        self.calls.append(("open_orders", page))
        if self.open_orders_script:
            step = self.open_orders_script.pop(0)
            if isinstance(step, BaseException):
                raise step
        wanted = set(states or ["wait", "watch"])
        rows = [
            {key: value for key, value in order.items() if key != "external"}
            for order in self.orders.values()
            if order["state"] in wanted
        ]
        start = (int(page) - 1) * int(limit)
        return rows[start : start + int(limit)]

    async def cancel_orders_by_ids(self, uuids: list[str]):
        self.calls.append(("cancel", tuple(uuids)))
        if self.cancel_entered is not None:
            self.cancel_entered.set()
        if self.cancel_release is not None:
            await self.cancel_release.wait()
        step = self.cancel_script.pop(0) if self.cancel_script else self.default_cancel
        if isinstance(step, BaseException):
            raise step
        if step == "ignore":
            return {"success": {"count": 0, "orders": []}, "failed": {"count": 0, "orders": []}}
        for uuid_ in uuids:
            self._apply_cancel(uuid_)
        if step == "cancel_then_timeout":
            raise TimeoutError("취소 응답 유실")
        if isinstance(step, tuple) and step[0] == "cancel_then_raise":
            raise step[1]
        return {
            "success": {"count": len(uuids), "orders": [{"uuid": u} for u in uuids]},
            "failed": {"count": 0, "orders": []},
        }

    async def get_order(self, uuid_: str | None = None, identifier: str | None = None):
        self.calls.append(("get_order", uuid_ or identifier))
        key = uuid_ or identifier or ""
        queue = self.lookup_errors.get(key)
        if queue:
            raise queue.pop(0)
        if identifier is not None:
            uuid_ = self.own_identifiers[identifier]
        order = self.orders[str(uuid_)]
        return {k: v for k, v in order.items() if k != "external"}

    async def get_all_markets(self):
        self.calls.append(("markets",))
        return [{"market": market} for market in self.markets]

    async def get_ticker(self, markets: list[str]):
        self.calls.append(("ticker", tuple(markets)))
        return [{"market": market, "trade_price": self.prices[market]} for market in markets]

    async def create_order(
        self,
        market: str,
        side: str,
        ord_type: str,
        volume: str | None = None,
        price: str | None = None,
        identifier: str | None = None,
    ):
        assert identifier is not None and volume is not None
        self.calls.append(("post", market, volume))
        if self.post_script:
            raise self.post_script.pop(0)
        self.open_external_at_post.append(
            [
                uuid_
                for uuid_, order in self.orders.items()
                if order.get("external") and order["state"] in {"wait", "watch"}
            ]
        )
        currency = market.split("-", 1)[1]
        requested = Decimal(volume)
        executed = requested * self.sell_fill_ratio
        account = self.balances.setdefault(currency, [Decimal("0"), Decimal("0")])
        account[0] -= executed
        assert account[0] >= 0, "대역 잔고보다 많은 매도가 제출되었습니다."
        remaining = requested - executed
        state = self.sell_state
        trade_price = Decimal(self.prices.get(market, BTC_PRICE))
        payload: dict[str, Any] = {
            "uuid": f"sell-{identifier}",
            "identifier": identifier,
            "market": market,
            "side": side,
            "ord_type": ord_type,
            "price": price,
            "volume": volume,
            "state": state,
            "executed_volume": format(executed, "f"),
            "remaining_volume": format(remaining, "f"),
            "paid_fee": "0",
            "trades": (
                [
                    {
                        "price": format(trade_price, "f"),
                        "volume": format(executed, "f"),
                        "funds": format(executed * trade_price, "f"),
                    }
                ]
                if executed > 0
                else []
            ),
        }
        self.orders[payload["uuid"]] = {**payload, "external": False}
        self.own_identifiers[identifier] = payload["uuid"]
        if self.after_post is not None:
            self.after_post()
        return dict(payload)


# ---------------------------------------------------------------------------
# 실행·관측 helper
# ---------------------------------------------------------------------------


def _coordinator(pg, broker: _ScriptedBroker) -> LiquidationCoordinator:
    return LiquidationCoordinator(
        pg.factory, broker, LiveOrderSubmissionBarrier(pg.engine)
    )


async def _start(coordinator: LiquidationCoordinator, key: str | None = None):
    return await coordinator.execute(
        key or str(uuid4()),
        scope="ACCOUNT_ALL",
        request_fingerprint=FINGERPRINT,
    )


async def _make_cancellations_due(pg, operation_id: int) -> None:
    past = datetime.now(UTC) - timedelta(seconds=1)
    async with pg.factory() as db, db.begin():
        await db.execute(
            update(LiquidationOrderCancellation)
            .where(
                LiquidationOrderCancellation.liquidation_operation_id == operation_id,
                LiquidationOrderCancellation.status.in_(("DISCOVERED", "UNKNOWN")),
            )
            .values(next_retry_at=past)
        )


async def _drive(coordinator, pg, operation_id: int, *, rounds: int = 12):
    """terminal이 될 때까지 worker를 돌린다. 매 회차 전에 취소 재시도 시각을 당긴다.

    취소 행의 next_retry_at 기본값은 DB 시계(now())이고 claim은 앱 시계를 쓴다.
    DB 시계가 앞서 있으면 첫 claim이 다음 회차로 밀리므로 회차 수가 아닌 결과로 단언한다.
    """
    response = None
    for _ in range(rounds):
        await _make_cancellations_due(pg, operation_id)
        response = await coordinator.refresh_operation(operation_id)
        if response.status in TERMINAL:
            return response
    return response


async def _drive_until(
    coordinator,
    pg,
    operation_id: int,
    predicate: Callable[[], bool],
    *,
    rounds: int = 6,
):
    response = None
    for _ in range(rounds):
        await _make_cancellations_due(pg, operation_id)
        response = await coordinator.refresh_operation(operation_id)
        if predicate() or response.status in TERMINAL:
            return response
    return response


async def _state(pg, operation_id: int | None = None) -> SimpleNamespace:
    async with pg.factory() as db:
        operation = (
            await db.get(LiquidationOperation, operation_id)
            if operation_id is not None
            else None
        )
        control = await db.scalar(select(LiveOrderControl))
        rollout = await LiveOrderControlRepository().get_rollout_flag(db)
        bot = await db.get(BotConfig, 1)
        cancellations = (
            list(
                (
                    await db.scalars(
                        select(LiquidationOrderCancellation)
                        .where(
                            LiquidationOrderCancellation.liquidation_operation_id
                            == operation_id
                        )
                        .order_by(LiquidationOrderCancellation.id)
                    )
                ).all()
            )
            if operation_id is not None
            else []
        )
        intents = list(
            (await db.scalars(select(OrderIntent).order_by(OrderIntent.id))).all()
        )
        history_count = await db.scalar(select(func.count(OrderHistory.id)))
        operation_count = await db.scalar(select(func.count(LiquidationOperation.id)))
        event_count = await db.scalar(select(func.count(LiquidationOperationEvent.id)))
        control_event_count = await db.scalar(select(func.count(LiveOrderControlEvent.id)))
        positions = {
            symbol: Decimal(str(quantity))
            for symbol, quantity in (
                await db.execute(
                    select(Asset.symbol, Position.quantity)
                    .join(Position, Position.asset_id == Asset.id)
                    .where(Position.is_paper.is_(False))
                )
            ).all()
        }
        await db.commit()
    return SimpleNamespace(
        operation=operation,
        control=control,
        rollout=rollout,
        bot=bot,
        cancellations=cancellations,
        intents=intents,
        history_count=history_count,
        operation_count=operation_count,
        event_count=event_count,
        control_event_count=control_event_count,
        positions=positions,
    )


def _assert_closed_and_blocked(state: SimpleNamespace) -> None:
    """계약 §1: terminal 결과와 무관하게 청산 권한을 닫고 Gate를 BLOCK_ALL로 복귀."""
    assert state.operation.phase == "TERMINAL"
    assert state.operation.completed_at is not None
    assert state.control.mode == LIVE_ORDER_MODE_BLOCK_ALL
    assert state.control.active_liquidation_operation_id is None
    assert state.operation.emergency_authorization_status != "ACTIVE"


async def _seed_position(pg, market: str, quantity: str) -> None:
    async with pg.factory() as db, db.begin():
        asset = Asset(symbol=market, asset_type="crypto", base_currency="KRW", is_active=True)
        db.add(asset)
        await db.flush()
        db.add(
            Position(
                asset_id=asset.id,
                avg_entry_price=1.0,
                quantity=float(quantity),
                status="open",
                is_paper=False,
            )
        )


async def _resolve_intent(pg, source_ref: str) -> None:
    """테스트가 심은 일반 주문 intent를 거래소 거부로 종결시킨다."""
    async with pg.factory() as db, db.begin():
        await db.execute(
            update(OrderIntent)
            .where(OrderIntent.source_ref == source_ref)
            .values(submission_status="REJECTED", projection_status="SKIPPED")
        )


def _item(response, currency: str):
    matches = [item for item in response.items if item.currency == currency]
    assert matches, f"{currency} 결과 항목이 없습니다: {response.items}"
    return matches[0]


# ===========================================================================
# §1 / §4.2~4.4: 미체결 주문 취소 확인 전에는 매도 POST 없음
# ===========================================================================


async def test_sell_waits_while_cancel_lookup_still_shows_order_open(pg) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0", "0.1")})
    broker.add_open_order("manual-open-1", volume="0.1")
    broker.cancel_script = ["ignore"]  # 첫 DELETE는 효과 없음(주문이 계속 열려 있음)
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    first = await _drive_until(
        coordinator, pg, started.id, lambda: broker.deletes_for("manual-open-1") >= 1
    )

    assert first.status == "IN_PROGRESS"
    assert broker.posts() == []
    assert broker.deletes_for("manual-open-1") == 1

    final = await _drive(coordinator, pg, started.id)

    assert final.status == "COMPLETED"
    assert final.verification_status == "VERIFIED"
    assert broker.posts() == [("KRW-BTC", "0.1")]
    # 매도 POST 시점에 계좌의 외부 미체결 주문은 하나도 열려 있지 않아야 한다.
    assert broker.open_external_at_post == [[]]
    assert broker.deletes_for("manual-open-1") == 2


async def test_lost_cancel_response_blocks_sell_until_lookup_confirms(pg) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0", "0.1")})
    broker.add_open_order("manual-open-2", volume="0.1")
    broker.cancel_script = ["cancel_then_timeout"]
    broker.lookup_errors["manual-open-2"] = [UpbitAPIError(500, "일시 장애")]
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    first = await _drive_until(
        coordinator, pg, started.id, lambda: broker.deletes_for("manual-open-2") >= 1
    )
    state = await _state(pg, started.id)

    assert first.status == "IN_PROGRESS"
    assert broker.posts() == []
    assert [row.status for row in state.cancellations] == ["UNKNOWN"]

    final = await _drive(coordinator, pg, started.id)

    assert final.status == "COMPLETED"
    # 응답 유실 뒤에는 조회로만 판정한다. 같은 주문에 DELETE를 다시 보내지 않는다.
    assert broker.deletes_for("manual-open-2") == 1
    assert broker.open_external_at_post == [[]]


async def test_order_that_never_cancels_gets_at_most_three_deletes_and_no_sell(pg) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0", "0.1")})
    broker.add_open_order("stuck-open", volume="0.1")
    broker.default_cancel = "ignore"
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id, rounds=10)
    state = await _state(pg, started.id)

    assert broker.deletes_for("stuck-open") == 3
    assert broker.posts() == []
    assert final.status in TERMINAL
    assert final.status != "COMPLETED"
    assert final.verification_status != "VERIFIED"
    assert [row.status for row in state.cancellations] == ["FAILED"]
    _assert_closed_and_blocked(state)


async def test_unresolved_unknown_cancel_never_reaches_sell(pg) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0", "0.1")})
    broker.add_open_order("unknown-open", volume="0.1")
    broker.cancel_script = [TimeoutError("응답 없음")]
    broker.lookup_errors["unknown-open"] = [UpbitAPIError(503, "장애")] * 6
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id, rounds=6)

    assert final.status == "IN_PROGRESS"
    assert broker.posts() == []
    assert broker.deletes_for("unknown-open") == 1


async def test_blocking_order_intent_prevents_sell_submission(pg) -> None:
    now = datetime.now(UTC)
    async with pg.factory() as db, db.begin():
        db.add(
            OrderIntent(
                intent_key="c" * 64,
                identifier="d" * 32,
                request_fingerprint="e" * 64,
                source_type="TEST",
                source_ref="blocking-unknown",
                execution_policy="GENERAL",
                broker="UPBIT",
                account_scope="primary",
                market="KRW-ETH",
                side="bid",
                ord_type="price",
                requested_price=Decimal("5000"),
                requested_volume=None,
                submission_status="UNKNOWN",
                post_attempt_count=1,
                submitted_at=now,
            )
        )
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    blocked = await _drive(coordinator, pg, started.id, rounds=3)

    assert broker.posts() == []
    assert blocked.status == "IN_PROGRESS"
    assert blocked.phase == "RECONCILING_CANCELED_ORDERS"

    # blocking intent가 종결되면 그때 매도를 진행한다(차단 원인이 intent였음을 확인).
    await _resolve_intent(pg, "blocking-unknown")
    final = await _drive(coordinator, pg, started.id)
    assert final.status == "COMPLETED"
    assert broker.posts() == [("KRW-BTC", "0.1")]


async def test_persistent_submitting_intent_is_drained_before_any_broker_call(pg) -> None:
    now = datetime.now(UTC)
    async with pg.factory() as db, db.begin():
        intent = OrderIntent(
            intent_key="f" * 64,
            identifier="a" * 32,
            request_fingerprint="e" * 64,
            source_type="TEST",
            source_ref="inflight-submitting",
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
            submitted_at=now,
        )
        db.add(intent)
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    after = await coordinator.refresh_operation(started.id)
    state = await _state(pg, started.id)

    assert after.phase == "BLOCKING"
    assert broker.calls == []
    assert state.control.mode == LIVE_ORDER_MODE_BLOCK_ALL
    assert state.bot.is_active is False

    # 기존 POST가 종결되면 drain이 끝나고 청산이 진행된다.
    await _resolve_intent(pg, "inflight-submitting")
    final = await _drive(coordinator, pg, started.id)
    assert final.status == "COMPLETED"
    assert broker.posts() == [("KRW-BTC", "0.1")]


# ===========================================================================
# §1 / §4.6: 매도 수량은 balance 자체, 미달·잠금·미지원은 POST 없음
# ===========================================================================


async def test_sell_volume_is_full_balance_not_balance_minus_locked(pg) -> None:
    # locked 0.2는 출금 대기 등 주문이 아닌 잠금이다. 원장은 거래소 보유 합계와 일치시킨다.
    await _seed_position(pg, "KRW-BTC", "0.5")
    broker = _ScriptedBroker(balances={"BTC": ("0.3", "0.2")})
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id)
    state = await _state(pg, started.id)

    assert broker.posts() == [("KRW-BTC", "0.3")]
    assert final.status == "PARTIAL"
    btc = _item(final, "BTC")
    assert btc.requested_volume == Decimal("0.3")
    assert btc.result_code == "LOCKED_REMAINING"
    assert btc.final_locked == Decimal("0.2")
    _assert_closed_and_blocked(state)


@pytest.mark.parametrize(
    ("balances", "markets", "prices", "position", "currency", "expected_code"),
    [
        pytest.param(
            {"BTC": ("0.00001", "0")},
            ("KRW-BTC",),
            {"KRW-BTC": BTC_PRICE},
            ("KRW-BTC", "0.00001"),
            "BTC",
            "DUST_REMAINING",
            id="dust-1000krw",
        ),
        pytest.param(
            {"BTC": ("0.00004999", "0")},
            ("KRW-BTC",),
            {"KRW-BTC": BTC_PRICE},
            ("KRW-BTC", "0.00004999"),
            "BTC",
            "DUST_REMAINING",
            id="dust-4999krw",
        ),
        pytest.param(
            {"BTC": ("0", "0.1")},
            ("KRW-BTC",),
            {"KRW-BTC": BTC_PRICE},
            ("KRW-BTC", "0.1"),
            "BTC",
            "LOCKED_REMAINING",
            id="fully-locked",
        ),
        pytest.param(
            {"ABC": ("3", "0")},
            ("KRW-BTC",),
            {"KRW-BTC": BTC_PRICE},
            ("KRW-ABC", "3"),
            "ABC",
            "UNSUPPORTED_MARKET",
            id="unsupported-market",
        ),
    ],
)
async def test_unsellable_assets_get_explicit_code_without_post(
    pg,
    balances,
    markets,
    prices,
    position,
    currency,
    expected_code,
) -> None:
    await _seed_position(pg, *position)
    broker = _ScriptedBroker(balances=balances, markets=markets, prices=prices)
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id)
    state = await _state(pg, started.id)

    assert broker.posts() == []
    assert final.status == "PARTIAL"
    assert _item(final, currency).result_code == expected_code
    assert final.summary.remaining >= 1
    _assert_closed_and_blocked(state)


async def test_exactly_minimum_order_value_is_submitted(pg) -> None:
    # 0.00005 BTC × 1억 = 5,000원. 계약은 "5,000원 미만"만 dust로 본다.
    broker = _ScriptedBroker(balances={"BTC": ("0.00005", "0")})
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id)

    assert broker.posts() == [("KRW-BTC", "0.00005")]
    assert final.status == "COMPLETED"


# ===========================================================================
# §4.5: 계좌 응답 이상은 fail-closed (NO_ASSETS로 낮추지 않고 오류·재조회)
# ===========================================================================

_MALFORMED_ACCOUNTS = [
    pytest.param([{"balance": "1", "locked": "0"}], id="currency-missing"),
    pytest.param([{"currency": "", "balance": "1", "locked": "0"}], id="currency-empty"),
    pytest.param([{"currency": None, "balance": "1", "locked": "0"}], id="currency-null"),
    pytest.param([{"currency": "btc", "balance": "1", "locked": "0"}], id="currency-lower"),
    pytest.param([{"currency": "Btc", "balance": "1", "locked": "0"}], id="currency-mixed"),
    pytest.param(
        [
            {"currency": "BTC", "balance": "1", "locked": "0"},
            {"currency": "BTC", "balance": "0", "locked": "0"},
        ],
        id="currency-duplicate",
    ),
    pytest.param([{"currency": "BTC", "locked": "0"}], id="balance-missing"),
    pytest.param([{"currency": "BTC", "balance": "", "locked": "0"}], id="balance-empty"),
    pytest.param([{"currency": "BTC", "balance": "  ", "locked": "0"}], id="balance-blank"),
    pytest.param([{"currency": "BTC", "balance": None, "locked": "0"}], id="balance-null"),
    pytest.param([{"currency": "BTC", "balance": "-0.1", "locked": "0"}], id="balance-negative"),
    pytest.param([{"currency": "BTC", "balance": "NaN", "locked": "0"}], id="balance-nan"),
    pytest.param([{"currency": "BTC", "balance": "Infinity", "locked": "0"}], id="balance-inf"),
    pytest.param([{"currency": "BTC", "balance": "-Infinity", "locked": "0"}], id="balance-neg-inf"),
    pytest.param([{"currency": "BTC", "balance": "abc", "locked": "0"}], id="balance-garbage"),
    pytest.param([{"currency": "BTC", "balance": True, "locked": "0"}], id="balance-bool"),
    pytest.param([{"currency": "BTC", "balance": "1"}], id="locked-missing"),
    pytest.param([{"currency": "BTC", "balance": "1", "locked": ""}], id="locked-empty"),
    pytest.param([{"currency": "BTC", "balance": "1", "locked": "-1"}], id="locked-negative"),
    pytest.param([{"currency": "BTC", "balance": "1", "locked": "NaN"}], id="locked-nan"),
    pytest.param([{"currency": "BTC", "balance": "1", "locked": "inf"}], id="locked-inf"),
    pytest.param([{"currency": "KRW", "balance": "", "locked": "0"}], id="krw-balance-empty"),
    pytest.param({"currency": "BTC", "balance": "1", "locked": "0"}, id="payload-object"),
    pytest.param(None, id="payload-null"),
    pytest.param(["BTC"], id="row-not-object"),
]


@pytest.mark.parametrize("payload", _MALFORMED_ACCOUNTS)
async def test_malformed_initial_accounts_are_fail_closed(pg, payload) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    broker.add_open_order("manual-malformed", volume="0.05")
    broker.accounts_script = [payload]
    coordinator = _coordinator(pg, broker)
    before = datetime.now(UTC)

    started = await _start(coordinator)
    after = await coordinator.refresh_operation(started.id)
    state = await _state(pg, started.id)

    assert after.status == "IN_PROGRESS"
    assert after.status != "NO_ASSETS"
    assert after.verification_status == "ERROR"
    assert broker.mutations() == []
    assert state.operation.retry_count >= 1
    assert state.operation.next_run_at is not None
    assert state.operation.next_run_at >= before + timedelta(seconds=14)
    assert state.operation.completed_at is None


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param([{"currency": "BTC", "balance": "", "locked": "0"}], id="balance-empty"),
        pytest.param([{"currency": "BTC", "balance": "NaN", "locked": "0"}], id="balance-nan"),
        pytest.param([{"currency": "btc", "balance": "0.1", "locked": "0"}], id="lower"),
        pytest.param(
            [
                {"currency": "BTC", "balance": "0.1", "locked": "0"},
                {"currency": "BTC", "balance": "0.1", "locked": "0"},
            ],
            id="duplicate",
        ),
    ],
)
async def test_malformed_post_cancel_accounts_block_sell(pg, payload) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    broker.accounts_script = [PASS, payload]
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    after = await coordinator.refresh_operation(started.id)

    assert after.status == "IN_PROGRESS"
    assert after.verification_status == "ERROR"
    assert broker.posts() == []

    final = await _drive(coordinator, pg, started.id)
    assert final.status == "COMPLETED"
    assert broker.posts() == [("KRW-BTC", "0.1")]


# ===========================================================================
# §5: COMPLETED + VERIFIED의 다섯 조건과 최종 계좌 조회 실패
# ===========================================================================


async def test_happy_path_is_completed_verified_with_evidence(pg) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id)
    state = await _state(pg, started.id)

    assert final.status == "COMPLETED"
    assert final.verification_status == "VERIFIED"
    assert final.contract_version == 2
    assert final.cancel_scope == "ACCOUNT_ALL"
    assert final.initial_accounts_observed_at is not None
    assert final.post_cancel_accounts_observed_at is not None
    assert final.final_accounts_observed_at is not None
    btc = _item(final, "BTC")
    assert btc.result_code == "LIQUIDATED"
    assert btc.initial_balance == Decimal("0.1")
    assert btc.final_balance == Decimal("0")
    assert btc.final_locked == Decimal("0")
    _assert_closed_and_blocked(state)


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(UpbitAPIError(500, "일시 장애"), id="http-500"),
        pytest.param(UpbitAPIError(429, "too many"), id="http-429"),
        pytest.param(TimeoutError("응답 없음"), id="timeout"),
        pytest.param([{"currency": "BTC", "balance": "", "locked": "0"}], id="malformed"),
        pytest.param({"unexpected": "object"}, id="not-a-list"),
    ],
)
async def test_final_account_lookup_failure_never_terminates_as_success(pg, failure) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    broker.accounts_script = [PASS, PASS, failure]
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    after = await coordinator.refresh_operation(started.id)
    state = await _state(pg, started.id)

    assert broker.posts() == [("KRW-BTC", "0.1")]
    assert after.status == "IN_PROGRESS"
    assert after.phase == "VERIFYING"
    assert after.verification_status == "ERROR"
    assert after.final_accounts_observed_at is None
    assert state.operation.completed_at is None
    assert state.operation.next_run_at is not None

    # worker가 재조회해 증거가 갖춰지면 그때 성공 종결한다. 추가 매도는 없다.
    final = await _drive(coordinator, pg, started.id)
    assert final.status == "COMPLETED"
    assert final.verification_status == "VERIFIED"
    assert broker.posts() == [("KRW-BTC", "0.1")]


async def test_remaining_balance_after_partial_fill_is_not_success(pg) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    broker.sell_fill_ratio = Decimal("0.5")
    broker.sell_state = "cancel"
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id)
    state = await _state(pg, started.id)

    assert broker.posts() == [("KRW-BTC", "0.1")]
    assert final.status == "PARTIAL"
    assert _item(final, "BTC").result_code != "LIQUIDATED"
    _assert_closed_and_blocked(state)


async def test_rejected_liquidation_sell_is_order_failed_without_retry(pg) -> None:
    """§1·§5: 주문 실패는 PARTIAL/ORDER_FAILED로 노출하고 같은 대상에 재POST하지 않는다."""
    await _seed_position(pg, "KRW-BTC", "0.1")
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    broker.post_script = [
        UpbitAPIError(
            400,
            {"error": {"name": "insufficient_funds_ask", "message": "잔고 부족"}},
            error_name="insufficient_funds_ask",
            message="잔고 부족",
        )
    ]
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id)
    state = await _state(pg, started.id)

    assert broker.posts() == [("KRW-BTC", "0.1")]
    assert final.status == "PARTIAL"
    assert _item(final, "BTC").result_code == "ORDER_FAILED"
    assert final.summary.succeeded == 0
    _assert_closed_and_blocked(state)


async def test_unfinished_liquidation_order_never_reaches_success(pg) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    broker.sell_fill_ratio = Decimal("0")
    broker.sell_state = "wait"
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id, rounds=4)

    assert final.status == "IN_PROGRESS"
    assert final.phase == "WAITING_FILLS"
    assert final.completed_at is None
    assert broker.posts() == [("KRW-BTC", "0.1")]


async def test_open_order_left_at_final_check_prevents_success(pg) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    broker.default_cancel = "ignore"
    counter = {"n": 0}

    def add_late_order() -> None:
        counter["n"] += 1
        broker.add_open_order("late-bid", market="KRW-BTC", side="bid", volume="0.01")

    broker.after_post = add_late_order
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id, rounds=12)
    state = await _state(pg, started.id)

    assert broker.posts() == [("KRW-BTC", "0.1")]
    assert final.status in TERMINAL
    assert final.status != "COMPLETED"
    assert broker.deletes_for("late-bid") <= 3
    _assert_closed_and_blocked(state)


async def test_endlessly_reappearing_orders_stop_after_three_extra_rounds(pg) -> None:
    """§4.8: 새 주문은 최대 3회의 추가 취소 발견 라운드까지만 처리하고 성공으로 닫지 않는다."""
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    sequence = {"n": 0}

    def place_new_order() -> None:
        sequence["n"] += 1
        broker.add_open_order(
            f"late-{sequence['n']}", market="KRW-BTC", side="bid", volume="0.01"
        )

    original_cancel = broker.cancel_orders_by_ids

    async def cancel_and_replace(uuids: list[str]):
        result = await original_cancel(uuids)
        place_new_order()  # 사용자가 계속 새 주문을 넣는 상황
        return result

    broker.cancel_orders_by_ids = cancel_and_replace  # type: ignore[method-assign]
    broker.after_post = place_new_order
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id, rounds=15)
    state = await _state(pg, started.id)
    delete_batches = [call for call in broker.calls if call[0] == "cancel"]

    assert final.status in TERMINAL
    assert final.status != "COMPLETED"
    assert final.verification_status != "VERIFIED"
    assert broker.posts() == [("KRW-BTC", "0.1")]
    assert 1 <= len(delete_batches) <= 3
    _assert_closed_and_blocked(state)


async def test_transient_phase_errors_back_off_from_15_seconds(pg) -> None:
    """§4.9: phase 오류는 15초, 30초, 1분 ... backoff로 due 시각을 저장한다."""
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    broker.accounts_script = [UpbitAPIError(500, "장애")] * 4
    coordinator = _coordinator(pg, broker)
    started = await _start(coordinator)

    delays: list[float] = []
    for _ in range(4):
        before = datetime.now(UTC)
        await coordinator.refresh_operation(started.id)
        state = await _state(pg, started.id)
        delays.append((state.operation.next_run_at - before).total_seconds())

    assert broker.mutations() == []
    assert state.operation.status == "IN_PROGRESS"
    assert state.operation.retry_count == 4
    for observed, expected in zip(delays, (15, 30, 60, 120), strict=True):
        assert expected - 1 <= observed <= expected + 5, delays


async def test_position_mismatch_is_ledger_mismatch_without_auto_correction(pg) -> None:
    await _seed_position(pg, "KRW-BTC", "0.25")
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id)
    state = await _state(pg, started.id)

    assert final.status == "PARTIAL"
    assert _item(final, "BTC").result_code == "LEDGER_MISMATCH"
    # 원장을 거래소에 맞춰 0으로 보정하지 않는다.
    assert state.positions["KRW-BTC"] == pytest.approx(Decimal("0.15"))
    _assert_closed_and_blocked(state)


async def test_position_without_exchange_asset_blocks_no_assets(pg) -> None:
    await _seed_position(pg, "KRW-ETH", "0.5")
    broker = _ScriptedBroker(balances={})
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id)
    state = await _state(pg, started.id)

    assert broker.posts() == []
    assert final.status == "PARTIAL"
    assert _item(final, "ETH").result_code == "LEDGER_MISMATCH"
    _assert_closed_and_blocked(state)


async def test_external_fill_during_cancel_is_ledger_mismatch_without_fake_history(pg) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0", "0.1")})
    broker.add_open_order("manual-partial", volume="0.1")
    broker.partial_fill_on_cancel["manual-partial"] = Decimal("0.04")
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id)
    state = await _state(pg, started.id)

    assert broker.posts() == [("KRW-BTC", "0.06")]
    assert final.status == "PARTIAL"
    assert _item(final, "BTC").result_code == "LEDGER_MISMATCH"
    # 외부 체결 0.04를 가짜 OrderHistory·OrderIntent로 만들지 않는다.
    assert state.history_count == 1
    assert [intent.source_type for intent in state.intents] == ["EMERGENCY_LIQUIDATION"]
    _assert_closed_and_blocked(state)


async def test_managed_order_partial_fill_is_projected_once_before_sell(pg) -> None:
    """§4.4: 관리 주문의 취소 중 부분체결은 reconciliation으로 먼저 투영하고 원장 차이를 만들지 않는다."""
    await _seed_position(pg, "KRW-BTC", "0.1")
    identifier = "9" * 32
    now = datetime.now(UTC)
    async with pg.factory() as db, db.begin():
        db.add(
            OrderIntent(
                intent_key="9" * 64,
                identifier=identifier,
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
    broker = _ScriptedBroker(balances={"BTC": ("0", "0.1")})
    broker.add_open_order("managed-1", volume="0.1", identifier=identifier)
    broker.orders["managed-1"]["external"] = False
    broker.own_identifiers[identifier] = "managed-1"
    broker.partial_fill_on_cancel["managed-1"] = Decimal("0.04")
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id)
    state = await _state(pg, started.id)
    async with pg.factory() as db:
        histories = list(
            (await db.scalars(select(OrderHistory).order_by(OrderHistory.id))).all()
        )
        await db.commit()
    managed = next(intent for intent in state.intents if intent.source_ref == "managed-limit-sell")
    liquidation = next(
        intent for intent in state.intents if intent.source_type == "EMERGENCY_LIQUIDATION"
    )

    assert [row.ownership for row in final.cancellations] == ["MANAGED"]
    assert broker.posts() == [("KRW-BTC", "0.06")]
    assert final.status == "COMPLETED"
    assert final.verification_status == "VERIFIED"
    # 관리 주문 부분체결 0.04는 정확히 한 번, 청산 매도보다 먼저 원장에 투영된다.
    assert [history.order_intent_id for history in histories] == [managed.id, liquidation.id]
    assert managed.projection_status == "APPLIED"
    assert state.positions["KRW-BTC"] == pytest.approx(Decimal("0"))
    _assert_closed_and_blocked(state)


async def test_empty_account_is_no_assets_verified_and_gate_blocked(pg) -> None:
    broker = _ScriptedBroker(balances={})
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id)
    state = await _state(pg, started.id)

    assert final.status == "NO_ASSETS"
    assert final.verification_status == "VERIFIED"
    assert broker.mutations() == []
    _assert_closed_and_blocked(state)


# ===========================================================================
# §1 / §4.8: snapshot 이후 새 자산에 2차 매도 없음
# ===========================================================================


async def test_asset_deposited_after_snapshot_gets_no_second_sell(pg) -> None:
    broker = _ScriptedBroker(
        balances={"BTC": ("0.1", "0")},
        markets=("KRW-BTC", "KRW-ETH"),
        prices={"KRW-BTC": BTC_PRICE, "KRW-ETH": "5000000"},
    )

    def deposit_eth() -> None:
        broker.balances["ETH"] = [Decimal("2"), Decimal("0")]

    broker.after_post = deposit_eth
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id)
    state = await _state(pg, started.id)

    assert broker.posts() == [("KRW-BTC", "0.1")]
    assert final.status == "PARTIAL"
    assert _item(final, "ETH").result_code != "LIQUIDATED"
    assert _item(final, "BTC").result_code == "LIQUIDATED"
    _assert_closed_and_blocked(state)


async def test_asset_released_by_late_cancel_gets_no_second_sell(pg) -> None:
    broker = _ScriptedBroker(
        balances={"BTC": ("0.1", "0")},
        markets=("KRW-BTC", "KRW-ETH"),
        prices={"KRW-BTC": BTC_PRICE, "KRW-ETH": "5000000"},
    )

    def late_eth_order() -> None:
        broker.balances["ETH"] = [Decimal("0"), Decimal("2")]
        broker.add_open_order("late-eth-ask", market="KRW-ETH", side="ask", volume="2")

    broker.after_post = late_eth_order
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id)
    state = await _state(pg, started.id)

    assert broker.deletes_for("late-eth-ask") >= 1
    assert broker.posts() == [("KRW-BTC", "0.1")]
    assert final.status == "PARTIAL"
    assert _item(final, "ETH").result_code != "LIQUIDATED"
    _assert_closed_and_blocked(state)


# ===========================================================================
# §4: 인증·권한·허용 IP·418 → rollout 퓨즈 OFF + BLOCK_ALL + 실패 종결
# ===========================================================================


def _open_locked_ask(broker: _ScriptedBroker, uuid_: str) -> None:
    """BTC 0.1 중 0.05를 잠근 외부 매도 주문을 연다."""
    broker.balances["BTC"] = [Decimal("0.05"), Decimal("0.05")]
    broker.add_open_order(uuid_, volume="0.05")


def _script_initial_accounts_auth(broker: _ScriptedBroker) -> None:
    broker.accounts_script = [_auth_error(401, "invalid_access_key")]


def _script_open_orders_ip(broker: _ScriptedBroker) -> None:
    broker.open_orders_script = [_auth_error(401, "no_authorization_ip")]


def _script_delete_418(broker: _ScriptedBroker) -> None:
    _open_locked_ask(broker, "auth-open")
    broker.cancel_script = [_auth_error(418, "blocked")]


def _script_delete_ok_lookup_403(broker: _ScriptedBroker) -> None:
    _open_locked_ask(broker, "auth-open")
    broker.lookup_errors["auth-open"] = [_auth_error(403, "out_of_scope")]


def _script_delete_ok_lookup_418(broker: _ScriptedBroker) -> None:
    _open_locked_ask(broker, "auth-open")
    broker.lookup_errors["auth-open"] = [_auth_error(418, "blocked")]


def _script_delete_timeout_lookup_401(broker: _ScriptedBroker) -> None:
    # 취소 응답 유실 직후 조회에서 인증 오류가 한 번 나고, 이후 조회는 정상으로 돌아온다.
    _open_locked_ask(broker, "auth-open")
    broker.cancel_script = ["cancel_then_timeout"]
    broker.lookup_errors["auth-open"] = [_auth_error(401, "invalid_access_key")]


def _script_unknown_then_lookup_401(broker: _ScriptedBroker) -> None:
    _open_locked_ask(broker, "auth-open")
    broker.cancel_script = [TimeoutError("응답 없음")]
    broker.lookup_errors["auth-open"] = [
        UpbitAPIError(500, "일시 장애"),
        _auth_error(401, "expired_access_key"),
    ]


def _script_final_accounts_auth(broker: _ScriptedBroker) -> None:
    broker.accounts_script = [PASS, PASS, _auth_error(403, "out_of_scope")]


@pytest.mark.parametrize(
    ("script", "expected_posts"),
    [
        pytest.param(_script_initial_accounts_auth, 0, id="initial-accounts-401"),
        pytest.param(_script_open_orders_ip, 0, id="open-orders-ip-401"),
        pytest.param(_script_delete_418, 0, id="delete-418"),
        pytest.param(_script_delete_ok_lookup_403, 0, id="delete-ok-lookup-403"),
        pytest.param(_script_delete_ok_lookup_418, 0, id="delete-ok-lookup-418"),
        pytest.param(_script_delete_timeout_lookup_401, 0, id="delete-timeout-lookup-401"),
        pytest.param(_script_unknown_then_lookup_401, 0, id="unknown-lookup-401"),
        pytest.param(_script_final_accounts_auth, 1, id="final-accounts-403"),
    ],
)
async def test_auth_failure_trips_fuse_blocks_gate_and_fails_operation(
    pg,
    script,
    expected_posts: int,
) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    script(broker)
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    final = await _drive(coordinator, pg, started.id, rounds=4)
    state = await _state(pg, started.id)

    assert final.status == "FAILED"
    assert final.verification_status != "VERIFIED"
    assert len(broker.posts()) == expected_posts
    _assert_closed_and_blocked(state)
    assert state.rollout is False, "인증 장애 뒤 rollout 퓨즈가 OFF가 아닙니다."


# ===========================================================================
# §2: 멱등 — 재생·충돌·활성 operation·terminal 재요청
# ===========================================================================


async def test_same_key_replay_while_in_progress_has_no_external_side_effects(pg) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0", "0.1")})
    broker.add_open_order("replay-open", volume="0.1")
    broker.default_cancel = "ignore"
    coordinator = _coordinator(pg, broker)
    key = str(uuid4())

    started = await _start(coordinator, key)
    assert broker.calls == []
    await _drive_until(
        coordinator, pg, started.id, lambda: broker.deletes_for("replay-open") >= 1
    )
    calls_before = list(broker.calls)
    state_before = await _state(pg, started.id)

    replayed = await _start(_coordinator(pg, broker), key)
    state_after = await _state(pg, started.id)

    assert replayed.id == started.id
    assert broker.calls == calls_before
    assert state_after.operation_count == 1
    assert state_after.operation.phase == state_before.operation.phase
    assert [row.attempt_count for row in state_after.cancellations] == [
        row.attempt_count for row in state_before.cancellations
    ]


@pytest.mark.parametrize(
    ("contract_version", "cancel_scope", "fingerprint"),
    [
        pytest.param(2, "ACCOUNT_ALL", "e" * 64, id="different-fingerprint"),
        pytest.param(
            2,
            "ACCOUNT_ALL",
            build_liquidation_request_fingerprint("APPLICATION_ONLY"),
            id="other-scope-fingerprint",
        ),
        pytest.param(1, "LEGACY_NONE", None, id="legacy-v1-row"),
    ],
)
async def test_same_key_with_different_request_is_idempotency_conflict(
    pg,
    contract_version: int,
    cancel_scope: str,
    fingerprint: str | None,
) -> None:
    key = str(uuid4())
    now = datetime.now(UTC)
    async with pg.factory() as db, db.begin():
        values: dict[str, Any] = {
            "idempotency_key": key,
            "status": "COMPLETED",
            "contract_version": contract_version,
            "cancel_scope": cancel_scope,
            "phase": "TERMINAL",
            "verification_status": (
                "VERIFIED" if contract_version == 2 else "LEGACY_UNVERIFIED"
            ),
            "target_snapshot": [],
            "result_snapshot": [],
            "completed_at": now,
            "emergency_authorization_status": "CLOSED",
            "emergency_revoked_at": null(),
            "emergency_revocation_reason": null(),
            "emergency_closed_at": now,
        }
        if fingerprint is not None:
            values["request_fingerprint"] = fingerprint
        db.add(LiquidationOperation(**values))
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    before = await _state(pg)

    with pytest.raises(LiveOrderControlPolicyError) as raised:
        await _start(_coordinator(pg, broker), key)

    after = await _state(pg)
    assert raised.value.error_code == "LIQUIDATION_IDEMPOTENCY_CONFLICT"
    assert broker.calls == []
    assert after.operation_count == before.operation_count == 1
    assert after.control_event_count == before.control_event_count


async def test_second_key_while_active_is_conflict_with_existing_operation(
    pg,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0", "0.1")})
    broker.add_open_order("active-open", volume="0.1")
    broker.default_cancel = "ignore"
    coordinator = _coordinator(pg, broker)
    started = await _start(coordinator)
    await _drive_until(
        coordinator, pg, started.id, lambda: broker.deletes_for("active-open") >= 1
    )
    calls_before = list(broker.calls)

    with pytest.raises(LiveOrderControlPolicyError) as raised:
        await _start(_coordinator(pg, broker))
    assert raised.value.error_code == "ACTIVE_LIQUIDATION_EXISTS"

    # REST 경계: 409와 기존 operation 상세
    monkeypatch.setattr(
        status_route, "_liquidation_coordinator", lambda: _coordinator(pg, broker)
    )
    async with pg.factory() as db:
        with pytest.raises(HTTPException) as http_error:
            await status_route.liquidate_all_endpoint(
                payload=LiquidateAllRequest(
                    scope="ACCOUNT_ALL",
                    confirmation="CANCEL_OPEN_ORDERS_AND_LIQUIDATE_ALL",
                ),
                response=Response(),
                idempotency_key=str(uuid4()),
                db=db,
                _admin=None,
            )
    state = await _state(pg, started.id)

    assert http_error.value.status_code == 409
    assert http_error.value.detail["error_code"] == "ACTIVE_LIQUIDATION_EXISTS"
    assert http_error.value.detail["active_liquidation_operation"]["id"] == started.id
    assert broker.calls == calls_before
    assert state.operation_count == 1


async def test_terminal_replay_performs_no_external_mutation(pg) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    coordinator = _coordinator(pg, broker)
    key = str(uuid4())
    started = await _start(coordinator, key)
    completed = await _drive(coordinator, pg, started.id)
    assert completed.status == "COMPLETED"
    calls_before = list(broker.calls)
    before = await _state(pg, started.id)

    replayed = await _start(_coordinator(pg, broker), key)
    after = await _state(pg, started.id)

    assert replayed.id == started.id
    assert replayed.status == "COMPLETED"
    assert replayed.verification_status == "VERIFIED"
    assert broker.calls == calls_before
    assert after.operation.version == before.operation.version
    assert after.event_count == before.event_count
    assert after.control_event_count == before.control_event_count
    assert after.control.mode == LIVE_ORDER_MODE_BLOCK_ALL


async def test_post_commits_block_all_and_stops_runtime_before_any_broker_call(pg) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    coordinator = _coordinator(pg, broker)

    started = await _start(coordinator)
    state = await _state(pg, started.id)

    assert started.status == "IN_PROGRESS"
    assert started.verification_status == "PENDING"
    assert broker.calls == []
    assert state.control.mode == LIVE_ORDER_MODE_BLOCK_ALL
    assert state.control.active_liquidation_operation_id is None
    assert state.bot.is_active is False


# ===========================================================================
# §2: GET은 DB만 읽는다
# ===========================================================================


async def test_get_does_not_run_worker_or_touch_broker(
    pg,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0", "0.1")})
    broker.add_open_order("get-open", volume="0.1")
    broker.default_cancel = "ignore"
    coordinator = _coordinator(pg, broker)
    started = await _start(coordinator)
    await _drive_until(
        coordinator, pg, started.id, lambda: broker.deletes_for("get-open") >= 1
    )
    await _make_cancellations_due(pg, started.id)
    calls_before = list(broker.calls)
    before = await _state(pg, started.id)

    reader = _coordinator(pg, broker)
    direct = await reader.get_operation(started.id)
    monkeypatch.setattr(status_route, "_liquidation_coordinator", lambda: reader)
    async with pg.factory() as db:
        via_route = await status_route.get_liquidation_operation(
            started.id, db=db, _admin=None
        )
    after = await _state(pg, started.id)

    assert direct.phase == via_route.phase == before.operation.phase
    assert broker.calls == calls_before
    assert after.operation.version == before.operation.version
    assert after.event_count == before.event_count
    assert [(row.status, row.attempt_count, row.version) for row in after.cancellations] == [
        (row.status, row.attempt_count, row.version) for row in before.cancellations
    ]


# ===========================================================================
# §4: lease·version — stale worker는 결과를 쓰지 못한다
# ===========================================================================


async def test_worker_does_not_advance_operation_leased_by_another_worker(pg) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0.1", "0")})
    coordinator = _coordinator(pg, broker)
    started = await _start(coordinator)
    async with pg.factory() as db, db.begin():
        await db.execute(
            update(LiquidationOperation)
            .where(LiquidationOperation.id == started.id)
            .values(lease_until=datetime.now(UTC) + timedelta(seconds=60))
        )
    before = await _state(pg, started.id)

    response = await _coordinator(pg, broker).refresh_operation(started.id)
    after = await _state(pg, started.id)

    assert broker.calls == []
    assert response.phase == before.operation.phase
    assert after.operation.version == before.operation.version


async def test_stale_worker_cannot_write_cancel_result_after_lease_takeover(pg) -> None:
    broker = _ScriptedBroker(balances={"BTC": ("0", "0.1")})
    broker.add_open_order("lease-open", volume="0.1")
    broker.cancel_entered = asyncio.Event()
    broker.cancel_release = asyncio.Event()
    release = broker.cancel_release
    worker_a = _coordinator(pg, broker)
    started = await _start(worker_a)

    task_a: asyncio.Task | None = None
    try:
        # A가 DELETE 안에서 멈출 때까지 회차를 돌린다(DB·앱 시계 차이로 첫 회차는 빗나갈 수 있다).
        for _ in range(5):
            await _make_cancellations_due(pg, started.id)
            task_a = asyncio.create_task(worker_a.refresh_operation(started.id))
            entered = asyncio.create_task(broker.cancel_entered.wait())
            done, _ = await asyncio.wait(
                {task_a, entered},
                timeout=TASK_TIMEOUT_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if entered in done:
                break
            entered.cancel()
            await task_a
        assert broker.deletes_for("lease-open") == 1

        # A가 DELETE 응답을 기다리는 사이 operation lease가 만료되고 B가 넘겨받아 한 회차를 돈다.
        async with pg.factory() as db, db.begin():
            await db.execute(
                update(LiquidationOperation)
                .where(LiquidationOperation.id == started.id)
                .values(lease_until=datetime.now(UTC) - timedelta(seconds=1))
            )
        broker.cancel_entered = None
        broker.cancel_release = None
        await _coordinator(pg, broker).refresh_operation(started.id)
        after_b = await _state(pg, started.id)

        release.set()
        await asyncio.wait_for(task_a, timeout=TASK_TIMEOUT_SECONDS)
    finally:
        release.set()
        if task_a is not None and not task_a.done():
            task_a.cancel()
            with suppress(asyncio.CancelledError):
                await task_a

    after_a = await _state(pg, started.id)

    # B는 A가 claim한 주문에 DELETE를 다시 보내지 않는다.
    assert broker.deletes_for("lease-open") == 1
    # lease를 잃은 A는 취소 결과·phase를 쓰지 못한다.
    assert [(row.status, row.version) for row in after_a.cancellations] == [
        (row.status, row.version) for row in after_b.cancellations
    ]
    assert after_a.cancellations[0].status == "CANCELING"
    assert after_a.operation.phase == after_b.operation.phase
    assert broker.posts() == []

    # 취소 claim lease가 만료되면 새 worker는 조회로만 복구한다.
    async with pg.factory() as db, db.begin():
        await db.execute(
            update(LiquidationOrderCancellation)
            .where(LiquidationOrderCancellation.liquidation_operation_id == started.id)
            .values(lease_until=datetime.now(UTC) - timedelta(seconds=1))
        )
    final = await _drive(_coordinator(pg, broker), pg, started.id)
    async with pg.factory() as db:
        terminated = await db.scalar(
            select(func.count(LiquidationOperationEvent.id)).where(
                LiquidationOperationEvent.liquidation_operation_id == started.id,
                LiquidationOperationEvent.event_type == "OPERATION_TERMINATED",
            )
        )

    assert final.status == "COMPLETED"
    assert broker.deletes_for("lease-open") == 1
    assert broker.posts() == [("KRW-BTC", "0.1")]
    assert terminated == 1
