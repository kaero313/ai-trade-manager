"""live 하드 TP/SL의 "봇이 산 수량만" 계약 테스트 (PostgreSQL 불필요).

계약: 작업 지시(2026-12-25) 1~8, docs/ARCHITECTURE.md·docs/OPERATIONS.md의 live 하드 TP/SL 문단,
docs/plans/p1-009-risk-buy-fail-closed.md.

- 진입점 execute_hard_tp_sl_check·evaluate_new_buy_risk_health만 호출한다.
- 포트폴리오는 실제 PortfolioService가 거래소 대역(BrokerFactory)에서 만든다.
- 하드 TP/SL 임계값과 봇 보유 기록은 DB 대역의 행으로 준다. 대역은 DB가 돌려줄 행
  (live·open·수량 0 제외 필터를 통과한 행)만 돌려준다. 필터 자체는 *_postgres.py에서 실제 DB로 본다.
- 거래 모드 조회와 중앙 주문 서비스 생성만 바꿔 끼운다.
"""

from __future__ import annotations

import asyncio
import math
from decimal import Decimal
from typing import Any

import pytest

from app.models.domain import Asset, Position, SystemConfig
from app.services.brokers.factory import BrokerFactory
from app.services.brokers.upbit import UpbitAPIError
from app.services.portfolio import aggregator
from app.services.trading import ai_executor
from app.services.trading.live_order_execution import LiveOrderRequest, LiveOrderResult

RiskCheckStatus = ai_executor.RiskCheckStatus

BTC_BOT_QTY = 1.0
BTC_BOT_AVG = 10_000.0
BTC_TRIGGER_PRICE = "12000"  # 봇 매입가 기준 약 +19.9%


# ---------------------------------------------------------------------------
# 대역
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, *, rows: list[tuple[Any, ...]] | None = None, scalar: Any = None) -> None:
        self._rows = rows or []
        self._scalar = scalar

    def all(self) -> list[tuple[Any, ...]]:
        return list(self._rows)

    def scalar_one_or_none(self) -> Any:
        return self._scalar


class _FakeDb:
    """SystemConfig 조회와 봇 보유 기록(Position) 조회만 답한다. 그 밖의 쿼리는 실패시킨다."""

    def __init__(
        self,
        *,
        configs: dict[str, str],
        bot_rows: list[tuple[str, float, float]],
        holdings_error: Exception | None = None,
    ) -> None:
        self.configs = configs
        self.bot_rows = bot_rows
        self.holdings_error = holdings_error
        self.holdings_queries = 0
        self.commits = 0
        self.rollbacks = 0

    async def execute(self, statement: Any) -> _Result:
        entities = {d.get("entity") for d in statement.column_descriptions}
        if Position in entities or Asset in entities:
            self.holdings_queries += 1
            if self.holdings_error is not None:
                raise self.holdings_error
            return _Result(rows=list(self.bot_rows))
        if SystemConfig in entities:
            keys = [v for v in statement.compile().params.values() if isinstance(v, str)]
            assert len(keys) == 1, keys
            value = self.configs.get(keys[0])
            if value is None:
                return _Result(scalar=None)
            return _Result(scalar=SystemConfig(config_key=keys[0], config_value=value))
        raise AssertionError(f"예상하지 못한 쿼리: {statement}")

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


