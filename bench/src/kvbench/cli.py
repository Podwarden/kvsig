"""`kvbench` command line. Adding a subcommand is one function plus one `register` call."""

from __future__ import annotations

import argparse
import json
import sys
from array import array
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict
from pathlib import Path

import kvsig

from kvbench import datasets
from kvbench.metrics import bar, summarize
from kvbench.policies import make
from kvbench.sim import Record, SimSettings, simulate
from kvbench.tokens import Tokenizer, fill_output_tokens
from kvbench.workload import (
    Session,
    apply_length_rule,
    dedupe_by_task,
    gap_sampler,
    malformed,
    read_workload,
    schedule,
    trajectory_to_session,
    write_workload,
)

POLICIES = ("RR", "LL", "HDR", "KC", "KP", "TOK")
SCAFFOLD = "openhands"
DEFAULT_CONFIG = "config/v1.json"

# --- shared helpers ---------------------------------------------------------------------------


def load_config(path: str | Path) -> dict:
    return json.loads(Path(path).read_text())


def results_dir(args: argparse.Namespace, *, provisional: bool = False) -> Path:
    """`<results-dir>/<config name>`; provisional smoke outputs go one level down."""
    d = Path(args.results_dir) / Path(args.config).stem
    return d / "provisional" if provisional else d


def _write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")


class CachedTokenizer:
    """Tokenizes each request body once per process; a sweep replays the same turns many times."""

    def __init__(self, tok: Tokenizer):
        self._tok = tok
        self._memo: dict[tuple[int, bool], array] = {}

    def prompt_tokens(self, body: dict, add_generation_prompt: bool = True):
        key = (id(body), add_generation_prompt)
        if key not in self._memo:
            self._memo[key] = array("I", self._tok.prompt_tokens(body, add_generation_prompt))
        return self._memo[key]

    def count(self, text: str) -> int:
        return self._tok.count(text)

    def render(self, body: dict, add_generation_prompt: bool = True) -> str:
        return self._tok.render(body, add_generation_prompt)


# --- build-workload ---------------------------------------------------------------------------


def select_sessions(
    rows: Iterable[dict], tok: Tokenizer, cfg: dict, keep: int | None = None
) -> tuple[list[Session], dict]:
    """Convert, dedupe, length-rule and select. Returns the kept sessions and the counts.

    Sessions are visited longest first by last-prompt characters (a cheap proxy, so only the
    visited ones are tokenized); each is length-ruled, then kept if its last prompt still has
    `min_last_prompt_tokens`, until `keep` are kept.
    """
    sel = cfg["selection"]
    keep = sel["keep"] if keep is None else keep
    counts = {"scanned": 0, "malformed": 0, "deduped": 0, "too_short": 0, "truncated": 0}
    sessions = []
    for row in rows:
        counts["scanned"] += 1
        if malformed(row):
            counts["malformed"] += 1
            continue
        sessions.append(
            trajectory_to_session(row, session_id=str(row["trajectory_id"]), scaffold=SCAFFOLD)
        )
    unique = dedupe_by_task(sessions)
    counts["deduped"] = len(sessions) - len(unique)
    unique.sort(key=lambda s: -s.turns[-1].prompt_chars)

    kept: list[Session] = []
    for s in unique:
        if len(kept) >= keep:
            break
        sizes: dict[int, int] = {}

        def count(body: dict, sizes=sizes) -> int:
            return sizes.setdefault(id(body), len(tok.prompt_tokens(body)))

        ruled, affected = apply_length_rule(
            [s],
            max_prompt_tokens=cfg["max_prompt_tokens"],
            rule=cfg["long_sessions"],
            count_tokens=count,
        )
        counts["truncated"] += affected
        if not ruled:
            continue
        last = count(ruled[0].turns[-1].body)
        if last < sel["min_last_prompt_tokens"]:
            counts["too_short"] += 1
            continue
        kept.append(fill_output_tokens(ruled[0], tok))
    counts["kept"] = len(kept)
    return kept, counts


