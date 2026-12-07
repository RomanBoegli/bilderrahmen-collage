"""One PDF for an inventory with scenarios (e.g. the LOMVIKEN alternative): ``collage-scenarios``.

Reads every ``candidates.json`` below a results directory (default ``out/lomviken``; one directory
per scenario / target size / paradigm, as written by ``scripts/run_lomviken.sh``), and writes one
document: title page with the inventory and the assumptions, the shopping list per layout, the
comparison of scenarios and target sizes, what 8-12 frames look like, the paradigms (with the seed
check and the large-frame check), a combined ranking and the top layouts per scenario, one page each.

A layout is assigned to the scenario it actually needs: a layout found while searching S2 that uses
no 32x32 is an S1 layout, and is shown (and ranked) as such.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path

from .inventory import ORIENTATIONS, Frame, FrameType, InventoryConfig, expand, fmt, load_config, outer_size
from .layout import Params, Rect, Tree, is_leaf
from .rank import badness, build_layout, layout_signature, params_from_args, parse_size, rank_key
from .render import (TIMES, Layout, _colors, _esc, _layout_page, _preamble, compile_pdf, layout_dict, notch_text,
                     tex_text, thumbnail)
from .search import Candidate

PARADIGM_ORDER = ["free-gap", "per-run-gap", "proportional", "gap-5", "linear-cost", "free-gap-s1",
                  "large-apart", "entropy", "large-entropy", "wild", "wilder"]
WILD = ("wild", "wilder")  # paradigms of scripts/run_lomviken_wild.sh
WILD_MAX_DEV = 3.0  # a wild layout may deviate this much from the nominal gap (cm)
GOOD, OK = 1.5, 3.0  # score thresholds for "works well" (max. deviation ~1 cm) / "acceptable" (~2-2.5 cm)
CALM_GAP = 6.0  # the brief expected nominal gaps of 3-6 cm; every block shows at least one layout within that


# --------------------------------------------------------------------------------- data model

@dataclass
class Run:
    """One search configuration (one candidates.json)."""

    path: Path
    args: dict
    scenario: str
    target: str
    paradigm: str
    kind: str  # "main" (all paradigms at this target), "scan" (baseline only), "count" (fixed frame count)
    params: Params
    n_frames: int | None  # fixed frame count of a "count" run
    layouts: list[Layout] = field(default_factory=list)  # distinct, ranked with the run's own parameters
    n_candidates: int = 0

    @property
    def best(self) -> Layout | None:
        return self.layouts[0] if self.layouts else None


@dataclass
class Found:
    scenario: str  # scenario the run searched
    target: str
    paradigm: str
    kind: str


@dataclass
class Entry:
    """A distinct layout (mirror images merged), in the scenario it needs."""

    L: Layout
    scenario: str
    found: list[Found]
    key: str = ""  # display id of its page, e.g. "S1-3" ("" = no page)

    @property
    def label(self) -> str:
        return f"lay:{self.key}"

    def targets(self, kinds=("main", "scan")) -> set[str]:
        return {f.target for f in self.found if f.kind in kinds}


@dataclass
class Model:
    cfg: InventoryConfig
    types: dict[str, list[FrameType]]  # per scenario
    frames: dict[str, list[Frame]]
    base: str  # the scenario without reprints (S1)
    runs: list[Run]
    entries: list[Entry]
    main_targets: list[str]
    scan_targets: list[str]
    rank_p: Params

    def rank_params(self, target: str) -> Params:
        tw, th = parse_size(target)
        return replace(self.rank_p, target_w=tw, target_h=th)

    def key(self, L: Layout, target: str | None = None):
        return rank_key(L, self.rank_params(target or self.main_targets[0]))

    def pool(self, scenario: str, target: str | None = None, kinds=("main", "scan")) -> list[Entry]:
        out = [e for e in self.entries if e.scenario == scenario
               and any(f.kind in kinds and (target is None or f.target == target) for f in e.found)]
        return sorted(out, key=lambda e: self.key(e.L, target))

    def best(self, scenario: str, target: str, max_gap: float | None = None) -> Entry | None:
        pool = [e for e in self.pool(scenario, target) if max_gap is None or e.L.g <= max_gap + 1e-9]
        return pool[0] if pool else None

    def in_window(self, L: Layout, target: str) -> bool:
        tw, th = parse_size(target)
        tol = self.rank_p.tol
        return abs(L.W - tw) <= tol + 1e-9 and abs(L.H - th) <= tol + 1e-9

    def run(self, scenario: str, target: str, paradigm: str) -> Run | None:
        return next((r for r in self.runs if r.scenario == scenario and r.target == target
                     and r.paradigm == paradigm and r.kind != "count"), None)

    @property
    def scenarios(self) -> list[str]:
        return list(self.cfg.scenarios)


# ------------------------------------------------------------------------------- loading

def _map_tree(t: Tree, mapping: dict[int, int]) -> Tree:
    if is_leaf(t):
        return mapping[t]
    return [t[0], _map_tree(t[1], mapping), _map_tree(t[2], mapping)]


def remap(L: Layout, src: list[Frame], dst: list[Frame]) -> Layout:
    """The same layout expressed with the frames of another scenario (types agree across scenarios)."""
    free: dict[int, list[int]] = {}
    for f in dst:
        free.setdefault(f.type, []).append(f.id)
    mapping = {r.frame: free[src[r.frame].type].pop(0) for r in L.rects}
    rects = [Rect(mapping[r.frame], r.x, r.y, r.w, r.h) for r in L.rects]
    return Layout(L.id, _map_tree(L.tree, mapping), L.g, L.W, L.H, rects, L.metrics, L.cost, L.reprints)


def _rank_layouts(layouts: list[Layout], p: Params) -> list[Layout]:
    best: dict[tuple, Layout] = {}
    for L in layouts:
        sig = layout_signature(L)
        if sig not in best or rank_key(L, p) < rank_key(best[sig], p):
            best[sig] = L
    return sorted(best.values(), key=lambda L: rank_key(L, p))


def load_model(root: Path, stagger_tol: float = 3.0) -> Model:
    """Load every run below ``root``. Entropy is measured the same way for all of them: frame edges closer than
    ``stagger_tol`` cm count as aligned (whatever tolerance a run was searched with)."""
    paths = sorted(root.rglob("candidates.json"))
    if not paths:
        raise SystemExit(f"no candidates.json below {root}")
    raw = [(p.parent, json.loads(p.read_text())) for p in paths]
    inv = {d["args"]["xlsx"] for _, d in raw}
    if len(inv) != 1:
        raise SystemExit(f"runs below {root} use different inventories: {sorted(inv)}")
    cfg = load_config(inv.pop())
    types = {s: cfg.types(s) for s in cfg.scenarios}
    frames = {s: expand(t) for s, t in types.items()}
    base = next(s for s, ts in types.items() if not any(t.reprints for t in ts))
    n_types = cfg.n_formats

    # targets searched with several paradigms are "main" targets, the others are the size scan
    per_target: dict[str, set[str]] = {}
    for d, data in raw:
        a = data["args"]
        if not (a.get("max_frames") and a.get("max_frames") == a.get("min_frames")):
            per_target.setdefault(a["target"], set()).add(d.name)
    main_targets = sorted([t for t, ps in per_target.items() if len(ps - set(WILD)) > 1],
                          key=lambda t: -parse_size(t)[0])
    scan_targets = sorted([t for t in per_target if t not in main_targets],
                          key=lambda t: (-parse_size(t)[0], -parse_size(t)[1]))

    runs: list[Run] = []
    by_sig: dict[tuple, Entry] = {}
    rank_p = None
    for d, data in raw:
        a = data["args"]
        sc = a.get("scenario") or cfg.default_scenario
        fixed = a.get("max_frames") if a.get("max_frames") and a.get("max_frames") == a.get("min_frames") else None
        kind = "count" if fixed else ("main" if a["target"] in main_targets else "scan")
        p = replace(params_from_args(a, n_types=n_types, types=types[sc]), stagger_tol=stagger_tol)
        run = Run(d, a, sc, a["target"], d.name, kind, p, fixed, n_candidates=len(data["candidates"]))
        built = [build_layout(Candidate(c["tree"], c["g"], c["cost"], c["run"]), frames[sc], p)
                 for c in data["candidates"]]
        run.layouts = _rank_layouts(built, p)
        runs.append(run)
        if d.name == "free-gap" and kind == "main" and rank_p is None:
            rank_p = p
        for L in run.layouts:
            eff = sc if L.reprints else base
            if eff != sc:
                L = remap(L, frames[sc], frames[eff])
            sig = layout_signature(L)
            f = Found(sc, a["target"], d.name, kind)
            if sig in by_sig:
                by_sig[sig][0].found.append(f)
                by_sig[sig][1].append(L)
            else:
                by_sig[sig] = (Entry(L, eff, [f]), [L])
    rank_p = rank_p or runs[0].params
    # ranking across paradigms: uniformity and border only (no constraint terms), no frame-count preference
    rank_p = replace(rank_p, large_min=0, large_max=99, large_apart=False, w_entropy=0.0, prefer_more_frames=False)
    for e, alts in by_sig.values():  # same placement found with different nominal gaps: keep the best reading
        e.L = min(alts, key=lambda L: rank_key(L, rank_p))
    order = {n: i for i, n in enumerate(PARADIGM_ORDER)}
    runs.sort(key=lambda r: (r.scenario, r.kind != "main", r.target, order.get(r.paradigm, 99), r.paradigm))
    for e, _ in by_sig.values():
        e.found.sort(key=lambda f: (f.scenario, f.kind != "main", order.get(f.paradigm, 99), f.target))
    return Model(cfg, types, frames, base, runs, [e for e, _ in by_sig.values()], main_targets, scan_targets, rank_p)


# ------------------------------------------------------------------------- per-layout facts

def family(L: Layout) -> tuple:
    """Same frames at the same size and gap: a re-arrangement ("variant") of the same wall."""
    return (round(L.W), round(L.H), L.g, tuple(sorted((r.w, r.h) for r in L.rects)))


def formats(types: list[FrameType]) -> list[str]:
    out: list[str] = []
    for t in types:
        if t.photo not in out:
            out.append(t.photo)
    return out


@dataclass
class Shopping:
    per_format: dict[str, int]  # LOMVIKEN frames per picture format (orientation independent)
    reprints: list[tuple[str, str, int]]  # (from, to, count)
    not_hung: list[tuple[str, int]]  # existing photos not used: (format + orientation, count)


def shopping(L: Layout, frames: list[Frame], types: list[FrameType]) -> Shopping:
    used = Counter(frames[r.frame].type for r in L.rects)
    per = {f: 0 for f in formats(types)}
    rep, left = [], []
    for t in types:
        n = used.get(t.idx, 0)
        per[t.photo] += n
        if n > t.existing:
            rep.append((t.reprint_from, t.photo, n - t.existing))
        if t.existing > n:
            left.append((f"{t.photo} {t.orientation or 'S'}", t.existing - n))
    return Shopping(per, rep, left)


def _x(s: str) -> str:
    """'21x30' -> 21 x 30 with a proper times sign."""
    return _esc(s)


def reprint_text(sh: Shopping, short: bool = False) -> str:
    if not sh.reprints:
        return "none" if not short else "--"
    return ", ".join(f"{n} $\\times$ {_x(a)}$\\to${_x(b)}" if not short else f"{n}$\\times${_x(b)}"
                     for a, b, n in sh.reprints)


def not_hung_text(sh: Shopping) -> str:
    return ", ".join(f"{_x(k)}: {n}" for k, n in sh.not_hung) or "--"


def size_text(L: Layout) -> str:
    return f"{L.W:.1f} $\\times$ {L.H:.1f}"


def target_text(t: str) -> str:
    return t.replace("x", " $\\times$ ")


def found_text(e: Entry, limit: int = 3) -> str:
    names = []
    for f in e.found:
        n = f.paradigm if f.kind != "count" else f"frames-{len(e.L.rects)}"
        if f.scenario != e.scenario:
            n += f" ({f.scenario})"
        if n not in names:
            names.append(n)
    txt = ", ".join(tex_text(n) for n in names[:limit])
    return txt + (f" +{len(names) - limit}" if len(names) > limit else "")


def link(e: Entry, text: str | None = None) -> str:
    text = text if text is not None else e.key
    return rf"\hyperref[{e.label}]{{{text}}}" if e.key else (text if text else "--")


def verdict(score: float) -> str:
    if score <= GOOD:
        return "works well"
    if score <= OK:
        return "acceptable"
    return "does not work"


# ----------------------------------------------------------------------------- selection

def select_pages(m: Model, k_main: int, k_scan: int) -> list[tuple[str, str, list[Entry]]]:
    """Per scenario: (heading, target or '', entries) blocks of layouts that get a page.

    Variants (same frames at the same size and gap, only re-arranged) are shown once.
    """
    blocks = []
    shown: set[int] = set()
    for sc in m.scenarios:
        n = 0
        for t in m.main_targets + ["scan"]:
            if t == "scan":
                pool = [e for e in m.pool(sc, kinds=("scan",)) if id(e) not in shown]
                pool.sort(key=lambda e: m.key(e.L))
                k, head = k_scan, "Other target sizes"
            else:
                pool, k, head = m.pool(sc, t, kinds=("main",)), k_main, f"Around {target_text(t)} cm"
            chosen, fams = [], set()
            for e in pool:
                if len(chosen) >= k:
                    break
                if family(e.L) in fams or id(e) in shown:
                    continue
                fams.add(family(e.L))
                chosen.append(e)
            if t != "scan" and chosen and all(e.L.g > CALM_GAP for e in chosen):
                calm = next((e for e in pool if e.L.g <= CALM_GAP and id(e) not in shown
                             and family(e.L) not in fams and badness(e.L) <= OK), None)
                if calm is not None:
                    chosen[-1] = calm
                    chosen.sort(key=lambda e: m.key(e.L, t))
            for e in chosen:
                n += 1
                e.key = f"{sc}-{n}"
                shown.add(id(e))
            if chosen:
                blocks.append((sc, head, t if t != "scan" else "", chosen))
    return blocks


def count_entries(m: Model, lo: int = 8, hi: int = 12) -> dict[int, Entry | None]:
    """Best layout of the base scenario with exactly n frames, n = lo..hi (any target or run)."""
    out: dict[int, Entry | None] = {}
    for n in range(lo, hi + 1):
        pool = [e for e in m.entries if e.scenario == m.base and len(e.L.rects) == n]
        pool.sort(key=lambda e: m.key(e.L))
        out[n] = pool[0] if pool else None
    return out


# ------------------------------------------------------------------------------- estimates

def fill_estimate(frames: list[Frame], gaps=(3, 4, 5, 6, 8, 10, 12), aspect: float = 1.5) -> list[tuple]:
    """Rough size of a wall with all ``frames`` at gap g (aspect W:H): gap area = g * inner edge length.

    The inner edge length is half the frames' total perimeter minus the outer border (an ideal packing).
    """
    area = sum(f.w * f.h for f in frames)
    perim = sum(2 * (f.w + f.h) for f in frames)
    rows = []
    for g in gaps:
        h = math.sqrt(area / aspect)
        for _ in range(50):
            w = aspect * h
            edge = max(0.0, (perim - 2 * (w + h)) / 2)
            h = math.sqrt((area + g * edge) / aspect)
        rows.append((g, aspect * h, h))
    return rows


def gap_needed(frames: list[Frame], w: float, h: float) -> float:
    area = sum(f.w * f.h for f in frames)
    perim = sum(2 * (f.w + f.h) for f in frames)
    edge = max(1.0, (perim - 2 * (w + h)) / 2)
    return (w * h - area) / edge


# --------------------------------------------------------------------------------- LaTeX

def _table(cols: str, head: str, rows: list[str], size: str = r"\small", long: bool = False) -> str:
    env = "longtable" if long else "tabular"
    body = "\n".join(rows) if rows else r"\multicolumn{1}{l}{--} \\"
    if long:
        return rf"""{{{size}
\begin{{longtable}}{{@{{}}{cols}@{{}}}}
\toprule
{head} \\
\midrule
\endhead
{body}
\bottomrule
\end{{longtable}}}}"""
    return rf"""{{{size}
\begin{{{env}}}{{@{{}}{cols}@{{}}}}
\toprule
{head} \\
\midrule
{body}
\bottomrule
\end{{{env}}}}}"""


def _gallery(items: list[tuple[Entry, str]], m: Model, per_row: int = 3, mm_per_cm: float = 0.4) -> str:
    """Thumbnails in rows; the pictures of a row share one height so that the captions line up."""
    width = f"{0.98 / per_row:.3f}"
    rows = []
    for i in range(0, len(items), per_row):
        chunk = items[i:i + per_row]
        h = max(e.L.H for e, _ in chunk) * mm_per_cm + 1
        cells = []
        for e, caption in chunk:
            sc = e.scenario
            cells.append(rf"""\begin{{minipage}}[t]{{{width}\textwidth}}\centering\vspace{{0pt}}
