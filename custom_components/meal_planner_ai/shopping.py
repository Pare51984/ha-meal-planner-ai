"""Zutaten in die gewählte To-do-Liste schreiben und wieder austragen.

Format wie im bisherigen Planer: Artikelname (Katalogname) als Eintrag, in der
Beschreibung Teile "<Menge> (<Gericht>)", mehrere Gerichte mit " + " verbunden.
So kann jedes Gericht einzeln wieder ausgetragen werden. Abgehakte Einträge
werden nie angefasst und nie neu angelegt.

Gelöscht werden nur Einträge, die die Integration selbst angelegt hat (Namen je Liste
im Speicher unter OWNED_KEY). In einen Eintrag des Haushalts (z. B. selbst eingetragene
„Milch“) wird nur ein Teil in die Beschreibung geschrieben; beim Austragen wird die
Beschreibung wiederhergestellt, der Eintrag bleibt stehen.
"""

from __future__ import annotations

import logging
import math
from typing import Any

from homeassistant.components.todo import TodoListEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .classify import format_amount, parse_ingredient, servings_from_yields

_LOGGER = logging.getLogger(__name__)

OWNED_KEY = "shopping_owned"  # {Listen-Entität: [Artikelnamen in Kleinbuchstaben, die wir angelegt haben]}
_OWNED_MAX = 500


class _Owned:
    """Welche offenen Einträge hat die Integration selbst angelegt? Liegt im Rezeptspeicher (meta)."""

    def __init__(self, store: Any, entity_id: str) -> None:
        self._store = store
        self._entity = entity_id
        data = store.meta.get(OWNED_KEY) if store is not None else None
        self._names: list[str] = list((data or {}).get(entity_id, []))

    def __contains__(self, name: str) -> bool:
        return name.strip().lower() in self._names

    def add(self, name: str) -> None:
        key = name.strip().lower()
        if key not in self._names:
            self._names = [*self._names, key][-_OWNED_MAX:]
            self._save()

    def discard(self, name: str) -> None:
        key = name.strip().lower()
        if key in self._names:
            self._names = [n for n in self._names if n != key]
            self._save()

    def _save(self) -> None:
        if self._store is None:
            return
        data = dict(self._store.meta.get(OWNED_KEY) or {})
        data[self._entity] = self._names
        self._store.set_meta(OWNED_KEY, data)


def _only_ours(description: str | None) -> bool:
    """Besteht die Beschreibung nur aus unseren Teilen „… (Gericht)“? Leer zählt nicht."""
    parts = [p.strip() for p in (description or "").split(" + ") if p.strip()]
    return bool(parts) and all(p.endswith(")") for p in parts)

DEFAULT_STAPLES = "Salz, Pfeffer, Zucker, Öl, Olivenöl, Rapsöl, Sonnenblumenöl, Pflanzenöl, Essig, Mehl, Brühe, Gemüsebrühe, Wasser"
DEFAULT_CATALOG = """Emmentaler gerieben = Reibekäse
geriebener Käse = Reibekäse
passierte Tomaten = Dosentomaten
stückige Tomaten = Dosentomaten
Wirsing = Kohl
Schlagsahne = Sahne
rote Linsen = Linsen
Rinderhack = Hackfleisch
gemischtes Hackfleisch = Hackfleisch
Möhren = Karotten
Möhre = Karotten
TK-Blattspinat = Spinat
Blattspinat = Spinat
Staudensellerie = Sellerie"""

_SPICE_WORDS = (
    "pulver", "gewürz", "oregano", "thymian", "rosmarin", "majoran", "kümmel", "kreuzkümmel",
    "zimt", "muskat", "curry", "kurkuma", "paprika edelsüß", "paprika rosenscharf", "chili",
    "cayenne", "lorbeer", "nelke", "piment", "italienische kräuter",
    "kräuter der provence", "garam masala", "zatar", "ras el hanout",
    "senfsaat", "fenchelsaat", "anis", "vanille", "brühwürfel", "brühpulver", "fond",
    "edelsüß", "edelsuess", "rosenscharf",
    # andere Sprachen (nur eindeutige Gewürze; "Paprika" allein ist auf Deutsch das Gemüse)
    "powder", "ground cumin", "cinnamon", "nutmeg", "bay leaf", "dried thyme", "dried oregano", "smoked paprika",
    "comino", "pimentón", "canela", "nuez moscada", "laurel", "cominho", "colorau", "noz-moscada", "louro",
    "cannelle", "muscade", "herbes de provence", "piment d'espelette",
)


