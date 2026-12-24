from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from orbit.marketdata.candle import Candle


@dataclass(frozen=True, slots=True)
class Entry:
    # 장중 진입 — 가격이 시가 + breakout 에 닿으면 weight 까지 매수
    # 기준을 시가로부터의 거리로 둠: 시가는 장이 열릴 때 알 수 있지만 판단 재료(확정 봉)에는 없음
    breakout: Decimal
    weight: Decimal
    reason: str


@dataclass(frozen=True, slots=True)
class Exit:
    # 장중 매도 — stop 은 저가가 price 이하면 min(시가, price), limit 은 고가가 price 이상이면
    # max(시가, price) 에 체결된 것으로 봄 (갭으로 열리면 시가)
    kind: Literal["stop", "limit"]
    price: Decimal
    fraction: Decimal  # 보유 수량 중 팔 비율 — 1 = 전량
    reason: str


@dataclass(frozen=True, slots=True)
class Decision:
    target_weight: Decimal  # 시가에 맞출 코인 비중 0~1 — 금액은 장부·백테스터가 정함
    reason: str  # 대시보드에 그대로 보여줄 판단 근거
    entry: Entry | None = None
    reference: Decimal | None = (
        None  # 판단 기준 가격 (이동평균 등) — 화면이 현재가와의 차이를 보여줌
    )
    # 판단 재료가 모자라 규칙을 적용하지 못함 — 백테스트는 현금으로 두지만 신호 화면은 "현금"과 구분
    enough_data: bool = True
    # 시가에 비중을 맞추지 않고 그대로 둠 — 절반 판 뒤 매일 50% 로 되맞추는 매매를 막음
    # 이때 target_weight 는 현재 비중 표시용
    keep: bool = False
    # (lo, hi) — 시가가 lo < 시가 ≤ hi 일 때만 target_weight 로 맞춤
    open_range: tuple[Decimal, Decimal] | None = None
    # 적힌 순서대로 봐서 처음 걸린 하나만 체결 — 일봉으로는 장중 순서를 모르므로 불리한 쪽을 앞에 둠
    exits: tuple[Exit, ...] = ()


# 확정된 봉만 받음 — 마지막 원소가 판단 시점의 가장 최근 확정 봉
Strategy = Callable[[Sequence[Candle]], Decision]