\parbox[b][{h:.1f}mm][b]{{\linewidth}}{{\centering
{thumbnail(e.L, m.frames[sc], m.types[sc], mm_per_cm)}}}\\[3pt]
{{\small\bfseries {caption}}}\\
{{\scriptsize {size_text(e.L)} cm, {len(e.L.rects)} frames, gap {fmt(e.L.g)} cm, max.\ dev.\ {e.L.metrics.max_dev:.1f} cm,
notches {notch_text(e.L.metrics)}, score {badness(e.L):.2f}}}
\end{{minipage}}""")
        cells += [rf"\begin{{minipage}}[t]{{{width}\textwidth}}\mbox{{}}\end{{minipage}}"] * (per_row - len(chunk))
        rows.append("\\hfill\n".join(cells) + "\n\\par\\vspace{8pt}")
    return "\n".join(rows)


def _inventory_title_table(m: Model) -> str:
    cfg = m.cfg
    colors = _colors(m.types[m.base])
    reprint_cols = [s for s in m.scenarios if any(t.reprints for t in m.types[s])]
    rows = []
    for t in m.types[m.base]:
        extra = []
        for s in reprint_cols:
            ts = m.types[s][t.idx]
            extra.append(f"+{ts.reprints} ({_x(ts.reprint_from)})" if ts.reprints else "")
        swatch = rf"\tikz[baseline=-0.6ex]\fill[{colors[t.size_key]},draw=black!60] (0,0) rectangle (1.2ex,1.2ex);"
        orient = ORIENTATIONS.get(t.orientation or "S", "")
        rows.append(" & ".join([swatch, _x(t.photo), orient, _x(t.outer), str(t.existing) if t.existing else "--"]
                               + extra) + r" \\")
    head = " & ".join(["", "format", "orientation", "outer w $\\times$ h", "photos"]
                      + [f"{s} reprints" for s in reprint_cols])
    total = sum(t.existing for t in m.types[m.base])
    rows.append(r"\midrule")
    rows.append(" & ".join(["", r"\bfseries total", "", "", rf"\bfseries {total}"]
                           + [f"+{sum(t.reprints for t in m.types[s])}" for s in reprint_cols]) + r" \\")
    dropped = "; ".join(f"{d.get('count', '?')} $\\times$ {_x(d['format'])} {ORIENTATIONS.get(d.get('orientation', ''), '')}"
                        for d in cfg.dropped)
    return (_table("c l l l r" + " r" * len(reprint_cols), head, rows, size=r"\small")
            + rf"""\\[4pt]
{{\scriptsize Outer size = picture format + {fmt(cfg.outer_offset)} cm per direction (as hung, width $\times$ height).
Not used from the old wall: {dropped}.}}""")


def title_page(m: Model, title: str, when: date, n_pages: int) -> str:
    cfg = m.cfg
    a = m.rank_p
    base_frames = m.frames[m.base]
    fa = sum(f.w * f.h for f in base_frames) / 1e4
    sc_lines = "; ".join(rf"\textbf{{{s}}} {tex_text(cfg.scenarios[s].get('description', ''))}" for s in m.scenarios)
    targets = ", ".join(target_text(t) for t in m.main_targets)
    scans = ", ".join(target_text(t) for t in m.scan_targets)
    n_runs = len(m.runs)
    wild_txt = (", plus two paradigms with a much stronger irregularity reward (wild, wilder)"
                if any(r.paradigm in WILD for r in m.runs) else "")
    return rf"""\thispagestyle{{empty}}