class _FakeBroker:
    """Upbit 계좌·마켓·현재가 대역. 직접 주문 경로는 막는다."""

    def __init__(
        self,
        *,
        accounts: list[dict[str, str]],
        prices: dict[str, str],
        markets: set[str] | None = None,
        ticker_error: Exception | None = None,
        accounts_error: Exception | None = None,
    ) -> None:
        self.accounts = accounts
        self.prices = prices
        self.markets = markets
        self.ticker_error = ticker_error
        self.accounts_error = accounts_error
        self.calls: list[str] = []

    async def get_accounts(self) -> list[dict[str, str]]:
        self.calls.append("get_accounts")
        if self.accounts_error is not None:
            raise self.accounts_error
        return [dict(account) for account in self.accounts]

    async def get_markets(self) -> list[dict[str, str]]:
        self.calls.append("get_markets")
        markets = self.markets
        if markets is None:
            markets = {f"KRW-{a['currency']}" for a in self.accounts if a["currency"] != "KRW"}
        return [{"market": market} for market in sorted(markets)]

    async def get_ticker(self, markets: list[str]) -> list[dict[str, str]]:
        self.calls.append("get_ticker")
        if self.ticker_error is not None:
            raise self.ticker_error
        return [
            {"market": market, "trade_price": self.prices[market]}
            for market in markets
            if market in self.prices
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


def _thresholds(tp: str = "10", sl: str = "-10") -> dict[str, str]:
    return {"hard_take_profit_pct": tp, "hard_stop_loss_pct": sl}


class _Env:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, mode: str = "live") -> None:
        self.monkeypatch = monkeypatch
        self.service = _FakeLiveOrderService()
        self.service_builds = 0

        async def get_mode(_db: Any) -> str:
            return mode

        def build_service() -> _FakeLiveOrderService:
            self.service_builds += 1
            return self.service

        monkeypatch.setattr(ai_executor, "get_trading_mode", get_mode)
        monkeypatch.setattr(aggregator, "get_trading_mode", get_mode)
        monkeypatch.setattr(ai_executor, "_build_live_order_execution_service", build_service)

    def use_broker(self, broker: _FakeBroker) -> None:
        self.monkeypatch.setattr(
            BrokerFactory,
            "get_broker",
            classmethod(lambda _cls, _broker_id: broker),
        )

    @property
    def orders(self) -> list[LiveOrderRequest]:
        return self.service.requests


def _execute(db: _FakeDb) -> ai_executor.RiskCheckResult:
    return asyncio.run(ai_executor.execute_hard_tp_sl_check(db))


def _evaluate(db: _FakeDb) -> ai_executor.RiskCheckResult:
    return asyncio.run(ai_executor.evaluate_new_buy_risk_health(db))


def _same_judgement(a: ai_executor.RiskCheckResult, b: ai_executor.RiskCheckResult) -> None:
    """두 진입점의 상태 판정이 같아야 한다(계약 서두)."""
    assert a.status is b.status
    assert a.affected_symbols == b.affected_symbols
    assert set(a.reasons) == set(b.reasons)


def _btc_trigger_scenario() -> tuple[list[dict[str, str]], dict[str, str], list[tuple[str, float, float]]]:
    # 계좌 평균가 100원은 무시되어야 한다. 직접 산 2개가 섞여 있다.
    accounts = [_account("KRW", "1000000", "0"), _account("BTC", "3", "100")]
    prices = {"KRW-BTC": BTC_TRIGGER_PRICE}
    rows = [("KRW-BTC", BTC_BOT_QTY, BTC_BOT_AVG)]
    return accounts, prices, rows


def _assert_single_btc_exit(orders: list[LiveOrderRequest]) -> None:
    assert len(orders) == 1
    request = orders[0]
    assert request.market == "KRW-BTC"
    assert request.volume == Decimal("1")
    assert request.source_type == "HARD_RISK_EXIT"
    assert request.execution_policy == "GENERAL"
    assert request.side == "ask"
    assert request.ord_type == "market"
    assert request.price is None
    assert request.reason == ai_executor.ORDER_REASON_TP_SELL


# ---------------------------------------------------------------------------
# 계약 5: 비정상 봇 보유 코인은 UNKNOWN이지만 다른 정상 봇 보유 코인 매도를 막지 않는다
# ---------------------------------------------------------------------------

ETH_NORMAL_ACCOUNT = _account("ETH", "2", "3000000")
ETH_NORMAL_ROW = ("KRW-ETH", 1.0, 3_000_000.0)
ETH_NORMAL_PRICE = "3000000"

