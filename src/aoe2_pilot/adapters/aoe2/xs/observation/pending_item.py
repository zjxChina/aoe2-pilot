"""Keep model-authored items across decision rounds."""

import unicodedata

OPEN_STATUSES = ("active", "deferred")
CLOSED_STATUSES = ("completed", "closed")
MAX_PENDING_ITEMS = 3


def purpose_key(purpose):
    return "".join(char for char in unicodedata.normalize("NFKC", purpose).casefold() if char.isalnum())


def pending_sites(context):
    return [site for row in context.allocation["resource_report"].values() for site in row["sites"]] + context.survey_sites


def update_pending_items(answer, items, sites, turn):
    """Apply explicit changes in order and return a result for every proposed change."""
    updates = answer.get("pending_items")
    if "pending_items" not in answer:
        if "pending_item" not in answer:
            return items, []
        if len(items) > 1:
            return items, [dict(status="invalid", reason="请用 pending_items 和事项编号更新。")]
        old_id = next(iter(items), None)
        request = answer["pending_item"]
        updates = [dict(request, id=old_id) if isinstance(request, dict) else request]
    if not isinstance(updates, list) or len(updates) > MAX_PENDING_ITEMS:
        return items, [dict(status="invalid", reason="pending_items 必须是最多三条更新的列表。")]
    result = dict(items)
    feedback = []
    for index, request in enumerate(updates, 1):
        ident = request.get("id") if isinstance(request, dict) else None
        if not isinstance(request, dict) or (ident is not None and
                                              (not isinstance(ident, str) or ident not in result)):
            feedback.append(dict(index=index, status="invalid", reason="请使用现有事项编号，新事项省略 id。"))
            continue
        previous = result.get(ident)
        item = update_pending_item({"pending_item": request}, previous, sites)
        if item is None:
            unchanged = (previous and request.get("status") == previous["status"]
                         and all(request.get(key, previous.get(key)) == previous.get(key)
                                 for key in ("purpose", "next_step", "site"))
                         and ("reason" not in request or isinstance(request["reason"], str)))
            feedback.append(dict(index=index, id=ident, status="unchanged" if unchanged else "invalid",
                                 reason="原事项已保留。" if unchanged else "事项未保存，请核对状态、目的、下一步和修改理由。"))
            continue
        matches = [old_id for old_id, old in result.items() if old_id != ident
                   and purpose_key(old["purpose"]) == purpose_key(item["purpose"])
                   and (not item.get("site") or not old.get("site") or item["site"] == old["site"])]
        if matches and item["status"] in OPEN_STATUSES:
            feedback.append(dict(index=index, id=matches[0], status="duplicate",
                                 reason="已有同目的事项。请用该编号更新下一步、地点或状态。"))
            continue
        if ident is None and len(result) >= MAX_PENDING_ITEMS:
            feedback.append(dict(index=index, status="invalid", reason="待办已满，请先明确关闭或修改已有事项。"))
            continue
        ident = ident or f"todo-{turn}-{index}"
        if item["status"] in CLOSED_STATUSES:
            del result[ident]
        else:
            result[ident] = item
        feedback.append(dict(index=index, id=ident, status="applied", item=item))
    return result, feedback


def update_pending_item(answer, previous, sites=()):
    """Return an explicit update, or None when there is no valid change."""
    request = answer.get("pending_item")
    if not isinstance(request, dict):
        return None
    status = request.get("status")
    if status not in (*OPEN_STATUSES, *CLOSED_STATUSES):
        return None
    current = previous if previous and previous["status"] in OPEN_STATUSES else None
    if current is None and status != "active":
        return None

    item = {"status": status}
    for key, limit in (("purpose", 120), ("next_step", 160), ("reason", 120)):
        value = request.get(key, (current or {}).get(key) if key != "reason" else None)
        if isinstance(value, str) and value.strip():
            item[key] = value.strip()[:limit]
        elif key in request or key != "reason":
            return None
    site = request.get("site", (current or {}).get("site"))
    if site is not None:
        if not isinstance(site, str) or not 1 <= len(site.strip()) <= 32:
            return None
        item["site"] = site.strip()
    if current:
        fields = ("status", "purpose", "next_step", "site")
        if all(current.get(key) == item.get(key) for key in fields):
            return None
        if "reason" not in item:
            return None
    if item.get("site") is not None:
        same_site = current and item["site"] == current.get("site")
        if same_site and "site_tile" in current:
            item["site_tile"] = current["site_tile"]
        else:
            anchor = next((row for row in sites if row["site"] == item["site"] and row.get("tile")), None)
            if anchor is not None:
                item["site_tile"] = list(anchor["tile"])
    return item


def pending_item_view(item, sites):
    if not item or item["status"] not in OPEN_STATUSES:
        return None
    if "site" not in item:
        return item
    site = next((row for row in sites if row["site"] == item["site"]
                 and ("site_tile" not in item or list(row.get("tile", ())) == item["site_tile"])), None)
    if site is None:
        return dict(item, site_observation={"state": "reference_not_in_current_report"})
    keys = ("state", "last_seen_game_s", "sighting_game_s", "last_checked_game_s",
            "current_target_count", "known_resources", "camera_action", "build_anchor")
    return dict(item, site_observation={key: site[key] for key in keys if key in site})