\vspace*{{10mm}}
\begin{{center}}
{{\Huge\bfseries {tex_text(title)}}}\\[8pt]
{{\LARGE {len(m.scenarios)} scenarios, {n_pages} layouts on their own page}}\\[6pt]
{{\large {when:%d %B %Y}}}
\end{{center}}
\vspace{{8mm}}
\begin{{minipage}}[t]{{0.52\textwidth}}\vspace{{0pt}}
{{\bfseries What this document is}}\\[3pt]
An alternative to the report for the existing frames (\emph{{Bilderwand (existing frames) -- layout candidates}}):
all frames are replaced by one model, {tex_text(cfg.frame)} (aluminium, matt silver, narrow profile), and the
photos fill their frames edge to edge. The goal is a calmer wall with fewer, larger photos: there is no bonus
for using more frames any more. Scenarios: {sc_lines}. Every scenario was searched for the target sizes {targets} cm with
the nine paradigms of the existing-frames report{wild_txt} and, with the baseline paradigm only, for {scans} cm;
{n_runs} search configurations in total. Section~\ref{{sec:wild}} collects the most irregular (``wild'') layouts that keep a
clean border. Section~\ref{{sec:shopping}} is the shopping list of every layout in this document,
section~\ref{{sec:assumptions}} the assumptions, sections~\ref{{sec:scenarios}}--\ref{{sec:count}} compare scenarios, target sizes and frame counts, section~\ref{{sec:paradigms}} the paradigms,
section~\ref{{sec:combined}} ranks all layouts together and the remaining sections show the best layouts of each scenario at scale
1:10 with labels, red marks for gaps that deviate from the nominal gap and hanging coordinates.

\vspace{{5pt}}
{{\bfseries Assumptions}} (details and everything else that had to be assumed in section~\ref{{sec:assumptions}})\\[3pt]
\begin{{tabular}}{{@{{}}l p{{0.86\linewidth}}@{{}}}}
-- & outer size = picture format $+$ {fmt(cfg.outer_offset)} cm in each direction ({fmt(cfg.outer_offset / 2)} cm per
side; verified for 50 $\times$ 70 and 32 $\times$ 32, extrapolated for the other sizes; one parameter in
\texttt{{{tex_text(cfg.path.name)}}}) \\
-- & orientation fixed by the photo (the 32 $\times$ 32 are square) \\
-- & no passepartout: the frame size follows the print \\
-- & the {len(base_frames)} existing photos cover {fa:.2f} m$^2$ of frame area
($180 \times 120$: 2.16 m$^2$, $150 \times 100$: 1.50 m$^2$) \\
\end{{tabular}}

\vspace{{5pt}}
{{\bfseries Reading the numbers}}\\[3pt]
{{\small \emph{{Score}} $=$ max.\ gap deviation $+ 0.5\cdot$ mean deviation $+ 0.15\cdot$ notch length $+ 2$ per missing
corner (cm, lower is better; the same score as in the existing-frames report). Layouts are ranked by the score rounded to
whole cm, then by fewer reprints, then by the exact score -- the number of frames no longer counts. \emph{{IDs}} like
S2-3 name a layout page: scenario S2, third layout shown.}}
\end{{minipage}}\hfill
\begin{{minipage}}[t]{{0.45\textwidth}}\vspace{{0pt}}
{{\bfseries Inventory}}\\[3pt]
{_inventory_title_table(m)}
\end{{minipage}}
\clearpage
\tableofcontents
\clearpage
"""


def shopping_section(m: Model, pages: list[Entry], counts: dict[int, Entry | None]) -> str:
    fmts = formats(m.types[m.base])
    rows = []
    maxima = {f: 0 for f in fmts}
    for e in pages:
        sc = e.scenario
        sh = shopping(e.L, m.frames[sc], m.types[sc])
        for f in fmts:
            maxima[f] = max(maxima[f], sh.per_format.get(f, 0))
        cells = [link(e), sc, size_text(e.L), fmt(e.L.g), str(len(e.L.rects))]
        cells += [str(sh.per_format.get(f, 0) or "--") for f in fmts]
        cells += [reprint_text(sh), not_hung_text(sh), f"{badness(e.L):.2f}"]
        rows.append(" & ".join(cells) + r" \\")
    head = " & ".join(["layout", "scen.", "size (cm)", "gap", "frames"] + [_x(f) for f in fmts]
                      + ["reprints", "existing photos not hung", "score"])
    cols = "l l l r r " + "r " * len(fmts) + "l l r"
    return rf"""\section{{Shopping list per layout}}\label{{sec:shopping}}
