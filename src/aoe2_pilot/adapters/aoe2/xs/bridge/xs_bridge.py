"""Encode XS commands, decode game snapshots and collect telemetry for offline play."""

from dataclasses import dataclass, field
import json
from pathlib import Path
import secrets
import struct
from threading import Event, Lock, Thread
import time

from .transport import publish


SCENE = "GVA_XS_Arena"
EARLY_ECONOMY_SCENE = "PromiDE"
SCRIPT = "gva_xs_opening.xs"
INBOX = "gva_xs_opening_command.xsdat"
VIEW_INBOX = "gva_xs_opening_view.xsdat"
EARLY_ECONOMY_INBOX = "gva_xs_early_economy_command.xsdat"
EARLY_ECONOMY_VIEW_INBOX = "gva_xs_early_economy_view.xsdat"
OUTBOX = f"{SCENE}.xsdat"
MAGIC, END = 196837121, 196837122
PACKET = struct.Struct("<13i")
VIEW_PACKET = struct.Struct("<5i")
ROW = struct.Struct("<15i")
RESOURCE_VIEW = -2
RESOURCE_STOCK_CODES = {"food": 1, "wood": 2, "gold": 3, "stone": 4}
MAX_WATCHED_RESOURCES = 4096
BUILDINGS = {"lumber_camp": 562, "mill": 68, "mining_camp": 584}
CASTLE_BUILDINGS = {"market": 84, "blacksmith": 103, "archery_range": 87, "stable": 101}
FEUDAL_BUILDINGS = {**BUILDINGS, "house": 70, "barracks": 12, "farm": 50, **CASTLE_BUILDINGS}
WOOD_COSTS = {**dict.fromkeys(BUILDINGS, 100), "house": 25, "barracks": 175, "farm": 60,
              "market": 175, "blacksmith": 150, "archery_range": 175, "stable": 175}
STANDARD_VILLAGER_FOOD = 50
STANDARD_FEUDAL_FOOD = 500
STANDARD_FEUDAL_SECONDS = 130
RESOURCES = {"lumber_camp": {"wood"}, "mill": {"berries", "livestock", "hunt"}, "mining_camp": {"gold", "stone"}}
MAP_RESOURCES = frozenset().union(*RESOURCES.values())
SOURCES = {"food": RESOURCES["mill"] | {"farm"}, "wood": {"wood"}, "gold": {"gold"}, "stone": {"stone"}}
STOCK_BY_SOURCE = {kind: resource for resource, kinds in SOURCES.items() for kind in kinds}
# The XS entity row stores mineral deposits in its two quantity slots.
MINERAL_QUANTITY_FIELDS = {"gold": "wood", "stone": "food"}
LABELS = {"wood": "W", "berries": "B", "livestock": "F", "hunt": "D", "worker": "V", "town_center": "T",
          "gold": "G", "stone": "S", "lumber_camp": "L", "mill": "M", "mining_camp": "C",
          "house": "H", "barracks": "A", "farm": "P", "scout": "E",
          "market": "K", "blacksmith": "J", "archery_range": "Q", "stable": "U"}
VIEW_SCOPES = {0: "legacy", 1: "compact", 2: "full", 3: "focused"}
VIEW_RESPONSE_TIMEOUT = 8
SCOUT_MOVE = 9
ECONOMIC_RESEARCH = 11
HERD_MOVE = 12
MILITARY_TRAIN = 13
ARMY_MOVE = 14
CONTINUE_BUILD = 15
CONTINUE_BUILD_REASSIGN = 16
QUEUE_GATHER = 17
SET_RALLY = 18
WORKER_MOVE = 19
WORKER_MOVE_REASSIGN = 20
WORKER_STOP = 21
QUEUE_WORKER_MOVE = 22
QUEUE_BUILD = 23
FOUNDATION_ORDER_ATTEMPTED = 16
QUEUE_GATHER_ATTEMPTED = 20
RALLY_SET = 21
WORKER_MOVE_ATTEMPTED = 24
WORKER_STOP_ATTEMPTED = 25
QUEUE_WORKER_MOVE_ATTEMPTED = 26
QUEUE_BUILD_ATTEMPTED = 27
MILITARY_UNITS = {"militia": (74, "barracks"), "spearman": (93, "barracks"),
                  "archer": (4, "archery_range"), "knight": (38, "stable")}
