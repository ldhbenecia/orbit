import logging
import sqlite3
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal

import httpx
from fastapi import FastAPI, Query
from pydantic import BaseModel

from orbit.backtest.runs import latest_runs, load_trades
from orbit.backtest.validate import latest_checks
from orbit.dca.payday import WINDOW_MONTHS, RuleName, Spend, compare
from orbit.dca.plan import next_payday, run_dca
from orbit.estimate.live import NextOpenView
from orbit.fundamentals.metrics import Fundamentals, Position, fundamentals
from orbit.fundamentals.snapshot import Snapshot
from orbit.fundamentals.store import load_snapshots
from orbit.indicators.moving_average import sma
from orbit.ledger.book import Ledger
from orbit.marketdata.aggregate import Interval, aggregate
from orbit.marketdata.candle import Candle
from orbit.marketdata.instruments import COIN_MARKETS, COINS, SEOUL, Universe
from orbit.marketdata.names import load_names
from orbit.marketdata.store import CandleStore
from orbit.marketdata.toss_rules import us_fee
from orbit.marketdata.upbit_ticker import Ticker
from orbit.signals.gap_events import GapEvent, gap_ups
from orbit.signals.today import STOCK_SIGNAL_STRATEGIES, Stance, is_upbit_market, today_signals
from orbit.signals.trend_template import (
    RS_MIN_PEERS,
    YEAR_BARS,
    Check,
    strength_ranks,
    trend_template,
    year_return,
)
from orbit.strategies.registry import build_strategy


class MarketOut(BaseModel):
    market: str  # 저장·API 키 (KRW-·US-·KRX-)
    name: str  # 토스 표시 이름 — 아직 못 받았으면 종목코드
    group: Literal["coin", "stock"]
    currency: Literal["KRW", "USD"]
    dashboard: bool  # 맨 위 타일
    dca: bool = False  # 매달 적립 — 적립식 분석
    next_open: bool = False  # 다음 개장 추정 대상
    sector: str | None = None  # 관심 종목 분야


class TrendOut(BaseModel):
    window: int  # 이동평균 기간 (거래일)
    above: bool  # 이동평균 규칙이 보유 쪽 — 신호와 같은 규칙 함수


class PositionOut(BaseModel):
    low: Decimal
    high: Decimal
    percentile: Decimal  # 과거 월말 값 중 지금 이하인 비율 0~1 — 낮을수록 과거보다 싸게 매겨짐
    months: int


class FundamentalsOut(BaseModel):
    # SEC 공시 기반 — 사실만, 싸다·비싸다 판단은 내지 않음
    as_of: date  # 가격 기준일
    period_end: date  # 재무 기준 (분기·연도 끝)
    filed: date  # 공시일
    per: Decimal | None  # 적자면 없음
    pbr: Decimal | None  # 자본이 0 이하면 없음
    roe: Decimal | None
    fcf_yield: Decimal | None
    revenue_growth: Decimal | None
    loss: bool  # 최근 4분기 적자 — PER 이 빈 이유 구분
    per_5y: PositionOut | None  # 지난 5년 월말 PER 중 지금 위치 — 3년 미만이면 없음
    pbr_5y: PositionOut | None


def _position_out(p: Position | None) -> PositionOut | None:
    if p is None:
        return None
    return PositionOut(low=p.low, high=p.high, percentile=p.percentile, months=p.months)


def _fundamentals_out(f: Fundamentals) -> FundamentalsOut:
    return FundamentalsOut(
        as_of=f.as_of,
        period_end=f.period_end,
        filed=f.filed,
        per=f.now.per,
        pbr=f.now.pbr,
        roe=f.now.roe,
        fcf_yield=f.now.fcf_yield,
        revenue_growth=f.now.revenue_growth,
        loss=f.now.loss,
        per_5y=_position_out(f.per_5y),
        pbr_5y=_position_out(f.pbr_5y),
    )