LOMVIKEN frames to buy for every layout that has a page in this document (number of frames per picture format;
landscape and portrait use the same frame), the photos that would have to be reprinted, and the existing photos
that stay off the wall. Click a layout to jump to its page. All formats in cm.\\[6pt]
{_table(cols, head, rows, long=True)}
"""


def assumptions_section(m: Model) -> str:
    cfg = m.cfg
    r0 = next((r for r in m.runs if r.paradigm == "free-gap" and r.kind == "main"), m.runs[0])
    a = r0.args
    runs = {r.args.get("runs") for r in m.runs}
    mins = {r.args.get("minutes") for r in m.runs}
    cores = "?"
    gfix = next((r.args.get("gap") for r in m.runs if r.args.get("gap") is not None), None)
    large = next((r.params for r in m.runs if r.params.large_apart), None)
    fx = next((r for r in m.runs if r.kind == "count"), None)
    base_frames = m.frames[m.base]
    t_large = [t for t in m.types[m.base] if t.w * t.h >= (large.large_area if large else 2000) and t.count]
    small = sorted({(t.photo, t.w * t.h) for t in m.types[m.base] if t.w * t.h < (large.large_area if large else 2000)},
                   key=lambda x: x[1])
    items = [
        rf"\textbf{{Outer size = format + {fmt(cfg.outer_offset)} cm.}} The brief verified this for 50 $\times$ 70 and "
        rf"32 $\times$ 32 only; for 21 $\times$ 30, 30 $\times$ 40 and 40 $\times$ 50 it is extrapolated. It is the single "
        rf"parameter \texttt{{outer\_offset}} in \texttt{{{tex_text(cfg.path.name)}}}; after measuring a real frame, change it and "
        r"re-run \texttt{scripts/run\_lomviken.sh}. A different offset changes which gaps line up, so the layouts "
        r"have to be searched again (not just re-labelled).",
        r"\textbf{The two portrait 13 $\times$ 18 photos} (15.5 $\times$ 20.5 frames of the old wall) are not mentioned in "
        r"the brief. They are assumed to be dropped as well and are not offered for reprint.",
        r"\textbf{Reprinting 13 $\times$ 18 as 21 $\times$ 30} crops about 3\,\% (13:18 = 0.72 vs.\ 21:30 = 0.70, i.e.\ "
        r"0.7 cm of the 21 cm side). Which of the 21 $\times$ 30 landscape positions get the reprints is free: the frames "
        r"are identical, so a layout only says how many reprints it needs.",
        rf"\textbf{{Nominal gap {fmt(a.get('gap_min', 3))}--{fmt(a.get('gap_max', 10))} cm}} (step {fmt(a.get('gap_step', 0.5))} cm). "
        r"The brief expected 3--6 cm; the search range goes up to "
        rf"{fmt(a.get('gap_max', 10))} cm so that the larger target sizes can be judged. Gaps above 6 cm are visible in every "
        r"table; whether that still looks calm is a matter of taste.",
        rf"\textbf{{Fixed-gap paradigm with {fmt(gfix) if gfix is not None else '?'} cm}} instead of 3 cm (gap-3 in the existing-frames "
        r"report): 3 cm is the lower end of the new range, 5 cm the middle of the expected 3--6 cm.",
        rf"\textbf{{Fewer frames are fine.}} No bonus per frame (frame\_bonus = {fmt(a.get('frame_bonus', 0))}), no "
        rf"``more frames is better'' in the ranking, at least {a.get('min_frames', 8)} frames per layout. The frame-count "
        rf"analysis (section~\ref{{sec:count}}) searches exactly 8, \dots, 12 frames.",
        rf"\textbf{{Reprints must earn their place.}} Each reprinted photo adds {fmt(a.get('reprint_cost', 1))} to the search cost "
        r"(as much as one gap off by 0.5 cm) and, among layouts with the same rounded score, fewer reprints rank first. "
        r"A layout found while searching S2 or S3 that needs no reprint is counted as an S1 layout. Sections 3 and 7 "
        r"compare each reprint scenario with S1 at the same target.",
        rf"\textbf{{Large frames}} are those with an outer area of at least {fmt(large.large_area) if large else '2000'} cm$^2$: "
        + ", ".join(rf"{_x(t.photo)} {ORIENTATIONS[t.orientation]} ({_x(t.outer)}, {t.w * t.h:.0f} cm$^2$)" for t in t_large)
        + ". Not large: " + ", ".join(rf"{_x(f)} ({a:.0f} cm$^2$)" for f, a in small) + ". "
        + rf"The large-frame paradigms keep requiring {large.large_min}--{large.large_max} of them, at least "
          rf"{fmt(large.large_min_dist)} cm apart (centres); section~\ref{{sec:paradigms}} checks whether that still makes sense."
        if large else r"\textbf{Large frames}: no large-frame paradigm was run.",
        rf"\textbf{{Entropy}} normalises the format mix by the {cfg.n_formats} formats of all scenarios, and its "
        rf"\emph{{stagger}} share counts frame edges less than {fmt(m.rank_p.stagger_tol)} cm apart as aligned (offsets of a few "
        r"mm look sloppy, not irregular). The values are comparable between all layouts of this report, but not with the "
        r"existing-frames report (9 formats, exact edge positions).",
        rf"\textbf{{Target sizes}} are searched with $\pm${fmt(a.get('tol', 10))} cm tolerance (as before; up to "
        rf"{fmt(a.get('tol', 10) + a.get('hard_margin', 10))} cm off is allowed at a steep cost). A layout can therefore "
        r"come out a few cm outside the window when that is the only way to keep the gaps uniform; its actual size is "
        r"always given.",
        rf"\textbf{{Shorter search budget:}} {', '.join(str(x) for x in sorted(runs))} annealing runs of about "
        rf"{', '.join(f'{x:g}' for x in sorted(mins))} min in total per configuration (the existing-frames report: 256 runs, 20 min "
        r"on 64 cores). With at most 21 frames the search space is much smaller; section~\ref{sec:paradigms} compares the baseline "
        r"with a second seed (free-gap-s1) to show that the results are stable.",
    ]
    if fx:
        items.append(rf"\textbf{{Frame-count runs}} use the target {target_text(fx.target)} cm with $\pm${fmt(fx.args.get('tol', 20))} cm "
                     r"so that the size can follow the number of frames.")
    body = "\n".join(rf"\item {x}" for x in items)
    return rf"""\section{{Assumptions and flags}}\label{{sec:assumptions}}
Everything below was assumed or decided while preparing this report; please check.
\begin{{enumerate}}\setlength{{\itemsep}}{{2pt}}
{body}
\end{{enumerate}}
\clearpage
"""


def _best_rows(m: Model, targets: list[str], max_gap: float | None = None) -> list[str]:
    rows = []
    for t in targets:
        cells = [target_text(t) + ("" if t in m.main_targets else r"$^\ast$")]
        for sc in m.scenarios:
            e = m.best(sc, t, max_gap)
            if e is None:
                cells.append(r"--")
                continue
            n_rep = e.L.reprints
            rep = f", {n_rep} repr." if n_rep else ""
            out = "" if m.in_window(e.L, t) else r"$^\dagger$"
            cells.append(rf"{link(e, f'{badness(e.L):.2f}')} {{\scriptsize ({size_text(e.L)}{out}, {len(e.L.rects)} fr., "
                         rf"gap {fmt(e.L.g)}{rep})}}")
        rows.append(" & ".join(cells) + r" \\")
    return rows


def scenario_section(m: Model) -> str:
    targets = m.main_targets + m.scan_targets
    rows = _best_rows(m, targets)
    calm_rows = _best_rows(m, targets, CALM_GAP)
    head = " & ".join(["target (cm)"] + [rf"{s}: {tex_text(m.cfg.scenarios[s].get('description', ''))}"
                                         for s in m.scenarios])
    cols = "l " + " ".join([r"p{0.28\textwidth}"] * len(m.scenarios))

    # verdicts: reprint scenarios against the base scenario, per target
    lines = []
    for sc in m.scenarios:
        if sc == m.base:
            continue
        parts = []
        for t in targets:
            b0, b1 = m.best(m.base, t), m.best(sc, t)
            if b1 is None:
                parts.append(rf"{target_text(t)}: no layout that uses a reprint")
                continue
            s0 = badness(b0.L) if b0 else math.inf
            s1 = badness(b1.L)
            sh = shopping(b1.L, m.frames[sc], m.types[sc])
            x1 = b1.L.metrics.extras
            look = (rf"; through-lines {b0.L.metrics.extras.through_lines} $\to$ {x1.through_lines}, entropy "
                    rf"{b0.L.metrics.extras.entropy:.2f} $\to$ {x1.entropy:.2f}" if b0 else "")
            if s1 < s0 - 0.25:
                parts.append(rf"{target_text(t)}: \textbf{{better}} (score {s0:.2f} $\to$ {s1:.2f} with {reprint_text(sh)}{look})")
            else:
                parts.append(rf"{target_text(t)}: \textbf{{no improvement}} (score {s1:.2f} with {reprint_text(sh)} vs.\ "
                             rf"{s0:.2f} without{look})")
        lines.append(rf"\item[{sc}] " + "; ".join(parts) + ".")
    gallery_items = []
    for t in m.main_targets:
        for sc in m.scenarios:
            e = m.best(sc, t)
            if e:
                gallery_items.append((e, rf"{sc} at {target_text(t)} -- {link(e)}"))
    return rf"""\section{{Scenarios}}\label{{sec:scenarios}}