MILITARY_NAMES = {ident: name for name, (ident, _) in MILITARY_UNITS.items()}
MILITARY_BUILDINGS = {building for _, building in MILITARY_UNITS.values()}
PRODUCTION_BUILDINGS = MILITARY_BUILDINGS | {"town_center"}
ECONOMIC_TECHS = {
    "loom": (22, "town_center"),
    "wheelbarrow": (213, "town_center"),
    "hand_cart": (249, "town_center"),
    "horse_collar": (14, "mill"),
    "heavy_plow": (13, "mill"),
    "crop_rotation": (12, "mill"),
    "double_bit_axe": (202, "lumber_camp"),
    "bow_saw": (203, "lumber_camp"),
    "two_man_saw": (221, "lumber_camp"),
    "gold_mining": (55, "mining_camp"),
    "gold_shaft_mining": (182, "mining_camp"),
    "stone_mining": (278, "mining_camp"),
    "stone_shaft_mining": (279, "mining_camp"),
}
ECONOMIC_TECH_NAMES = {ident: name for name, (ident, _) in ECONOMIC_TECHS.items()}
TECH_STATES = {-2: "invalid", -1: "disabled", 0: "not_ready", 1: "ready",
               2: "researching", 3: "done", 4: "queued"}
AUTO_SCOUT_ACTION, AUTO_SCOUT_ORDER = 701, 801
BUILD_ACTION, BUILD_ORDER = 602, 702
STOP_ACTION, STOP_ORDER = 606, 706
KINDS = {2: "worker", 3: "wood", 4: "berries", 5: "livestock", 6: "town_center",
         9: "lumber_camp", 10: "mill", 11: "mining_camp", 12: "gold", 13: "stone",
         17: "house", 18: "barracks", 19: "farm", 20: "scout", 22: "hunt", 27: "market", 28: "blacksmith",
         29: "archery_range", 30: "stable"}
PREDATOR_CLASS = 910
ACCEPTED_CODES = {1, 2, 4, 7, 9, 13, FOUNDATION_ORDER_ATTEMPTED, QUEUE_GATHER_ATTEMPTED, RALLY_SET,
                  WORKER_MOVE_ATTEMPTED, WORKER_STOP_ATTEMPTED, QUEUE_WORKER_MOVE_ATTEMPTED, QUEUE_BUILD_ATTEMPTED}
MAX_GATHER_ACTORS = 6
MAX_MOVE_ACTORS = 4
COMMAND_VERBS = {
    "gather": 1, "train": 2, "build": 3, "camera": 4, "research_feudal": 8, "scout": SCOUT_MOVE,
    "research_castle": 10, "research": ECONOMIC_RESEARCH, "bring_livestock": HERD_MOVE,
    "train_military": MILITARY_TRAIN, "rally_army": ARMY_MOVE, "continue_build": CONTINUE_BUILD,
    "set_rally": SET_RALLY, "worker_move": WORKER_MOVE, "stop": WORKER_STOP,
}
REASSIGN_VERBS = {"gather": 5, "build": 6, "continue_build": CONTINUE_BUILD_REASSIGN,
                  "worker_move": WORKER_MOVE_REASSIGN}
QUEUE_VERBS = {"gather": QUEUE_GATHER, "worker_move": QUEUE_WORKER_MOVE, "build": QUEUE_BUILD}


def command_verb(action, *, reassign=False, queue=False):
    if queue:
        if action not in QUEUE_VERBS or reassign:
            raise ValueError("Queued worker actions cannot reassign immediately")
        return QUEUE_VERBS[action]
    return REASSIGN_VERBS[action] if reassign and action in REASSIGN_VERBS else COMMAND_VERBS[action]


