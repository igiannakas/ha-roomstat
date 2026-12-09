"""The card's hot water row rendered in Chromium (2.28.7 review, MAJOR-1).

``tests/card_render.js`` lays the room card out with Playwright at the
owner's phone (390 px, 2 cards a row and 1), and on a desktop with 4
columns, running, as a full cycle and with a problem, with and without the
Stop pill, and presses the pill.  Skipped when Node, Playwright or its
browser is not there (nothing is installed for it).

Until the review the pill took its width from the line: on the half-width
phone card the text shrank 119 → 49 px ("Hot wa…") for the whole run, and
"· problem" was cut off there and on the desktop.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_TESTS = Path(__file__).parent
_CARD = _TESTS.parent / "custom_components" / "roomstat" / "www" / "roomstat-card.js"
_NODE = shutil.which("node")


@pytest.fixture(scope="module")
def rendered():
    if _NODE is None:
        pytest.skip("Node is not installed")
    proc = subprocess.run([_NODE, str(_TESTS / "card_render.js"), str(_CARD)],
                          capture_output=True, text=True, timeout=180, check=True)
    out = proc.stdout.strip()
    if out.startswith("SKIP:"):
        pytest.skip(out)
    return json.loads(out)


SIZES = ["phone_2col", "phone_1col", "desktop_4col"]
RUNS = ["heating", "full", "problem"]


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("run", RUNS)
def test_the_line_keeps_its_width_when_the_pill_appears(rendered, size, run):
    without = rendered["sizes"][size][run]
    with_pill = rendered["sizes"][size][f"{run}_stop"]
    assert with_pill["stopVisible"] and not without["stopVisible"]
    # The text gets as much width as without the pill (to the pixel) ...
    assert with_pill["textW"] >= without["textW"] - 0.5, (size, run)
    # ... and the pill never sits over it.
    assert not with_pill["stopOverlapsText"]


@pytest.mark.parametrize("size", SIZES)
def test_problem_is_never_the_part_cut_off(rendered, size):
    for case in ("problem", "problem_stop"):
        assert rendered["sizes"][size][case]["problemVisible"], (size, case)
    for case in ("heating", "heating_stop"):
        assert not rendered["sizes"][size][case]["problemVisible"]


def test_the_owners_phone_card_shows_what_it_showed_before_the_pill(rendered):
    """At 2 cards a row the line is 119 px; the text keeps all of it."""
    phone = rendered["sizes"]["phone_2col"]
    assert round(phone["heating_stop"]["textW"]) == round(phone["heating"]["textW"]) == 119
    # The pill goes under the line there: the header grows by the pill's
    # line, 23 px (19 + the 4 px gap), only while Stop is shown.
    assert phone["heating_stop"]["headH"] - phone["heating"]["headH"] == pytest.approx(23, abs=1)


def test_where_both_fit_the_pill_shares_the_line_and_adds_3_px(rendered):
    phone = rendered["sizes"]["phone_1col"]
    assert phone["heating_stop"]["headH"] - phone["heating"]["headH"] == pytest.approx(3, abs=1)


def test_a_double_tap_calls_the_service_once_and_shows_no_refusal(rendered):
    got = rendered["interaction"]
    assert got["double_tap"] == ['call roomstat.hot_water_stop {}']
    assert got["hidden_after"] is True


def test_presses_around_the_pill(rendered):
    got = rendered["interaction"]
    # Begun beside the pill and released on it: no more-info (the header's
    # pointerup still cancels its hold), and no stop either.
    assert got["press_beside_released_on"] == []
    # A long press on the pill is a press of the pill, never more-info.
    assert got["long_press_on"] == ["call"]
    # A right-click on it is kept from the browser's menu, as on the header.
    assert got["contextmenu_prevented"] is True
    # The header's own long press still opens more-info.
    assert got["long_press_header"] == ["more-info"]
