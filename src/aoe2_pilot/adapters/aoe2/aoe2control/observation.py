"""Translate player-view Agent Bridge observations to the game runner's snapshot."""

from ..xs.bridge.xs_bridge import (
    CASTLE_BUILDINGS, ECONOMIC_TECHS, FEUDAL_BUILDINGS, MAP_RESOURCES, MILITARY_NAMES, MINERAL_QUANTITY_FIELDS,
    STOCK_BY_SOURCE, Snapshot,
)


ENTITY_FIELDS = (
    "id", "access", "owner", "type_id", "class_id", "category", "x", "y", "z", "alive", "status",
    "idle", "scouting", "commandable", "target_object_id", "action", "carry_resource", "carry_amount",
    "hitpoints", "max_hitpoints", "train_count", "researching", "progress_type", "progress_value",
)
OBSERVE = dict(entity_fields=list(ENTITY_FIELDS), object_types="relevant", technologies="all")
BUILDING_KINDS = {109: "town_center", **{ident: name for name, ident in FEUDAL_BUILDINGS.items()}}
# AoE2 UnitClass and ResourceType IDs.
RESOURCE_KINDS = {907: "berries", 908: "stone", 909: "hunt", 910: "hunt", 915: "wood", 932: "gold", 958: "livestock"}
STATIC_RESOURCE_KINDS = {"wood", "berries", "gold", "stone"}
RESOURCE_NAMES = ("food", "wood", "stone", "gold")
POPULATION = 11
VILLAGERS_CREATED = 248
FEUDAL, CASTLE = 101, 102
SCOUT_TYPES = {448, 751, 1755}


def cost(row):
    if row is None:
        return None
    result = dict.fromkeys(RESOURCE_NAMES, 0)
    for item in row.get("cost", ()):
        index = item["resource"]
        if 0 <= index < len(RESOURCE_NAMES):
            result[RESOURCE_NAMES[index]] = item["amount"]
    return result


def object_type(raw, ident):
    return next((row for row in raw["object_types"] if row["id"] == ident), None)


def pending_units(row):
    if row is not None:
        count, total = row.get("count"), row.get("count_with_queued")
        if type(count) is int and type(total) is int and 0 <= count <= total:
            return total - count
    return None


def kind_of(obj):
    ident, owner = obj.get("type_id"), obj.get("owner")
    classification = obj.get("class_id")
    if owner == 1:
        if classification == 904:
            return "worker"
        if ident in SCOUT_TYPES:
            return "scout"
        if ident in BUILDING_KINDS:
            return BUILDING_KINDS[ident]
    if owner not in (0, 1, None):
        return None
    if ident in (66, 102):
        return {66: "gold", 102: "stone"}[ident]
    return RESOURCE_KINDS.get(classification)


def player_entities(raw):
    entities, livestock, military, resource_positions = {}, {}, {}, {}
    for obj in raw["entities"]:
        if obj.get("owner") not in (0, 1, None):
            continue
        ident = obj["id"]
        kind = kind_of(obj)
        quantity, index = obj.get("carry_amount"), obj.get("carry_resource")
        stock = RESOURCE_NAMES[index] if type(index) is int and 0 <= index < len(RESOURCE_NAMES) else None
        quantity_known = type(quantity) in (int, float) and quantity >= 0 and stock == STOCK_BY_SOURCE.get(kind)
        if (kind in STATIC_RESOURCE_KINDS and obj["access"] in ("position", "full")
                and (obj["access"] == "position" or not quantity_known)
                and all(isinstance(obj.get(axis), (float, int)) for axis in ("x", "y"))):
            resource_positions[ident] = dict(id=ident, kind=kind, position=(obj["x"], obj["y"]))
        if obj["access"] != "full":
            continue
        active = obj["owner"] == 1 and obj["alive"] and obj["commandable"]
        if kind in ("worker", "scout", "town_center") and not active:
            continue
        position = (obj["x"], obj["y"], obj.get("z") or 0)
        if active and (name := MILITARY_NAMES.get(obj["type_id"])):
            military[ident] = dict(id=ident, master=obj["type_id"], position=position, unit=name)
        if kind is None:
            continue
        building = kind in BUILDING_KINDS.values()
        if building and (obj["status"] not in (0, 2) or (obj["status"] == 2 and not obj["alive"])):
            continue
        if kind in MAP_RESOURCES and not quantity_known:
            # No amount was reported for this object. Keep it out of the actionable resource list.
            continue
        quantity = max(0, quantity or 0)
        stores = dict.fromkeys(RESOURCE_NAMES, 0)
        if stock:
            stores[stock] = quantity
        if kind in MINERAL_QUANTITY_FIELDS:
            stores[MINERAL_QUANTITY_FIELDS[kind]] = quantity
        if kind == "farm":
            stores["food"] = quantity
        target = obj.get("target_object_id")
        entity = dict(id=ident, kind=kind, master=obj["type_id"], position=position,
                      action=obj.get("action") if obj.get("action") is not None else -1,
                      target=target if target is not None else -1, order=-1, **stores)
        if kind == "scout":
            entity["scouting"] = obj.get("scouting") is True
        if kind in ("livestock", "hunt"):
            entity["life_state"] = "alive" if obj["alive"] else "dead"
        if kind == "hunt":
            entity["predator"] = obj["class_id"] == 910
        if building:
            state = "completed" if obj["status"] == 2 else "foundation"
            entity.update(building_state=state, build_points=None, required_points=None,
                          hit_points=obj.get("hitpoints"), max_hit_points=obj.get("max_hitpoints"))
            if kind == "town_center":
                count = obj.get("train_count")
                if type(count) is int and count >= 0:
                    entity["train_count"] = count
        if kind == "livestock" and active:
            livestock[ident] = dict(id=ident, master=obj["type_id"], position=position, food=stores["food"])
        entities[ident] = entity
    return entities, livestock, military, resource_positions


