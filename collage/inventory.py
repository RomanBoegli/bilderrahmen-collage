"""Read the frame inventory: outer frame sizes and counts.

Two sources:

* an Excel sheet (``Bilderwand.xlsx``): measured outer sizes ``W x H`` and counts;
* a TOML config (``Bilderwand-LOMVIKEN.toml``): picture formats with orientation, one
  ``outer_offset`` that turns a picture format into the outer frame size, and scenarios that
  add optional reprints.
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import openpyxl

_FORMAT_RE = re.compile(r"\s*([\d.,]+)\s*[x×X*]\s*([\d.,]+)\s*")


def _num(s: str) -> float:
    return float(s.replace(",", "."))


def fmt(v: float) -> str:
    """Format a cm value without trailing '.0'."""
    return f"{v:g}"


@dataclass(frozen=True)
class FrameType:
    idx: int
    w: float  # outer width in cm (as listed: first number)
    h: float  # outer height in cm (as listed: second number)
    count: int
    photo: str = ""  # picture format, short side first (e.g. "21x30"); "" for measured frames
    reprints: int = 0  # how many of ``count`` are photos that would have to be reprinted
    reprint_from: str = ""  # format of the photos that would be reprinted (e.g. "13x18")

    @property
    def existing(self) -> int:
        """Photos available without reprinting."""
        return self.count - self.reprints

    @property
    def size_key(self) -> str:
        """Orientation independent outer size, e.g. '15.5x20.5' (same physical frame)."""
        a, b = sorted((self.w, self.h))
        return f"{fmt(a)}x{fmt(b)}"

    @property
    def orientation(self) -> str:
        if self.w > self.h:
            return "L"
        if self.h > self.w:
            return "P"
        return ""

    @property
    def name(self) -> str:
        return f"{self.size_key} {self.orientation}".strip()

    @property
    def outer(self) -> str:
        """Outer size as oriented on the wall, width x height."""
        return f"{fmt(self.w)}x{fmt(self.h)}"


@dataclass(frozen=True)
class Frame:
    """One physical frame (an instance of a FrameType)."""

    id: int
    type: int
    w: float
    h: float


def parse_format(text: str) -> tuple[float, float]:
    m = _FORMAT_RE.fullmatch(str(text))
    if not m:
        raise ValueError(f"cannot parse frame format {text!r} (expected 'W x H')")
    return _num(m.group(1)), _num(m.group(2))


def load_inventory(path: str | Path, scenario: str | None = None) -> list[FrameType]:
    """Frame types from an Excel sheet or (``.toml``) from an inventory config and scenario."""
    if Path(path).suffix.lower() == ".toml":
        return load_config(path).types(scenario)
    return load_xlsx(path)


def load_xlsx(path: str | Path) -> list[FrameType]:
    """Read rows of 'Format' (W x H in cm) and count from the first sheet."""
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    types: list[FrameType] = []
    try:
        rows = wb.worksheets[0].iter_rows(values_only=True)
        next(rows, None)  # header row: Format / Mänge
        for row in rows:
            if not row or row[0] is None:
                continue
            w, h = parse_format(row[0])
            count = int(row[1] or 0) if len(row) > 1 else 0
            if count <= 0:
                continue
            types.append(FrameType(len(types), w, h, count))
    finally:
        wb.close()
    if not types:
        raise ValueError(f"no frames found in {path}")
    return types


def expand(types: list[FrameType]) -> list[Frame]:
    frames: list[Frame] = []
    for t in types:
        for _ in range(t.count):
            frames.append(Frame(len(frames), t.idx, t.w, t.h))
    return frames


# ------------------------------------------------------------------ TOML inventory config

ORIENTATIONS = {"L": "landscape", "P": "portrait", "S": "square"}


def photo_format(text: str) -> tuple[float, float]:
    """'30x21' -> (21.0, 30.0): picture format, short side first."""
    a, b = parse_format(text)
    return min(a, b), max(a, b)


def outer_size(fmt_text: str, orientation: str, offset: float) -> tuple[float, float]:
    """Outer frame size (w, h as hung) of a picture format in a frame that adds ``offset`` per direction."""
    short, long_ = photo_format(fmt_text)
    o = orientation.upper()
    if o == "S" or short == long_:
        if short != long_ or o not in ("S", ""):
            raise ValueError(f"format {fmt_text!r} with orientation {orientation!r}: only squares are 'S'")
        return short + offset, short + offset
    if o == "L":
        return long_ + offset, short + offset
    if o == "P":
        return short + offset, long_ + offset
    raise ValueError(f"orientation must be L, P or S, not {orientation!r}")


@dataclass
class InventoryConfig:
    """A frame model plus the photos that go into it (``Bilderwand-LOMVIKEN.toml``)."""

    path: Path
    frame: str
    outer_offset: float
    photos: list[dict]
    dropped: list[dict] = field(default_factory=list)
    scenarios: dict[str, dict] = field(default_factory=dict)

    @property
    def default_scenario(self) -> str | None:
        return next(iter(self.scenarios), None)

    def scenario(self, name: str | None) -> dict:
        name = name or self.default_scenario
        if name is None:
            return {}
        if name not in self.scenarios:
            raise ValueError(f"unknown scenario {name!r} in {self.path} (have: {', '.join(self.scenarios)})")
        return self.scenarios[name]

    def types(self, scenario: str | None = None) -> list[FrameType]:
        """Frame types of a scenario: the photos plus its optional reprints.

        A reprint with the same outer size as an existing photo joins that type (the frames are
        interchangeable); ``FrameType.reprints`` says how many of the count are reprints. Every
        format of every scenario is listed, in the same order (count 0 where a scenario does not
        have it), so type indices and frame ids of the existing photos agree across scenarios.
        """
        order: list[tuple[float, float]] = []
        acc: dict[tuple[float, float], dict] = {}

        def add(item: dict, reprint: bool, n: int) -> None:
            w, h = outer_size(item["format"], item.get("orientation", ""), self.outer_offset)
            key = (round(w, 3), round(h, 3))
            if key not in acc:
                order.append(key)
                acc[key] = {"photo": "x".join(fmt(v) for v in photo_format(item["format"])),
                            "count": 0, "reprints": 0, "from": ""}
            acc[key]["count"] += n
            if reprint and n:
                acc[key]["reprints"] += n
                acc[key]["from"] = item.get("from", "")

        for item in self.photos:
            add(item, False, int(item.get("count", 0)))
        chosen = self.scenario(scenario)
        for sc in self.scenarios.values():
            for item in sc.get("reprints", []):
                add(item, True, int(item.get("count", 0)) if sc is chosen else 0)
        return [FrameType(i, w, h, acc[(w, h)]["count"], acc[(w, h)]["photo"], acc[(w, h)]["reprints"],
                          acc[(w, h)]["from"]) for i, (w, h) in enumerate(order)]

    @property
    def n_formats(self) -> int:
        """Distinct outer sizes (as hung) over all scenarios; normalises the format-mix entropy."""
        return len(self.types(None))


def load_config(path: str | Path) -> InventoryConfig:
    path = Path(path)
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    cfg = InventoryConfig(
        path=path,
        frame=data.get("frame", ""),
        outer_offset=float(data.get("outer_offset", 0.0)),
        photos=list(data.get("photos", [])),
        dropped=list(data.get("dropped", [])),
        scenarios=dict(data.get("scenarios", {})),
    )
    if not any(t.count for t in cfg.types(None)):
        raise ValueError(f"no photos found in {path}")
    return cfg
