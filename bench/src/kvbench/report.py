"""Render the publishable Markdown report from summaries. Pure: no file or network access."""

from __future__ import annotations

import json
from collections import Counter

import numpy as np

NA = "n/a"
NOT_RUN = "not run"
PART_LABEL = {1: "Part 1 (simulation)", 2: "Part 2 (GPUs)", 3: "Part 3 (providers)"}
POLICY_ORDER = ("RR", "LL", "HDR", "KC", "KP", "TOK")
ARM_ORDER = ("RR-P", "KC-P", "OR", "OR-K")

POLICY_TABLE = """| Id | Policy | Needs |
|---|---|---|
| RR | Round-robin | nothing |
| LL | Least-loaded (fewest requests in flight) | nothing |
| HDR | Consistent hash on the client's session id | client support (labelled) |
| KC | Consistent hash on kvsig `conv` | request body only |
| KP | kvsig longest prefix: the replica that most recently served the longest matching prefix id, else KC | request body only |
| TOK | Token-prefix routing (SGLang-style, from router history): tokenize, hash 16-token blocks, send to the replica that last received the longest block-hash match if it covers at least 50% of the prompt's blocks, else least-loaded | tokenizer and chat template |"""

ARM_TABLE = """| Arm | What it does |
|---|---|
| RR-P | round-robin across the providers, each request pinned to one provider with no fallbacks |
| KC-P | kvsig `conv` affinity across the providers, pinned the same way |
| OR | OpenRouter's own routing, no `session_id` |
| OR-K | OpenRouter's own routing with `session_id` set to the kvsig `conv` |"""

CAVEATS = [
    "The workload is public SWE-agent traces: single-lane coding tasks, not every agent's "
    "traffic (a session is one trajectory; there is no fan-out and no parallel tool use).",
    "The scenario is long agent prompts on prefill-bound models, chosen to show the difference "
    "clearly. It is not a claim about all traffic, and the models were picked from "
    "single-request measurements only, never from a routing result.",
    "Simulation (part 1): prefill is serialized per replica (first come, first served) and "
    "decode is independent per request (constant seconds per output token whatever the "
    "batch). Both are assumptions, not measurements.",
    "The tool-gap distribution (a lognormal; its two parameters are in the config) was fitted "
    "on private traffic, and the gaps include the recording server's response time.",
    "The service constants a, b, c were filled in after part 2, from part 2 measurements; "
    "they are the only values not frozen before the runs.",
    "TOK is token-prefix routing (SGLang-style, from router history): it decides from the "
    "router's own history of what it sent where, not from KV-cache events reported by the "
    "replicas, and follows its longest block match only when that match covers at least 50% of "
    "the prompt's blocks (else least-loaded), as SGLang's cache-aware router does. Routers that "
    "read the replicas' real cache state could do better; TOK is not a model of any product.",
    "The simulator serializes prefill per replica, so a concurrent same-prefix request waits "
    "and then hits; vLLM batches prefill chunks and may recompute it instead.",
    "Part 3: routing inside OpenRouter and inside each provider is not observable. Arms OR and "
    "OR-K measure what a gateway does with or without a session key, not why. TTFT is "
    "compared within a provider only, never across providers.",
    "A request that gets no ids is routed by least-loaded in every policy, like the overload "
    "fallback; the counts of `no_ids`, `no_tokens`, `miss`, `overload` and errors are in every "
    "table.",
    "Part 3's bar uses a price-normalised cost (each request's cost divided by what its provider "
    "would charge for the same prompt uncached), because the providers' prices differ: a raw "
    "cost difference could come from which providers an arm happened to use. Raw costs are "
    "reported alongside.",
    "A 20-session provisional smoke (placeholder service constants) was run before config v1 "
    "was committed; no v1 value changed after it; the TOK threshold (R20) was added after it, "
    "before any real run.",
]

TTFT_NOTE_P3 = (
    "TTFT columns are blank on purpose: the arms reach the providers in different mixes and "
    "providers' latencies differ, so a TTFT compared across arms would measure the provider mix, "
    "not routing. TTFT is compared within a provider only (hits against misses), below."
)


# workload_summary.json keys that are not build counts
WORKLOAD_FACTS = ("workload_sha256", "working_set_tokens")


