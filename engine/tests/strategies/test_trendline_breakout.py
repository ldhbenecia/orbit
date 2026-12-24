from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from orbit.backtest.engine import BacktestConfig, Funding, run_backtest
from orbit.marketdata.candle import Candle
from orbit.marketdata.demo import demo_candles
from orbit.strategies.registry import build_strategy

D0 = datetime(2024, 1, 1, tzinfo=UTC)
FREE = BacktestConfig(
    fee_rate=Decimal(0),
    slippage_rate=Decimal(0),
    min_order=Decimal(1),
    qty_step=Decimal(1),
    round_price=lambda price, up: price,
)

Row = tuple[str, str, str, str, int]  # 시, 고, 저, 종, 거래량
FLAT: Row = ("90", "91", "89", "90", 100)  # 고가·저가가 모두 같아 피벗이 되지 않음
BREAK: Row = ("98", "101", "97", "99", 151)

# 피벗 폭 2. 고점 (10, 110) → (20, 100) 이라 저항선은 봉마다 1 씩 내려옴: 선(24) = 100 − 4 = 96
# 저점 (16, 85) 는 지지선의 첫 점
BASE: list[Row] = [FLAT] * 24
BASE[10] = ("90", "110", "89", "90", 100)
BASE[16] = ("90", "91", "85", "90", 100)
BASE[20] = ("90", "100", "89", "90", 100)
SETUP = [*BASE, BREAK]  # 돌파 봉은 24, 손절선 = 저가 97
# 매수 100 → 목표 100 + 2 × (100 − 97) = 106
BOUGHT = [*SETUP, ("100", "102", "99", "101", 100)]


def bars(rows: list[Row]) -> list[Candle]:
    return [
        Candle(
            "US-AAA",
            D0 + timedelta(days=i),
            Decimal(o),
            Decimal(h),
            Decimal(low),
            Decimal(c),
            Decimal(v),
        )
        for i, (o, h, low, c, v) in enumerate(rows)
    ]


def trades(rows: list[Row]) -> list[tuple[int, str, str]]:
    result = run_backtest(
        bars(rows), build_strategy("tl-2")[0], Funding(Decimal(1000), Decimal(0)), FREE
    )
    return [((t.day - D0).days, t.side, str(t.price)) for t in result.trades]


def test_돌파를_확인하면_다음_시가_범위와_손절선을_정함() -> None:
    decision = build_strategy("tl-2")[0](bars(SETUP))

    assert decision.target_weight == 1 and not decision.keep
    assert decision.reference == 96
    # 상한 = min(99 × 1.03, 97 ÷ 0.92) = min(101.97, 105.43)
    assert decision.open_range == (Decimal(97), Decimal("101.97"))
    # 산 날에는 목표가 없이 손절만
    assert [(e.kind, e.price, e.fraction) for e in decision.exits] == [
        ("stop", Decimal(97), Decimal(1))
    ]
    assert all(text in decision.reason for text in ("$96.00", "$99.00", "$101.97", "$97.00"))


@pytest.mark.parametrize(
    ("bar", "enters"),
    [
        (BREAK, True),
        (("98", "101", "97", "99", 150), False),  # 평균 100 × 1.5 와 같으면 부족
        (("99", "101", "97", "99", 151), False),  # 시가 = 종가는 양봉이 아님
        (("100", "101", "97", "99", 151), False),  # 음봉
        (("95", "101", "94", "96", 151), False),  # 종가 = 선(24) = 96
        (("95", "101", "94", "96.01", 151), True),
    ],
)
def test_선을_넘고_양봉이고_거래량이_평균의_1_5배를_넘어야_돌파(bar: Row, enters: bool) -> None:
    decision = build_strategy("tl-2")[0](bars([*BASE, bar]))

    assert (decision.open_range is not None) is enters
    assert decision.target_weight == (1 if enters else 0)


