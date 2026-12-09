"""Masked discrete SAC for event-level scheduling actions."""

from dataclasses import dataclass
import copy

import numpy as np
import torch
import torch.nn as nn


def masked_policy(logits, masks):
    """Return probabilities and log probabilities over valid actions only."""
    masks = masks.to(dtype=torch.bool)
    if logits.shape != masks.shape:
        raise ValueError("logits and masks must have matching shapes")
    if not torch.all(masks.any(dim=-1)):
        raise ValueError("every policy row needs at least one valid action")
    masked_logits = logits.masked_fill(~masks, -1e9)
    log_probs = torch.log_softmax(masked_logits, dim=-1)
    probs = torch.softmax(masked_logits, dim=-1)
    probs = probs * masks.to(dtype=probs.dtype)
    log_probs = torch.where(masks, log_probs, torch.zeros_like(log_probs))
    return probs, log_probs


def risk_scaled_entropy(signal, coefficient, global_scale=1.0):
    """Map a nonnegative observable risk to a bounded entropy multiplier."""
    coefficient = float(coefficient)
    global_scale = float(global_scale)
    if coefficient < 0.0:
        raise ValueError("entropy risk coefficient must be nonnegative")
    if global_scale < 0.0:
        raise ValueError("global entropy scale must be nonnegative")
    return global_scale / (1.0 + coefficient * signal.clamp_min(0.0))


class DiscreteActor(nn.Module):
    def __init__(self, state_dim, action_dim, hidden=192):
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(int(state_dim), int(hidden)),
            nn.LayerNorm(int(hidden)),
            nn.ReLU(),
            nn.Linear(int(hidden), int(hidden)),
            nn.ReLU(),
            nn.Linear(int(hidden), int(action_dim)),
        )
        self._reset_parameters()

    def _reset_parameters(self):
        for module in self.modules():
            if isinstance(module, nn.Linear):
                nn.init.orthogonal_(module.weight, gain=np.sqrt(2.0))
                nn.init.zeros_(module.bias)
        nn.init.orthogonal_(self.net[-1].weight, gain=0.01)

    def forward(self, states):
        return self.net(states)


class DiscreteQNetwork(nn.Module):
    def __init__(self, state_dim, action_dim, hidden=192):
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(int(state_dim), int(hidden)),
            nn.LayerNorm(int(hidden)),
            nn.ReLU(),
            nn.Linear(int(hidden), int(hidden)),
            nn.ReLU(),
            nn.Linear(int(hidden), int(action_dim)),
        )
        self._reset_parameters()

    def _reset_parameters(self):
        for module in self.modules():
            if isinstance(module, nn.Linear):
                nn.init.orthogonal_(module.weight, gain=np.sqrt(2.0))
                nn.init.zeros_(module.bias)
        nn.init.orthogonal_(self.net[-1].weight, gain=1.0)

    def forward(self, states):
        return self.net(states)


