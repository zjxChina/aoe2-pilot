"""Collect a single live campaign or skirmish and journal native action receipts."""

from dataclasses import asdict, replace
import json
import threading
import time

from ..xs.actions.action_feedback import ActionCheckError
from ..xs.bridge.xs_bridge import auto_scouting
from .commands import gameplay_action, receipt_from
from .observation import OBSERVE, object_type, snapshot_from
from .pipe import AgentBridge, BridgeError, MatchEnded, ObservationUnavailable, PipeError
from .view import Camera


TRANSIENT_OBSERVATION_ERRORS = {
    "observation_unavailable", "query_unavailable", "not_in_match", "session_expired", "invalid_session", "player_in_use",
}


class ControlCollector:
    def __init__(self, journal, *, bridge=None, camera=None, diagnostics=None):
        self.journal = journal
        self.bridge = bridge or AgentBridge()
        self.camera = camera or Camera()
        self.diagnostics = diagnostics
        self._lock = threading.Lock()
        self._changed = threading.Condition()
        self._stop = threading.Event()
        self._samples = []
        self._latest = None
        self._world = None
        self._view_request = 0
        self._error = None
        self._observation_error = None
        self._waiting = "AoE2Control Agent Bridge Player 1"
        self.match_result = None

    def __enter__(self):
        self._journal = self.journal.open("x", encoding="utf-8")
        self._worker = threading.Thread(target=self._collect, daemon=True)
        self._worker.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self._worker.join()
        try:
            self.bridge.close()
        except (BridgeError, PipeError):
            pass
        finally:
            self._journal.close()

    def samples(self):
        with self._changed:
            return self._history()

    def _history(self):
        extra = [self._latest] if self._latest is not None and self._latest is not self._samples[-1] else []
        return self._samples + extra

    def wait(self, predicate, *, timeout):
        deadline = time.monotonic() + timeout
        with self._changed:
            while True:
                for sample in reversed(self._history()):
                    if predicate(sample):
                        return sample
                if self._error is not None:
                    raise RuntimeError(f"AoE2Control observation failed: {self._error}") from self._error
                if self.match_result is not None:
                    raise MatchEnded("AoE2Control match ended")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if self._observation_error is not None:
                        raise self._observation_error
                    raise TimeoutError(f"No observation from {self._waiting}")
                self._changed.wait(remaining)

    def _publish(self, sample):
        with self._changed:
            previous = self._samples[-1] if self._samples else None
            if (previous is None or sample.game_s > previous.game_s or sample.view_request > previous.view_request
                    or sample.receipt is not None or sample.camera != previous.camera or sample.zoom != previous.zoom):
                self._journal.write(json.dumps(asdict(sample), ensure_ascii=False) + "\n")
                self._journal.flush()
                self._samples.append(sample)
            self._latest = sample
            self._changed.notify_all()

    def _record_result(self, status):
        result = status.get("last_result")
        if self._world is not None and result is not None and result["world"] == self._world:
            with self._changed:
                self.match_result = dict(status="victory" if result["won"] else "defeat",
                                         status_source="aoe2control", winner=result["winner"])
                self._changed.notify_all()
            raise MatchEnded("AoE2Control match ended")

    def _check_game_end(self, deadline):
        if (remaining := deadline - time.monotonic()) <= 0:
            return
        try:
            status = self.bridge.call("status", timeout=min(1, remaining))
        except (PipeError, BridgeError):
            return
        self._record_result(status)

    def _connect(self, deadline):
        if self.bridge.session is not None:
            return
        status = self.bridge.call("status", timeout=max(0, min(1, deadline - time.monotonic())))
        self._record_result(status)
        if self.match_result is not None:
            raise MatchEnded("AoE2Control match ended")
        if status["state"] == "multiplayer_refused":
            raise ValueError("AoE2Control refused the multiplayer match")
        if status["state"] != "ready":
            raise BridgeError("not_in_match", status["state"])
        if status["information_policy"] != "player_view":
            raise ValueError("Turn off Modules See Everything to use Agent Bridge player_view")
        opened = self.bridge.open(timeout=max(0, min(2, deadline - time.monotonic())))
        if opened["player_id"] != 1 or opened["information_policy"] != "player_view":
            raise ValueError("Expected Player 1's player_view session")

    def _observe(self, timeout, view_request):
        if self.match_result is not None:
            raise MatchEnded("AoE2Control match ended")
        stop = time.monotonic() + timeout
        try:
            self._connect(stop)
            raw = self.bridge.call("observe", OBSERVE, timeout=max(0, min(3, stop - time.monotonic())))
        except PipeError as error:
            raise ObservationUnavailable("agent_bridge", error) from error
        except BridgeError as error:
            if error.code in TRANSIENT_OBSERVATION_ERRORS:
                self._check_game_end(stop)
                if error.code in {"session_expired", "invalid_session"}:
                    self.bridge.session = None
                raise ObservationUnavailable("agent_bridge", error) from error
            raise
        if self._world is not None and raw["world"] != self._world:
            raise BridgeError("world_changed", "refusing to switch live matches")
        if raw["match"]["replay"] or raw["information_policy"] != "player_view" or raw["player"]["id"] != 1:
            raise BridgeError("unsupported_match", "expected the live Player 1 player_view")
        self._world = raw["world"]
        try:
            camera = self.camera.read(timeout=max(0, min(2, stop - time.monotonic())))
        except PipeError as error:
            self._check_game_end(stop)
            raise ObservationUnavailable("camera", error) from error
        return snapshot_from(raw, camera, view_request=view_request), raw

    def _read(self, timeout, *, view_request=0):
        previous = self._observation_error
        try:
            sample, raw = self._observe(timeout, view_request)
        except ObservationUnavailable as error:
            with self._changed:
                self._observation_error = error
            if self.diagnostics and (previous is None or (previous.channel, previous.code) != (error.channel, error.code)):
                self.diagnostics("backend_observation_interrupted", channel=error.channel, code=error.code, detail=str(error))
            raise
        if previous is not None:
            with self._changed:
                self._observation_error = None
            if self.diagnostics:
                self.diagnostics("backend_observation_recovered", channel=previous.channel, game_s=sample.game_s)
        return sample, raw

    def _collect(self):
        try:
            while not self._stop.is_set():
                with self._lock:
                    try:
                        sample, _ = self._read(4)
                    except ObservationUnavailable:
                        pass
                    else:
                        self._publish(sample)
                self._stop.wait(0.4)
        except MatchEnded:
            return
        except Exception as error:
            with self._changed:
                self._error = error
                self._changed.notify_all()

    def request_view(self, *, timeout, target=None):
        # A player-view observation already includes every current visible object.
        deadline = time.monotonic() + timeout
        with self._lock:
            if self._error is not None:
                raise RuntimeError(f"AoE2Control observation failed: {self._error}") from self._error
            self._view_request += 1
            last_game_s = self._latest.game_s if self._latest is not None else -1
            sample, _ = self._read_after(last_game_s, deadline, view_request=self._view_request)
            self._publish(sample)
            return sample

    def _read_after(self, game_s, deadline, *, view_request=0):
        # Consecutive Bridge observations can both fall within one integer game second.
        failure = self._observation_error
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                sample, raw = self._read(remaining, view_request=view_request)
            except ObservationUnavailable as error:
                failure = error
            else:
                if sample.game_s > game_s:
                    return sample, raw
                failure = None
            self._stop.wait(min(0.1, max(0, deadline - time.monotonic())))
        if failure is not None:
            raise failure
        raise ObservationUnavailable("game_clock", TimeoutError("game time did not advance"))

    def _before_action(self, observed, deadline):
        try:
            before, raw = self._read_after(observed.game_s, deadline)
        except ObservationUnavailable as error:
            reason = "game_clock_stalled" if error.channel == "game_clock" else "backend_observation_unavailable"
            raise ActionCheckError(reason, f"未取得本轮可用的游戏观察，指令未发送。{error}", stage="dispatch",
                                   details=dict(channel=error.channel, error=error.code)) from error
        except (PipeError, BridgeError, MatchEnded, RuntimeError) as error:
            raise ActionCheckError("backend_observation_unavailable", str(error), stage="dispatch") from error
        if (before.camera, before.zoom) != (observed.camera, observed.zoom):
            raise ActionCheckError("view_changed", "镜头已变化，请根据新画面重新决定。", stage="dispatch")
        return before, raw

    def _act(self, decision, raw, timeout):
        command = gameplay_action(decision, raw)
        try:
            response = self.bridge.call("act", {"world": raw["world"], "actions": [command]}, timeout=timeout)
        except BridgeError as error:
            return dict(status="rejected", stage="bridge", reason=error.code)
        results = response.get("results", ())
        if (len(results) != 1 or not isinstance(results[0], dict)
                or results[0].get("status") not in {"executed", "rejected"}):
            raise PipeError("AoE2Control Agent Bridge", "action outcome is unconfirmed", may_have_sent=True)
        return results[0]

    def send_action(self, sequence, verb, decision, observed, *, timeout):
        deadline = time.monotonic() + timeout
        with self._lock:
            before, raw = self._before_action(observed, deadline)
            action = decision["action"]
            if action == "gather" and decision["target"] not in before.entities:
                raise ActionCheckError("target_unavailable", "所选资源在最新游戏观察里已不可用。", stage="dispatch")
            remaining = max(0, deadline - time.monotonic())
            if action == "camera":
                x, y = decision["point"]
                if not (0 <= x < raw["match"]["map_width"] and 0 <= y < raw["match"]["map_height"]):
                    raise ActionCheckError("point_outside_map", "镜头目标在地图外，指令未发送。", stage="dispatch")
                accepted = self.camera.move(decision["point"], timeout=min(2, remaining))
                reply = dict(status="executed" if accepted else "rejected")
            else:
                reply = self._act(decision, raw, remaining)
            receipt = receipt_from(reply, decision, before, sequence, verb)
            try:
                after, _ = self._read(max(0, deadline - time.monotonic()))
            except (TimeoutError, PipeError, BridgeError, MatchEnded, RuntimeError):
                return replace(before, receipt=receipt)
            if training := receipt.get("training_queue"):
                training["pending_after"] = after.queued_units.get(training["item"])
            sample = replace(after, receipt=receipt)
            self._publish(sample)
            return sample

    def auto_scout(self, target, *, timeout):
        with self._lock:
            try:
                snapshot, raw = self._read(timeout)
            except ObservationUnavailable as error:
                return dict(status="not_sent", reason="backend_observation_unavailable", detail=str(error))
            scout = snapshot.records("scout").get(target)
            if scout is None:
                return dict(status="not_sent", reason="scout_unavailable")
            if auto_scouting(scout):
                return dict(status="already_active", reason="already_active")
            try:
                reply = self._act(dict(action="auto_scout", target=target), raw, timeout)
            except PipeError as error:
                return dict(status="sent_unconfirmed" if error.may_have_sent else "not_sent", reason=str(error))
        if reply["status"] != "executed":
            return dict(status="not_sent", reason=reply.get("reason"))
        try:
            proof = self.wait(lambda frame: target in frame.records("scout")
                              and auto_scouting(frame.records("scout")[target]), timeout=timeout)
        except (TimeoutError, RuntimeError):
            return dict(status="sent_unconfirmed", reason="auto_scout_state_unconfirmed")
        return dict(status="confirmed", game_s=proof.game_s, reason="auto_scout_observed")

    def cancel_villager(self, target, observed, *, timeout):
        deadline = time.monotonic() + timeout
        try:
            self.wait(lambda sample: sample.game_s > observed.game_s, timeout=min(timeout, 2))
            with self._lock:
                before, raw = self._before_action(observed, deadline)
                center = before.records("town_center").get(target, {})
                unit = object_type(raw, 83) or {}
                if (center.get("train_count") != 1
                        or unit.get("count_with_queued", 0) <= unit.get("count", 0)):
                    return dict(status="not_sent", reason="villager_queue_unconfirmed")
                reply = self._act(dict(action="cancel_villager", target=target), raw,
                                  max(0, deadline - time.monotonic()))
        except PipeError as error:
            return dict(status="sent_unconfirmed" if error.may_have_sent else "not_sent",
                        reason="backend_receipt_unknown" if error.may_have_sent else "backend_unavailable")
        except (TimeoutError, RuntimeError, ActionCheckError):
            return dict(status="not_sent", reason="villager_queue_unconfirmed")
        if reply["status"] != "executed":
            return dict(status="not_sent", reason=reply.get("reason") or "cancel_rejected")
        try:
            proof = self.wait(lambda sample: sample.game_s >= before.game_s and sample.created == before.created
                              and sample.records("town_center").get(target, {}).get("train_count") == 0
                              and sample.food > before.food, timeout=max(0, deadline - time.monotonic()))
        except (TimeoutError, RuntimeError):
            return dict(status="sent_unconfirmed", reason="cancel_effect_unconfirmed")
        return dict(status="confirmed", game_s=proof.game_s, reason="cancel_observed")
