"""Strategy core: one pure function `evaluate()` turns a MarketContext into a Decision.
The live engine and the backtester call the SAME function, so backtest results reflect the live logic."""
from __future__ import annotations
import math
from dataclasses import dataclass, field
import numpy as np

from . import indicators as ind
from .model import baseline_p_up, baseline_z, Composite, IsotonicCalibrator, COMPONENTS
from .util import clip, taker_fee_per_share, logit


@dataclass
class Ctx:
    asset: str
    slug: str
    now: float
    start_ts: float
    end_ts: float
    open_price: float | None
    price: float | None
    candles: list            # 1m candles [ts,o,h,l,c,v], oldest -> newest, only data <= now
    up_bid: float | None
    up_ask: float | None
    dn_bid: float | None
    dn_ask: float | None
    up_depth_usd: float = 1e9
    dn_depth_usd: float = 1e9
    up_imb: float = 0.0
    dn_imb: float = 0.0
    liquidity: float = 1e9
    whale: dict = field(default_factory=dict)       # WhaleTracker.consensus() output
    price_20s_ago: float | None = None               # underlying price 20 s ago
    up_mid_20s_ago: float | None = None
    tick_vol_ratio: float = 1.0                      # recent contract volume / trailing average
    price_moves: dict = field(default_factory=dict)  # {60: r, 180: r, 300: r} relative moves of the underlying
    short_sigma: float | None = None                 # per-second vol from 1s samples
    basis_bps: float | None = None                   # chainlink - exchange (bps)
    price_source: str = "exchange"
    book_age: float = 0.0
    accepting: bool = True
    fee_rate: float = 0.05                           # taker fee schedule of THIS market (Gamma feeSchedule)
    fee_exp: float = 1.0
    known_twap: float | None = None                  # locked-in part of the final 60s TWAP (sum/60) when remaining < 60
    flash_lag: float = 20.0                          # seconds between 'now' and the *_ago reference values
    cache: dict = field(default_factory=dict)        # memo for weight-independent features (backtest speed)

    @property
    def remaining(self) -> float:
        return self.end_ts - self.now

    @property
    def elapsed(self) -> float:
        return self.now - self.start_ts


@dataclass
class Decision:
    asset: str
    slug: str
    side: str | None = None          # UP | DOWN
    tradeable: bool = False
    p_base: float = 0.5
    p_raw: float = 0.5
    p_up: float = 0.5
    p_side: float = 0.5
    ask: float | None = None
    max_price: float | None = None
    fee: float = 0.0
    ev: float = 0.0                  # expected profit per share
    edge: float = 0.0                # expected profit per $ staked
    score: float = 0.0               # 0-100 opportunity score
    risk: float = 0.0                # 0-100
    components: dict = field(default_factory=dict)
    flash: dict = field(default_factory=dict)
    lastminute: bool = False
    calibrated: bool = False
    reasons: list = field(default_factory=list)
    sigma: float = 0.0
    remaining: float = 0.0

    def public(self) -> dict:
        d = dict(self.__dict__)
        for k, v in list(d.items()):
            if isinstance(v, float):
                d[k] = round(v, 5)
        d["components"] = {k: round(v, 3) for k, v in self.components.items()}
        return d


def sigma_per_sec(ctx: Ctx) -> float:
    closes = [c[4] for c in ctx.candles[-31:]]
    s_c = ind.realized_vol(np.asarray(closes), 30) / math.sqrt(60) if len(closes) > 3 else 0.0
    s_s = ctx.short_sigma or 0.0
    s = math.sqrt(0.6 * s_c ** 2 + 0.4 * s_s ** 2) if (s_c and s_s) else (s_c or s_s)
    floor = 3e-5 if ctx.asset == "BTC" else 6e-5
    return max(s, floor)


def technical_score(ctx: Ctx) -> tuple[float, dict]:
    cs = ctx.candles
    if len(cs) < 10:
        return 0.0, {}
    out, tot = {}, 0.0
    wts = {1: 0.15, 3: 0.25, 5: 0.30, 15: 0.30}
    for tf, w in wts.items():
        ag = ind.aggregate(cs, tf)
        if len(ag) < 6:
            continue
        a = np.asarray(ag, float)
        f = ind.tf_features(a[:, 1], a[:, 2], a[:, 3], a[:, 4], a[:, 5])
        out[f"{tf}m"] = {k: round(v, 3) for k, v in f.items()}
        tot += w * f["score"]
    return clip(tot / max(sum(wts[int(k[:-1])] for k in out), 1e-9) if out else 0.0, -1, 1), out