class ReplayBuffer:
    def __init__(
        self,
        state_dim,
        action_dim,
        capacity=250_000,
        seed=0,
        sla_vector_dim=0,
    ):
        self.capacity = int(capacity)
        self.state_dim = int(state_dim)
        self.action_dim = int(action_dim)
        self.states = np.zeros((self.capacity, self.state_dim), dtype=np.float32)
        self.actions = np.zeros(self.capacity, dtype=np.int64)
        self.rewards = np.zeros(self.capacity, dtype=np.float32)
        self.energy_costs = np.zeros(self.capacity, dtype=np.float32)
        self.sla_costs = np.zeros(self.capacity, dtype=np.float32)
        self.stability_costs = np.zeros(self.capacity, dtype=np.float32)
        self.delayed_stability_costs = np.zeros(self.capacity, dtype=np.float32)
        self.elapsed_s = np.zeros(self.capacity, dtype=np.float32)
        self.request_counts = np.zeros(self.capacity, dtype=np.float32)
        self.violation_counts = np.zeros(self.capacity, dtype=np.float32)
        self.sla_vector_dim = int(sla_vector_dim)
        if self.sla_vector_dim < 0:
            raise ValueError("sla_vector_dim must be nonnegative")
        self.sla_cost_vectors = np.zeros(
            (self.capacity, self.sla_vector_dim), dtype=np.float32
        )
        self.request_count_vectors = np.zeros(
            (self.capacity, self.sla_vector_dim), dtype=np.float32
        )
        self.violation_count_vectors = np.zeros(
            (self.capacity, self.sla_vector_dim), dtype=np.float32
        )
        self.scenario_ids = np.full(self.capacity, -1, dtype=np.int32)
        self.queue_pressures = np.zeros(self.capacity, dtype=np.float32)
        self.next_queue_pressures = np.zeros(self.capacity, dtype=np.float32)
        self.capacity_risks = np.zeros(self.capacity, dtype=np.float32)
        self.next_capacity_risks = np.zeros(self.capacity, dtype=np.float32)
        self.deadline_pressures = np.zeros(self.capacity, dtype=np.float32)
        self.capacity_pressures = np.zeros(self.capacity, dtype=np.float32)
        self.queue_deltas = np.zeros(self.capacity, dtype=np.float32)
        self.change_scores = np.zeros(self.capacity, dtype=np.float32)
        self.next_states = np.zeros(
            (self.capacity, self.state_dim), dtype=np.float32
        )
        self.dones = np.zeros(self.capacity, dtype=np.float32)
        self.masks = np.zeros((self.capacity, self.action_dim), dtype=bool)
        self.next_masks = np.zeros((self.capacity, self.action_dim), dtype=bool)
        self.position = 0
        self.size = 0
        self.rng = np.random.default_rng(seed)

    def add(
        self,
        state,
        mask,
        action,
        reward,
        next_state,
        next_mask,
        done,
        energy_cost=0.0,
        sla_cost=0.0,
        scenario_id=-1,
        queue_pressure=0.0,
        next_queue_pressure=0.0,
        capacity_risk=0.0,
        next_capacity_risk=0.0,
        deadline_pressure=0.0,
        capacity_pressure=0.0,
        stability_cost=0.0,
        elapsed_s=0.0,
        request_count=0,
        violation_count=0,
        sla_cost_vector=None,
        request_count_vector=None,
        violation_count_vector=None,
        change_score=0.0,
    ):
        index = self.position
        self.states[index] = np.asarray(state, dtype=np.float32)
        self.masks[index] = np.asarray(mask, dtype=bool)
        self.actions[index] = int(action)
        self.rewards[index] = float(reward)
        self.energy_costs[index] = float(energy_cost)
        self.sla_costs[index] = float(sla_cost)
        self.stability_costs[index] = float(stability_cost)
        self.delayed_stability_costs[index] = 0.0
        self.elapsed_s[index] = max(float(elapsed_s), 0.0)
        self.request_counts[index] = max(float(request_count), 0.0)
        self.violation_counts[index] = max(float(violation_count), 0.0)
        if self.sla_vector_dim:
            vectors = (
                (self.sla_cost_vectors, sla_cost_vector, "sla_cost_vector"),
                (
                    self.request_count_vectors,
                    request_count_vector,
                    "request_count_vector",
                ),
                (
                    self.violation_count_vectors,
                    violation_count_vector,
                    "violation_count_vector",
                ),
            )
            for destination, value, name in vectors:
                array = np.asarray(value, dtype=np.float32)
                if array.shape != (self.sla_vector_dim,):
                    raise ValueError(
                        "%s must match sla_vector_dim" % name
                    )
                destination[index] = np.maximum(array, 0.0)
        self.scenario_ids[index] = int(scenario_id)
        self.queue_pressures[index] = float(queue_pressure)
        self.next_queue_pressures[index] = float(next_queue_pressure)
        self.capacity_risks[index] = max(float(capacity_risk), 0.0)
        self.next_capacity_risks[index] = max(float(next_capacity_risk), 0.0)
        self.deadline_pressures[index] = max(float(deadline_pressure), 0.0)
        self.capacity_pressures[index] = max(float(capacity_pressure), 0.0)
        self.queue_deltas[index] = float(next_queue_pressure) - float(queue_pressure)
        self.change_scores[index] = max(float(change_score), 0.0)
        self.next_states[index] = np.asarray(next_state, dtype=np.float32)
        self.next_masks[index] = np.asarray(next_mask, dtype=bool)
        self.dones[index] = float(done)
        self.position = (self.position + 1) % self.capacity
        self.size = min(self.size + 1, self.capacity)
        return int(index)

    def add_stability_cost(self, index, delta):
        """Attach delayed observable cost to an existing replay transition."""

        index = int(index)
        if index < 0 or index >= self.size:
            raise IndexError("replay index is outside the populated buffer")
        delta = float(delta)
        if delta < 0.0:
            raise ValueError("delayed stability cost must be nonnegative")
        self.stability_costs[index] += delta
        self.delayed_stability_costs[index] += delta

    def sample(self, batch_size):
        if self.size < int(batch_size):
            raise ValueError("not enough replay samples")
        index = self.rng.integers(0, self.size, size=int(batch_size))
        return self._batch(index)

    def sample_mixture(
        self,
        batch_size,
        overload_fraction=0.4,
        recovery_fraction=0.2,
        overload_threshold=1.0,
        recovery_min_drop=0.08,
    ):
        """Mix uniform, overloaded, and recovery transitions.

        Sampling remains fully off-policy and uses only observed queue changes;
        no action is labelled optimal and no heuristic action is inserted.
        """
        batch_size = int(batch_size)
        if self.size < batch_size:
            raise ValueError("not enough replay samples")
        overload_fraction = float(overload_fraction)
        recovery_fraction = float(recovery_fraction)
        if (
            overload_fraction < 0.0
            or recovery_fraction < 0.0
            or overload_fraction + recovery_fraction > 1.0
        ):
            raise ValueError("replay mixture fractions must be nonnegative and sum to <= 1")
        n_overload = int(round(batch_size * overload_fraction))
        n_recovery = int(round(batch_size * recovery_fraction))
        n_uniform = batch_size - n_overload - n_recovery
        all_index = np.arange(self.size, dtype=np.int64)
        overload_index = np.flatnonzero(
            (self.queue_pressures[: self.size] >= float(overload_threshold))
            | (self.queue_deltas[: self.size] > 0.0)
        )
        recovery_index = np.flatnonzero(
            (self.queue_pressures[: self.size] >= float(overload_threshold))
            & (self.queue_deltas[: self.size] <= -float(recovery_min_drop))
        )

        def draw(pool, count):
            source = pool if len(pool) else all_index
            return self.rng.choice(source, size=int(count), replace=True)

        index = np.concatenate(
            [
                draw(all_index, n_uniform),
                draw(overload_index, n_overload),
                draw(recovery_index, n_recovery),
            ]
        )
        self.rng.shuffle(index)
        return self._batch(index)

    def _batch(self, index):
        batch = {
            "states": self.states[index],
            "masks": self.masks[index],
            "actions": self.actions[index],
            "rewards": self.rewards[index],
            "energy_costs": self.energy_costs[index],
            "sla_costs": self.sla_costs[index],
            "stability_costs": self.stability_costs[index],
            "delayed_stability_costs": self.delayed_stability_costs[index],
            "elapsed_s": self.elapsed_s[index],
            "request_counts": self.request_counts[index],
            "violation_counts": self.violation_counts[index],
            "scenario_ids": self.scenario_ids[index],
            "queue_pressures": self.queue_pressures[index],
            "next_queue_pressures": self.next_queue_pressures[index],
            "capacity_risks": self.capacity_risks[index],
            "next_capacity_risks": self.next_capacity_risks[index],
            "deadline_pressures": self.deadline_pressures[index],
            "capacity_pressures": self.capacity_pressures[index],
            "queue_deltas": self.queue_deltas[index],
            "change_scores": self.change_scores[index],
            "next_states": self.next_states[index],
            "next_masks": self.next_masks[index],
            "dones": self.dones[index],
        }
        if self.sla_vector_dim:
            batch.update(
                {
                    "sla_cost_vectors": self.sla_cost_vectors[index],
                    "request_count_vectors": self.request_count_vectors[index],
                    "violation_count_vectors": self.violation_count_vectors[index],
                }
            )
        return batch

    def __len__(self):
        return self.size


