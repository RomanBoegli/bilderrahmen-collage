import json
import random
from pathlib import Path

from collage import scenarios
from collage.inventory import expand, load_config, load_inventory, outer_size
from collage.layout import Params, count_reprints, leaves, total_cost
from collage.rank import build_layout, params_from_args, rank_key
from collage.search import Candidate, SearchConfig, greedy_init, mutate

ROOT = Path(__file__).resolve().parents[1]
TOML = ROOT / "Bilderwand-LOMVIKEN.toml"


def test_outer_size_from_format_and_offset():
    assert outer_size("21x30", "L", 1.5) == (31.5, 22.5)
    assert outer_size("30x21", "P", 1.5) == (22.5, 31.5)
    assert outer_size("32x32", "S", 1.5) == (33.5, 33.5)
    assert outer_size("40x50", "L", 2.0) == (52.0, 42.0)


def test_lomviken_scenarios():
    cfg = load_config(TOML)
    assert cfg.outer_offset == 1.5 and list(cfg.scenarios) == ["S1", "S2", "S3"]
    s1, s2, s3 = (cfg.types(s) for s in ("S1", "S2", "S3"))
    assert sum(t.count for t in s1) == 12 and sum(t.reprints for t in s1) == 0
    assert sum(t.count for t in s2) == 17 and sum(t.reprints for t in s2) == 5
    assert sum(t.count for t in s3) == 21 and sum(t.reprints for t in s3) == 9
    # same type list (and order) in every scenario; the existing photos keep their frame ids
    assert [(t.w, t.h) for t in s1] == [(t.w, t.h) for t in s2] == [(t.w, t.h) for t in s3]
    f1, f2 = expand(s1), expand(s2)
    assert [(f.w, f.h) for f in f1] == [(f.w, f.h) for f in f2[:12]]
    land = next(t for t in s3 if (t.w, t.h) == (31.5, 22.5))
    assert land.count == 14 and land.existing == 5 and land.reprint_from == "13x18"
    assert cfg.n_formats == 7
    assert load_inventory(TOML) == s1  # default scenario


def test_offset_is_one_parameter(tmp_path):
    text = TOML.read_text().replace("outer_offset = 1.5", "outer_offset = 2.0")
    p = tmp_path / "inv.toml"
    p.write_text(text)
    sizes = {(t.w, t.h) for t in load_config(p).types("S2")}
    assert (52.0, 42.0) in sizes and (34.0, 34.0) in sizes


def test_reprints_are_counted_and_cost():
    types = load_config(TOML).types("S3")
    frames = expand(types)
    existing = tuple(t.existing for t in types)
    land = [f.id for f in frames if (f.w, f.h) == (31.5, 22.5)]
    assert count_reprints(land[:5], frames, existing) == 0
    assert count_reprints(land[:8], frames, existing) == 3
    t = ["V", ["V", land[0], land[1]], ["V", land[6], land[7]]]  # ids 6, 7 are 'reprint' ids, but only 4 used
    p0 = Params(target_w=130, target_h=22.5, existing=existing)
    p1 = Params(target_w=130, target_h=22.5, existing=existing, reprint_cost=2.0)
    assert total_cost(t, frames, 3.0, p1)[0] == total_cost(t, frames, 3.0, p0)[0]
    t6 = ["V", t, ["V", land[2], ["V", land[3], land[4]]]]
    t6 = ["V", t6, land[8]]  # 8 landscape 21x30 -> 3 reprints
    assert abs(total_cost(t6, frames, 3.0, p1)[0] - total_cost(t6, frames, 3.0, p0)[0] - 6.0) < 1e-9
    p = params_from_args({"reprint_cost": 2.0, "frame_tiebreak": "none"}, types=types)
    assert p.existing == existing and not p.prefer_more_frames
    L = build_layout(Candidate(t6, 3.0, 0.0, 0), frames, p)
    assert L.reprints == 3


def test_max_frames_is_respected():
    frames = expand(load_config(TOML).types("S3"))
    p = Params(target_w=160, target_h=105)
    cfg = SearchConfig(min_frames=9, max_frames=9)
    rng = random.Random(5)
    t = greedy_init(frames, 4.0, p, rng, 9, 9)
    assert len(leaves(t)) == 9
    g = 4.0
    _, e = total_cost(t, frames, g, p)
    for _ in range(400):
        t, g = mutate(t, g, e, frames, cfg, rng)
        assert len(leaves(t)) == 9
        _, e = total_cost(t, frames, g, p)


def test_rank_without_frame_tiebreak():
    frames = expand(load_config(TOML).types("S2"))
    # two equally perfect layouts: 2 squares side by side vs 4 squares in a 2x2 grid
    small = ["V", 12, 13]
    big = ["H", ["V", 12, 13], ["V", 14, 15]]
    more = Params()
    none = Params(prefer_more_frames=False)
    a = build_layout(Candidate(small, 3.0, 0.0, 0), frames, more)
    b = build_layout(Candidate(big, 3.0, 0.0, 0), frames, more)
    assert rank_key(b, more) < rank_key(a, more)  # original: more frames first
    assert rank_key(a, none)[:3] == rank_key(b, none)[:3] == (0, 0, 0)  # frame count no longer part of the key


