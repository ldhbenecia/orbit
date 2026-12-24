from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from orbit.indicators.trendline import Line, Pivot, confirmed_high, confirmed_low
from orbit.marketdata.candle import Candle
from orbit.marketdata.price_format import format_price
from orbit.strategies.base import Decision, Exit, Strategy

# 결과를 보고 고르지 않은 고정값 — 바꿔 가며 맞추면 과거에만 맞는 규칙이 됨
VOLUME_DAYS = 20
VOLUME_RATIO = Decimal("1.5")
MAX_GAP = Decimal("1.03")  # 돌파 종가보다 3% 넘게 뛴 시가는 따라가지 않음
STOP_FLOOR = Decimal("0.92")  # 손절선이 매수가보다 8% 넘게 낮으면 사지 않음
TARGET_R = 2  # 절반 익절 목표 = 매수가 + 처음 손절 폭의 2배
HALF = Decimal("0.5")


def bars_needed(pivot: int) -> int:
    # 피벗 고점 둘은 N 봉보다 멀리 떨어짐 — 가장 이른 둘째 고점(순번 2N+1)이 확정되는 봉까지
    return max(3 * pivot + 2, VOLUME_DAYS + 1)


@dataclass(frozen=True, slots=True)
class _Breakout:
    index: int
    line: Decimal
    close: Decimal
    stop: Decimal
    max_open: Decimal
    volume_ratio: Decimal | None  # 직전 거래량이 모두 0 이면 없음


@dataclass(slots=True)
class _Position:
    breakout: int  # 돌파 봉 순번
    entry: Decimal
    stop: Decimal
    target: Decimal
    half_sold: bool = False
    broken: Decimal | None = None  # 종가가 깨고 내려간 지지선 값 — 다음 시가에 매도


class _Replay:
    # 매수가·손절선을 인자로 받지 않고 캔들만으로 다시 따라감 — 체결 여부가 시가·고가·저가로 정해짐
    def __init__(self, pivot: int) -> None:
        self.pivot = pivot
        self.candles: list[Candle] = []
        self.highs: list[Decimal] = []
        self.lows: list[Decimal] = []
        self.last_high: Pivot | None = None
        self.pivot_lows: list[Pivot] = []
        self.resistance: Line | None = None
        self.spent = False  # 종가가 한 번이라도 저항선을 넘음 — 새 고점이 생길 때까지 진입 없음
        self.missed: str | None = None  # 마지막 봉이 선을 넘었지만 못 채운 조건
        self.breakout: _Breakout | None = None  # 마지막 봉에서 확인된 돌파 — 다음 시가에 매수
        self.position: _Position | None = None

    def push(self, candle: Candle) -> None:
        self._fill(candle)
        self.candles.append(candle)
        self.highs.append(candle.high)
        self.lows.append(candle.low)
        self._update_lines()
        self._check_breakout()
        support = self.support()
        if self.position is not None and support is not None and candle.close < support:
            self.position.broken = support

    def _fill(self, candle: Candle) -> None:
        breakout, self.breakout = self.breakout, None
        if breakout is not None:
            if breakout.stop < candle.open <= breakout.max_open and candle.low > breakout.stop:
                risk = candle.open - breakout.stop
                self.position = _Position(
                    breakout=breakout.index,
                    entry=candle.open,
                    stop=breakout.stop,
                    target=candle.open + TARGET_R * risk,
                )
            return
        held = self.position
        if held is None:
            return
        if held.broken is not None or candle.low <= held.stop:
            self.position = None
        elif not held.half_sold and candle.high >= held.target:
            held.half_sold = True
            held.stop = held.entry

    def _update_lines(self) -> None:
        low = confirmed_low(self.lows, self.pivot)
        if low is not None:
            self.pivot_lows.append(low)
        high = confirmed_high(self.highs, self.pivot)
        if high is None:
            return
        previous, self.last_high = self.last_high, high
        if previous is None or high.price >= previous.price:
            self.resistance = None
            return
        line = self.resistance = Line(previous, high)
        # 고점이 확정되기를 기다리는 사이에 이미 넘은 선은 처음부터 소진
        waited = range(high.index + 1, len(self.candles) - 1)
        self.spent = any(self.candles[i].close > line.at(i) for i in waited)

    def _check_breakout(self) -> None:
        self.missed = None
        index = len(self.candles) - 1
        candle = self.candles[index]
        if self.resistance is None:
            return
        line = self.resistance.at(index)
        if self.spent or candle.close <= line:
            return
        self.spent = True
        if self.position is not None:
            return
        if candle.close <= candle.open:
            self.missed = "양봉이 아님"
            return
        volumes = [c.volume for c in self.candles[index - VOLUME_DAYS : index]]
        average = sum(volumes, Decimal(0)) / VOLUME_DAYS
        if len(volumes) < VOLUME_DAYS or candle.volume <= VOLUME_RATIO * average:
            self.missed = f"거래량이 {VOLUME_DAYS}일 평균의 {VOLUME_RATIO}배를 넘지 않음"
            return
        self.breakout = _Breakout(
            index=index,
            line=line,
            close=candle.close,
            stop=candle.low,
            max_open=min(candle.close * MAX_GAP, candle.low / STOP_FLOOR),
            volume_ratio=candle.volume / average if average else None,
        )

    def support(self) -> Decimal | None:
        # 돌파 봉까지의 마지막 저점과 그 뒤 새로 생긴 마지막 저점 — 저점이 높아졌을 때만 선
        if self.position is None or not self.pivot_lows:
            return None
        last = self.pivot_lows[-1]
        before = [p for p in self.pivot_lows if p.index <= self.position.breakout]
        if not before or last.index <= self.position.breakout or last.price <= before[-1].price:
            return None
        return Line(before[-1], last).at(len(self.candles) - 1)


