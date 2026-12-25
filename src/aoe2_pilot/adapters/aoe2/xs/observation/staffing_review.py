"""Track staffing changes and unresolved attempts to give villagers work."""

from math import dist, floor

from ..actions.building_space import footprint_bounds, footprint_relation
from ..bridge.xs_bridge import LABELS, SOURCES, STOCK_BY_SOURCE, available_worker, constructing, idle
from ..trials.build_evidence import complete, unfinished_building
from .food_transition import FOOD_KINDS
from .game_observation import RESOURCE_QUANTITY
from .observed_event import event_history, food_source_deliveries, harvest_evidence
from .resource_report import dropoff_site_option
from .staffing_balance import (
    assigned_workers, current_options, farm_build_options, farm_construction, shortage_options, staffing_resource_comparison,
    villager_job_options,
)
from .workforce import observed_actor_jobs, worker_jobs


WORK_ACTIONS = {"gather", "assign_farm", "build", "continue_build"}
INTERRUPTION_GAME_SECONDS = 4
MAX_SAMPLE_GAP_GAME_SECONDS = 5
STILL_TILES = 0.5
DISPATCH_REVIEW_TURNS = 4


class StaffingReview:
    def __init__(self, state=None):
        state = state or {}
        self.previous = state.get("previous")
        self.staffing_plan = state.get("staffing_plan")
        self.jobs = {int(ident): job for ident, job in state.get("jobs", {}).items()}
        self.interruptions = {entry["actor"]: dict(entry) for entry in state.get("interruptions", ())}
        self.blocked_attempts = {
            entry["actor"]: {key: value for key, value in entry.items() if key not in ("actor", "notice_id", "delivered")}
            for entry in sorted(state.get("blocked_attempts", ()), key=lambda entry: entry["turn"])
        }
        self.waiting_newcomers = {entry["actor"]: dict(entry) for entry in state.get("waiting_newcomers", ())}
        self.stocked_dispatches = {entry["resource"]: dict(entry) for entry in state.get("stocked_dispatches", ())}
        self.recent_dispatches = {int(actor): row for actor, row in state.get("recent_dispatches", {}).items()}
        self.rally_reviews = {int(ident): dict(entry) for ident, entry in state.get("rally_reviews", {}).items()}
        self.food_recovery = state.get("food_recovery")
        if self.food_recovery is not None:
            self.food_recovery = dict(self.food_recovery, redirected={
                int(ident): order for ident, order in self.food_recovery["redirected"].items()
            }, previous_sources={int(ident): source for ident, source in self.food_recovery.get("previous_sources", {}).items()})
        self.depleted_food_workers = {int(ident): dict(row)
                                      for ident, row in state.get("depleted_food_workers", {}).items()}
        self.wood_recheck = state.get("wood_recheck")
        if self.wood_recheck is not None:
            self.wood_recheck = dict(self.wood_recheck, workers={
                int(ident): row for ident, row in self.wood_recheck["workers"].items()
            })
        self.offered = []

    def state(self):
        """Take a journal checkpoint without keeping whole snapshots or prompts."""
        return dict(previous=self.previous, jobs=self.jobs, staffing_plan=self.staffing_plan,
                    interruptions=list(self.interruptions.values()),
                    blocked_attempts=[dict(actor=actor, **attempt) for actor, attempt in self.blocked_attempts.items()],
                    waiting_newcomers=list(self.waiting_newcomers.values()),
                    stocked_dispatches=list(self.stocked_dispatches.values()),
                    recent_dispatches=self.recent_dispatches, rally_reviews=self.rally_reviews,
                    food_recovery=self.food_recovery, wood_recheck=self.wood_recheck,
                    depleted_food_workers=self.depleted_food_workers)

    def update_targets(self, answer, turn):
        """A single shared plan, independent of action receipts and the three pending items."""
        if "staffing_targets" not in answer:
            for key in ("actions", "pending_items"):
                rows = answer.get(key)
                if isinstance(rows, list) and any(isinstance(row, dict) and "staffing_targets" in row for row in rows):
                    return dict(status="invalid", reason=f"{key} 内的 staffing_targets 未保存，分工目标请写在回复顶层。")
            return None
        targets = answer["staffing_targets"]
        if targets is not None and (
            not isinstance(targets, dict) or targets.keys() != SOURCES.keys()
            or any(type(count) is not int or count < 0 for count in targets.values())
        ):
            return dict(status="invalid", reason="staffing_targets 未保存。请在回复顶层用一个对象填写 food、wood、gold、stone"
                        " 四项的非负整数人数，或用 null 清除。")
        if targets == (self.staffing_plan or {}).get("targets"):
            return None
        self.staffing_plan = None if targets is None else dict(set_turn=turn, targets=dict(targets))
        return dict(status="applied", staffing_plan=self.staffing_plan)

    def acknowledge(self, notice_ids=None):
        """Record delivery after a valid final reply, or reapply a delivery during resume."""
        ids = set(self.offered if notice_ids is None else notice_ids)
        delivered = []
        for entry in (*self.interruptions.values(),
                      *self.waiting_newcomers.values(), *self.stocked_dispatches.values(),
                      *(entry for entry in self.rally_reviews.values() if "notice_id" in entry),
                      *(episode for episode in (self.food_recovery, self.wood_recheck) if episode)):
            if entry["notice_id"] in ids and not entry["delivered"]:
                entry["delivered"] = True
                delivered.append(entry["notice_id"])
        return sorted(delivered)

    def observe(self, snapshot, allocation, production, action_summary, *, turn, samples=(), jobs=None, rallies=(),
                foundations=()):
        """Reconcile staffing notices and unresolved work against fresh telemetry."""
        workers = snapshot.records("worker")
        worker_states = worker_jobs(snapshot, samples, {}) if jobs is None else jobs
        current_jobs = observed_jobs(allocation, worker_states)
        previous = self.previous
        self.observe_depleted_food_work(snapshot, samples, worker_states, current_jobs)
        intents = production.get("recent_training_intents", ())
        staffing = allocation["staffing"]
        self.previous = dict(game_s=snapshot.game_s, turn=turn, created=snapshot.created,
                             assigned_workers=assigned_workers(allocation), idle_ids=list(staffing["idle_ids"]),
                             worker_ids=list(workers), pending_births=staffing["pending_births_at_least"],
                             training_intents=intents)
        rally_checks = self.review_villager_rallies(snapshot, allocation, rallies, turn)
        if previous is None:
            self.jobs = current_jobs
            return {}

        former_food = {ident for ident, job in self.jobs.items() if job["resource"] == "food"}
        former_food.update(ident for ident, entry in self.interruptions.items() if entry["job"]["resource"] == "food")
        former_wood = {ident: job for ident, job in self.jobs.items() if job["resource"] == "wood"}
        self.observe_interruptions(previous["game_s"], snapshot, samples, current_jobs)
        self.observe_blocked_attempts(workers, action_summary, previous["turn"], turn)
        action_summary = action_summary[-6:]
        self.observe_newcomers(previous, snapshot, staffing, intents, workers)
        review = {}
        if losses := self.lost_jobs(snapshot, allocation):
            review["lost_jobs"] = losses
        if blocked := self.blocked_work(snapshot, allocation, worker_states, samples, previous["game_s"]):
            review["blocked_staffing"] = blocked
            review["available_villager_jobs"] = dict(
                villager_job_options(allocation),
                open_foundation_ids=[row["tag"] for row in foundations if not row["builder_ids"]],
            )
        if training := self.training_wait(staffing):
            review["training_wait"] = training
        if rally_checks:
            review["rally_recheck"] = rally_checks
        if dispatches := self.review_stocked_dispatches(snapshot, allocation, action_summary, previous["turn"], turn):
            review["stocked_dispatches"] = dispatches
        if recovery := self.review_food_recovery(
                snapshot, samples, allocation, action_summary, previous, turn, former_food, worker_states=worker_states):
            review["food_recovery"] = recovery
        if recheck := self.review_wood_recheck(snapshot, allocation, action_summary, previous["turn"], turn, former_wood):
            review["wood_recheck"] = recheck
        self.offered = [notice_id for section in review.values()
                        for row in (section if isinstance(section, list) else [section])
                        for notice_id in row.get("notice_ids", ())]
        return review

    def review_villager_rallies(self, snapshot, allocation, rallies, turn):
        """Watch for changed needs while a villager rally destination stays in effect."""
        centers = snapshot.records("town_center")
        self.rally_reviews = {ident: entry for ident, entry in self.rally_reviews.items() if ident in centers}
        if not rallies:
            return []
        shortages, coverage = staffing_resource_comparison(snapshot, allocation)
        notices = []
        for rally in rallies:
            assignment = rally.get("new_villager_assignment")
            if not assignment or assignment["action"] == "unknown":
                continue
            ident = rally["id"]
            if assignment["action"] != "gather":
                self.rally_reviews.pop(ident, None)
                continue
            target = rally["game_readback"][2]
            stock = assignment["resource"]
            gaps = sorted(shortages) if stock in coverage else []
            previous = self.rally_reviews.get(ident)
            if previous is None or target != previous["target"]:
                # A new setting reflects a choice based on the current needs.
                entry = dict(target=target, shortages=gaps)
            elif gaps != previous["shortages"]:
                entry = dict(target=target, shortages=gaps)
                if gaps:
                    entry.update(notice_id=f"rally:{turn}:{ident}", delivered=False)
            else:
                entry = previous
            self.rally_reviews[ident] = entry
            if (rally.get("accepted_pending_birth_at_least") or 0) > 0 and "notice_id" in entry and not entry["delivered"]:
                notices.append(dict(town_center=rally["tag"], rally_resource=stock, coverage=coverage[stock],
                                    shortages=[dict(resource=resource, stock=shortages[resource][0]["stock"],
                                                    shortfall=shortages[resource][1]) for resource in gaps],
                                    notice_ids=[entry["notice_id"]]))
        return notices

    def observe_depleted_food_work(self, snapshot, samples, worker_states, current_jobs):
        """Keep workers from an exhausted food source until a delivery or a non-food job is confirmed."""
        interrupted = {ident: entry["job"] for ident, entry in self.interruptions.items()}
        food_jobs = {(ident, job["previous_source"]): job["source_kind"]
                     for jobs in (interrupted, self.jobs, current_jobs) for ident, job in jobs.items()
                     if job["source_kind"] in FOOD_KINDS and job["previous_source"] is not None}
        if not (food_jobs or self.depleted_food_workers):
            return
        history = event_history(snapshot, samples, (self.previous or {}).get("game_s", snapshot.game_s))
        sources = {source: kind for (_, source), kind in food_jobs.items()}
        depleted = {}
        for sample in history:
            for source in sources.keys() & sample.entities.keys():
                row = sample.entities[source]
                if row["kind"] == sources[source] and row.get("food") == 0:
                    depleted.setdefault(source, sample.game_s)
        workers = snapshot.records("worker")
        for (ident, source), kind in food_jobs.items():
            if ident in workers and source in depleted:
                self.depleted_food_workers.setdefault(
                    ident, dict(source=f"{LABELS[kind]}{source}", source_id=source, game_s=depleted[source])
                )
        food_transfers = {}
        for ident, entry in list(self.depleted_food_workers.items()):
            if ident not in workers:
                del self.depleted_food_workers[ident]
                continue
            job = worker_states.get(ident, {})
            target, resource = job.get("source_id"), job.get("resource")
            if resource in (None, "food"):
                food_transfers.setdefault(entry["game_s"], {})[ident] = entry["source_id"]
                continue
            if target is None or target == entry["source_id"] or resource not in SOURCES:
                continue
            after_depletion = [sample for sample in history if sample.game_s >= entry["game_s"]]
            if harvest_evidence(dict(actors=[ident], target=target), after_depletion, known_targets={target: resource}):
                del self.depleted_food_workers[ident]
        for second, previous_sources in food_transfers.items():
            delivered = food_source_deliveries(event_history(snapshot, samples, second), previous_sources,
                                               previous_sources=previous_sources)
            for ident in delivered:
                del self.depleted_food_workers[ident]

    def food_recovery_options(self, allocation, targets, *, snapshot=None, worker_states=None):
        """Show current jobs and ways to revisit known berries without a current target."""
        episode = self.food_recovery
        berry_rechecks = [dict(dropoff_site_option(site), state=site["state"], current_remaining=None)
                          for site in allocation["resource_report"]["food"]["sites"]
                          if site.get("resource_kind") == "berries" and site.get("current_target_count") == 0
                          and (site.get("last_seen_remaining") or 0) > 0]
        transfers = self.depleted_food_workers if snapshot is not None else {}
        if episode is None and not (berry_rechecks or transfers):
            return None
        food = current_options(allocation, "food")
        staffing = allocation["staffing"]
        options = dict(food_workers=food["workers_now"], open_farms=staffing["open_farm_ids"],
                       current_food_targets=food["current_target_examples"], **farm_build_options(staffing))
        if options["open_farms"] and (episode is not None or transfers):
            options["farm_assignment_note"] = (
                "接手现成空田的木材开销为零，仍在耕作的农夫换田只改变田位，"
                "可以比较其他可调村民或新人接手能增加多少采食人手。"
            )
        if transfers:
            workers = observed_actor_jobs(sorted(transfers), snapshot, allocation, worker_states or {})
            for row in workers:
                ident = row["id"]
                row["depleted_source"] = transfers[ident]["source"]
                if carried := snapshot.entities.get(ident, {}).get("food", 0):
                    row["carried_food"] = carried
                interruption = self.interruptions.get(ident)
                if (row["job"] == "unknown" and interruption and interruption["last_seen_s"] == snapshot.game_s
                        and snapshot.game_s - interruption["stationary_since"] >= INTERRUPTION_GAME_SECONDS):
                    row["job"] = "awaiting_assignment"
            options["workers_from_depleted_food"] = workers
            budget = farm_construction(snapshot)
            options["farm_budget"] = dict(budget, wood_shortfall=max(0, budget["wood_cost"] - budget["wood"]))
        if berry_rechecks:
            options["berry_rechecks"] = berry_rechecks
        if episode is None:
            return options
        workers = {ident: row for ident, row in targets.items() if available_worker(row, reassign=True)}
        idle_ids = sorted(ident for ident, row in workers.items() if idle(row))
        former = sorted(workers.keys() & set(episode["former_food_workers"]))
        reassign = {}
        for ident in sorted(workers.keys() - set(idle_ids)):
            resource = self.jobs.get(ident, {}).get("resource")
            reassign.setdefault(resource or "unconfirmed", []).append(ident)
        berry_actions = [site["camera_action"] for site in berry_rechecks if "camera_action" in site]
        rechecks = [action for action in food["recheck_actions"] if action not in berry_actions]
        return dict(options, since_turn=episode["start_turn"], recheck_actions=rechecks, idle_worker_ids=idle_ids,
                    reassign_worker_ids=reassign, former_food_worker_ids=former)

    def review_wood_recheck(self, snapshot, allocation, action_summary, old_turn, turn, former_wood):
        wood = allocation["resources"].get("wood", {})
        episode = self.wood_recheck
        workers = snapshot.records("worker")
        if episode and episode["observed_no_wood"] and wood.get("worker_ids"):
            episode = self.wood_recheck = None
        if episode:
            cohort = {ident: row for ident, row in episode["workers"].items() if ident in workers
                      and (episode["observed_no_wood"] or row["turn"] >= turn - DISPATCH_REVIEW_TURNS)}
            if not cohort:
                episode = self.wood_recheck = None
            else:
                episode["workers"] = cohort
        for action_turn, stock, actors in accepted_dispatches(action_summary, old_turn, turn):
            if stock != "food":
                continue
            transferred = former_wood.keys() & workers.keys() & set(actors)
            if not transferred:
                continue
            if episode is None:
                episode = self.wood_recheck = dict(workers={}, observed_no_wood=False, delivered=False,
                                                 notice_id=f"wood-recheck:{action_turn}")
            for ident in transferred:
                episode["workers"][ident] = dict(turn=action_turn, source_id=former_wood[ident]["previous_source"])

        if not episode or not wood or wood["worker_ids"]:
            return None
        episode["observed_no_wood"] = True
        if episode["delivered"]:
            return None
        cohort = episode["workers"]
        latest_transfer = max(row["turn"] for row in cohort.values())
        collecting = [ident for ident, row in sorted(cohort.items()) if row["turn"] == latest_transfer
                      and self.jobs.get(ident, {}).get("resource") == "food" and workers[ident].get("food", 0) > 0]
        if collecting:
            episode["food_evidence"] = dict(game_s=snapshot.game_s, carrying_food_ids=collecting)
        if not episode.get("food_evidence"):
            return None
        old_sources = {row["source_id"] for row in cohort.values() if row["source_id"] is not None}
        sites = [site for site in allocation["resource_report"].get("wood", {}).get("sites", ())
                 if site["site"].startswith("forest-") and (site.get("build_anchor") or site.get("camera_action"))
                 and (site.get("known_resources") or 0) > 1
                 and all(site["site"] != f"forest-{ident}" and site.get("build_anchor") != f"W{ident}"
                         for ident in old_sources)]
        sites.sort(key=lambda site: (bool(site.get("build_anchor")), site["known_resources"]), reverse=True)
        if not sites:
            return None
        return dict(wood_workers_now=wood["workers"], previous_wood_source_ids=sorted(old_sources),
                    food_evidence=episode["food_evidence"], former_wood_workers=[
                        dict(actor=ident, **row, current_resource=self.jobs.get(ident, {}).get("resource"))
                        for ident, row in sorted(cohort.items())],
                    forest_options=[dict(dropoff_site_option(site), state=site.get("state")) for site in sites[:2]],
                    notice_ids=[episode["notice_id"]])

    def review_food_recovery(self, snapshot, samples, allocation, action_summary, previous, turn, former_food, *,
                             worker_states):
        options = current_options(allocation, "food")
        open_farms = allocation["staffing"].get("open_farm_ids", [])
        open_jobs = bool(open_farms or options["current_target_count"])
        finished = {ident for ident, row in snapshot.records("farm").items() if complete(row)}
        workers = snapshot.records("worker")
        waiting_food = {entry["actor"] for entry in self.interruptions.values()
                        if entry["job"]["resource"] == "food" and entry["last_seen_s"] == snapshot.game_s
                        and snapshot.game_s - entry["stationary_since"] >= INTERRUPTION_GAME_SECONDS}
        dispatches = accepted_dispatch_groups(action_summary, previous["turn"], turn)
        episode = self.food_recovery
        if episode is None:
            partial = options["workers_now"] > 0
            affected = sorted(waiting_food if partial else former_food.intersection(workers))
            redirected_from_food = not partial and any(
                other != "food" and other in SOURCES and self.jobs.get(ident, {}).get("resource") == other
                for (_, other), actors in dispatches.items() for ident in actors.intersection(affected)
            )
            if not affected or not (waiting_food or redirected_from_food) or open_farms or (partial and open_jobs):
                return None
            prior_sources = {actor: self.jobs.get(actor, {}).get("previous_source") for actor in affected}
            for actor in affected:
                if actor in self.interruptions:
                    prior_sources[actor] = self.interruptions[actor]["job"]["previous_source"]
                if actor in self.depleted_food_workers:
                    prior_sources[actor] = self.depleted_food_workers[actor]["source_id"]
            prior_sources = {actor: source for actor, source in prior_sources.items() if source is not None}
            episode = self.food_recovery = dict(
                start_turn=turn, phase="interrupted", delivered=False, notice_id=f"food-interruption:{turn}",
                started_game_s=previous["game_s"], previous_sources=prior_sources, partial=partial,
                former_food_workers=affected, baseline_farms=sorted(finished), redirected={})

        partial = episode.get("partial", False)
        if partial and episode["phase"] == "interrupted":
            episode["former_food_workers"] = sorted(waiting_food.union(episode["former_food_workers"]))
            for actor in waiting_food:
                source = self.interruptions[actor]["job"].get("previous_source")
                if source is not None:
                    episode["previous_sources"].setdefault(actor, source)
        redirected = episode["redirected"]
        affected_workers = workers.keys() & set(episode["former_food_workers"])
        if not affected_workers:
            self.food_recovery = None
            return None
        first_dispatch_turn = previous["turn"] if episode["start_turn"] == turn else episode["start_turn"]
        for (action_turn, stock), actors in dispatches.items():
            if stock not in SOURCES or stock == "food" or action_turn < first_dispatch_turn:
                continue
            for ident in sorted(actors.intersection(affected_workers)):
                if redirected.get(ident, {}).get("resource") == stock:
                    continue
                redirected[ident] = dict(resource=stock, turn=action_turn)
                if episode["phase"] == "interrupted":
                    episode.update(notice_id=f"food-redirect:{episode['start_turn']}:{action_turn}", delivered=False)

        previous_sources = episode["previous_sources"]
        if previous_sources:
            history = event_history(snapshot, samples, episode.get("started_game_s"))
            if food_delivered := food_source_deliveries(history, affected_workers & previous_sources.keys(),
                                                       previous_sources=previous_sources):
                redirected_jobs = observed_actor_jobs(sorted(redirected), snapshot, allocation, worker_states)
                for job in redirected_jobs:
                    job["accepted_temporary_assignment"] = dict(redirected[job["id"]])
                self.food_recovery = None
                return dict(phase="first_delivery_observed", since_turn=episode["start_turn"], notice_ids=[],
                            redirected_jobs=redirected_jobs,
                            first_delivery=min(food_delivered.values(), key=lambda row: (row["game_s"], row["worker_id"])))

        new_farms = finished.difference(episode["baseline_farms"])
        ready = open_jobs or (not partial and bool(new_farms))
        if partial and not ready and not redirected and not waiting_food.intersection(affected_workers):
            return None
        if not partial and not ready and options["workers_now"]:
            return None
        if ready and episode["phase"] == "interrupted":
            episode.update(phase="recheck", notice_id=f"food-recheck:{episode['start_turn']}", delivered=False)
        if episode["delivered"] or (episode["phase"] == "recheck" and not ready):
            return None
        return dict(
            phase=episode["phase"], since_turn=episode["start_turn"], partial=partial,
            former_food_workers=episode["former_food_workers"],
            redirected_workers=[dict(actor=ident, **order, current_resource=self.jobs.get(ident, {}).get("resource"))
                                for ident, order in sorted(redirected.items()) if ident in workers],
            open_farm_ids=open_farms, newly_completed_farm_ids=[f"P{ident}" for ident in sorted(new_farms)],
            farm_construction=farm_construction(snapshot),
            **({"owned_livestock_offered_for_move": sorted(snapshot.owned_livestock)}
               if not open_jobs and snapshot.owned_livestock else {}),
            notice_ids=[episode["notice_id"]], **options)

    def observe_interruptions(self, previous_s, snapshot, samples, current_jobs):
        jobs = dict(self.jobs)
        jobs.update((ident, entry["job"]) for ident, entry in self.interruptions.items())
        ticks = {}
        for sample in reversed(samples):
            if sample.game_s <= previous_s:
                break
            if sample.game_s < snapshot.game_s:
                ticks.setdefault(sample.game_s, sample)
        if snapshot.game_s > previous_s:
            ticks[snapshot.game_s] = snapshot
        last_s = previous_s
        for tick_s in sorted(ticks):
            tick = ticks[tick_s]
            gap = tick_s - last_s > MAX_SAMPLE_GAP_GAME_SECONDS
            for ident, old_job in list(jobs.items()):
                worker = tick.entities.get(ident)
                if worker is None:
                    # Missing observations break continuity. A later sample can still establish a new segment.
                    if ident in self.interruptions:
                        self.interruptions[ident]["last_seen_s"] = None
                    continue
                if not available_worker(worker, reassign=True):
                    jobs.pop(ident)
                elif job := visible_job(worker, tick.entities):
                    jobs[ident] = job
                if not without_job(worker):
                    self.interruptions.pop(ident, None)
                    continue
                position = list(worker["position"][:2])
                entry = self.interruptions.get(ident)
                if entry is None:
                    entry = dict(actor=ident, job=old_job, notice_id=f"loss:{tick_s}:{ident}", delivered=False,
                                 since=tick_s, stationary_since=tick_s, position=position, last_seen_s=tick_s)
                    self.interruptions[ident] = entry
                elif gap or entry["last_seen_s"] is None:
                    entry.update(since=tick_s, stationary_since=tick_s, position=position)
                elif dist(position, entry["position"]) >= STILL_TILES:
                    entry.update(stationary_since=tick_s, position=position)
                entry["last_seen_s"] = tick_s
            last_s = tick_s
        workers = snapshot.records("worker")
        self.interruptions = {ident: entry for ident, entry in self.interruptions.items()
                              if ident not in current_jobs and without_job(workers.get(ident))}
        self.jobs = current_jobs

    def lost_jobs(self, snapshot, allocation):
        groups = {}
        for ident, entry in sorted(self.interruptions.items()):
            if entry["last_seen_s"] != snapshot.game_s or snapshot.game_s - entry["since"] < INTERRUPTION_GAME_SECONDS:
                continue
            job = entry["job"]
            key = (job["resource"], job["previous_source"], job["source_kind"])
            groups.setdefault(key, []).append(entry)
        reviews = []
        for (stock, source_id, kind), entries in groups.items():
            pending = [entry for entry in entries if not entry["delivered"]]
            waiting = [entry["actor"] for entry in entries
                       if snapshot.game_s - entry["stationary_since"] >= INTERRUPTION_GAME_SECONDS]
            if not pending or not waiting:
                continue
            source = snapshot.entities.get(source_id, {})
            actors = [entry["actor"] for entry in pending]
            reviews.append(dict(resource=stock, previous_source=source_id, source_kind=kind,
                                observed_source_remaining=source.get(RESOURCE_QUANTITY.get(kind)), actors=actors,
                                waiting_for_assignment=[ident for ident in actors if ident in waiting],
                                work_state_unconfirmed=[ident for ident in actors if ident not in waiting],
                                notice_ids=[entry["notice_id"] for entry in pending],
                                **current_options(allocation, stock)))
        return reviews

    def observe_blocked_attempts(self, workers, action_summary, old_turn, turn):
        """Keep the latest attempted work that was rejected for each named villager."""
        for row in action_summary:
            if (row.get("action") not in WORK_ACTIONS or row.get("status") not in ("not_sent", "rejected")
                    or row.get("reason_code") == "gather_already_targeted"
                    or "farm_build_results" in row or not old_turn <= row.get("turn", -1) < turn):
                continue
            actors = row.get("actors") or (row.get("actor"),)
            if not isinstance(actors, (list, tuple)):
                continue
            attempt = {key: row[key] for key in ("action", "action_id", "turn", "game_s", "status", "reason_code",
                                                 "feedback", "building", "resource", "site", "target") if key in row}
            for actor in actors:
                if type(actor) is int and actor in workers:
                    self.blocked_attempts[actor] = attempt

    def blocked_work(self, snapshot, allocation, worker_states, samples, previous_s):
        if not self.blocked_attempts:
            return []
        history = event_history(snapshot, samples, 0)
        recent = [sample for sample in history if sample.game_s >= previous_s]
        groups = {}
        for job in observed_actor_jobs(sorted(self.blocked_attempts), snapshot, allocation, worker_states):
            if job["job"] == "not_observed":
                continue
            actor = job["id"]
            attempt = self.blocked_attempts[actor]
            after_failure = [sample for sample in recent if sample.game_s >= attempt.get("game_s", previous_s)]
            source = worker_states.get(actor, {})
            known_targets = {source["source_id"]: source["resource"]} if "source_id" in source else {}
            if (harvest_evidence(dict(actors=[actor]), after_failure, known_targets=known_targets)
                    or any(construction_advanced(actor, before, after) for before, after in
                           zip(after_failure, after_failure[1:]))):
                del self.blocked_attempts[actor]
                continue
            waited = waiting_game_seconds(actor, history)
            if waited is not None and job["job"] != "idle":
                job = dict(id=actor, job="awaiting_assignment", available_for_reassign=True, requires_reassign=True)
            key = (attempt["turn"], attempt.get("action_id"), attempt.get("reason_code"), attempt.get("feedback"))
            group = groups.setdefault(key, dict(attempt, actors=[], workers=[]))
            group["actors"].append(actor)
            group["workers"].append(dict(job, waiting_game_s=waited))
        return list(groups.values())

    def observe_newcomers(self, previous, snapshot, staffing, intents, workers):
        waiting = set(staffing["idle_ids"]) | set(staffing["stalled_ids"])
        self.waiting_newcomers = {ident: entry for ident, entry in self.waiting_newcomers.items() if ident in waiting}
        for entry in self.waiting_newcomers.values():
            if snapshot.game_s > entry["observed_s"]:
                entry["confirmed"] = True
        births = snapshot.created - previous["created"]
        arrived = workers.keys() - set(previous["worker_ids"])
        reasons = previous["training_intents"] if previous["pending_births"] else [
            row for row in intents if previous["game_s"] <= row["game_s"] < snapshot.game_s
            and (row["player_births_since_receipt"] or 0) > 0
        ]
        if births > 0 and len(arrived) == births and reasons:
            reason = {key: reasons[0][key] for key in ("game_s", "reason")}
            for ident in sorted(waiting & arrived):
                self.waiting_newcomers[ident] = dict(
                    actor=ident, reason=reason, observed_s=snapshot.game_s, confirmed=False,
                    notice_id=f"newcomer:{snapshot.game_s}:{ident}", delivered=False)

    def training_wait(self, staffing):
        waiting = sorted(ident for ident, entry in self.waiting_newcomers.items()
                         if entry["confirmed"] and not entry["delivered"])
        if not waiting:
            return None
        return dict(waiting_newcomers=waiting, recent_training_reason=self.waiting_newcomers[waiting[0]]["reason"],
                    pending_births_at_least=staffing["pending_births_at_least"],
                    centers_with_unknown_pending_births=staffing["centers_with_unknown_pending_births"],
                    notice_ids=[self.waiting_newcomers[ident]["notice_id"] for ident in waiting])

    def review_stocked_dispatches(self, snapshot, allocation, action_summary, old_turn, turn):
        # Keep the latest accepted assignment for each actor across several observations.
        self.recent_dispatches = {actor: row for actor, row in self.recent_dispatches.items()
                                  if row["turn"] >= turn - DISPATCH_REVIEW_TURNS}
        for action_turn, stock, actors in accepted_dispatches(
                action_summary, max(old_turn, turn - DISPATCH_REVIEW_TURNS), turn):
            if stock in SOURCES:
                for actor in actors:
                    self.recent_dispatches[actor] = dict(resource=stock, turn=action_turn)
        grouped = {}
        for actor, row in self.recent_dispatches.items():
            grouped.setdefault(row["resource"], {})[actor] = row["turn"]

        shortages, coverage = staffing_resource_comparison(snapshot, allocation)
        covered = {stock: facts for stock, facts in coverage.items() if stock in grouped}
        self.stocked_dispatches = {stock: entry for stock, entry in self.stocked_dispatches.items() if stock in covered}
        for stock in covered:
            orders = grouped[stock]
            cohort = sorted(orders)
            entry = self.stocked_dispatches.get(stock)
            if entry is None or orders.keys() - set(entry["actors"]):
                last_turn = max(orders.values())
                entry = dict(resource=stock, notice_id=f"stocked-dispatch:{last_turn}:{stock}", delivered=False)
            self.stocked_dispatches[stock] = dict(entry, actors=cohort, turn=max(orders.values()),
                                                 dispatch_turns=sorted(set(orders.values())))
        pending = [entry for entry in self.stocked_dispatches.values() if not entry["delivered"]]
        if not pending:
            return []
        gaps = shortage_options(allocation, shortages)
        if "food" in shortages:
            construction = farm_construction(snapshot)
            food = next(row for row in gaps if row["resource"] == "food")
            food["open_farm_ids"] = allocation["staffing"].get("open_farm_ids", [])
            if construction["can_attempt"]:
                food["farm_construction_option"] = {key: construction[key] for key in ("wood_cost", "dropoffs")}
        notices = []
        for entry in pending:
            stock = entry["resource"]
            work = allocation["resources"][stock]
            assigned = set(entry["actors"]) & set(work["worker_ids"])
            source_status = {state: sorted(assigned.intersection(actors))
                             for state, actors in work.get("worker_source_status", {}).items()
                             if assigned.intersection(actors)}
            notices.append(dict(resource=stock, turn=entry["turn"], actors=entry["actors"],
                                dispatch_turns=entry["dispatch_turns"], observed_resource_assignment_ids=sorted(assigned),
                                worker_source_status=source_status, coverage=covered[stock], workers_now=work["workers"],
                                shortages=gaps, notice_ids=[entry["notice_id"]]))
        return notices