def test_조건을_못_채우고_넘은_선으로는_다시_진입하지_않음() -> None:
    weak: Row = ("98", "101", "97", "99", 150)
    entry: Row = ("100", "101", "99", "100", 100)

    # 선(25) = 95 — 하루 늦게 처음 넘으면 진입, 전날 이미 넘었으면 소진
    assert trades([*BASE, FLAT, BREAK, entry]) == [(26, "buy", "100")]
    assert trades([*BASE, weak, BREAK, entry]) == []


def test_고점이_확정되기_전에_이미_넘은_선도_소진() -> None:
    rows = list(SETUP)
    rows[21] = ("90", "99.9", "89", "99.5", 100)  # 선(21) = 99 를 종가가 넘음, 고가는 100 아래

    assert build_strategy("tl-2")[0](bars(rows)).open_range is None


def test_새_고점으로_선이_바뀌면_다시_진입할_수_있음() -> None:
    weak: Row = ("98", "101", "97", "99", 150)
    new_high: Row = ("90", "99", "89", "90", 100)
    # 새 선 (24, 101) → (30, 99): 선(33) = 99 − 2 × 3 / 6 = 98 < 종가 99
    rows = [*BASE, weak, *[FLAT] * 5, new_high, FLAT, FLAT, ("98", "101", "97", "99", 999)]

    decision = build_strategy("tl-2")[0](bars(rows))

    assert decision.reference == 98
    assert decision.open_range is not None


def test_고점이_낮아지지_않으면_저항선이_없음() -> None:
    rows = list(BASE)
    rows[20] = ("90", "110", "89", "90", 100)

    decision = build_strategy("tl-2")[0](bars([*rows, ("98", "120", "97", "115", 999)]))

    assert decision.target_weight == 0
    assert "저항선 없음" in decision.reason


def test_피벗_고점은_뒤_봉이_다_끝나야_선에_쓰임() -> None:
    strategy = build_strategy("tl-2")[0]

    # 20번 봉의 고점은 22번 봉이 끝나야 확정
    assert strategy(bars(BASE[:22])).reference is None
    assert strategy(bars(BASE[:23])).reference == 98  # 선(22) = 100 − 2


@pytest.mark.parametrize(("spec", "needed"), [("tl-2", 21), ("tl-5", 21), ("tl-8", 26)])
def test_일봉이_모자라면_판단하지_않음(spec: str, needed: int) -> None:
    # 거래량 평균 20봉 + 돌파 봉 = 21, 고점 둘 확정까지 3N + 2 = 26 (N = 8)
    strategy = build_strategy(spec)[0]

    assert not strategy(bars([FLAT] * (needed - 1))).enough_data
    assert strategy(bars([FLAT] * needed)).enough_data


@pytest.mark.parametrize(
    ("low", "open_", "bought"),
    [
        ("97", "97", False),  # 손절선과 같은 시가
        ("97", "97.01", True),
        ("97", "101.97", True),  # 99 × 1.03
        ("97", "101.98", False),
        ("91.08", "99", True),  # 91.08 ÷ 0.92 = 99 — 손절선이 매수가보다 딱 8% 낮음
        ("91.08", "99.01", False),
    ],
)
def test_시가가_손절선_위_3퍼센트_갭과_8퍼센트_손절_이내일_때만_매수(
    low: str, open_: str, bought: bool
) -> None:
    rows = [*BASE, ("98", "101", low, "99", 151), (open_, "102", "97.005", "100", 100)]

    assert trades(rows) == ([(25, "buy", open_)] if bought else [])