def encode(token, sequence=0, verb=0, target=-1, actors=(), point=None, *, tech_id=None, unit_id=None,
           foundation_id=None, rally_target=None):
    ids = tuple(actors)
    if len(ids) > MAX_GATHER_ACTORS:
        raise ValueError("Up to six actor IDs are accepted in one command")
    payload = list(ids) + [-1] * (MAX_GATHER_ACTORS - len(ids))
    if verb == ECONOMIC_RESEARCH:
        if tech_id not in ECONOMIC_TECH_NAMES or ids or point is not None:
            raise ValueError("Economic research needs a supported technology and a building target")
        payload[0] = tech_id
    elif tech_id is not None:
        raise ValueError("Technology IDs are reserved for economic research")
    if verb == MILITARY_TRAIN:
        if unit_id not in MILITARY_NAMES or ids or point is not None:
            raise ValueError("Military training needs a supported unit type and a building target")
        payload[0] = unit_id
    elif unit_id is not None:
        raise ValueError("Unit type IDs are reserved for military training")
    if verb == QUEUE_GATHER and len(ids) > 1:
        if type(foundation_id) is not int or foundation_id != -1 or target < 0:
            raise ValueError("Group queued gather requires existing resource jobs and a valid destination")
    elif verb in QUEUE_VERBS.values():
        if (len(ids) != 1 or type(foundation_id) is not int or foundation_id < -1 or foundation_id == 0
                or verb == QUEUE_GATHER and target < 0 or verb == QUEUE_BUILD and (target < 0 or point is None)):
            raise ValueError("Queued actions require one worker, a valid destination and a checked queue predecessor")
        payload[3 if verb == QUEUE_BUILD else 1] = foundation_id
    elif foundation_id is not None:
        raise ValueError("The active foundation ID is reserved for queued worker actions")
    if rally_target is not None and verb != SET_RALLY:
        raise ValueError("Rally targets are reserved for production rally commands")
    if verb == SET_RALLY:
        if (ids or type(target) is not int or target < 0 or (rally_target is None) == (point is None)
                or rally_target is not None and (type(rally_target) is not int or rally_target < 0)):
            raise ValueError("A rally requires a production building and exactly one resource ID or point")
        if rally_target is not None:
            payload[0] = rally_target
        else:
            payload[1:3] = [round(value * 1000) for value in point]
    elif verb == WORKER_STOP:
        if not 1 <= len(ids) <= MAX_MOVE_ACTORS or target != -1 or point is not None:
            raise ValueError("Stop requires only one to four worker IDs")
    elif verb in (HERD_MOVE, ARMY_MOVE, WORKER_MOVE, WORKER_MOVE_REASSIGN, QUEUE_WORKER_MOVE):
        if not 1 <= len(ids) <= MAX_MOVE_ACTORS or point is None:
            raise ValueError("Group move requires one to four actor IDs and a point")
        if target != -1 and (verb != HERD_MOVE or target < 0):
            raise ValueError("Only livestock moves can name a food drop-off target")
        payload[4:6] = [round(value * 1000) for value in point]
    elif verb in (CONTINUE_BUILD, CONTINUE_BUILD_REASSIGN):
        if not ids or target < 0 or point is not None:
            raise ValueError("Continuing construction requires an existing building ID and one to six worker IDs")
    elif point is not None:
        if verb not in (3, 4, 6, SCOUT_MOVE, QUEUE_BUILD) or len(ids) > 1:
            raise ValueError("Map points are reserved for build, camera and scout commands")
        payload[1:3] = [round(value * 1000) for value in point]
    return PACKET.pack(MAGIC, token, sequence, verb, target, len(ids), *payload, END)


