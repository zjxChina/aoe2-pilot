"""Select packaged economy references for an XS opening decision."""

from ...knowledge import read_card

from .food_transition import FOOD_KINDS


ECONOMY_CARDS = ("economy-allocation", "food-income", "wood-income", "gold-income",
                 "stone-income", "resource-dropoff", "building-layout")
FOOD_SEARCH_CARD = "find-food-xs"


def load_economy_knowledge():
    return {name: read_card(f"{name}.md") for name in (*ECONOMY_CARDS, FOOD_SEARCH_CARD)}


def select_economy_cards(context, visible_resources=None):
    remaining = (sum(visible_resources[kind]["remaining"] for kind in FOOD_KINDS) if visible_resources is not None
                 else sum(bucket["remaining"] for bucket in context["actionable_wild_food"].values()))
    stock = context["recent_stock"]
    if remaining <= 120 or (stock["window_game_s"] >= 15 and not stock["increases"]):
        return (*ECONOMY_CARDS, FOOD_SEARCH_CARD)
    return ECONOMY_CARDS
