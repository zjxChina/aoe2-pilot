"""Describe the same placement evidence for each building type."""

from ..bridge.xs_bridge import RESOURCES


CHECKS = {
    "possible_footprint_overlap": "估计占地可能与已观察物体重叠",
    "limited_passage_space": "这处占地可能挤窄建筑间的通路",
    "tight_food_area_edge": "占地紧邻交粮点或田区",
    "near_active_food_work": "占地可能影响当前采食活动",
    "uses_farm_space": "占用了潜在田区",
    "farm_far_from_dropoff": "田块与最近完工交粮点之间有空隙",
    "mill_tight_to_town_center": "磨坊几乎贴着城镇中心",
    "small_tree_group": "当前资源区确认到的可采树较少",
    "small_wood_group_with_dropoff": "当前确认的这一小组树已有可用交付点",
    "sparse_wood_near_town_center": "当前只确认到少量散树，已有城镇中心就近收木",
    "small_wood_group_at_food_edge": "给少量树建场会挤到采食区边缘",
    "far_from_resource_group": "拟建点离该资源区较远",
    "does_not_shorten_dropoff": "对这片资源没有交付距离收益",
    "same_area_dropoff": "这片资源已有同类交付建筑、地基或在途建造，请比较新增用途",
    "adjacent_dropoff_serves_same_area": "紧邻已经覆盖这片资源的同类交付建筑",
    "far_from_current_economy": "离城镇中心较远且附近工作村民少",
    "no_confirmed_wood_at_site": "拟建点附近尚未确认可采树",
    "unbound_mill_layout": "预建磨坊需要看已有交粮点及周围的占地",
}


def resource_area_text(group):
    remaining = group.get("remaining")
    amount = "余量未确认" if remaining is None else f"剩余 {remaining:g}"
    workers = group.get("workers_on_sources")
    work = f"，有 {workers} 名村民已到目标资源附近" if workers is not None else ""
    scope = " 区域完整性尚未确认。" if group.get("region") else ""
    names = {"livestock": "家畜", "hunt": "猎物", "berries": "浆果", "farm": "农田"}
    sources = "、".join(f"{names[kind]} {count}" for kind, count in group.get("source_kinds", {}).items()
                       if kind in names)
    types = f"实际绑定 {sources}。" if sources else ""
    return f"拟服务区本次确认 {group['count']} 个资源对象，{amount}{work}。{types}{scope}"


def dropoff_distance_text(group):
    existing = group.get("existing_median_tiles")
    new = f"拟建点到所选资源的直线距离中位数 {group['median_tiles']} 格"
    if existing is None:
        distance = "现有交付点未确认，" + new
    else:
        references = "、".join(f"{row['kind']} {row['id']}" for row in group.get("existing_dropoffs", ()))
        distance = f"现有交付点 {references} 对同片资源为 {existing} 格，{new}"
        reduction = existing - group["median_tiles"]
        distance += f"，直线距离中位数减少 {reduction:.1f} 格" if reduction > 0 else "，直线距离中位数没有改善"
    return f"若继续用这片资源，再比较交付距离。{distance}。"


def site_options_text(options):
    lines = []
    for option in options:
        count = option.get("known_resources", option.get("bushes_seen"))
        seen = option.get("sighting_game_s") or [option.get("last_seen_game_s")]
        remaining = option.get("last_seen_remaining")
        prior = f"曾见 {count} 个" if count is not None else "已记录位置"
        if remaining is not None:
            prior += f"、当时余量 {remaining:g}"
        if seen[-1] is not None:
            prior += f"（游戏 {seen[-1]} 秒）"
        current = option.get("build_anchor")
        if current and option.get("current_target_count") is not None:
            quantity = option.get("current_remaining")
            observed = f"本轮确认 {option['current_target_count']} 个"
            if quantity is not None:
                observed += f"、当前可见余量 {quantity:g}"
            prior += "，" + observed
        control = f"当轮可用 resource_id {current}" if current else ""
        if option.get("camera_action"):
            control += ("，也" if control else "") + f'可用 {{"action":"camera","site":"{option["site"]}"}} 回查'
        lines.append(f"{option['site']}（{option['stock']}）{prior}，{control}")
    return "\n".join(lines)


