"""Deployable history-based safety support for hybrid RL scheduling."""

from itertools import islice
from collections import deque

import numpy as np


class CausalArrivalRateEstimator:
    """Per-DNN EWMA arrival rates from already observed arrival events only."""

    def __init__(
        self,
        window_s=0.020,
        long_window_s=0.100,
        update_interval_s=0.020,
        ewma_alpha=0.20,
        cold_start_rps=300.0,
        rate_floor_rps=1.0,
        confidence_count_scale=8.0,
    ):
        self.window_s = float(window_s)
        self.long_window_s = float(long_window_s)
        self.update_interval_s = float(update_interval_s)
        self.ewma_alpha = float(ewma_alpha)
        self.cold_start_rps = float(cold_start_rps)
        self.rate_floor_rps = float(rate_floor_rps)
        self.confidence_count_scale = float(confidence_count_scale)
        if (
            self.window_s <= 0.0
            or self.long_window_s <= 0.0
            or self.update_interval_s <= 0.0
        ):
            raise ValueError("arrival-rate windows must be positive")
        if self.long_window_s < self.window_s:
            raise ValueError("long arrival-rate window must cover the short window")
        if not 0.0 < self.ewma_alpha <= 1.0:
            raise ValueError("arrival-rate EWMA alpha must be in (0, 1]")
        if self.cold_start_rps < 0.0 or self.rate_floor_rps < 0.0:
            raise ValueError("arrival-rate priors must be nonnegative")
        if self.confidence_count_scale <= 0.0:
            raise ValueError("arrival confidence count scale must be positive")

    def reset(self, env):
        self.n_models = int(env.n_models)
        self._rates = np.full(
            self.n_models, self.cold_start_rps, dtype=np.float64
        )
        self._events = deque()
        self._event_cursor = 0
        self._last_update_s = float(env.now_s)
        self._episode_start_s = float(env.now_s)
        self._long_counts = np.zeros(self.n_models, dtype=np.float64)
        self._long_rates = np.full(
            self.n_models, self.cold_start_rps, dtype=np.float64
        )
        self._rate_discrepancy = np.zeros(self.n_models, dtype=np.float64)
        self._confidence = np.zeros(self.n_models, dtype=np.float64)
        self._history = []
        self.update_count = 0
        self.observed_event_count = 0

    def _read_causal_events(self, env):
        accessor = getattr(env, "causal_arrival_events", None)
        if accessor is None:
            raise RuntimeError(
                "causal arrival estimator requires revealed arrival events"
            )
        try:
            events = accessor(self._event_cursor)
        except TypeError:
            events = accessor()[self._event_cursor :]
        for time_s, model in events:
            self._events.append((float(time_s), int(model)))
            self.observed_event_count += 1
        self._event_cursor += len(events)

    def sync(self, env):
        self._read_causal_events(env)
        now_s = float(env.now_s)
        if now_s - self._last_update_s + 1e-12 < self.update_interval_s:
            return self._rates.copy()
        short_cutoff = now_s - self.window_s
        long_cutoff = now_s - self.long_window_s
        while self._events and self._events[0][0] < long_cutoff - 1e-12:
            self._events.popleft()
        short_counts = np.zeros(self.n_models, dtype=np.float64)
        long_counts = np.zeros(self.n_models, dtype=np.float64)
        for event_time_s, model in self._events:
            long_counts[int(model)] += 1.0
            if event_time_s >= short_cutoff - 1e-12:
                short_counts[int(model)] += 1.0
        observed = short_counts / self.window_s
        elapsed_s = max(now_s - self._episode_start_s, self.update_interval_s)
        long_duration_s = min(self.long_window_s, elapsed_s)
        long_observed = long_counts / max(long_duration_s, 1e-12)
        alpha = self.ewma_alpha
        self._rates = (1.0 - alpha) * self._rates + alpha * observed
        self._rates = np.maximum(self._rates, self.rate_floor_rps)
        self._long_counts = long_counts
        self._long_rates = np.maximum(long_observed, self.rate_floor_rps)
        self._rate_discrepancy = observed - self._long_rates
        count_confidence = 1.0 - np.exp(
            -long_counts / self.confidence_count_scale
        )
        relative_gap = np.abs(self._rate_discrepancy) / np.maximum(
            self._long_rates, max(self.rate_floor_rps, 1.0)
        )
        agreement = np.exp(-relative_gap)
        self._confidence = np.clip(count_confidence * agreement, 0.0, 1.0)
        self._last_update_s = now_s
        self.update_count += 1
        self._history.append(
            {
                "time_s": now_s,
                "estimated_rates_rps": self._rates.copy(),
                "observed_window_rates_rps": observed.copy(),
                "long_window_counts": self._long_counts.copy(),
                "long_window_rates_rps": self._long_rates.copy(),
                "rate_discrepancy_rps": self._rate_discrepancy.copy(),
                "arrival_confidence": self._confidence.copy(),
            }
        )
        return self._rates.copy()

    def rates(self, env):
        return self.sync(env)

    def feature_snapshot(self):
        """Return deployable long-window evidence for the scheduler state."""

        return {
            "long_window_counts": self._long_counts.copy(),
            "long_window_rates_rps": self._long_rates.copy(),
            "rate_discrepancy_rps": self._rate_discrepancy.copy(),
            "arrival_confidence": self._confidence.copy(),
        }

    def diagnostics(self):
        return {
            "arrival_estimator_updates": int(self.update_count),
            "arrival_observed_events": int(self.observed_event_count),
            "arrival_rate_mean_rps": float(np.mean(self._rates)),
            "arrival_rate_min_rps": float(np.min(self._rates)),
            "arrival_rate_max_rps": float(np.max(self._rates)),
            "arrival_confidence_mean": float(np.mean(self._confidence)),
            "arrival_long_window_count_mean": float(np.mean(self._long_counts)),
        }

    def history(self):
        """Return copies of estimates for offline diagnostics only."""

        return tuple(
            {
                "time_s": float(row["time_s"]),
                "estimated_rates_rps": row["estimated_rates_rps"].copy(),
                "observed_window_rates_rps": row[
                    "observed_window_rates_rps"
                ].copy(),
                "long_window_counts": row["long_window_counts"].copy(),
                "long_window_rates_rps": row["long_window_rates_rps"].copy(),
                "rate_discrepancy_rps": row["rate_discrepancy_rps"].copy(),
                "arrival_confidence": row["arrival_confidence"].copy(),
            }
            for row in self._history
        )