Best layout of each scenario for each target size searched (score, then actual size, frames, nominal gap and
the number of reprints; a reprint scenario only lists layouts that use at least one reprint, everything else is an
{m.base} layout). Targets marked $^\ast$ were searched with the baseline paradigm only; $^\dagger$ marks a layout whose actual size
is outside the target $\pm$ {fmt(m.rank_p.tol)} cm. Click a score to open the layout (if it has a page).\\[6pt]
{_table(cols, head, rows)}

\vspace{{8pt}}
{{\bfseries The same with a nominal gap of at most {fmt(CALM_GAP)} cm}} (the brief expected 3--6 cm):\\[4pt]
{_table(cols, head, calm_rows)}

\vspace{{8pt}}
{{\bfseries Do the reprints help?}} Best layout with reprints compared with the best {m.base} layout at the same target
(``better'' = score lower by more than 0.25). For rhythm and straight lines: \emph{{through-lines}} are gap lines that run
across the whole wall (fewer = less grid-like), \emph{{entropy}} measures the irregularity (higher = livelier).
\begin{{description}}\setlength{{\itemsep}}{{1pt}}
{chr(10).join(lines)}
\end{{description}}
\clearpage
{{\large\bfseries Best layout per scenario and target at a glance}} {{\small (scale 1:25)}}\\[8pt]
{_gallery(gallery_items, m)}
\clearpage
"""


def target_section(m: Model) -> str:
    targets = m.main_targets + m.scan_targets
    rows = []
    for t in sorted(targets, key=lambda t: -parse_size(t)[0] * parse_size(t)[1]):
        tw, th = parse_size(t)
        gn = gap_needed(m.frames[m.base], tw, th)
        cells = [target_text(t), f"{tw * th / 1e4:.2f}", f"{gn:.1f}" if gn > 0 else "do not fit"]
        for sc in m.scenarios:
            e = m.best(sc, t)
            cells.append("--" if e is None else
                         rf"{verdict(badness(e.L))} ({badness(e.L):.1f}; {e.L.W:.0f} $\times$ {e.L.H:.0f}"
                         + ("" if m.in_window(e.L, t) else r"$^\dagger$") + ")")
        rows.append(" & ".join(cells) + r" \\")
    head = " & ".join(["target (cm)", r"area (m$^2$)", rf"gap for all {len(m.frames[m.base])} (cm)"] + m.scenarios)
    est = fill_estimate(m.frames[m.base])
    est_rows = [f"{fmt(g)} & {w:.0f} $\\times$ {h:.0f} \\\\" for g, w, h in est]
    good = []
    for sc in m.scenarios:
        fit, other = [], []
        for t in targets:
            e = m.best(sc, t)
            if e is None or badness(e.L) > GOOD:
                continue
            (fit if m.in_window(e.L, t) else other).append(
                rf"{target_text(t)} ({e.L.W:.0f} $\times$ {e.L.H:.0f})")
        txt = (("works well within $\\pm$" + fmt(m.rank_p.tol) + " cm for " + ", ".join(fit)) if fit
               else f"no target works well within $\\pm${fmt(m.rank_p.tol)} cm")
        if other:
            txt += "; well-working layouts for " + ", ".join(other) + " come out at a different size"
        good.append(rf"\item[{sc}] {txt}.")
    fa = sum(f.w * f.h for f in m.frames[m.base]) / 1e4
    nb = len(m.frames[m.base])
    ref = max(targets, key=lambda t: parse_size(t)[0] * parse_size(t)[1])
    rw, rh = parse_size(ref)
    perim = sum(2 * (f.w + f.h) for f in m.frames[m.base])
    edge = (perim - 2 * (rw + rh)) / 2 / 100
    e3 = next((w, h) for g, w, h in est if g == 3)
    e6 = next((w, h) for g, w, h in est if g == 6)
    area_text = (
        rf"The area check of the brief ({fa:.2f} m$^2$ of frames vs.\ {rw * rh / 1e4:.2f} m$^2$ for {target_text(ref)}) "
        rf"underestimates the gap: the {rw * rh / 1e4 - fa:.2f} m$^2$ difference has to be spread over only about "
        rf"{edge:.1f} m of inner frame edges, so filling {target_text(ref)} with the {nb} existing photos needs gaps of "
        rf"roughly {gap_needed(m.frames[m.base], rw, rh):.0f} cm. In an ideal packing, 3--6 cm gaps would give a 3:2 wall of "
        rf"about {e3[0]:.0f}--{e6[0]:.0f} $\times$ {e3[1]:.0f}--{e6[1]:.0f} cm (table on the right). Whether the {nb} formats "
        r"can actually be packed that way with uniform gaps is what the search answers: see the scenario table "
        r"(section~\ref{sec:scenarios}) and the frame counts (section~\ref{sec:count}).")
    return rf"""\section{{Target sizes}}\label{{sec:targets}}
Which wall sizes work? ``Works well'' = best score at most {GOOD:g} (gaps within about 1 cm of the nominal gap, sharp
border), ``acceptable'' = at most {OK:g} (about 2 cm), otherwise ``does not work''; in brackets the score and the actual size
of that layout ($^\dagger$: outside the target $\pm$ {fmt(m.rank_p.tol)} cm -- the search preferred uniform gaps over the
size). The third column is a rough estimate of the
nominal gap that all {len(m.frames[m.base])} existing photos would need to fill the target exactly (ideal packing: the gap
area equals the wall minus {fa:.2f} m$^2$ of frames, spread over the inner frame edges).\\[6pt]
{_table("l r r " + "l " * len(m.scenarios), head, rows)}

\vspace{{8pt}}
\begin{{minipage}}[t]{{0.62\textwidth}}\vspace{{0pt}}
\begin{{description}}\setlength{{\itemsep}}{{1pt}}
{chr(10).join(good)}
\end{{description}}
{area_text}
\end{{minipage}}\hfill
\begin{{minipage}}[t]{{0.33\textwidth}}\vspace{{0pt}}
{{\bfseries All {len(m.frames[m.base])} existing photos, 3:2 wall}} (estimate)\\[3pt]
{_table("r l", "gap (cm) & size (cm)", est_rows)}
\end{{minipage}}
\clearpage
"""


def count_section(m: Model, counts: dict[int, Entry | None]) -> str:
    rows, items = [], []
    for n, e in counts.items():
        if e is None:
            rows.append(f"{n} & \\multicolumn{{9}}{{l}}{{no layout found}} \\\\")
            continue
        sh = shopping(e.L, m.frames[e.scenario], m.types[e.scenario])
        mm = e.L.metrics
        rows.append(" & ".join([str(n), link(e), size_text(e.L), fmt(e.L.g), f"{mm.max_dev:.1f}", f"{mm.mean_dev:.2f}",
                                notch_text(mm), f"{mm.corners}/4", f"{badness(e.L):.2f}", not_hung_text(sh)]) + r" \\")
        items.append((e, rf"{n} frames -- {link(e)}"))
    head = "frames & layout & size (cm) & gap & max dev & mean dev & notches & corners & score & existing photos not hung"
    return rf"""\section{{How many frames? 8 to 12}}\label{{sec:count}}
Best {m.base} layout with exactly 8, 9, \dots, 12 of the {len(m.frames[m.base])} existing photos, taken from every search
(including the frame-count runs, which use exactly that many frames). The last column says which photos stay off the wall.\\[6pt]
{_table("r l l r r r l c r l", head, rows)}

