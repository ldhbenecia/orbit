import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from orbit.backtest.validate import (
    check_rules,
    latest_checks,
    periods,
    save_checks,
    specs_for,
    warmup_for,
)
from tests.backtest.test_engine import candles


def test_변동성_돌파는_코인만_추세선_돌파는_미국_주식만() -> None:
    assert "vb-0.5" in specs_for("KRW-BTC") and "ma-120" in specs_for("KRW-BTC")
    assert not any(s.startswith("vb") for s in specs_for("US-QQQ"))
    assert specs_for("US-QQQ")[0] == "hold"
    assert "mom-365" in specs_for("KRW-BTC") and "mom-252" in specs_for("US-QQQ")
    assert {"tl-3", "tl-5", "tl-8"} <= set(specs_for("US-QQQ"))
    assert not any(s.startswith("tl") for m in ("KRW-BTC", "KRX-100000") for s in specs_for(m))


def test_평가는_모든_규칙이_판단할_수_있는_날부터() -> None:
    # 이동평균 240 은 240봉, 모멘텀 365 는 365봉 전 종가가 필요 → 366
    assert warmup_for(["hold", "ma-240", "mom-365", "vb-0.5"]) == 366
    assert warmup_for(["hold", "ma-240", "mom-63"]) == 240
    # 추세선 돌파: 고점 둘 확정 3 × 8 + 2 = 26봉, 폭이 작으면 거래량 평균 20봉 + 돌파 봉
    assert warmup_for(["ma-5", "tl-8"]) == 26
    assert warmup_for(["ma-5", "tl-3"]) == 21


def test_평가는_가장_긴_이동평균을_계산할_수_있는_날부터_두_기간으로_나눔() -> None:
    history = candles([(100, 100)] * 21)

    whole, first, second = periods(history, warmup=10)

    assert whole[0] == history[11].start and whole[1] == history[-1].start
    assert first[0] == whole[0] and second[1] == whole[1]
    assert first[1] < second[0]


def test_기간별로_기준가_수익과_낙폭을_따로_셈() -> None:
    # 앞 절반은 100 → 200 으로 오르고, 뒤 절반은 200 → 100 으로 내림
    up = [(100 + i * 10, 100 + (i + 1) * 10) for i in range(10)]
    down = [(200 - i * 10, 200 - (i + 1) * 10) for i in range(10)]
    history = candles([(100, 100)] * 3 + up + down)

    rows = {
        (r.strategy, r.period): r for r in check_rules("KRW-BTC", history, ["hold"], warmup=2).rows
    }

    assert rows[("hold", "first")].cagr > 0
    assert rows[("hold", "second")].cagr < 0
    assert rows[("hold", "second")].mdd < Decimal("-0.4")
    # 단순 보유는 평가 시작 전(판단 준비 기간)에 산 것 — 평가 구간 안의 거래는 없음
    assert rows[("hold", "all")].trades == 0


def test_가장_최근_검증_묶음만_돌려줌(tmp_path: Path) -> None:
    history = candles([(100, 100)] * 3 + [(100 + i, 101 + i) for i in range(20)])
    rows = check_rules("KRW-BTC", history, ["hold"], warmup=2).rows
    conn = sqlite3.connect(tmp_path / "orbit.sqlite")

    save_checks(conn, "KRW-BTC", rows, datetime(2026, 10, 1, tzinfo=UTC), "old")
    save_checks(conn, "KRW-BTC", rows[:1], datetime(2026, 10, 4, tzinfo=UTC), "new")
    saved = latest_checks(conn, "KRW-BTC")

    assert saved is not None and saved.code_version == "new"
    assert len(saved.rows) == 1 and saved.rows[0].cagr == round(rows[0].cagr, 6)
    assert latest_checks(conn, "US-QQQ") is None


def test_보유_외_규칙은_전체_기간에_보유보다_나은_게_우연이_아닐_확률이_붙음(
    tmp_path: Path,
) -> None:
    prices = (
        [(100, 100)] * 3
        + [(100 + i, 101 + i) for i in range(30)]
        + [(130 - i, 129 - i) for i in range(30)]
    )
    history = candles(prices)
    rows = check_rules("KRW-BTC", history, ["hold", "ma-2", "ma-3"], warmup=3).rows
    by = {(r.strategy, r.period): r for r in rows}

    assert by[("hold", "all")].edge_prob is None
    assert by[("ma-2", "first")].edge_prob is None
    prob = by[("ma-2", "all")].edge_prob
    assert prob is not None and Decimal(0) <= prob <= Decimal(1)

    conn = sqlite3.connect(tmp_path / "orbit.sqlite")
    save_checks(conn, "KRW-BTC", rows, datetime(2026, 10, 1, tzinfo=UTC), "v")
    saved = latest_checks(conn, "KRW-BTC")
    assert saved is not None
    loaded = {(r.strategy, r.period): r for r in saved.rows}
    assert loaded[("ma-2", "all")].edge_prob == round(prob, 6)
    assert loaded[("ma-2", "all")].sharpe == round(by[("ma-2", "all")].sharpe, 6)


def test_워크포워드는_값이_여럿인_계열만_해마다_고른_값과_같은_기간_보유를_함께_저장(
    tmp_path: Path,
) -> None:
    # 5년 남짓 오르내리는 가격 — 3년 훈련 뒤 시험 2~3번
    prices = [(100 + (i * 37) % 50, 100 + (i * 41) % 50) for i in range(5 * 365 + 40)]
    history = candles(prices)
    specs = ["hold", "ma-2", "ma-3", "mom-2", "mom-3", "vb-0.5"]
    run = check_rules("KRW-BTC", history, specs, warmup=4)
    wf = {r.strategy: r for r in run.rows if r.strategy.startswith("wf-")}

    # 변동성 돌파는 값이 하나라 고를 게 없음 — 워크포워드 없음
    assert set(run.picks) == {"ma", "mom"}
    assert set(wf) == {"wf-ma", "wf-mom", "wf-hold"}
    assert all(p.spec in ("ma-2", "ma-3") for p in run.picks["ma"])
    # 비교 기준(보유)은 규칙과 같은 기간
    assert (wf["wf-hold"].start, wf["wf-hold"].end) == (wf["wf-ma"].start, wf["wf-ma"].end)

    conn = sqlite3.connect(tmp_path / "orbit.sqlite")
    save_checks(conn, "KRW-BTC", run.rows, datetime(2026, 10, 1, tzinfo=UTC), "v", run.picks)
    saved = latest_checks(conn, "KRW-BTC")

    assert saved is not None
    assert [p.spec for p in saved.picks["ma"]] == [p.spec for p in run.picks["ma"]]
    assert {r.strategy for r in saved.rows} >= set(wf)