class TemplateCheckOut(BaseModel):
    check: Check
    passed: bool | None  # 상대강도는 비교 종목이 적으면 모름


class TrendTemplateOut(BaseModel):
    # 미너비니 추세 템플릿 — 사라는 신호가 아니라 지금 상승 추세 조건을 몇 개 갖췄는지
    as_of: datetime  # 마지막 확정 봉
    passed: int
    known: int  # 판단한 조건 수 (상대강도를 모르면 7)
    checks: list[TemplateCheckOut]
    peers: int  # 상대강도 비교 종목 수 (등록한 미국 종목 중 1년치 일봉이 있는 것)
    peers_min: int  # 이보다 적으면 상대강도는 모름


class GapEventOut(BaseModel):
    day: date  # 갭 상승한 날 (거래소 날짜)
    gap: Decimal  # 시가 ÷ 전날 종가 − 1
    volume_multiple: Decimal  # 거래량 ÷ 직전 50일 평균
    day_return: Decimal
    prior: Decimal | None  # 직전 약 6개월 수익
    after: Decimal | None  # 그 뒤 약 1개월 수익 — 아직 안 지났으면 없음
    filed_near: (
        date | None
    )  # 갭 직후(3일 전~35일 뒤) 첫 분기·연간 보고서 공시일 (SEC) — 실적 무렵인지


class GapEventsOut(BaseModel):
    # 크게 갭 상승하고 거래량이 터진 날의 기록 — 사라는 신호가 아니라 지나간 사실
    as_of: datetime
    events: list[GapEventOut]  # 최근 순, 최대 GAP_EVENTS_SHOWN 개
    total: int  # 전체 기간 개수


class WatchRowOut(BaseModel):
    market: str
    sector: str
    currency: Literal["KRW", "USD"]
    as_of: date | None = None  # 마지막 확정 봉 — 일봉이 없으면 이하 모두 없음
    close: Decimal | None = None
    change: Decimal | None = None  # 전일 종가 대비
    return_1y: Decimal | None = None  # 약 1년(252거래일) 전 종가 대비
    from_high: Decimal | None = None  # 최근 52주 최고 종가 대비 (0 이하)
    trend: list[TrendOut] = []
    fundamentals: FundamentalsOut | None = None  # 미국 기업만 — ETF·해외 공시 기업은 없음
    template: TrendTemplateOut | None = None  # 1년치 일봉이 없으면 없음
    recent_gap: GapEventOut | None = None  # 최근 약 1개월(20거래일) 안의 갭 상승 — 미국 종목만


class CandleOut(BaseModel):
    start: datetime  # 봉 시작 시각, UTC
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


class CandlesSummaryOut(BaseModel):
    first: datetime  # 첫 일봉, UTC
    last: datetime
    count: int  # 일봉 개수


class SignalOut(BaseModel):
    strategy: str
    status: str
    stance: Stance
    reason: str
    days: int | None
    trigger: Decimal | None
    close: Decimal  # 판단에 쓴 마지막 확정 봉 종가
    reference: Decimal | None  # 판단 기준 가격 (이동평균 등)


class SignalsOut(BaseModel):
    as_of: datetime  # 판단에 쓴 마지막 확정 봉, UTC
    price: Decimal | None  # 현재가 — 시세를 못 받으면 없음
    signals: list[SignalOut]


class RunOut(BaseModel):
    id: int
    strategy: str
    created_at: datetime
    code_version: str
    start: datetime
    end: datetime
    cagr: Decimal
    mdd: Decimal
    trades: int


class TradeOut(BaseModel):
    # 차트 매수·매도 표시용 — 백테스트 매매와 이후 장부 체결이 같은 모양
    day: datetime  # 체결일 봉 시작, UTC
    side: Literal["buy", "sell"]
    qty: Decimal
    price: Decimal
    reason: str


class PricePositionOut(BaseModel):
    window: int  # 거래일
    average: Decimal
    gap: Decimal  # 종가 ÷ 평균 − 1


