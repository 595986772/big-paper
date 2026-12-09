"""History-conditioned masked discrete SAC for non-stationary scheduling."""

import copy

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from collab_batching.masked_discrete_sac import (
    ReplayBuffer,
    SACStats,
    masked_policy,
    risk_scaled_entropy,
)


def normalized_q_improvement_policy(q_values, masks, temperature=1.0):
    """Turn critic scores into a scale-stable policy-improvement target."""

    temperature = float(temperature)
    if temperature <= 0.0:
        raise ValueError("Q-policy temperature must be positive")
    masks = masks.to(dtype=torch.bool)
    if q_values.shape != masks.shape:
        raise ValueError("Q values and masks must have matching shapes")
    if not torch.all(masks.any(dim=-1)):
        raise ValueError("every Q-policy row needs at least one valid action")
    valid = masks.to(dtype=q_values.dtype)
    counts = valid.sum(dim=-1, keepdim=True).clamp_min(1.0)
    mean = (q_values * valid).sum(dim=-1, keepdim=True) / counts
    centered = (q_values - mean) * valid
    variance = centered.pow(2).sum(dim=-1, keepdim=True) / counts
    normalized = centered / torch.sqrt(variance + 1e-6)
    logits = (normalized / temperature).masked_fill(~masks, -1e9)
    return torch.softmax(logits, dim=-1) * valid


def pressure_aware_kl_scale(
    queue_pressure,
    low_pressure=0.8,
    high_pressure=1.2,
    minimum_scale=0.05,
):
    """Preserve the reference policy unless observable queues are overloaded."""

    low_pressure = float(low_pressure)
    high_pressure = float(high_pressure)
    minimum_scale = float(minimum_scale)
    if low_pressure < 0.0 or high_pressure <= low_pressure:
        raise ValueError("KL pressure bounds must satisfy 0 <= low < high")
    if not 0.0 <= minimum_scale <= 1.0:
        raise ValueError("minimum KL scale must be in [0, 1]")
    position = (
        (queue_pressure - low_pressure) / (high_pressure - low_pressure)
    ).clamp(0.0, 1.0)
    smooth = position.pow(2) * (3.0 - 2.0 * position)
    return 1.0 - (1.0 - minimum_scale) * smooth