def snapshot_from(raw, camera, *, view_request=0, receipt=None):
    if raw["information_policy"] != "player_view" or raw["player"]["id"] != 1 or raw["match"]["replay"]:
        raise ValueError("AoE2Control requires a live match using Player 1's player_view")
    player = raw["player"]
    attributes = player["attributes"]
    objects = {row["id"]: row for row in raw["object_types"]}
    technologies = {row["id"]: row for row in raw["technologies"]}
    entities, livestock, military, resource_positions = player_entities(raw)
    food, wood, stone, gold = (int(value) for value in attributes[:4])
    population = int(attributes[POPULATION])
    created = int(attributes[VILLAGERS_CREATED])
    x, y, zoom = camera

    def available(ident):
        row = objects.get(ident)
        return row is not None and row["available"] is True

    building_costs = {kind: cost(objects[ident])["wood"] for kind, ident in FEUDAL_BUILDINGS.items() if ident in objects}
    available_buildings = {kind: available(FEUDAL_BUILDINGS[kind]) for kind in (*CASTLE_BUILDINGS, "barracks")}
    economic_techs = {name: dict(state=technologies[ident]["state"], seconds=None, cost=cost(technologies[ident]))
                      for name, (ident, _) in ECONOMIC_TECHS.items() if ident in technologies}
    military_options = {name: dict(available=available(ident), cost=cost(objects[ident]))
                        for ident, name in MILITARY_NAMES.items() if ident in objects}
    villager = objects.get(83)
    train_cost = cost(villager)
    queued_units = {name: pending for ident, name in {83: "villager", **MILITARY_NAMES}.items()
                    if (pending := pending_units(objects.get(ident))) is not None}
    centers = [row for row in entities.values() if row["kind"] == "town_center"]
    if len(centers) == 1 and "villager" in queued_units:
        centers[0]["villager_queue_count"] = queued_units["villager"]
    feudal, castle = technologies.get(FEUDAL), technologies.get(CASTLE)
    return Snapshot(
        game_s=int(raw["game_time_ms"] // 1000), civ=player["civilization_id"], food=food, wood=wood,
        population=population, cap=population + int(player["housing_headroom"]), camera=(x, y, 0), zoom=zoom,
        created=created, entities=entities, receipt=receipt, minerals=dict(gold=gold, stone=stone),
        age=player.get("current_age"), feudal_state=feudal["state"] if feudal else -1,
        castle_state=castle["state"] if castle else -1, view_request=view_request,
        view_scope="full" if view_request else "compact", farm_available=available(50),
        building_wood_costs=building_costs, villager_food_cost=train_cost["food"] if train_cost else None,
        feudal_food_cost=cost(feudal)["food"] if feudal else None,
        castle_food_cost=cost(castle)["food"] if castle else None, castle_gold_cost=cost(castle)["gold"] if castle else None,
        buildable_castle_buildings=available_buildings, economic_techs=economic_techs, owned_livestock=livestock,
        military=military, military_options=military_options, backend="aoe2control", resource_positions=resource_positions,
        queued_units=queued_units,
    )