def site_review_feedback(review):
    if not review:
        return ""
    building = review["building"]
    lines = [f"待复核的落点是 {building} {review['point']}。尚未发送建造指令。"]
    group = review.get("site_resource")
    if building in RESOURCES:
        lines.append("先决定未来要持续采哪片资源、计划多少人去，再比较该处的交付距离。"
                     "若只是补前置，可比较其他可用建筑及其后续用途。")
    if group:
        lines.append(resource_area_text(group))
        if history := group.get("area_history"):
            lines.append("该服务区的历史观察。\n" + site_options_text([dict(history, stock=group["stock"])]))
    elif review.get("unbound_purpose"):
        purpose = "在拟建磨坊周围发展农田"
        lines.append(f"这座磨坊暂未指定服务区，声明用途为{purpose}。请核对周围空地和现有交粮点。")
    elif building in RESOURCES:
        lines.append("这个落点的拟服务资源仍待确认。若用于其他用途，请说明。")
    if options := review.get("resource_options"):
        lines.append("还可比较其他已知资源区。请按当前观察核对可用编号。\n" + site_options_text(options))
        if group and any((option.get("known_resources") or option.get("bushes_seen") or 0) > group["count"]
                         for option in options):
            lines.append("另有曾见资源更多的区域。若目标是持续采集，先回查是否适合接班，再为选定区域定点。")
    elif sites := review.get("other_forest_sites"):
        lines.append("旧记录可回查的林区有 " + "、".join(sites) + "。")
    if review.get("observed_game_s") is not None:
        lines.append(f"以下证据来自游戏 {review['observed_game_s']} 秒，请结合当前画面。")
    if review.get("wood_cost") is not None:
        lines.append(f"本局造价 {review['wood_cost']:g} 木材。")
    if review["checks"]:
        lines.append("需留意的情况包括" + "、".join(CHECKS.get(check, check) for check in review["checks"]) + "。")
    if group:
        lines.append(dropoff_distance_text(group))
        if group.get("anchor_tiles") is not None:
            lines.append(f"拟建点到资源锚点 {group['anchor_id']} 约 {group['anchor_tiles']} 格。")
        if others := group.get("same_area_buildings"):
            states = {"completed": "已完工", "foundation_seen": "已有地基", "sent_pending": "已下令，地基待核对"}
            lines.append("同一区域可比较的建造与交付点（未完工的还不能交付）：")
            for row in others:
                building_id = row.get("id", "")
                relation = "，按位置估算可能覆盖这片资源" if row["relation"] == "potential_service_area" else ""
                lines.append(f"{building} {building_id} {row['point']}，{states[row['state']]}，"
                             f"到同片资源的距离中位数 {row['median_tiles']} 格{relation}。")
        if confirmed := group.get("confirmed_dropoffs"):
            lines.append("已观察到村民向现有交付点交付：" + "、".join(
                f"{row['id']}（游戏 {row['game_s']} 秒）" for row in confirmed) + "。")
    if dropoff := review.get("site_dropoff"):
        lines.append(f"最近的已完工交粮点是 {dropoff['kind']} {dropoff['id']}，与农田占地边缘相隔 {dropoff['gap_tiles']} 格。")
    if dropoff := review.get("nearest_food_dropoff"):
        lines.append(f"拟建磨坊距最近的已完工交粮点 {dropoff['kind']} {dropoff['id']} 约 {dropoff['straight_tiles']} 格。")
    if space := review.get("site_space"):
        lines.append(f"估计地面占地 {space['bounds']}。")
        if space["neighbors"]:
            neighbors = (f"{row['kind']} {row['id']} 边缘相隔 {row['gap_tiles']} 格" for row in space["neighbors"][:3])
            lines.append("邻近建筑包括" + "、".join(neighbors) + "。")
        if space.get("resources"):
            obstacles = (f"{row['kind']} {row['id']}" for row in space["resources"][:3])
            lines.append("占地内观察到" + "、".join(obstacles) + "。")
        if gaps := space.get("passage_gaps"):
            measured = (f"{row['kind']} {row['id']} 相隔 {row['gap_tiles']:g} 格" for row in gaps)
            lines.append("相对边缘的地面间隙：" + "、".join(measured)
                         + "。这只是占地估算，请结合画面判断是否仍给村民往返交付留出通路。")
    if activity := review.get("site_activity"):
        if activity["town_center_tiles"] is not None:
            lines.append(f"离最近城镇中心约 {activity['town_center_tiles']} 格，附近有 {activity['nearby_working_villagers']} 名工作村民。")
    if layout := review.get("site_layout"):
        lines.append(f"占地涉及 {layout['food_work_tiles']} 格采食活动区域、{layout['farm_space_tiles']} 格潜在田位。")
    if alternative := review.get("alternative"):
        lines.append(f"可比较同一活动区域内的空地 {alternative['point']}。")
    if option := review.get("same_area_option"):
        if option["status"] == "candidate":
            sources = "、".join(map(str, option["source_ids"]))
            lines.append(f"同一服务区的候选落点 {option['point']}，占地 {option['footprint']}。"
                         f"按同一组资源编号 {sources} 比较，直线距离中位数 {option['median_tiles']} 格。"
                         "该点通过本次占地搜索，选择后仍按当前画面复核。")
        elif option["status"] == "sources_changed":
            lines.append("资源对象已变化，本次无法用同一组对象比较替代点。请根据新画面回查。")
        elif option["status"] == "not_found":
            lines.append("本次在所选服务区未搜到另一个符合占地检查的点。" + option["detail"])
        else:
            lines.append("本次无法完成同区候选搜索。" + option["detail"])
    if building in {"lumber_camp", "mining_camp"}:
        lines.append("说明这座营地服务哪片接下来会持续采的资源。若只是缺封建前置，请先比较其他建筑。")
    elif building in RESOURCES:
        lines.append("先说明这座建筑服务哪片接下来会持续采的资源。若只作短期周转或补前置，说明这一用途及采完后打算去哪。")
    if review.get("blocked_by") == "sparse_wood_near_town_center":
        lines.append("这片散木先向城镇中心交付。请回查成片树林、改选资源区或暂缓伐木场。")
    else:
        lines.append('可以换落点、回查其他资源区或暂缓。若保留相同提案，附 "accept_site_tradeoff":true，并在 reason 说明这笔建造的用途。')
    return "\n" + "\n".join(lines)
