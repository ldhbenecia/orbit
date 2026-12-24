from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class Pivot:
    index: int  # 봉 순번 (거래일 수로 셈)
    price: Decimal


@dataclass(frozen=True, slots=True)
class Line:
    a: Pivot
    b: Pivot

    def at(self, index: int) -> Decimal:
        # 곱한 뒤 나눔 — 먼저 나누면 딱 떨어지는 값도 어긋나 "종가 = 선" 비교가 틀림
        rise = (self.b.price - self.a.price) * (index - self.b.index)
        return self.b.price + rise / (self.b.index - self.a.index)


def confirmed_high(highs: Sequence[Decimal], n: int) -> Pivot | None:
    # 앞뒤 n 봉보다 높은 봉은 뒤 n 봉이 끝나야 알 수 있음 — 마지막 봉에서 막 확정된 것만
    return _confirmed(highs, n, 1)


def confirmed_low(lows: Sequence[Decimal], n: int) -> Pivot | None:
    return _confirmed(lows, n, -1)


def _confirmed(values: Sequence[Decimal], n: int, sign: int) -> Pivot | None:
    index = len(values) - 1 - n
    if index < n:
        return None
    price = values[index]
    around = (*values[index - n : index], *values[index + 1 :])
    return Pivot(index, price) if all(sign * price > sign * v for v in around) else None