class DcaOut(BaseModel):
    as_of: datetime  # 마지막 확정 봉
    close: Decimal
    next_payday: date
    days_until: int  # 한국 날짜 기준 다음 적립일까지 남은 날
    holidays_checked: bool  # 장 캘린더로 공휴일까지 확인했는지 — 아니면 주말만 피함
    positions: list[PricePositionOut]
    monthly: Decimal  # 백테스트 예시 금액 (개인 금액 아님)
    first_buy: datetime | None
    months: int
    invested: Decimal
    final_value: Decimal
    return_on_invested: Decimal
    worst_vs_invested: Decimal
    average_cost: Decimal | None  # 산 금액 ÷ 산 수량


class PaydayRuleOut(BaseModel):
    rule: RuleName
    invested: Decimal
    final_value: Decimal  # 마지막 종가 평가액 + 남은 현금
    return_on_invested: Decimal
    worst_vs_invested: Decimal
    buys: int  # 실제로 산 달 수
    cash: Decimal  # 아직 안 쓴 돈
    # 5년 구간 중 단순 적립보다 평가액이 컸던 비율 — 단순 적립 자신, 5년 미만이면 없음
    beat_plain: Decimal | None
    next_spend: Spend  # 마지막 확정 봉 기준 다음 월급날에 할 일
    next_reason: str


class PaydayOut(BaseModel):
    # 미국 주식 월급날 규칙 비교 — 과거 데이터에서 이랬다는 것, 앞으로가 아님
    as_of: datetime  # 마지막 확정 봉
    start: datetime  # 비교한 첫 월급날 (52주·200일을 셀 수 있게 1년 뒤부터)
    monthly: Decimal  # 예시 금액 (개인 금액 아님)
    windows: int  # 5년 구간 수
    window_months: int
    rules: list[PaydayRuleOut]


class NextOpenLegOut(BaseModel):
    symbol: str
    name: str
    weight: Decimal  # 순자산 대비 비중 0~1
    change: Decimal  # 한국 종가 이후 미국 등락 (달러 기준)


class NextOpenOut(BaseModel):
    state: Literal["ready", "kr_open"]  # 한국장 중에는 종가가 없어 계산하지 않음
    next_open_day: date
    kr_close_day: date | None
    kr_close: Decimal | None
    estimate: Decimal | None  # 다음 개장 추정가 — 원 미만 포함 계산값
    change: Decimal | None  # 추정가 ÷ 한국 종가 − 1
    basket_change: Decimal | None  # 달러 자산 가중 등락
    fx_change: Decimal | None  # 한국 종가 시점 대비 원/달러
    fx_reference: Decimal | None
    fx_latest: Decimal | None
    us_reference_day: date | None  # 한국 종가에 반영된 미국 거래일
    us_latest_day: date | None  # 지금까지 끝난 최근 미국 거래일
    us_pending: bool  # 다음 개장 전에 끝날 미국장이 남음
    coverage: Decimal  # 시세를 반영한 비중 (현금 포함)
    basis: Literal["proxy", "holdings"]  # 같은 지수 미국 ETF 로 근사 / 구성 종목으로 계산
    legs: list[NextOpenLegOut]
    nav_day: date | None  # 운용사가 올린 최신 기준가의 날짜
    nav: Decimal | None  # 기준가 (1주당 순자산가치)
    nav_estimate: Decimal | None  # 한국 종가와 같은 날 기준가에서 출발한 추정


class RuleCheckOut(BaseModel):
    strategy: str
    period: Literal["all", "first", "second"]  # 평가 전체 / 앞 절반 / 뒤 절반
    start: datetime
    end: datetime
    cagr: Decimal
    mdd: Decimal
    trades: int
    fee_ratio: Decimal  # 기간 수수료·슬리피지 ÷ 기간 시작 평가액
    sharpe: Decimal  # 연환산 샤프 비율
    edge_prob: (
        Decimal | None
    )  # 전체 기간 — 시험 횟수를 감안해도 샤프가 보유보다 높은 게 우연이 아닐 확률


