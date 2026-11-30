"""Step-line SVG charts of the registry's growth."""

from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from datetime import date, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from registry import charts

PALETTE = charts.Palette(line="#4163cc", ink="#16170f", surface="#fcfcfa", rule="#d6d5ca")
SVG = "{http://www.w3.org/2000/svg}"
FIRST = date(2026, 6, 9)
LAST = date(2026, 11, 29)


def chart(points, **kwargs):
    return charts.Chart(
        "size", "Size", "Total data size", "Sum of asset file sizes", points, **kwargs
    )


def texts(svg):
    return [el.text for el in ET.fromstring(svg).iter(f"{SVG}text")]


@given(st.floats(min_value=1e-6, max_value=1e18, allow_nan=False), st.booleans())
def test_ticks_start_at_zero_reach_the_value_and_stay_few(largest, whole):
    ticks = charts.nice_ticks(largest, whole=whole)
    step = ticks[1] - ticks[0]
    assert ticks[0] == 0
    assert ticks[-1] >= largest * (1 - 1e-9)
    assert 2 <= len(ticks) <= 5
    assert all(
        math.isclose(b - a, step, rel_tol=1e-6) for a, b in zip(ticks, ticks[1:], strict=False)
    )
    mantissa = step / 10 ** math.floor(math.log10(step))
    assert any(math.isclose(mantissa, m, rel_tol=1e-6) for m in (1, 2, 2.5, 5))
    if whole:
        assert step >= 1


def test_ticks_for_nothing_still_draw_an_axis():
    assert charts.nice_ticks(0, whole=True) == [0.0, 1.0]


@given(st.floats(min_value=1, max_value=1e17, allow_nan=False), st.booleans())
def test_a_scaled_value_reads_from_1_to_under_1000(largest, is_bytes):
    scale = charts.scale_for(largest, is_bytes=is_bytes)
    units = charts.BYTE_UNITS if is_bytes else charts.COUNT_UNITS
    largest_unit = 1000.0 ** (len(units) - 1)
    assert 1 <= largest / scale.divisor < 1000 or scale.divisor == largest_unit


@pytest.mark.parametrize(
    ("value", "is_bytes", "label"),
    [
        (104, False, "104"),
        (2_504_259_699, False, "2.50 B"),
        (8_368_492_299_160, True, "8.37 TB"),
        (45_600_000_000_000, True, "45.6 TB"),
        (459_000_000_000_000, True, "459 TB"),
        (12_000, False, "12.0 K"),
    ],
)
def test_the_end_label_uses_the_unit(value, is_bytes, label):
    assert charts.value_label(value, charts.scale_for(value, is_bytes=is_bytes)) == label


def test_the_subtitle_names_a_scaled_unit():
    sized = chart([(FIRST, 8e12)], bytes=True)
    assert charts.subtitle_for(sized, charts.scale_for(8e12, is_bytes=True)) == (
        "Sum of asset file sizes, in TB"
    )
    assert charts.subtitle_for(sized, charts.scale_for(104, is_bytes=False)) == (
        "Sum of asset file sizes"
    )


class TestRender:
    def test_is_a_titled_svg_document(self):
        svg = charts.render(
            chart([(FIRST, 1e12), (LAST, 8.4e12)], bytes=True),
            charts.WIDE,
            PALETTE,
            first=FIRST,
            last=LAST,
        )
        root = ET.fromstring(svg)
        assert root.get("viewBox") == "0 0 720 320"
        assert root.find(f"{SVG}title").text == "Total data size"
        assert (
            root.find(f"{SVG}desc").text == "Sum of asset file sizes, in TB. 8.40 TB on 2026-11-29."
        )
        assert "8.40 TB" in texts(svg)
        assert f"registry.portolan-sdi.org · as of {LAST}" in texts(svg)

    def test_uses_only_the_palette_colors(self):
        svg = charts.render(
            chart([(FIRST, 3), (LAST, 9)]), charts.NARROW, PALETTE, first=FIRST, last=LAST
        )
        colors = {
            el.get(attr)
            for el in ET.fromstring(svg).iter()
            for attr in ("fill", "stroke")
            if el.get(attr) not in (None, "none")
        }
        assert colors <= {PALETTE.line, PALETTE.ink, PALETTE.surface, PALETTE.rule}

    def test_ids_differ_between_layouts(self):
        series = chart([(FIRST, 3)])
        wide = ET.fromstring(charts.render(series, charts.WIDE, PALETTE, first=FIRST, last=LAST))
        narrow = ET.fromstring(
            charts.render(series, charts.NARROW, PALETTE, first=FIRST, last=LAST)
        )
        ids = lambda root: {el.get("id") for el in root.iter() if el.get("id")}  # noqa: E731
        assert ids(wide) and not ids(wide) & ids(narrow)

    def test_escapes_the_words(self):
        series = charts.Chart("x", "X", "A <b> & c", "d", [(FIRST, 1)])
        assert (
            ET.fromstring(charts.render(series, charts.WIDE, PALETTE, first=FIRST, last=LAST))
            .find(f"{SVG}title")
            .text
            == "A <b> & c"
        )

    def test_a_late_series_starts_inside_the_axis(self):
        late = FIRST + timedelta(days=22)
        svg = charts.render(
            chart([(late, 5), (LAST, 6)]), charts.WIDE, PALETTE, first=FIRST, last=LAST
        )
        path = next(ET.fromstring(svg).iter(f"{SVG}path")).get("d")
        assert float(path[1:].split(",")[0]) > charts.WIDE.plot_left

    def test_one_day_of_history_draws(self):
        svg = charts.render(chart([(FIRST, 1)]), charts.WIDE, PALETTE, first=FIRST, last=FIRST)
        assert (
            next(ET.fromstring(svg).iter(f"{SVG}circle")).get("cx")
            == f"{charts.WIDE.plot_left:.1f}"
        )

    def test_refuses_an_empty_series(self):
        with pytest.raises(ValueError, match="no points"):
            charts.render(chart([]), charts.WIDE, PALETTE, first=FIRST, last=LAST)

    def test_labels_months_and_names_the_year_in_january(self):
        svg = charts.render(
            chart([(date(2026, 11, 1), 1)]),
            charts.WIDE,
            PALETTE,
            first=date(2026, 11, 1),
            last=date(2027, 2, 10),
        )
        assert {"Nov", "Dec", "2027", "Feb"} <= set(texts(svg))

    def test_thins_month_labels_on_a_long_axis(self):
        first, last = date(2026, 1, 1), date(2030, 1, 1)
        svg = charts.render(chart([(first, 1)]), charts.NARROW, PALETTE, first=first, last=last)
        months = [
            t
            for t in texts(svg)
            if t
            in {
                "Jan",
                "Feb",
                "Mar",
                "Apr",
                "May",
                "Jun",
                "Jul",
                "Aug",
                "Sep",
                "Oct",
                "Nov",
                "Dec",
                "2026",
                "2027",
                "2028",
                "2029",
                "2030",
            }
        ]
        assert 0 < len(months) <= 7