class HistoryReplayBuffer(ReplayBuffer):
    def __init__(
        self,
        state_dim,
        action_dim,
        history_length,
        history_dim,
        capacity=250_000,
        seed=0,
        sla_vector_dim=0,
    ):
        super().__init__(
            state_dim,
            action_dim,
            capacity=capacity,
            seed=seed,
            sla_vector_dim=sla_vector_dim,
        )
        self.history_length = int(history_length)
        self.history_dim = int(history_dim)
        shape = (self.capacity, self.history_length, self.history_dim)
        self.histories = np.zeros(shape, dtype=np.float32)
        self.next_histories = np.zeros(shape, dtype=np.float32)
        self.history_lengths = np.zeros(self.capacity, dtype=np.int16)
        self.next_history_lengths = np.zeros(self.capacity, dtype=np.int16)

    def add(
        self,
        state,
        mask,
        action,
        reward,
        next_state,
        next_mask,
        done,
        history,
        history_length,
        next_history,
        next_history_length,
        **kwargs,
    ):
        index = self.position
        self.histories[index] = np.asarray(history, dtype=np.float32)
        self.next_histories[index] = np.asarray(next_history, dtype=np.float32)
        self.history_lengths[index] = int(history_length)
        self.next_history_lengths[index] = int(next_history_length)
        return super().add(
            state,
            mask,
            action,
            reward,
            next_state,
            next_mask,
            done,
            **kwargs,
        )

    def _batch(self, index):
        batch = super()._batch(index)
        batch.update(
            {
                "histories": self.histories[index],
                "history_lengths": self.history_lengths[index],
                "next_histories": self.next_histories[index],
                "next_history_lengths": self.next_history_lengths[index],
            }
        )
        return batch

    def sample_pressure_batch_mixture(
        self,
        batch_size,
        action_batch_sizes,
        uniform_fraction=0.40,
        high_pressure_fraction=0.25,
        large_batch_fraction=0.20,
        recovery_fraction=0.15,
        pressure_threshold=0.8,
        large_batch_threshold=4,
        recovery_min_drop=0.05,
    ):
        """Stratify observed replay without inserting or labelling actions."""

        batch_size = int(batch_size)
        if self.size < batch_size:
            raise ValueError("not enough replay samples")
        fractions = np.asarray(
            [
                uniform_fraction,
                high_pressure_fraction,
                large_batch_fraction,
                recovery_fraction,
            ],
            dtype=np.float64,
        )
        if np.any(fractions < 0.0) or not np.isclose(fractions.sum(), 1.0):
            raise ValueError("pressure/batch replay fractions must sum to one")
        action_batch_sizes = np.asarray(action_batch_sizes, dtype=np.int64)
        if action_batch_sizes.shape != (self.action_dim,):
            raise ValueError("action_batch_sizes must align with action_dim")
        all_index = np.arange(self.size, dtype=np.int64)
        observed_batches = action_batch_sizes[self.actions[: self.size]]
        high_pressure = np.flatnonzero(
            (self.queue_pressures[: self.size] >= float(pressure_threshold))
            | (self.next_queue_pressures[: self.size] >= float(pressure_threshold))
        )
        large_batch = np.flatnonzero(
            observed_batches >= int(large_batch_threshold)
        )
        recovery = np.flatnonzero(
            (self.queue_pressures[: self.size] >= float(pressure_threshold))
            & (self.queue_deltas[: self.size] <= -float(recovery_min_drop))
        )
        counts = np.floor(fractions * batch_size).astype(int)
        counts[0] += batch_size - int(counts.sum())

        def draw(pool, count):
            source = pool if len(pool) else all_index
            return self.rng.choice(source, size=int(count), replace=True)

        index = np.concatenate(
            [
                draw(all_index, counts[0]),
                draw(high_pressure, counts[1]),
                draw(large_batch, counts[2]),
                draw(recovery, counts[3]),
            ]
        )
        self.rng.shuffle(index)
        return self._batch(index)

    def sample_scenario_balanced(self, batch_size):
        """Sample equally from every observed scenario in the replay buffer."""

        batch_size = int(batch_size)
        if self.size < batch_size:
            raise ValueError("not enough replay samples")
        scenario_ids = self.scenario_ids[: self.size]
        observed = np.unique(scenario_ids[scenario_ids >= 0])
        if not len(observed):
            raise ValueError("scenario-balanced replay needs valid scenario ids")
        counts = np.full(len(observed), batch_size // len(observed), dtype=np.int64)
        counts[: batch_size % len(observed)] += 1
        sampled = []
        for scenario_id, count in zip(observed, counts):
            pool = np.flatnonzero(scenario_ids == int(scenario_id))
            sampled.append(self.rng.choice(pool, size=int(count), replace=True))
        index = np.concatenate(sampled)
        self.rng.shuffle(index)
        return self._batch(index)

    def sample_scenario_tail_balanced(
        self,
        batch_size,
        tail_fraction=0.25,
        tail_min_cost=0.005,
        tail_pressure_min=0.0,
    ):
        """Balance scenarios while revisiting rare delayed blocking transitions."""

        batch_size = int(batch_size)
        tail_fraction = float(tail_fraction)
        tail_min_cost = float(tail_min_cost)
        tail_pressure_min = float(tail_pressure_min)
        if self.size < batch_size:
            raise ValueError("not enough replay samples")
        if not 0.0 <= tail_fraction <= 1.0:
            raise ValueError("tail replay fraction must be in [0, 1]")
        if tail_min_cost < 0.0:
            raise ValueError("tail replay minimum cost must be nonnegative")
        if tail_pressure_min < 0.0:
            raise ValueError("tail replay pressure threshold must be nonnegative")
        scenario_ids = self.scenario_ids[: self.size]
        observed = np.unique(scenario_ids[scenario_ids >= 0])
        if not len(observed):
            raise ValueError("scenario-tail replay needs valid scenario ids")
        counts = np.full(len(observed), batch_size // len(observed), dtype=np.int64)
        counts[: batch_size % len(observed)] += 1
        sampled = []
        delayed_costs = self.delayed_stability_costs[: self.size]
        observed_pressure = np.maximum(
            self.queue_pressures[: self.size],
            self.next_queue_pressures[: self.size],
        )
        for scenario_id, count in zip(observed, counts):
            pool = np.flatnonzero(scenario_ids == int(scenario_id))
            tail_pool = pool[
                (delayed_costs[pool] >= tail_min_cost)
                & (observed_pressure[pool] >= tail_pressure_min)
            ]
            tail_count = int(round(int(count) * tail_fraction)) if len(tail_pool) else 0
            uniform_count = int(count) - tail_count
            parts = []
            if uniform_count:
                parts.append(
                    self.rng.choice(pool, size=uniform_count, replace=True)
                )
            if tail_count:
                parts.append(
                    self.rng.choice(tail_pool, size=tail_count, replace=True)
                )
            sampled.append(np.concatenate(parts))
        index = np.concatenate(sampled)
        self.rng.shuffle(index)
        return self._batch(index)

    def sample_scenario_pressure_tail_balanced(
        self,
        batch_size,
        max_tail_fraction=0.25,
        tail_min_cost=0.005,
        pressure_low=0.65,
        pressure_high=0.95,
    ):
        """Continuously increase tail replay only in observed overload states."""

        batch_size = int(batch_size)
        max_tail_fraction = float(max_tail_fraction)
        tail_min_cost = float(tail_min_cost)
        pressure_low = float(pressure_low)
        pressure_high = float(pressure_high)
        if self.size < batch_size:
            raise ValueError("not enough replay samples")
        if not 0.0 <= max_tail_fraction <= 1.0:
            raise ValueError("maximum tail replay fraction must be in [0, 1]")
        if tail_min_cost < 0.0:
            raise ValueError("tail replay minimum cost must be nonnegative")
        if pressure_low < 0.0 or pressure_high <= pressure_low:
            raise ValueError("tail replay pressure bounds must satisfy 0 <= low < high")
        scenario_ids = self.scenario_ids[: self.size]
        observed = np.unique(scenario_ids[scenario_ids >= 0])
        if not len(observed):
            raise ValueError("scenario-pressure-tail replay needs valid scenario ids")
        counts = np.full(len(observed), batch_size // len(observed), dtype=np.int64)
        counts[: batch_size % len(observed)] += 1
        delayed_costs = self.delayed_stability_costs[: self.size]
        pressure = np.maximum(
            self.queue_pressures[: self.size],
            self.next_queue_pressures[: self.size],
        )
        position = np.clip(
            (pressure - pressure_low) / (pressure_high - pressure_low),
            0.0,
            1.0,
        )
        pressure_gate = position**2 * (3.0 - 2.0 * position)
        sampled = []
        for scenario_id, count in zip(observed, counts):
            pool = np.flatnonzero(scenario_ids == int(scenario_id))
            tail_pool = pool[
                (delayed_costs[pool] >= tail_min_cost)
                & (pressure_gate[pool] > 0.0)
            ]
            if len(tail_pool):
                weights = delayed_costs[tail_pool] * pressure_gate[tail_pool]
                strength = float(
                    np.average(pressure_gate[tail_pool], weights=delayed_costs[tail_pool])
                )
                tail_count = int(
                    round(int(count) * max_tail_fraction * strength)
                )
                probabilities = weights / weights.sum()
            else:
                tail_count = 0
                probabilities = None
            uniform_count = int(count) - tail_count
            parts = []
            if uniform_count:
                parts.append(
                    self.rng.choice(pool, size=uniform_count, replace=True)
                )
            if tail_count:
                parts.append(
                    self.rng.choice(
                        tail_pool,
                        size=tail_count,
                        replace=True,
                        p=probabilities,
                    )
                )
            sampled.append(np.concatenate(parts))
        index = np.concatenate(sampled)
        self.rng.shuffle(index)
        return self._batch(index)

    def sample_scenario_change_balanced(
        self,
        batch_size,
        change_fraction=0.30,
        change_min_score=0.15,
    ):
        """Balance scenarios while revisiting causally detected transitions."""

        batch_size = int(batch_size)
        change_fraction = float(change_fraction)
        change_min_score = float(change_min_score)
        if self.size < batch_size:
            raise ValueError("not enough replay samples")
        if not 0.0 <= change_fraction <= 1.0:
            raise ValueError("change replay fraction must be in [0, 1]")
        if change_min_score < 0.0:
            raise ValueError("change replay threshold must be nonnegative")
        scenario_ids = self.scenario_ids[: self.size]
        observed = np.unique(scenario_ids[scenario_ids >= 0])
        if not len(observed):
            raise ValueError("scenario-change replay needs valid scenario ids")
        counts = np.full(len(observed), batch_size // len(observed), dtype=np.int64)
        counts[: batch_size % len(observed)] += 1
        sampled = []
        for scenario_id, count in zip(observed, counts):
            pool = np.flatnonzero(scenario_ids == int(scenario_id))
            change_pool = pool[
                self.change_scores[pool] >= change_min_score
            ]
            change_count = (
                int(round(int(count) * change_fraction))
                if len(change_pool)
                else 0
            )
            uniform_count = int(count) - change_count
            parts = []
            if uniform_count:
                parts.append(
                    self.rng.choice(pool, size=uniform_count, replace=True)
                )
            if change_count:
                weights = self.change_scores[change_pool].astype(np.float64)
                weight_sum = float(weights.sum())
                probabilities = (
                    weights / weight_sum
                    if weight_sum > 0.0
                    else np.full(len(weights), 1.0 / len(weights))
                )
                parts.append(
                    self.rng.choice(
                        change_pool,
                        size=change_count,
                        replace=True,
                        p=probabilities,
                    )
                )
            sampled.append(np.concatenate(parts))
        index = np.concatenate(sampled)
        self.rng.shuffle(index)
        return self._batch(index)

    def sample_scenario_change_pressure_tail_balanced(
        self,
        batch_size,
        change_fraction=0.30,
        change_min_score=0.15,
        max_tail_fraction=0.25,
        tail_min_cost=0.005,
        pressure_low=0.65,
        pressure_high=0.95,
    ):
        """Balance scenarios and combine change-focused and tail replay."""

        batch_size = int(batch_size)
        change_fraction = float(change_fraction)
        change_min_score = float(change_min_score)
        max_tail_fraction = float(max_tail_fraction)
        tail_min_cost = float(tail_min_cost)
        pressure_low = float(pressure_low)
        pressure_high = float(pressure_high)
        if not 0.0 <= change_fraction <= 1.0:
            raise ValueError("change replay fraction must be in [0, 1]")
        if not 0.0 <= max_tail_fraction <= 1.0 - change_fraction:
            raise ValueError(
                "tail replay fraction must fit after the change fraction"
            )
        if self.size < batch_size:
            raise ValueError("not enough replay samples")
        if change_min_score < 0.0:
            raise ValueError("change replay threshold must be nonnegative")
        if tail_min_cost < 0.0:
            raise ValueError("tail replay minimum cost must be nonnegative")
        if pressure_low < 0.0 or pressure_high <= pressure_low:
            raise ValueError("tail replay pressure bounds must satisfy 0 <= low < high")
        scenario_ids = self.scenario_ids[: self.size]
        observed = np.unique(scenario_ids[scenario_ids >= 0])
        if not len(observed):
            raise ValueError("change-tail replay needs valid scenario ids")
        counts = np.full(len(observed), batch_size // len(observed), dtype=np.int64)
        counts[: batch_size % len(observed)] += 1
        pressure = np.maximum(
            self.queue_pressures[: self.size],
            self.next_queue_pressures[: self.size],
        )
        position = np.clip(
            (pressure - pressure_low) / (pressure_high - pressure_low),
            0.0,
            1.0,
        )
        pressure_gate = position**2 * (3.0 - 2.0 * position)
        sampled = []
        for scenario_id, count in zip(observed, counts):
            pool = np.flatnonzero(scenario_ids == int(scenario_id))
            change_pool = pool[
                self.change_scores[pool] >= change_min_score
            ]
            change_count = (
                int(round(int(count) * change_fraction))
                if len(change_pool)
                else 0
            )
            tail_pool = pool[
                (self.delayed_stability_costs[pool] >= tail_min_cost)
                & (pressure_gate[pool] > 0.0)
            ]
            if len(tail_pool):
                tail_weights = (
                    self.delayed_stability_costs[tail_pool]
                    * pressure_gate[tail_pool]
                ).astype(np.float64)
                strength = float(
                    np.average(
                        pressure_gate[tail_pool],
                        weights=self.delayed_stability_costs[tail_pool],
                    )
                )
                tail_count = int(
                    round(int(count) * max_tail_fraction * strength)
                )
            else:
                tail_weights = None
                tail_count = 0
            uniform_count = int(count) - change_count - tail_count
            parts = []
            if uniform_count:
                parts.append(
                    self.rng.choice(pool, size=uniform_count, replace=True)
                )
            if change_count:
                weights = self.change_scores[change_pool].astype(np.float64)
                weight_sum = float(weights.sum())
                probabilities = (
                    weights / weight_sum
                    if weight_sum > 0.0
                    else np.full(len(weights), 1.0 / len(weights))
                )
                parts.append(
                    self.rng.choice(
                        change_pool,
                        size=change_count,
                        replace=True,
                        p=probabilities,
                    )
                )
            if tail_count:
                tail_weight_sum = float(tail_weights.sum())
                probabilities = (
                    tail_weights / tail_weight_sum
                    if tail_weight_sum > 0.0
                    else np.full(len(tail_weights), 1.0 / len(tail_weights))
                )
                parts.append(
                    self.rng.choice(
                        tail_pool,
                        size=tail_count,
                        replace=True,
                        p=probabilities,
                    )
                )
            sampled.append(np.concatenate(parts))
        index = np.concatenate(sampled)
        self.rng.shuffle(index)
        return self._batch(index)


class HistoryEncoder(nn.Module):
    """Encode the same observable history with GRU, summary, or no memory."""

    def __init__(self, history_dim, hidden=64, mode="gru"):
        super().__init__()
        self.history_dim = int(history_dim)
        self.hidden = int(hidden)
        self.mode = str(mode).strip().lower()
        if self.mode == "gru":
            self.gru = nn.GRU(self.history_dim, self.hidden, batch_first=True)
        elif self.mode == "summary":
            self.summary = nn.Sequential(
                nn.Linear(2 * self.history_dim, self.hidden),
                nn.LayerNorm(self.hidden),
                nn.ReLU(),
                nn.Linear(self.hidden, self.hidden),
                nn.ReLU(),
            )
        elif self.mode == "none":
            self.register_buffer("zero", torch.zeros(1, self.hidden))
        else:
            raise ValueError("history mode must be gru, summary, or none")

    def forward(self, histories, lengths):
        batch_size, steps, _ = histories.shape
        lengths = lengths.to(dtype=torch.long).clamp(min=0, max=steps)
        if self.mode == "none":
            return self.zero.expand(batch_size, -1)
        positions = torch.arange(steps, device=histories.device)[None, :]
        valid = positions < lengths[:, None]
        if self.mode == "summary":
            denominator = lengths.clamp_min(1).to(histories.dtype)[:, None]
            mean = (histories * valid[:, :, None]).sum(dim=1) / denominator
            last_index = (lengths - 1).clamp_min(0)
            last = histories[torch.arange(batch_size, device=histories.device), last_index]
            last = last * (lengths > 0).to(histories.dtype)[:, None]
            return self.summary(torch.cat([mean, last], dim=-1))
        outputs, _ = self.gru(histories)
        last_index = (lengths - 1).clamp_min(0)
        encoded = outputs[
            torch.arange(batch_size, device=histories.device), last_index
        ]
        return encoded * (lengths > 0).to(histories.dtype)[:, None]


class HistoryConditionedNetwork(nn.Module):
    def __init__(
        self,
        state_dim,
        history_dim,
        action_dim,
        hidden=192,
        history_hidden=64,
        history_mode="gru",
        output_gain=1.0,
    ):
        super().__init__()
        self.state_encoder = nn.Sequential(
            nn.Linear(int(state_dim), int(hidden)),
            nn.LayerNorm(int(hidden)),
            nn.ReLU(),
            nn.Linear(int(hidden), int(hidden)),
            nn.ReLU(),
        )
        self.history_encoder = HistoryEncoder(
            int(history_dim), int(history_hidden), mode=history_mode
        )
        self.head = nn.Sequential(
            nn.Linear(int(hidden) + int(history_hidden), int(hidden)),
            nn.ReLU(),
            nn.Linear(int(hidden), int(action_dim)),
        )
        for module in self.modules():
            if isinstance(module, nn.Linear):
                nn.init.orthogonal_(module.weight, gain=np.sqrt(2.0))
                nn.init.zeros_(module.bias)
        nn.init.orthogonal_(self.head[-1].weight, gain=float(output_gain))

    def forward(self, states, histories, history_lengths):
        state_features = self.state_encoder(states)
        history_features = self.history_encoder(histories, history_lengths)
        return self.head(torch.cat([state_features, history_features], dim=-1))


class HistoryAwareMaskedDiscreteSAC:
    """Twin-Q discrete SAC over a leakage-free sliding history window."""

    def __init__(
        self,
        state_dim,
        history_dim,
        action_dim,
        hidden=192,
        history_hidden=64,
        history_mode="gru",
        actor_lr=3e-4,
        critic_lr=3e-4,
        alpha_lr=1e-4,
        alpha_init=0.05,
        target_entropy_ratio=0.35,
        gamma=1.0,
        time_discount_rate=0.0,
        tau=0.01,
        max_grad_norm=5.0,
        device="cpu",
    ):
        self.device = torch.device(device)
        self.state_dim = int(state_dim)
        self.history_dim = int(history_dim)
        self.action_dim = int(action_dim)
        self.history_mode = str(history_mode)
        self.gamma = float(gamma)
        self.time_discount_rate = float(time_discount_rate)
        self.tau = float(tau)
        self.target_entropy_ratio = float(target_entropy_ratio)
        self.max_grad_norm = float(max_grad_norm)
        common = dict(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
        )
        self.actor = HistoryConditionedNetwork(**common, output_gain=0.01).to(self.device)
        self.q1 = HistoryConditionedNetwork(**common, output_gain=1.0).to(self.device)
        self.q2 = HistoryConditionedNetwork(**common, output_gain=1.0).to(self.device)
        self.target_q1 = copy.deepcopy(self.q1).to(self.device).eval()
        self.target_q2 = copy.deepcopy(self.q2).to(self.device).eval()
        self.actor_optimizer = torch.optim.Adam(self.actor.parameters(), lr=float(actor_lr))
        self.q_optimizer = torch.optim.Adam(
            list(self.q1.parameters()) + list(self.q2.parameters()),
            lr=float(critic_lr),
        )
        self.log_alpha = torch.tensor(
            np.log(float(alpha_init)),
            dtype=torch.float32,
            device=self.device,
            requires_grad=True,
        )
        self.alpha_optimizer = torch.optim.Adam([self.log_alpha], lr=float(alpha_lr))
        self.reference_actor = None
        self.sla_risk_q1 = None
        self.sla_risk_q2 = None
        self.target_sla_risk_q1 = None
        self.target_sla_risk_q2 = None
        self.sla_risk_optimizer = None
        self.sla_risk_critic_weight = 0.0
        self.sla_risk_critic_lr = float(critic_lr)
        self.sla_risk_change_boost = 0.0

    @property
    def alpha(self):
        return self.log_alpha.exp()

    def _critic_forward(
        self,
        network,
        states,
        histories,
        history_lengths,
        queue_pressures,
    ):
        """Evaluate a critic, allowing subclasses to consume observable pressure."""

        del queue_pressures
        return network(states, histories, history_lengths)

    @staticmethod
    def _reset_independent_network(network):
        """Reset trainable leaves while preserving fixed action metadata buffers."""

        for module in network.modules():
            if any(True for _ in module.children()):
                continue
            reset = getattr(module, "reset_parameters", None)
            if callable(reset):
                reset()

    def enable_sla_risk_critic(
        self,
        actor_weight,
        critic_lr=None,
        change_boost=0.0,
    ):
        """Add an independent twin critic for cumulative request-level SLA risk."""

        actor_weight = float(actor_weight)
        change_boost = float(change_boost)
        if actor_weight < 0.0:
            raise ValueError("SLA-risk actor weight must be nonnegative")
        if change_boost < 0.0:
            raise ValueError("SLA-risk change boost must be nonnegative")
        lr = self.sla_risk_critic_lr if critic_lr is None else float(critic_lr)
        if lr <= 0.0:
            raise ValueError("SLA-risk critic learning rate must be positive")
        self.sla_risk_critic_weight = actor_weight
        self.sla_risk_critic_lr = lr
        self.sla_risk_change_boost = change_boost
        if self.sla_risk_q1 is None:
            self.sla_risk_q1 = copy.deepcopy(self.q1).to(self.device)
            self.sla_risk_q2 = copy.deepcopy(self.q2).to(self.device)
            self._reset_independent_network(self.sla_risk_q1)
            self._reset_independent_network(self.sla_risk_q2)
            self.target_sla_risk_q1 = copy.deepcopy(self.sla_risk_q1).to(
                self.device
            ).eval()
            self.target_sla_risk_q2 = copy.deepcopy(self.sla_risk_q2).to(
                self.device
            ).eval()
        self.sla_risk_optimizer = torch.optim.Adam(
            list(self.sla_risk_q1.parameters())
            + list(self.sla_risk_q2.parameters()),
            lr=self.sla_risk_critic_lr,
        )

    def _sla_risk_forward(
        self,
        network,
        states,
        histories,
        history_lengths,
        queue_pressures,
    ):
        raw = self._critic_forward(
            network,
            states,
            histories,
            history_lengths,
            queue_pressures,
        )
        return F.softplus(raw)

    @staticmethod
    def _initialize_network_from_feedforward(target, source_state):
        """Embed the legacy MLP exactly while initially ignoring history."""

        with torch.no_grad():
            target.state_encoder[0].weight.copy_(source_state["net.0.weight"])
            target.state_encoder[0].bias.copy_(source_state["net.0.bias"])
            target.state_encoder[1].weight.copy_(source_state["net.1.weight"])
            target.state_encoder[1].bias.copy_(source_state["net.1.bias"])
            target.state_encoder[3].weight.copy_(source_state["net.3.weight"])
            target.state_encoder[3].bias.copy_(source_state["net.3.bias"])
            hidden = target.state_encoder[3].out_features
            target.head[0].weight.zero_()
            target.head[0].weight[:, :hidden].copy_(
                torch.eye(hidden, device=target.head[0].weight.device)
            )
            target.head[0].bias.zero_()
            target.head[2].weight.copy_(source_state["net.5.weight"])
            target.head[2].bias.copy_(source_state["net.5.bias"])

    def initialize_from_feedforward(self, state):
        """Use a stable SAC checkpoint as common pretraining, not a rule prior."""

        self._initialize_network_from_feedforward(self.actor, state["actor"])
        self._initialize_network_from_feedforward(self.q1, state["q1"])
        self._initialize_network_from_feedforward(self.q2, state["q2"])
        self._initialize_network_from_feedforward(
            self.target_q1, state.get("target_q1", state["q1"])
        )
        self._initialize_network_from_feedforward(
            self.target_q2, state.get("target_q2", state["q2"])
        )
        if "log_alpha" in state:
            with torch.no_grad():
                self.log_alpha.copy_(state["log_alpha"].to(self.device))

    def set_reference_actor(self):
        self.reference_actor = copy.deepcopy(self.actor).to(self.device).eval()
        for parameter in self.reference_actor.parameters():
            parameter.requires_grad_(False)

    def _tensor_inputs(self, state, history, history_length):
        states = torch.as_tensor(
            np.asarray(state, dtype=np.float32)[None], device=self.device
        )
        histories = torch.as_tensor(
            np.asarray(history, dtype=np.float32)[None], device=self.device
        )
        lengths = torch.as_tensor([int(history_length)], device=self.device)
        return states, histories, lengths

    @torch.no_grad()
    def act(
        self,
        state,
        mask,
        history,
        history_length,
        deterministic=False,
    ):
        states, histories, lengths = self._tensor_inputs(
            state, history, history_length
        )
        masks = torch.as_tensor(
            np.asarray(mask, dtype=bool)[None], device=self.device
        )
        logits = self.actor(states, histories, lengths)
        probs, _ = masked_policy(logits, masks)
        if deterministic:
            action = torch.argmax(probs, dim=-1)
        else:
            action = torch.distributions.Categorical(probs=probs).sample()
        return int(action.item()), float(probs[0, action].item())

    def update(
        self,
        batch,
        actor_batch=None,
        update_actor=True,
        actor_kl_coef=0.0,
        actor_kl_pressure_mode="global",
        actor_kl_pressure_low=0.8,
        actor_kl_pressure_high=1.2,
        actor_kl_pressure_floor=0.05,
        entropy_gate_mode="legacy",
        entropy_global_scale=1.0,
        entropy_pressure_threshold=1.0,
        entropy_pressure_coef=2.0,
        entropy_duration_mode="none",
        entropy_duration_ref_s=1.0,
        entropy_duration_floor=0.0,
        actor_update_mode="sac",
        q_policy_temperature=1.0,
    ):
        device = self.device
        states = torch.as_tensor(batch["states"], dtype=torch.float32, device=device)
        histories = torch.as_tensor(
            batch["histories"], dtype=torch.float32, device=device
        )
        history_lengths = torch.as_tensor(
            batch["history_lengths"], dtype=torch.long, device=device
        )
        masks = torch.as_tensor(batch["masks"], dtype=torch.bool, device=device)
        actions = torch.as_tensor(batch["actions"], dtype=torch.long, device=device)
        rewards = torch.as_tensor(batch["rewards"], dtype=torch.float32, device=device)
        next_states = torch.as_tensor(
            batch["next_states"], dtype=torch.float32, device=device
        )
        next_histories = torch.as_tensor(
            batch["next_histories"], dtype=torch.float32, device=device
        )
        next_history_lengths = torch.as_tensor(
            batch["next_history_lengths"], dtype=torch.long, device=device
        )
        next_masks = torch.as_tensor(
            batch["next_masks"], dtype=torch.bool, device=device
        )
        dones = torch.as_tensor(batch["dones"], dtype=torch.float32, device=device)
        if self.time_discount_rate > 0.0:
            elapsed = torch.as_tensor(
                batch.get("elapsed_s", np.zeros_like(batch["rewards"])),
                dtype=torch.float32,
                device=device,
            ).clamp_min(0.0)
            discounts = torch.exp(-self.time_discount_rate * elapsed)
        else:
            discounts = torch.full_like(rewards, self.gamma)
        empty_next = ~next_masks.any(dim=-1)
        if empty_next.any():
            next_masks = next_masks.clone()
            next_masks[empty_next, 0] = True

        queue_pressure = torch.as_tensor(
            batch.get("queue_pressures", np.zeros_like(batch["rewards"])),
            dtype=torch.float32,
            device=device,
        )
        next_queue_pressure = torch.as_tensor(
            batch.get("next_queue_pressures", np.zeros_like(batch["rewards"])),
            dtype=torch.float32,
            device=device,
        )
        mode = str(entropy_gate_mode).strip().lower()
        if mode == "legacy":
            entropy_risk = (
                queue_pressure - float(entropy_pressure_threshold)
            ).clamp_min(0.0)
            entropy_scale = risk_scaled_entropy(
                entropy_risk, entropy_pressure_coef, global_scale=1.0
            )
            next_entropy_scale = torch.ones_like(entropy_scale)
        elif mode == "queue_pressure":
            entropy_risk = (
                queue_pressure - float(entropy_pressure_threshold)
            ).clamp_min(0.0)
            next_risk = (
                next_queue_pressure - float(entropy_pressure_threshold)
            ).clamp_min(0.0)
            entropy_scale = risk_scaled_entropy(
                entropy_risk,
                entropy_pressure_coef,
                global_scale=entropy_global_scale,
            )
            next_entropy_scale = risk_scaled_entropy(
                next_risk,
                entropy_pressure_coef,
                global_scale=entropy_global_scale,
            )
        elif mode == "global":
            entropy_risk = torch.zeros_like(rewards)
            entropy_scale = torch.full_like(rewards, float(entropy_global_scale))
            next_entropy_scale = entropy_scale.clone()
        else:
            raise ValueError("history-aware SAC supports legacy, queue_pressure, or global")

        duration_mode = str(entropy_duration_mode).strip().lower()
        if duration_mode == "realized":
            elapsed = torch.as_tensor(
                batch.get("elapsed_s", np.zeros_like(batch["rewards"])),
                dtype=torch.float32,
                device=device,
            ).clamp_min(0.0)
            duration_scale = (
                elapsed / max(float(entropy_duration_ref_s), 1e-9)
            ).clamp(min=float(entropy_duration_floor), max=1.0)
            if mode == "legacy":
                next_risk = (
                    next_queue_pressure - float(entropy_pressure_threshold)
                ).clamp_min(0.0)
                next_entropy_scale = risk_scaled_entropy(
                    next_risk,
                    entropy_pressure_coef,
                    global_scale=1.0,
                )
            entropy_scale = entropy_scale * duration_scale
            next_entropy_scale = next_entropy_scale * duration_scale
        elif duration_mode != "none":
            raise ValueError("entropy duration mode must be none or realized")

        with torch.no_grad():
            next_logits = self.actor(
                next_states, next_histories, next_history_lengths
            )
            next_probs, next_log_probs = masked_policy(next_logits, next_masks)
            next_q = torch.minimum(
                self._critic_forward(
                    self.target_q1,
                    next_states,
                    next_histories,
                    next_history_lengths,
                    next_queue_pressure,
                ),
                self._critic_forward(
                    self.target_q2,
                    next_states,
                    next_histories,
                    next_history_lengths,
                    next_queue_pressure,
                ),
            )
            next_value = (
                next_probs
                * (
                    next_q
                    - self.alpha.detach()
                    * next_entropy_scale[:, None]
                    * next_log_probs
                )
            ).sum(dim=-1)
            target = rewards + discounts * (1.0 - dones) * next_value

        q1_all = self._critic_forward(
            self.q1, states, histories, history_lengths, queue_pressure
        )
        q2_all = self._critic_forward(
            self.q2, states, histories, history_lengths, queue_pressure
        )
        q1_selected = q1_all.gather(1, actions[:, None]).squeeze(1)
        q2_selected = q2_all.gather(1, actions[:, None]).squeeze(1)
        critic_loss = 0.5 * (
            (q1_selected - target).pow(2).mean()
            + (q2_selected - target).pow(2).mean()
        )
        self.q_optimizer.zero_grad(set_to_none=True)
        critic_loss.backward()
        nn.utils.clip_grad_norm_(
            list(self.q1.parameters()) + list(self.q2.parameters()),
            self.max_grad_norm,
        )
        self.q_optimizer.step()

        sla_risk_critic_loss = torch.zeros((), device=device)
        if self.sla_risk_q1 is not None:
            request_counts = torch.as_tensor(
                batch.get("request_counts", np.zeros_like(batch["rewards"])),
                dtype=torch.float32,
                device=device,
            ).clamp_min(1.0)
            violation_counts = torch.as_tensor(
                batch.get("violation_counts", np.zeros_like(batch["rewards"])),
                dtype=torch.float32,
                device=device,
            ).clamp_min(0.0)
            immediate_risk = violation_counts / request_counts
            with torch.no_grad():
                next_risk_q = torch.maximum(
                    self._sla_risk_forward(
                        self.target_sla_risk_q1,
                        next_states,
                        next_histories,
                        next_history_lengths,
                        next_queue_pressure,
                    ),
                    self._sla_risk_forward(
                        self.target_sla_risk_q2,
                        next_states,
                        next_histories,
                        next_history_lengths,
                        next_queue_pressure,
                    ),
                )
                next_risk_value = (next_probs * next_risk_q).sum(dim=-1)
                risk_target = (
                    immediate_risk
                    + discounts * (1.0 - dones) * next_risk_value
                )
            risk_q1 = self._sla_risk_forward(
                self.sla_risk_q1,
                states,
                histories,
                history_lengths,
                queue_pressure,
            ).gather(1, actions[:, None]).squeeze(1)
            risk_q2 = self._sla_risk_forward(
                self.sla_risk_q2,
                states,
                histories,
                history_lengths,
                queue_pressure,
            ).gather(1, actions[:, None]).squeeze(1)
            change_scores = torch.as_tensor(
                batch.get("change_scores", np.zeros_like(batch["rewards"])),
                dtype=torch.float32,
                device=device,
            ).clamp_min(0.0)
            risk_weights = 1.0 + self.sla_risk_change_boost * (
                change_scores > 0.0
            ).to(torch.float32)
            risk_weights = risk_weights / risk_weights.mean().clamp_min(1e-6)
            sla_risk_critic_loss = 0.5 * (
                risk_weights * (risk_q1 - risk_target).pow(2)
                + risk_weights * (risk_q2 - risk_target).pow(2)
            ).mean()
            self.sla_risk_optimizer.zero_grad(set_to_none=True)
            sla_risk_critic_loss.backward()
            nn.utils.clip_grad_norm_(
                list(self.sla_risk_q1.parameters())
                + list(self.sla_risk_q2.parameters()),
                self.max_grad_norm,
            )
            self.sla_risk_optimizer.step()

        actor_states = states
        actor_histories = histories
        actor_history_lengths = history_lengths
        actor_masks = masks
        actor_queue_pressure = queue_pressure
        actor_entropy_scale = entropy_scale
        actor_entropy_risk = entropy_risk
        if actor_batch is not None:
            actor_states = torch.as_tensor(
                actor_batch["states"], dtype=torch.float32, device=device
            )
            actor_histories = torch.as_tensor(
                actor_batch["histories"], dtype=torch.float32, device=device
            )
            actor_history_lengths = torch.as_tensor(
                actor_batch["history_lengths"], dtype=torch.long, device=device
            )
            actor_masks = torch.as_tensor(
                actor_batch["masks"], dtype=torch.bool, device=device
            )
            actor_queue_pressure = torch.as_tensor(
                actor_batch.get(
                    "queue_pressures",
                    np.zeros(len(actor_batch["states"]), dtype=np.float32),
                ),
                dtype=torch.float32,
                device=device,
            )
            if mode in {"legacy", "queue_pressure"}:
                actor_entropy_risk = (
                    actor_queue_pressure - float(entropy_pressure_threshold)
                ).clamp_min(0.0)
                actor_entropy_scale = risk_scaled_entropy(
                    actor_entropy_risk,
                    entropy_pressure_coef,
                    global_scale=(
                        1.0 if mode == "legacy" else entropy_global_scale
                    ),
                )
            else:
                actor_entropy_risk = torch.zeros_like(actor_queue_pressure)
                actor_entropy_scale = torch.full_like(
                    actor_queue_pressure, float(entropy_global_scale)
                )
            if duration_mode == "realized":
                actor_elapsed = torch.as_tensor(
                    actor_batch.get(
                        "elapsed_s",
                        np.zeros(len(actor_batch["states"]), dtype=np.float32),
                    ),
                    dtype=torch.float32,
                    device=device,
                ).clamp_min(0.0)
                actor_duration_scale = (
                    actor_elapsed / max(float(entropy_duration_ref_s), 1e-9)
                ).clamp(min=float(entropy_duration_floor), max=1.0)
                actor_entropy_scale = actor_entropy_scale * actor_duration_scale

        logits = self.actor(
            actor_states, actor_histories, actor_history_lengths
        )
        probs, log_probs = masked_policy(logits, actor_masks)
        with torch.no_grad():
            min_q = torch.minimum(
                self._critic_forward(
                    self.q1,
                    actor_states,
                    actor_histories,
                    actor_history_lengths,
                    actor_queue_pressure,
                ),
                self._critic_forward(
                    self.q2,
                    actor_states,
                    actor_histories,
                    actor_history_lengths,
                    actor_queue_pressure,
                ),
            )
        actor_update_mode = str(actor_update_mode).strip().lower()
        if actor_update_mode == "sac":
            actor_objective = (
                probs
                * (
                    self.alpha.detach() * actor_entropy_scale[:, None] * log_probs
                    - min_q
                )
            ).sum(dim=-1)
        elif actor_update_mode == "q_forward_kl":
            with torch.no_grad():
                improvement_policy = normalized_q_improvement_policy(
                    min_q, actor_masks, temperature=q_policy_temperature
                )
            actor_objective = -(improvement_policy * log_probs).sum(dim=-1)
        else:
            raise ValueError("actor update mode must be sac or q_forward_kl")
        if self.sla_risk_q1 is not None and self.sla_risk_critic_weight > 0.0:
            with torch.no_grad():
                actor_risk = torch.maximum(
                    self._sla_risk_forward(
                        self.sla_risk_q1,
                        actor_states,
                        actor_histories,
                        actor_history_lengths,
                        actor_queue_pressure,
                    ),
                    self._sla_risk_forward(
                        self.sla_risk_q2,
                        actor_states,
                        actor_histories,
                        actor_history_lengths,
                        actor_queue_pressure,
                    ),
                )
            actor_objective = actor_objective + self.sla_risk_critic_weight * (
                probs * actor_risk
            ).sum(dim=-1)
        policy_kl = torch.zeros_like(actor_objective)
        kl_scale = torch.ones_like(actor_objective)
        if float(actor_kl_coef) > 0.0:
            if self.reference_actor is None:
                raise ValueError("positive actor_kl_coef needs a reference actor")
            with torch.no_grad():
                reference_logits = self.reference_actor(
                    actor_states, actor_histories, actor_history_lengths
                )
                _, reference_log_probs = masked_policy(
                    reference_logits, actor_masks
                )
            policy_kl = (probs * (log_probs - reference_log_probs)).sum(dim=-1)
            kl_mode = str(actor_kl_pressure_mode).strip().lower()
            if kl_mode == "low_pressure":
                kl_scale = pressure_aware_kl_scale(
                    actor_queue_pressure,
                    low_pressure=actor_kl_pressure_low,
                    high_pressure=actor_kl_pressure_high,
                    minimum_scale=actor_kl_pressure_floor,
                )
            elif kl_mode != "global":
                raise ValueError("actor KL pressure mode must be global or low_pressure")
        actor_loss = (
            actor_objective + float(actor_kl_coef) * kl_scale * policy_kl
        ).mean()
        if update_actor:
            self.actor_optimizer.zero_grad(set_to_none=True)
            actor_loss.backward()
            nn.utils.clip_grad_norm_(self.actor.parameters(), self.max_grad_norm)
            self.actor_optimizer.step()

        entropy = -(probs.detach() * log_probs.detach()).sum(dim=-1)
        valid_counts = actor_masks.sum(dim=-1).float().clamp_min(1.0)
        target_entropy = self.target_entropy_ratio * torch.log(valid_counts)
        alpha_terms = (
            self.alpha
            * (entropy - target_entropy).detach()
            * actor_entropy_scale
        )
        alpha_loss = alpha_terms.sum() / actor_entropy_scale.sum().clamp_min(1.0)
        if update_actor:
            self.alpha_optimizer.zero_grad(set_to_none=True)
            alpha_loss.backward()
            self.alpha_optimizer.step()
            with torch.no_grad():
                self.log_alpha.clamp_(np.log(1e-4), np.log(2.0))

        self._soft_update(self.q1, self.target_q1)
        self._soft_update(self.q2, self.target_q2)
        if self.sla_risk_q1 is not None:
            self._soft_update(self.sla_risk_q1, self.target_sla_risk_q1)
            self._soft_update(self.sla_risk_q2, self.target_sla_risk_q2)
        return SACStats(
            critic_loss=float(critic_loss.detach().cpu()),
            actor_loss=float(actor_loss.detach().cpu()),
            alpha_loss=float(alpha_loss.detach().cpu()),
            alpha=float(self.alpha.detach().cpu()),
            entropy=float(entropy.mean().cpu()),
            q_value=float(torch.minimum(q1_selected, q2_selected).mean().detach().cpu()),
            target_value=float(target.mean().detach().cpu()),
            policy_kl=float(policy_kl.mean().detach().cpu()),
            entropy_scale=float(actor_entropy_scale.mean().detach().cpu()),
            next_entropy_scale=float(next_entropy_scale.mean().detach().cpu()),
            entropy_risk=float(actor_entropy_risk.mean().detach().cpu()),
            sla_risk_critic_loss=float(sla_risk_critic_loss.detach().cpu()),
        )

    def _soft_update(self, source, target):
        with torch.no_grad():
            for target_parameter, parameter in zip(
                target.parameters(), source.parameters()
            ):
                target_parameter.mul_(1.0 - self.tau)
                target_parameter.add_(self.tau * parameter)

    def state_dict(self):
        state = {
            "architecture": "flat_history_mlp",
            "actor": self.actor.state_dict(),
            "q1": self.q1.state_dict(),
            "q2": self.q2.state_dict(),
            "target_q1": self.target_q1.state_dict(),
            "target_q2": self.target_q2.state_dict(),
            "log_alpha": self.log_alpha.detach().cpu(),
            "history_mode": self.history_mode,
        }
        if self.sla_risk_q1 is not None:
            state.update(
                {
                    "sla_risk_q1": self.sla_risk_q1.state_dict(),
                    "sla_risk_q2": self.sla_risk_q2.state_dict(),
                    "target_sla_risk_q1": self.target_sla_risk_q1.state_dict(),
                    "target_sla_risk_q2": self.target_sla_risk_q2.state_dict(),
                    "sla_risk_critic_weight": self.sla_risk_critic_weight,
                    "sla_risk_critic_lr": self.sla_risk_critic_lr,
                    "sla_risk_change_boost": self.sla_risk_change_boost,
                }
            )
        return state

    def load_state_dict(self, state):
        self.actor.load_state_dict(state["actor"])
        self.q1.load_state_dict(state["q1"])
        self.q2.load_state_dict(state["q2"])
        self.target_q1.load_state_dict(state.get("target_q1", state["q1"]))
        self.target_q2.load_state_dict(state.get("target_q2", state["q2"]))
        with torch.no_grad():
            self.log_alpha.copy_(state["log_alpha"].to(self.device))
        if "sla_risk_q1" in state:
            self.enable_sla_risk_critic(
                actor_weight=float(state.get("sla_risk_critic_weight", 0.0)),
                critic_lr=float(
                    state.get("sla_risk_critic_lr", self.sla_risk_critic_lr)
                ),
                change_boost=float(state.get("sla_risk_change_boost", 0.0)),
            )
            self.sla_risk_q1.load_state_dict(state["sla_risk_q1"])
            self.sla_risk_q2.load_state_dict(state["sla_risk_q2"])
            self.target_sla_risk_q1.load_state_dict(
                state.get("target_sla_risk_q1", state["sla_risk_q1"])
            )
            self.target_sla_risk_q2.load_state_dict(
                state.get("target_sla_risk_q2", state["sla_risk_q2"])
            )
