"""Command line interface: ``collage --help``."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .inventory import expand, load_config, load_xlsx
from .layout import leaves
from .rank import badness, params_from_args, parse_size, select_layouts
from .render import compile_pdf, write_json, write_tex
from .search import Candidate, SearchConfig, run_search

# options that belong to the invocation, not to the search: never taken from a stored candidates.json
INVOCATION_ONLY = ("candidates", "out", "no_compile", "jobs")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="collage", description="Find collage layouts with uniform gaps and a sharp border.")
    ap.add_argument("--inventory", "--xlsx", dest="xlsx", default="Bilderwand.xlsx",
                    help="inventory: Excel sheet (Format 'W x H', count) or TOML config such as "
                         "Bilderwand-LOMVIKEN.toml (picture formats + outer offset + scenarios)")
    ap.add_argument("--scenario", default=None,
                    help="scenario of a TOML inventory, e.g. S2 (default: the first one listed)")
    ap.add_argument("--target", default="180x120", help="target outer size WxH in cm")
    ap.add_argument("--tol", type=float, default=10.0, help="allowed deviation from the target size (cm)")
    ap.add_argument("--gap", type=float, default=None, help="fixed nominal gap (cm); default: free")
    ap.add_argument("--gap-min", type=float, default=1.5)
    ap.add_argument("--gap-max", type=float, default=6.0)
    ap.add_argument("--gap-step", type=float, default=0.5)
    ap.add_argument("--delta", type=float, default=0.5, help="harmless gap deviation (cm)")
    ap.add_argument("--slack-rule", choices=["even", "proportional"], default="even",
                    help="how unavoidable slack is spread over gaps: evenly, or proportional to neighbour size")
    ap.add_argument("--gap-mode", choices=["free", "per-run"], default="free",
                    help="free: the gap is an annealing variable; per-run: each run keeps one gap from the grid")
    ap.add_argument("--min-frames", type=int, default=10)
    ap.add_argument("--max-frames", type=int, default=None, help="use at most this many frames (default: all)")
    ap.add_argument("--frame-bonus", type=float, default=1.5, help="cost bonus per frame used")
    ap.add_argument("--frame-tiebreak", choices=["more", "none"], default="more",
                    help="ranking: among layouts with equal rounded score prefer more frames, or ignore the count")
    ap.add_argument("--reprint-cost", type=float, default=0.0,
                    help="cost per photo that has to be reprinted (TOML scenarios with reprints); "
                         "a reprint is then only used where it improves the layout")
    ap.add_argument("--cost-shape", choices=["huber", "linear"], default="huber")
    ap.add_argument("--hard-margin", type=float, default=10.0,
                    help="states further than tol+margin from the target size are rejected")
    ap.add_argument("--large-area", type=float, default=2000.0,
                    help="frames with at least this outer area (cm^2) count as large (default: the 40x50 frames)")
    ap.add_argument("--large-count", default=None, help="required number of large frames, e.g. 2-3 or 3")
    ap.add_argument("--large-apart", action="store_true",
                    help="keep large frames apart: penalise large frames that are direct neighbours and "
                         "centres closer than --large-min-dist")
    ap.add_argument("--large-min-dist", type=float, default=70.0, help="wanted centre distance of large frames (cm)")
    ap.add_argument("--entropy", type=float, default=0.0,
                    help="weight of the irregularity ('entropy') term; 0 = off, 40 is a good start")
    ap.add_argument("--stagger-tol", type=float, default=0.0,
                    help="entropy: frame edges closer than this (cm) count as aligned (default 0 = exact); "
                         "use e.g. 3 with a large --entropy so that tiny offsets do not count as irregularity")
    ap.add_argument("--notch-weight", type=float, default=3.0,
                    help="weight of border notches in the search cost (raise it to keep the outer border clean, "
                         "e.g. together with a large --entropy)")
    ap.add_argument("--runs", type=int, default=32, help="independent annealing runs")
    ap.add_argument("--iters", type=int, default=1_000_000, help="iterations per run (ignored with --minutes)")
    ap.add_argument("--minutes", type=float, default=None,
                    help="total wall-clock budget for the search; every run gets an equal share and the "
                         "annealing schedule follows elapsed time instead of iterations")
    ap.add_argument("--t-start", type=float, default=None, help="start temperature (default: calibrated per run)")
    ap.add_argument("--t-end", type=float, default=0.05)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--jobs", type=int, default=None, help="parallel processes (default: all cores)")
    ap.add_argument("--layouts", type=int, default=12, help="number of layouts to render")
    ap.add_argument("--out", default="out")
    ap.add_argument("--candidates", default=None,
                    help="skip the search and render from a candidates.json written by an earlier run "
                         "(several files may be given, comma separated). Options not given on the command "
                         "line default to the ones the first file was searched with")
    ap.add_argument("--annotate-threshold", type=float, default=0.25)
    ap.add_argument("--no-compile", action="store_true", help="write .tex but do not run latexmk")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    stored: list[dict] = []
    if args.candidates:
        # Re-rendering: whatever is not given on the command line defaults to what the (first) file was searched
        # with, so the inventory, the placement and the ranking match the original run.
        stored = [json.loads(Path(path).read_text()) for path in args.candidates.split(",")]
        ap.set_defaults(**{k: v for k, v in stored[0].get("args", {}).items() if k not in INVOCATION_ONLY})
        args = ap.parse_args(argv)

    is_toml = Path(args.xlsx).suffix.lower() == ".toml"
    if is_toml:
        inv = load_config(args.xlsx)
        args.scenario = args.scenario or inv.default_scenario
        types, n_types = inv.types(args.scenario), inv.n_formats
    else:
        types = load_xlsx(args.xlsx)
        n_types = len(types)
    frames = expand(types)
    tw, th = parse_size(args.target)
    p = params_from_args(vars(args), n_types=n_types, types=types)
    cfg = SearchConfig(iters=args.iters, runs=args.runs, seed=args.seed, g_min=args.gap_min, g_max=args.gap_max,
                       g_step=args.gap_step, g_fixed=args.gap, g_mode=args.gap_mode, min_frames=args.min_frames,
                       max_frames=args.max_frames, t_start=args.t_start, t_end=args.t_end, jobs=args.jobs,
                       minutes=args.minutes)
    if args.gap is not None:
        cfg.g_min = cfg.g_max = args.gap

    print(f"{len(frames)} frames in {len(types)} formats; total area {sum(f.w * f.h for f in frames):.0f} cm^2",
          file=sys.stderr)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    if args.candidates:
        # every file is placed with the parameters it was searched with (e.g. its slack rule); all are ranked with p
        items: list = []
        for data in stored:
            fp = params_from_args(data["args"], n_types=n_types, types=types) if "args" in data else p
            items += [(Candidate(c["tree"], c["g"], c["cost"], c["run"]), fp) for c in data["candidates"]]
        if any(max(leaves(c.tree)) >= len(frames) for c, _ in items):
            ap.error(f"the candidates use frames that {args.xlsx} does not have; "
                     "pass the --inventory/--scenario they were searched with")
        print(f"loaded {len(items)} candidate states", file=sys.stderr)
    else:
        t0 = time.time()
        cands = run_search(frames, p, cfg, progress=lambda s: print(s, file=sys.stderr, flush=True))
        print(f"search finished in {time.time() - t0:.0f} s with {len(cands)} candidate states", file=sys.stderr)
        (out / "candidates.json").write_text(json.dumps({
            "args": vars(args),
            "candidates": [{"tree": c.tree, "g": c.g, "cost": c.cost, "run": c.run} for c in cands],
        }))
        items = [(c, p) for c in cands]

    layouts = select_layouts(items, frames, args.layouts, p)

    print(f"\n{'#':>2} {'size':>14} {'gap':>4} {'n':>3} {'maxdev':>6} {'meandev':>7} {'notch':>6} {'corners':>7} {'score':>6}")
    for L in layouts:
        m = L.metrics
        print(f"{L.id:>2} {L.W:6.1f} x {L.H:5.1f} {L.g:4.1f} {len(L.rects):>3} {m.max_dev:6.2f} {m.mean_dev:7.2f} "
              f"{m.notch_len:6.1f} {m.corners:>5}/4 {badness(L, p):6.2f}  entropy {m.extras.entropy:.2f}"
              + (f"  large {m.extras.n_large}" if p.needs_placement else "")
              + (f"  reprints {L.reprints}" if p.existing else ""))

    params = {"target": f"{tw:g}x{th:g}", "tol": args.tol, "gap_min": cfg.g_min, "gap_max": cfg.g_max,
              "gap_mode": args.gap_mode, "delta": args.delta, "slack_rule": args.slack_rule,
              "cost_shape": args.cost_shape, "min_frames": args.min_frames, "frame_bonus": args.frame_bonus,
              "runs": args.runs, "iters": args.iters if args.minutes is None else f"{args.minutes:g} min",
              "seed": args.seed}
    if args.large_count or args.large_apart:
        params.update({"large_area": args.large_area, "large_count": args.large_count or "any",
                       "large_apart": args.large_apart, "large_min_dist": args.large_min_dist})
    if args.entropy:
        params["entropy"] = args.entropy
    if args.notch_weight != 3.0:
        params["notch_weight"] = args.notch_weight
    if args.stagger_tol:
        params["stagger_tol"] = args.stagger_tol
    if is_toml:
        params.update({"inventory": args.xlsx, "scenario": args.scenario})
    if args.max_frames is not None:
        params["max_frames"] = args.max_frames
    if args.frame_tiebreak != "more":
        params["frame_tiebreak"] = args.frame_tiebreak
    if args.reprint_cost:
        params["reprint_cost"] = args.reprint_cost
    write_json(out / "layouts.json", layouts, frames, types, params)
    tex = out / "layouts.tex"
    write_tex(tex, layouts, frames, types, params, args.annotate_threshold)
    print(f"wrote {out / 'layouts.json'} and {tex}", file=sys.stderr)
    pdf = None if args.no_compile else compile_pdf(tex)
    if pdf:
        print(f"wrote {pdf}", file=sys.stderr)
    else:
        print(f"PDF not compiled; run: cd {out} && latexmk -pdf layouts.tex", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
