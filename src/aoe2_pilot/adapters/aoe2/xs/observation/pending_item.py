"""Keep one model-authored item across decision rounds."""

OPEN_STATUSES = ("active", "deferred")
CLOSED_STATUSES = ("completed", "closed")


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