class CausalWorkloadChangeDetector:
    """Debounced change detector using only fast/slow causal arrival estimates."""

    def __init__(
        self,
        threshold=0.18,
        persistence=2,
        cooldown_s=0.10,
        active_window_s=0.05,
        score_ewma_alpha=0.50,
    ):
        self.threshold = float(threshold)
        self.persistence = int(persistence)
        self.cooldown_s = float(cooldown_s)
        self.active_window_s = float(active_window_s)
        self.score_ewma_alpha = float(score_ewma_alpha)
        if self.threshold < 0.0:
            raise ValueError("change threshold must be nonnegative")
        if self.persistence <= 0:
            raise ValueError("change persistence must be positive")
        if self.cooldown_s < 0.0 or self.active_window_s < 0.0:
            raise ValueError("change detector times must be nonnegative")
        if not 0.0 < self.score_ewma_alpha <= 1.0:
            raise ValueError("change score EWMA alpha must be in (0, 1]")

    def reset(self, start_time_s=0.0):
        self.start_time_s = float(start_time_s)
        self.last_update_count = -1
        self.consecutive = 0
        self.score = 0.0
        self.raw_scores = []
        self.last_change_time_s = None
        self.detection_count = 0

    @staticmethod
    def _score(fast_rates, slow_rates, capacity_rps):
        fast = np.maximum(np.asarray(fast_rates, dtype=np.float64), 0.0)
        slow = np.maximum(np.asarray(slow_rates, dtype=np.float64), 0.0)
        if fast.shape != slow.shape or fast.ndim != 1:
            raise ValueError("fast and slow rates must have the same vector shape")
        capacity = max(float(capacity_rps), 1e-9)
        aggregate_shift = abs(float(fast.sum() - slow.sum())) / capacity
        fast_total = max(float(fast.sum()), 1e-9)
        slow_total = max(float(slow.sum()), 1e-9)
        mix_shift = 0.5 * float(
            np.abs(fast / fast_total - slow / slow_total).sum()
        )
        return float(aggregate_shift + mix_shift)

    def update(self, now_s, estimator, fast_rates_rps, capacity_rps):
        """Return a replay score, emitting only near a debounced change."""

        now_s = float(now_s)
        update_count = int(estimator.update_count)
        if update_count != self.last_update_count:
            features = estimator.feature_snapshot()
            raw = self._score(
                fast_rates_rps,
                features["long_window_rates_rps"],
                capacity_rps,
            )
            alpha = self.score_ewma_alpha
            self.score = (1.0 - alpha) * self.score + alpha * raw
            self.raw_scores.append(raw)
            self.last_update_count = update_count
            warmed_up = (
                now_s - self.start_time_s
                >= float(getattr(estimator, "long_window_s", 0.0))
            )
            if warmed_up and self.score >= self.threshold:
                self.consecutive += 1
            else:
                self.consecutive = 0
            cooldown_ok = (
                self.last_change_time_s is None
                or now_s - self.last_change_time_s >= self.cooldown_s
            )
            if self.consecutive >= self.persistence and cooldown_ok:
                self.last_change_time_s = now_s
                self.detection_count += 1
                self.consecutive = 0
        active = (
            self.last_change_time_s is not None
            and now_s - self.last_change_time_s <= self.active_window_s + 1e-12
        )
        return float(max(self.score, self.threshold) if active else 0.0)

    def diagnostics(self):
        return {
            "change_detection_count": int(self.detection_count),
            "change_detector_score_mean": float(np.mean(self.raw_scores))
            if self.raw_scores
            else 0.0,
            "change_detector_score_max": float(np.max(self.raw_scores))
            if self.raw_scores
            else 0.0,
        }


