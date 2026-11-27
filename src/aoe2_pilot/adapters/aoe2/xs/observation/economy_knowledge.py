"""Select packaged economy references for an XS opening decision."""

from ...knowledge import read_card
from ..bridge.xs_bridge import RESOURCES, SOURCES, STOCK_BY_SOURCE


ECONOMY_CARDS = ("economy-allocation", "food-income", "wood-income", "gold-income",
                 "stone-income", "resource-dropoff", "building-layout", "find-food-xs", "villager-production")


def load_economy_knowledge():
    return {name: read_card(f"{name}.md") for name in ECONOMY_CARDS}


def select_economy_cards(last_choice=None, *, search_intent=None, food_plan=None):
    choice = last_choice or {}
    selected = {"economy-allocation"}
    requested = choice.get("knowledge_card")
    if requested in ECONOMY_CARDS:
        selected.add(requested)

    action = choice.get("action")
    if action == "train":
        selected.add("villager-production")
    if action == "build":
        selected.add("building-layout")
        building = choice.get("building")
        if isinstance(building, str) and building in RESOURCES:
            selected.add("resource-dropoff")
        if building in ("mill", "farm"):
            selected.add("food-income")

    if food_plan:
        selected.add("food-income")
    search = (search_intent or {}).get("resource")
    for kind in (search, choice.get("resource") if action == "gather" else None):
        if isinstance(kind, str):
            stock = STOCK_BY_SOURCE.get(kind, kind)
            if stock in SOURCES:
                selected.add(f"{stock}-income")
    if isinstance(search, str) and search in SOURCES["food"] | {"food"}:
        selected.add("find-food-xs")
    return tuple(card for card in ECONOMY_CARDS if card in selected)