def flash_detect(ctx: Ctx, p_base_now: float, sigma: float, mid_up: float | None) -> dict:
    """Flash sniper: contract lag vs the underlying, contract spikes, volume spikes, reversals."""
    labels, score = [], 0.0
    if ctx.price_20s_ago and ctx.price and ctx.open_price and ctx.up_mid_20s_ago is not None and mid_up is not None:
        p_then = baseline_p_up(ctx.price_20s_ago, ctx.open_price, sigma, ctx.remaining + ctx.flash_lag)
        d_fair, d_mkt = p_base_now - p_then, mid_up - ctx.up_mid_20s_ago
        lag = d_fair - d_mkt
        if abs(lag) >= 0.04:
            labels.append("lag_arb_up" if lag > 0 else "lag_arb_down")
            score += math.tanh(lag / 0.08)
        if abs(d_mkt) >= 0.06:
            labels.append("contract_spike_up" if d_mkt > 0 else "contract_spike_down")
    if ctx.tick_vol_ratio >= 3.0:
        labels.append("volume_spike")
    m = ctx.price_moves
    if m.get(60) is not None and m.get(300) is not None and sigma > 0:
        z60, z300 = m[60] / (sigma * math.sqrt(60)), m[300] / (sigma * math.sqrt(300))
        if z60 * z300 < 0 and abs(z60) > 1.5 and abs(z300) > 1.0:
            labels.append("reversal_up" if z60 > 0 else "reversal_down")
            score += 0.3 * math.tanh(z60 / 3)
    return {"score": clip(score, -1, 1), "labels": labels}


def momentum_score(ctx: Ctx, sigma: float) -> float:
    m = ctx.price_moves
    zs = []
    for sec, w in ((60, 0.4), (180, 0.35), (300, 0.25)):
        if m.get(sec) is not None:
            zs.append(w * math.tanh(m[sec] / (sigma * math.sqrt(sec)) / 2.0))
    return clip(sum(zs) / max(sum(w for s, w in ((60, .4), (180, .35), (300, .25)) if m.get(s) is not None), 1e-9), -1, 1) if zs else 0.0