class WalkPickOut(BaseModel):
    start: datetime  # 써 본 첫날
    end: datetime
    spec: str  # 직전 3년 수익이 가장 컸던 값


class WalkOut(BaseModel):
    # 워크포워드 — 해마다 직전 3년으로 고른 값을 다음 1년 써 봄. 요약은 rows 의 wf-계열·wf-hold
    family: str  # ma · mom · vb · tl
    picks: list[WalkPickOut]


class RuleChecksOut(BaseModel):
    created_at: datetime
    code_version: str
    rows: list[
        RuleCheckOut
    ]  # 규칙·기간별 + 워크포워드 요약 (strategy 가 wf-ma · wf-mom · wf-vb · wf-tl · wf-hold)
    walk: list[WalkOut] = []


class WalletFillOut(BaseModel):
    at: datetime  # 기록 시각, UTC
    side: Literal["buy", "sell"]
    qty: Decimal
    price: Decimal
    fee: Decimal
    reason: str  # 그날 판단 근거


class WalletSlotOut(BaseModel):
    slot: str  # 규칙 칸 (종목:규칙)
    market: str
    strategy: str
    budget: Decimal  # 배정 예산 (원)
    cash: Decimal
    qty: Decimal  # 엔진이 산 수량
    cost: Decimal  # 보유분 매수 원가 (수수료 포함)
    realized: Decimal  # 실현 손익
    close: Decimal | None  # 평가에 쓴 마지막 확정 종가
    value: Decimal  # 현금 + 보유 × 종가
    fills: list[WalletFillOut]


class WalletOut(BaseModel):
    mode: Literal["dry-run"]  # 실주문 없음 — 장부에만 기록
    slots: list[WalletSlotOut]


log = logging.getLogger(__name__)

DCA_EXAMPLE_MONTHLY = Decimal(1_000_000)
POSITION_WINDOWS = (60, 120)
PAYDAY_EXAMPLE_MONTHLY = Decimal(1_000)  # 달러 — 예시 금액
GAP_EVENTS_SHOWN = 8
# 실적 보도자료 뒤 분기 보고서가 나오기까지 대개 몇 주 — 보고서가 갭보다 조금 먼저일 수도 있음
FILING_BEFORE = timedelta(days=3)
FILING_AFTER = timedelta(days=35)
# 관심 종목 추세 점 — 주식 신호 규칙 중 이동평균만 그대로, 신호를 바꾸면 같이 바뀌게
TREND_RULES = [
    (int(spec.split("-")[1]), build_strategy(spec)[0])
    for spec in STOCK_SIGNAL_STRATEGIES
    if spec.startswith("ma-")
]


def _weekday_only(day: date) -> date:
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def _no_ticker(market: str) -> Ticker | None:
    return None


NO_STOCKS = Universe()  # 종목 설정이 없으면 코인만