def test_시가가_범위_밖이면_그_돌파는_버림() -> None:
    skipped: Row = ("103", "104", "99", "101", 100)

    assert trades([*SETUP, skipped, ("100", "101", "99", "100", 999)]) == []


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        ([("99", "101", "97", "100", 100)], [(26, "sell", "97")]),
        ([("95", "96", "94", "95", 100)], [(26, "sell", "95")]),  # 갭 하락은 시가
        ([("101", "106", "100", "105", 100)], [(26, "sell", "106")]),
        ([("108", "109", "107", "108", 100)], [(26, "sell", "108")]),  # 갭 상승은 시가
        # 같은 날 둘 다 닿으면 손절만 — 절반 익절 흔적 없음
        ([("101", "107", "97", "105", 100)], [(26, "sell", "97")]),
        # 익절한 날의 저가 99 는 올린 손절선 100 에 걸리지 않고, 다음 봉부터 걸림
        (
            [("101", "106", "99", "105", 100), ("104", "105", "100", "103", 100)],
            [(26, "sell", "106"), (27, "sell", "100")],
        ),
        # 절반 익절은 한 번만
        (
            [("101", "106", "100.5", "105", 100), ("105", "108", "104", "107", 100)],
            [(26, "sell", "106")],
        ),
    ],
)
def test_손절과_절반_익절(after: list[Row], expected: list[tuple[int, str, str]]) -> None:
    assert trades([*BOUGHT, *after]) == [(25, "buy", "100"), *expected]


def test_산_날에는_손절만_되고_목표가는_다음_날부터() -> None:
    stopped: Row = ("100", "110", "97", "105", 100)
    ran: Row = ("100", "110", "99", "105", 100)

    assert trades([*SETUP, stopped]) == [(25, "buy", "100"), (25, "sell", "97")]
    assert trades([*SETUP, ran, ("105", "107", "104", "106", 100)]) == [
        (25, "buy", "100"),
        (26, "sell", "106"),
    ]


def test_진입_뒤_절반_익절하고_지지선을_깨면_다음_시가에_나머지를_매도() -> None:
    rows: list[Row] = [
        *BOUGHT,
        ("101", "105", "100.5", "104", 100),
        ("104", "107", "103", "106", 100),  # 27: 목표 106 에 닿음 → 절반, 손절선 100
        ("106", "108", "104", "107", 100),
        ("107", "110", "105", "109", 100),
        ("109", "111", "107", "110", 100),
        ("108", "109", "105", "106", 100),
        ("106", "107", "101", "104", 100),  # 32: 저점 101 — 지지선 (16, 85) → (32, 101), 봉마다 +1
        ("104", "106", "103", "105", 100),
        ("105", "107", "104", "106", 100),  # 34: 저점 확정, 지지선 103
        ("106", "106", "102", "103", 100),  # 35: 종가 103 < 지지선 104
        ("102", "103", "101", "102", 100),
    ]
    result = run_backtest(
        bars(rows), build_strategy("tl-2")[0], Funding(Decimal(1000), Decimal(0)), FREE
    )

    # 1000 ÷ 100 = 10주 → 5주 × 106 + 5주 × 102 = 1040
    assert [((t.day - D0).days, t.side, t.qty, t.price) for t in result.trades] == [
        (25, "buy", Decimal(10), Decimal(100)),
        (27, "sell", Decimal(5), Decimal(106)),
        (36, "sell", Decimal(5), Decimal(102)),
    ]
    assert result.records[-1].cash == Decimal(1040)

    strategy = build_strategy("tl-2")[0]
    half = strategy(bars(rows[:28]))
    assert half.keep and half.target_weight == Decimal("0.5")
    assert [(e.kind, e.price) for e in half.exits] == [("stop", Decimal(100))]
    assert strategy(bars(rows[:36])).reference == 104


@pytest.mark.parametrize(
    ("first_low", "last_close", "sold"),
    [
        ("85", "100.5", True),  # 지지선 (16, 85) → (29, 98): 선(32) = 101
        ("85", "101", False),  # 종가 = 지지선이면 아직 깨지 않음
        ("89", "97.5", False),  # 돌파 전 저점이 없으면 지지선 없음
    ],
)
def test_절반_익절_전이어도_지지선을_깨면_전량_매도(
    first_low: str, last_close: str, sold: bool
) -> None:
    rows = [*BOUGHT, *_dip(last_close)]
    rows[16] = ("90", "91", first_low, "90", 100)

    expected = [(25, "buy", "100")] + ([(33, "sell", "101")] if sold else [])
    assert trades(rows) == expected


