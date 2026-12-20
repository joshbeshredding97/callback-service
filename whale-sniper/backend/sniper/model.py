"""Probability model.

Layer 1  - baseline_p_up(): a vol-scaled "distance to the open" model:
           P(up) = Phi( ln(S/S_open) / (sigma_per_sec * sqrt(seconds_left)) ).
           This is the principled starting point for a 15-minute up/down contract.
Layer 2  - Composite: a logistic blend of baseline logit and the signed 0..1 component scores
           (whale / momentum / inefficiency / technical / volume) using the configurable weights.
           Coefficients start from a PRIOR and are re-fit on recorded outcomes (fit_logistic).
Layer 3  - IsotonicCalibrator: maps model output to *empirical* win frequency.
           Model confidence is NOT assumed to equal win probability until calibration has data.
"""
from __future__ import annotations
import json
import math
from dataclasses import dataclass, field
import numpy as np
from .util import norm_cdf, logit, sigmoid, clip


def baseline_p_up(price: float, open_price: float, sigma_per_sec: float, remaining: float) -> float:
    if not price or not open_price or price <= 0 or open_price <= 0:
        return 0.5
    sigma_per_sec = max(sigma_per_sec, 1e-7)
    denom = sigma_per_sec * math.sqrt(max(remaining, 1.0))
    z = math.log(price / open_price) / denom
    return clip(norm_cdf(z), 0.001, 0.999)


COMPONENTS = ["whale", "momentum", "inefficiency", "technical", "volume"]


@dataclass
class Composite:
    """p_raw = sigmoid(a * logit(p_baseline) + b * C + c) with C = sum_i w_i * s_i in [-1, 1]."""
    a: float = 1.0
    b: float = 1.2   # PRIOR - untested; replaced by fit_logistic() once enough recorded outcomes exist
    c: float = 0.0
    fitted_n: int = 0

    def p_raw(self, p_base: float, C: float) -> float:
        return sigmoid(self.a * logit(p_base) + self.b * C + self.c)

    def to_json(self) -> dict:
        return {"a": self.a, "b": self.b, "c": self.c, "fitted_n": self.fitted_n}

    @classmethod
    def from_json(cls, d: dict) -> "Composite":
        return cls(**{k: d[k] for k in ("a", "b", "c", "fitted_n") if k in d})


def fit_logistic(X: np.ndarray, y: np.ndarray, l2: float = 1.0, iters: int = 50) -> np.ndarray:
    """L2-regularised logistic regression (Newton / IRLS). X must include an intercept column if wanted."""
    n, d = X.shape
    w = np.zeros(d)
    for _ in range(iters):
        p = 1 / (1 + np.exp(-np.clip(X @ w, -30, 30)))
        g = X.T @ (p - y) + l2 * w
        H = (X * (p * (1 - p))[:, None]).T @ X + l2 * np.eye(d)
        step = np.linalg.solve(H, g)
        w -= step
        if np.abs(step).max() < 1e-8:
            break
    return w


def fit_composite(samples: list[dict], l2: float = 2.0) -> Composite | None:
    """samples: {'p_base','C','y'}; returns None when there is too little data."""
    if len(samples) < 150:
        return None
    X = np.array([[logit(s["p_base"]), s["C"], 1.0] for s in samples])
    y = np.array([s["y"] for s in samples], float)
    w = fit_logistic(X, y, l2=l2)
    return Composite(a=float(w[0]), b=float(w[1]), c=float(w[2]), fitted_n=len(samples))


class IsotonicCalibrator:
    """Pool-adjacent-violators isotonic regression: p_model -> empirical frequency."""

    def __init__(self):
        self.x: list[float] = []
        self.y: list[float] = []
        self.n = 0            # samples
        self.n_markets = 0    # distinct markets (samples within one market are highly correlated)

    @property
    def ready(self) -> bool:
        return self.n_markets >= self.MIN_MARKETS

    MIN_MARKETS = 150

    def fit(self, p: list[float], y: list[int], n_markets: int | None = None) -> None:
        self.n = len(p)
        self.n_markets = n_markets if n_markets is not None else len(p)
        if not p:
            self.x, self.y = [], []
            return
        order = np.argsort(p)
        xs = np.asarray(p, float)[order]
        ys = np.asarray(y, float)[order]
        # PAV
        blocks = [[ys[i], 1.0, xs[i], xs[i]] for i in range(len(xs))]  # mean, weight, xmin, xmax
        out: list[list[float]] = []
        for b in blocks:
            out.append(b)
            while len(out) > 1 and out[-2][0] > out[-1][0]:
                m2, w2, lo2, hi2 = out.pop()
                m1, w1, lo1, hi1 = out.pop()
                w = w1 + w2
                out.append([(m1 * w1 + m2 * w2) / w, w, lo1, hi2])
        self.x = [(b[2] + b[3]) / 2 for b in out]
        self.y = [b[0] for b in out]

    def predict(self, p: float) -> float:
        """Uncalibrated passthrough until enough data; otherwise interpolated and shrunk toward p."""
        if not self.ready or not self.x:
            return p
        cal = float(np.interp(p, self.x, self.y))
        # light shrinkage keeps a step-function calibrator from emitting 0/1
        return clip(0.9 * cal + 0.1 * p, 0.02, 0.98)

    def to_json(self) -> dict:
        return {"x": self.x, "y": self.y, "n": self.n, "n_markets": self.n_markets}

    @classmethod
    def from_json(cls, d: dict) -> "IsotonicCalibrator":
        c = cls()
        c.x, c.y, c.n, c.n_markets = d.get("x", []), d.get("y", []), d.get("n", 0), d.get("n_markets", 0)
        return c


def brier(p: list[float], y: list[int]) -> float:
    return float(np.mean((np.asarray(p) - np.asarray(y)) ** 2)) if p else float("nan")


def reliability(p: list[float], y: list[int], bins: int = 10) -> list[dict]:
    out = []
    pa, ya = np.asarray(p), np.asarray(y)
    for i in range(bins):
        lo, hi = i / bins, (i + 1) / bins
        m = (pa >= lo) & (pa < hi if i < bins - 1 else pa <= hi)
        if m.sum():
            out.append({"bin": f"{lo:.1f}-{hi:.1f}", "n": int(m.sum()), "predicted": float(pa[m].mean()), "actual": float(ya[m].mean())})
    return out
