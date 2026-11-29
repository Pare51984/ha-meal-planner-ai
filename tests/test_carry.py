"""Nicht gekochte Gerichte in die nächste Woche mitnehmen (Issue #1): von Hand oder per Einstellung."""
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from .test_external import _external
from .test_hardening import SVC, _ai_setup
from .test_integration import PAGES, URL1, URL2, call, page
from .test_workflow import URL3, fake_fetch2

URL5 = "https://www.chefkoch.de/rezepte/5/Ofenkartoffeln.html"


async def _week_end(hass, freezer, options=None, before_deadline=None):
    """Laufende Woche mit drei Gerichten, neue Vorschläge, dann Auswahlschluss."""
    PAGES[URL5] = page("Ofenkartoffeln mit Quark", ["1 kg Kartoffeln", "500 g Quark"], 450, URL5)
    freezer.move_to("2026-11-13 18:30:00+01:00")
    entry = await _external(hass)
    _ai_setup(hass, entry)
    if options:
        hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
    await hass.async_block_till_done()
    planner = entry.runtime_data.planner
    with patch(f"{SVC}.fetch_html", side_effect=fake_fetch2):
        await call(hass, "import_week", {"dishes": [
            {"title": "Linsencurry", "url": URL2, "choice": "trip1"},
            {"title": "Gemüsepfanne", "url": URL3, "choice": "trip1"},
            {"title": "Nudeln mit Spinat", "url": URL1, "choice": "trip2"},
            {"title": "Nicht gewählt", "choice": "none"}]})
        dish = {d["title"]: d for d in planner.boards["current"]["dishes"]}
        await call(hass, "mark_cooked", {"dish_id": dish["Gemüsepfanne"]["id"]})
        if before_deadline:
            await before_deadline(dish)
        await call(hass, "submit_proposals", {"dishes": [{"title": "Ofenkartoffeln mit Quark", "url": URL5}],
                                              "final": True})
        new = planner.boards["next"]["dishes"][0]
        await call(hass, "choose_dish", {"dish_id": new["id"], "choice": "trip1"})
        res = await call(hass, "finalize_week", {})
    return planner, dish, res


async def test_manual_carry_moves_dish_to_new_week(hass: HomeAssistant, freezer):
    async def mark(dish):
        res = await call(hass, "carry_dish", {"dish_id": dish["Linsencurry"]["id"]})
        assert res["carries"] is True
        with pytest.raises(ServiceValidationError):  # schon gekocht
            await call(hass, "carry_dish", {"dish_id": dish["Gemüsepfanne"]["id"]})

    planner, _, res = await _week_end(hass, freezer, before_deadline=mark)
    week = planner.boards["current"]["dishes"]
    assert [d["title"] for d in week] == ["Linsencurry", "Ofenkartoffeln mit Quark"]
    copy = week[0]
    # schon auf der Liste bzw. eingekauft: kommt nicht nochmal drauf
    assert copy["carried"] and copy["ingredients_ready"] and not copy["on_list"] and copy["choice"] == "trip1"
    assert copy["carry"] is None and not copy["cooked_on"]
    assert res["carried"] == ["Linsencurry"]
    st = hass.states.get("sensor.meal_planner_week")
    assert st.attributes["schedule"]["carry_over"] is False
    assert st.attributes["dishes"][0]["carried"] is True


async def test_automatic_carry_option(hass: HomeAssistant, freezer):
    async def opt_out(dish):
        await call(hass, "carry_dish", {"dish_id": dish["Linsencurry"]["id"], "carry": False})

    planner, _, res = await _week_end(hass, freezer, options={"carry_over": True}, before_deadline=opt_out)
    titles = [d["title"] for d in planner.boards["current"]["dishes"]]
    # gewählt und nicht gekocht: mit; gekocht, nicht gewählt oder von Hand abgelehnt: nicht
    assert titles == ["Nudeln mit Spinat", "Ofenkartoffeln mit Quark"], titles
    nudeln = planner.boards["current"]["dishes"][0]
    assert nudeln["choice"] == "trip2" and nudeln["carried"]


async def test_no_carry_by_default(hass: HomeAssistant, freezer):
    planner, _, res = await _week_end(hass, freezer)
    assert [d["title"] for d in planner.boards["current"]["dishes"]] == ["Ofenkartoffeln mit Quark"]
    assert res["carried"] == []