def encode_command(token, sequence, verb, decision):
    """Use the resolved decision to produce or verify an exact mailbox payload."""
    action = decision["action"]
    if verb != command_verb(action, reassign=decision.get("reassign", False), queue=decision.get("queue", False)):
        raise ValueError("The XS verb does not match the resolved action")
    tech_id = ECONOMIC_TECHS[decision["technology"]][0] if action == "research" else None
    unit_id = MILITARY_UNITS[decision["unit"]][0] if action == "train_military" else None
    return encode(token, sequence, verb, decision["target"], decision["actors"], decision.get("point"),
                  tech_id=tech_id, unit_id=unit_id, foundation_id=decision.get("queue_foundation_id"),
                  rally_target=decision.get("rally_target"))


def encode_view_request(token, request, target=None, *, tracked_resources=()):
    if not tracked_resources:
        return VIEW_PACKET.pack(MAGIC, token, request, -1 if target is None else target, END)
    if target is not None or len(tracked_resources) > MAX_WATCHED_RESOURCES:
        raise ValueError("Tracked resources require a full view and a valid resource count")
    values = [len(tracked_resources)]
    for ident, resource in tracked_resources:
        if type(ident) is not int or not 0 <= ident <= 2_147_483_647 or resource not in RESOURCE_STOCK_CODES:
            raise ValueError("Invalid resource to track")
        values.extend((ident, RESOURCE_STOCK_CODES[resource]))
    values.append(END)
    return VIEW_PACKET.pack(MAGIC, token, request, RESOURCE_VIEW, END) + struct.pack(f"<{len(values)}i", *values)


def receipt_matches(receipt, sequence, verb, target):
    return bool(receipt and (receipt.get("sequence"), receipt.get("verb"), receipt.get("target"))
                == (sequence, verb, target))


def command_path(profile, scene=SCENE):
    return Path(profile) / (EARLY_ECONOMY_INBOX if scene == EARLY_ECONOMY_SCENE else INBOX)


def prepare(profile, *, scene=SCENE):
    if scene == EARLY_ECONOMY_SCENE:
        try:
            with (profile / f"{scene}.xsdat").open("rb") as outbox:
                header = outbox.read(8)
        except FileNotFoundError:
            pass
        else:
            if len(header) != 8 or int.from_bytes(header[:4], "little") != MAGIC or not 0 < int.from_bytes(
                    header[4:], "little", signed=True):
                raise ValueError("PromiDE.xsdat already contains data outside AoE2 Pilot")
    token = secrets.randbelow(2_000_000_000) + 1
    publish(command_path(profile, scene), encode(token))
    return token


def prepared_token(profile, *, scene=SCENE):
    path = command_path(profile, scene)
    try:
        data = path.read_bytes()
        _, token, *_ = PACKET.unpack(data)
    except (FileNotFoundError, struct.error) as error:
        raise ValueError(f"Prepare a fresh token before starting the match ({path.name})") from error
    if token <= 0 or data != encode(token):
        raise ValueError(f"Prepare a fresh token before starting the match ({path.name})")
    return token