ABNORMAL_ETH = [
    pytest.param({"row": ("KRW-ETH", 1.0, 0.0)}, id="bot-avg-zero"),
    pytest.param({"row": ("KRW-ETH", 1.0, math.nan)}, id="bot-avg-nan"),
    pytest.param({"row": ("KRW-ETH", 1.0, -5.0)}, id="bot-avg-negative"),
    pytest.param({"row": ("KRW-ETH", 1.0, math.inf)}, id="bot-avg-inf"),
    pytest.param({"row": ("KRW-ETH", math.nan, 3_000_000.0)}, id="bot-qty-nan"),
    pytest.param({"row": ("KRW-ETH", math.inf, 3_000_000.0)}, id="bot-qty-inf"),
    pytest.param({"account": _account("ETH", "NaN", "3000000")}, id="account-balance-nan"),
    pytest.param({"account": _account("ETH", "-1", "3000000")}, id="account-balance-negative"),
    pytest.param(
        {"account": _account("ETH", "2", "3000000", locked="NaN")}, id="account-locked-nan"
    ),
    pytest.param({"price": None}, id="ticker-missing"),
    pytest.param({"price": "NaN"}, id="ticker-nan"),
    pytest.param({"price": "0"}, id="ticker-zero"),
    pytest.param({"price": "-1"}, id="ticker-negative"),
    pytest.param({"delisted": True}, id="market-delisted"),
]


def _abnormal_eth_env(monkeypatch: pytest.MonkeyPatch, abnormal: dict[str, Any]) -> tuple[_Env, _FakeDb]:
    accounts, prices, rows = _btc_trigger_scenario()
    accounts.append(abnormal.get("account", ETH_NORMAL_ACCOUNT))
    rows.append(abnormal.get("row", ETH_NORMAL_ROW))
    price = abnormal.get("price", ETH_NORMAL_PRICE)
    if price is not None:
        prices["KRW-ETH"] = price
    markets = {"KRW-BTC"} if abnormal.get("delisted") else None

    env = _Env(monkeypatch)
    env.use_broker(_FakeBroker(accounts=accounts, prices=prices, markets=markets))
    return env, _FakeDb(configs=_thresholds(), bot_rows=rows)


@pytest.mark.parametrize("abnormal", ABNORMAL_ETH)
def test_abnormal_bot_coin_is_unknown_and_not_sold_but_normal_bot_coin_is_sold(
    monkeypatch: pytest.MonkeyPatch,
    abnormal: dict[str, Any],
) -> None:
    env, db = _abnormal_eth_env(monkeypatch, abnormal)

    result = _execute(db)

    _assert_single_btc_exit(env.orders)
    assert result.status is RiskCheckStatus.UNKNOWN
    assert not result.allows_new_buy
    assert "KRW-BTC" in result.liquidated_symbols
    assert "KRW-ETH" not in result.liquidated_symbols
    assert any(reason.endswith(":ETH") for reason in result.reasons), result.reasons


@pytest.mark.parametrize("abnormal", ABNORMAL_ETH)
def test_abnormal_bot_coin_judgement_is_same_for_buy_gate(
    monkeypatch: pytest.MonkeyPatch,
    abnormal: dict[str, Any],
) -> None:
    env, db = _abnormal_eth_env(monkeypatch, abnormal)
    evaluated = _evaluate(db)
    assert env.orders == []

    env2, db2 = _abnormal_eth_env(monkeypatch, abnormal)
    executed = _execute(db2)

    assert evaluated.status is RiskCheckStatus.UNKNOWN
    _same_judgement(evaluated, executed)


# ---------------------------------------------------------------------------
# 계약 4: 봇이 산 적 없는 코인은 값이 비정상이어도 매도하지 않고 상태에 영향을 주지 않는다
# ---------------------------------------------------------------------------

