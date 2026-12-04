"""Fit the service-time constants a, b, c from part 2 measurements.

prefill TTFT = a + b * uncached tokens;  decode time = c * output tokens.

Choices (documented in the report):
- a, b: least squares of TTFT on uncached tokens (`prompt_tokens - cached_tokens`) over
  successful part-2 records. When the records carry their load at send time, only the RR run's
  records at the lowest load seen are used (a request that shared its replica with others
  queues and inflates TTFT, which is not prefill cost); with too few such records, or
  no spread in uncached tokens, all successful records are used instead.
- c: from the calibration run (longer fixed outputs), least squares through the origin of
  (total time - TTFT) on output tokens, the server's
  `usage.completion_tokens` (the requested count only where usage was absent; counted). This counts n-1 inter-token gaps for n tokens, a
  small bias for outputs of dozens of tokens or more.
"""

from __future__ import annotations

import numpy as np

from kvbench.sim import Record

MIN_LOW_LOAD = 10  # fewer records than this at the lowest load: use all successful records


def _ok(r: Record) -> bool:
    return (
        r.error is None
        and r.ttft_s is not None
        and r.cached_tokens is not None
        and r.prompt_tokens is not None
    )


def _r2(y: np.ndarray, pred: np.ndarray) -> float:
    ss_tot = float(((y - y.mean()) ** 2).sum())
    ss_res = float(((y - pred) ** 2).sum())
    return 1.0 - ss_res / ss_tot if ss_tot else 1.0


def select_prefill_records(records: list[Record]) -> tuple[list[Record], str]:
    ok = [r for r in records if _ok(r)]
    if any(r.load is not None for r in ok):
        rr = [r for r in ok if r.policy == "RR" and r.load is not None]
        if rr:
            low = min(r.load for r in rr)  # type: ignore[type-var]
            sel = [r for r in rr if r.load == low]
            xs = {r.prompt_tokens - r.cached_tokens for r in sel}  # type: ignore[operator]
            if len(sel) >= MIN_LOW_LOAD and len(xs) > 1:
                return sel, f"RR run at the lowest load seen ({low}), {len(sel)} records"
    return ok, f"all successful records, {len(ok)}"


def fit_service_detail(records: list[Record], calibration: list[Record] | None = None) -> dict:
    """a, b, c with R2 and what was used. `calibration` defaults to `records`."""
    sel, how = select_prefill_records(records)
    if len(sel) < 2:
        raise ValueError("need at least two successful part-2 records with ttft and tokens")
    x = np.array([r.prompt_tokens - r.cached_tokens for r in sel], dtype=float)  # type: ignore[operator]
    y = np.array([r.ttft_s for r in sel], dtype=float)
    if np.ptp(x) == 0:
        raise ValueError("uncached tokens do not vary: cannot fit a and b")
    b, a = np.polyfit(x, y, 1)
    r2_prefill = _r2(y, a + b * x)

    cal = [
        r
        for r in (records if calibration is None else calibration)
        if r.error is None and r.ttft_s is not None and r.total_s is not None and r.output_tokens
    ]
    if not cal:
        raise ValueError("need calibration records with ttft_s, total_s and output_tokens")
    n = np.array([r.output_tokens for r in cal], dtype=float)
    d = np.array([r.total_s - r.ttft_s for r in cal], dtype=float)  # type: ignore[operator]
    c = float((n * d).sum() / (n * n).sum())
    return {
        "a": float(a),
        "b": float(b),
        "c": c,
        "r2_prefill": r2_prefill,
        "r2_decode": _r2(d, c * n),
        "prefill_records": len(sel),
        "prefill_selection": how,
        "decode_records": len(cal),
        "decode_requested_count": sum(r.output_tokens_from_usage is False for r in cal),
    }


def fit_service(
    records: list[Record], calibration: list[Record] | None = None
) -> tuple[float, float, float]:
    d = fit_service_detail(records, calibration)
    return d["a"], d["b"], d["c"]
