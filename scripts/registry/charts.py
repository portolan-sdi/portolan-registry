"""Draw the registry's growth as step-line SVG charts.

The charts use only the brand colors, so the site and a downloaded file
look the same. The SVG names its fonts, but a viewer without them falls
back to the system sans serif.
"""

from __future__ import annotations

import html
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

FONT = "Hanken Grotesk, system-ui, sans-serif"
MONO = "JetBrains Mono, ui-monospace, monospace"
SOURCE = "registry.portolan-sdi.org"

# Unit suffixes, smallest first, each 1000 times the one before.
COUNT_UNITS = (
    ("", ""),
    ("K", "thousands"),
    ("M", "millions"),
    ("B", "billions"),
    ("T", "trillions"),
)
BYTE_UNITS = (("B", "bytes"), ("KB", "KB"), ("MB", "MB"), ("GB", "GB"), ("TB", "TB"), ("PB", "PB"))


@dataclass(frozen=True)
class Palette:
    """The brand colors a chart uses."""

    line: str
    ink: str
    surface: str
    rule: str


@dataclass(frozen=True)
class Layout:
    """The size of a chart, its outer padding, and the gutters beside its plot.

    The left gutter holds the value ticks. The right gutter holds the label
    at the end of the line.
    """

    width: int
    height: int
    pad: int
    left: int
    right: int

    @property
    def plot_left(self) -> int:
        return self.pad + self.left

    @property
    def plot_right(self) -> int:
        return self.width - self.pad - self.right

    @property
    def plot_top(self) -> int:
        # Below the title and the subtitle.
        return self.pad + 68

    @property
    def plot_bottom(self) -> int:
        # Above the month labels and the source line.
        return self.height - self.pad - 46


WIDE = Layout(width=720, height=320, pad=24, left=40, right=72)
NARROW = Layout(width=360, height=320, pad=12, left=36, right=64)


@dataclass(frozen=True)
class Chart:
    """One series and the words around it.

    `points` holds (day, value) in date order. `bytes` selects byte units.
    """

    name: str
    tab: str
    title: str
    subtitle: str
    points: Sequence[tuple[date, float]]
    bytes: bool = False


@dataclass(frozen=True)
class Scale:
    """A unit that keeps the largest value under 1000."""

    divisor: float
    suffix: str
    words: str


def scale_for(largest: float, *, is_bytes: bool) -> Scale:
    """The largest unit in which `largest` is at least 1."""
    units = BYTE_UNITS if is_bytes else COUNT_UNITS
    index = 0
    while index + 1 < len(units) and largest >= 1000 ** (index + 1):
        index += 1
    suffix, words = units[index]
    return Scale(divisor=1000.0**index, suffix=suffix, words=words)


def nice_ticks(largest: float, *, whole: bool) -> list[float]:
    """Evenly spaced ticks from 0 that reach `largest`, at most 5 of them.

    The step is 1, 2, 2.5, or 5 times a power of 10. With `whole`, the step
    is at least 1, for a count that has no fractions.
    """
    if largest <= 0:
        return [0.0, 1.0]
    raw = largest / 4
    magnitude = 10 ** math.floor(math.log10(raw))
    step = next(m * magnitude for m in (1, 2, 2.5, 5, 10) if m * magnitude >= raw * (1 - 1e-12))
    if whole:
        step = max(step, 1.0)
    count = max(1, math.ceil(largest / step - 1e-9))
    return [round(i * step, 12) for i in range(count + 1)]


def _tick_label(value: float, step: float) -> str:
    return f"{value:,.0f}" if float(step).is_integer() else f"{value:g}"


def value_label(value: float, scale: Scale) -> str:
    """The value at the end of the line, in the chart's unit."""
    shown = value / scale.divisor
    if not scale.suffix:
        return f"{shown:,.0f}"
    digits = 2 if shown < 10 else 1 if shown < 100 else 0
    return f"{shown:.{digits}f} {scale.suffix}"


def subtitle_for(chart: Chart, scale: Scale) -> str:
    """The subtitle, with the unit when the values are scaled."""
    return chart.subtitle if scale.divisor == 1 else f"{chart.subtitle}, in {scale.words}"


def _months(first: date, last: date, spacing: float) -> list[date]:
    """First days of months between the two dates, thinned to fit `spacing` px."""
    months = []
    year, month = first.year, first.month
    while date(year, month, 1) <= last:
        if date(year, month, 1) >= first:
            months.append(date(year, month, 1))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    stride = max(1, math.ceil(44 / spacing)) if spacing > 0 else 1
    return [m for m in months if (m.year * 12 + m.month - 1) % stride == 0]


