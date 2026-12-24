from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from orbit.backtest.configs import US_STOCK_CONFIG
from orbit.backtest.engine import BacktestConfig, Funding, Trade, run_backtest
from orbit.marketdata.candle import Candle
from orbit.strategies.base import Decision, Exit, Strategy

D0 = datetime(2024, 1, 1, tzinfo=UTC)
FREE = BacktestConfig(
    fee_rate=Decimal(0),
    slippage_rate=Decimal(0),
    min_order=Decimal(1),
    qty_step=Decimal(1),
    round_price=lambda price, up: price,
)
ONE, HALF = Decimal(1), Decimal("0.5")
BUY = Decision(ONE, "매수")


def bars(rows: list[tuple[int, int, int, int]], start: datetime = D0) -> list[Candle]:
    # (시, 고, 저, 종)
    return [
        Candle(
            "US-AAA",
            start + timedelta(days=i),
            Decimal(o),
            Decimal(h),
            Decimal(low),
            Decimal(c),
            Decimal(1),
        )
        for i, (o, h, low, c) in enumerate(rows)
    ]


def script(*decisions: Decision) -> Strategy:
    # i 번째 봉을 앞둔 판단을 차례로 — 끝나면 마지막 판단을 반복
    def decide(history: Sequence[Candle]) -> Decision:
        return decisions[min(len(history), len(decisions)) - 1]

    return decide


def stop(price: int, fraction: Decimal = ONE) -> Exit:
    return Exit("stop", Decimal(price), fraction, "손절")


def limit(price: int, fraction: Decimal = ONE) -> Exit:
    return Exit("limit", Decimal(price), fraction, "익절")


def lump(amount: int) -> Funding:
    return Funding(Decimal(amount), Decimal(0))


def brief(trades: list[Trade]) -> list[tuple[object, ...]]:
    return [((t.day - D0).days, t.side, t.qty, t.price) for t in trades]


def test_그대로_두라는_판단이면_절반만_들고_있어도_시가에_비중을_맞추지_않음() -> None:
    prices = bars([(100, 100, 100, 100), (100, 100, 100, 100), (100, 120, 100, 110)])
    prices += bars([(130, 130, 130, 130), (60, 60, 60, 60)], D0 + timedelta(days=3))
    half = Decision(HALF, "절반 보유")

    kept = run_backtest(
        prices,
        script(
            BUY,
            Decision(ONE, "", keep=True, exits=(limit(120, HALF),)),
            Decision(HALF, "절반 보유", keep=True),
        ),
        lump(1000),
        FREE,
    )
    rebalanced = run_backtest(
        prices, script(BUY, Decision(ONE, "", exits=(limit(120, HALF),)), half), lump(1000), FREE
    )

    # 1000 ÷ 100 = 10주, 그 절반 5주만 팔고 끝
    assert brief(kept.trades) == [(1, "buy", 10, 100), (2, "sell", 5, 120)]
    # 같은 상황에서 keep 이 없으면 가격이 움직일 때마다 되맞춤
    assert len(rebalanced.trades) > 2


@pytest.mark.parametrize(("open_", "bought"), [(97, False), (98, True), (103, True), (104, False)])
def test_시가가_범위_안일_때만_매수(open_: int, bought: bool) -> None:
    # 97 < 시가 ≤ 103
    decision = Decision(ONE, "범위 매수", open_range=(Decimal(97), Decimal(103)))
    prices = bars([(100, 100, 100, 100), (open_, 110, 90, 100)])

    assert bool(run_backtest(prices, script(decision), lump(1000), FREE).trades) is bought


@pytest.mark.parametrize(
    ("exit_", "bar", "price"),
    [
        (stop(97), (100, 101, 97, 99), 97),  # 저가가 손절선과 같으면 닿은 것
        (stop(97), (100, 101, 98, 99), None),
        (stop(97), (95, 99, 94, 98), 95),  # 갭 하락 — 손절선이 아니라 시가
        (limit(106), (100, 106, 99, 104), 106),
        (limit(106), (100, 105, 99, 104), None),
        (limit(106), (109, 111, 108, 110), 109),  # 갭 상승 — 목표가보다 나은 시가
    ],
)
def test_장중_매도는_닿은_날만_갭이면_시가에(
    exit_: Exit, bar: tuple[int, int, int, int], price: int | None
) -> None:
    prices = bars([(100, 100, 100, 100), (100, 100, 100, 100), bar])
    result = run_backtest(
        prices, script(BUY, Decision(ONE, "", keep=True, exits=(exit_,))), lump(1000), FREE
    )

    expected = [] if price is None else [(2, "sell", 10, price)]
    assert brief(result.trades)[1:] == expected