@dataclass
class SACStats:
    critic_loss: float
    actor_loss: float
    alpha_loss: float
    alpha: float
    entropy: float
    q_value: float
    target_value: float
    policy_kl: float
    entropy_scale: float
    next_entropy_scale: float
    entropy_risk: float
    sla_risk_critic_loss: float = 0.0


class MaskedDiscreteSAC:
    """Twin-Q discrete SAC with state-dependent invalid-action masks."""

    def __init__(
        self,
        state_dim,
        action_dim,
        hidden=192,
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
        self.action_dim = int(action_dim)
        self.gamma = float(gamma)
        self.time_discount_rate = float(time_discount_rate)
        if self.time_discount_rate < 0.0:
            raise ValueError("time_discount_rate must be nonnegative")
        self.tau = float(tau)
        self.target_entropy_ratio = float(target_entropy_ratio)
        self.max_grad_norm = float(max_grad_norm)
        self.actor = DiscreteActor(state_dim, action_dim, hidden).to(self.device)
        self.q1 = DiscreteQNetwork(state_dim, action_dim, hidden).to(self.device)
        self.q2 = DiscreteQNetwork(state_dim, action_dim, hidden).to(self.device)
        self.target_q1 = copy.deepcopy(self.q1).to(self.device).eval()
        self.target_q2 = copy.deepcopy(self.q2).to(self.device).eval()
        self.actor_optimizer = torch.optim.Adam(
            self.actor.parameters(), lr=float(actor_lr)
        )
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
        self.alpha_optimizer = torch.optim.Adam(
            [self.log_alpha], lr=float(alpha_lr)
        )
        self.reference_actor = None

    def set_reference_actor(self, actor_state_dict):
        self.reference_actor = copy.deepcopy(self.actor).to(self.device).eval()
        self.reference_actor.load_state_dict(actor_state_dict)
        for parameter in self.reference_actor.parameters():
            parameter.requires_grad_(False)

    @property
    def alpha(self):
        return self.log_alpha.exp()

    @torch.no_grad()
    def act(self, state, mask, deterministic=False):
        states = torch.as_tensor(
            np.asarray(state, dtype=np.float32)[None], device=self.device
        )
        masks = torch.as_tensor(
            np.asarray(mask, dtype=bool)[None], device=self.device
        )
        logits = self.actor(states)
        probs, _ = masked_policy(logits, masks)
        if deterministic:
            action = torch.argmax(probs, dim=-1)
        else:
            action = torch.distributions.Categorical(probs=probs).sample()
        return int(action.item()), float(probs[0, action].item())

    def update(
        self,
        batch,
        update_actor=True,
        actor_kl_coef=0.0,
        entropy_gate_mode="legacy",
        entropy_global_scale=1.0,
        entropy_pressure_threshold=0.0,
        entropy_pressure_coef=0.0,
        entropy_capacity_coef=0.0,
    ):
        states = torch.as_tensor(
            batch["states"], dtype=torch.float32, device=self.device
        )
        masks = torch.as_tensor(batch["masks"], dtype=torch.bool, device=self.device)
        actions = torch.as_tensor(
            batch["actions"], dtype=torch.long, device=self.device
        )
        rewards = torch.as_tensor(
            batch["rewards"], dtype=torch.float32, device=self.device
        )
        next_states = torch.as_tensor(
            batch["next_states"], dtype=torch.float32, device=self.device
        )
        next_masks = torch.as_tensor(
            batch["next_masks"], dtype=torch.bool, device=self.device
        )
        dones = torch.as_tensor(
            batch["dones"], dtype=torch.float32, device=self.device
        )
        if self.time_discount_rate > 0.0:
            elapsed_s = torch.as_tensor(
                batch.get("elapsed_s", np.zeros_like(batch["rewards"])),
                dtype=torch.float32,
                device=self.device,
            ).clamp_min(0.0)
            discounts = torch.exp(-self.time_discount_rate * elapsed_s)
        else:
            discounts = torch.full_like(rewards, self.gamma)
        # Terminal transitions have no real next action.  Give masked_policy a
        # harmless dummy WAIT entry; the bootstrapped value is removed by done.
        empty_next = ~next_masks.any(dim=-1)
        if empty_next.any():
            next_masks = next_masks.clone()
            next_masks[empty_next, 0] = True

        gate_mode = str(entropy_gate_mode).strip().lower()
        valid_gate_modes = {
            "legacy",
            "global",
            "queue_pressure",
            "capacity_slack",
        }
        if gate_mode not in valid_gate_modes:
            raise ValueError("unknown entropy gate mode: %s" % gate_mode)
        queue_pressures = torch.as_tensor(
            batch.get("queue_pressures", np.zeros_like(batch["rewards"])),
            dtype=torch.float32,
            device=self.device,
        )
        next_queue_pressures = torch.as_tensor(
            batch.get("next_queue_pressures", np.zeros_like(batch["rewards"])),
            dtype=torch.float32,
            device=self.device,
        )
        capacity_risks = torch.as_tensor(
            batch.get("capacity_risks", np.zeros_like(batch["rewards"])),
            dtype=torch.float32,
            device=self.device,
        )
        next_capacity_risks = torch.as_tensor(
            batch.get("next_capacity_risks", np.zeros_like(batch["rewards"])),
            dtype=torch.float32,
            device=self.device,
        )
        if gate_mode == "legacy":
            entropy_risk = (
                queue_pressures - float(entropy_pressure_threshold)
            ).clamp_min(0.0)
            entropy_scale = risk_scaled_entropy(
                entropy_risk,
                entropy_pressure_coef,
                global_scale=1.0,
            )
            next_entropy_scale = torch.ones_like(entropy_scale)
        elif gate_mode == "global":
            entropy_risk = torch.zeros_like(rewards)
            entropy_scale = torch.full_like(
                rewards, max(float(entropy_global_scale), 0.0)
            )
            next_entropy_scale = entropy_scale.clone()
        elif gate_mode == "queue_pressure":
            entropy_risk = (
                queue_pressures - float(entropy_pressure_threshold)
            ).clamp_min(0.0)
            next_entropy_risk = (
                next_queue_pressures - float(entropy_pressure_threshold)
            ).clamp_min(0.0)
            entropy_scale = risk_scaled_entropy(
                entropy_risk,
                entropy_pressure_coef,
                global_scale=entropy_global_scale,
            )
            next_entropy_scale = risk_scaled_entropy(
                next_entropy_risk,
                entropy_pressure_coef,
                global_scale=entropy_global_scale,
            )
        else:
            entropy_risk = capacity_risks.clamp_min(0.0)
            entropy_scale = risk_scaled_entropy(
                entropy_risk,
                entropy_capacity_coef,
                global_scale=entropy_global_scale,
            )
            next_entropy_scale = risk_scaled_entropy(
                next_capacity_risks,
                entropy_capacity_coef,
                global_scale=entropy_global_scale,
            )

        with torch.no_grad():
            next_logits = self.actor(next_states)
            next_probs, next_log_probs = masked_policy(next_logits, next_masks)
            next_q = torch.minimum(
                self.target_q1(next_states), self.target_q2(next_states)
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

        q1_selected = self.q1(states).gather(1, actions[:, None]).squeeze(1)
        q2_selected = self.q2(states).gather(1, actions[:, None]).squeeze(1)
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

        logits = self.actor(states)
        probs, log_probs = masked_policy(logits, masks)
        with torch.no_grad():
            min_q = torch.minimum(self.q1(states), self.q2(states))
        actor_objective = (
            probs
            * (
                self.alpha.detach() * entropy_scale[:, None] * log_probs
                - min_q
            )
        ).sum(dim=-1)
        policy_kl = torch.zeros_like(actor_objective)
        if float(actor_kl_coef) > 0.0:
            if self.reference_actor is None:
                raise ValueError("positive actor_kl_coef needs a reference actor")
            with torch.no_grad():
                reference_logits = self.reference_actor(states)
                _, reference_log_probs = masked_policy(reference_logits, masks)
            policy_kl = (probs * (log_probs - reference_log_probs)).sum(dim=-1)
        actor_loss = (
            actor_objective + float(actor_kl_coef) * policy_kl
        ).mean()
        if update_actor:
            self.actor_optimizer.zero_grad(set_to_none=True)
            actor_loss.backward()
            nn.utils.clip_grad_norm_(self.actor.parameters(), self.max_grad_norm)
            self.actor_optimizer.step()

        entropy = -(probs.detach() * log_probs.detach()).sum(dim=-1)
        valid_counts = masks.sum(dim=-1).float().clamp_min(1.0)
        target_entropy = self.target_entropy_ratio * torch.log(valid_counts)
        alpha_terms = (
            self.alpha * (entropy - target_entropy).detach() * entropy_scale
        )
        alpha_loss = alpha_terms.sum() / entropy_scale.sum().clamp_min(1.0)
        if update_actor:
            self.alpha_optimizer.zero_grad(set_to_none=True)
            alpha_loss.backward()
            self.alpha_optimizer.step()
            with torch.no_grad():
                self.log_alpha.clamp_(np.log(1e-4), np.log(2.0))

        self._soft_update(self.q1, self.target_q1)
        self._soft_update(self.q2, self.target_q2)
        return SACStats(
            critic_loss=float(critic_loss.detach().cpu()),
            actor_loss=float(actor_loss.detach().cpu()),
            alpha_loss=float(alpha_loss.detach().cpu()),
            alpha=float(self.alpha.detach().cpu()),
            entropy=float(entropy.mean().cpu()),
            q_value=float(
                torch.minimum(q1_selected, q2_selected).mean().detach().cpu()
            ),
            target_value=float(target.mean().detach().cpu()),
            policy_kl=float(policy_kl.mean().detach().cpu()),
            entropy_scale=float(entropy_scale.mean().detach().cpu()),
            next_entropy_scale=float(next_entropy_scale.mean().detach().cpu()),
            entropy_risk=float(entropy_risk.mean().detach().cpu()),
        )

    def _soft_update(self, source, target):
        with torch.no_grad():
            for target_parameter, parameter in zip(
                target.parameters(), source.parameters()
            ):
                target_parameter.mul_(1.0 - self.tau)
                target_parameter.add_(self.tau * parameter)

    def state_dict(self):
        return {
            "actor": self.actor.state_dict(),
            "q1": self.q1.state_dict(),
            "q2": self.q2.state_dict(),
            "target_q1": self.target_q1.state_dict(),
            "target_q2": self.target_q2.state_dict(),
            "log_alpha": self.log_alpha.detach().cpu(),
        }

    def load_state_dict(self, state):
        self.actor.load_state_dict(state["actor"])
        self.q1.load_state_dict(state["q1"])
        self.q2.load_state_dict(state["q2"])
        self.target_q1.load_state_dict(state.get("target_q1", state["q1"]))
        self.target_q2.load_state_dict(state.get("target_q2", state["q2"]))
        with torch.no_grad():
            self.log_alpha.copy_(state["log_alpha"].to(self.device))