FOREIGN_ACCOUNTS = [
    _account("AIRDROP", "500", "0"),
    _account("DELISTED", "10", "100"),
    _account("NANBAL", "NaN", "100"),
    _account("NEGBAL", "-3", "100"),
    _account("NANPRICE", "10", "100"),
    _account("PUMP", "10", "1"),
    _account("DUMP", "10", "1000000"),
    _account("LOCKEDNAN", "10", "100", locked="NaN"),
]
FOREIGN_PRICES = {
    "KRW-AIRDROP": "1000",
    "KRW-NANBAL": "1000",
    "KRW-NEGBAL": "1000",
    "KRW-NANPRICE": "NaN",
    "KRW-PUMP": "1000",
    "KRW-DUMP": "1",
    "KRW-LOCKEDNAN": "1000",
}
FOREIGN_MARKETS = {f"KRW-{a['currency']}" for a in FOREIGN_ACCOUNTS} - {"KRW-DELISTED"}


def _foreign_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    with_bot_btc: bool,
) -> tuple[_Env, _FakeDb]:
    accounts = [_account("KRW", "1000000", "0"), *FOREIGN_ACCOUNTS]
    prices = dict(FOREIGN_PRICES)
    markets = set(FOREIGN_MARKETS)
    rows: list[tuple[str, float, float]] = []
    if with_bot_btc:
        # 봇 BTC는 임계값 미도달(+3% 근처)
        accounts.append(_account("BTC", "1", "10000"))
        prices["KRW-BTC"] = "10400"
        markets.add("KRW-BTC")
        rows.append(("KRW-BTC", BTC_BOT_QTY, BTC_BOT_AVG))
    env = _Env(monkeypatch)
    env.use_broker(_FakeBroker(accounts=accounts, prices=prices, markets=markets))
    return env, _FakeDb(configs=_thresholds(), bot_rows=rows)


@pytest.mark.parametrize("with_bot_btc", [True, False], ids=["with-bot-coin", "no-bot-coin"])
def test_coins_not_bought_by_bot_are_never_sold_and_do_not_affect_risk(
    monkeypatch: pytest.MonkeyPatch,
    with_bot_btc: bool,
) -> None:
    env, db = _foreign_env(monkeypatch, with_bot_btc=with_bot_btc)
    executed = _execute(db)

    assert env.orders == []
    assert executed.status is RiskCheckStatus.HEALTHY
    assert executed.reasons == ()
    assert executed.liquidated_symbols == frozenset()

    _env2, db2 = _foreign_env(monkeypatch, with_bot_btc=with_bot_btc)
    evaluated = _evaluate(db2)
    assert evaluated.status is RiskCheckStatus.HEALTHY
    assert evaluated.allows_new_buy
    _same_judgement(evaluated, executed)


def test_foreign_coins_do_not_mask_bot_coin_trigger(monkeypatch: pytest.MonkeyPatch) -> None:
    accounts, prices, rows = _btc_trigger_scenario()
    accounts.extend(FOREIGN_ACCOUNTS)
    prices.update(FOREIGN_PRICES)
    markets = FOREIGN_MARKETS | {"KRW-BTC"}
    env = _Env(monkeypatch)
    env.use_broker(_FakeBroker(accounts=accounts, prices=prices, markets=markets))

    result = _execute(_FakeDb(configs=_thresholds(), bot_rows=rows))

    _assert_single_btc_exit(env.orders)
    assert result.status is RiskCheckStatus.UNHEALTHY
    assert result.affected_symbols == frozenset({"KRW-BTC"})


# ---------------------------------------------------------------------------
# 계약 5: 봇 보유 기록·현재가 조회 실패는 매도 0건 + UNKNOWN
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("entry", [_execute, _evaluate], ids=["execute", "evaluate"])
@pytest.mark.parametrize(
    "error",
    [RuntimeError("db down"), TimeoutError("statement timeout"), asyncio.CancelledError()],
    ids=["runtime", "timeout", "cancelled"],
)
def test_bot_holdings_lookup_failure_sells_nothing_and_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
    entry: Any,
    error: BaseException,
) -> None:
    accounts, prices, _rows = _btc_trigger_scenario()
    env = _Env(monkeypatch)
    env.use_broker(_FakeBroker(accounts=accounts, prices=prices))
    db = _FakeDb(configs=_thresholds(), bot_rows=[], holdings_error=error)  # type: ignore[arg-type]

    if isinstance(error, asyncio.CancelledError):
        # 취소는 삼키지 않고 전파해야 한다. 어떤 경우에도 주문은 없어야 한다.
        with pytest.raises(asyncio.CancelledError):
            entry(db)
        assert env.orders == []
        return

    result = entry(db)

    assert db.holdings_queries == 1
    assert env.orders == []
    assert env.service_builds == 0
    assert result.status is RiskCheckStatus.UNKNOWN
    assert not result.allows_new_buy
    assert result.liquidated_symbols == frozenset()


