#!/usr/bin/env python3
"""kvsig-replay: compare what kvsig says a recorded LLM call could reuse with what the provider
reports it actually served from cache.

Input: a JSONL file, one recorded call per line (see README.md for the record format).
Output: one JSONL line per call (no prompt text, no ids) and a Markdown summary.

A value the record does not carry is written as the string "UNKNOWN", never as 0. A count the
provider reported as 0 stays 0. Sums in the summary are taken only over calls where every value
involved is known, and the summary says how many calls were left out and why.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import kvsig

UNKNOWN = "UNKNOWN"


def is_known(v: Any) -> bool:
    return v != UNKNOWN and v is not None


# ---------------------------------------------------------------------------------------------
# Usage: what the provider reported. Field names follow each provider's documentation; anything
# missing, null or not a number is UNKNOWN.


def _num(d: Any, *path: str) -> Any:
    for p in path:
        if not isinstance(d, dict) or p not in d:
            return UNKNOWN
        d = d[p]
    if isinstance(d, bool) or not isinstance(d, (int, float)):
        return UNKNOWN
    return int(d)


@dataclass
class Usage:
    prompt_tokens: Any = UNKNOWN  # every input token of the call, cached ones included
    cached_tokens: Any = UNKNOWN  # input tokens served from the provider's cache
    cache_write_tokens: Any = UNKNOWN  # input tokens written to the cache (where reported)
    source: str = "none"  # which field layout was read
    why_unknown: list[str] = field(default_factory=list)


def read_usage(record: dict, dialect: str) -> Usage:
    """Read the usage block of a recorded response. Never invents a value."""
    resp = record.get("response")
    if resp is None:
        return Usage(why_unknown=["no response recorded"])
    status = record.get("status")
    if isinstance(status, int) and status >= 400:
        return Usage(why_unknown=[f"HTTP {status}: usage of a failed call is not reported"])
    usage = resp.get("usage") if isinstance(resp, dict) else None
    if not isinstance(usage, dict):
        return Usage(why_unknown=["response has no usage block"])

    u = Usage()
    if dialect == "anthropic.messages" or "cache_read_input_tokens" in usage:
        # Anthropic: input_tokens counts only the tokens after the last cache breakpoint.
        u.source = "anthropic"
        inp = _num(usage, "input_tokens")
        read = _num(usage, "cache_read_input_tokens")
        write = _num(usage, "cache_creation_input_tokens")
        u.cached_tokens, u.cache_write_tokens = read, write
        if is_known(inp) and is_known(read) and is_known(write):
            u.prompt_tokens = inp + read + write
        else:
            u.why_unknown.append("Anthropic total input needs input_tokens, cache_read_input_tokens and cache_creation_input_tokens")
        if not is_known(read):
            u.why_unknown.append("cache_read_input_tokens missing")
        return u

    if "prompt_cache_hit_tokens" in usage:
        # DeepSeek: prompt_tokens = hit + miss.
        u.source = "deepseek"
        u.prompt_tokens = _num(usage, "prompt_tokens")
        u.cached_tokens = _num(usage, "prompt_cache_hit_tokens")
    elif "input_tokens" in usage:
        # OpenAI Responses.
        u.source = "openai.responses"
        u.prompt_tokens = _num(usage, "input_tokens")
        u.cached_tokens = _num(usage, "input_tokens_details", "cached_tokens")
    else:
        # OpenAI Chat Completions and compatible APIs (OpenRouter, DeepInfra, vLLM, ...).
        u.source = "openai.chat"
        u.prompt_tokens = _num(usage, "prompt_tokens")
        u.cached_tokens = _num(usage, "prompt_tokens_details", "cached_tokens")
        u.cache_write_tokens = _num(usage, "cache_write_tokens")  # OpenRouter only
    if not is_known(u.prompt_tokens):
        u.why_unknown.append("prompt token count missing")
    if not is_known(u.cached_tokens):
        u.why_unknown.append("cached token field missing (the provider did not report cache use)")
    return u


# ---------------------------------------------------------------------------------------------
# kvsig: what the request could reuse from earlier requests.


def guess_dialect(body: dict) -> str:
    if "input" in body and "messages" not in body:
        return "openai.responses"
    if "system" in body or "anthropic_version" in body or str(body.get("model", "")).startswith("claude"):
        return "anthropic.messages"
    return "openai.chat"


def parse_ts(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


@dataclass
class Seen:
    first_ts: float | None
    last_ts: float | None


class Replay:
    def __init__(self, key: kvsig.Key, ttl: float | None, scope: str, tolerance: int, tolerance_share: float):
        self.key, self.ttl, self.scope = key, ttl, scope
        self.tolerance, self.tolerance_share = tolerance, tolerance_share
        self.seen: dict[str, dict[str, Seen]] = {}  # scope key -> node id -> when seen
        self.last_in_session: dict[str, tuple[kvsig.Ids, list[int], int]] = {}

    def _alive(self, s: Seen, ts: float | None) -> bool:
        if self.ttl is None or ts is None or s.last_ts is None:
            return True
        return ts - s.last_ts <= self.ttl

    def run(self, seq: int, rec: dict) -> dict:
        out: dict[str, Any] = {"seq": seq, "id": rec.get("id", seq)}
        body = rec.get("request")
        if not isinstance(body, dict):
            out.update(status="skipped", why="no request body")
            return out
        dialect = rec.get("dialect") or guess_dialect(body)
        out["dialect"] = dialect
        for f in ("provider", "model", "session", "attempt"):
            if f in rec:
                out[f] = rec[f]
        ts = parse_ts(rec.get("ts"))
        out["ts"] = rec.get("ts", UNKNOWN)

        canon = kvsig.canonicalize(body, dialect)
        if canon is None:
            out.update(status="no_ids", why="kvsig gives this body no ids (not a chat body, too large or too deep)")
            return out
        ids = kvsig.ids(canon, self.key)
        head_bytes, msg_bytes = canon.encoded[0], canon.encoded[1]
        sizes = [len(head_bytes)] + [len(m) for m in msg_bytes]
        total = sum(sizes)
        out.update(status="ok", messages=len(ids.nodes), stateful=canon.stateful)

        # Longest earlier prefix (by exact kvsig/1 node id) still within the cache lifetime.
        scope_key = str(rec.get("session")) if self.scope == "session" else ""
        seen = self.seen.setdefault(scope_key, {})
        matched = -1  # index of the last matched message; -1 none
        for i in range(len(ids.nodes) - 1, -1, -1):
            s = seen.get(ids.nodes[i])
            if s is not None and self._alive(s, ts):
                matched = i
                break
        head_seen = seen.get("head:" + ids.head)
        head_match = matched >= 0 or (head_seen is not None and self._alive(head_seen, ts))
        reuse_bytes = sum(sizes[: matched + 2]) if matched >= 0 else (sizes[0] if head_match else 0)
        out["reusable_messages"] = matched + 1
        out["head_reusable"] = head_match
        out["reusable_share"] = round(reuse_bytes / total, 4) if total else 0.0

        usage = read_usage(rec, dialect)
        out["usage_source"] = usage.source
        out["prompt_tokens"] = usage.prompt_tokens
        out["cached_tokens"] = usage.cached_tokens
        out["cache_write_tokens"] = usage.cache_write_tokens
        if usage.why_unknown:
            out["unknown_because"] = usage.why_unknown
        # Estimate: reusable share of the canonical bytes applied to the reported prompt tokens.
        out["reusable_tokens_est"] = round(out["reusable_share"] * usage.prompt_tokens) if is_known(usage.prompt_tokens) else UNKNOWN
        out["verdict"] = self._verdict(out)

        # History change against the previous call of the same session.
        sess = rec.get("session")
        if sess is not None:
            out["history"] = self._history(str(sess), ids, sizes)
            self.last_in_session[str(sess)] = (ids, sizes, seq)

        for n in ids.nodes:
            s = seen.get(n)
            if s is None:
                seen[n] = Seen(ts, ts)
            else:
                s.last_ts = ts if ts is not None else s.last_ts
        hs = seen.setdefault("head:" + ids.head, Seen(ts, ts))
        hs.last_ts = ts if ts is not None else hs.last_ts
        return out

    def _verdict(self, o: dict) -> str:
        est, cached, prompt = o["reusable_tokens_est"], o["cached_tokens"], o["prompt_tokens"]
        if not (is_known(est) and is_known(cached) and is_known(prompt)):
            return UNKNOWN
        tol = max(self.tolerance, round(self.tolerance_share * prompt))
        if cached > est + tol:
            return "cached_beyond_kvsig"
        if cached < est - tol:
            return "reusable_not_cached"
        return "agree"

    def _history(self, sess: str, ids: kvsig.Ids, sizes: list[int]) -> dict:
        prev = self.last_in_session.get(sess)
        if prev is None:
            return {"change": "first"}
        pids, psizes, pseq = prev
        h: dict[str, Any] = {"previous_seq": pseq}
        if pids.head != ids.head:
            h["change"] = "head_changed"  # system prompt or tool list differs
            return h
        common = 0
        for a, b in zip(pids.nodes, ids.nodes, strict=False):
            if a != b:
                break
            common += 1
        if common == len(pids.nodes) == len(ids.nodes):
            h["change"] = "repeat"  # same request again: a retry or a duplicate
        elif common == len(pids.nodes):
            h["change"] = "append"
        elif common == len(ids.nodes):
            h["change"] = "truncated"  # this request is a strict prefix of the previous one
        else:
            h["change"] = "rewritten"
            h["diverged_at_message"] = common
        h["kept_bytes_share_of_previous"] = round(sum(psizes[: common + 1]) / sum(psizes), 4)
        h["bytes_vs_previous"] = sum(sizes) - sum(psizes)
        return h


# ---------------------------------------------------------------------------------------------


def summarize(rows: list[dict], args: argparse.Namespace) -> str:
    ok = [r for r in rows if r.get("status") == "ok"]
    st = Counter(r.get("status") for r in rows)
    lines = [
        "# kvsig-replay summary",
        "",
        f"Calls read: {len(rows)}; with kvsig ids: {len(ok)}; no ids: {st.get('no_ids', 0)}; skipped: {st.get('skipped', 0)}.",
        f"Scope: {args.scope}; cache lifetime: {str(args.ttl) + ' s' if args.ttl is not None else 'not limited'}; "
        f"tolerance: max({args.tolerance} tokens, {args.tolerance_share:.0%} of the prompt).",
        "",
        "## What was measured and what is unknown",
        "",
        "| Value | Known | UNKNOWN |",
        "|---|---|---|",
    ]
    for f in ("prompt_tokens", "cached_tokens", "cache_write_tokens", "reusable_tokens_est"):
        k = sum(1 for r in ok if is_known(r.get(f)))
        lines.append(f"| {f} | {k} | {len(ok) - k} |")
    why = Counter(w for r in ok for w in r.get("unknown_because", []))
    if why:
        lines += ["", "Why values are unknown (a call can have several reasons):", ""]
        lines += [f"- {w}: {n}" for w, n in why.most_common()]
    src = Counter((r.get("provider", "?"), r.get("usage_source")) for r in ok)
    lines += ["", "| Provider | Usage layout | Calls |", "|---|---|---|"]
    lines += [f"| {p} | {s} | {n} |" for (p, s), n in sorted(src.items(), key=lambda x: -x[1])]

    both = [r for r in ok if r["verdict"] != UNKNOWN]
    lines += ["", "## kvsig estimate against the provider's cache", ""]
    if both:
        P = sum(r["prompt_tokens"] for r in both)
        C = sum(r["cached_tokens"] for r in both)
        E = sum(r["reusable_tokens_est"] for r in both)
        lines += [
            f"Over the {len(both)} calls where all three are known ({len(ok) - len(both)} left out):",
            "",
            f"- prompt tokens: {P:,}",
            f"- cached by the provider: {C:,} ({C / P:.1%})" if P else "- cached: 0",
            f"- reusable by kvsig (estimate): {E:,} ({E / P:.1%})" if P else "- reusable: 0",
            "",
            "| Verdict | Calls |",
            "|---|---|",
        ]
        lines += [f"| {v} | {n} |" for v, n in Counter(r["verdict"] for r in both).most_common()]
    else:
        lines.append("No call has prompt, cached and estimated tokens all known, so nothing is compared.")
    hist = Counter(r["history"]["change"] for r in ok if "history" in r)
    if hist:
        lines += ["", "## History changes between consecutive calls of a session", "", "| Change | Calls |", "|---|---|"]
        lines += [f"| {c} | {n} |" for c, n in hist.most_common()]
    lines += [
        "",
        "## Read this before using the numbers",
        "",
        "- `reusable_tokens_est` is an estimate: the reusable share of kvsig's canonical bytes times the reported prompt tokens. Tokens per byte differ between the cached head and the rest of the prompt, so treat small differences as noise.",
        "- Reuse is counted from earlier *requests* in this file only, at message granularity, with exact kvsig/1 ids. A prefix cached by traffic outside the file, or a cache that also holds the previous reply, shows up as `cached_beyond_kvsig`.",
        "- `reusable_not_cached` can mean eviction, a different replica, a prefix under the provider's minimum, a cache lifetime shorter than assumed, or block rounding. The replay cannot tell these apart.",
        "- UNKNOWN is never counted as 0.",
    ]
    return "\n".join(lines) + "\n"


def load_key(args: argparse.Namespace) -> kvsig.Key:
    if args.key_hex:
        return kvsig.Key(1, bytes.fromhex(args.key_hex))
    return kvsig.Key(1, os.urandom(32))  # a fresh key per run: ids never leave this process


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("input", help="JSONL of recorded calls, oldest first (or with ts)")
    ap.add_argument("--out", default="replay.jsonl", help="per-call results (default replay.jsonl)")
    ap.add_argument("--summary", default="replay-summary.md", help="Markdown summary (default replay-summary.md)")
    ap.add_argument("--scope", choices=["global", "session"], default="global",
                    help="match prefixes across all calls (global, like a provider cache per key) or within a session")
    ap.add_argument("--ttl", type=float, default=None, help="cache lifetime in seconds; needs ts on records")
    ap.add_argument("--tolerance", type=int, default=1024, help="token tolerance for agree (default 1024)")
    ap.add_argument("--tolerance-share", type=float, default=0.1, help="tolerance as a share of the prompt (default 0.1)")
    ap.add_argument("--key-hex", help="fixed kvsig key (hex) for repeatable runs; default is a random key")
    args = ap.parse_args(argv)

    recs = []
    with open(args.input, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            if line.strip():
                try:
                    recs.append(json.loads(line))
                except json.JSONDecodeError as e:
                    print(f"line {n}: not JSON ({e}); skipped", file=sys.stderr)
    if any(parse_ts(r.get("ts")) is not None for r in recs):
        recs.sort(key=lambda r: (parse_ts(r.get("ts")) is None, parse_ts(r.get("ts")) or 0))
    rp = Replay(load_key(args), args.ttl, args.scope, args.tolerance, args.tolerance_share)
    rows = [rp.run(i, r) for i, r in enumerate(recs)]
    with open(args.out, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    text = summarize(rows, args)
    with open(args.summary, "w", encoding="utf-8") as f:
        f.write(text)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