@dataclass(frozen=True)
class Snapshot:
    game_s: int
    civ: int
    wood: int
    food: int
    population: int
    cap: int
    camera: tuple
    zoom: float
    created: int
    entities: dict
    receipt: dict | None
    minerals: dict = field(default_factory=dict)
    age: int | None = None
    feudal_state: int | None = None
    view_request: int = 0
    view_scope: str = "legacy"
    scout_berries: dict = field(default_factory=dict)
    farm_available: bool | None = None
    building_wood_costs: dict = field(default_factory=dict)
    villager_food_cost: float | None = None
    feudal_food_cost: int | None = None
    feudal_research_seconds: int | None = None
    castle_state: int | None = None
    castle_food_cost: int | None = None
    castle_gold_cost: int | None = None
    castle_research_seconds: int | None = None
    buildable_castle_buildings: dict = field(default_factory=dict)
    economic_techs: dict = field(default_factory=dict)
    owned_livestock: dict = field(default_factory=dict)
    military: dict = field(default_factory=dict)
    military_options: dict = field(default_factory=dict)
    rally_points: dict = field(default_factory=dict)
    backend: str = "xs"
    resource_positions: dict = field(default_factory=dict)
    queued_units: dict = field(default_factory=dict)
    depleted_livestock_ids: list[int] | None = None
    depleted_resource_ids: list[int] | None = None

    def records(self, kind):
        return {unit: value for unit, value in self.entities.items() if value["kind"] == kind}

    def building_cost(self, kind):
        return self.building_wood_costs.get(kind, WOOD_COSTS[kind])

    @property
    def training_food(self):
        return self.villager_food_cost if self.villager_food_cost is not None else STANDARD_VILLAGER_FOOD

    @property
    def upgrade_food(self):
        return self.feudal_food_cost if self.feudal_food_cost is not None else STANDARD_FEUDAL_FOOD

    def cost_context(self):
        costs = dict(building_wood={kind: self.building_cost(kind) for kind in FEUDAL_BUILDINGS},
                    villager_food=self.training_food, feudal_food=self.upgrade_food,
                    feudal_research_seconds=self.feudal_research_seconds,
                    live_buildings=sorted(self.building_wood_costs),
                    live_villager=self.villager_food_cost is not None,
                    live_feudal=self.feudal_food_cost is not None)
        if self.castle_state is not None:
            costs.update(castle_food=self.castle_food_cost, castle_gold=self.castle_gold_cost,
                         castle_research_seconds=self.castle_research_seconds)
        return costs