def working_set_line(
    working_set: int | None, cache_tokens: int | None, replicas: int | None
) -> str:
    """How the workload's distinct prompt blocks compare with one replica's cache and with all."""
    if not working_set or not cache_tokens:
        return f"Working set against cache: {NA} (cache size or working set not recorded)."
    one = working_set / cache_tokens
    text = (
        f"Working set {working_set} tokens (distinct 16-token prompt blocks over every turn) "
        f"against a cache of {cache_tokens} tokens per replica: {one:.2f}x one replica's cache"
    )
    if replicas:
        text += f", {one / replicas:.2f}x the {replicas} replicas' caches together"
    return text + "."


def workload_check(built: str | None, used: dict[str, str | None]) -> str:
    """One line: the built workload's hash, and which result files ran on another workload."""
    if built is None:
        return f"Workload SHA-256: {NA} (no workload_summary.json)."
    other = sorted(name for name, h in used.items() if h != built)
    line = f"Workload SHA-256 (`workload.jsonl` as built): `{built}`."
    if not used:
        return line
    if other:
        return (
            line
            + " Result files run on another or an unrecorded workload: "
            + ", ".join(f"`{n}`" for n in other)
            + "."
        )
    return line + " Every result file records this hash."


def _pct(v) -> str:
    return NA if v is None else f"{v * 100:.1f}%"


def _sec(v) -> str:
    return NA if v is None else f"{v:.3f}"


def _num(v, nd: int = 3) -> str:
    return NA if v is None else f"{v:.{nd}f}"


def _ordered(names, order) -> list[str]:
    return [n for n in order if n in names] + sorted(n for n in names if n not in order)


def _row(cells) -> str:
    return "| " + " | ".join(str(c) for c in cells) + " |"


def _table(header: list[str], rows: list[list]) -> str:
    return "\n".join([_row(header), _row(["---"] * len(header)), *(_row(r) for r in rows)])


def policy_table(
    summary: dict[str, dict], names, *, route: dict | None = None, blank_ttft: bool = False
) -> str:
    """One row per policy/arm. `route` overrides route_us_p50 (None for every row = n/a).

    `blank_ttft` leaves the TTFT cells empty (part 3: TTFT is not comparable across arms).
    """
    header = [
        "policy", "requests", "cached share", "recomputed tokens", "TTFT p50 (s)",
        "TTFT p95 (s)", "imbalance", "routing p50 (us)", "no_ids", "no_tokens", "miss",
        "overload", "error", "evicted tokens",
    ]  # fmt: skip
    rows = []
    for n in names:
        s = summary[n]
        r = s["route_us_p50"] if route is None else route.get(n)
        rows.append([
            n, s["requests"], _pct(s["cached_share"]), s["recomputed_tokens"],
            "" if blank_ttft else _sec(s["ttft_p50"]),
            "" if blank_ttft else _sec(s["ttft_p95"]), _num(s["imbalance"], 2),
            _num(r, 1), s["no_ids"], s["no_tokens"], s["miss"], s["overload"], s["error"],
            NA if s.get("evicted_tokens") is None else s["evicted_tokens"],
        ])  # fmt: skip
    return _table(header, rows)


def _sweep(cells: dict[str, tuple[dict, dict]], cfg: dict) -> str:
    """Cached share / TTFT p50 by replicas x cache x rate, policies as columns, per output mode."""
    guard = cfg["committed"]["guard"]
    caches = list(cfg["sim"]["cache_tokens"])
    rates = list(cfg["rate_per_s"])
    out = []
    for mode in ("fixed", "real"):
        sel = [
            (s, summ)
            for summ, s in cells.values()
            if s.get("output") == mode and s.get("guard") == guard
        ]
        if not sel:
            out.append(f"Output {mode}: {NOT_RUN}.\n")
            continue
        names = _ordered({p for _, summ in sel for p in summ}, POLICY_ORDER)

        def key(item, caches=caches, rates=rates):
            s = item[0]
            return (s["replicas"], caches.index(s["cache"]), rates.index(s["rate"]))

        rows = []
        for s, summ in sorted(sel, key=key):
            rows.append([
                s["replicas"], s["cache"], s["rate"],
                *(
                    f"{_pct(summ[p]['cached_share'])} / {_sec(summ[p]['ttft_p50'])}"
                    if p in summ else NA
                    for p in names
                ),
            ])  # fmt: skip
        out.append(
            f"Output {mode}, guard {guard}. Cells: cached share / TTFT p50 in seconds.\n\n"
            + _table(["replicas", "cache", "rate", *names], rows)
            + "\n"
        )
    return "\n".join(out)