def reset_observation_history_after_change(
    observation,
    now_s,
    change_time_s,
    deadline_s,
):
    """Keep only completed-batch feedback observed after a detected change."""

    if change_time_s is None:
        return observation
    history = np.asarray(observation["history"], dtype=np.float32)
    length = int(observation["history_length"])
    if length <= 0:
        return observation
    elapsed = max(float(now_s) - float(change_time_s), 0.0)
    age_s = history[:length, 0].astype(np.float64) * (
        10.0 * max(float(deadline_s), 1e-9)
    )
    kept = history[:length][age_s <= elapsed + 1e-9]
    truncated = np.zeros_like(history)
    truncated[: len(kept)] = kept
    result = dict(observation)
    result["history"] = truncated
    result["history_length"] = int(len(kept))
    return result


def causal_scheduler_observation(env, estimator):
    """Build actor/critic state from the same causal rates used by the gate."""

    rates = estimator.rates(env)
    setter = getattr(env, "set_scheduler_arrival_rate_estimate", None)
    builder = getattr(env, "scheduler_observation", None)
    if setter is None or builder is None:
        raise RuntimeError("environment does not support causal observations")
    features = estimator.feature_snapshot()
    setter(
        rates,
        long_window_counts=features["long_window_counts"],
        rate_discrepancy_rps=features["rate_discrepancy_rps"],
        arrival_confidence=features["arrival_confidence"],
    )
    return builder(), rates


