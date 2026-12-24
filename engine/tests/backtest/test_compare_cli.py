import logging
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from orbit.cli import main
from orbit.marketdata.candle import Candle
from orbit.marketdata.store import CandleStore


def test_센트_가격인_미국_종목도_달러와_토스_수수료로_비교(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "orbit.sqlite"
    price = Decimal("44.44")
    store = CandleStore.open(db)
    store.upsert(
        [
            Candle(
                "US-AAA", datetime(2024, 1, d, tzinfo=UTC), price, price, price, price, Decimal(1)
            )
            for d in (2, 3, 4)
        ],
        fetched_at=datetime(2024, 1, 5, tzinfo=UTC),
    )
    store.close()
    args = ["compare-strategies", "--market", "US-AAA", "--strategies", "hold,tl-5"]
    monkeypatch.setattr(sys, "argv", ["orbit", *args, "--initial", "1000", "--db", str(db)])
    caplog.set_level(logging.INFO)

    main()

    # 체결가 44.44 × 1.0005 = 44.46222 → 센트 올림 44.47, 1000 ÷ (44.47 × 1.001) = 22.46 → 22주
    # 수수료 = 978.34 × 0.1% = 0.978 → 센트 미만 절사 0.97
    fees = next(line for line in caplog.messages if line.startswith("수수료"))
    assert fees.split() == ["수수료", "$0.97", "$0.00"]