def accepted_dispatch_groups(action_summary, old_turn, turn):
    groups = {}
    for action_turn, stock, actors in accepted_dispatches(action_summary, old_turn, turn):
        groups.setdefault((action_turn, stock), set()).update(actors)
    return groups


def accepted_dispatches(action_summary, old_turn, turn):
    for row in action_summary:
        if (row.get("action") not in ("gather", "assign_farm") or row.get("receipt_status") != "accepted"
                or not old_turn <= row.get("turn", -1) < turn):
            continue
        if row.get("queue") and (row.get("observed") or {}).get("state") != "target_observed":
            continue
        source = "farm" if row["action"] == "assign_farm" else row.get("resource")
        stock = STOCK_BY_SOURCE.get(source, source)
        actors = row.get("actors") or ([row["actor"]] if row.get("actor") is not None else [])
        yield row["turn"], stock, actors


def visible_job(worker, entities):
    for ident in (worker["target"], worker.get("secondary_target", -1)):
        kind = entities.get(ident, {}).get("kind")
        if stock := STOCK_BY_SOURCE.get(kind):
            return dict(resource=stock, previous_source=ident, source_kind=kind)
    return None


def observed_jobs(allocation, worker_states):
    """Use the workforce's resolved role. An exact source is optional."""
    jobs = {}
    for stock, row in allocation["resources"].items():
        for ident in row["worker_ids"]:
            state = worker_states.get(ident, {})
            jobs[ident] = dict(resource=stock, previous_source=state.get("source_id"), source_kind=state.get("kind"))
    return jobs