def _guard_table(cells: dict[str, tuple[dict, dict]], cfg: dict) -> str:
    c = cfg["committed"]
    sel = [
        (s["guard"], summ)
        for summ, s in cells.values()
        if all(s.get(k) == c[k] for k in ("replicas", "cache", "rate", "output"))
    ]
    if len({g for g, _ in sel}) < 2:
        return f"Guard sweep: {NOT_RUN}.\n"
    rows = [
        [
            g,
            *(
                f"{_pct(summ[p]['cached_share'])} / {_sec(summ[p]['ttft_p50'])}"
                for p in ("KC", "KP")
            ),
        ]
        for g, summ in sorted(sel, key=lambda x: x[0])
        if "KC" in summ and "KP" in summ
    ]
    return (
        "Guard sweep at the committed setting. Cells: cached share / TTFT p50 in seconds.\n\n"
        + _table(["guard", "KC", "KP"], rows)
        + "\n"
    )


def _provider_ttft(arms: dict[str, tuple[dict, dict, list]]) -> str:
    """TTFT p50 of hits (cached_tokens > 0) vs misses (cached_tokens == 0) per provider,
    pooled over arms: a cache hit's effect on latency, measured within one provider."""
    hits: dict[str, list[float]] = {}
    misses: dict[str, list[float]] = {}
    for _, setting, records in arms.values():
        providers = setting.get("providers") or []
        for r in records:
            if r.error is not None or r.ttft_s is None or r.cached_tokens is None:
                continue
            name = _provider_of(r.replica, providers)
            (hits if r.cached_tokens > 0 else misses).setdefault(name, []).append(r.ttft_s)
            (misses if r.cached_tokens > 0 else hits).setdefault(name, [])
    if not hits:
        return f"TTFT per provider: {NA} (no successful request with cached tokens reported).\n"

    def p50(xs: list[float]) -> str:
        return _sec(float(np.percentile(xs, 50))) if xs else NA

    rows = [
        [name, len(hits[name]), p50(hits[name]), len(misses[name]), p50(misses[name])]
        for name in sorted(hits)
    ]
    return (
        "TTFT per provider, all arms pooled: requests with cached tokens (hits) against "
        "requests without (misses).\n\n"
        + _table(["provider", "hits", "TTFT p50 hits (s)", "misses", "TTFT p50 misses (s)"], rows)
        + "\n"
    )


def _prices_table(arms: dict[str, tuple[dict, dict, list]]) -> str:
    prices = next((s.get("prices") for _, s, _ in arms.values() if s.get("prices")), None)
    if not prices:
        return f"Provider prices: {NA} (not recorded for these results).\n"

    def per_mtok(v) -> str:
        return NA if v is None else f"{v * 1e6:.4f}"

    rows = [
        [p, per_mtok(v.get("prompt")), per_mtok(v.get("cache_read"))] for p, v in prices.items()
    ]
    return (
        "Provider prices read from OpenRouter at the start of the run (USD per million tokens):"
        "\n\n" + _table(["provider", "prompt", "cache read"], rows) + "\n"
    )