class HistoricalLatencyPredictor:
    """Conservative EWMA correction over isolated latency profiles.

    The predictor consumes completed-job feedback only. It never reads the
    simulator's hidden interference coefficient or future arrivals.
    """

    def __init__(
        self,
        feedback_rate=0.20,
        uncertainty_scale=1.0,
        prior_ratio=1.15,
        prior_std=0.15,
        ratio_clip=(0.75, 3.0),
    ):
        self.feedback_rate = float(feedback_rate)
        self.uncertainty_scale = float(uncertainty_scale)
        self.prior_ratio = float(prior_ratio)
        self.prior_std = float(prior_std)
        self.ratio_clip = tuple(float(value) for value in ratio_clip)
        if not 0.0 < self.feedback_rate <= 1.0:
            raise ValueError("feedback_rate must be in (0, 1]")
        if self.prior_std < 0.0 or self.ratio_clip[0] <= 0.0:
            raise ValueError("invalid latency predictor bounds")

    def reset(self, env):
        shape = (int(env.n_models), int(env.N))
        self._mean = np.full(shape, self.prior_ratio, dtype=np.float64)
        self._variance = np.full(shape, self.prior_std**2, dtype=np.float64)
        self._counts = np.zeros(shape, dtype=np.int64)
        self._feedback_cursor = 0
        self.safe_mask_calls = 0
        self.urgent_mask_calls = 0
        self.pressure_mask_calls = 0
        self.fallback_calls = 0

    def sync(self, env):
        trace = getattr(env, "_feedback_trace", [])
        rate = self.feedback_rate
        for row in trace[self._feedback_cursor :]:
            model = int(row["model_index"])
            server = int(row["server"])
            value = float(row["latency_ratio"])
            old_mean = float(self._mean[model, server])
            error = value - old_mean
            self._mean[model, server] = old_mean + rate * error
            self._variance[model, server] = (
                (1.0 - rate)
                * (self._variance[model, server] + rate * error * error)
            )
            self._counts[model, server] += 1
        self._feedback_cursor = len(trace)

    def correction_ratio(self, model, server):
        mean = float(self._mean[int(model), int(server)])
        std = float(np.sqrt(max(self._variance[int(model), int(server)], 0.0)))
        lower, upper = self.ratio_clip
        return float(
            np.clip(mean + self.uncertainty_scale * std, lower, upper)
        )

    def predict_runtime_s(self, env, model, server, batch_size):
        table = env.catalog.table(env.models[int(model)])
        isolated = float(
            table.latency_ms(env.providers[int(server)], int(batch_size)) / 1000.0
        )
        return isolated * self.correction_ratio(model, server)

    def diagnostics(self):
        return {
            "safety_mask_calls": int(self.safe_mask_calls),
            "urgent_mask_calls": int(self.urgent_mask_calls),
            "pressure_mask_calls": int(self.pressure_mask_calls),
            "safety_fallback_calls": int(self.fallback_calls),
            "predictor_feedback_count": int(self._counts.sum()),
            "mean_predicted_slowdown": float(np.mean(self._mean)),
        }


def _request_deadline_s(env, request_id):
    if hasattr(env, "deadline_s_for_request"):
        return float(env.deadline_s_for_request(int(request_id)))
    return float(env.deadline_s)


