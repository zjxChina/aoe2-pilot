"""Look up a proposal, its delivery, and later evidence in the run journal."""

import json

from ..actions.action_feedback import ACTION_PARAMETERS, action_outcome
from ..actions.action_protocol import action_id, entity_reference
from .action_evidence import compact_observed_effect


ENTITY_TARGET_ACTIONS = {
    "gather", "assign_farm", "train", "train_military", "research", "research_feudal", "research_castle",
    "cancel_villager", "production", "continue_build", "set_rally", "scout", "camera", "auto_scout", "bring_livestock",
    "move",
}


def journal_rows(path):
    if not path.is_file():
        return
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                # A torn last line does not supply any evidence.
                continue


def key_for(row):
    if ident := row.get("action_id"):
        return ident
    if (sequence := row.get("sequence")) is not None:
        return f"xs:{sequence}"
    return None


def command_parameters(row):
    return {key: row[key] for key in ("action", "target", *ACTION_PARAMETERS) if key in row}


def record_observation(record, effect, game_s):
    effect = compact_observed_effect(effect or {})
    if effect:
        evidence = dict(effect, game_s=effect.get("game_s", game_s))
        record.setdefault("evidence", {})[evidence.get("state", "observed")] = evidence


def action_journal(log, commands, construction, observed_game_s):
    records = {}
    latest_worker_orders = {}

    def record(row, *, game_s=None):
        key = key_for(row)
        if key is None:
            return
        entry = records.setdefault(key, {"action_id": row.get("action_id")})
        for field in ("turn", "sequence"):
            if row.get(field) is not None:
                entry[field] = row[field]
        if game_s is not None:
            entry.setdefault("game_s", game_s)
        return entry

    def accepted_order(command):
        if entry := record(command, game_s=command.get("game_s")):
            entry.update(applied=command_parameters(command), receipt=action_outcome(command))
            if command.get("code") is not None:
                entry["receipt"].update(code=command["code"], game_s=command["game_s"])
            if entry["receipt"]["receipt_status"] == "accepted" and not command.get("queue"):
                for actor in command.get("actors", ()):
                    latest_worker_orders[actor] = key_for(command)

    for row in journal_rows(log):
        event = row.get("event")
        game_s = row.get("game_s")
        if event == "batch_decision":
            for index, proposal in enumerate(row["batch"]["actions"], 1):
                if isinstance(proposal, dict):
                    ident = action_id(row["turn"], index)
                    record(dict(turn=row["turn"], action_id=ident), game_s=game_s)["proposal"] = proposal
        if event == "action_feedback" and (entry := record(row, game_s=game_s)):
            requested = dict(action=row.get("requested_action", row["action"]), **row.get("requested_parameters", {}))
            if row.get("requested_target") is not None:
                requested["target"] = row["requested_target"]
            entry.setdefault("proposal", requested)
            if params := row.get("applied_parameters"):
                entry["applied"] = dict(action=row["action"], **params)
                if row.get("target") is not None:
                    entry["applied"]["target"] = row["target"]
            entry["receipt"] = dict(action_outcome(row), stage=row["stage"], message=row["message"])
            if row.get("receipt_code") is not None:
                entry["receipt"].update(code=row["receipt_code"], game_s=row.get("receipt_game_s"))
            details = row.get("details") or {}
            if group := details.get("farm_build_results") or details.get("farm_assignment_results"):
                entry["child_actions"] = [item["action_id"] for item in group]
            for skipped in details.get("unsent_actions", ()):
                excluded = record(dict(turn=row["turn"], action_id=skipped["action_id"]), game_s=game_s)
                excluded.update(proposal=skipped["proposal"], receipt=dict(
                    status="not_sent", delivery="not_sent", receipt_status="not_applicable",
                    reason_code="batch_budget_exceeded"))
            record_observation(entry, row.get("observed_effect"), game_s)
        elif "answer" in row and (entry := record(row, game_s=game_s)):
            if isinstance(row["answer"], dict):
                entry["proposal"] = row["answer"]
            if isinstance(row.get("decision"), dict):
                entry["applied"] = command_parameters(row["decision"])
                if row["decision"]["action"] == "observe":
                    entry["receipt"] = dict(status="not_applicable", delivery="not_applicable",
                                            receipt_status="not_applicable")
            if event == "auto_scout" and "result" in row:
                entry["game_result"] = row["result"]
            if "error" in row:
                entry["error"] = row["error"]
        if command := row.get("command"):
            command = dict(command, turn=row.get("turn"), sequence=row.get("sequence", command.get("sequence")))
            if row.get("submitted"):
                if entry := record(command, game_s=row.get("observation_game_s")):
                    entry.update(applied=command_parameters(command),
                                 receipt=dict(delivery="sent", receipt_status="unknown", status="unknown"))
            elif "receipt" in row or event == "cancel_villager_confirmed":
                accepted_order(command)
        for item in row.get("action_summary", ()):
            effect = item.get("observed") or {}
            if (not effect or (key := key_for(item)) not in records
                    or ("structure_id" not in effect and any(
                        latest_worker_orders.get(actor, key) != key for actor in item.get("actors", ())
                    ) and not item.get("queue"))):
                continue
            record_observation(records[key], effect, game_s)
        for site in row.get("recent_build_sites", ()):
            if (entry := records.get(key_for(site))) and entry.get("sequence") == site.get("sequence"):
                record_observation(entry, site, game_s)
    for command in commands:
        if key_for(command) not in records or "receipt" not in records[key_for(command)]:
            accepted_order(command)
    for site in construction:
        key = key_for(site)
        if (entry := records.get(key)) and entry.get("sequence") == site.get("sequence"):
            record_observation(entry, site, observed_game_s)
    return records