def evaluate(ctx: Ctx, cfg, composite: Composite, calib: IsotonicCalibrator) -> Decision:
    d = Decision(asset=ctx.asset, slug=ctx.slug, remaining=ctx.remaining, calibrated=calib.ready)
    R = d.reasons
    if not ctx.price or not ctx.open_price:
        R.append("no price/open price")
        return d
    sigma = sigma_per_sec(ctx)
    d.sigma = sigma
    d.p_base = baseline_p_up(ctx.price, ctx.open_price, sigma, ctx.remaining, ctx.known_twap)
    z_base = baseline_z(ctx.price, ctx.open_price, sigma, ctx.remaining, ctx.known_twap)

    def mid(b, a):
        return (b + a) / 2 if (b is not None and a is not None) else (a if a is not None else b)
    mid_up, mid_dn = mid(ctx.up_bid, ctx.up_ask), mid(ctx.dn_bid, ctx.dn_ask)
    implied_up = None
    if mid_up is not None and mid_dn is not None:
        implied_up = (mid_up + (1 - mid_dn)) / 2
    elif mid_up is not None:
        implied_up = mid_up

    if "comps" not in ctx.cache:
        tech, _ = technical_score(ctx)
        mom = momentum_score(ctx, sigma)
        flash = flash_detect(ctx, d.p_base, sigma, mid_up)
        gap = clip((d.p_base - implied_up) / 0.15, -1, 1) if implied_up is not None else 0.0
        ineff = clip(0.7 * gap + 0.3 * flash["score"], -1, 1)
        liq_q = clip(min(ctx.up_depth_usd, ctx.dn_depth_usd) / 200.0, 0.3, 1.0)
        vol_s = clip(0.5 * (ctx.up_imb - ctx.dn_imb) * liq_q, -1, 1)
        ctx.cache["comps"] = ({"whale": clip(ctx.whale.get("signal", 0.0), -1, 1), "momentum": mom, "inefficiency": ineff, "technical": tech, "volume": vol_s}, flash, liq_q)
    comps, flash, liq_q = ctx.cache["comps"]
    d.components, d.flash = dict(comps), flash
    wsum = sum(cfg.weights.values()) or 1.0
    C = sum(cfg.weights[k] / wsum * comps[k] for k in COMPONENTS)
    d.p_raw = composite.p_raw(d.p_base, C)
    d.p_up = calib.predict(d.p_raw)

    # --- choose the side with the better expected value ---
    best = None
    for side, p, ask in (("UP", d.p_up, ctx.up_ask), ("DOWN", 1 - d.p_up, ctx.dn_ask)):
        if ask is None:
            continue
        cost = ask + cfg.slippage_buffer
        fee = taker_fee_per_share(ask, ctx.fee_rate, ctx.fee_exp)
        ev = p - cost - fee
        edge = ev / (cost + fee)
        if best is None or ev > best[0]:
            best = (ev, edge, side, p, ask, fee)
    if best is None:
        R.append("no asks")
        return d
    d.ev, d.edge, d.side, d.p_side, d.ask, d.fee = best
    agree = (C > 0) == (d.side == "UP")
    d.score = 100.0 * (0.5 * min(1.0, abs(C) / 0.5) + 0.5 * clip((d.p_side - 0.5) / 0.25, 0, 1)) * (1.0 if agree else 0.5)

    # max acceptable limit price so that edge >= required
    lm = ctx.remaining <= cfg.lm_seconds
    d.lastminute = lm
    need_edge = cfg.lm_min_edge if lm else cfg.min_edge
    c = min(cfg.max_entry_price, 0.99)
    d.max_price = None
    while c >= cfg.min_entry_price:
        f = taker_fee_per_share(c, ctx.fee_rate, ctx.fee_exp)
        if (d.p_side - c - cfg.slippage_buffer - f) / (c + cfg.slippage_buffer + f) >= need_edge:
            d.max_price = round(c, 2)
            break
        c -= 0.01

    # --- risk score ---
    spread = (ctx.up_ask - ctx.up_bid) if (ctx.up_ask is not None and ctx.up_bid is not None) else 0.1
    r = 0.0
    r += clip(spread / 0.10, 0, 1) * 25
    r += (1 - liq_q) * 15
    r += clip(1 - ctx.remaining / 60, 0, 1) * 15 if ctx.remaining < 60 else 0
    r += clip(abs(ctx.basis_bps or 0) / 30, 0, 1) * 20
    r += 15 if not agree else 0
    r += clip(abs(0.5 - d.p_side) < 0.05, 0, 1) * 10
    d.risk = float(min(100.0, r))

    # --- gates ---
    if not ctx.accepting:
        R.append("market not accepting orders")
    if ctx.book_age > 10:
        R.append(f"stale order book ({ctx.book_age:.0f}s)")
    if ctx.liquidity < cfg.min_liquidity:
        R.append(f"liquidity ${ctx.liquidity:.0f} < ${cfg.min_liquidity:.0f}")
    if spread > cfg.max_spread:
        R.append(f"spread {spread:.3f} > {cfg.max_spread}")
    depth = ctx.up_depth_usd if d.side == "UP" else ctx.dn_depth_usd
    if depth < cfg.min_depth_usd:
        R.append(f"ask depth ${depth:.0f} < ${cfg.min_depth_usd:.0f}")
    if d.ask is not None and not (cfg.min_entry_price <= d.ask <= cfg.max_entry_price):
        R.append(f"ask {d.ask:.2f} outside [{cfg.min_entry_price}, {cfg.max_entry_price}]")
    if ctx.remaining < cfg.entry_min_remaining:
        R.append(f"only {ctx.remaining:.0f}s left")
    if ctx.elapsed > cfg.entry_max_elapsed:
        R.append("entry window closed")
    if d.score < cfg.min_score:
        R.append(f"score {d.score:.0f} < {cfg.min_score:.0f}")
    if d.max_price is None or d.ask is None or d.ask > d.max_price:
        R.append(f"no positive EV at ask (EV/sh {d.ev:+.3f}, edge {d.edge:+.1%} < {need_edge:.0%})")
    if lm:
        if ctx.remaining < cfg.lm_cutoff:
            R.append(f"last-minute cutoff ({cfg.lm_cutoff}s)")
        dist = abs(z_base)
        if dist < cfg.lm_min_sigma_dist:
            R.append(f"last-minute: distance {dist:.2f}σ < {cfg.lm_min_sigma_dist}σ")
        if (ctx.price > ctx.open_price) != (d.side == "UP"):
            R.append("last-minute: trade opposes current price vs open")
        tol = 3e-4 if ctx.price_source != "chainlink" else 1e-4     # exchange-derived TWAP can differ from Chainlink's
        if abs(math.log(ctx.price / ctx.open_price)) < tol:
            R.append("last-minute: too close to reference TWAP for feed differences")
    if ctx.basis_bps is not None and abs(ctx.basis_bps) > 25:
        R.append(f"chainlink/exchange basis {ctx.basis_bps:.0f}bps")
    d.tradeable = not R
    return d
