"""live AI SELL의 "봇이 산 수량만" 계약 테스트 (PostgreSQL 불필요).

계약: 작업 지시(2026-12-25) 1~8.
진입점 execute_ai_trade를 호출한다. 봇 보유 기록은 내부 헬퍼를 바꾸지 않고
가짜 DB 세션의 positions 조회 결과로 준다. 거래소·중앙 주문 서비스·Slack은 대역이다.
"""

from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from app.schemas.portfolio import AssetItem, PortfolioSummary
from app.services.trading import ai_executor
from app.services.trading.live_order_execution import LiveOrderRequest, LiveOrderResult

RiskCheckStatus = ai_executor.RiskCheckStatus
RiskCheckResult = ai_executor.RiskCheckResult


# ---------------------------------------------------------------------------
# 대역
# ---------------------------------------------------------------------------


class _Rows:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class _FakeDb:
    """positions 조회만 응답한다. 그 밖의 SQL은 이 테스트 범위 밖이므로 실패시킨다."""

    def __init__(
        self,
        holdings: list[tuple[str, float, float]] | None = None,
        *,
        positions_error: BaseException | None = None,
    ) -> None:
        self.holdings = holdings or []
        self.positions_error = positions_error
        self.position_queries = 0
        self.commits = 0
        self.rollbacks = 0

    async def execute(self, statement: Any, *_args: Any, **_kwargs: Any) -> _Rows:
        sql = str(statement)
        if "positions" not in sql:
            raise AssertionError(f"예상하지 못한 SQL: {sql}")
        self.position_queries += 1
        if self.positions_error is not None:
            raise self.positions_error
        return _Rows(self.holdings)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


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


def _item(
    currency: str,
    *,
    balance: float,
    price: float,
    locked: float = 0.0,
    avg: float | None = None,
    broker: str = "UPBIT",
) -> AssetItem:
    qty = balance + locked
    return AssetItem(
        broker=broker,
        currency=currency,
        balance=balance,
        locked=locked,
        avg_buy_price=price if avg is None else avg,
        current_price=price,
        total_value=qty * price,
        pnl_percentage=0.0,
    )


def _portfolio(*items: AssetItem, **updates: Any) -> PortfolioSummary:
    summary = PortfolioSummary(
        total_net_worth=sum(i.total_value for i in items),
        total_pnl=0.0,
        items=list(items),
    )
    return summary.model_copy(update=updates) if updates else summary


class _Env:
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        portfolio: PortfolioSummary,
        mode: str = "live",
        decision: str = "SELL",
        weight: int = 50,
        analysis_id: int = 41,
    ) -> None:
        self.service = _FakeLiveOrderService()
        self.builds = 0
        self.slack = _FakeSlack()
        self.analysis = SimpleNamespace(
            id=analysis_id,
            symbol="KRW-BTC",
            decision=decision,
            confidence=90,
            recommended_weight=weight,
            created_at=datetime.now(UTC),
        )

        async def get_status(_db):
            return SimpleNamespace(running=True)

        async def load_thresholds(_db) -> tuple[int, int]:
            return 75, 90

        async def load_analysis(_db, requested_id: int):
            return self.analysis if requested_id == self.analysis.id else None

        async def get_portfolio() -> PortfolioSummary:
            return portfolio

        async def get_mode(_db) -> str:
            return mode

        def build() -> _FakeLiveOrderService:
            self.builds += 1
            return self.service

        monkeypatch.setattr(ai_executor, "get_bot_status", get_status)
        monkeypatch.setattr(ai_executor, "_load_executor_thresholds", load_thresholds)
        monkeypatch.setattr(ai_executor, "_load_analysis_by_id", load_analysis)
        monkeypatch.setattr(
            ai_executor,
            "PortfolioService",
            lambda _db: SimpleNamespace(get_aggregated_portfolio=get_portfolio),
        )
        monkeypatch.setattr(ai_executor, "get_trading_mode", get_mode)
        monkeypatch.setattr(ai_executor, "_build_live_order_execution_service", build)
        monkeypatch.setattr(ai_executor, "slack_bot", self.slack)

    @property
    def volumes(self) -> list[Decimal | None]:
        return [r.volume for r in self.service.requests]

    def run(
        self,
        db: _FakeDb,
        *,
        symbol: str = "KRW-BTC",
        risk_check: RiskCheckResult | None = None,
    ) -> LiveOrderResult | None:
        return asyncio.run(
            ai_executor.execute_ai_trade(
                db, symbol, analysis_id=self.analysis.id, risk_check=risk_check
            )
        )


