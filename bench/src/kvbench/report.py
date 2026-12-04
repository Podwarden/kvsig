"""Render the publishable Markdown report from summaries. Pure: no file or network access."""

from __future__ import annotations

import json
from collections import Counter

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
| TOK | Token-block hashes: tokenize, pick the replica whose cache holds the longest block-hash match | tokenizer and chat template; upper bound |"""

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
    "TOK decides from the router's own history of what it sent where, not from KV-cache "
    "events reported by the replicas; it is an upper bound on what tokenizing routers can do "
    "from router-side knowledge, not a model of any product.",
    "Part 3: routing inside OpenRouter and inside each provider is not observable. Arms OR and "
    "OR-K measure what a gateway does with or without a session key, not why. TTFT is "
    "compared within a provider only, never across providers.",
    "A request that gets no ids is routed by least-loaded in every policy, like the overload "
    "fallback; the counts of `no_ids`, `no_tokens`, `miss`, `overload` and errors are in every "
    "table.",
]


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


def policy_table(summary: dict[str, dict], names, *, route: dict | None = None) -> str:
    """One row per policy/arm. `route` overrides route_us_p50 (None for every row = n/a)."""
    header = [
        "policy", "requests", "cached share", "recomputed tokens", "TTFT p50 (s)",
        "TTFT p95 (s)", "imbalance", "routing p50 (us)", "no_ids", "no_tokens", "miss",
        "overload", "error",
    ]  # fmt: skip
    rows = []
    for n in names:
        s = summary[n]
        r = s["route_us_p50"] if route is None else route.get(n)
        rows.append([
            n, s["requests"], _pct(s["cached_share"]), s["recomputed_tokens"],
            _sec(s["ttft_p50"]), _sec(s["ttft_p95"]), _num(s["imbalance"], 2),
            _num(r, 1), s["no_ids"], s["no_tokens"], s["miss"], s["overload"], s["error"],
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


def _part3_section(arms: dict[str, tuple[dict, dict, list[int]]], verdict: dict) -> str:
    names = _ordered(arms, ARM_ORDER)
    summary = {n: arms[n][0] for n in names}
    route = {n: summary[n]["route_us_p50"] if arms[n][1].get("route_timing") == "measured" else None
             for n in names}  # fmt: skip
    lines = [policy_table(summary, names, route=route), ""]
    # cost on the (session, turn) pairs that succeeded in every arm that has costs
    pair_sets = [{(s, t): c for s, t, c in summary[n]["cost_pairs"]} for n in names]
    shared = set.intersection(*(set(p) for p in pair_sets)) if pair_sets else set()
    rows = []
    for n, pairs in zip(names, pair_sets, strict=True):
        total = sum(pairs[k] for k in shared)
        rows.append([
            n, len(shared), len(pairs) - len(shared), f"{total:.6f}" if shared else NA,
            _pct(summary[n]["prediction_agreement"]), summary[n]["error"],
        ])  # fmt: skip
    lines += [
        "Cost totals on the (session, turn) pairs that succeeded in every arm "
        "(USD, as reported by the provider response):\n",
        _table(
            [
                "arm",
                "pairs used",
                "pairs dropped",
                "cost total (USD)",
                "prediction agreement",
                "errors",
            ],
            rows,
        ),
        "",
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
        _, setting, replicas = arms[n]
        providers = setting.get("providers") or []
        # records carry the provider's index in the config's order; -1 is not reported
        counts = Counter(_provider_of(r, providers) for r in replicas)
        prov_rows.append([n, ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or NA])
    lines += [
        "Provider used per arm (requests):\n",
        _table(["arm", "providers"], prov_rows),
        "",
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
    if p1["status"] == NOT_RUN:
        rows.append(
            [
                "Part 1 (simulation): best of KC/KP beats RR on cached share and TTFT p50",
                NOT_RUN,
                NOT_RUN,
            ]
        )
    else:
        rows.append([
            "Part 1 (simulation): best of KC/KP beats RR on cached share and on TTFT p50",
            f"cached share {_pct(p1['best_cached_share'])} vs RR {_pct(p1['rr_cached_share'])}; "
            f"TTFT p50 {_sec(p1['best_ttft_p50'])} s vs RR {_sec(p1['rr_ttft_p50'])} s",
            p1["status"],
        ])  # fmt: skip
    if p2["status"] == NOT_RUN:
        rows.append([
            f"Part 2 (GPUs): KC or KP at least {bar_cfg['share_points'] * 100:.0f} points more cached "
            f"share than RR and TTFT p50 at most {(1 - bar_cfg['ttft_drop']) * 100:.0f}% of RR's",
            NOT_RUN, NOT_RUN,
        ])  # fmt: skip
    else:
        for p, d in p2["per_policy"].items():
            rows.append([
                f"Part 2 (GPUs): {p}: share gain at least {bar_cfg['share_points'] * 100:.0f} points "
                f"and TTFT ratio at most {1 - bar_cfg['ttft_drop']:.2f}",
                f"share gain {d['share_gain'] * 100:.1f} points; TTFT ratio {d['ttft_ratio']:.3f}",
                "pass" if d["passed"] else "fail",
            ])  # fmt: skip
    crit3 = (
        f"Part 3 (providers): KC-P cost at most {1 - bar_cfg['cost_drop']:.2f} x RR-P's "
        "on the shared pairs"
    )
    if p3["status"] in (NOT_RUN, "not comparable"):
        rows.append([crit3, p3["status"], p3["status"]])
    else:
        rows.append([
            crit3,
            f"KC-P {p3['kc_p_cost_usd']:.6f} USD vs RR-P {p3['rr_p_cost_usd']:.6f} USD; "
            f"ratio {_num(p3['cost_ratio'])}; {p3['pairs_used']} pairs",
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
    part3: dict[str, tuple[dict, dict, list[int]]] | None,
    # per arm: summary, setting, replica index of every record
    workload_counts: dict | None,
    fit_note: str | None = None,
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
        "- **Part 2 (GPUs).** One vLLM server per GPU (four replicas), same model and flags on "
        "each, prefix caching on, an async router on a separate machine running the same policy "
        "code. Measured: TTFT per request at the client, cached tokens from usage details, "
        "per-replica load.",
        "- **Part 3 (providers).** One open model on several OpenRouter providers that report "
        "cached tokens. Arms, each on its own nonce-salted copy of the sessions:",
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
            + ", ".join(f"{k} {v}" for k, v in workload_counts.items())
            + ".",
        ]
    L += [""]

    L += ["## Config", "", "The committed config, frozen before any run except `service`:", ""]
    L += ["```json", json.dumps(cfg, indent=2), "```", ""]
    if fit_note:
        L += [fit_note, ""]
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
        ]
    L += ["### Part 1 (simulation): sweep", ""]
    L += [_sweep(part1_cells, cfg) if part1_cells else f"{NOT_RUN}.\n"]
    L += ["### Part 1 (simulation): guard sweep", "", _guard_table(part1_cells, cfg)]

    L += [f"## {PART_LABEL[2]}", ""]
    if part2 is None:
        L += [f"Part 2 (GPUs): {NOT_RUN}.", ""]
    else:
        summ, setting = part2
        bits = [f"replicas {setting.get('replicas', NA)}"]
        if setting.get("fixed_output_tokens"):
            bits.append(f"fixed output {setting['fixed_output_tokens']} tokens")
        model = setting.get("served_model") or cfg["part2"].get("model")
        if model:
            bits.append(f"model `{model}`")
        L += [
            f"Part 2 (GPUs), committed setting ({', '.join(bits)}), vLLM "
            f"{cfg['part2']['vllm_version']}, flags: {' '.join(cfg['part2']['flags'])}. "
            + _route_note(setting.get("route_timing") == "measured"),
            "",
            policy_table(
                summ,
                _ordered(summ, POLICY_ORDER),
                route=None if setting.get("route_timing") == "measured" else {},
            ),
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
            f"{', '.join(provs or cfg['part3'].get('providers') or []) or NA}. "
            + _route_note(any(s.get("route_timing") == "measured" for _, s, _ in part3.values())),
            "",
            _part3_section(part3, verdict),
        ]

    L += ["## Bar", "", "Defined before any run, committed with the config.", ""]
    L += [_table(["criterion", "values", "result"], _bar_rows(verdict, cfg["bar"])), ""]
    L += [
        f"met: **{'yes' if met else 'no'}** (all three parts must pass; a part not run fails).",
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


def _cell_name(cell: dict) -> str:
    return f"r{cell['replicas']}_{cell['cache']}_{cell['rate']}_{cell['output']}_g{cell['guard']}"
