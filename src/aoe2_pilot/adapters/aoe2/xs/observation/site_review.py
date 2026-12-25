"""Describe the same placement evidence for each building type."""

import json

from ..actions.building_space import DELIVERY_DISTANCE_BASIS
from ..bridge.xs_bridge import RESOURCES


RESOURCE_NAMES = {"food": "食物", "livestock": "家畜", "hunt": "猎物", "berries": "浆果", "farm": "农田",
                  "wood": "木材", "gold": "黄金", "stone": "石料"}


SITE_REVIEW_PROTOCOL = ("\n复核后重提同一建造提案时，用 accept_site_tradeoff:true 和 reason 明确接受取舍。"
                        '独立磨坊（unbound_purpose:"farm_area"）用 accept_site_tradeoff:"farm_area" 确认用途。')


def site_review_key(proposal):
    return proposal["building"], tuple(proposal["point"])


CHECKS = {
    "possible_footprint_overlap": "估计占地可能与已观察物体重叠",
    "limited_passage_space": "这处占地可能挤窄建筑间的通路",
    "reduced_access": "加入拟建占地后，有对象周围的可接近空格明显减少",
    "no_open_approach": "按已知占地估计，拟建建筑边缘没有相邻空格",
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
    "same_area_dropoff": "这片资源已有同类交付建筑、地基或在途建造",
    "adjacent_dropoff_serves_same_area": "紧邻已经覆盖这片资源的同类交付建筑",
    "far_from_current_economy": "离城镇中心较远且附近工作村民少",
    "no_confirmed_wood_at_site": "拟建点附近尚未确认可采树",
    "unbound_mill_layout": "独立磨坊的周边空间和交粮点",
}


def resource_area_text(group, site=None):
    remaining = group.get("remaining")
    amount = "余量未确认" if remaining is None else f"剩余 {remaining:g}"
    workers = group.get("workers_on_sources")
    work = f"，有 {workers} 名村民已到目标资源附近" if workers is not None else ""
    scope = " 区域完整性尚未确认。" if group.get("region") else ""
    sources = "、".join(f"{RESOURCE_NAMES.get(kind, kind)} {count}"
                       for kind, count in group.get("source_kinds", {}).items())
    types = f"实际绑定 {sources}。" if sources else ""
    label = f"拟服务区 {site} " if site else "拟服务区"
    return f"{label}本次确认 {group['count']} 个资源对象，{amount}{work}。{types}{scope}"


def dropoff_distance_text(group):
    if group.get("distance_basis") != DELIVERY_DISTANCE_BASIS:
        return "这份旧记录的可用交付格距离待重新核对。"
    existing = group.get("existing_median_tiles")
    proposed = group.get("median_tiles")
    references = "、".join(f"{row['kind']} {row['id']}" for row in group.get("existing_dropoffs", ()))
    current = f"现有交付点 {references} 约 {existing:g} 格" if existing is not None else "现有可用交付格待确认"
    new = f"若交给拟建建筑约 {proposed:g} 格" if proposed is not None else "拟建点的可用交付格待确认"
    distance = f"按已知占地估算到可用交付格的单程直线中位数，{current}，{new}。"
    saved = group.get("median_tiles_saved")
    if saved is None:
        return distance
    if saved == 0:
        return distance + "预计交付距离相同。"
    return distance + (f"预计可少走 {saved:g} 格。" if saved > 0 else f"预计反而多走 {-saved:g} 格。")


def site_options_text(options, *, current_view=False):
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
            observed = f"{'当前' if current_view else '记录时'}确认 {option['current_target_count']} 个"
            if quantity is not None:
                observed += f"、可见余量 {quantity:g}"
            prior += "，" + observed
        distance = option.get("mill_delivery_estimate")
        if not distance:
            if (dropoff := option.get("nearest_dropoff")) and (tiles := dropoff.get("straight_tiles")) is not None:
                prior += f"，按记录位置估算到已有交付点 {dropoff['kind']} {dropoff['id']} 的可用交付格约 {tiles:g} 格"
            if (tiles := option.get("proposed_mill_delivery_tiles")) is not None:
                prior += f"，到这次拟建磨坊的可用交付格约 {tiles:g} 格"
        control = f"{'当前' if current_view else '记录时'}可用 resource_id {current}" if current else ""
        if (option.get("camera_action") or option.get("scout_action")) and not current and not option.get("current_target_count"):
            prior += "，当前可采编号和余量待确认"
        if option.get("camera_action"):
            control += ("，也" if control else "") + f'可用 {{"action":"camera","site":"{option["site"]}"}} 回查'
            if direction := option.get("toward"):
                directions = {"up": "上", "down": "下", "left": "左", "right": "右"}
                control += f"，先向{directions[direction]}接近"
        if scout := option.get("scout_action"):
            control += ("，也" if control else "") + "可用 " + json.dumps(scout, separators=(",", ":")) + " 补视野"
        kind = option.get("resource_kind")
        resource_name = RESOURCE_NAMES.get(kind, kind) if kind else option["stock"]
        action = f"，{control}" if control else ""
        delivery = dropoff_distance_text(distance) if distance else ""
        lines.append(f"{option['site']}（{resource_name}）{prior}{action}。{delivery}")
    return "\n".join(lines)


