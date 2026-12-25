"""Prompt and completion checks for the resource drop-off trial."""

import json

from ..actions.building_space import footprint_obstacles
from ..observation.construction import FOUNDATION_TOOL
from ..observation.food_transition import FOOD_CONTINUITY_GUIDE
from ..observation.game_observation import scout_feedback
from ..observation.production import TRAINING_QUEUE_GUIDE
from ..observation.site_review import SITE_REVIEW_PROTOCOL, site_review_feedback


GOAL = """你是游戏 Agent，操作《帝国时代 II：决定版》蓝方。依照真实截图和图中编号决定。任务：建立持续的木材收入，让伐木村民能就近交木。找一片可持续采的成片树林，选空闲村民和林缘空地建伐木场，然后让村民采木并交到那里。树的 nearby_trees 是附近仍可采的可见树数，用它区分成片树林和基地旁的零散树，再看原图选址。游戏 Agent自行选择资源、村民、落点和时机。
每轮只回复一个 JSON，reason 一句话。可用动作：
{"action":"build","building":"lumber_camp","actors":[数字村民ID],"resource_id":数字资源ID,"point":[地图X,地图Y],"reason":"为什么选这片资源和落点"}
building 也可为 mill（磨坊，对应浆果、家畜或猎物）或 mining_camp（采矿场，对应黄金或石料）。只选一名施工者，木材费用见 costs.building_wood。用原图找完整的2×2空地，用第二张图白色十字读建筑中心X/Y，精确到半格。避开树、矿、墙和建筑。W树、B浆果、F家畜、D猎物、G黄金、S石料、V村民、T城镇中心、L伐木场、M磨坊、C采矿场。
{"action":"gather","actors":[数字村民ID],"target":数字资源ID,"reason":"依据"}（可派多名空闲村民）
{"action":"camera","target":数字资源或建筑ID,"reason":"想看哪里"}（己方城镇中心和斥候可从远处直接回看；也可用 "point":[地图X,地图Y] 选画面白色十字，或用 "direction":"left" 从 camera_steps 选一个画面方向）
{"action":"scout","target":己方斥候ID,"point":[地图X,地图Y],"reason":"想探哪一段"}（E 是斥候。在白色网格选一个方向的可达点，斥候独立探路）
派工和建造按村民实际位置选目标；直线超过34格时，确认值得转场可附 allow_long_travel:true 并写明用途。
{"action":"train","target":数字城镇中心ID,"reason":"依据"}（费用见 costs.villager_food）
{"action":"observe","reason":"等待什么或重看什么"}
build 会让你指定的村民转去建造，即使他现在正在采集，施工中的村民除外。放置已发送后先观察地基和施工。超过十几游戏秒仍无扣费、地基或施工，则重新看图选点。完工后村民可能自行采集，也可以派工。gather 想改派已有工作的村民须附 "reassign":true。新交付点由实际交付确认。"""


EXTENSIONS = """主要木材目标已经验证。继续同一局，根据资源位置、交付路程和木材预算自主考虑磨坊、采矿场。镜头只看到树林时可以移回基地；木材仍在入库时可以继续经营来筹集。你自行决定先建哪座。值得建的就选人、选落点并核对交付。指令未落地可以另选点，施工或尚待交付请继续观察。两项都已有明确结论才用 {"action":"finish","mill":"已验证或为何最终不建","mining_camp":"已验证或为何最终不建","reason":"整体判断"}。"""


def pending_dropoffs(evidence, game_s):
    return [kind for kind, proof in evidence["buildings"].items()
            if proof["foundation"] and not proof["deposit"]
            and game_s - (proof["completed_s"] or proof["command_s"]) < 95]


def build_prompt(snapshot, commands, evidence, targets, prior_error, *, production, food_continuity, foundations,
                 look_options=None, last_camera=None,
                 site_review=None, action_feedback=()):
    active = []
    for order in reversed(commands):
        if order["action"] != "build":
            continue
        kind = order["building"]
        latest = evidence["buildings"].get(kind, {})
        if latest and latest["sequence"] == order["sequence"]:
            result = dict(building=kind, **latest)
            result["game_seconds_since_order"] = snapshot.game_s - order["game_s"]
            if kind == "lumber_camp" and not latest["resource_group_fit"]:
                result["site_feedback"] = "该点只覆盖零散资源，继续寻找可持续采的一片树林"
            if result["game_seconds_since_order"] >= 14 and latest["foundation"] is None:
                result["placement_feedback"] = "未观察到地基，换一块完整空地，避免复用此点"
                result["visible_objects_in_old_footprint"] = footprint_obstacles(snapshot, latest["site"], kind)
            active.append(result)
    context = dict(game_s=snapshot.game_s, wood=snapshot.wood, food=snapshot.food, **snapshot.minerals,
                   costs=snapshot.cost_context(),
                   population=snapshot.population, cap=snapshot.cap, camera=snapshot.camera[:2],
                   buildings=active, last_orders=commands[-3:], last_error=prior_error,
                   camera_steps=look_options or {}, last_camera=last_camera,
                   latest_scout=scout_feedback(snapshot, commands), town_center_production=production,
                   food_continuity=food_continuity, foundations=foundations)
    if action_feedback:
        context["recent_action_feedback"] = action_feedback
    return (GOAL + "\n" + FOUNDATION_TOOL + "\n" + TRAINING_QUEUE_GUIDE + FOOD_CONTINUITY_GUIDE
            + SITE_REVIEW_PROTOCOL + ("\n" + EXTENSIONS if evidence["verified"] else "") +
            "\n当前状态：" + json.dumps(context, ensure_ascii=False) +
            "\n画面标记：" + json.dumps(targets, ensure_ascii=False) + site_review_feedback(site_review, snapshot=snapshot))