def create_app(
    connect: Callable[[], sqlite3.Connection],
    get_ticker: Callable[[str], Ticker | None] = _no_ticker,
    kr_trading_day_for: Callable[[date], date] | None = None,
    today: Callable[[], date] = lambda: datetime.now(SEOUL).date(),
    next_open: Callable[[str], NextOpenView] | None = None,
    universe: Universe = NO_STOCKS,
) -> FastAPI:
    warm_markets = COIN_MARKETS + universe.markets
    # 전 기간 일봉을 Decimal 로 바꾸는 게 요청 비용 대부분 — DB 가 그대로면 읽어 둔 걸 씀
    cache: dict[str, tuple[tuple[int, int | None], list[Candle]]] = {}

    def load_candles(market: str) -> list[Candle]:
        # sqlite 연결은 만든 스레드에서만 쓸 수 있음 — 의존성으로 열면 FastAPI 가
        # 의존성과 핸들러를 다른 작업 스레드에서 돌릴 수 있어 동시 요청 시 깨짐
        conn = connect()
        try:
            store = CandleStore(conn)
            version = store.version(market)
            cached = cache.get(market)
            if cached is None or cached[0] != version:
                cached = (version, store.load(market))
                cache[market] = cached
            return list(cached[1])
        finally:
            conn.close()

    def snapshots_for(market: str) -> list[Snapshot]:
        conn = connect()
        try:
            return load_snapshots(conn, market)
        finally:
            conn.close()

    def fundamentals_from(snaps: list[Snapshot], candles: list[Candle]) -> FundamentalsOut | None:
        found = fundamentals(snaps, candles)
        return _fundamentals_out(found) if found else None

    def stock_returns() -> dict[str, Decimal]:
        # 상대강도 비교 대상 — 등록한 미국 종목(ETF 포함) 중 1년치 일봉이 있고 마지막 거래일이 같음
        # 국내 종목은 원화 수익(환율 포함)·다른 거래일이라, 일봉이 끊긴 종목은 다른 1년이라 뺌
        loaded = {
            i.market: load_candles(i.market) for i in universe.instruments if i.currency == "USD"
        }
        dated = {m: c for m, c in loaded.items() if len(c) > YEAR_BARS}
        latest = max((c[-1].start for c in dated.values()), default=None)
        return {
            m: r
            for m, c in dated.items()
            if c[-1].start == latest and (r := year_return(c)) is not None
        }

    def template_out(
        candles: list[Candle], strength: Decimal | None, peers: int
    ) -> TrendTemplateOut | None:
        result = trend_template(candles, strength)
        if result is None:
            return None
        known = [v for v in result.values() if v is not None]
        return TrendTemplateOut(
            as_of=candles[-1].start,
            passed=sum(known),
            known=len(known),
            checks=[TemplateCheckOut(check=c, passed=v) for c, v in result.items()],
            peers=peers,
            peers_min=RS_MIN_PEERS,
        )

    def gap_events(snaps: list[Snapshot], candles: list[Candle]) -> list[GapEventOut]:
        filed = sorted(snap.filed for snap in snaps)

        def out(e: GapEvent) -> GapEventOut:
            # 실적 보도자료가 먼저, 보고서는 그 뒤 — 갭 직후 첫 공시 (며칠 앞서 낸 것까지)
            near = next(
                (d for d in filed if e.day - FILING_BEFORE <= d <= e.day + FILING_AFTER), None
            )
            return GapEventOut(
                day=e.day,
                gap=e.gap,
                volume_multiple=e.volume_multiple,
                day_return=e.day_return,
                prior=e.prior,
                after=e.after,
                filed_near=near,
            )

        return [out(e) for e in reversed(gap_ups(candles))]

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # 서버가 요청을 받기 시작한 뒤 백그라운드에서 — 첫 요청이 전 기간 일봉 변환을 기다리지 않게
        threading.Thread(
            target=lambda: [load_candles(m) for m in warm_markets], name="warm", daemon=True
        ).start()
        yield

    app = FastAPI(title="orbit", docs_url=None, redoc_url=None, lifespan=lifespan)

    @app.get("/markets")
    def markets() -> list[MarketOut]:
        # 종목 목록은 로컬 설정에서, 이름은 토스 종목 정보 캐시에서 (가상 데이터 DB 는 예시 이름)
        conn = connect()
        try:
            names = load_names(conn)
        finally:
            conn.close()
        out = [
            MarketOut(
                market=market,
                name=names[market].name if market in names else name,
                group="coin",
                currency="KRW",
                dashboard=True,
            )
            for market, name in COINS
        ]
        for instrument in universe.instruments:
            cached = names.get(instrument.market)
            out.append(
                MarketOut(
                    market=instrument.market,
                    name=cached.name if cached else instrument.symbol,
                    group="stock",
                    currency=instrument.currency,
                    dashboard=instrument.dashboard,
                    dca=instrument.dca,
                    next_open=instrument.next_open is not None,
                    sector=instrument.sector,
                )
            )
        return out

    @app.get("/watchlist")
    def watchlist() -> list[WatchRowOut]:
        # 관심 종목 — 사라·말라가 아니라 사실(가격 위치·추세)만
        rows = []
        returns = stock_returns()
        ranks = strength_ranks(returns)
        for instrument in universe.watchlist():
            assert instrument.sector is not None  # watchlist() 는 분야가 있는 종목만
            row = WatchRowOut(
                market=instrument.market, sector=instrument.sector, currency=instrument.currency
            )
            candles = load_candles(instrument.market)
            if len(candles) >= 2:
                last = candles[-1].close
                row.as_of = candles[-1].start.date()
                row.close = last
                row.change = last / candles[-2].close - 1
                row.return_1y = year_return(candles)
                row.from_high = last / max(c.close for c in candles[-YEAR_BARS:]) - 1
                # 대시보드 신호와 같은 규칙 — 일봉이 모자란 기간은 뺌
                for window, strategy in TREND_RULES:
                    decision = strategy(candles)
                    if decision.enough_data:
                        row.trend.append(TrendOut(window=window, above=decision.target_weight > 0))
            snaps = snapshots_for(instrument.market)
            row.fundamentals = fundamentals_from(snaps, candles)
            if instrument.currency == "USD":
                row.template = template_out(candles, ranks.get(instrument.market), len(returns))
                events = gap_events(snaps, candles)
                # 그 뒤 1개월(20거래일)이 아직 안 지난 것 = 최근
                if events and events[0].after is None:
                    row.recent_gap = events[0]
            rows.append(row)
        return rows

    @app.get("/gap-events")
    def gap_events_view(market: str) -> GapEventsOut | None:
        # 미국 종목만 — 분기 보고서 공시일(SEC)과 함께 보여줌
        instrument = universe.find(market)
        if instrument is None or instrument.currency != "USD":
            return None
        loaded = load_candles(market)
        if not loaded:
            return None
        events = gap_events(snapshots_for(market), loaded)
        return GapEventsOut(
            as_of=loaded[-1].start, events=events[:GAP_EVENTS_SHOWN], total=len(events)
        )

    @app.get("/trend-template")
    def trend_template_view(market: str) -> TrendTemplateOut | None:
        # 미국 종목만 — 상대강도를 다른 미국 종목과 비교 (코인·국내 종목 제외)
        instrument = universe.find(market)
        if instrument is None or instrument.currency != "USD":
            return None
        returns = stock_returns()
        ranks = strength_ranks(returns)
        return template_out(load_candles(market), ranks.get(market), len(returns))

    @app.get("/fundamentals")
    def fundamentals_view(market: str) -> FundamentalsOut | None:
        return fundamentals_from(snapshots_for(market), load_candles(market))

    @app.get("/candles")
    def candles(
        market: str = "KRW-BTC",
        interval: Interval = Interval.DAY,
        limit: int | None = Query(None, ge=1),  # 최근 N 개만 — 첫 화면은 일부만 보냄
    ) -> list[CandleOut]:
        bars = aggregate(load_candles(market), interval)
        if limit is not None:
            bars = bars[-limit:]
        return [
            CandleOut(
                start=c.start,
                open=c.open,
                high=c.high,
                low=c.low,
                close=c.close,
                volume=c.volume,
            )
            for c in bars
        ]

    @app.get("/candles/summary")
    def candles_summary(market: str = "KRW-BTC") -> CandlesSummaryOut | None:
        loaded = load_candles(market)
        if not loaded:
            return None
        return CandlesSummaryOut(first=loaded[0].start, last=loaded[-1].start, count=len(loaded))

    @app.get("/signals")
    def signals(market: str = "KRW-BTC") -> SignalsOut:
        loaded = load_candles(market)
        # 오늘 시가·현재가는 업비트 코인만 — 주식은 확정 일봉 기반 신호만
        ticker = get_ticker(market) if is_upbit_market(market) else None
        return SignalsOut(
            as_of=loaded[-1].start,
            price=ticker.price if ticker else None,
            signals=[
                SignalOut(
                    strategy=s.strategy,
                    status=s.status,
                    stance=s.stance,
                    reason=s.reason,
                    days=s.days,
                    trigger=s.trigger,
                    close=s.close,
                    reference=s.reference,
                )
                for s in today_signals(market, loaded, ticker)
            ],
        )

    @app.get("/dca")
    def dca(market: str) -> DcaOut | None:
        # 코어 ETF 적립식 분석 — 매달 25일(휴일이면 직전 영업일)에 산다고 봄
        loaded = load_candles(market)
        if not loaded:
            return None
        result = run_dca(loaded, DCA_EXAMPLE_MONTHLY)
        last = loaded[-1]
        closes = [c.close for c in loaded]
        positions = []
        for window in POSITION_WINDOWS:
            average = sma(closes[-window:], window)
            if average is not None:
                positions.append(
                    PricePositionOut(window=window, average=average, gap=last.close / average - 1)
                )
        now = today()
        payday, checked = next_payday(now, _weekday_only), False
        if kr_trading_day_for is not None:
            try:
                payday, checked = next_payday(now, kr_trading_day_for), True
            except httpx.HTTPError as error:
                # 허용 IP 가 바뀌는 등으로 장 캘린더를 못 받으면 주말만 피하고 미확인으로 표시
                log.warning("장 캘린더 조회 실패: %s", type(error).__name__)
        return DcaOut(
            as_of=last.start,
            close=last.close,
            next_payday=payday,
            days_until=(payday - now).days,
            holidays_checked=checked,
            positions=positions,
            monthly=DCA_EXAMPLE_MONTHLY,
            first_buy=result.buys[0].day if result.buys else None,
            months=int(result.invested / DCA_EXAMPLE_MONTHLY),  # 적립한 달 수 (못 산 달 포함)
            invested=result.invested,
            final_value=result.final_value,
            return_on_invested=result.final_value / result.invested - 1
            if result.invested
            else Decimal(0),
            worst_vs_invested=result.worst_vs_invested,
            average_cost=result.spent / result.qty if result.qty else None,
        )

    @app.get("/payday")
    def payday(market: str) -> PaydayOut | None:
        # 미국 주식만 — 토스 수수료(매수 0.1%)로 계산
        instrument = universe.find(market)
        if instrument is None or instrument.currency != "USD":
            return None
        loaded = load_candles(market)
        result = compare(loaded, PAYDAY_EXAMPLE_MONTHLY, lambda amount: us_fee(amount, "buy"))
        if result is None:
            return None
        return PaydayOut(
            as_of=loaded[-1].start,
            start=result.start,
            monthly=PAYDAY_EXAMPLE_MONTHLY,
            windows=result.windows,
            window_months=WINDOW_MONTHS,
            rules=[
                PaydayRuleOut(
                    rule=name,
                    invested=r.invested,
                    final_value=r.final_value,
                    return_on_invested=r.final_value / r.invested - 1,
                    worst_vs_invested=r.worst_vs_invested,
                    buys=r.buys,
                    cash=r.cash,
                    beat_plain=result.beat_plain.get(name),
                    next_spend=result.latest[name].spend,
                    next_reason=result.latest[name].reason,
                )
                for name, r in result.full.items()
            ],
        )

    @app.get("/next-open")
    def next_open_estimate(market: str) -> NextOpenOut | None:
        # 국내 상장 미국 ETF — 한국 종가 뒤 미국장·환율 변동으로 다음 개장가를 추정
        instrument = universe.find(market)
        if next_open is None or instrument is None or instrument.next_open is None:
            return None
        try:
            view = next_open(market)
        except httpx.HTTPError as error:
            # 허용 IP 가 바뀌었거나 운용사 화면이 바뀌면 실패 — 화면은 "계산 못 함"으로
            log.warning("다음 개장 추정 실패 %s: %s", market, type(error).__name__)
            return None
        r = view.result
        return NextOpenOut(
            state=view.state,
            next_open_day=view.next_open_day,
            kr_close_day=view.kr_close_day,
            kr_close=r.kr_close if r else None,
            estimate=r.estimate if r else None,
            change=r.change if r else None,
            basket_change=r.basket_change if r else None,
            fx_change=r.fx_change if r else None,
            fx_reference=view.fx_reference,
            fx_latest=view.fx_latest,
            us_reference_day=view.us_reference_day,
            us_latest_day=view.us_latest_day,
            us_pending=view.us_pending,
            coverage=view.coverage,
            basis=view.basis,
            legs=[
                NextOpenLegOut(
                    symbol=leg.symbol, name=leg.name, weight=leg.weight, change=leg.change
                )
                for leg in view.legs
            ],
            nav_day=view.nav_day,
            nav=view.nav,
            nav_estimate=view.nav_estimate,
        )

    @app.get("/rule-checks")
    def rule_checks(market: str) -> RuleChecksOut | None:
        # orbit validate 로 기록한 가장 최근 검증 — 없으면 비움
        conn = connect()
        try:
            saved = latest_checks(conn, market)
        finally:
            conn.close()
        if saved is None:
            return None
        return RuleChecksOut(
            created_at=saved.created_at,
            code_version=saved.code_version,
            rows=[
                RuleCheckOut(
                    strategy=r.strategy,
                    period=r.period,
                    start=r.start,
                    end=r.end,
                    cagr=r.cagr,
                    mdd=r.mdd,
                    trades=r.trades,
                    fee_ratio=r.fee_ratio,
                    sharpe=r.sharpe,
                    edge_prob=r.edge_prob,
                )
                for r in saved.rows
            ],
            walk=[
                WalkOut(
                    family=family,
                    picks=[WalkPickOut(start=p.start, end=p.end, spec=p.spec) for p in picks],
                )
                for family, picks in saved.picks.items()
            ],
        )

    @app.get("/wallet")
    def wallet() -> WalletOut:
        # 규칙대로 사고팔았다면의 가상 장부 — 계좌가 아니라 엔진 기록
        conn = connect()
        try:
            ledger = Ledger(conn, "dry-run")
            slots = []
            for slot, market in ledger.slots():
                state = ledger.state(slot, market)
                candles = load_candles(market)
                close = candles[-1].close if candles else None
                slots.append(
                    WalletSlotOut(
                        slot=slot,
                        market=market,
                        strategy=slot.split(":", 1)[1],
                        budget=state.budget,
                        cash=state.cash,
                        qty=state.qty,
                        cost=state.cost,
                        realized=state.realized,
                        close=close,
                        value=state.cash + state.qty * (close or Decimal(0)),
                        fills=[
                            WalletFillOut(
                                at=at,
                                side=fill.side,
                                qty=fill.qty,
                                price=fill.price,
                                fee=fill.fee,
                                reason=reason,
                            )
                            for at, fill, reason in ledger.recent_fills(slot)
                        ],
                    )
                )
        finally:
            conn.close()
        return WalletOut(mode="dry-run", slots=slots)

    @app.get("/backtests")
    def backtests(market: str = "KRW-BTC") -> list[RunOut]:
        conn = connect()
        try:
            runs = latest_runs(conn, market)
        finally:
            conn.close()
        return [
            RunOut(
                id=r.id,
                strategy=r.strategy,
                created_at=r.created_at,
                code_version=r.code_version,
                start=r.start,
                end=r.end,
                cagr=r.cagr,
                mdd=r.mdd,
                trades=r.trades,
            )
            for r in runs
        ]

    @app.get("/backtests/{run_id}/trades")
    def backtest_trades(run_id: int) -> list[TradeOut]:
        conn = connect()
        try:
            trades = load_trades(conn, run_id)
        finally:
            conn.close()
        return [
            TradeOut(day=t.day, side=t.side, qty=t.qty, price=t.price, reason=t.reason)
            for t in trades
        ]

    return app