def site_review_feedback(review, *, snapshot=None):
    if not review:
        return ""
    building = review["building"]
    lines = [f"待复核的落点是 {building} {review['point']}。尚未发送建造指令。"]
    group = review.get("site_resource")
    options = review.get("resource_options", ())
    current_view = "resource_options_game_s" in review
    history = None
    if building == "mill":
        lines.append("磨坊服务区对照。")
    if group:
        site = (review.get("site_grounding") or {}).get("site")
        if building == "mill" and current_view:
            lines.append("原提案的选址证据。")
        lines.append(resource_area_text(group, site) + " " + dropoff_distance_text(group))
        history = group.get("area_history")
    elif review.get("unbound_purpose"):
        lines.append("本提案是独立磨坊，可先建立交粮点，之后再选田位。"
                     "若目的是给某片浆果或其他可采食物交粮，请用对应的资源区编号提交。")
        if "farm_space_example" in review:
            if example := review["farm_space_example"]:
                lines.append(f"按可见范围和已知占地，周围有可考虑的 3×3 田位，例如 {example}。")
            else:
                lines.append("本轮尚未确认磨坊旁有完整的 3×3 田位。")
    elif building in RESOURCES:
        lines.append("这个落点的拟服务资源仍待确认。")
    if building == "mill":
        for area in review.get("current_livestock_dropoffs", ()):
            sites = "、".join(f"{row['kind']} {row['id']}" for row in area["nearest_completed_dropoffs"])
            tiles = area["median_straight_tiles"]
            delivery = (f"已有交粮点 {sites}，到可用交付格的单程直线中位数约 {tiles:g} 格"
                        if tiles is not None else "已有交粮点距离待确认")
            lines.append(f"{area['site']}（本轮羊区）可见余量 {area['current_remaining']:g}，{delivery}。")
        food_options = [row for row in options if row.get("resource_kind") in ("berries", "livestock")]
        if food_options:
            lines.append(site_options_text(food_options, current_view=current_view))
        if snapshot is not None:
            mill_and_first_farm = snapshot.building_cost("mill") + snapshot.building_cost("farm")
            lines.append(
                "比较沿用已有交粮点、回查下一处食物后就近建点和另开田区各能多早接上交粮，"
                f"其中另开田区的磨坊加首田需 {mill_and_first_farm:g} 木（现有 {snapshot.wood:g} 木）。"
            )
        options = [row for row in options if row.get("resource_kind") not in ("berries", "livestock")]
    if history:
        lines.append("该服务区的历史观察。\n" + site_options_text([dict(history, stock=group["stock"])]))
    if options:
        label = f"根据游戏 {review['resource_options_game_s']} 秒的观察更新的其他资源区。" if current_view else "其他已知资源区。"
        lines.append(label + "\n" + site_options_text(options, current_view=current_view))
    elif sites := review.get("other_forest_sites"):
        lines.append("旧记录可回查的林区有 " + "、".join(sites) + "。")
    if review.get("observed_game_s") is not None:
        lines.append(f"选址证据采自游戏 {review['observed_game_s']} 秒。")
    if review.get("wood_cost") is not None:
        lines.append(f"本局造价 {review['wood_cost']:g} 木材。")
    if review["checks"]:
        lines.append("需留意的情况包括" + "、".join(CHECKS.get(check, check) for check in review["checks"]) + "。")
    if group:
        if group.get("anchor_tiles") is not None:
            lines.append(f"拟建建筑中心到资源锚点 {group['anchor_id']} 约 {group['anchor_tiles']} 格。")
        if others := group.get("same_area_buildings"):
            states = {"completed": "已完工", "foundation_seen": "已有地基", "sent_pending": "已下令，地基待核对"}
            lines.append("同一区域的建筑与施工记录（未完工的不能交付）。")
            for row in others:
                building_id = row.get("id", "")
                relation = "，按位置估算可能覆盖这片资源" if row["relation"] == "potential_service_area" else ""
                tiles = row.get("median_tiles") if group.get("distance_basis") == DELIVERY_DISTANCE_BASIS else None
                delivery = f"到同片资源的可用交付格中位数约 {tiles:g} 格" if tiles is not None else "交付格距离待确认"
                lines.append(f"{building} {building_id} {row['point']}，{states[row['state']]}，{delivery}{relation}。")
        if confirmed := group.get("confirmed_dropoffs"):
            lines.append("已观察到村民向现有交付点交付：" + "、".join(
                f"{row['id']}（游戏 {row['game_s']} 秒）" for row in confirmed) + "。")
    if dropoff := review.get("site_dropoff"):
        label = "本次选定的" if (review.get("site_grounding") or {}).get("dropoff") else "最近的"
        lines.append(f"{label}已完工交粮点是 {dropoff['kind']} {dropoff['id']}，与农田占地边缘相隔 {dropoff['gap_tiles']} 格。")
    if dropoff := review.get("nearest_food_dropoff"):
        lines.append(f"拟建磨坊与最近的已完工交粮点 {dropoff['kind']} {dropoff['id']} 中心相距约 {dropoff['straight_tiles']} 格。")
    if space := review.get("site_space"):
        lines.append(f"估计地面占地 {space['bounds']}。")
        if "approach_tiles" in space:
            lines.append(f"拟建占地边缘约有 {space['approach_tiles']} 格相邻空地。")
        if space["neighbors"]:
            neighbors = (f"{row['kind']} {row['id']} 边缘相隔 {row['gap_tiles']} 格" for row in space["neighbors"][:3])
            lines.append("邻近建筑包括" + "、".join(neighbors) + "。")
        if space.get("resources"):
            obstacles = (f"{row['kind']} {row['id']}" for row in space["resources"][:3])
            lines.append("占地内观察到" + "、".join(obstacles) + "。")
        if gaps := space.get("passage_gaps"):
            measured = (f"{row['kind']} {row['id']} 相隔 {row['gap_tiles']:g} 格" for row in gaps)
            lines.append("占地边缘间隙估计为" + "、".join(measured) + "。")
        if changes := space.get("reduced_access"):
            estimates = (f"{row['kind']} {row['id'] if row['id'] is not None else row['bounds']}"
                         f" 周围的可接近空格 {row['open_before']}→{row['open_after']}"
                         for row in changes[:3])
            lines.append("按当前已知占地估计，" + "、".join(estimates) + "。实际通行以游戏为准。")
    if activity := review.get("site_activity"):
        if activity["town_center_tiles"] is not None:
            lines.append(f"离最近城镇中心约 {activity['town_center_tiles']} 格，附近有 {activity['nearby_working_villagers']} 名工作村民。")
    if layout := review.get("site_layout"):
        lines.append(f"占地涉及 {layout['food_work_tiles']} 格采食活动区域、{layout['farm_space_tiles']} 格潜在田位。")
    alternative = review.get("alternative") or {}
    if "point" in alternative:
        lines.append(f"同一活动区域内的空地候选为 {alternative['point']}。")
        if dropoff := alternative.get("dropoff"):
            lines.append(f"该候选仍在交粮点 {dropoff['id']} 附近。")
        if layout := alternative.get("layout"):
            lines.append(f"候选占地涉及 {layout['food_work_tiles']} 格采食活动区域、{layout['farm_space_tiles']} 格潜在田位。")
    elif alternative.get("status") == "no_improvement":
        lines.append(alternative["detail"])
    option_access = (review.get("same_area_option") or alternative or {}).get("access")
    if option_access is not None and (review.get("site_space") or {}).get("reduced_access"):
        lines.append(f"候选的边缘可接近空格约 {option_access['approach_tiles']} 格，"
                     f"明显减少周边空间的对象有 {len(option_access['reduced_access'])} 个。")
    if option_access and option_access.get("passage_gaps"):
        lines.append("这个候选仍有较窄的建筑间隙。")
    if option := review.get("same_area_option"):
        if option["status"] == "candidate":
            sources = "、".join(map(str, option["source_ids"]))
            tiles = option.get("median_tiles") if option.get("distance_basis") == DELIVERY_DISTANCE_BASIS else None
            delivery = f"可用交付格距离中位数约 {tiles:g} 格" if tiles is not None else "可用交付格距离待确认"
            lines.append(f"同一服务区的候选落点 {option['point']}，占地 {option['footprint']}。"
                         f"按同一组资源编号 {sources} 比较，{delivery}。"
                         "该点通过本次占地搜索。")
        elif option["status"] == "sources_changed":
            lines.append("资源对象已变化，本次无法用同一组对象比较替代点。")
        elif option["status"] == "not_found":
            lines.append("本次在所选服务区未搜到另一个符合占地检查的点。" + option["detail"])
        elif option["status"] == "no_improvement":
            lines.append(option["detail"])
        else:
            lines.append("本次无法完成同区候选搜索。" + option["detail"])
    if blocker := review.get("blocked_by"):
        lines.append("拦截原因为" + CHECKS.get(blocker, blocker) + "。")
    elif review.get("requires_confirmation"):
        if review.get("unbound_purpose") == "farm_area":
            lines.append('若仍选择这座独立磨坊，可重提原落点并用 accept_site_tradeoff:"farm_area" 确认。')
        else:
            lines.append("此提案等待确认选址取舍。")
    return "\n" + "\n".join(lines)
