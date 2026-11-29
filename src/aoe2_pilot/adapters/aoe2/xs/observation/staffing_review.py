"""Flag consequential workforce changes for the next normal decision."""

from ..bridge.xs_bridge import SOURCES, STOCK_BY_SOURCE, available_worker
from .game_observation import RESOURCE_QUANTITY


STAFFING_BLOCKERS = {
    "batch_farm_conflict", "farm_occupied", "farm_occupancy_unknown", "farm_under_construction",
    "farm_worker_count", "resource_depleted", "target_unavailable", "worker_unavailable",
}
INTERRUPTION_GAME_SECONDS = 4


class StaffingReview:
    def __init__(self):
        self.previous = None
        self.interruptions = {}
        self.blocked_attempts = {}
        self.waiting_newcomers = {}
        self.training_reviewed = False

    def observe(self, snapshot, allocation, production, action_summary, *, turn, samples=()):
        """Compare successive decision observations, even if some game ticks are missing."""
        previous = self.previous
        self.previous = (snapshot, allocation, production, turn)
        if previous is None:
            return {}
        before, old_allocation, old_production, old_turn = previous
        if snapshot.game_s <= before.game_s:
            return {}
        review = {}
        if losses := self.lost_jobs(before, snapshot, allocation, samples):
            review["lost_jobs"] = losses
        if blocked := self.blocked_work(allocation, snapshot, action_summary, old_turn, turn):
            review["blocked_staffing"] = blocked
        if training := self.training_wait(before, snapshot, old_allocation, allocation, old_production, production):
            review["training_wait"] = training
        return review

    def lost_jobs(self, before, snapshot, allocation, samples):
        now_working = {ident for row in allocation["resources"].values() for ident in row["worker_ids"]}
        workers = snapshot.records("worker")
        unassigned = {ident for ident, worker in workers.items()
                      if ident not in now_working and without_job(worker)}
        self.interruptions = {ident: entry for ident, entry in self.interruptions.items() if ident in unassigned}
        for ident in sorted(unassigned):
            previous = before.entities.get(ident)
            if not previous or not available_worker(previous, reassign=True):
                continue
            source_id = previous["target"]
            kind = before.entities.get(source_id, {}).get("kind")
            if stock := STOCK_BY_SOURCE.get(kind):
                self.interruptions.setdefault(ident, (stock, source_id, kind, snapshot.game_s))

        earlier = next((row for row in reversed(samples)
                        if INTERRUPTION_GAME_SECONDS <= snapshot.game_s - row.game_s <= 2 * INTERRUPTION_GAME_SECONDS),
                       None)
        losses = {}
        for ident, (stock, source_id, kind, first_unassigned) in list(self.interruptions.items()):
            source = snapshot.entities.get(source_id, {})
            remaining = source.get(RESOURCE_QUANTITY.get(kind))
            # A gatherer's target can disappear briefly while changing jobs or delivering a load.
            confirmed = (remaining == 0 or (earlier is not None and without_job(earlier.entities.get(ident)))
                         or snapshot.game_s - first_unassigned >= INTERRUPTION_GAME_SECONDS)
            if not confirmed:
                continue
            group = losses.setdefault((stock, source_id), dict(
                resource=stock, previous_source=source_id, source_kind=kind,
                observed_source_remaining=remaining, actors=[], **current_options(allocation, stock)))
            group["actors"].append(ident)
            del self.interruptions[ident]
        return list(losses.values())

    def blocked_work(self, allocation, snapshot, action_summary, old_turn, turn):
        resources = allocation["resources"]
        workers = snapshot.records("worker")
        for key, actors in list(self.blocked_attempts.items()):
            stock, _ = key
            waiting = actors.intersection(workers).difference(resources[stock]["worker_ids"])
            if waiting:
                self.blocked_attempts[key] = waiting
            else:
                del self.blocked_attempts[key]

        reviews = []
        for row in action_summary:
            code = row.get("reason_code")
            if (row.get("action") != "gather" or code not in STAFFING_BLOCKERS
                    or row.get("receipt_status") not in ("not_applicable", "rejected")
                    or not old_turn <= row.get("turn", -1) < turn):
                continue
            source = row.get("resource")
            stock = STOCK_BY_SOURCE.get(source, source)
            if stock not in resources:
                continue
            actors = set(row.get("actors", ())).intersection(workers)
            waiting = actors.difference(resources[stock]["worker_ids"])
            if not waiting:
                continue
            key = (stock, code)
            if key not in self.blocked_attempts:
                reviews.append(dict(resource=stock, turn=row["turn"], actors=sorted(waiting),
                                    reason_code=code, feedback=row.get("feedback"),
                                    **current_options(allocation, stock)))
                self.blocked_attempts[key] = set()
            self.blocked_attempts[key].update(waiting)
        return reviews

    def training_wait(self, before, snapshot, old_allocation, allocation, old_production, production):
        staffing = allocation["staffing"]
        waiting = set(staffing["idle_ids"]) | set(staffing["stalled_ids"])
        still_waiting = waiting.intersection(self.waiting_newcomers)
        self.waiting_newcomers = {ident: self.waiting_newcomers[ident] for ident in still_waiting}
        if (not still_waiting and not staffing["pending_births_at_least"]
                and not staffing["centers_with_unknown_pending_births"]):
            self.training_reviewed = False

        births = snapshot.created - before.created
        arrived = set(snapshot.records("worker")).difference(before.records("worker"))
        prior_queue = old_allocation["staffing"]["pending_births_at_least"]
        intents = old_production.get("recent_training_intents", ()) if prior_queue else [
            row for row in production.get("recent_training_intents", ())
            if before.game_s <= row["game_s"] < snapshot.game_s and (row["player_births_since_receipt"] or 0) > 0
        ]
        if births > 0 and len(arrived) == births and intents:
            latest_intent = {key: intents[0][key] for key in ("game_s", "reason")}
            for ident in waiting.intersection(arrived):
                self.waiting_newcomers[ident] = latest_intent
        if not still_waiting or self.training_reviewed:
            return None

        self.training_reviewed = True
        return dict(waiting_newcomers=sorted(still_waiting),
                    recent_training_reason=self.waiting_newcomers[min(still_waiting)],
                    pending_births_at_least=staffing["pending_births_at_least"],
                    centers_with_unknown_pending_births=staffing["centers_with_unknown_pending_births"])


def without_job(worker):
    return (worker is not None and worker["target"] == -1 and available_worker(worker, reassign=True)
            and all(worker.get(resource, 0) == 0 for resource in SOURCES))


def current_options(allocation, stock):
    row = allocation["resources"][stock]
    rejected = set(row.get("recently_rejected_targets", ()))
    targets = [target for target in row["current_targets"] if target not in rejected]
    sites = allocation["resource_report"][stock]["sites"]
    return dict(workers_now=row["workers"], current_target_count=len(set(targets)),
                current_target_examples=list(dict.fromkeys(targets))[:3],
                recheck_actions=[site["camera_action"] for site in sites if site.get("camera_action")][:2])
