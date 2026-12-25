"""live 하드 TP/SL의 "봇이 산 수량만" 계약 테스트 (PostgreSQL).

계약: 작업 지시(2026-12-25) 1~8, docs/ARCHITECTURE.md·docs/OPERATIONS.md의 live 하드 TP/SL 문단,
docs/plans/p1-009-risk-buy-fail-closed.md.

실제 DB에 거래 모드 원장, 하드 TP/SL 임계값, Asset/Position 행을 두고 진입점만 호출한다.
봇 보유 기록은 OrderIntentRepository.project_terminal_fill로 매수→부분 매도→재매수를 반영해 만든다.
거래소는 BrokerFactory 대역, 중앙 주문 서비스는 요청 기록 대역이다.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.order_intent_repository import OrderIntentRepository
from app.models.domain import (
    Asset,
    OrderHistory,
    OrderIntent,
    Position,
    SystemConfig,
    TradingModeControl,
)
from app.services.brokers.factory import BrokerFactory
from app.services.trading import ai_executor
from app.services.trading.live_order_execution import LiveOrderRequest, LiveOrderResult

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

RiskCheckStatus = ai_executor.RiskCheckStatus


# ---------------------------------------------------------------------------
# 픽스처와 대역
# ---------------------------------------------------------------------------


class _FakeBroker:
    def __init__(self, accounts: list[dict[str, str]], prices: dict[str, str]) -> None:
        self.accounts = accounts
        self.prices = prices
        self.markets: set[str] | None = None

    async def get_accounts(self) -> list[dict[str, str]]:
        return [dict(a) for a in self.accounts]

    async def get_markets(self) -> list[dict[str, str]]:
        markets = self.markets
        if markets is None:
            markets = {f"KRW-{a['currency']}" for a in self.accounts if a["currency"] != "KRW"}
            markets |= set(self.prices)
        return [{"market": m} for m in sorted(markets)]

    async def get_ticker(self, markets: list[str]) -> list[dict[str, str]]:
        return [
            {"market": m, "trade_price": self.prices[m]} for m in markets if m in self.prices
        ]

    async def create_order(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("하드 TP/SL은 중앙 주문 서비스를 거쳐야 합니다.")


class _FakeLiveOrderService:
    def __init__(self) -> None:
        self.requests: list[LiveOrderRequest] = []

    async def execute(self, request: LiveOrderRequest) -> LiveOrderResult:
        self.requests.append(request)
        return LiveOrderResult(
            intent_id=len(self.requests),
            identifier="a" * 32,
            submission_status="ACCEPTED",
            exchange_uuid=f"uuid-{len(self.requests)}",
            exchange_state="wait",
            projection_status="PENDING",
            order_history_id=None,
            error_code=None,
            error_message=None,
        )


def _account(currency: str, balance: str, avg: str, locked: str = "0") -> dict[str, str]:
    return {"currency": currency, "balance": balance, "locked": locked, "avg_buy_price": avg}


@pytest_asyncio.fixture
async def factory(test_database_url: str):
    database_name = test_database_url.rsplit("/", maxsplit=1)[-1].split("?", 1)[0]
    if not database_name.endswith("_test"):
        pytest.fail("운영 DB 오접속 방지를 위해 테스트 DB 이름은 _test로 끝나야 합니다.")
    engine = create_async_engine(test_database_url, pool_pre_ping=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "TRUNCATE TABLE order_history, order_intents, live_order_control_events, "
                "live_order_controls, liquidation_operations, positions, assets, "
                "trading_mode_control_events, trading_mode_controls, bot_configs, "
                "system_configs RESTART IDENTITY CASCADE"
            )
        )
    try:
        yield session_factory
    finally:
        await engine.dispose()


async def _setup(
    factory: async_sessionmaker,
    *,
    mode: str = "live",
    tp: str = "10",
    sl: str = "-10",
    paper_cash: str | None = None,
) -> None:
    now = datetime.now(UTC)
    async with factory() as db:
        db.add_all(
            [
                SystemConfig(config_key="trading_mode", config_value=mode, description="qa"),
                SystemConfig(config_key="hard_take_profit_pct", config_value=tp, description="qa"),
                SystemConfig(config_key="hard_stop_loss_pct", config_value=sl, description="qa"),
                TradingModeControl(
                    id=1,
                    mode=mode,
                    version=1,
                    reason_code="QA",
                    reason_text="하드 TP/SL 봇 보유 계약 테스트",
                    changed_source="SYSTEM",
                    changed_actor_ref="pytest",
                    changed_at=now,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        if paper_cash is not None:
            db.add(
                SystemConfig(
                    config_key=ai_executor.PAPER_TRADING_KRW_BALANCE_KEY,
                    config_value=paper_cash,
                    description="qa",
                )
            )
        await db.commit()


async def _project_fill(
    factory: async_sessionmaker,
    *,
    market: str,
    side: str,
    volume: str,
    price: str,
) -> None:
    """체결 완료된 실주문 의도를 만들고 운영 projection 경로로 Position에 반영한다."""
    now = datetime.now(UTC)
    is_bid = side == "bid"
    key = uuid4().hex
    intent = OrderIntent(
        intent_key=(key * 2)[:64],
        identifier=key,
        request_fingerprint="f" * 64,
        source_type="TEST",
        source_ref=key,
        execution_policy="GENERAL",
        broker="UPBIT",
        account_scope="primary",
        market=market,
        side=side,
        ord_type="price" if is_bid else "market",
        requested_price=Decimal(volume) * Decimal(price) if is_bid else None,
        requested_volume=None if is_bid else Decimal(volume),
    )
    intent.submission_status = "ACCEPTED"
    intent.exchange_uuid = f"ex-{key}"
    intent.exchange_state = "done"
    intent.executed_volume = Decimal(volume)
    intent.executed_funds = Decimal(volume) * Decimal(price)
    intent.average_fill_price = Decimal(price)
    intent.remaining_volume = Decimal("0")
    intent.paid_fee = Decimal("0")
    intent.projection_status = "PENDING"
    intent.post_attempt_count = 1
    intent.submitted_at = now
    intent.accepted_at = now
    intent.resolved_at = now
    async with factory() as db:
        db.add(intent)
        await db.commit()
        intent_id = intent.id
    async with factory() as db:
        record = await OrderIntentRepository().project_terminal_fill(db, intent_id, now=now)
        await db.commit()
    assert record.projection_status == "APPLIED"


async def _insert_position(
    factory: async_sessionmaker,
    *,
    market: str,
    quantity: float,
    avg: float,
    status: str = "open",
    is_paper: bool = False,
) -> None:
    async with factory() as db:
        asset = await db.scalar(select(Asset).where(Asset.symbol == market))
        if asset is None:
            asset = Asset(symbol=market, asset_type="crypto", base_currency="KRW", is_active=True)
            db.add(asset)
            await db.flush()
        db.add(
            Position(
                asset_id=asset.id,
                avg_entry_price=avg,
                quantity=quantity,
                status=status,
                is_paper=is_paper,
            )
        )
        await db.commit()


class _Env:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, broker: _FakeBroker) -> None:
        self.service = _FakeLiveOrderService()
        self.builds = 0

        def build() -> _FakeLiveOrderService:
            self.builds += 1
            return self.service

        monkeypatch.setattr(BrokerFactory, "get_broker", classmethod(lambda _c, _b: broker))
        monkeypatch.setattr(ai_executor, "_build_live_order_execution_service", build)

    @property
    def orders(self) -> list[tuple[str, Decimal | None, str | None]]:
        return [(r.market, r.volume, r.reason) for r in self.service.requests]


async def _execute(factory: async_sessionmaker) -> ai_executor.RiskCheckResult:
    async with factory() as db:
        return await ai_executor.execute_hard_tp_sl_check(db)


async def _evaluate(factory: async_sessionmaker) -> ai_executor.RiskCheckResult:
    async with factory() as db:
        return await ai_executor.evaluate_new_buy_risk_health(db)


def _same_judgement(a: ai_executor.RiskCheckResult, b: ai_executor.RiskCheckResult) -> None:
    assert a.status is b.status
    assert a.affected_symbols == b.affected_symbols
    assert set(a.reasons) == set(b.reasons)


# ---------------------------------------------------------------------------
# 계약 1·3: project_terminal_fill로 만든 봇 보유분(매수→부분 매도→재매수)
# ---------------------------------------------------------------------------


async def test_buy_partial_sell_rebuy_sells_only_remaining_bot_quantity_at_bot_cost(
    factory, monkeypatch
) -> None:
    await _setup(factory)
    await _project_fill(factory, market="KRW-BTC", side="bid", volume="1", price="10000")
    await _project_fill(factory, market="KRW-BTC", side="ask", volume="0.4", price="10500")
    await _project_fill(factory, market="KRW-BTC", side="bid", volume="0.5", price="13000")
    # 봇 보유 1.1개, 평균 (0.6*10000 + 6500)/1.1 = 11363.64원.
    # 계좌는 직접 산 분량까지 5개, 계좌 평균가 13000원(계좌 기준 손익 -0.1%).
    # 현재가 13000원이면 봇 기준 손익 약 +14.3% → TP.
    broker = _FakeBroker([_account("BTC", "5", "13000")], {"KRW-BTC": "13000"})
    env = _Env(monkeypatch, broker)

    evaluated = await _evaluate(factory)
    executed = await _execute(factory)

    assert env.orders == [("KRW-BTC", Decimal("1.1"), ai_executor.ORDER_REASON_TP_SELL)]
    request = env.service.requests[0]
    assert (request.source_type, request.execution_policy, request.side, request.ord_type) == (
        "HARD_RISK_EXIT",
        "GENERAL",
        "ask",
        "market",
    )
    assert request.price is None
    assert executed.status is RiskCheckStatus.UNHEALTHY
    assert executed.liquidated_symbols == frozenset({"KRW-BTC"})
    assert not evaluated.allows_new_buy
    _same_judgement(evaluated, executed)


async def test_account_smaller_than_bot_record_sells_only_available_balance(
    factory, monkeypatch
) -> None:
    await _setup(factory)
    await _project_fill(factory, market="KRW-BTC", side="bid", volume="1", price="100000")
    await _project_fill(factory, market="KRW-BTC", side="bid", volume="0.1", price="100000")
    # 사용자가 앱에서 일부를 팔았고 0.2개는 미체결 주문에 묶여 있다. 매도 예상액 24,000원.
    broker = _FakeBroker(
        [_account("BTC", "0.3", "100000", locked="0.2")], {"KRW-BTC": "80000"}
    )
    env = _Env(monkeypatch, broker)

    executed = await _execute(factory)

    assert env.orders == [("KRW-BTC", Decimal("0.3"), ai_executor.ORDER_REASON_SL_SELL)]
    assert executed.status is RiskCheckStatus.UNHEALTHY


# ---------------------------------------------------------------------------
# 계약 4: 전부 판 코인·paper 전용 코인·봇이 산 적 없는 코인은 live에서 무시
# ---------------------------------------------------------------------------


async def test_fully_sold_bot_coin_is_ignored_even_with_abnormal_account_values(
    factory, monkeypatch
) -> None:
    await _setup(factory)
    await _project_fill(factory, market="KRW-BTC", side="bid", volume="1", price="10000")
    await _project_fill(factory, market="KRW-BTC", side="ask", volume="1", price="10000")
    async with factory() as db:
        position = await db.scalar(select(Position).where(Position.is_paper.is_(False)))
        assert position is not None and position.status == "closed"
    # 이후 직접 산 BTC: 계좌 평균가 0, 현재가로는 TP·SL 어느 쪽이든 발동할 값
    broker = _FakeBroker([_account("BTC", "3", "0")], {"KRW-BTC": "50000"})
    env = _Env(monkeypatch, broker)

    executed = await _execute(factory)
    evaluated = await _evaluate(factory)

    assert env.orders == []
    assert executed.status is RiskCheckStatus.HEALTHY
    assert executed.reasons == ()
    assert evaluated.allows_new_buy
    _same_judgement(evaluated, executed)


async def test_paper_only_position_is_ignored_in_live(factory, monkeypatch) -> None:
    await _setup(factory)
    await _insert_position(factory, market="KRW-ETH", quantity=2.0, avg=1_000.0, is_paper=True)
    await _insert_position(factory, market="KRW-XRP", quantity=2.0, avg=0.0, is_paper=True)
    broker = _FakeBroker(
        [_account("ETH", "2", "1000"), _account("XRP", "2", "0")],
        {"KRW-ETH": "5000", "KRW-XRP": "NaN"},
    )
    env = _Env(monkeypatch, broker)

    executed = await _execute(factory)
    evaluated = await _evaluate(factory)

    assert env.orders == []
    assert executed.status is RiskCheckStatus.HEALTHY
    assert evaluated.allows_new_buy
    _same_judgement(evaluated, executed)


async def test_airdrop_and_manual_coins_do_not_block_new_buy(factory, monkeypatch) -> None:
    """원래 결함: 평균 매입가 0인 에어드랍 코인 때문에 UNKNOWN이 되어 모든 신규 BUY가 막혔다."""
    await _setup(factory)
    await _project_fill(factory, market="KRW-BTC", side="bid", volume="1", price="10000")
    broker = _FakeBroker(
        [
            _account("KRW", "100000", "0"),
            _account("BTC", "1", "10000"),
            _account("AIRDROP", "1000", "0"),
            _account("GONE", "5", "100"),
        ],
        {"KRW-BTC": "10200", "KRW-AIRDROP": "3"},
    )
    broker.markets = {"KRW-BTC", "KRW-AIRDROP"}
    env = _Env(monkeypatch, broker)

    evaluated = await _evaluate(factory)
    executed = await _execute(factory)

    assert evaluated.status is RiskCheckStatus.HEALTHY
    assert evaluated.allows_new_buy
    assert evaluated.reasons == ()
    assert env.orders == []
    _same_judgement(evaluated, executed)


# ---------------------------------------------------------------------------
# 계약 5: 비정상 봇 보유 행은 UNKNOWN, 다른 정상 봇 코인 매도는 진행
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("quantity", "avg"),
    [
        pytest.param(math.nan, 3_000.0, id="qty-nan"),
        pytest.param(1.0, math.nan, id="avg-nan"),
        pytest.param(1.0, 0.0, id="avg-zero"),
        pytest.param(1.0, -3_000.0, id="avg-negative"),
    ],
)
async def test_abnormal_bot_position_row_is_unknown_without_blocking_other_exit(
    factory, monkeypatch, quantity: float, avg: float
) -> None:
    await _setup(factory)
    await _project_fill(factory, market="KRW-BTC", side="bid", volume="1", price="10000")
    await _insert_position(factory, market="KRW-ETH", quantity=quantity, avg=avg)
    broker = _FakeBroker(
        [_account("BTC", "4", "10000"), _account("ETH", "3", "3000")],
        {"KRW-BTC": "12000", "KRW-ETH": "3000"},
    )
    env = _Env(monkeypatch, broker)

    evaluated = await _evaluate(factory)
    executed = await _execute(factory)

    assert env.orders == [("KRW-BTC", Decimal("1"), ai_executor.ORDER_REASON_TP_SELL)]
    assert executed.status is RiskCheckStatus.UNKNOWN
    assert any(reason.endswith(":ETH") for reason in executed.reasons), executed.reasons
    assert not evaluated.allows_new_buy
    _same_judgement(evaluated, executed)


async def test_negative_bot_quantity_is_unknown_not_silently_ignored(
    factory, monkeypatch
) -> None:
    """계약 5는 봇 보유 수량 음수를 비정상(UNKNOWN)으로 명시한다.

    open 상태의 live Position이 음수 수량이면 원장이 깨진 것이다. 이를 "봇이 산 적 없음"으로
    취급하면 신규 BUY가 HEALTHY로 열리고 SL 보호도 사라진다.
    """
    await _setup(factory)
    await _insert_position(factory, market="KRW-ETH", quantity=-0.5, avg=3_000.0)
    broker = _FakeBroker([_account("ETH", "3", "3000")], {"KRW-ETH": "2000"})
    env = _Env(monkeypatch, broker)

    evaluated = await _evaluate(factory)
    executed = await _execute(factory)

    assert env.orders == []
    assert evaluated.status is RiskCheckStatus.UNKNOWN
    _same_judgement(evaluated, executed)


# ---------------------------------------------------------------------------
# 계약 7: paper 모드는 그대로(paper 포지션 전량 모의 매도, live 기록 무관)
# ---------------------------------------------------------------------------


async def test_paper_mode_sells_full_paper_position_and_ignores_live_records(
    factory, monkeypatch
) -> None:
    await _setup(factory, mode="paper", paper_cash="100000")
    await _insert_position(factory, market="KRW-BTC", quantity=2.0, avg=10_000.0, is_paper=True)
    # live 기록은 paper 판정에 쓰이면 안 된다: 수량이 더 작고, 다른 코인은 비정상 값이다.
    await _insert_position(factory, market="KRW-BTC", quantity=0.5, avg=50_000.0)
    await _insert_position(factory, market="KRW-ETH", quantity=1.0, avg=0.0)
    broker = _FakeBroker([], {"KRW-BTC": "12000", "KRW-ETH": "3000"})
    env = _Env(monkeypatch, broker)

    evaluated = await _evaluate(factory)
    executed = await _execute(factory)

    assert evaluated.status is RiskCheckStatus.UNHEALTHY
    assert evaluated.affected_symbols == frozenset({"KRW-BTC"})
    _same_judgement(evaluated, executed)
    assert executed.liquidated_symbols == frozenset({"KRW-BTC"})
    assert env.builds == 0
    assert env.service.requests == []

    async with factory() as db:
        paper = await db.scalar(
            select(Position)
            .join(Asset, Asset.id == Position.asset_id)
            .where(Asset.symbol == "KRW-BTC", Position.is_paper.is_(True))
        )
        live = await db.scalar(
            select(Position)
            .join(Asset, Asset.id == Position.asset_id)
            .where(Asset.symbol == "KRW-BTC", Position.is_paper.is_(False))
        )
        history = list((await db.scalars(select(OrderHistory))).all())
        cash = await db.scalar(
            select(SystemConfig.config_value).where(
                SystemConfig.config_key == ai_executor.PAPER_TRADING_KRW_BALANCE_KEY
            )
        )
    assert paper is not None and paper.status == "closed" and paper.quantity == 0
    assert live is not None and live.status == "open" and live.quantity == pytest.approx(0.5)
    assert [(h.side, h.is_paper, h.qty) for h in history] == [("sell", True, pytest.approx(2.0))]
    assert float(cash) == pytest.approx(100_000 + 2 * 12_000 * 0.9995)