def test_장중_매도는_앞에_적힌_것_하나만_체결() -> None:
    prices = bars([(100, 100, 100, 100), (100, 100, 100, 100), (100, 110, 90, 100)])
    exits = (stop(97), limit(106, HALF))

    result = run_backtest(
        prices, script(BUY, Decision(ONE, "", keep=True, exits=exits)), lump(1000), FREE
    )

    assert brief(result.trades)[1:] == [(2, "sell", 10, 97)]


def test_산_날에도_손절되고_보유분이_없으면_장중_매도는_아무것도_안_함() -> None:
    prices = bars([(100, 100, 100, 100), (100, 101, 90, 95), (95, 96, 80, 85)])
    decision = Decision(ONE, "매수", exits=(stop(97),))

    result = run_backtest(
        prices, script(decision, Decision(ONE, "", keep=True, exits=(stop(97),))), lump(1000), FREE
    )

    assert brief(result.trades) == [(1, "buy", 10, 100), (1, "sell", 10, 97)]
    assert result.records[-1].qty == 0


@pytest.mark.parametrize(("cash", "sold"), [(100, 0), (300, 1)])  # 1주의 절반 0.5 → 0, 3주 → 1
def test_절반_매도는_수량_단위로_내림해_1주면_팔지_않음(cash: int, sold: int) -> None:
    prices = bars([(100, 100, 100, 100), (100, 100, 100, 100), (100, 106, 100, 105)])
    result = run_backtest(
        prices,
        script(BUY, Decision(ONE, "", keep=True, exits=(limit(106, HALF),))),
        lump(cash),
        FREE,
    )

    assert sum(t.qty for t in result.trades if t.side == "sell") == sold


def test_장중_매도에도_슬리피지_호가_수수료가_붙음() -> None:
    prices = bars([(100, 100, 100, 100), (100, 100, 100, 100), (100, 101, 96, 99)])
    result = run_backtest(
        prices,
        script(BUY, Decision(ONE, "", keep=True, exits=(stop(97),))),
        lump(1000),
        US_STOCK_CONFIG,
    )

    # 매수가 100.05 → 1000 ÷ (100.05 × 1.001) = 9.98 → 9주
    # 매도가 97 × 0.9995 = 96.9515 → 센트 내림 96.95, 금액 872.55
    # 수수료 0.87 (0.1% 센트 미만 절사) + SEC fee 최소 0.02 (872.55 × 0.0000206 = 0.018 → 0.02)
    sell = result.trades[1]
    assert (sell.qty, sell.price, sell.fee) == (Decimal(9), Decimal("96.95"), Decimal("0.89"))


def test_입금과_장중_매도가_섞여도_현금은_입금_빼기_매수_비용_더하기_매도_대금() -> None:
    # 1/30 부터 40일 — 2월·3월 첫날 입금. 매수·그대로·절반 익절·손절·범위 밖을 돌려가며 섞음
    rows = [(100 + i % 9, 108 + i % 9, 93 + i % 6, 101 + i % 7) for i in range(40)]
    exits = (stop(95), limit(110, HALF))
    cycle = [
        Decision(ONE, "", open_range=(Decimal(90), Decimal(105)), exits=exits),
        Decision(ONE, "", keep=True, exits=exits),
        Decision(HALF, "", keep=True),
        Decision(HALF, ""),
        Decision(Decimal(0), ""),
    ]
    prices = bars(rows, datetime(2024, 1, 30, tzinfo=UTC))
    funding = Funding(Decimal(5000), Decimal(700))

    result = run_backtest(prices, lambda h: cycle[len(h) % 5], funding, US_STOCK_CONFIG)

    assert {t.reason for t in result.trades} >= {"손절", "익절"}
    for record in result.records:
        done = [t for t in result.trades if t.day <= record.day]
        bought = sum(t.qty * t.price + t.fee for t in done if t.side == "buy")
        sold = sum(t.qty * t.price - t.fee for t in done if t.side == "sell")
        assert record.cash == record.invested - bought + sold
        assert record.cash >= 0 and record.qty >= 0
    # 첫날 5000 + 700, 2월·3월 첫날 700 씩
    assert result.records[-1].invested == Decimal(7100)