def parse_staples(text: str | None) -> set[str]:
    return {p.strip().lower() for p in (text if text is not None else DEFAULT_STAPLES).split(",") if p.strip()}


def parse_catalog(text: str | None) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for line in (text if text is not None else DEFAULT_CATALOG).splitlines():
        if "=" in line:
            left, right = line.split("=", 1)
        elif "->" in line:
            left, right = line.split("->", 1)
        else:
            continue
        if left.strip() and right.strip():
            mapping[left.strip().lower()] = right.strip()
    return mapping


def is_staple(name: str, staples: set[str], skip_spices: bool) -> bool:
    """Öffentlich für den Planer: auch von der KI aufbereitete Namen prüfen."""
    return _is_staple(name, staples, skip_spices)


def _is_staple(name: str, staples: set[str], skip_spices: bool) -> bool:
    low = name.lower().strip(" .")
    if low in staples or any(low == f"etwas {s}" for s in staples):
        return True
    # Zusammensetzungen wie "Jodsalz", "Meersalz", "Weizenmehl" (nur längere Grundzutaten, nicht "Öl");
    # bei mehreren Wörtern zählt das letzte: "weißer Pfeffer", "frisch gemahlener Pfeffer", "brauner Zucker"
    last = low.split()[-1] if low.split() else low
    if last in staples or any(len(s) >= 4 and last.endswith(s) for s in staples):
        return True
    for sep in (" und ", ", ", " & "):
        if sep in low and all(p.strip() in staples for p in low.split(sep)):
            return True
    return skip_spices and any(w in low for w in _SPICE_WORDS) and "schote" not in low


def round_amount(amount: float | None, unit: str | None) -> float | None:
    """Sinnvoll runden: Gramm/ml auf 5er bzw. 10er, Stück auf ganze, Löffel auf halbe."""
    if amount is None:
        return None
    u = (unit or "").lower().rstrip(".")
    if u in ("g", "ml", "gr"):
        step = 10 if amount >= 500 else 5
        return max(step, math.floor(amount / step + 0.5) * step)
    if u in ("kg", "l"):
        return round(amount * 4) / 4 or 0.25
    if u in ("el", "tl", "msp", "prise", "prisen", "prise(n)"):
        return max(0.5, round(amount * 2) / 2)
    if not u or u.startswith(("stück", "stk", "zehe", "dose", "bund", "becher", "pck", "pkt",
                              "päckchen", "packung", "scheibe", "stange", "knolle", "kopf", "glas")):
        return float(max(1, math.ceil(amount - 0.15)))
    return round(amount, 1)


def build_items(
    recipe: dict[str, Any],
    portions: float | None,
    staples: set[str] | None = None,
    skip_spices: bool = True,
) -> tuple[list[dict[str, str]], list[str]]:
    """Einträge bauen: Name + Menge (auf Portionen umgerechnet), Grundzutaten weglassen."""
    staples = parse_staples(None) if staples is None else staples
    base = servings_from_yields(recipe.get("yields"))
    factor = portions / base if portions and base else 1.0
    merged: dict[str, dict[str, str]] = {}
    skipped: list[str] = []
    for line in recipe.get("ingredients") or []:
        parsed = parse_ingredient(line)
        name = parsed["name"]
        if not name:
            continue
        if _is_staple(name, staples, skip_spices):
            skipped.append(name)
            continue
        amount = parsed["amount"] * factor if parsed["amount"] is not None else None
        amount = round_amount(amount, parsed["unit"])
        spec = format_amount(amount, parsed["unit"])
        if parsed["note"]:
            spec = f"{spec}, {parsed['note']}" if spec else parsed["note"]
        key = name.lower()
        if key in merged:
            merged[key]["spec"] = " und ".join(x for x in (merged[key]["spec"], spec) if x)
        else:
            merged[key] = {"name": name, "spec": spec}
    return list(merged.values()), skipped