def _part3_section(arms: dict[str, tuple[dict, dict, list]], verdict: dict) -> str:
    names = _ordered(arms, ARM_ORDER)
    summary = {n: arms[n][0] for n in names}
    route = {n: summary[n]["route_us_p50"] if arms[n][1].get("route_timing") == "measured" else None
             for n in names}  # fmt: skip
    lines = [policy_table(summary, names, route=route, blank_ttft=True), "", TTFT_NOTE_P3, ""]
    # cost on the (session, turn) pairs that succeeded, with a cost index, in every arm
    costs = [{(s, t): c for s, t, c in summary[n]["cost_pairs"]} for n in names]
    index = [{(s, t): x for s, t, x in summary[n].get("index_pairs", [])} for n in names]
    keysets = [set(c) & set(i) for c, i in zip(costs, index, strict=True)]
    shared = set.intersection(*keysets) if keysets else set()
    rows = []
    for n, cost, idx in zip(names, costs, index, strict=True):
        rows.append([
            n, len(shared), len(cost) - len(shared),
            f"{sum(cost[k] for k in shared):.6f}" if shared else NA,
            f"{sum(idx[k] for k in shared):.3f}" if shared else NA,
            _pct(summary[n]["prediction_agreement"]), summary[n]["error"],
        ])  # fmt: skip
    lines += [
        "Cost on the (session, turn) pairs that succeeded in every arm. Cost is in USD as the "
        "provider response reports it; the cost index sums, per request, cost / (prompt tokens x "
        "the serving provider's uncached prompt price), so 1.0 per request means billed as if "
        "nothing was cached, whatever the provider's prices.\n",
        _table(
            [
                "arm",
                "pairs used",
                "pairs dropped",
                "cost total (USD)",
                "cost index total",
                "prediction agreement",
                "errors",
            ],
            rows,
        ),
        "",
        _prices_table(arms),
    ]
    p3 = verdict["part3"]
    if "pairs_used" in p3:
        lines += [
            f"Bar comparison KC-P vs RR-P: {p3['pairs_used']} pairs used, "
            f"{p3['rr_p_pairs_dropped']} dropped from RR-P, {p3['kc_p_pairs_dropped']} from KC-P.",
            "",
        ]
    prov_rows = []
    for n in names:
        _, setting, records = arms[n]
        providers = setting.get("providers") or []
        # records carry the provider's index in the config's order; -1 is not reported
        counts = Counter(_provider_of(r.replica, providers) for r in records)
        prov_rows.append([n, ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or NA])
    lines += [
        "Provider used per arm (requests):\n",
        _table(["arm", "providers"], prov_rows),
        "",
        _provider_ttft(arms),
    ]
    return "\n".join(lines)


def _route_note(measured: bool) -> str:
    return (
        "Routing time is measured live."
        if measured
        else f"Routing time: {NA} (not recorded for these results)."
    )


def _provider_of(idx: int, providers: list[str]) -> str:
    return providers[idx] if 0 <= idx < len(providers) else "not reported"


def _bar_rows(verdict: dict, bar_cfg: dict) -> list[list]:
    p1, p2, p3 = verdict["part1"], verdict["part2"], verdict["part3"]
    rows = []
    if p1["status"] in (NOT_RUN, "not comparable"):
        rows.append(
            [
                "Part 1 (simulation): best of KC/KP beats RR on cached share and TTFT p50",
                p1.get("reason") or p1["status"],
                p1["status"],
            ]
        )
    else:
        rows.append([
            "Part 1 (simulation): best of KC/KP beats RR on cached share and on TTFT p50",
            f"cached share {_pct(p1['best_cached_share'])} vs RR {_pct(p1['rr_cached_share'])}; "
            f"TTFT p50 {_sec(p1['best_ttft_p50'])} s vs RR {_sec(p1['rr_ttft_p50'])} s",
            p1["status"],
        ])  # fmt: skip
    crit2 = (
        f"Part 2 (GPUs): KC or KP at least {bar_cfg['share_points'] * 100:.0f} points more cached "
        f"share than RR and TTFT p50 at most {(1 - bar_cfg['ttft_drop']) * 100:.0f}% of RR's, "
        "on the (session, turn) pairs both served"
    )
    if "per_policy" not in p2:
        rows.append([crit2, p2.get("reason") or p2["status"], p2["status"]])
    else:
        errors = p2.get("errors") or {}
        for p, d in p2["per_policy"].items():
            crit = (
                f"Part 2 (GPUs): {p}: share gain at least {bar_cfg['share_points'] * 100:.0f} "
                f"points and TTFT ratio at most {1 - bar_cfg['ttft_drop']:.2f}, shared pairs"
            )
            errs = f"errors RR {errors.get('RR', NA)}, {p} {errors.get(p, NA)}"
            if "share_gain" not in d:
                rows.append([crit, f"no shared successful pairs; {errs}", "not comparable"])
                continue
            rows.append([
                crit,
                f"share gain {d['share_gain'] * 100:.1f} points; TTFT ratio {d['ttft_ratio']:.3f}; "
                f"{d['pairs_used']} shared pairs ({d['rr_pairs_dropped']} dropped from RR, "
                f"{d['pairs_dropped']} from {p}); {errs}",
                "pass" if d["passed"] else "fail",
            ])  # fmt: skip
    crit3 = (
        f"Part 3 (providers): KC-P price-normalised cost (cost index) at most "
        f"{1 - bar_cfg['cost_drop']:.2f} x RR-P's on the shared pairs"
    )
    if p3["status"] in (NOT_RUN, "not comparable"):
        rows.append([crit3, p3.get("reason") or p3["status"], p3["status"]])
    else:
        rows.append([
            crit3,
            f"cost index KC-P {p3['kc_p_index']:.3f} vs RR-P {p3['rr_p_index']:.3f}; ratio "
            f"{_num(p3['index_ratio'])}. Raw cost KC-P {p3['kc_p_cost_usd']:.6f} USD vs RR-P "
            f"{p3['rr_p_cost_usd']:.6f} USD; ratio {_num(p3['cost_ratio'])}. "
            f"{p3['pairs_used']} pairs",
            p3["status"],
        ])  # fmt: skip
    return rows