def referred_entities(entry, references):
    entities = set()
    for row in (entry.get("proposal"), entry.get("applied")):
        if not isinstance(row, dict):
            continue
        actors = row.get("actors")
        if isinstance(actors, list):
            entities.update(ident for ident in actors if type(ident) is int)
        fields = ["resource_id", "rally_target", "queue_foundation_id"]
        if row.get("action") in ENTITY_TARGET_ACTIONS:
            fields.append("target")
        if row.get("action") == "set_rally":
            fields.append("building")
        for field in fields:
            if (ident := entity_reference(row.get(field), references)) is not None and ident >= 0:
                entities.add(ident)
    for effect in entry.get("evidence", {}).values():
        if type(ident := effect.get("structure_id")) is int:
            entities.add(ident)
        if type(ident := (effect.get("new_unit") or {}).get("id")) is int:
            entities.add(ident)
    return entities


def inspect_action(request, log, view, context, samples, commands):
    selectors = [field for field in ("action_id", "sequence", "entity") if field in request]
    if len(selectors) != 1:
        return dict(status="invalid_query", message="请只填 action_id、sequence 或 entity 中的一项。")
    selector = selectors[0]
    value = request[selector]
    references = {}
    if selector == "entity":
        for sample in (*samples, view.snapshot):
            references.update(sample.entities)
        references.update((ident, dict(unit, kind="livestock")) for ident, unit in view.snapshot.owned_livestock.items())
        if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 12:
            value = int(value)
        value = entity_reference(value, references)
        valid = type(value) is int and value >= 0
    elif selector == "sequence":
        valid = type(value) is int and value > 0
    else:
        valid = isinstance(value, str) and bool(value.strip())
    if not valid:
        return dict(status="invalid_query", message="未识别该编号。已离开视野的单位或建筑可用数字 ID。")
    records = action_journal(log, commands, context.construction, view.snapshot.game_s)
    if selector == "entity":
        matches = [entry for entry in records.values() if value in referred_entities(entry, references)]
        matches.sort(key=lambda entry: (entry.get("turn", 0), entry.get("game_s") or 0,
                                        entry.get("sequence", 0)), reverse=True)
    else:
        matches = ([entry for entry in records.values() if entry.get("sequence") == value]
                   if selector == "sequence" else [records[value]] if value in records else [])
    rows = []
    for entry in matches[:6]:
        row = dict(entry, evidence=list(entry.get("evidence", {}).values()))
        row.setdefault("receipt", dict(delivery="unknown", receipt_status="unknown", status="unknown"))
        rows.append(row)
    return dict(status="ok" if rows else "not_found", **{selector: value}, match_count=len(matches), actions=rows)