def apply_catalog(items: list[dict[str, str]], catalog: dict[str, str]) -> list[dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for item in items:
        name = catalog.get(item["name"].strip().lower(), item["name"].strip())
        key = name.lower()
        if key in out:
            out[key]["spec"] = " und ".join(x for x in (out[key]["spec"], item["spec"]) if x)
        else:
            out[key] = {"name": name, "spec": item["spec"]}
    return list(out.values())


def _variants(key: str) -> list[str]:
    """Einzahl/Mehrzahl-Varianten, damit 'Zwiebel' und 'Zwiebeln' derselbe Artikel sind."""
    out = [key]
    for suffix in ("n", "en", "e", "s"):
        out.append(key + suffix)
        if key.endswith(suffix) and len(key) > len(suffix) + 2:
            out.append(key[: -len(suffix)])
    return out


def _find_existing(existing: dict[str, dict[str, Any]], name: str) -> dict[str, Any] | None:
    for variant in _variants(name.strip().lower()):
        if variant in existing:
            return existing[variant]
    return None


def _part(spec: str, tag: str) -> str:
    return f"{spec} {_marker(tag)}" if spec else _marker(tag)


def _marker(tag: str) -> str:
    """„(Gericht)“; ein „ + “ im Titel würde mit dem Trenner zwischen Gerichten verwechselt."""
    return f"({tag.replace(' + ', ' & ')})"


def has_tag(description: str | None, tag: str) -> bool:
    """Steht ein Teil „… (Gericht)“ in der Beschreibung? Gleiche Regel wie strip_tag."""
    marker = _marker(tag)
    return any(p.strip().endswith(marker) for p in (description or "").split(" + "))


def strip_tag(description: str | None, tag: str) -> str:
    marker = _marker(tag)
    parts = [p.strip() for p in (description or "").split(" + ")]
    return " + ".join(p for p in parts if p and not p.endswith(marker))


async def _features(hass: HomeAssistant, entity_id: str) -> int:
    state = hass.states.get(entity_id)
    if state is None:
        raise HomeAssistantError(f"Einkaufsliste {entity_id} nicht gefunden.")
    return int(state.attributes.get("supported_features", 0))


async def _open_items(hass: HomeAssistant, entity_id: str) -> list[dict[str, Any]]:
    resp = await hass.services.async_call(
        "todo", "get_items", {"entity_id": entity_id, "status": "needs_action"},
        blocking=True, return_response=True,
    )
    return list((resp or {}).get(entity_id, {}).get("items", []))


async def _item_call(hass: HomeAssistant, entity_id: str, service: str, data: dict[str, Any]) -> bool:
    """update_item/remove_item für einen Eintrag; False, wenn es den Eintrag nicht mehr gibt.

    Manche Listen (z. B. Bring!) liefern nach jeder Änderung frische Daten, ein vorher gelesener
    Eintrag kann dann schon weg sein oder anders heißen. Das ist kein Fehler für den Nutzer."""
    try:
        await hass.services.async_call("todo", service, {"entity_id": entity_id, **data}, blocking=True)
    except ServiceValidationError as err:
        _LOGGER.debug("%s auf %s übersprungen: %s", service, entity_id, err)
        return False
    return True


async def async_add_items(
    hass: HomeAssistant, entity_id: str | None, items: list[dict[str, str]], tag: str, store: Any = None
) -> list[dict[str, str]]:
    """Zutaten eines Gerichts eintragen; vorhandene offene Artikel bekommen einen weiteren Teil.

    store: Rezeptspeicher, in dem gemerkt wird, welche Einträge wir selbst angelegt haben."""
    if not entity_id:  # Einstellung „keine Einkaufsliste“
        return []
    owned = _Owned(store, entity_id)
    features = await _features(hass, entity_id)
    if not features & TodoListEntityFeature.CREATE_TODO_ITEM:
        raise HomeAssistantError(f"In {entity_id} können keine Einträge angelegt werden.")
    with_desc = bool(features & TodoListEntityFeature.SET_DESCRIPTION_ON_ITEM)
    can_update = bool(features & TodoListEntityFeature.UPDATE_TODO_ITEM)
    existing = {i["summary"].strip().lower(): i for i in await _open_items(hass, entity_id)}
    result: list[dict[str, str]] = []
    for item in items:
        if not with_desc:
            text = f"{item['name']} – {_part(item['spec'], tag)}"
            if text.lower() not in existing:
                await hass.services.async_call(
                    "todo", "add_item", {"entity_id": entity_id, "item": text}, blocking=True)
            result.append({"name": text, "spec": "", "action": "added"})
            continue
        part = _part(item["spec"], tag)
        found = _find_existing(existing, item["name"])
        if found and can_update and found.get("uid"):
            desc = found.get("description") or ""
            if has_tag(desc, tag):
                result.append({**item, "action": "already"})
                continue
            new_desc = f"{desc} + {part}" if desc else part
            if found["summary"] in owned and not _only_ours(desc):
                owned.discard(found["summary"])  # gleichnamiger Eintrag des Haushalts, nicht unserer
            if await _item_call(hass, entity_id, "update_item", {"item": found["uid"], "description": new_desc}):
                found["description"] = new_desc
                result.append({**item, "action": "merged"})
                continue
            # Eintrag inzwischen weg (abgehakt, gelöscht, neu vergeben): frisch lesen und neu versuchen
            existing = {i["summary"].strip().lower(): i for i in await _open_items(hass, entity_id)}
            found = _find_existing(existing, item["name"])
            if found and found.get("uid") and has_tag(found.get("description"), tag):
                result.append({**item, "action": "already"})
                continue
            if found and found.get("uid"):
                desc = found.get("description") or ""
                new_desc = f"{desc} + {part}" if desc else part
                if found["summary"] in owned and not _only_ours(desc):
                    owned.discard(found["summary"])
                if await _item_call(hass, entity_id, "update_item", {"item": found["uid"], "description": new_desc}):
                    found["description"] = new_desc
                    result.append({**item, "action": "merged"})
                    continue
        await hass.services.async_call(
            "todo", "add_item",
            {"entity_id": entity_id, "item": item["name"], "description": part}, blocking=True)
        owned.add(item["name"])
        result.append({**item, "action": "added"})
        # Namen sind innerhalb eines Gerichts eindeutig: lokal merken statt die ganze Liste neu zu laden
        existing[item["name"].strip().lower()] = {"summary": item["name"], "description": part}
    return result


async def async_remove_tag(hass: HomeAssistant, entity_id: str | None, tag: str, store: Any = None) -> list[str]:
    """Alle Teile eines Gerichts aus offenen Einträgen entfernen.

    Leer gewordene Einträge werden nur gelöscht, wenn wir sie selbst angelegt haben; bei Einträgen
    des Haushalts wird nur unser Teil aus der Beschreibung genommen (die ursprüngliche bleibt).

    Nach jeder Änderung wird die Liste neu gelesen, weil manche Listen dabei die IDs neu vergeben.
    Einträge, die es nicht mehr gibt, werden still übergangen (dann ist ja nichts mehr auszutragen)."""
    if not entity_id:  # Einstellung „keine Einkaufsliste“
        return []
    owned = _Owned(store, entity_id)
    features = await _features(hass, entity_id)
    with_desc = bool(features & TodoListEntityFeature.SET_DESCRIPTION_ON_ITEM)
    marker = _marker(tag)
    removed: list[str] = []
    failed: dict[str, int] = {}
    for _ in range(200):  # Notbremse, normal sind es wenige Einträge
        items = await _open_items(hass, entity_id)
        if with_desc:
            hits = [i for i in items if has_tag(i.get("description"), tag)
                    and failed.get(i["summary"], 0) < 2]
        else:
            hits = [i for i in items if i["summary"].endswith(marker) and failed.get(i["summary"], 0) < 2]
        if not hits:
            break
        item = hits[0]
        rest = strip_tag(item.get("description"), tag) if with_desc else ""
        if rest and rest == (item.get("description") or "").strip():
            break  # nichts zu entfernen (sollte mit has_tag nicht vorkommen): nie im Kreis laufen
        ours = not with_desc or item["summary"] in owned
        if rest or not ours:
            ok = await _item_call(hass, entity_id, "update_item", {"item": item["uid"], "description": rest})
        else:
            ok = await _item_call(hass, entity_id, "remove_item", {"item": item["uid"]})
            if ok:
                owned.discard(item["summary"])
        if ok:
            removed.append(item["summary"])
        else:
            # frisch gelesen nochmal versuchen (neue ID), danach in Ruhe lassen
            failed[item["summary"]] = failed.get(item["summary"], 0) + 1
    return removed