def without_job(worker):
    return (worker is not None and worker["target"] == -1 and available_worker(worker, reassign=True)
            and all(worker.get(resource, 0) == 0 for resource in SOURCES))


def waiting_game_seconds(actor, history):
    """Measure the current stationary, jobless span across contiguous samples."""
    current = history[-1]
    worker = current.entities[actor]
    if not (idle(worker) or without_job(worker)):
        return None
    since = current.game_s
    for sample in reversed(history[:-1]):
        prior = sample.entities.get(actor)
        if (since - sample.game_s > MAX_SAMPLE_GAP_GAME_SECONDS or prior is None
                or not (idle(prior) or without_job(prior))
                or dist(prior["position"][:2], worker["position"][:2]) >= STILL_TILES):
            break
        since = sample.game_s
    elapsed = current.game_s - since
    return elapsed if idle(worker) or elapsed >= INTERRUPTION_GAME_SECONDS else None


def construction_advanced(actor, before, after):
    """A builder's target may be set while still on the way to the foundation."""
    worker = after.entities.get(actor, {})
    previous_worker = before.entities.get(actor, {})
    target = worker.get("target")
    if (after.game_s - before.game_s > MAX_SAMPLE_GAP_GAME_SECONDS
            or not (constructing(previous_worker) and constructing(worker))
            or target != previous_worker.get("target")
            or dist(previous_worker["position"][:2], worker["position"][:2]) >= STILL_TILES):
        return False
    foundation = before.entities.get(target, {})
    building = after.entities.get(target, {})
    if not unfinished_building(foundation) or foundation["kind"] != building.get("kind"):
        return False
    x, y = map(floor, worker["position"][:2])
    gap, _ = footprint_relation((x, y, x + 1, y + 1), footprint_bounds(building["position"], building["kind"]))
    if gap:
        return False
    field = "build_points" if foundation.get("build_points") is not None else "hit_points"
    previous, current = foundation.get(field), building.get(field)
    return complete(building) or (previous is not None and current is not None and current > previous)