@pytest.mark.parametrize("entry", [_execute, _evaluate], ids=["execute", "evaluate"])
def test_ticker_failure_for_bot_coin_sells_nothing_and_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
    entry: Any,
) -> None:
    accounts, prices, rows = _btc_trigger_scenario()
    env = _Env(monkeypatch)
    env.use_broker(
        _FakeBroker(
            accounts=accounts,
            prices=prices,
            ticker_error=UpbitAPIError(status_code=500, detail="server error", error_name="server_error"),
        )
    )

    result = entry(_FakeDb(configs=_thresholds(), bot_rows=rows))

    assert env.orders == []
    assert result.status is RiskCheckStatus.UNKNOWN
    assert "INVALID_CURRENT_PRICE:BTC" in result.reasons


# ---------------------------------------------------------------------------
# 계약 3: 손익률은 봇 평균 매입가 + aggregator 수수료 반영식
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("price", "tp", "sl", "expected_reason"),
    [
        # (11000*0.9995 - 10000*1.0005) / (10000*1.0005) = +9.89005%
        pytest.param("11000", "9.89", "-10", ai_executor.ORDER_REASON_TP_SELL, id="tp-hit-after-fee"),
        pytest.param("11000", "9.9", "-10", None, id="tp-miss-raw-10pct"),
        # (9000*0.9995 - 10005) / 10005 = -10.0899%
        pytest.param("9000", "10", "-10.08", ai_executor.ORDER_REASON_SL_SELL, id="sl-hit-after-fee"),
        pytest.param("9000", "10", "-10.1", None, id="sl-miss-after-fee"),
    ],
)
def test_pnl_uses_bot_average_price_with_aggregator_fee_formula(
    monkeypatch: pytest.MonkeyPatch,
    price: str,
    tp: str,
    sl: str,
    expected_reason: str | None,
) -> None:
    # 계좌 평균가는 현재가와 같아 계좌 기준이면 손익 약 -0.1%다.
    accounts = [_account("BTC", "5", price)]
    env = _Env(monkeypatch)
    env.use_broker(_FakeBroker(accounts=accounts, prices={"KRW-BTC": price}))

    result = _execute(_FakeDb(configs=_thresholds(tp, sl), bot_rows=[("KRW-BTC", 1.0, 10_000.0)]))

    if expected_reason is None:
        assert env.orders == []
        assert result.status is RiskCheckStatus.HEALTHY
    else:
        assert [(o.volume, o.reason) for o in env.orders] == [(Decimal("1"), expected_reason)]
        assert result.status is RiskCheckStatus.UNHEALTHY


def test_account_average_price_trigger_is_ignored_when_bot_average_is_flat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 계좌 평균가 1원 기준이면 수익률이 수십만 %지만 봇 매입가 기준으로는 -0.1%다.
    accounts = [_account("BTC", "5", "1")]
    env = _Env(monkeypatch)
    env.use_broker(_FakeBroker(accounts=accounts, prices={"KRW-BTC": "10000"}))

    result = _execute(_FakeDb(configs=_thresholds(), bot_rows=[("KRW-BTC", 1.0, 10_000.0)]))

    assert env.orders == []
    assert result.status is RiskCheckStatus.HEALTHY


# ---------------------------------------------------------------------------
# 계약 1·2: 수량 상한은 코인별 봇 수량과 매도 가능 수량
# ---------------------------------------------------------------------------