\vspace{{10pt}}
{_gallery(items, m, per_row=3, mm_per_cm=0.36)}
\clearpage
"""


PARADIGM_TEXT = {
    "free-gap": "Baseline: the nominal gap is an annealing variable in [{gmin}, {gmax}] cm; slack in a shorter strip is "
                "spread evenly over its gaps; Huber-shaped penalties.",
    "per-run-gap": "Every run keeps one gap from the grid {gmin}, {gmin2}, \\dots, {gmax} cm (more diverse gap values).",
    "proportional": "Unavoidable slack goes to the gaps in proportion to the neighbouring frame sizes (bigger frames, "
                    "bigger gaps).",
    "gap-5": "Nominal gap fixed at {gfix} cm.",
    "linear-cost": "Linear instead of Huber-shaped penalties (deviations spread thinly).",
    "free-gap-s1": "The baseline with another random seed: the reproducibility check.",
    "large-apart": "{lmin}--{lmax} large frames (40 $\\times$ 50), not touching, centres at least {ldist} cm apart.",
    "entropy": "Rewards an irregular constellation (format mix, different neighbours, staggered edges, few through-lines), "
               "weight {ent}.",
    "large-entropy": "Both of the above.",
    "wild": "Much stronger irregularity reward (entropy weight {wild}) and {wn}$\\times$ more expensive border notches: "
            "a wild arrangement inside a clean border, paid for with less uniform gaps.",
    "wilder": "As wild, entropy weight {wilder}.",
}


def paradigm_section(m: Model) -> str:
    r0 = next((r for r in m.runs if r.paradigm == "free-gap" and r.kind == "main"), m.runs[0])
    a = r0.args
    gfix = next((r.args.get("gap") for r in m.runs if r.args.get("gap") is not None), None)
    lp = next((r for r in m.runs if r.params.large_apart), None)
    ent = next((r.args.get("entropy") for r in m.runs if r.paradigm == "entropy" and r.args.get("entropy")), None)
    wild = {w: next((r.args.get("entropy") for r in m.runs if r.paradigm == w), None) for w in WILD}
    wn = next((r.args.get("notch_weight", 3.0) / 3.0 for r in m.runs if r.paradigm in WILD), None)
    vals = dict(gmin=fmt(a.get("gap_min", 3)), gmin2=fmt(a.get("gap_min", 3) + a.get("gap_step", 0.5)),
                gmax=fmt(a.get("gap_max", 10)), gfix=fmt(gfix) if gfix is not None else "?",
                lmin=lp.params.large_min if lp else "?", lmax=lp.params.large_max if lp else "?",
                ldist=fmt(lp.params.large_min_dist) if lp else "?", ent=fmt(ent) if ent else "?",
                wild=fmt(wild["wild"]) if wild["wild"] else "?", wilder=fmt(wild["wilder"]) if wild["wilder"] else "?",
                wn=fmt(wn) if wn else "?")
    paradigms = [p for p in PARADIGM_ORDER if any(r.paradigm == p and r.kind == "main" for r in m.runs)]
    paradigms += sorted({r.paradigm for r in m.runs if r.kind == "main"} - set(paradigms))
    cols_st = [(s, t) for s in m.scenarios for t in m.main_targets]

    def cell(r: Run | None) -> str:
        if r is None or r.best is None:
            return "--"
        L = r.best
        rep = f"/{L.reprints}r" if L.reprints else ""
        return rf"{badness(L, r.params):.2f} {{\scriptsize ({len(L.rects)}{rep}, {fmt(L.g)})}}"

    rows = []
    for p in paradigms:
        desc = PARADIGM_TEXT.get(p, "").format(**vals)
        rows.append(rf"{{\bfseries {tex_text(p)}}} & {{\scriptsize {desc}}} & "
                    + " & ".join(cell(m.run(s, t, p)) for s, t in cols_st) + r" \\")
    head = "paradigm & what differs & " + " & ".join(rf"{s} {target_text(t)}" for s, t in cols_st)
    cols = r"l p{0.25\textwidth} " + "r " * len(cols_st)

    # seed check
    seed_rows = []
    for s in m.scenarios:
        for t in m.main_targets:
            r0_, r1_ = m.run(s, t, "free-gap"), m.run(s, t, "free-gap-s1")
            if not (r0_ and r1_ and r0_.best and r1_.best):
                continue
            b0, b1 = badness(r0_.best), badness(r1_.best)
            same = layout_signature(r0_.best) == layout_signature(r1_.best)
            same_fam = family(r0_.best) == family(r1_.best)
            how = "identical layout" if same else ("same frames, size and gap" if same_fam else "different layout")
            seed_rows.append(" & ".join([s, target_text(t), f"{b0:.2f}", f"{b1:.2f}", f"{abs(b0 - b1):.2f}",
                                         f"{size_text(r0_.best)} / {size_text(r1_.best)}", how]) + r" \\")
    seed_head = "scenario & target & seed 0 & seed 1 & difference & sizes (cm) & best layouts"

    # large-frame check: how many large frames do the unconstrained best layouts use, do they touch?
    large_rows = []
    for s in m.scenarios:
        for t in m.main_targets:
            parts = [s, target_text(t)]
            for p in ("free-gap", "large-apart"):
                r = m.run(s, t, p)
                if r is None or r.best is None:
                    parts += ["--", "--"]
                    continue
                x = r.best.metrics.extras
                touch = "apart" if x.large_touch_pairs == 0 else f"{x.large_touch_pairs} touching"
                dist = f", {x.large_min_dist:.0f} cm" if x.n_large >= 2 else ""
                parts += [f"{x.n_large} ({touch}{dist})", f"{badness(r.best):.2f}"]
            large_rows.append(" & ".join(parts) + r" \\")
    large_head = "scenario & target & free-gap: large frames & score & large-apart: large frames & score"
    n_large_free = [m.run(s, t, "free-gap").best.metrics.extras.n_large for s in m.scenarios for t in m.main_targets
                    if m.run(s, t, "free-gap") and m.run(s, t, "free-gap").best]
    share3 = sum(1 for n in n_large_free if n >= 2)
    touching = sum(1 for s in m.scenarios for t in m.main_targets
                   if (r := m.run(s, t, "free-gap")) and r.best and r.best.metrics.extras.large_touch_pairs > 0)
    costs = [badness(ra.best) - badness(rf.best) for s in m.scenarios for t in m.main_targets
             if (ra := m.run(s, t, "large-apart")) and (rf := m.run(s, t, "free-gap")) and ra.best and rf.best]
    kept = sum(1 for s in m.scenarios for t in m.main_targets
               if (ra := m.run(s, t, "large-apart")) and ra.best
               and ra.best.metrics.extras.large_touch_pairs == 0
               and ra.best.metrics.extras.large_min_dist >= ra.params.large_min_dist
               and ra.params.large_min <= ra.best.metrics.extras.n_large <= ra.params.large_max)
    n_cases = len(n_large_free)
    if n_cases and share3 >= 0.8 * n_cases:
        count_txt = (rf"The unconstrained baseline already uses at least two of the three 40 $\times$ 50 in {share3} of "
                     rf"{n_cases} cases: with fewer, larger photos they are the anchors of the wall, so the count part of "
                     r"``2--3 large frames'' is almost automatic now; it still makes sense as a guarantee, but it rarely binds.")
    else:
        count_txt = (rf"The unconstrained baseline uses at least two of the three 40 $\times$ 50 in only {share3} of "
                     rf"{n_cases} cases, so requiring 2--3 of them is still a real constraint.")
    apart_txt = (rf" In the baseline's best layouts two large frames touch in {touching} of {n_cases} cases; large-apart keeps "
                 rf"them apart (and at least the minimum distance) in {kept} of {len(costs)} cases"
                 + (rf", at an average score cost of {sum(costs) / len(costs):+.2f}." if costs else ".")) if n_cases else ""
    return rf"""\section{{Paradigms}}\label{{sec:paradigms}}
The same nine search settings as in the existing-frames report (the fixed gap is now {vals['gfix']} cm), each run for every
scenario and the two main target sizes. Cells: score of the run's best layout (with the run's own constraint terms), in
brackets the number of frames (/ reprints) and the nominal gap.\\[6pt]
{_table(cols, head, rows, size=r"\small")}