def _step_path(xy: Sequence[tuple[float, float]]) -> str:
    x0, y0 = xy[0]
    steps = "".join(f"H{x:.1f}V{y:.1f}" for x, y in xy[1:])
    return f"M{x0:.1f},{y0:.1f}{steps}"


def render(chart: Chart, layout: Layout, palette: Palette, *, first: date, last: date) -> str:
    """The chart as a standalone SVG document.

    `first` and `last` bound the time axis, so every chart shares one axis.
    """
    if not chart.points:
        raise ValueError(f"{chart.name}: no points to draw")
    plot_w = layout.plot_right - layout.plot_left
    plot_h = layout.plot_bottom - layout.plot_top
    span = max((last - first).days, 1)
    largest = max(v for _, v in chart.points)
    scale = scale_for(largest, is_bytes=chart.bytes)
    whole = scale.divisor == 1 and all(float(v).is_integer() for _, v in chart.points)
    ticks = nice_ticks(largest / scale.divisor, whole=whole)
    top = ticks[-1]
    step = ticks[1] - ticks[0]

    def x_of(day: date) -> float:
        return layout.plot_left + plot_w * (day - first).days / span

    def y_of(value: float) -> float:
        return layout.plot_bottom - plot_h * value / top

    subtitle = subtitle_for(chart, scale)
    end_day, end_value = chart.points[-1]
    label = value_label(end_value, scale)
    ident = f"{chart.name}-{layout.width}"
    p = palette
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {layout.width} {layout.height}" '
        f'width="{layout.width}" height="{layout.height}" role="img" '
        f'aria-labelledby="t-{ident} d-{ident}" font-family="{FONT}">',
        f'<title id="t-{ident}">{html.escape(chart.title)}</title>',
        f'<desc id="d-{ident}">{html.escape(subtitle)}. {html.escape(label)} on {end_day}.</desc>',
        f'<rect width="{layout.width}" height="{layout.height}" fill="{p.surface}"/>',
        f'<text x="{layout.pad}" y="{layout.pad + 16}" font-size="16" font-weight="600" '
        f'fill="{p.ink}">{html.escape(chart.title)}</text>',
        f'<text x="{layout.pad}" y="{layout.pad + 38}" font-size="12" fill="{p.ink}" '
        f'fill-opacity="0.72">'
        f"{html.escape(subtitle)}</text>",
    ]
    for tick in ticks:
        y = y_of(tick)
        stroke = p.ink if tick == 0 else p.rule
        parts.append(
            f'<line x1="{layout.plot_left}" x2="{layout.plot_right}" y1="{y:.1f}" y2="{y:.1f}" '
            f'stroke="{stroke}" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{layout.plot_left - 8}" y="{y + 4:.1f}" font-size="11" text-anchor="end" '
            f'fill="{p.ink}" fill-opacity="0.72" font-family="{MONO}">'
            f"{_tick_label(tick, step)}</text>"
        )
    axis_y = layout.plot_bottom
    for month in _months(first, last, plot_w * 30.44 / span):
        x = x_of(month)
        text = str(month.year) if month.month == 1 else month.strftime("%b")
        parts.append(
            f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{axis_y}" y2="{axis_y + 4}" stroke="{p.ink}"/>'
        )
        parts.append(
            f'<text x="{x:.1f}" y="{axis_y + 20}" font-size="11" text-anchor="middle" '
            f'fill="{p.ink}" fill-opacity="0.72" font-family="{MONO}">{text}</text>'
        )
    xy = [(x_of(day), y_of(value / scale.divisor)) for day, value in chart.points]
    end_x, end_y = xy[-1]
    parts += [
        f'<path d="{_step_path(xy)}" fill="none" stroke="{p.line}" stroke-width="2" '
        f'stroke-linejoin="round" stroke-linecap="round"/>',
        f'<circle cx="{end_x:.1f}" cy="{end_y:.1f}" r="4" fill="{p.line}" '
        f'stroke="{p.surface}" stroke-width="2"/>',
        f'<text x="{end_x + 9:.1f}" y="{end_y + 4:.1f}" font-size="12" font-weight="600" '
        f'fill="{p.ink}">{html.escape(label)}</text>',
        f'<text x="{layout.width - layout.pad}" y="{layout.height - layout.pad}" font-size="10" '
        f'text-anchor="end" '
        f'fill="{p.ink}" fill-opacity="0.72">{SOURCE} · as of {last}</text>',
        "</svg>",
    ]
    return "\n".join(parts) + "\n"