def make_trendline_breakout(pivot: int) -> Strategy:
    # 백테스트는 봉을 하나씩 늘려 부름 — 매번 처음부터 따라가면 봉 수의 제곱만큼 걸려 이어서 계산
    # 직전 입력의 연장이 아니면 처음부터 — 결과는 항상 입력 캔들만으로 정해짐
    replay = _Replay(pivot)

    def decide(candles: Sequence[Candle]) -> Decision:
        nonlocal replay
        done = len(replay.candles)
        if list(candles[:done]) != replay.candles:
            replay, done = _Replay(pivot), 0
        for candle in candles[done:]:
            replay.push(candle)
        return _decision(replay)

    return decide


def _decision(replay: _Replay) -> Decision:
    if len(replay.candles) < bars_needed(replay.pivot):
        return Decision(Decimal(0), "추세선을 그리기엔 일봉 부족", enough_data=False)
    if replay.breakout is not None:
        return _buy(replay.candles[-1].market, replay.breakout)
    if replay.position is not None:
        return _hold(replay, replay.position)
    return _wait(replay)


def _buy(market: str, breakout: _Breakout) -> Decision:
    stop = format_price(market, breakout.stop)
    ratio = breakout.volume_ratio
    volume = "" if ratio is None else f" · 거래량 {VOLUME_DAYS}일 평균의 {ratio:.1f}배"
    return Decision(
        Decimal(1),
        f"저항선 {format_price(market, breakout.line)} 를 "
        f"종가 {format_price(market, breakout.close)} 로 돌파{volume} — 다음 시가가 "
        f"{stop} 보다 높고 {format_price(market, breakout.max_open)} 이하면 매수, 손절 {stop}",
        reference=breakout.line,
        open_range=(breakout.stop, breakout.max_open),
        # 산 날에는 목표가를 걸지 않음 — 매수가(시가)를 판단 시점에 알 수 없음
        exits=(_stop(market, breakout.stop),),
    )


def _hold(replay: _Replay, held: _Position) -> Decision:
    last = replay.candles[-1]
    market = last.market
    if held.broken is not None:
        return Decision(
            Decimal(0),
            f"종가 {format_price(market, last.close)} 가 지지선 "
            f"{format_price(market, held.broken)} 아래 — 다음 시가에 남은 물량 매도",
            reference=held.broken,
        )
    exits = [_stop(market, held.stop)]
    parts = [f"매수가 {format_price(market, held.entry)}"]
    if held.half_sold:
        parts.append(f"절반 익절함 · 손절 {format_price(market, held.stop)} (매수가로 올림)")
    else:
        target = format_price(market, held.target)
        parts.append(f"손절 {format_price(market, held.stop)} · 절반 익절 목표 {target}")
        exits.append(Exit("limit", held.target, HALF, f"목표가 {target} 에 닿아 절반 익절"))
    support = replay.support()
    if support is not None:
        parts.append(f"지지선 {format_price(market, support)}")
    return Decision(
        HALF if held.half_sold else Decimal(1),
        " · ".join(parts),
        reference=held.stop,
        keep=True,
        exits=tuple(exits),
    )


def _wait(replay: _Replay) -> Decision:
    if replay.resistance is None:
        return Decision(Decimal(0), "내려오는 저항선 없음 — 대기")
    last = replay.candles[-1]
    line = replay.resistance.at(len(replay.candles) - 1)
    resistance = f"저항선 {format_price(last.market, line)}"
    close = f"종가 {format_price(last.market, last.close)}"
    if replay.missed:
        reason = f"{resistance} 를 {close} 로 넘었지만 {replay.missed} — 이 선은 더 쓰지 않음"
    elif replay.spent:
        reason = f"{resistance} 는 이미 한 번 넘은 선 — 새 고점이 생길 때까지 대기"
    else:
        reason = f"{resistance} — {close} 가 위로 넘지 않아 대기"
    return Decision(Decimal(0), reason, reference=line)


def _stop(market: str, price: Decimal) -> Exit:
    return Exit("stop", price, Decimal(1), f"손절선 {format_price(market, price)} 에 닿아 매도")
