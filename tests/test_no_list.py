import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError

from .test_integration import URL2, call

DOMAIN = "meal_planner_ai"


async def test_no_shopping_list(hass: HomeAssistant):
    """Einstellung „keine Einkaufsliste“: keine eigene Liste, nichts wird eingetragen."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    values = [o["value"] for o in result["data_schema"].schema["shopping_list"].config["options"]]
    assert values[-2:] == ["own", "none"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"shopping_list": "none"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"devices": ["stove_oven"]})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"ai_task": "none"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"display": "none"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    assert hass.states.get("todo.meal_planner_shopping_list") is None
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    planner = entry.runtime_data.planner
    assert planner._list_entity() is None
    dish = {"ingredients_ready": False, "own_recipe": False, "recipe_id": "x", "choice": planner.trip_keys[0]}
    assert planner._wants_list({}, dish) is False
    assert await planner.async_sync() == {"added": [], "removed": [], "errors": []}

    with pytest.raises(ServiceValidationError):
        await call(hass, "add_to_shopping_list", {"url": URL2})

    sensors = [s for s in hass.states.async_all("sensor") if "shopping_list" in s.attributes]
    assert sensors and all(s.attributes["shopping_list"] is False for s in sensors)