def test_저점이_낮아졌으면_지지선이_아님() -> None:
    # 앞 저점 99 → 뒤 저점 98. 두 점을 그냥 이으면 선(32) ≈ 97.9 라 종가 97.5 가 걸림
    rows = [*BOUGHT, *_dip("97.5")]
    rows[:9] = [("100", "101", "99.5", "100", 100)] * 9
    rows[5] = ("100", "101", "99", "100", 100)
    rows[16] = FLAT

    assert trades(rows) == [(25, "buy", "100")]


def _dip(last_close: str) -> list[Row]:
    # 29번 봉에 저점 98, 32번 봉의 종가만 바꿔 봄 — 목표 106 과 손절 97 에는 닿지 않음
    return [
        ("101", "104", "100", "103", 100),
        ("103", "105", "101", "104", 100),
        ("102", "103", "99", "101", 100),
        ("100", "102", "98", "101", 100),
        ("101", "103", "99.5", "102", 100),
        ("102", "103", "100", "101", 100),
        ("101", "102", "97.2", last_close, 100),
        ("101", "102", "100", "101", 100),
    ]


@pytest.mark.parametrize("cut", range(20, 34))
def test_뒤_봉을_바꿔도_그_전_거래는_그대로(cut: int) -> None:
    rows = [*BOUGHT, *_dip("100.5")]
    changed = rows[:cut] + [("500", "900", "1", "2", 9999)] * (len(rows) - cut)

    assert [t for t in trades(changed) if t[0] < cut] == [t for t in trades(rows) if t[0] < cut]


def test_이어_계산한_판단은_처음부터_계산한_판단과_같음() -> None:
    end = datetime(2019, 1, 1, tzinfo=UTC)
    a = demo_candles("US-AAA", datetime(2016, 1, 1, tzinfo=UTC), end)
    b = demo_candles("US-BBB", datetime(2016, 1, 1, tzinfo=UTC), end)
    # 앞은 a 와 같고 중간부터 b — 길이만 보고 이어 붙이면 틀림
    mixed = [*a[:150], *b[150:]]
    shared = build_strategy("tl-3")[0]
    seen = set()

    for i in range(1, len(a), 11):
        # 번갈아 넣기 · 연장 · 짧아짐 · 중간이 다름
        for history in (a[:i], b[:i], b[: i + 1], a[: i + 2], a[: i // 2], mixed[:i]):
            decision = shared(history)
            assert decision == build_strategy("tl-3")[0](history)
            seen.add((decision.target_weight, decision.keep))

    # 대기·매수·보유·절반 보유가 모두 나온 데이터인지
    assert seen >= {(0, False), (1, False), (1, True), (Decimal("0.5"), True)}


def test_전략이_따라간_포지션과_백테스트_보유분이_날마다_같음() -> None:
    history = demo_candles(
        "US-AAA", datetime(2016, 1, 1, tzinfo=UTC), datetime(2024, 1, 1, tzinfo=UTC)
    )
    config = BacktestConfig(
        fee_rate=Decimal(0),
        slippage_rate=Decimal(0),
        min_order=Decimal(0),
        qty_step=Decimal("1e-12"),
        round_price=lambda price, up: price,
    )
    strategy = build_strategy("tl-3")[0]
    result = run_backtest(history, strategy, Funding(Decimal(10_000), Decimal(0)), config)
    bought = {t.day: t.qty for t in result.trades if t.side == "buy"}

    held = half = 0
    last_buy = Decimal(0)
    for i, record in enumerate(result.records, start=2):
        last_buy = bought.get(record.day, last_buy)
        decision = build_strategy("tl-3")[0](history[:i]) if i % 7 == 0 else strategy(history[:i])
        if decision.keep:
            held += 1
            half += decision.target_weight == Decimal("0.5")
            assert abs(record.qty - last_buy * decision.target_weight) <= config.qty_step
        elif "지지선" in decision.reason:
            assert record.qty > 0
        else:
            assert record.qty == 0
    assert held > 0 and half > 0
