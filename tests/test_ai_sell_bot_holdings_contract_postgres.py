"""live AI SELL의 "봇이 산 수량만" 계약 테스트 (PostgreSQL).

계약: 작업 지시(2026-12-25) 1~8.
실제 DB에 거래 모드 원장, 봇 가동 상태, 분석 로그, Asset/Position 행을 두고 execute_ai_trade만 호출한다.
봇 보유 기록은 OrderIntentRepository.project_terminal_fill로 매수→부분 매도→재매수를 반영해 만든다.
거래소는 BrokerFactory 대역, 중앙 주문 서비스는 요청 기록 대역, Slack은 기록 대역이다.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.order_intent_repository import OrderIntentRepository
from app.models.domain import (
    AIAnalysisLog,
    Asset,
    BotConfig,
    OrderHistory,
    OrderIntent,
    Position,
    SystemConfig,
    TradingModeControl,
)
from app.models.schemas import BotConfig as BotConfigSchema
from app.services.brokers.factory import BrokerFactory
from app.services.portfolio import aggregator
from app.services.trading import ai_executor
from app.services.trading.live_order_execution import LiveOrderRequest, LiveOrderResult

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

RiskCheckStatus = ai_executor.RiskCheckStatus
RiskCheckResult = ai_executor.RiskCheckResult


# ---------------------------------------------------------------------------
# 픽스처와 대역
# ---------------------------------------------------------------------------


class _FakeBroker:
    def __init__(
        self,
        accounts: list[dict[str, str]],
        prices: dict[str, str],
        *,
        accounts_error: BaseException | None = None,
    ) -> None:
        self.accounts = accounts
        self.prices = prices
        self.accounts_error = accounts_error

    async def get_accounts(self) -> list[dict[str, str]]:
        if self.accounts_error is not None:
            raise self.accounts_error
        return [dict(a) for a in self.accounts]

    async def get_markets(self) -> list[dict[str, str]]:
        markets = {f"KRW-{a['currency']}" for a in self.accounts if a["currency"] != "KRW"}
        markets |= set(self.prices)
        return [{"market": m} for m in sorted(markets)]

    async def get_ticker(self, markets: list[str]) -> list[dict[str, str]]:
        return [
            {"market": m, "trade_price": self.prices[m]} for m in markets if m in self.prices
        ]

    async def create_order(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("AI SELL은 중앙 주문 서비스를 거쳐야 합니다.")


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


class _FakeSlack:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def send_message(self, text: str, *_args: Any, **_kwargs: Any) -> None:
        self.messages.append(text)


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
                "ai_analysis_logs, trading_mode_control_events, trading_mode_controls, "
                "bot_configs, system_configs RESTART IDENTITY CASCADE"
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
    paper_cash: str | None = None,
) -> None:
    now = datetime.now(UTC)
    async with factory() as db:
        db.add_all(
            [
                SystemConfig(config_key="trading_mode", config_value=mode, description="qa"),
                TradingModeControl(
                    id=1,
                    mode=mode,
                    version=1,
                    reason_code="QA",
                    reason_text="AI SELL 봇 보유 계약 테스트",
                    changed_source="SYSTEM",
                    changed_actor_ref="pytest",
                    changed_at=now,
                    created_at=now,
                    updated_at=now,
                ),
                BotConfig(id=1, config_json=BotConfigSchema().model_dump(), is_active=True),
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


async def _switch_mode(factory: async_sessionmaker, mode: str) -> None:
    async with factory() as db:
        await db.execute(
            update(TradingModeControl)
            .where(TradingModeControl.id == 1)
            .values(mode=mode, version=TradingModeControl.version + 1)
        )
        await db.execute(
            update(SystemConfig)
            .where(SystemConfig.config_key == "trading_mode")
            .values(config_value=mode)
        )
        await db.commit()


async def _analysis(
    factory: async_sessionmaker,
    *,
    symbol: str = "KRW-BTC",
    decision: str = "SELL",
    weight: int = 50,
    confidence: int = 90,
) -> int:
    async with factory() as db:
        log = AIAnalysisLog(
            symbol=symbol,
            decision=decision,
            confidence=confidence,
            recommended_weight=weight,
            reasoning="qa",
            stage="TRADE_ANALYSIS",
            provider="qa",
            model="qa-model",
            prompt_version="qa-v1",
            created_at=datetime.now(UTC),
        )
        db.add(log)
        await db.commit()
        return log.id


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


async def _live_position(factory: async_sessionmaker, market: str) -> Position | None:
    async with factory() as db:
        return await db.scalar(
            select(Position)
            .join(Asset, Asset.id == Position.asset_id)
            .where(Asset.symbol == market, Position.is_paper.is_(False))
        )


class _Env:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, broker: _FakeBroker) -> None:
        self.service = _FakeLiveOrderService()
        self.builds = 0
        self.slack = _FakeSlack()

        def build() -> _FakeLiveOrderService:
            self.builds += 1
            return self.service

        monkeypatch.setattr(BrokerFactory, "get_broker", classmethod(lambda _c, _b: broker))
        monkeypatch.setattr(ai_executor, "_build_live_order_execution_service", build)
        monkeypatch.setattr(ai_executor, "slack_bot", self.slack)

    @property
    def orders(self) -> list[tuple[str, str, Decimal | None]]:
        return [(r.market, r.side, r.volume) for r in self.service.requests]


async def _execute(
    factory: async_sessionmaker,
    analysis_id: int,
    *,
    symbol: str = "KRW-BTC",
    risk_check: RiskCheckResult | None = None,
) -> LiveOrderResult | None:
    async with factory() as db:
        return await ai_executor.execute_ai_trade(
            db, symbol, analysis_id=analysis_id, risk_check=risk_check
        )


# ---------------------------------------------------------------------------
# 계약 1·6·7: 매수→부분 매도→재매수로 만든 봇 보유분 × 비중, 주문 형식, BUY veto 미적용
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "risk_check",
    [
        pytest.param(None, id="risk-none"),
        pytest.param(RiskCheckResult(status=RiskCheckStatus.UNKNOWN), id="risk-unknown"),
    ],
)
async def test_sell_uses_projected_bot_quantity_times_weight(
    factory, monkeypatch, risk_check: RiskCheckResult | None
) -> None:
    await _setup(factory)
    await _project_fill(factory, market="KRW-BTC", side="bid", volume="1", price="10000")
    await _project_fill(factory, market="KRW-BTC", side="ask", volume="0.4", price="10500")
    await _project_fill(factory, market="KRW-BTC", side="bid", volume="0.5", price="13000")
    # 봇 보유 1.1개. 계좌는 직접 산 분량까지 5개.
    broker = _FakeBroker([_account("KRW", "50000", "0"), _account("BTC", "5", "13000")],
                         {"KRW-BTC": "13000"})
    env = _Env(monkeypatch, broker)
    analysis_id = await _analysis(factory, weight=50)

    result = await _execute(factory, analysis_id, symbol="krw-btc", risk_check=risk_check)

    assert env.orders == [("KRW-BTC", "ask", Decimal("0.55"))]
    request = env.service.requests[0]
    assert (
        request.source_type,
        request.execution_policy,
        request.ord_type,
        request.price,
        request.source_ref,
        request.ai_analysis_log_id,
    ) == (
        "AI_ANALYSIS",
        "GENERAL",
        "market",
        None,
        f"analysis:{analysis_id}:KRW-BTC:ask",
        analysis_id,
    )
    assert result is not None and result.submission_status == "ACCEPTED"
    # 주문 접수만 했으므로 봇 보유 기록은 그대로다(체결 반영은 projection 경로 몫).
    position = await _live_position(factory, "KRW-BTC")
    assert position is not None and position.quantity == pytest.approx(1.1)


async def test_full_weight_sells_bot_quantity_not_account(factory, monkeypatch) -> None:
    await _setup(factory)
    await _project_fill(factory, market="KRW-BTC", side="bid", volume="1", price="10000")
    await _project_fill(factory, market="KRW-BTC", side="ask", volume="0.4", price="10500")
    await _project_fill(factory, market="KRW-BTC", side="bid", volume="0.5", price="13000")
    broker = _FakeBroker([_account("BTC", "5", "13000")], {"KRW-BTC": "13000"})
    env = _Env(monkeypatch, broker)

    await _execute(factory, await _analysis(factory, weight=100))

    assert env.orders == [("KRW-BTC", "ask", Decimal("1.1"))]


async def test_sellable_balance_smaller_than_bot_record_caps_quantity(
    factory, monkeypatch
) -> None:
    await _setup(factory)
    await _project_fill(factory, market="KRW-BTC", side="bid", volume="1.1", price="100000")
    # 사용자가 앱에서 일부를 팔았고 0.7개는 미체결 주문에 묶였다. min(1.1, 0.3) × 50% = 0.15.
    broker = _FakeBroker(
        [_account("BTC", "0.3", "100000", locked="0.7")], {"KRW-BTC": "100000"}
    )
    env = _Env(monkeypatch, broker)

    await _execute(factory, await _analysis(factory, weight=50))

    assert env.orders == [("KRW-BTC", "ask", Decimal("0.15"))]


# ---------------------------------------------------------------------------
# 계약 2: 봇이 산 적 없는 코인·전부 판 코인·paper 전용 코인은 live 주문 0건
# ---------------------------------------------------------------------------


async def test_never_bought_coin_sends_no_order(factory, monkeypatch) -> None:
    await _setup(factory)
    # 다른 코인은 봇이 샀다.
    await _project_fill(factory, market="KRW-ETH", side="bid", volume="2", price="3000")
    broker = _FakeBroker(
        [_account("BTC", "3", "10000"), _account("ETH", "2", "3000")],
        {"KRW-BTC": "10000", "KRW-ETH": "3000"},
    )
    env = _Env(monkeypatch, broker)

    result = await _execute(factory, await _analysis(factory, weight=100))

    assert result is None
    assert env.orders == []
    assert env.builds == 0


async def test_fully_sold_coin_sends_no_order(factory, monkeypatch) -> None:
    await _setup(factory)
    await _project_fill(factory, market="KRW-BTC", side="bid", volume="1", price="10000")
    await _project_fill(factory, market="KRW-BTC", side="ask", volume="1", price="10000")
    position = await _live_position(factory, "KRW-BTC")
    assert position is not None and position.status == "closed"
    # 이후 직접 산 BTC 3개
    broker = _FakeBroker([_account("BTC", "3", "12000")], {"KRW-BTC": "12000"})
    env = _Env(monkeypatch, broker)

    await _execute(factory, await _analysis(factory, weight=100))

    assert env.orders == []
    assert env.builds == 0


async def test_paper_only_position_sends_no_live_order(factory, monkeypatch) -> None:
    await _setup(factory)
    await _insert_position(factory, market="KRW-BTC", quantity=2.0, avg=10_000.0, is_paper=True)
    broker = _FakeBroker([_account("BTC", "2", "10000")], {"KRW-BTC": "10000"})
    env = _Env(monkeypatch, broker)

    await _execute(factory, await _analysis(factory, weight=100))

    assert env.orders == []
    assert env.builds == 0


async def test_mode_switch_after_paper_portfolio_sends_no_live_order(
    factory, monkeypatch
) -> None:
    """paper에서 포트폴리오를 집계한 직후 live로 전환되면 paper 수량이 실주문으로 나가면 안 된다.

    PortfolioService와 execute_ai_trade가 거래 모드를 각각 읽는다. 그 사이 live로 바뀌면
    포트폴리오는 PAPER 항목만 갖고 거래 모드는 live가 된다. live 봇 보유 기록은 없다.
    이 테스트는 원장을 직접 바꿔 enable_live 전제(봇 정지·Gate BLOCK_ALL)를 건너뛴다.
    운영 경로에서는 중앙 주문 서비스의 Gate가 남은 방어선이지만, 실행기 수준 계약 2는 깨진다.
    """
    await _setup(factory, mode="paper", paper_cash="100000")
    await _insert_position(factory, market="KRW-BTC", quantity=4.0, avg=10_000.0, is_paper=True)
    broker = _FakeBroker([_account("BTC", "4", "10000")], {"KRW-BTC": "10000"})
    env = _Env(monkeypatch, broker)
    original = aggregator.PortfolioService.get_aggregated_portfolio

    async def aggregate_then_switch(self):  # noqa: ANN001
        summary = await original(self)
        await _switch_mode(factory, "live")
        return summary

    monkeypatch.setattr(
        aggregator.PortfolioService, "get_aggregated_portfolio", aggregate_then_switch
    )

    await _execute(factory, await _analysis(factory, weight=50))

    assert env.orders == []
    assert env.builds == 0


# ---------------------------------------------------------------------------
# 계약 3: 비정상 수량·포트폴리오 오류면 주문 0건(계좌 수량으로 대신하지 않음)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "quantity",
    [
        pytest.param(math.nan, id="nan"),
        pytest.param(-0.5, id="negative"),
    ],
)
async def test_abnormal_bot_quantity_row_sends_no_order(
    factory, monkeypatch, quantity: float
) -> None:
    await _setup(factory)
    await _insert_position(factory, market="KRW-BTC", quantity=quantity, avg=10_000.0)
    broker = _FakeBroker([_account("BTC", "3", "10000")], {"KRW-BTC": "10000"})
    env = _Env(monkeypatch, broker)

    await _execute(factory, await _analysis(factory, weight=100))

    assert env.orders == []
    assert env.builds == 0


async def test_abnormal_row_of_other_coin_does_not_block_this_sell(
    factory, monkeypatch
) -> None:
    """비정상 판정은 종목 단위다. ETH 기록이 깨졌어도 BTC 봇 몫은 판다(해석, 보고 참조)."""
    await _setup(factory)
    await _project_fill(factory, market="KRW-BTC", side="bid", volume="1", price="10000")
    await _insert_position(factory, market="KRW-ETH", quantity=math.nan, avg=3_000.0)
    broker = _FakeBroker(
        [_account("BTC", "4", "10000"), _account("ETH", "3", "3000")],
        {"KRW-BTC": "10000", "KRW-ETH": "3000"},
    )
    env = _Env(monkeypatch, broker)

    await _execute(factory, await _analysis(factory, weight=100))

    assert env.orders == [("KRW-BTC", "ask", Decimal("1"))]


async def test_portfolio_error_sends_no_order(factory, monkeypatch) -> None:
    await _setup(factory)
    await _project_fill(factory, market="KRW-BTC", side="bid", volume="1", price="10000")
    broker = _FakeBroker([], {}, accounts_error=RuntimeError("upbit down"))
    env = _Env(monkeypatch, broker)

    result = await _execute(factory, await _analysis(factory, weight=100))

    assert result is None
    assert env.orders == []
    assert env.builds == 0


# ---------------------------------------------------------------------------
# 계약 4: 봇 몫이 5,000원 미만이면 계좌 수량으로 채우지 않는다
# ---------------------------------------------------------------------------


async def test_bot_share_below_min_order_is_not_topped_up_from_account(
    factory, monkeypatch
) -> None:
    await _setup(factory)
    await _project_fill(factory, market="KRW-BTC", side="bid", volume="0.6", price="10000")
    await _project_fill(factory, market="KRW-BTC", side="ask", volume="0.2", price="10000")
    # 봇 0.4개 × 100% × 10,000원 = 4,000원. 계좌에는 10개가 있다.
    broker = _FakeBroker([_account("BTC", "10", "10000")], {"KRW-BTC": "10000"})
    env = _Env(monkeypatch, broker)

    await _execute(factory, await _analysis(factory, weight=100))

    assert env.orders == []
    assert env.builds == 0


# ---------------------------------------------------------------------------
# 계약 5: 기록 평균 매입가가 비정상이어도 수량이 정상이면 판다
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "avg",
    [
        pytest.param(math.nan, id="nan"),
        pytest.param(0.0, id="zero"),
        pytest.param(-3_000.0, id="negative"),
    ],
)
async def test_abnormal_bot_avg_price_still_sells(factory, monkeypatch, avg: float) -> None:
    await _setup(factory)
    await _insert_position(factory, market="KRW-BTC", quantity=2.0, avg=avg)
    broker = _FakeBroker([_account("BTC", "5", "10000")], {"KRW-BTC": "10000"})
    env = _Env(monkeypatch, broker)

    await _execute(factory, await _analysis(factory, weight=50))

    assert env.orders == [("KRW-BTC", "ask", Decimal("1"))]


# ---------------------------------------------------------------------------
# 계약 8: paper SELL은 live 보유 기록을 읽지 않는다
# ---------------------------------------------------------------------------


async def test_paper_sell_uses_paper_position_and_ignores_live_records(
    factory, monkeypatch
) -> None:
    await _setup(factory, mode="paper", paper_cash="100000")
    await _insert_position(factory, market="KRW-BTC", quantity=2.0, avg=10_000.0, is_paper=True)
    # live 기록이 쓰이면 결과가 달라지도록 수량을 비정상으로 둔다.
    await _insert_position(factory, market="KRW-BTC", quantity=math.nan, avg=10_000.0)
    broker = _FakeBroker([], {"KRW-BTC": "12000"})
    env = _Env(monkeypatch, broker)
    analysis_id = await _analysis(factory, weight=50)

    result = await _execute(factory, analysis_id)

    assert result is None
    assert env.builds == 0
    assert env.service.requests == []
    async with factory() as db:
        paper = await db.scalar(
            select(Position)
            .join(Asset, Asset.id == Position.asset_id)
            .where(Asset.symbol == "KRW-BTC", Position.is_paper.is_(True))
        )
        history = list((await db.scalars(select(OrderHistory))).all())
        cash = await db.scalar(
            select(SystemConfig.config_value).where(
                SystemConfig.config_key == ai_executor.PAPER_TRADING_KRW_BALANCE_KEY
            )
        )
    assert paper is not None and paper.status == "open"
    assert paper.quantity == pytest.approx(1.0)
    assert [(h.side, h.is_paper, h.ai_analysis_log_id) for h in history] == [
        ("sell", True, analysis_id)
    ]
    assert history[0].qty == pytest.approx(1.0)
    assert float(cash) == pytest.approx(100_000 + 1.0 * 12_000 * 0.9995)
    live = await _live_position(factory, "KRW-BTC")
    assert live is not None and live.status == "open" and math.isnan(live.quantity)