def render_report(
    *,
    config_name: str,
    cfg: dict,
    verdict: dict,
    part1_cells: dict[str, tuple[dict, dict]],
    part1_timing: dict[str, dict] | None,
    part2: tuple[dict, dict] | None,
    part3: dict[str, tuple[dict, dict, list]] | None,
    # per arm: summary, setting, every record (Record objects)
    workload_counts: dict | None,
    fit: dict | None = None,  # results/<config>/fit.json, written by `kvbench fit`
    provisional: bool = False,
) -> str:
    d = cfg["dataset"]
    sel = cfg["selection"]
    committed = cfg["committed"]
    committed_name = _cell_name(committed)
    L: list[str] = [f"# kvsig routing benchmark: report for config `{config_name}`", ""]
    if provisional:
        L += [
            "> PROVISIONAL: smoke-test output with provisional service constants; not a result.",
            "",
        ]
    met = verdict["met"]
    L += [f"met: **{'yes' if met else 'no'}**", ""]

    setting2 = part2[1] if part2 else {}
    setting3 = next((st for _, st, _ in part3.values()), {}) if part3 else {}
    p2_scale = (
        f"{setting2.get('replicas', NA)} replicas, {setting2.get('sessions', NA)} sessions"
        if part2
        else NOT_RUN
    )
    p3_scale = (
        f"{len(setting3.get('providers') or []) or NA} providers, "
        f"{setting3.get('sessions', NA)} sessions"
        if part3
        else NOT_RUN
    )
    L += ["## Method", ""]
    licence = "CC BY 4.0" if d["name"] == "nebius-openhands" else "see the dataset card"
    L += [
        f"- **Workload source.** `{d['repo']}`, split `{d['split']}`, revision `{d['revision']}`, "
        f"first {d['limit']} rows scanned. Licence: {licence}; attribution to the dataset's "
        "publishers (Nebius). The workload derived from it keeps that licence and attribution.",
        f"- **Session selection.** One trajectory per task instance. Sessions in order of "
        f"{sel['order'].replace('_', ' ')} (by last-prompt length), kept when the last prompt has "
        f"at least {sel['min_last_prompt_tokens']} tokens, until {sel['keep']} are kept. "
        f"Sessions longer than {cfg['max_prompt_tokens']} tokens: rule `{cfg['long_sessions']}`. "
        f"Tokenizer `{cfg['tokenizer']['id']}` at revision `{cfg['tokenizer']['revision']}`.",
        "- **Replay.** A trajectory with n assistant turns becomes n requests; request k carries "
        "every message before assistant turn k as an OpenAI Chat Completions body with the "
        "trajectory's tools. Sessions start as a Poisson process; turn k+1 is sent when turn k's "
        "response has arrived plus a tool gap drawn from a lognormal (mu "
        f"{cfg['gap']['mu']}, sigma {cfg['gap']['sigma']}), pre-drawn from seed {cfg['seed']} so "
        "every policy sees the same gaps. Live parts use streaming, a fixed small `max_tokens` "
        "and the dataset's assistant text in later turns.",
        "- **Routing.** One implementation of every policy, used by all three parts; `kvsig` with "
        "a fixed benchmark key. Policies:",
        "",
        POLICY_TABLE,
        "",
        "- **Part 1 (simulation).** Replicas with a block-16 LRU prefix cache of fixed token "
        "capacity and a queue of `max_seqs` concurrent sequences; prefill = a + b x uncached "
        "tokens, decode = c x output tokens. Sweep: replicas, cache size, arrival rate, output "
        "mode (fixed as in part 2, and real dataset lengths), and a guard-bound sweep.",
        f"- **Part 2 (GPUs).** One vLLM server per GPU ({p2_scale}), same model and flags on "
        "each, prefix caching on, an async router on a separate machine running the same policy "
        "code. Before the first policy every server gets one warm-up request and every prefix "
        "cache is reset; each policy then starts from reset caches. Measured: TTFT per request "
        "at the client, cached tokens from usage details, per-replica load.",
        "- **Part 3 (providers).** One open model on several OpenRouter providers that report "
        f"cached tokens ({p3_scale}). Arms, run at the same time on one schedule under one "
        "budget, each on its own nonce-salted copy of the sessions:",
        "",
        ARM_TABLE,
        "",
        "  `max_tokens` is 1. Only open-model providers with automatic caching; no "
        "`cache_control` breakpoints.",
    ]
    if workload_counts:
        L += [
            "",
            "Workload build counts: "
            + ", ".join(f"{k} {v}" for k, v in workload_counts.items() if k not in WORKLOAD_FACTS)
            + ".",
        ]
        if "conv_collisions" in workload_counts:
            L += [
                "",
                f"Kept sessions whose first turn has the same kvsig `conv` as another kept "
                f"session's: {workload_counts['conv_collisions']} (KC routes such sessions as "
                "one conversation).",
            ]
    used: dict[str, str | None] = {}
    for name, (_, st) in part1_cells.items():
        used[f"part1/{name}"] = st.get("workload_sha256")
    if part2:
        used["part2"] = part2[1].get("workload_sha256")
    for arm, (_, st, _) in (part3 or {}).items():
        used[f"part3/{arm}"] = st.get("workload_sha256")
    L += ["", workload_check((workload_counts or {}).get("workload_sha256"), used)]
    working_set = (workload_counts or {}).get("working_set_tokens")
    L += [""]

    L += ["## Config", "", "The committed config, frozen before any run except `service`:", ""]
    L += ["```json", json.dumps(cfg, indent=2), "```", ""]
    if fit:
        L += [_fit_text(fit), ""]
    elif all(cfg["service"].get(k) is not None for k in "abc"):
        s = cfg["service"]
        L += [
            f"Service constants (fitted from part 2): a = {s['a']:.6f} s, b = {s['b']:.3e} "
            f"s/token, c = {s['c']:.6f} s/token.",
            "",
        ]

    L += [f"## {PART_LABEL[1]}", ""]
    committed_cell = part1_cells.get(committed_name)
    if committed_cell is None:
        L += [f"Committed setting: {NOT_RUN}.", ""]
    else:
        summ, setting = committed_cell
        names = _ordered(summ, POLICY_ORDER)
        timing = None
        if part1_timing:
            timing = {n: part1_timing[n]["route_us_p50"] for n in part1_timing}
        L += [
            f"Part 1 (simulation), committed setting `{committed_name}` "
            f"(replicas {committed['replicas']}, cache {committed['cache']}, rate "
            f"{committed['rate']}, output {committed['output']}, guard {committed['guard']}). "
            "Routing time is from the timing pass (no precomputed tokens) only; "
            f"{NA} where that pass was not run.",
            "",
            policy_table(summ, names, route=timing or {}),
            "",
            working_set_line(
                working_set,
                setting.get("cache_tokens", cfg["sim"]["cache_tokens"].get(committed["cache"])),
                committed["replicas"],
            )
            + " Evicted tokens are counted by the simulator only.",
            "",
        ]
    L += ["### Part 1 (simulation): sweep", ""]
    L += [_sweep(part1_cells, cfg) if part1_cells else f"{NOT_RUN}.\n"]
    L += ["### Part 1 (simulation): guard sweep", "", _guard_table(part1_cells, cfg)]

    L += [f"## {PART_LABEL[2]}", ""]
    if part2 is None:
        L += [f"Part 2 (GPUs): {NOT_RUN}.", ""]
    else:
        summ, setting = part2
        bits = [
            f"replicas {setting.get('replicas', NA)}",
            f"sessions {setting.get('sessions', NA)}",
        ]
        if setting.get("fixed_output_tokens"):
            bits.append(f"fixed output {setting['fixed_output_tokens']} tokens")
        model = setting.get("served_model") or cfg["part2"].get("model")
        if model:
            bits.append(f"model `{model}`")
        L += [
            f"Part 2 (GPUs), committed setting ({', '.join(bits)}), vLLM "
            f"{cfg['part2']['vllm_version']}, flags: {' '.join(cfg['part2']['flags'])}. "
            + _route_note(setting.get("route_timing") == "measured")
            + (
                " TOK's routing time is the measured time to tokenize the prompt plus the time "
                "to hash and match its blocks."
                if setting.get("route_timing") == "measured" and "TOK" in summ
                else ""
            )
            + (
                f" Policies ran in this order: {', '.join(setting['policy_order'])}."
                if setting.get("policy_order")
                else ""
            ),
            "",
            policy_table(
                summ,
                _ordered(summ, POLICY_ORDER),
                route=None if setting.get("route_timing") == "measured" else {},
            ),
            "",
            working_set_line(working_set, setting.get("kv_cache_tokens"), setting.get("replicas")),
            "",
        ]

    L += [f"## {PART_LABEL[3]}", ""]
    if not part3:
        L += [f"Part 3 (providers): {NOT_RUN}.", ""]
    else:
        model = next((s.get("model") for _, s, _ in part3.values() if s.get("model")), None)
        provs = next((s.get("providers") for _, s, _ in part3.values() if s.get("providers")), None)
        L += [
            f"Part 3 (providers), model `{model or cfg['part3'].get('model') or NA}`, providers "
            f"{', '.join(provs or cfg['part3'].get('providers') or []) or NA}, sessions "
            f"{setting3.get('sessions', NA)}. "
            + _route_note(any(s.get("route_timing") == "measured" for _, s, _ in part3.values())),
            "",
            _part3_section(part3, verdict),
        ]

    L += ["## Bar", "", "Defined before any run, committed with the config.", ""]
    L += [_table(["criterion", "values", "result"], _bar_rows(verdict, cfg["bar"])), ""]
    L += [
        "Part 3's criterion uses the price-normalised cost index, not raw USD, because the "
        "providers' prices differ; the raw cost ratio is shown beside it. Parts 2 and 3 compare "
        "policies only on the (session, turn) pairs that succeeded in both, and a part whose "
        "result files were not run in one setting is not comparable.",
        "",
        f"met: **{'yes' if met else 'no'}** (all three parts must pass; a part not run or not "
        "comparable fails).",
        "",
    ]

    L += ["## Caveats", ""]
    L += [f"{i}. {c}" for i, c in enumerate(CAVEATS, 1)]
    earlier = cfg.get("earlier_configs") or []
    L += ["", "## Earlier configs that did not meet the bar", ""]
    if earlier:
        L += [f"- `{e['config']}`: {e['change']}" for e in earlier]
    else:
        L += ["None: this is the first config."]
    L += [""]
    return "\n".join(L)


def _fit_text(fit: dict) -> str:
    """The service-constant fit as `kvbench fit` recorded it (results/<config>/fit.json)."""
    return (
        f"Service constants (fitted from part 2 by `kvbench fit`): a = {fit['a']:.6f} s, "
        f"b = {fit['b']:.3e} s/token (R² {fit['r2_prefill']:.4f}; records used: "
        f"{fit['prefill_selection']}), c = {fit['c']:.6f} s/token (R² {fit['r2_decode']:.4f}; "
        f"{fit['decode_records']} calibration records, {fit['decode_requested_count']} of them "
        "with the requested output length because the server reported no usage)."
    )


def _cell_name(cell: dict) -> str:
    return f"r{cell['replicas']}_{cell['cache']}_{cell['rate']}_{cell['output']}_g{cell['guard']}"