\vspace{{10pt}}
\begin{{minipage}}[t]{{0.53\textwidth}}\vspace{{0pt}}
{{\bfseries Seed check}} -- baseline (seed 0) against free-gap-s1 (seed 1); a difference near 0 means the search budget is enough.\\[4pt]
{_table("l l r r r l l", seed_head, seed_rows, size=r"\scriptsize")}
\end{{minipage}}\hfill
\begin{{minipage}}[t]{{0.44\textwidth}}\vspace{{0pt}}
{{\bfseries Large frames (40 $\times$ 50)}} -- count in the best layout (touching pairs, closest centre distance).\\[4pt]
{_table("l l l r l r", large_head, large_rows, size=r"\scriptsize")}\\[4pt]
{{\small {count_txt}{apart_txt}}}
\end{{minipage}}
\clearpage
"""


def combined_section(m: Model, top: int) -> str:
    ranked = sorted(m.entries, key=lambda e: m.key(e.L))
    fams: dict[tuple, list[Entry]] = {}
    for e in ranked:
        fams.setdefault((e.scenario, family(e.L)), []).append(e)
    reps = sorted(fams.values(), key=lambda es: m.key(es[0].L))
    rows = []
    for i, es in enumerate(reps[:top], 1):
        e = es[0]
        shown = next((x for x in es if x.key), None)
        L, mm = e.L, e.L.metrics
        sh = shopping(L, m.frames[e.scenario], m.types[e.scenario])
        tgs = sorted({f.target for x in es for f in x.found}, key=lambda t: -parse_size(t)[0])
        tg = ", ".join(target_text(t) for t in tgs[:2]) + (f" +{len(tgs) - 2}" if len(tgs) > 2 else "")
        page_ref = link(shown) + ("" if shown is e or shown is None else r"$^\dagger$") if shown else "--"
        rows.append(" & ".join([str(i), page_ref, e.scenario, size_text(L), fmt(L.g), str(len(L.rects)),
                                f"{mm.max_dev:.1f}", f"{mm.mean_dev:.2f}", notch_text(mm), f"{mm.corners}/4",
                                f"{mm.extras.entropy:.2f}", reprint_text(sh, short=True), f"{badness(L):.2f}",
                                str(len(es) - 1 or "--"), rf"{{\scriptsize {found_text(e, limit=2)}; {tg}}}"])
                    + r" \\")
    head = ("\\# & page & scen. & size (cm) & gap & frames & max dev & mean dev & notches & corners & entropy & "
            "reprints & score & variants & found by; target")
    return rf"""\section{{Combined ranking}}\label{{sec:combined}}
The {min(top, len(reps))} best of all {len(ranked)} distinct layouts found (all scenarios, targets and paradigms; mirror
images merged), ranked by score (rounded), then fewer reprints, then exact score. Re-arrangements of the same wall (same
frames, size and gap) are one row; \emph{{variants}} counts the others ({len(reps)} walls in total). Layouts with a page are
linked ($^\dagger$: the page shows another variant of that wall).\\[6pt]
{_table("r l l l r r r r l c r l r r l", head, rows, size=r"\small", long=True)}
\clearpage
"""


def layout_extra(e: Entry, m: Model) -> str:
    sc = e.scenario
    sh = shopping(e.L, m.frames[sc], m.types[sc])
    buy = ", ".join(f"{_x(f)}: {n}" for f, n in sh.per_format.items() if n)
    tg = sorted({f.target for f in e.found if f.kind != "count"}, key=lambda t: -parse_size(t)[0])
    return rf"""
\vspace{{6pt}}
{{\scriptsize\raggedright
{{\bfseries Scenario {sc}}}: {tex_text(m.cfg.scenarios[sc].get('description', ''))}\\
{{\bfseries LOMVIKEN to buy}}: {buy}\\
{{\bfseries Reprints}}: {reprint_text(sh)}\\
{{\bfseries Existing photos not hung}}: {not_hung_text(sh)}\\
{{\bfseries Found by}}: {found_text(e, limit=6)}{'; target ' + ', '.join(target_text(t) for t in tg) if tg else ''}\par}}
"""


def clean_border(L: Layout) -> bool:
    return L.metrics.notch_len < 1e-6 and L.metrics.corners == 4


def select_wild(m: Model, k: int, max_dev: float) -> dict[str, list[Entry]]:
    """Per scenario the k most irregular layouts with a clean border and gaps within ``max_dev`` of the nominal gap.

    Sorted by entropy (2 decimals), then score; re-arrangements of the same wall are shown once. Layouts that
    already have a page keep it; the others get the IDs S1-W1, S1-W2, ...
    """
    out: dict[str, list[Entry]] = {}
    for sc in m.scenarios:
        pool = [e for e in m.entries if e.scenario == sc and clean_border(e.L) and e.L.metrics.max_dev <= max_dev + 1e-9]
        pool.sort(key=lambda e: (-round(e.L.metrics.extras.entropy, 2), badness(e.L)))
        chosen, fams = [], set()
        for e in pool:
            if len(chosen) >= k:
                break
            if family(e.L) in fams:
                continue
            fams.add(family(e.L))
            chosen.append(e)
        n = 0
        for e in chosen:
            if not e.key:
                n += 1
                e.key = f"{sc}-W{n}"
        out[sc] = chosen
    return out


def wild_section(m: Model, wild: dict[str, list[Entry]], max_dev: float, thr: float) -> str:
    runs = [r for r in m.runs if r.paradigm in WILD]
    weights = sorted({r.args.get("entropy") for r in runs if r.args.get("entropy")})
    nw = sorted({r.args.get("notch_weight", 3.0) for r in runs})
    if runs:
        src = (rf"Most of them come from the paradigms wild and wilder (entropy weight {' and '.join(fmt(w) for w in weights)} "
               rf"instead of 40, border notches {' / '.join(fmt(x / 3.0) for x in nw)}$\times$ as expensive), but every "
               r"layout of every run is a candidate.")
    else:
        src = (r"The wild paradigms (\texttt{scripts/run\_lomviken\_wild.sh}) have not been run yet, so these come from the "
               r"existing runs (mainly the entropy paradigms); run the script for much wilder candidates.")
    out = [rf"""\section{{Wild layouts: more entropy, clean border}}\label{{sec:wild}}
The most irregular layouts of each scenario that still have a clean outer border (no notch, all four corners filled)
and whose gaps deviate by at most {fmt(max_dev)} cm from the nominal gap, sorted by entropy. {src}
\emph{{Entropy}} is the mean of four shares in $[0, 1]$: \emph{{mix}} -- how evenly the formats are used (relative to all
{m.cfg.n_formats} formats), \emph{{variety}} -- neighbours with different formats, \emph{{stagger}} -- frame edges that do not
line up (edges less than {fmt(m.rank_p.stagger_tol)} cm apart count as aligned), \emph{{lines}} -- 1 for a single straight gap
line across the whole wall, 0 for five or more. For comparison, the
best-scoring layout of each scenario is given below its table. Wild layouts trade some gap uniformity for irregularity,
so their score is higher (worse) than that of the calm layouts.
"""]
    for sc in m.scenarios:
        es = wild.get(sc, [])
        if not es:
            continue
        rows = []
        for e in es:
            mm, x = e.L.metrics, e.L.metrics.extras
            rows.append(" & ".join([link(e), size_text(e.L), fmt(e.L.g), str(len(e.L.rects)), f"{mm.max_dev:.1f}",
                                    f"{mm.mean_dev:.2f}", rf"\bfseries {x.entropy:.2f}",
                                    f"{x.type_mix:.2f} / {x.variety:.2f} / {x.stagger:.2f} / {x.lines:.2f}",
                                    str(x.through_lines), str(e.L.reprints or "--"), f"{badness(e.L):.2f}",
                                    rf"{{\scriptsize {found_text(e, limit=2)}}}"]) + r" \\")
        best = min((e for e in m.entries if e.scenario == sc), key=lambda e: m.key(e.L))
        bx = best.L.metrics.extras
        head = ("layout & size (cm) & gap & frames & max dev & mean dev & entropy & mix / variety / stagger / lines & "
                "through & reprints & score & found by")
        out.append(rf"""\subsection{{{sc}: {tex_text(m.cfg.scenarios[sc].get('description', ''))}}}
{_table("l l r r r r r l r r r l", head, rows)}\\[3pt]
{{\small Best-scoring {sc} layout for comparison: {link(best)} ({size_text(best.L)} cm), entropy {bx.entropy:.2f}
({bx.type_mix:.2f} / {bx.variety:.2f} / {bx.stagger:.2f} / {bx.lines:.2f}, {bx.through_lines} through-lines), score {badness(best.L):.2f}.}}

\vspace{{8pt}}
{_gallery([(e, link(e)) for e in es], m, per_row=4, mm_per_cm=0.3)}
\clearpage
""")
        out += [page(e, m, thr) for e in es if "-W" in e.key]
    return "\n".join(out)


def layout_pages(blocks, counts: dict[int, Entry | None], m: Model, thr: float, wild_tex: str = "") -> str:
    out = []
    current = None
    for sc, head, target, entries in blocks:
        if sc != current:
            current = sc
            desc = tex_text(m.cfg.scenarios[sc].get("description", ""))
            pool = m.pool(sc)
            out.append(rf"""\section{{{sc}: {desc}}}\label{{sec:{sc}}}