def test_each_triggered_coin_is_limited_by_its_own_bot_quantity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accounts = [
        _account("BTC", "10", "1"),  # 봇 0.25
        _account("ETH", "0.3", "1", locked="4"),  # 봇 2, 매도 가능 0.3
        _account("XRP", "7", "1"),  # 봇 기록 없음
    ]
    prices = {"KRW-BTC": "36000", "KRW-ETH": "800000", "KRW-XRP": "1000"}
    rows = [("KRW-BTC", 0.25, 30_000.0), ("KRW-ETH", 2.0, 1_000_000.0)]
    env = _Env(monkeypatch)
    env.use_broker(_FakeBroker(accounts=accounts, prices=prices))

    result = _execute(_FakeDb(configs=_thresholds(), bot_rows=rows))

    by_market = {o.market: (o.volume, o.reason) for o in env.orders}
    assert by_market == {
        "KRW-BTC": (Decimal("0.25"), ai_executor.ORDER_REASON_TP_SELL),
        "KRW-ETH": (Decimal("0.3"), ai_executor.ORDER_REASON_SL_SELL),
    }
    assert result.status is RiskCheckStatus.UNHEALTHY
    assert result.affected_symbols == frozenset({"KRW-BTC", "KRW-ETH"})


def test_bot_dust_below_minimum_order_does_not_fall_back_to_account_quantity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 계좌 전체는 12만 원어치지만 봇 보유분은 1,200원이라 최소 주문 금액 미만이다.
    accounts = [_account("BTC", "10", "1")]
    env = _Env(monkeypatch)
    env.use_broker(_FakeBroker(accounts=accounts, prices={"KRW-BTC": "12000"}))

    _execute(_FakeDb(configs=_thresholds(), bot_rows=[("KRW-BTC", 0.1, 10_000.0)]))

    assert env.orders == []


def test_bot_coin_fully_locked_is_not_sold(monkeypatch: pytest.MonkeyPatch) -> None:
    accounts = [_account("BTC", "0", "1", locked="3")]
    env = _Env(monkeypatch)
    env.use_broker(_FakeBroker(accounts=accounts, prices={"KRW-BTC": "12000"}))

    _execute(_FakeDb(configs=_thresholds(), bot_rows=[("KRW-BTC", 1.0, 10_000.0)]))

    assert env.orders == []


# ---------------------------------------------------------------------------
# 계약 6: 기존 0/0 비활성·포트폴리오 오류 계약 유지
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("entry", [_execute, _evaluate], ids=["execute", "evaluate"])
def test_disabled_thresholds_skip_portfolio_and_bot_holdings(
    monkeypatch: pytest.MonkeyPatch,
    entry: Any,
) -> None:
    broker = _FakeBroker(accounts=[_account("BTC", "1", "0")], prices={})
    env = _Env(monkeypatch)
    env.use_broker(broker)
    db = _FakeDb(configs=_thresholds("0", "0"), bot_rows=[], holdings_error=RuntimeError("x"))

    result = entry(db)

    assert result.status is RiskCheckStatus.DISABLED
    assert result.allows_new_buy
    assert db.holdings_queries == 0
    assert broker.calls == []
    assert env.orders == []


@pytest.mark.parametrize("entry", [_execute, _evaluate], ids=["execute", "evaluate"])
def test_portfolio_error_is_unknown_even_if_bot_holdings_exist(
    monkeypatch: pytest.MonkeyPatch,
    entry: Any,
) -> None:
    env = _Env(monkeypatch)
    env.use_broker(
        _FakeBroker(
            accounts=[],
            prices={},
            accounts_error=UpbitAPIError(status_code=401, detail="unauthorized", error_name="invalid_access_key"),
        )
    )

    result = entry(_FakeDb(configs=_thresholds(), bot_rows=[("KRW-BTC", 1.0, 10_000.0)]))

    assert result.status is RiskCheckStatus.UNKNOWN
    assert any(reason.startswith("PORTFOLIO_ERROR:") for reason in result.reasons)
    assert env.orders == []
