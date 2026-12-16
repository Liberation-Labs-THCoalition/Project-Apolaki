"""The demo's guards: who may ask, how much it may spend. Pure and clock-injectable, so tests need no network.

Every limit is checked before a model call. A draft that passes reserves its estimated worst case (an hourly slot, one
of the day's drafts, the cost of both calls) under the same lock as the checks; settle() replaces the reserved cost with
the measured one. The prices are assumptions and default high; set the real ones. The hard stop is the spending limit
set in the Anthropic console, not this file."""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass
class Settings:
    max_drafts_per_day: int = 150
    max_usd_per_day: float = 3.00
    per_ip_per_hour: int = 5
    usd_per_mtok_in: float = 3.0            # assumed, deliberately high
    usd_per_mtok_out: float = 15.0          # assumed, deliberately high
    brief_min: int = 10
    brief_max: int = 600
    worst_case_input_tokens: int = 6000     # system prompt + brand + brief, per model call
    calls_per_draft: int = 2                # one draft, and at most one lint revision

    @classmethod
    def from_env(cls) -> "Settings":
        e = os.environ.get
        return cls(max_drafts_per_day=int(_env_float("APOLAKI_DEMO_MAX_DRAFTS_PER_DAY", cls.max_drafts_per_day)),
                   max_usd_per_day=_env_float("APOLAKI_DEMO_MAX_USD_PER_DAY", cls.max_usd_per_day),
                   per_ip_per_hour=int(_env_float("APOLAKI_DEMO_PER_IP_PER_HOUR", cls.per_ip_per_hour)),
                   usd_per_mtok_in=_env_float("APOLAKI_DEMO_USD_PER_MTOK_IN", cls.usd_per_mtok_in),
                   usd_per_mtok_out=_env_float("APOLAKI_DEMO_USD_PER_MTOK_OUT", cls.usd_per_mtok_out))

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        return input_tokens / 1e6 * self.usd_per_mtok_in + output_tokens / 1e6 * self.usd_per_mtok_out

    def worst_case(self, max_tokens: int) -> float:
        return self.calls_per_draft * self.cost(self.worst_case_input_tokens, max_tokens)


@dataclass(frozen=True)
class Reservation:
    """What reserve() set aside for one draft: the UTC day it was counted on and the worst-case cost it holds."""
    day: str
    usd: float


@dataclass
class Limits:
    settings: Settings
    clock: callable = time.time
    day: str = ""
    drafts_today: int = 0
    usd_today: float = 0.0
    by_ip: dict = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def _today(self) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(self.clock()))

    def _roll(self) -> None:
        if self.day != self._today():
            self.day, self.drafts_today, self.usd_today = self._today(), 0, 0.0

    def reserve(self, ip: str, max_tokens: int):
        """(None, reservation) if a draft may start, counted at once at its worst case; else (the reason, None)."""
        with self.lock:
            self._roll()
            now = self.clock()
            self.by_ip = {a: kept for a, times in self.by_ip.items() if (kept := [t for t in times if now - t < 3600])}
            recent = self.by_ip.setdefault(ip, [])
            if len(recent) >= self.settings.per_ip_per_hour:
                return (f"That's {self.settings.per_ip_per_hour} drafts this hour from your address. "
                        "Please try again later.", None)
            if self.drafts_today >= self.settings.max_drafts_per_day:
                return "The demo has reached its limit for today. It resets at midnight UTC.", None
            worst = self.settings.worst_case(max_tokens)
            if self.usd_today + worst > self.settings.max_usd_per_day:
                return "The demo has reached its spending limit for today. It resets at midnight UTC.", None
            self.drafts_today += 1
            self.usd_today += worst
            recent.append(now)
            return None, Reservation(self.day, worst)

    def settle(self, reservation, input_tokens: int, output_tokens: int, keep_reserved: bool = False) -> float:
        """Replace a reservation's worst case with the measured cost; returns the charge. keep_reserved (a failed
        draft, possibly billed for both calls) charges at least the reserved worst case."""
        with self.lock:
            self._roll()
            usd = self.settings.cost(input_tokens, output_tokens)
            if keep_reserved:
                usd = max(usd, reservation.usd)
            if self.day == reservation.day:
                self.usd_today += usd - reservation.usd
            else:
                self.usd_today += usd
            return usd