def _run(d: Path, scenario: str, target: str, cands: list[dict], **extra) -> None:
    d.mkdir(parents=True)
    args = {"xlsx": str(TOML), "scenario": scenario, "target": target, "tol": 10.0, "gap": None, "gap_min": 3.0,
            "gap_max": 10.0, "gap_step": 0.5, "delta": 0.5, "slack_rule": "even", "gap_mode": "free",
            "min_frames": 2, "max_frames": None, "frame_bonus": 0.0, "frame_tiebreak": "none", "reprint_cost": 1.0,
            "cost_shape": "huber", "hard_margin": 10.0, "runs": 2, "minutes": 1.0, "seed": 0, **extra}
    (d / "candidates.json").write_text(json.dumps({"args": args, "candidates": cands}))


def test_notch_weight_from_args():
    assert params_from_args({}).w_notch == 3.0
    assert params_from_args({"notch_weight": 15.0}).w_notch == 15.0


def test_scenario_report(tmp_path):
    root = tmp_path / "lomviken"
    grid = {"tree": ["H", ["V", 9, 10], ["V", 7, 8]], "g": 4.0, "cost": 0.0, "run": 0}
    pair = {"tree": ["V", 9, 10], "g": 4.0, "cost": 0.0, "run": 1}  # clean border, but no format mix
    mixed = {"tree": ["V", ["H", 0, 1], 11], "g": 4.0, "cost": 0.0, "run": 2}  # 22.5 + 4 + 22.5 < 51.5: notch
    _run(root / "S1/180x120/free-gap", "S1", "180x120", [grid, pair])
    _run(root / "S1/180x120/entropy", "S1", "180x120", [grid, mixed], entropy=40.0)
    _run(root / "S1/165x90/wild", "S1", "165x90", [pair], entropy=120.0, notch_weight=15.0)
    squares = {"tree": ["H", ["V", 12, 13], ["V", 14, 15]], "g": 3.0, "cost": 0.0, "run": 0}
    _run(root / "S2/180x120/free-gap", "S2", "180x120", [squares, grid])  # grid: no square -> an S1 layout
    _run(root / "S2/180x120/entropy", "S2", "180x120", [squares], entropy=40.0)
    _run(root / "S1/frames-8/free-gap", "S1", "160x105", [grid], min_frames=8, max_frames=8)
    out = tmp_path / "report"
    assert scenarios.main([str(root), "--out", str(out), "--no-compile", "--date", "2026-12-07"]) == 0
    tex = (out / "Bilderwand-LOMVIKEN.tex").read_text()
    assert r"\section{Shopping list per layout}" in tex and r"\label{lay:S1-1}" in tex and r"\label{lay:S2-1}" in tex
    assert "07 December 2026" in tex
    data = json.loads((out / "Bilderwand-LOMVIKEN.json").read_text())
    by_key = {d["key"]: d for d in data["layouts"]}
    assert by_key["S2-1"]["reprints"] == 4 and by_key["S2-1"]["shopping"]["lomviken"]["32x32"] == 4
    s1 = next(d for d in data["layouts"] if d["scenario"] == "S1" and len(d["frames"]) == 4)  # the grid
    assert s1["reprints"] == 0
    assert {f["scenario"] for f in s1["found_by"]} == {"S1", "S2"}  # the S2 run's square-free layout counts as S1
    assert s1["shopping"]["lomviken"] == {"21x30": 0, "30x40": 2, "40x50": 2, "32x32": 0}
    # wild section: clean-border layouts only; the wild paradigm alone does not make 165x90 a main target
    assert r"\section{Wild layouts: more entropy, clean border}" in tex
    m = scenarios.load_model(root)
    assert m.main_targets == ["180x120"] and "165x90" in m.scan_targets
    wild = scenarios.select_wild(m, 4, 3.0)
    assert wild["S1"] and all(scenarios.clean_border(e.L) for es in wild.values() for e in es)
    assert any(r.paradigm == "wild" for r in m.runs)


def test_target_sizes_sort_reproducibly():
    # equal widths used to keep the (per-process) iteration order of the set
    targets = {"165x90", "180x100", "165x110", "180x120", "150x100"}
    assert sorted(targets, key=scenarios.by_size) == ["180x120", "180x100", "165x110", "165x90", "150x100"]


def test_rerender_uses_the_stored_options(tmp_path, capsys):
    import pytest

    from collage import cli

    run = tmp_path / "run"
    squares = {"tree": ["H", ["V", 12, 13], ["V", 14, 15]], "g": 3.0, "cost": 0.0, "run": 0}
    _run(run, "S2", "150x100", [squares])
    out = tmp_path / "again"
    # no --inventory / --scenario / --target: they come from the candidates file
    assert cli.main(["--candidates", str(run / "candidates.json"), "--out", str(out), "--no-compile"]) == 0
    data = json.loads((out / "layouts.json").read_text())
    assert data["params"]["scenario"] == "S2" and data["params"]["target"] == "150x100"
    assert {f["outer"] for f in data["layouts"][0]["frames"]} == {"33.5x33.5"}
    # an explicit option still wins; S1 has only 12 frames, so the squares (ids 12-15) do not exist there
    with pytest.raises(SystemExit):
        cli.main(["--candidates", str(run / "candidates.json"), "--scenario", "S1", "--out", str(out), "--no-compile"])
    assert "does not have" in capsys.readouterr().err
