"""Turns noisy 5-second readings into stable BUY / SELL / WAIT signals.

Readings taken seconds apart mostly see the same data, so a change needs all of:
several consecutive readings, a minimum duration, and agreement across distinct
completed candles. Reversals need more of each, plus more agreeing factors, and a
signal can never jump straight from BUY to SELL.
"""
from __future__ import annotations

from . import signals
from .config import Settings

BAD_DATA_GRACE_S = 30  # longer than a missed poll, short enough to matter


class SignalTracker:
    def __init__(self, settings: Settings):
        self.s = settings
        self.current = signals.WAIT
        self.since = 0.0
        self.status = ""  # plain-language reason a change is pending or blocked
        self.last_direction = 0
        self._ended: dict[int, float] = {}
        self._bad_since: float | None = None
        self._reset()

    def _reset(self, candidate: str | None = None, now: float = 0.0) -> None:
        self._candidate, self._candidate_since = candidate, now
        self._count, self._bars = 0, set()

    def restore(self, direction: int, ended_at: float) -> None:
        """Keep cooldowns across a restart."""
        if direction:
            self.last_direction = direction
            self._ended[direction] = ended_at

    def _change(self, signal: str, now: float) -> str:
        previous, self.current = self.current, signal
        before, after = signals.direction_of(previous), signals.direction_of(signal)
        if before != after:
            self.since = now
            if before:
                self._ended[before] = now
                self.last_direction = before
        self._reset()
        self.status = ""
        return previous

    def _blocked(self, direction: int, now: float) -> str:
        for d, seconds, label in ((-direction, self.s.signal_flip_cooldown_s, "reversal"),
                                  (direction, self.s.signal_cooldown_s, "re-entry")):
            left = self._ended.get(d, -1e12) + seconds - now
            if left > 0:
                return f"{label} cooldown, {left:.0f}s left"
        return ""

    def update(self, result: dict, now: float) -> tuple[str | None, bool]:
        """Returns (previous signal if it changed else None, is this a new entry)."""
        signal, data_ok = result["signal"], result["data_ok"]
        if not data_ok:
            self._reset()
            self._bad_since = self._bad_since if self._bad_since is not None else now
            self.status = "data unreliable"
            if self.current != signals.WAIT and now - self._bad_since >= BAD_DATA_GRACE_S:
                previous = self._change(signals.WAIT, now)  # safety beats every hold timer
                return previous, False
            return None, False
        self._bad_since = None

        now_dir, new_dir = signals.direction_of(self.current), signals.direction_of(signal)
        if now_dir and new_dir == -now_dir:
            signal, new_dir = signals.WAIT, 0  # step down to WAIT first
        if signal == self.current:
            self._reset()
            self.status = ""
            return None, False

        action = signals.action(signal)
        if now_dir and not new_dir:
            held = now - self.since
            score = result.get("score") or 0.0
            strongly_against = score * now_dir <= -self.s.signal_entry_score
            if held < self.s.signal_min_hold_s and not strongly_against:
                self._reset()
                self.status = f"holding, {self.s.signal_min_hold_s - held:.0f}s of minimum left"
                return None, False
        if new_dir and new_dir != now_dir:
            blocked = self._blocked(new_dir, now)
            if blocked:
                self._reset()
                self.status = f"{action} blocked: {blocked}"
                return None, False

        reversal = new_dir != 0 and new_dir == -self.last_direction \
            and now - self._ended.get(self.last_direction, -1e12) < 3600
        if reversal and result.get("agree_count", 0) < self.s.signal_reversal_min_factors:
            self._reset()
            self.status = (f"{action} needs {self.s.signal_reversal_min_factors} agreeing "
                           "factors to reverse")
            return None, False
        if reversal:
            seconds, bars = self.s.signal_reversal_confirm_s, self.s.signal_reversal_bars
        elif not new_dir:
            seconds, bars = self.s.signal_exit_confirm_s, self.s.signal_confirm_bars
        else:
            seconds, bars = self.s.signal_confirm_s, self.s.signal_confirm_bars

        if signal != self._candidate:
            self._reset(signal, now)
        self._count += 1
        self._bars.add(result.get("bar_ts"))
        waited = now - self._candidate_since
        if (self._count < self.s.signal_confirmations or waited < seconds
                or len(self._bars) < bars):
            self.status = (f"{action} pending: {min(waited, seconds):.0f}/{seconds:.0f}s, "
                           f"{min(len(self._bars), bars)}/{bars} candles")
            return None, False

        previous = self._change(signal, now)
        upgraded = signal.startswith("STRONG") and not previous.startswith("STRONG")
        is_entry = new_dir != 0 and (signals.direction_of(previous) != new_dir or upgraded)
        return previous, is_entry