# ---------------------------------------------------------------------------
# 계약 1·6·7: 수량 공식, 주문 형식, SELL은 BUY 전용 veto를 받지 않는다
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "risk_check",
    [
        pytest.param(None, id="risk-none"),
        pytest.param(RiskCheckResult(status=RiskCheckStatus.UNKNOWN), id="risk-unknown"),
        pytest.param(
            RiskCheckResult(
                status=RiskCheckStatus.UNHEALTHY,
                affected_symbols=frozenset({"KRW-BTC"}),
            ),
            id="risk-unhealthy",
        ),
    ],
)
def test_entry_live_sell_uses_bot_quantity_and_ignores_buy_veto(
    monkeypatch, risk_check: RiskCheckResult | None
) -> None:
    # 계좌 10개 중 봇 몫 2개. 비중 50% → 1개.
    env = _Env(monkeypatch, portfolio=_portfolio(_item("BTC", balance=10, price=10_000)))
    db = _FakeDb([("KRW-BTC", 2.0, 8_000.0)])

    result = env.run(db, symbol="krw-btc", risk_check=risk_check)

    assert env.volumes == [Decimal("1")]
    request = env.service.requests[0]
    assert (
        request.source_type,
        request.execution_policy,
        request.side,
        request.ord_type,
        request.market,
        request.price,
        request.source_ref,
        request.ai_analysis_log_id,
        request.liquidation_operation_id,
    ) == (
        "AI_ANALYSIS",
        "GENERAL",
        "ask",
        "market",
        "KRW-BTC",
        None,
        "analysis:41:KRW-BTC:ask",
        41,
        None,
    )
    assert result is not None and result.submission_status == "ACCEPTED"
    # Upbit POST 동안 호출자 트랜잭션을 닫는다.
    assert db.commits >= 1


@pytest.mark.parametrize("weight", [100, 150])
def test_entry_full_weight_never_exceeds_bot_quantity(monkeypatch, weight: int) -> None:
    env = _Env(
        monkeypatch,
        portfolio=_portfolio(_item("BTC", balance=10, price=10_000)),
        weight=weight,
    )

    env.run(_FakeDb([("KRW-BTC", 1.25, 8_000.0)]))

    assert env.volumes == [Decimal("1.25")]


def test_entry_min_of_bot_and_sellable_excludes_locked(monkeypatch) -> None:
    # 봇 몫 3개, 계좌 매도 가능 1개 + 묶인 4개. min(3, 1) × 100% = 1개.
    env = _Env(
        monkeypatch,
        portfolio=_portfolio(_item("BTC", balance=1, locked=4, price=10_000)),
        weight=100,
    )

    env.run(_FakeDb([("KRW-BTC", 3.0, 8_000.0)]))

    assert env.volumes == [Decimal("1")]


def test_entry_all_locked_account_sends_no_order(monkeypatch) -> None:
    env = _Env(
        monkeypatch,
        portfolio=_portfolio(_item("BTC", balance=0, locked=5, price=10_000)),
        weight=100,
    )

    env.run(_FakeDb([("KRW-BTC", 2.0, 8_000.0)]))

    assert env.volumes == []
    assert env.builds == 0