def history_safe_action_mask(
    env,
    observation,
    physical_mask,
    predictor,
    urgency_threshold=0.35,
    safety_margin=0.05,
    pressure_threshold=0.50,
    service_rate_fraction=0.80,
    arrival_rate_estimator=None,
):
    """Restrict urgent decisions using only observable history predictions."""

    predictor.sync(env)
    predictor.safe_mask_calls += 1
    physical = np.asarray(physical_mask, dtype=bool)
    if physical.shape != (int(env.action_dim),):
        raise ValueError("physical mask has the wrong action dimension")
    result = physical.copy()
    estimated_rates = (
        None
        if arrival_rate_estimator is None
        else arrival_rate_estimator.rates(env)
    )
    model_slacks = np.full(env.n_models, np.inf, dtype=np.float64)
    for model, queue in enumerate(env._pending):
        if not queue:
            continue
        request_id = int(queue[0])
        deadline = _request_deadline_s(env, request_id)
        remaining = (
            float(env._arrival_times[request_id]) + deadline - float(env.now_s)
        )
        model_slacks[model] = remaining / max(deadline, 1e-12)
    finite = np.isfinite(model_slacks)
    urgent = finite.any() and float(model_slacks[finite].min()) <= float(
        urgency_threshold
    )
    if not urgent:
        pressures = np.zeros(env.n_models, dtype=np.float64)
        for model, queue in enumerate(env._pending):
            deadline = (
                float(env.deadline_s_for_model(model))
                if hasattr(env, "deadline_s_for_model")
                else float(env.deadline_s)
            )
            expected = (
                max(float(estimated_rates[model]) * deadline, 1.0)
                if estimated_rates is not None
                else max(
                    float(env.arrival_rate_rps)
                    * float(env.model_mix[model])
                    * deadline,
                    1.0,
                )
            )
            pressures[model] = len(queue) / expected
        if float(pressures.max()) < float(pressure_threshold):
            return result
        predictor.pressure_mask_calls += 1
        pressure_model = int(np.argmax(pressures))
        candidates = []
        for action in np.flatnonzero(physical):
            model, server, batch_size = env.action_space.decode(int(action))
            if model is None or int(model) != pressure_model:
                continue
            dispatch_size = min(
                len(env._pending[int(model)]), int(batch_size)
            )
            runtime = predictor.predict_runtime_s(
                env, int(model), int(server), int(batch_size)
            )
            candidates.append(
                (
                    int(action),
                    float(dispatch_size / max(runtime, 1e-12)),
                )
            )
        if not candidates:
            return result
        best_rate = max(rate for _, rate in candidates)
        result.fill(False)
        for action, rate in candidates:
            if rate >= float(service_rate_fraction) * best_rate:
                result[action] = True
        return result

    predictor.urgent_mask_calls += 1
    urgent_model = int(np.argmin(model_slacks))
    candidates = []
    for action in np.flatnonzero(physical):
        model, server, batch_size = env.action_space.decode(int(action))
        if model is None or int(model) != urgent_model:
            continue
        queue = env._pending[int(model)]
        dispatch_size = min(len(queue), int(batch_size))
        request_ids = np.fromiter(
            islice(queue, dispatch_size), dtype=np.int64, count=dispatch_size
        )
        runtime = predictor.predict_runtime_s(
            env, int(model), int(server), int(batch_size)
        )
        completion = float(env.now_s) + runtime
        deadlines = np.asarray(
            [
                float(env._arrival_times[rid]) + _request_deadline_s(env, rid)
                for rid in request_ids
            ],
            dtype=np.float64,
        )
        normalized_lateness = np.maximum(completion - deadlines, 0.0) / np.maximum(
            np.asarray([_request_deadline_s(env, rid) for rid in request_ids]),
            1e-12,
        )
        safe = bool(
            np.all(
                completion
                <= deadlines
                - float(safety_margin)
                * np.asarray(
                    [_request_deadline_s(env, rid) for rid in request_ids]
                )
            )
        )
        candidates.append(
            {
                "action": int(action),
                "safe": safe,
                "dispatch_size": int(dispatch_size),
                "violations": int(np.count_nonzero(completion > deadlines)),
                "lateness": float(normalized_lateness.sum()),
                "runtime": float(runtime),
                "on_time_rate": float(
                    (dispatch_size - np.count_nonzero(completion > deadlines))
                    / max(runtime, 1e-12)
                ),
                "service_rate": float(dispatch_size / max(runtime, 1e-12)),
            }
        )

    if not candidates:
        return result
    safe_actions = [row["action"] for row in candidates if row["safe"]]
    result.fill(False)
    if safe_actions:
        result[safe_actions] = True
        return result

    predictor.fallback_calls += 1
    best_on_time_rate = max(row["on_time_rate"] for row in candidates)
    if best_on_time_rate > 0.0:
        pool = [
            row
            for row in candidates
            if row["on_time_rate"] >= 0.90 * best_on_time_rate
        ]
    else:
        best_service_rate = max(row["service_rate"] for row in candidates)
        pool = [
            row
            for row in candidates
            if row["service_rate"] >= 0.90 * best_service_rate
        ]
    for row in pool:
        result[row["action"]] = True
    return result