def cmd_build_workload(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    d = cfg["dataset"]
    limit = d["limit"] if args.scan_limit is None else args.scan_limit
    rows = datasets.load(d["name"], d["split"], limit, Path(args.cache_dir))
    tok = Tokenizer(cfg["tokenizer"]["id"], cfg["tokenizer"]["revision"])
    kept, counts = select_sessions(rows, tok, cfg, args.keep)
    out = results_dir(args)
    out.mkdir(parents=True, exist_ok=True)
    write_workload(out / "workload.jsonl", kept)
    (out / "workload_summary.json").write_text(json.dumps(counts, indent=2) + "\n")
    print(json.dumps(counts))
    return 0


def _add_build_workload(p: argparse.ArgumentParser) -> None:
    p.add_argument("--scan-limit", type=int, help="override dataset.limit (rows scanned)")
    p.add_argument("--keep", type=int, help="override selection.keep")
    p.add_argument("--cache-dir", default=".cache/hf")


# --- sim --------------------------------------------------------------------------------------


def sweep_cells(cfg: dict, only_committed: bool) -> Iterator[dict]:
    """Settings to run: replicas x cache x rate x output x guard (each runs every policy)."""
    c = cfg["committed"]
    if only_committed:
        yield dict(c)
        return
    for n in cfg["sim"]["replicas"]:
        for cache in cfg["sim"]["cache_tokens"]:
            for rate in cfg["rate_per_s"]:
                for output in ("fixed", "real"):
                    for guard in cfg["guard_sweep"]:
                        yield {
                            "replicas": n,
                            "cache": cache,
                            "rate": rate,
                            "output": output,
                            "guard": guard,
                        }


def cell_name(cell: dict) -> str:
    return f"r{cell['replicas']}_{cell['cache']}_{cell['rate']}_{cell['output']}_g{cell['guard']}"


def run_cell(
    cell: dict, sessions: list[Session], cfg: dict, service: tuple[float, float, float], tok
) -> list[Record]:
    settings = SimSettings(
        replicas=cell["replicas"],
        cache_tokens=cfg["sim"]["cache_tokens"][cell["cache"]],
        max_seqs=cfg["sim"]["max_seqs"],
        a=service[0],
        b=service[1],
        c=service[2],
        output=cell["output"],
        fixed_output_tokens=cfg["fixed_output_tokens"],
    )
    seed = cfg["seed"]
    at = schedule(sessions, rate_per_s=cfg["rate_per_s"][cell["rate"]], seed=seed)
    out: list[Record] = []
    for name in POLICIES:
        policy = make(
            name, settings.replicas, guard=cell["guard"], key=kvsig.TEST_KEY, tokenizer=tok
        )
        # a fresh sampler with the same seed: every policy sees the same think times
        gap = gap_sampler(cfg["gap"]["mu"], cfg["gap"]["sigma"], seed)
        out.extend(simulate(at, policy, settings, gap, tok))
    return out


def cmd_sim(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    provisional = args.service_provisional is not None
    if provisional:
        service = tuple(float(x) for x in args.service_provisional.split(","))
        if len(service) != 3:
            print("--service-provisional takes a,b,c", file=sys.stderr)
            return 2
    else:
        service = tuple(cfg["service"].get(k) for k in "abc") if cfg["service"] else (None,) * 3
        if None in service:
            print(
                "config service is null; fit it or pass --service-provisional a,b,c",
                file=sys.stderr,
            )
            return 2
    work = results_dir(args)
    sessions = read_workload(Path(args.workload) if args.workload else work / "workload.jsonl")
    if args.limit is not None:
        sessions = sessions[: args.limit]
    tok = CachedTokenizer(Tokenizer(cfg["tokenizer"]["id"], cfg["tokenizer"]["revision"]))
    out = results_dir(args, provisional=provisional) / "part1"
    for cell in sweep_cells(cfg, args.only_committed):
        records = run_cell(cell, sessions, cfg, service, tok)  # type: ignore[arg-type]
        setting = {**cell, "service": list(service), "provisional": provisional}
        _write_jsonl(
            out / f"{cell_name(cell)}.jsonl", ({**asdict(r), "setting": setting} for r in records)
        )
        print(f"{cell_name(cell)}: {len(records)} records", flush=True)
    return 0


def _add_sim(p: argparse.ArgumentParser) -> None:
    p.add_argument("--only-committed", action="store_true", help="run just the committed setting")
    p.add_argument(
        "--service-provisional", help="a,b,c seconds; overrides null service, smoke only"
    )
    p.add_argument("--workload", help="workload.jsonl (default: results/<config>/workload.jsonl)")
    p.add_argument("--limit", type=int, help="use only the first N sessions")


# --- report -----------------------------------------------------------------------------------


def read_records(path: Path) -> list[Record]:
    return read_records_with_setting(path)[0]


def read_records_with_setting(path: Path) -> tuple[list[Record], dict]:
    out, setting = [], {}
    for line in path.read_text().splitlines():
        row = json.loads(line)
        setting = row.pop("setting", None) or setting
        out.append(Record(**row))
    return out, setting


def format_table(summary: dict[str, dict]) -> str:
    cols = ("cached_share", "ttft_p50", "ttft_p95", "imbalance", "route_us_p50", "miss", "overload")

    def f(v) -> str:
        return "-" if v is None else f"{v:.3f}" if isinstance(v, float) else str(v)

    lines = ["policy " + " ".join(f"{c:>13}" for c in cols)]
    lines += [f"{n:<6} " + " ".join(f"{f(s[c]):>13}" for c in cols) for n, s in summary.items()]
    return "\n".join(lines)


def cmd_report(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    d = results_dir(args, provisional=args.provisional)
    files = sorted((d / "part1").glob("*.jsonl"))
    if not files:
        print(f"no part1 results under {d}", file=sys.stderr)
        return 1
    report: dict = {"part1": {}}
    for path in files:
        records, setting = read_records_with_setting(path)
        report["part1"][path.stem] = summarize(records, setting.get("replicas"))
        print(f"== {path.stem}\n{format_table(report['part1'][path.stem])}\n")
    committed = report["part1"].get(cell_name(cfg["committed"]))
    report["bar"] = bar(None, None, committed, **cfg["bar"])
    print("== bar")
    for k in ("part1", "part2", "part3"):
        print(f"{k}: {json.dumps(report['bar'][k])}")
    print(f"met: {report['bar']['met']}")
    (d / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    return 0


def _add_report(p: argparse.ArgumentParser) -> None:
    p.add_argument("--provisional", action="store_true", help="read results/<config>/provisional")


# --- registry ---------------------------------------------------------------------------------

COMMANDS: dict[str, tuple[Callable, Callable | None, str]] = {}


def register(name: str, run: Callable, configure: Callable | None = None, help: str = "") -> None:
    COMMANDS[name] = (run, configure, help)


register("build-workload", cmd_build_workload, _add_build_workload, "select and write sessions")
register("sim", cmd_sim, _add_sim, "run the simulator sweep")
register("report", cmd_report, _add_report, "summaries and bar verdict")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kvbench")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, (run, configure, help) in COMMANDS.items():
        p = sub.add_parser(name, help=help)
        p.add_argument("--config", default=DEFAULT_CONFIG)
        p.add_argument("--results-dir", default="results")
        if configure:
            configure(p)
        p.set_defaults(run=run)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    raise SystemExit(main())