def test_entry_repeated_analysis_keeps_same_source_ref(monkeypatch) -> None:
    """같은 분석의 재실행은 같은 source_ref로 나가 중앙 서비스가 중복을 걸러낼 수 있어야 한다."""
    env = _Env(monkeypatch, portfolio=_portfolio(_item("BTC", balance=10, price=10_000)))

    env.run(_FakeDb([("KRW-BTC", 2.0, 8_000.0)]))
    env.run(_FakeDb([("KRW-BTC", 2.0, 8_000.0)]))

    assert [r.source_ref for r in env.service.requests] == ["analysis:41:KRW-BTC:ask"] * 2
    assert env.volumes == [Decimal("1"), Decimal("1")]


# ---------------------------------------------------------------------------
# 계약 2: 봇 기록이 없는 코인은 live에서 주문 0건
# ---------------------------------------------------------------------------


def test_entry_bot_holding_of_other_symbol_does_not_unlock_sell(monkeypatch) -> None:
    env = _Env(
        monkeypatch,
        portfolio=_portfolio(
            _item("BTC", balance=10, price=10_000), _item("ETH", balance=10, price=10_000)
        ),
    )

    env.run(_FakeDb([("KRW-ETH", 2.0, 8_000.0)]))

    assert env.volumes == []
    assert env.builds == 0


def test_entry_paper_portfolio_during_live_mode_sends_no_live_order(monkeypatch) -> None:
    """포트폴리오는 paper로 집계됐는데 실행 직전 거래 모드가 live로 읽힌 경우.

    PortfolioService와 execute_ai_trade가 거래 모드를 따로 읽으므로 그 사이 전환되면 생긴다.
    paper 포지션 수량은 봇의 live 보유 기록이 아니므로 실주문이 나가면 안 된다(계약 2).
    _limit_portfolio_to_bot_holdings가 PAPER 항목만 있는 포트폴리오를 그대로 돌려줘
    _execute_sell_trade가 paper 수량으로 live 주문을 만든다.
    """
    env = _Env(
        monkeypatch,
        portfolio=_portfolio(
            _item("KRW", balance=100_000, price=1, broker="PAPER"),
            _item("BTC", balance=4, price=10_000, broker="PAPER"),
        ),
    )

    env.run(_FakeDb([]))

    assert env.volumes == []
    assert env.builds == 0


# ---------------------------------------------------------------------------
# 계약 3: 기록 조회 실패·비정상 수량·포트폴리오 오류면 주문 0건
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(RuntimeError("db down"), id="runtime"),
        pytest.param(OperationalError("SELECT", {}, Exception("conn reset")), id="operational"),
        pytest.param(TimeoutError("statement timeout"), id="timeout"),
    ],
)
def test_entry_holdings_lookup_failure_sends_no_order(monkeypatch, error: BaseException) -> None:
    env = _Env(monkeypatch, portfolio=_portfolio(_item("BTC", balance=10, price=10_000)))
    db = _FakeDb(positions_error=error)

    result = env.run(db)

    assert db.position_queries == 1
    assert result is None
    assert env.volumes == []
    assert env.builds == 0


@pytest.mark.parametrize(
    "quantity",
    [
        pytest.param(math.inf, id="inf"),
        pytest.param(-math.inf, id="neg-inf"),
        pytest.param(math.nan, id="nan"),
        pytest.param(-0.5, id="negative"),
        pytest.param(-1e-12, id="tiny-negative"),
    ],
)
def test_entry_abnormal_bot_quantity_sends_no_order(monkeypatch, quantity: float) -> None:
    env = _Env(
        monkeypatch,
        portfolio=_portfolio(_item("BTC", balance=10, price=10_000)),
        weight=100,
    )

    env.run(_FakeDb([("KRW-BTC", quantity, 8_000.0)]))

    assert env.volumes == []
    assert env.builds == 0


@pytest.mark.parametrize(
    "updates",
    [
        pytest.param({"error": "UPBIT_API_ERROR"}, id="error"),
        pytest.param({"is_stale": True, "source": "snapshot"}, id="stale"),
    ],
)
def test_entry_portfolio_failure_sends_no_order(monkeypatch, updates: dict[str, Any]) -> None:
    env = _Env(
        monkeypatch,
        portfolio=_portfolio(_item("BTC", balance=10, price=10_000), **updates),
    )

    env.run(_FakeDb([("KRW-BTC", 2.0, 8_000.0)]))

    assert env.volumes == []
    assert env.builds == 0