def decode(data, token):
    if len(data) < 2 * ROW.size or len(data) % ROW.size:
        return None
    records = list(ROW.iter_unpack(data))
    head, tail = records[0], records[-1]
    if head[3] != 1 or tail[3] != 8 or tail[4] != len(records) - 1:
        return None
    view_request, scope = tail[5:7]
    if scope not in VIEW_SCOPES or view_request < 0 or (view_request > 0) != (scope in (2, 3)):
        return None
    game_s = head[2]
    if any(row[:3] != (MAGIC, token, game_s) or row[-1] != END for row in records):
        return None
    entities, receipt, minerals = {}, None, {}
    scout_berries = {}
    age, feudal_state = None, None
    farm_available = None
    building_wood_costs = {}
    villager_food_cost, feudal_food_cost, feudal_research_seconds = None, None, None
    castle_state = castle_food = castle_gold = castle_seconds = None
    buildable = {}
    economic_techs = {}
    owned_livestock, military, military_options, rally_points = {}, {}, {}, {}
    depletion_rows = {}
    for row in records[1:-1]:
        _, _, _, kind, unit, master, action, target, wood, food, x, y, z, extra, _ = row
        if kind == 7:
            receipt = dict(sequence=unit, verb=master, code=action, target=target, game_s=wood, food_before=food)
            if master in (3, 6, QUEUE_BUILD, ECONOMIC_RESEARCH, MILITARY_TRAIN):
                receipt["wood_before"] = x // 1000
            if master in (10, ECONOMIC_RESEARCH, MILITARY_TRAIN):
                receipt["gold_before"] = y // 1000
            if master in (ECONOMIC_RESEARCH, MILITARY_TRAIN):
                receipt["stone_before"] = z // 1000
        elif kind == 14:
            minerals = {"gold": wood, "stone": food}
        elif kind == 15 and unit in entities:
            entities[unit].update(gold=wood, stone=food, secondary_target=target)
        elif kind == 16:
            age, feudal_state = unit, action
        elif kind == 21:
            scout_berries[unit] = dict(id=unit, kind="berries", food=food,
                                      position=(x / 1000, y / 1000, z / 1000))
        elif kind == 23:
            if master in (0, 1) and action in (0, 1):
                farm_available = master == 1 and action == 0
        elif kind == 24:
            if KINDS.get(unit) not in FEUDAL_BUILDINGS or FEUDAL_BUILDINGS[KINDS[unit]] != master:
                return None
            if wood >= 0:
                building_wood_costs[KINDS[unit]] = wood / 1000
            if KINDS[unit] in CASTLE_BUILDINGS or KINDS[unit] == "barracks":
                buildable[KINDS[unit]] = action == 1 and target == 0
        elif kind == 25:
            villager_food_cost = food / 1000 if food >= 0 else None
            feudal_food_cost = wood if wood >= 0 else None
            feudal_research_seconds = action if action > 0 else None
        elif kind == 26:
            castle_state = master
            castle_food, castle_gold = (value if value >= 0 else None for value in (wood, food))
            castle_seconds = action if action > 0 else None
        elif kind == 31:
            name = ECONOMIC_TECH_NAMES.get(unit)
            if name is None or name in economic_techs:
                return None
            cost = (dict(food=max(0, food), wood=max(0, wood), gold=max(0, y // 1000), stone=max(0, z // 1000))
                    if action >= 0 else None)
            economic_techs[name] = dict(state=master, seconds=action if action >= 0 else None, cost=cost)
        elif kind in (32, 33):
            if kind == 33 and master not in MILITARY_NAMES:
                return None
            table = owned_livestock if kind == 32 else military
            table[unit] = dict(id=unit, master=master, position=(x / 1000, y / 1000, z / 1000))
            if kind == 32:
                table[unit]["food"] = food
            else:
                table[unit]["unit"] = MILITARY_NAMES[master]
        elif kind == 34:
            name = MILITARY_NAMES.get(unit)
            if name is None or name in military_options:
                return None
            military_options[name] = dict(available=action == 1 and target == 0,
                                          cost=dict(food=food / 1000, wood=wood / 1000,
                                                    gold=y / 1000, stone=z / 1000))
        elif kind == 35:
            if unit in rally_points or action not in (0, 1):
                return None
            rally_points[unit] = (x / 1000, y / 1000, z / 1000) if action else None
        elif kind in (36, 37):
            ids = depletion_rows.get(kind)
            if unit == -1 and ids is None:
                depletion_rows[kind] = []
            elif ids is None or unit < 0 or unit in ids:
                return None
            else:
                ids.append(unit)
        elif kind in KINDS:
            label = KINDS[kind]
            row_entity = dict(id=unit, kind=label, master=master, action=action, target=target,
                              wood=wood, food=food, position=(x / 1000, y / 1000, z / 1000), order=extra)
            if label in FEUDAL_BUILDINGS:
                row_entity.update(build_points=action / 1000, required_points=target / 1000,
                                  hit_points=wood / 1000, max_hit_points=food / 1000)
            if label in ("hunt", "livestock"):
                row_entity["life_state"] = {1: "alive", 2: "dead"}.get(action, "unknown")
            if label == "hunt":
                row_entity["predator"] = extra == PREDATOR_CLASS
            entities[unit] = row_entity
        else:
            return None
    # The XS population-cap attribute reports remaining room.
    return Snapshot(game_s, head[4], head[8], head[9], head[6], head[6] + head[7],
                    tuple(component / 1000 for component in head[10:13]), head[5] / 1000,
                    head[13], entities, receipt, minerals, age, feudal_state, view_request, VIEW_SCOPES[scope],
                    scout_berries, farm_available, building_wood_costs, villager_food_cost, feudal_food_cost,
                    feudal_research_seconds, castle_state, castle_food, castle_gold, castle_seconds, buildable,
                    economic_techs, owned_livestock, military, military_options, rally_points,
                    depleted_livestock_ids=depletion_rows.get(36), depleted_resource_ids=depletion_rows.get(37))


def idle(unit):
    return available_worker(unit, reassign=False)


def constructing(unit):
    return unit.get("action") == BUILD_ACTION or unit.get("order") == BUILD_ORDER


def available_worker(unit, reassign):
    return (unit["kind"] == "worker" and not constructing(unit)
            and (reassign or (unit["target"] == -1 and unit["action"] == -1)))


def worker_dispatch_state(unit):
    if not unit or unit["kind"] != "worker":
        return "unavailable"
    if constructing(unit):
        return "building"
    return "idle" if idle(unit) else "requires_reassign"


def auto_scouting(unit):
    return unit.get("scouting") is True or unit["action"] == AUTO_SCOUT_ACTION or unit["order"] == AUTO_SCOUT_ORDER


class Collector:
    """Journal complete game snapshots, including during slow model inference."""

    def __init__(self, profile, token, journal, history=(), *, scene=SCENE):
        self.path = Path(profile) / f"{scene}.xsdat"
        self.command_path = command_path(profile, scene)
        self.view_path = self.path.with_name(EARLY_ECONOMY_VIEW_INBOX if scene == EARLY_ECONOMY_SCENE else VIEW_INBOX)
        self.token = token
        self.journal = Path(journal)
        self._lock = Lock()
        self._stop = Event()
        self._samples = list(history)
        self._view_request = max((sample.view_request for sample in self._samples), default=0)
        try:
            magic, session, request, _, end = VIEW_PACKET.unpack_from(self.view_path.read_bytes())
        except (FileNotFoundError, PermissionError, struct.error):
            pass
        else:
            if (magic, session, end) == (MAGIC, token, END):
                self._view_request = max(self._view_request, request)
        self._error = None
        self._thread = Thread(target=self._collect, name="xs-telemetry")

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self._thread.join()

    def samples(self):
        with self._lock:
            if self._error is not None:
                raise RuntimeError("Could not record game snapshots") from self._error
            return list(self._samples)

    def wait(self, predicate, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            samples = self.samples()
            if samples and predicate(samples[-1]):
                return samples[-1]
            time.sleep(0.08)
        raise TimeoutError("No matching live response from the XS listener")

    def request_view(self, *, timeout, target=None, tracked_resources=()):
        samples = self.samples()
        if samples and samples[-1].view_scope == "legacy":
            raise RuntimeError("Reinstall the updated XS listener and start a new match to request observations")
        self._view_request += 1
        request = self._view_request
        scope = "full" if target is None else "focused"
        start = len(samples)
        started = time.monotonic()
        deadline = started + timeout
        retry_at = started + timeout / 2
        publish(self.view_path, encode_view_request(self.token, request, target, tracked_resources=tracked_resources))
        while time.monotonic() < deadline:
            observations = self.samples()
            for sample in observations[start:]:
                if request <= sample.view_request <= self._view_request and sample.view_scope == scope:
                    return sample
            start = len(observations)
            if self._view_request == request and time.monotonic() >= retry_at:
                self._view_request += 1
                publish(self.view_path, encode_view_request(self.token, self._view_request, target,
                                                           tracked_resources=tracked_resources))
            self._stop.wait(0.08)
        raise TimeoutError(f"No {scope} observation from the XS listener")

    def _collect(self):
        last_game_s = self._samples[-1].game_s if self._samples else -1
        last_view_request = max((sample.view_request for sample in self._samples), default=0)
        try:
            with self.journal.open("a" if self._samples else "x", encoding="utf-8") as log:
                while not self._stop.is_set():
                    try:
                        snapshot = decode(self.path.read_bytes(), self.token)
                    except (FileNotFoundError, PermissionError):
                        snapshot = None
                    if snapshot is not None and (snapshot.game_s > last_game_s
                                                 or (snapshot.game_s == last_game_s
                                                     and snapshot.view_request > last_view_request)):
                        last_game_s = snapshot.game_s
                        last_view_request = max(last_view_request, snapshot.view_request)
                        log.write(json.dumps(snapshot.__dict__, ensure_ascii=False) + "\n")
                        log.flush()
                        with self._lock:
                            self._samples.append(snapshot)
                    self._stop.wait(0.10)
        except OSError as error:
            with self._lock:
                self._error = error