Top layouts of scenario {sc}, per target size; variants of a layout shown (same frames, size and gap, only re-arranged)
are skipped. {len(pool)} distinct {sc} layouts were found in total.
""")
        rows = []
        for e in entries:
            mm = e.L.metrics
            rows.append(" & ".join([link(e), size_text(e.L), fmt(e.L.g), str(len(e.L.rects)), f"{mm.max_dev:.1f}",
                                    f"{mm.mean_dev:.2f}", notch_text(mm), f"{mm.corners}/4", f"{mm.extras.entropy:.2f}",
                                    str(e.L.reprints or "--"), f"{badness(e.L):.2f}"]) + r" \\")
        gallery = _gallery([(e, link(e)) for e in entries], m, per_row=4, mm_per_cm=0.3)
        out.append(rf"""\subsection{{{head}}}
{_table("l l r r r r l c r r r", "layout & size (cm) & gap & frames & max dev & mean dev & notches & corners & entropy & reprints & score", rows)}

\vspace{{10pt}}
{gallery}
\clearpage
""")
        for e in entries:
            out.append(page(e, m, thr))
    out.append(wild_tex)
    extra = [e for e in counts.values() if e is not None and e.key.startswith("N")]
    if extra:
        out.append(rf"""\section{{Frame-count layouts}}\label{{sec:countpages}}
The best layouts with exactly 8--12 frames (section~\ref{{sec:count}}) that are not shown in the scenario sections above,
IDs N8--N12 by the number of frames.\\[8pt]
{_gallery([(e, link(e)) for e in extra], m, per_row=4, mm_per_cm=0.3)}
\clearpage
""")
        for e in extra:
            out.append(page(e, m, thr))
    return "\n".join(out)


def page(e: Entry, m: Model, thr: float) -> str:
    sc = e.scenario
    L = e.L
    toc = (f"{e.key}: {L.W:.1f} {TIMES} {L.H:.1f} cm, {len(L.rects)} frames, gap {fmt(L.g)} cm, "
           f"max.\\ deviation {L.metrics.max_dev:.1f} cm" + (f", {L.reprints} reprint{'s' if L.reprints > 1 else ''}" if L.reprints else ""))
    return _layout_page(L, m.frames[sc], m.types[sc], thr, toc=toc, label=e.label, heading=e.key,
                        extra=layout_extra(e, m), toc_level="subsubsection")


def assign_count_keys(counts: dict[int, Entry | None]) -> None:
    for n, e in counts.items():
        if e is not None and not e.key:
            e.key = f"N{n}"


def write_tex(path: Path, m: Model, title: str, when: date, k_main: int, k_scan: int, top: int, thr: float,
              k_wild: int = 4, wild_max_dev: float = WILD_MAX_DEV) -> list[Entry]:
    blocks = select_pages(m, k_main, k_scan)
    counts = count_entries(m)
    assign_count_keys(counts)
    wild = select_wild(m, k_wild, wild_max_dev)
    pages = ([e for _, _, _, es in blocks for e in es] + [e for es in wild.values() for e in es if "-W" in e.key]
             + [e for e in counts.values() if e and e.key.startswith("N")])
    wild_tex = wild_section(m, wild, wild_max_dev, thr)
    pre = _preamble(m.types[m.base], report=True, header=title).replace(
        r"\begin{document}", "\\usepackage{longtable}\n\\setcounter{tocdepth}{3}\n\\begin{document}")
    parts = [pre, title_page(m, title, when, len(pages)), shopping_section(m, pages, counts), assumptions_section(m),
             scenario_section(m), target_section(m), count_section(m, counts), paradigm_section(m),
             combined_section(m, top), layout_pages(blocks, counts, m, thr, wild_tex), "\\end{document}\n"]
    path.write_text("\n".join(parts), encoding="utf-8")
    return pages


def _best_info(m: Model, s: str, t: str) -> dict | None:
    e = m.best(s, t)
    if e is None:
        return None
    return {"page": e.key or None, "width": e.L.W, "height": e.L.H, "gap": e.L.g, "frames": len(e.L.rects),
            "reprints": e.L.reprints, "score": badness(e.L)}


def write_json(path: Path, m: Model, pages: list[Entry]) -> None:
    def entry(e: Entry) -> dict:
        sh = shopping(e.L, m.frames[e.scenario], m.types[e.scenario])
        d = layout_dict(e.L, m.frames[e.scenario], m.types[e.scenario])
        d.update({"key": e.key, "scenario": e.scenario, "score": badness(e.L), "reprints": e.L.reprints,
                  "shopping": {"lomviken": sh.per_format, "reprints": [{"from": a, "to": b, "count": n} for a, b, n in sh.reprints],
                               "not_hung": dict(sh.not_hung)},
                  "found_by": [vars(f) for f in e.found]})
        return d

    data = {
        "inventory": str(m.cfg.path), "outer_offset": m.cfg.outer_offset,
        "scenarios": {s: {"description": m.cfg.scenarios[s].get("description", ""),
                          "best": {t: _best_info(m, s, t) for t in m.main_targets + m.scan_targets}}
                      for s in m.scenarios},
        "runs": [{"dir": str(r.path), "scenario": r.scenario, "target": r.target, "paradigm": r.paradigm, "kind": r.kind,
                  "candidates": r.n_candidates, "best_score": badness(r.best, r.params) if r.best else None}
                 for r in m.runs],
        "layouts": [entry(e) for e in pages],
    }
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="collage-scenarios",
                                 description="One PDF for the scenario runs of a TOML inventory (e.g. LOMVIKEN).")
    ap.add_argument("root", nargs="?", default="out/lomviken", help="directory with the runs (searched recursively)")
    ap.add_argument("--out", default="out/report")
    ap.add_argument("--name", default="Bilderwand-LOMVIKEN", help="file name (without extension)")
    ap.add_argument("--title", default="Bilderwand LOMVIKEN -- layout candidates")
    ap.add_argument("--date", default=None, help="date on the title page, YYYY-MM-DD (default: today)")
    ap.add_argument("--per-target", type=int, default=4, help="layout pages per scenario and main target size")
    ap.add_argument("--per-scan", type=int, default=3, help="layout pages per scenario for the other target sizes")
    ap.add_argument("--top", type=int, default=30, help="rows in the combined ranking")
    ap.add_argument("--wild", type=int, default=4, help="wild layouts (most entropy, clean border) per scenario")
    ap.add_argument("--stagger-tol", type=float, default=3.0,
                    help="entropy: frame edges closer than this (cm) count as aligned, for every layout")
    ap.add_argument("--wild-max-dev", type=float, default=WILD_MAX_DEV,
                    help="largest gap deviation (cm) a wild layout may have")
    ap.add_argument("--annotate-threshold", type=float, default=0.25)
    ap.add_argument("--no-compile", action="store_true")
    args = ap.parse_args(argv)

    m = load_model(Path(args.root), args.stagger_tol)
    print(f"{len(m.runs)} runs, {len(m.entries)} distinct layouts; main targets {m.main_targets}, "
          f"scan {m.scan_targets}", file=sys.stderr)
    for sc in m.scenarios:
        for t in m.main_targets + m.scan_targets:
            e = m.best(sc, t)
            if e:
                print(f"{sc} {t:>8}: {e.L.W:6.1f} x {e.L.H:5.1f} gap {e.L.g:4.1f} n {len(e.L.rects):2} "
                      f"maxdev {e.L.metrics.max_dev:5.2f} score {badness(e.L):5.2f} reprints {e.L.reprints}",
                      file=sys.stderr)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    tex = out / f"{args.name}.tex"
    when = date.fromisoformat(args.date) if args.date else date.today()
    pages = write_tex(tex, m, args.title, when, args.per_target, args.per_scan, args.top, args.annotate_threshold,
                      args.wild, args.wild_max_dev)
    write_json(out / f"{args.name}.json", m, pages)
    print(f"wrote {tex} and {out / (args.name + '.json')} ({len(pages)} layout pages)", file=sys.stderr)
    pdf = None if args.no_compile else compile_pdf(tex)
    if pdf:
        print(f"wrote {pdf}", file=sys.stderr)
    else:
        print(f"PDF not compiled; run: cd {out} && latexmk -pdf {tex.name}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