# ---------------------------------------------------------------------------
# 계약 4: 봇 몫 예상 금액 5,000원 미만이면 계좌 수량으로 채우지 않는다
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bot_qty", "expected"),
    [
        # 0.999 × 50% × 10,000 = 4,995원 → 미만
        pytest.param(0.999, [], id="below"),
        # 1.0 × 50% × 10,000 = 5,000원 → 경계는 허용
        pytest.param(1.0, [Decimal("0.5")], id="boundary"),
    ],
)
def test_entry_min_order_uses_bot_share_not_account(
    monkeypatch, bot_qty: float, expected: list[Decimal]
) -> None:
    env = _Env(monkeypatch, portfolio=_portfolio(_item("BTC", balance=100, price=10_000)))

    env.run(_FakeDb([("KRW-BTC", bot_qty, 8_000.0)]))

    assert env.volumes == expected


# ---------------------------------------------------------------------------
# 계약 5: AI SELL은 매입가를 쓰지 않는다
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "avg",
    [
        pytest.param(math.nan, id="nan"),
        pytest.param(math.inf, id="inf"),
        pytest.param(-3_000.0, id="negative"),
        pytest.param(0.0, id="zero"),
    ],
)
def test_entry_abnormal_bot_avg_price_still_sells(monkeypatch, avg: float) -> None:
    env = _Env(monkeypatch, portfolio=_portfolio(_item("BTC", balance=10, price=10_000)))

    env.run(_FakeDb([("KRW-BTC", 2.0, avg)]))

    assert env.volumes == [Decimal("1")]


# ---------------------------------------------------------------------------
# 계약 8: live BUY 예산은 바뀌지 않는다(계좌 전체 보유 가치를 종목 비중에 반영)
# ---------------------------------------------------------------------------


def test_live_buy_budget_still_counts_whole_account_position(monkeypatch) -> None:
    # 총자산 100,000원, 종목 한도 30% → 30,000원. 계좌 BTC 가치 20,000원(직접 산 분량 포함)
    # → 남은 한도 10,000원. 추천 20%(20,000원)보다 한도가 작으므로 10,000 × 0.995 = 9,950원.
    # 봇 보유분만 반영했다면 남은 한도가 커져 19,900원이 된다.
    service = _FakeLiveOrderService()

    async def load_max_allocation(_db) -> float:
        return 30.0

    async def load_max_buy_weight(_db) -> float:
        return 30.0

    monkeypatch.setattr(ai_executor, "_load_max_allocation_pct", load_max_allocation)
    monkeypatch.setattr(ai_executor, "_load_ai_max_buy_weight_pct", load_max_buy_weight)
    monkeypatch.setattr(ai_executor, "_build_live_order_execution_service", lambda: service)
    monkeypatch.setattr(ai_executor, "slack_bot", _FakeSlack())
    portfolio = PortfolioSummary(
        total_net_worth=100_000,
        total_pnl=0,
        items=[
            _item("KRW", balance=80_000, price=1),
            _item("BTC", balance=2, price=10_000),
        ],
    )
    # 봇 보유 기록 조회가 일어나면 실패한다.
    db = _FakeDb(positions_error=AssertionError("live BUY가 봇 보유 기록을 읽으면 안 됩니다"))

    asyncio.run(
        ai_executor._execute_buy_trade(
            db=db,
            symbol="KRW-BTC",
            analysis=SimpleNamespace(id=5, confidence=90, recommended_weight=20),
            primary_recommended_weight=20,
            portfolio=portfolio,
            trading_mode="live",
        )
    )

    assert db.position_queries == 0
    assert [(r.side, r.ord_type, r.price, r.volume) for r in service.requests] == [
        ("bid", "price", Decimal("9950"), None)
    ]
