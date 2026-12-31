from __future__ import annotations

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True, slots=True)
class BusinessClock:
    fixed_date: date | None = None

    def today(self) -> date:
        return self.fixed_date or date.today()
