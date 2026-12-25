"""Select packaged economy references for an XS opening decision."""

from ...knowledge import read_card
from ..bridge.xs_bridge import RESOURCES, SOURCES, STOCK_BY_SOURCE


BASE_ECONOMY_CARD = "economy-allocation"
FOOD_TRANSITION_EXPERIENCE = "food-transition-experience"
ECONOMY_CARDS = (BASE_ECONOMY_CARD, "food-income", FOOD_TRANSITION_EXPERIENCE, "wood-income", "gold-income",
                 "stone-income", "resource-dropoff", "building-layout", "find-food-xs", "villager-production",
                 "feudal-prerequisites", "castle-prerequisites", "economic-research", "fast-castle-experience")

CARD_TOPICS = (
    "普通开局的出村、近期支出和资源分工原则",
    "接续食物来源、判断何时转采或发展农田",
    "开局复盘实例，接续出村、补房、排够后攒粮、接续食物及处理前置受阻或引猪",
    "散木采尽或伐木工转场后，比较当前工作区和成片树林",
    "根据实际黄金用途、交付距离和收入决定采金",
    "判断采石用途、所需人手和是否值得新建营地",
    "先选持续采集的区域，再比较现有交付点和新建的收益",
    "按建筑用途选址，留出采食、农田和通行空间",
    "通过现有视野、侦察和镜头查找新的食物来源",
    "查待出生人数、何时补房或停加单、队首挡住研发怎么处理",
    "核对已完工的封建前置和还缺的类别，比较建筑用途",
    "升城堡的资源、封建建筑前置和城镇中心研发条件",
    "村民、农田、伐木、采金和采石科技的用途及研发队列取舍",
    "快速城堡时代银牌复盘，出村与补房并行、提前接续食物、封建前安排采金",
)

KNOWLEDGE_DIRECTORY = (
    '\n策略知识目录。遇到需要比较的新问题，可在决定游戏动作前只读查卡：'
    '{"action":"consult_knowledge","question":"当前要解决的问题","cards":["resource-dropoff"]}。'
    '一次可选一到两张目录里的卡。每轮只补查一次，拿到参考后再选择一个游戏动作或观察。'
    '同一计划的卡会保留，可直接继续执行。结束计划时在游戏动作中附 "knowledge_plan":null，'
    '新问题可发起新查阅。根据本轮事实选择是否采用卡片建议。\n'
    + '\n'.join(f"{card}：{topic}" for card, topic in zip(ECONOMY_CARDS, CARD_TOPICS, strict=True))
)


def load_economy_knowledge():
    return {name: read_card(f"{name}.md") for name in ECONOMY_CARDS}


def cards_for_context(automatic_cards, plan):
    requested = plan["cards"] if plan else ()
    return tuple(card for card in ECONOMY_CARDS if card in automatic_cards or card in requested)


def knowledge_context(knowledge, automatic_cards, plan, note="", *, pinned=()):
    cards = tuple(card for card in cards_for_context(automatic_cards, plan) if card not in pinned)
    if plan:
        note += f"\n当前查阅计划：{plan['question']}。已附参考：{'、'.join(plan['cards'])}。"
    if cards:
        note += "\n本轮参考知识（请结合实际局势选择）：\n" + "\n\n".join(knowledge[card] for card in cards)
    return note


def consult_knowledge(answer, previous):
    question, cards = answer.get("question"), answer.get("cards")
    if not isinstance(question, str) or not 1 <= len(question.strip()) <= 200:
        return previous, "invalid_question", "查阅未完成：请给出当前要解决的简短问题。"
    if not isinstance(cards, list) or not 1 <= len(cards) <= 2:
        return previous, "invalid_cards", "查阅未完成：请从目录选一至两张卡。"
    if any(not isinstance(card, str) or card not in ECONOMY_CARDS for card in cards):
        return previous, "no_match", "查阅未找到所选资料。可在当前证据下决定或观察，下一轮可重新查阅。"
    plan = dict(question=question.strip(), cards=list(dict.fromkeys(cards)))
    if plan == previous:
        return plan, "reused", "同一问题的卡片已在当前上下文中。"
    return plan, "loaded", "查阅完成。先比较可行办法，再决定本轮行动。"


def knowledge_choice(answer, decision=None):
    """Keep parsed action semantics and the model's explicit requests."""
    choice = {key: decision[key] for key in ("action", "action_id", "resource", "building") if decision and key in decision}
    return dict(choice, knowledge_card=answer.get("knowledge_card"))


def select_economy_cards(last_choice=None, *, search_by_action=None, dropoff_resources=(), research_not_ready=False,
                         castle_not_ready=False):
    if isinstance(last_choice, list):
        selected = {card for choice in last_choice
                    for card in select_economy_cards(choice, search_by_action=search_by_action,
                                                     dropoff_resources=dropoff_resources,
                                                     research_not_ready=research_not_ready,
                                                     castle_not_ready=castle_not_ready)}
        if selected:
            return tuple(card for card in ECONOMY_CARDS if card in selected)
    choice = last_choice or {}
    selected = {BASE_ECONOMY_CARD}
    requested = choice.get("knowledge_card")
    if requested in ECONOMY_CARDS:
        selected.add(requested)
    if research_not_ready:
        selected.add("feudal-prerequisites")
    if castle_not_ready:
        selected.add("castle-prerequisites")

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
        if building == "lumber_camp":
            selected.add("wood-income")
        if building == "mining_camp" and choice.get("resource") in ("gold", "stone"):
            selected.add(f"{choice['resource']}-income")
    for stock in dropoff_resources:
        selected.update((f"{stock}-income", "resource-dropoff"))

    search = ((search_by_action or {}).get(choice.get("action_id")) if action in ("camera", "scout") else None)
    for kind in (search, choice.get("resource") if action == "gather" else None):
        if isinstance(kind, str):
            stock = STOCK_BY_SOURCE.get(kind, kind)
            if stock in SOURCES:
                selected.add(f"{stock}-income")
    if isinstance(search, str) and search in SOURCES["food"] | {"food"}:
        selected.add("find-food-xs")
    return tuple(card for card in ECONOMY_CARDS if card in selected)
