"""Action-semantic residual networks for history-aware discrete SAC."""

import copy

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from collab_batching.history_aware_discrete_sac import (
    HistoryEncoder,
    HistoryAwareMaskedDiscreteSAC,
    HistoryConditionedNetwork,
)


def build_action_feature_matrix(env):
    """Build deployable descriptors for every WAIT/model/device/batch action.

    The descriptors contain only the measured profile and the finite action
    library. Dynamic queue, slack, and device state remain in the observation.
    """

    n_models = int(env.n_models)
    n_servers = int(env.N)
    max_batch = float(max(env.action_space.batch_sizes))
    max_log_batch = max(float(np.log2(max_batch)), 1.0)
    peak_rps = max(float(env._aggregate_peak_rps), 1e-9)
    rows = []
    for action_index in range(env.action_dim):
        model_index, server_index, batch_size = env.action_space.decode(action_index)
        row = np.zeros(1 + n_models + n_servers + 5, dtype=np.float32)
        if model_index is None:
            row[0] = 1.0
            rows.append(row)
            continue
        row[1 + int(model_index)] = 1.0
        server_offset = 1 + n_models
        row[server_offset + int(server_index)] = 1.0
        numeric = server_offset + n_servers
        batch_size = int(batch_size)
        table = env.catalog.table(env.models[int(model_index)])
        provider = env.providers[int(server_index)]
        latency_s = float(table.latency_ms(provider, batch_size)) / 1000.0
        energy_per_request = float(table.energy_j(provider, batch_size)) / batch_size
        service_rate = batch_size / max(latency_s, 1e-9)
        row[numeric + 0] = float(np.log2(batch_size) / max_log_batch)
        row[numeric + 1] = float(batch_size / max_batch)
        row[numeric + 2] = float(
            np.clip(latency_s / max(float(env.deadline_s), 1e-9), 0.0, 8.0) / 8.0
        )
        row[numeric + 3] = float(
            np.clip(
                energy_per_request / max(float(env.energy_ref_per_request), 1e-9),
                0.0,
                8.0,
            )
            / 8.0
        )
        row[numeric + 4] = float(np.clip(service_rate / peak_rps, 0.0, 4.0) / 4.0)
        rows.append(row)
    return np.asarray(rows, dtype=np.float32)


def build_action_state_selector(env):
    """Select observable state fields relevant to each concrete action."""

    n_models = int(env.n_models)
    n_servers = int(env.N)
    state_dim = int(env.observation_size())
    overload_dim = 2 * n_models + 4 if bool(env.overload_observation) else 0
    causal_workload_dim = (
        3 * n_models if bool(getattr(env, "causal_workload_features", False)) else 0
    )
    queue_distribution_dim = (
        5 * n_models if bool(env.queue_distribution_observation) else 0
    )
    base_dim = int(
        4
        + 4 * n_models
        + n_servers
        + n_servers * n_models
        + 5 * n_models * n_servers
    )
    concurrency_dim = (
        2 * n_servers + n_servers * n_models
        if hasattr(env, "server_concurrency")
        else 0
    )
    if (
        base_dim
        + overload_dim
        + causal_workload_dim
        + queue_distribution_dim
        + concurrency_dim
        != state_dim
    ):
        raise ValueError("unexpected optional observation layout")
    mix_start = 4
    recent_start = mix_start + n_models
    pending_start = recent_start + n_models
    slack_start = pending_start + n_models
    busy_start = slack_start + n_models
    busy_model_start = busy_start + n_servers
    if busy_model_start + n_servers * n_models > base_dim:
        raise ValueError("unexpected sequential observation layout")

    feature_dim = 21 + (3 if causal_workload_dim else 0) + (3 if concurrency_dim else 0)
    selectors = np.zeros(
        (int(env.action_dim), feature_dim, state_dim), dtype=np.float32
    )

    def assign(index, feature, state_index, weight=1.0):
        selectors[int(index), int(feature), int(state_index)] += float(weight)

    for action in range(int(env.action_dim)):
        model, server, _ = env.action_space.decode(action)
        for feature, state_index in enumerate((0, 1, 2, 3)):
            assign(action, feature, state_index)
        if model is None:
            for model_index in range(n_models):
                weight = 1.0 / n_models
                assign(action, 4, mix_start + model_index, weight)
                assign(action, 5, recent_start + model_index, weight)
                assign(action, 6, pending_start + model_index, weight)
                assign(action, 7, slack_start + model_index, weight)
            for server_index in range(n_servers):
                assign(action, 8, busy_start + server_index, 1.0 / n_servers)
            for server_index in range(n_servers):
                for model_index in range(n_models):
                    assign(
                        action,
                        9,
                        busy_model_start + server_index * n_models + model_index,
                        1.0 / (n_servers * n_models),
                    )
        else:
            model = int(model)
            server = int(server)
            assign(action, 4, mix_start + model)
            assign(action, 5, recent_start + model)
            assign(action, 6, pending_start + model)
            assign(action, 7, slack_start + model)
            assign(action, 8, busy_start + server)
            assign(action, 9, busy_model_start + server * n_models + model)

        if overload_dim:
            overload_start = base_dim
            if model is None:
                for model_index in range(n_models):
                    weight = 1.0 / n_models
                    assign(action, 10, overload_start + model_index, weight)
                    assign(
                        action,
                        11,
                        overload_start + n_models + model_index,
                        weight,
                    )
            else:
                assign(action, 10, overload_start + int(model))
                assign(action, 11, overload_start + n_models + int(model))
            rate_start = overload_start + 2 * n_models
            for offset in range(4):
                assign(action, 12 + offset, rate_start + offset)
        if queue_distribution_dim:
            queue_start = base_dim + overload_dim + causal_workload_dim
            if model is None:
                for model_index in range(n_models):
                    for offset in range(5):
                        assign(
                            action,
                            16 + offset,
                            queue_start + 5 * model_index + offset,
                            1.0 / n_models,
                        )
            else:
                for offset in range(5):
                    assign(
                        action,
                        16 + offset,
                        queue_start + 5 * int(model) + offset,
                    )
        if causal_workload_dim:
            causal_start = base_dim + overload_dim
            if model is None:
                for model_index in range(n_models):
                    weight = 1.0 / n_models
                    assign(action, 21, causal_start + model_index, weight)
                    assign(
                        action,
                        22,
                        causal_start + n_models + model_index,
                        weight,
                    )
                    assign(
                        action,
                        23,
                        causal_start + 2 * n_models + model_index,
                        weight,
                    )
            else:
                assign(action, 21, causal_start + int(model))
                assign(action, 22, causal_start + n_models + int(model))
                assign(action, 23, causal_start + 2 * n_models + int(model))
        if concurrency_dim:
            concurrency_start = (
                base_dim
                + overload_dim
                + causal_workload_dim
                + queue_distribution_dim
            )
            concurrency_feature_start = 24 if causal_workload_dim else 21
            active_start = concurrency_start
            interference_start = active_start + n_servers
            active_model_start = interference_start + n_servers
            if model is None:
                for server_index in range(n_servers):
                    server_weight = 1.0 / n_servers
                    assign(
                        action,
                        concurrency_feature_start,
                        active_start + server_index,
                        server_weight,
                    )
                    assign(
                        action,
                        concurrency_feature_start + 1,
                        interference_start + server_index,
                        server_weight,
                    )
                    for model_index in range(n_models):
                        assign(
                            action,
                            concurrency_feature_start + 2,
                            active_model_start
                            + server_index * n_models
                            + model_index,
                            1.0 / (n_servers * n_models),
                        )
            else:
                assign(
                    action,
                    concurrency_feature_start,
                    active_start + int(server),
                )
                assign(
                    action,
                    concurrency_feature_start + 1,
                    interference_start + int(server),
                )
                assign(
                    action,
                    concurrency_feature_start + 2,
                    active_model_start
                    + int(server) * n_models
                    + int(model),
                )
    return selectors


def build_action_component_matrix(env):
    """Encode each legal action as model, server, and batch indices."""

    batch_to_index = {
        int(value): index
        for index, value in enumerate(env.action_space.batch_sizes)
    }
    rows = []
    for action in range(int(env.action_dim)):
        model, server, batch = env.action_space.decode(action)
        if model is None:
            rows.append((-1, -1, -1))
        else:
            rows.append(
                (int(model), int(server), int(batch_to_index[int(batch)]))
            )
    return np.asarray(rows, dtype=np.int64)


class FactorizedActionActor(nn.Module):
    """Centralized actor with explicit model, route, and batch factors.

    The actor still scores the same finite legal action library. Its logits are
    composed from pairwise factors so observations from one model/server/batch
    combination can improve related actions instead of training 37 unrelated
    output coordinates.
    """

    def __init__(
        self,
        state_dim,
        history_dim,
        action_dim,
        action_components,
        n_models,
        n_servers,
        n_batches,
        hidden=192,
        history_hidden=64,
        history_mode="gru",
        factor_hidden=96,
        output_gain=0.01,
    ):
        super().__init__()
        components = np.asarray(action_components, dtype=np.int64)
        if components.shape != (int(action_dim), 3):
            raise ValueError("action_components must have shape [action_dim, 3]")
        dispatch = components[:, 0] >= 0
        if np.any(components[dispatch, 0] >= int(n_models)):
            raise ValueError("action component model index is out of range")
        if np.any(components[dispatch, 1] >= int(n_servers)):
            raise ValueError("action component server index is out of range")
        if np.any(components[dispatch, 2] >= int(n_batches)):
            raise ValueError("action component batch index is out of range")

        self.n_models = int(n_models)
        self.n_servers = int(n_servers)
        self.n_batches = int(n_batches)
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
        context_dim = int(hidden) + int(history_hidden)
        self.factor_context = nn.Sequential(
            nn.Linear(context_dim, int(factor_hidden)),
            nn.LayerNorm(int(factor_hidden)),
            nn.ReLU(),
        )
        self.wait_head = nn.Linear(int(factor_hidden), 1)
        self.model_head = nn.Linear(int(factor_hidden), self.n_models)
        self.model_server_head = nn.Linear(
            int(factor_hidden), self.n_models * self.n_servers
        )
        self.model_batch_head = nn.Linear(
            int(factor_hidden), self.n_models * self.n_batches
        )
        self.server_batch_head = nn.Linear(
            int(factor_hidden), self.n_servers * self.n_batches
        )
        self.register_buffer(
            "action_components", torch.as_tensor(components, dtype=torch.long)
        )

        for module in self.modules():
            if isinstance(module, nn.Linear):
                nn.init.orthogonal_(module.weight, gain=np.sqrt(2.0))
                nn.init.zeros_(module.bias)
        for head in (
            self.wait_head,
            self.model_head,
            self.model_server_head,
            self.model_batch_head,
            self.server_batch_head,
        ):
            nn.init.orthogonal_(head.weight, gain=float(output_gain))

    def forward(self, states, histories, history_lengths):
        state_features = self.state_encoder(states)
        history_features = self.history_encoder(histories, history_lengths)
        context = self.factor_context(
            torch.cat([state_features, history_features], dim=-1)
        )
        wait_score = self.wait_head(context)
        model_scores = self.model_head(context)
        model_server_scores = self.model_server_head(context).reshape(
            -1, self.n_models, self.n_servers
        )
        model_batch_scores = self.model_batch_head(context).reshape(
            -1, self.n_models, self.n_batches
        )
        server_batch_scores = self.server_batch_head(context).reshape(
            -1, self.n_servers, self.n_batches
        )

        components = self.action_components
        model = components[:, 0].clamp_min(0)
        server = components[:, 1].clamp_min(0)
        batch = components[:, 2].clamp_min(0)
        dispatch_scores = (
            model_scores[:, model]
            + model_server_scores[:, model, server]
            + model_batch_scores[:, model, batch]
            + server_batch_scores[:, server, batch]
        )
        wait = (components[:, 0] < 0)[None, :]
        return torch.where(wait, wait_score.expand_as(dispatch_scores), dispatch_scores)


class HierarchicalNormalizedActionActor(nn.Module):
    """Single centralized actor with normalized scheduling decisions.

    Its returned values are log-probability-shaped logits for a dispatch gate,
    a DNN selector, and a conditional server/batch selector. A later action
    mask can still remove infeasible concrete actions without changing the SAC
    interface.
    """

    def __init__(
        self,
        state_dim,
        history_dim,
        action_dim,
        action_components,
        n_models,
        n_servers,
        n_batches,
        hidden=192,
        history_hidden=64,
        history_mode="gru",
        factor_hidden=96,
        output_gain=0.01,
    ):
        super().__init__()
        components = np.asarray(action_components, dtype=np.int64)
        if components.shape != (int(action_dim), 3):
            raise ValueError("action_components must have shape [action_dim, 3]")
        dispatch = components[:, 0] >= 0
        limits = (int(n_models), int(n_servers), int(n_batches))
        for column, limit in enumerate(limits):
            if np.any(components[dispatch, column] >= limit):
                raise ValueError("action component index is out of range")

        self.n_models = int(n_models)
        self.n_servers = int(n_servers)
        self.n_batches = int(n_batches)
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
        self.factor_context = nn.Sequential(
            nn.Linear(int(hidden) + int(history_hidden), int(factor_hidden)),
            nn.LayerNorm(int(factor_hidden)),
            nn.ReLU(),
        )
        self.dispatch_gate_head = nn.Linear(int(factor_hidden), 2)
        self.model_head = nn.Linear(int(factor_hidden), self.n_models)
        self.model_server_head = nn.Linear(
            int(factor_hidden), self.n_models * self.n_servers
        )
        self.model_batch_head = nn.Linear(
            int(factor_hidden), self.n_models * self.n_batches
        )
        self.server_batch_head = nn.Linear(
            int(factor_hidden), self.n_servers * self.n_batches
        )
        self.register_buffer(
            "action_components", torch.as_tensor(components, dtype=torch.long)
        )
        for module in self.modules():
            if isinstance(module, nn.Linear):
                nn.init.orthogonal_(module.weight, gain=np.sqrt(2.0))
                nn.init.zeros_(module.bias)
        for head in (
            self.dispatch_gate_head,
            self.model_head,
            self.model_server_head,
            self.model_batch_head,
            self.server_batch_head,
        ):
            nn.init.orthogonal_(head.weight, gain=float(output_gain))

    def forward(self, states, histories, history_lengths):
        context = self.factor_context(
            torch.cat(
                [
                    self.state_encoder(states),
                    self.history_encoder(histories, history_lengths),
                ],
                dim=-1,
            )
        )
        gate_log_prob = F.log_softmax(self.dispatch_gate_head(context), dim=-1)
        model_log_prob = F.log_softmax(self.model_head(context), dim=-1)
        model_server = self.model_server_head(context).reshape(
            -1, self.n_models, self.n_servers, 1
        )
        model_batch = self.model_batch_head(context).reshape(
            -1, self.n_models, 1, self.n_batches
        )
        server_batch = self.server_batch_head(context).reshape(
            -1, 1, self.n_servers, self.n_batches
        )
        option_scores = model_server + model_batch + server_batch
        option_log_prob = F.log_softmax(
            option_scores.flatten(start_dim=2), dim=-1
        ).reshape(-1, self.n_models, self.n_servers, self.n_batches)

        components = self.action_components
        model = components[:, 0].clamp_min(0)
        server = components[:, 1].clamp_min(0)
        batch = components[:, 2].clamp_min(0)
        dispatch_log_prob = (
            gate_log_prob[:, 1, None]
            + model_log_prob[:, model]
            + option_log_prob[:, model, server, batch]
        )
        wait = (components[:, 0] < 0)[None, :]
        wait_log_prob = gate_log_prob[:, 0, None].expand_as(dispatch_log_prob)
        return torch.where(wait, wait_log_prob, dispatch_log_prob)


class ActionConditionedResidualNetwork(nn.Module):
    """Preserve a flat policy/Q head and add a shared action-semantic scorer."""

    def __init__(
        self,
        state_dim,
        history_dim,
        action_dim,
        action_features,
        hidden=192,
        history_hidden=64,
        history_mode="gru",
        action_hidden=96,
        output_gain=1.0,
        residual_scale=1.0,
    ):
        super().__init__()
        action_features = np.asarray(action_features, dtype=np.float32)
        if action_features.ndim != 2 or action_features.shape[0] != int(action_dim):
            raise ValueError("action_features must have shape [action_dim, feature_dim]")
        self.base = HistoryConditionedNetwork(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
            output_gain=output_gain,
        )
        context_dim = int(hidden) + int(history_hidden)
        action_hidden = int(action_hidden)
        self.context_encoder = nn.Sequential(
            nn.Linear(context_dim, action_hidden),
            nn.LayerNorm(action_hidden),
            nn.ReLU(),
        )
        self.action_encoder = nn.Sequential(
            nn.Linear(action_features.shape[1], action_hidden),
            nn.LayerNorm(action_hidden),
            nn.ReLU(),
            nn.Linear(action_hidden, action_hidden),
            nn.ReLU(),
        )
        self.residual_head = nn.Sequential(
            nn.Linear(4 * action_hidden, action_hidden),
            nn.ReLU(),
            nn.Linear(action_hidden, 1),
        )
        self.residual_scale = float(residual_scale)
        self.register_buffer(
            "action_features", torch.as_tensor(action_features, dtype=torch.float32)
        )
        for module in (self.context_encoder, self.action_encoder, self.residual_head):
            for layer in module.modules():
                if isinstance(layer, nn.Linear):
                    nn.init.orthogonal_(layer.weight, gain=np.sqrt(2.0))
                    nn.init.zeros_(layer.bias)
        # Exact behavioral compatibility at initialization.
        nn.init.zeros_(self.residual_head[-1].weight)
        nn.init.zeros_(self.residual_head[-1].bias)

    def forward(self, states, histories, history_lengths):
        state_features = self.base.state_encoder(states)
        history_features = self.base.history_encoder(histories, history_lengths)
        context = torch.cat([state_features, history_features], dim=-1)
        base_scores = self.base.head(context)
        context_features = self.context_encoder(context)[:, None, :]
        action_features = self.action_encoder(self.action_features)[None, :, :]
        context_features = context_features.expand(-1, action_features.shape[1], -1)
        action_features = action_features.expand(context_features.shape[0], -1, -1)
        pair = torch.cat(
            [
                context_features,
                action_features,
                context_features * action_features,
                torch.abs(context_features - action_features),
            ],
            dim=-1,
        )
        residual = self.residual_head(pair).squeeze(-1)
        return base_scores + self.residual_scale * residual


class ActionAlignedQNetwork(nn.Module):
    """Add an action-local dynamic-state residual to an existing Q network."""

    def __init__(
        self,
        state_dim,
        history_dim,
        action_dim,
        action_features,
        action_state_selector,
        hidden=192,
        history_hidden=64,
        history_mode="gru",
        action_hidden=96,
        residual_scale=1.0,
        dueling=False,
    ):
        super().__init__()
        action_features = np.asarray(action_features, dtype=np.float32)
        selector = np.asarray(action_state_selector, dtype=np.float32)
        expected = (int(action_dim), selector.shape[1], int(state_dim))
        if selector.ndim != 3 or selector.shape != expected:
            raise ValueError(
                "action_state_selector must have shape [action_dim, feature_dim, state_dim]"
            )
        self.base = ActionConditionedResidualNetwork(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            action_features=action_features,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
            action_hidden=action_hidden,
            output_gain=1.0,
            residual_scale=residual_scale,
        )
        context_dim = int(hidden) + int(history_hidden)
        action_hidden = int(action_hidden)
        self.context_encoder = nn.Sequential(
            nn.Linear(context_dim, action_hidden), nn.LayerNorm(action_hidden), nn.ReLU()
        )
        self.static_encoder = nn.Sequential(
            nn.Linear(action_features.shape[1], action_hidden),
            nn.LayerNorm(action_hidden),
            nn.ReLU(),
        )
        self.dynamic_encoder = nn.Sequential(
            nn.Linear(selector.shape[1], action_hidden),
            nn.LayerNorm(action_hidden),
            nn.ReLU(),
        )
        self.aligned_head = nn.Sequential(
            nn.Linear(6 * action_hidden, action_hidden),
            nn.ReLU(),
            nn.Linear(action_hidden, 1),
        )
        self.residual_scale = float(residual_scale)
        self.dueling = bool(dueling)
        self.register_buffer(
            "action_features", torch.as_tensor(action_features, dtype=torch.float32)
        )
        self.register_buffer(
            "action_state_selector", torch.as_tensor(selector, dtype=torch.float32)
        )
        for module in (
            self.context_encoder,
            self.static_encoder,
            self.dynamic_encoder,
            self.aligned_head,
        ):
            for layer in module.modules():
                if isinstance(layer, nn.Linear):
                    nn.init.orthogonal_(layer.weight, gain=np.sqrt(2.0))
                    nn.init.zeros_(layer.bias)
        nn.init.zeros_(self.aligned_head[-1].weight)
        nn.init.zeros_(self.aligned_head[-1].bias)

    def forward(self, states, histories, history_lengths):
        base_scores = self.base(states, histories, history_lengths)
        state_features = self.base.base.state_encoder(states)
        history_features = self.base.base.history_encoder(histories, history_lengths)
        context = self.context_encoder(
            torch.cat([state_features, history_features], dim=-1)
        )[:, None, :]
        static = self.static_encoder(self.action_features)[None, :, :]
        dynamic_raw = torch.einsum(
            "bs,afs->baf", states, self.action_state_selector
        )
        dynamic = self.dynamic_encoder(dynamic_raw)
        context = context.expand(-1, static.shape[1], -1)
        static = static.expand(context.shape[0], -1, -1)
        aligned = torch.cat(
            [
                context,
                static,
                dynamic,
                context * static,
                context * dynamic,
                static * dynamic,
            ],
            dim=-1,
        )
        residual = self.aligned_head(aligned).squeeze(-1)
        if self.dueling:
            value = base_scores.mean(dim=-1, keepdim=True)
            advantage = residual - residual.mean(dim=-1, keepdim=True)
            return value + self.residual_scale * advantage
        return base_scores + self.residual_scale * residual


def smooth_pressure_gate(queue_pressure, low=0.55, high=0.80):
    """Smoothly activate an overload-only value correction from observed pressure."""

    low = float(low)
    high = float(high)
    if low < 0.0 or high <= low:
        raise ValueError("pressure gate bounds must satisfy 0 <= low < high")
    position = ((queue_pressure - low) / (high - low)).clamp(0.0, 1.0)
    return position.pow(2) * (3.0 - 2.0 * position)


class PressureGatedActionAlignedQNetwork(nn.Module):
    """Frozen general Q plus a zero-init correction active only under overload."""

    def __init__(
        self,
        state_dim,
        history_dim,
        action_dim,
        action_features,
        action_state_selector,
        hidden=192,
        history_hidden=64,
        history_mode="gru",
        action_hidden=96,
        residual_scale=1.0,
        pressure_low=0.55,
        pressure_high=0.80,
    ):
        super().__init__()
        self.base = ActionAlignedQNetwork(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            action_features=action_features,
            action_state_selector=action_state_selector,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
            action_hidden=action_hidden,
            residual_scale=residual_scale,
            dueling=False,
        )
        self.overload = ActionConditionedResidualNetwork(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            action_features=action_features,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
            action_hidden=action_hidden,
            output_gain=1.0,
            residual_scale=residual_scale,
        )
        self.pressure_low = float(pressure_low)
        self.pressure_high = float(pressure_high)
        smooth_pressure_gate(
            torch.zeros(1), low=self.pressure_low, high=self.pressure_high
        )
        # The new branch must preserve the warm-started Q exactly at step zero.
        nn.init.zeros_(self.overload.base.head[-1].weight)
        nn.init.zeros_(self.overload.base.head[-1].bias)
        nn.init.zeros_(self.overload.residual_head[-1].weight)
        nn.init.zeros_(self.overload.residual_head[-1].bias)

    def freeze_base(self):
        for parameter in self.base.parameters():
            parameter.requires_grad_(False)

    def forward(self, states, histories, history_lengths, queue_pressure):
        base_scores = self.base(states, histories, history_lengths)
        correction = self.overload(states, histories, history_lengths)
        gate = smooth_pressure_gate(
            queue_pressure,
            low=self.pressure_low,
            high=self.pressure_high,
        )
        return base_scores + gate[:, None] * correction


class LoadGatedOverloadActor(nn.Module):
    """Frozen W1 actor plus a zero-init expert gated by causal offered load."""

    def __init__(
        self,
        state_dim,
        history_dim,
        action_dim,
        action_features,
        hidden=192,
        history_hidden=64,
        history_mode="gru",
        action_hidden=96,
        residual_scale=1.0,
        load_feature_index=1,
        load_low=0.78,
        load_high=0.90,
        freeze_base=True,
    ):
        super().__init__()
        common = dict(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            action_features=action_features,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
            action_hidden=action_hidden,
            residual_scale=residual_scale,
        )
        self.base = ActionConditionedResidualNetwork(**common, output_gain=0.01)
        self.overload = ActionConditionedResidualNetwork(**common, output_gain=1.0)
        self.load_feature_index = int(load_feature_index)
        self.load_low = float(load_low)
        self.load_high = float(load_high)
        if not 0 <= self.load_feature_index < int(state_dim):
            raise ValueError("load feature index is outside the actor state")
        smooth_pressure_gate(
            torch.zeros(1), low=self.load_low, high=self.load_high
        )
        nn.init.zeros_(self.overload.base.head[-1].weight)
        nn.init.zeros_(self.overload.base.head[-1].bias)
        nn.init.zeros_(self.overload.residual_head[-1].weight)
        nn.init.zeros_(self.overload.residual_head[-1].bias)
        self.base_frozen = bool(freeze_base)
        if self.base_frozen:
            self.freeze_base()

    def freeze_base(self):
        for parameter in self.base.parameters():
            parameter.requires_grad_(False)

    def forward(self, states, histories, history_lengths):
        base_logits = self.base(states, histories, history_lengths)
        correction = self.overload(states, histories, history_lengths)
        load = states[:, self.load_feature_index]
        gate = smooth_pressure_gate(load, low=self.load_low, high=self.load_high)
        return base_logits + gate[:, None] * correction


class SoftLoadMixtureActor(nn.Module):
    """Shared encoder with softly routed low/mid/high load policy heads.

    Routing uses the causal offered-load feature already present in the actor
    observation. A learned residual can refine the smooth load prior from the
    remaining observable state/history context, but no true simulator rho is
    consumed.
    """

    def __init__(
        self,
        state_dim,
        history_dim,
        action_dim,
        action_features,
        hidden=192,
        history_hidden=64,
        history_mode="gru",
        action_hidden=96,
        residual_scale=1.0,
        load_feature_index=1,
        load_centers=(0.45, 0.675, 0.875),
        gate_temperature=0.12,
        gate_prior_strength=1.0,
        gate_residual_scale=0.5,
    ):
        super().__init__()
        action_features = np.asarray(action_features, dtype=np.float32)
        if action_features.ndim != 2 or action_features.shape[0] != int(action_dim):
            raise ValueError("action_features must have shape [action_dim, feature_dim]")
        centers = np.asarray(load_centers, dtype=np.float32)
        if centers.shape != (3,) or np.any(np.diff(centers) <= 0.0):
            raise ValueError("soft-load MoE requires three increasing load centers")
        if float(gate_temperature) <= 0.0:
            raise ValueError("MoE gate temperature must be positive")
        if not 0 <= int(load_feature_index) < int(state_dim):
            raise ValueError("load feature index is outside the actor state")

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
        context_dim = int(hidden) + int(history_hidden)
        action_hidden = int(action_hidden)
        self.context_encoder = nn.Sequential(
            nn.Linear(context_dim, action_hidden),
            nn.LayerNorm(action_hidden),
            nn.ReLU(),
        )
        self.action_encoder = nn.Sequential(
            nn.Linear(action_features.shape[1], action_hidden),
            nn.LayerNorm(action_hidden),
            nn.ReLU(),
            nn.Linear(action_hidden, action_hidden),
            nn.ReLU(),
        )
        self.expert_flat_heads = nn.ModuleList(
            [
                nn.Sequential(
                    nn.Linear(context_dim, int(hidden)),
                    nn.ReLU(),
                    nn.Linear(int(hidden), int(action_dim)),
                )
                for _ in range(3)
            ]
        )
        self.expert_residual_heads = nn.ModuleList(
            [
                nn.Sequential(
                    nn.Linear(4 * action_hidden, action_hidden),
                    nn.ReLU(),
                    nn.Linear(action_hidden, 1),
                )
                for _ in range(3)
            ]
        )
        self.gate_residual = nn.Sequential(
            nn.Linear(context_dim, action_hidden),
            nn.ReLU(),
            nn.Linear(action_hidden, 3),
        )
        self.residual_scale = float(residual_scale)
        self.load_feature_index = int(load_feature_index)
        self.gate_temperature = float(gate_temperature)
        self.gate_prior_strength = float(gate_prior_strength)
        self.gate_residual_scale = float(gate_residual_scale)
        self.register_buffer(
            "action_features", torch.as_tensor(action_features, dtype=torch.float32)
        )
        self.register_buffer(
            "load_centers", torch.as_tensor(centers, dtype=torch.float32)
        )

        for module in self.modules():
            if isinstance(module, nn.Linear):
                nn.init.orthogonal_(module.weight, gain=np.sqrt(2.0))
                nn.init.zeros_(module.bias)
        for head in self.expert_flat_heads:
            nn.init.orthogonal_(head[-1].weight, gain=0.01)
        for head in self.expert_residual_heads:
            nn.init.zeros_(head[-1].weight)
            nn.init.zeros_(head[-1].bias)
        # Start with the physically interpretable smooth load prior. The gate
        # then learns contextual corrections jointly with all expert heads.
        nn.init.zeros_(self.gate_residual[-1].weight)
        nn.init.zeros_(self.gate_residual[-1].bias)

    def _context(self, states, histories, history_lengths):
        state_features = self.state_encoder(states)
        history_features = self.history_encoder(histories, history_lengths)
        return torch.cat([state_features, history_features], dim=-1)

    def gate_probabilities_from_context(self, states, context):
        load = states[:, self.load_feature_index]
        distance = (load[:, None] - self.load_centers[None, :]) / self.gate_temperature
        prior_logits = -0.5 * distance.square()
        learned_logits = self.gate_residual(context)
        logits = (
            self.gate_prior_strength * prior_logits
            + self.gate_residual_scale * learned_logits
        )
        return torch.softmax(logits, dim=-1)

    def gate_probabilities(self, states, histories, history_lengths):
        context = self._context(states, histories, history_lengths)
        return self.gate_probabilities_from_context(states, context)

    def forward(self, states, histories, history_lengths):
        context = self._context(states, histories, history_lengths)
        gate = self.gate_probabilities_from_context(states, context)
        self.last_gate_probabilities = gate.detach()
        context_action = self.context_encoder(context)[:, None, :]
        action = self.action_encoder(self.action_features)[None, :, :]
        context_action = context_action.expand(-1, action.shape[1], -1)
        action = action.expand(context_action.shape[0], -1, -1)
        pair = torch.cat(
            [
                context_action,
                action,
                context_action * action,
                torch.abs(context_action - action),
            ],
            dim=-1,
        )
        expert_logits = []
        for flat_head, residual_head in zip(
            self.expert_flat_heads, self.expert_residual_heads
        ):
            flat = flat_head(context)
            residual = residual_head(pair).squeeze(-1)
            expert_logits.append(flat + self.residual_scale * residual)
        stacked = torch.stack(expert_logits, dim=1)
        return (gate[:, :, None] * stacked).sum(dim=1)


class ActionConditionedHistorySAC(HistoryAwareMaskedDiscreteSAC):
    """History-aware SAC with zero-init action-semantic actor and twin-Q residuals."""

    def __init__(
        self,
        state_dim,
        history_dim,
        action_dim,
        action_features,
        hidden=192,
        history_hidden=64,
        history_mode="gru",
        action_hidden=96,
        residual_scale=1.0,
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
        super().__init__(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
            actor_lr=actor_lr,
            critic_lr=critic_lr,
            alpha_lr=alpha_lr,
            alpha_init=alpha_init,
            target_entropy_ratio=target_entropy_ratio,
            gamma=gamma,
            time_discount_rate=time_discount_rate,
            tau=tau,
            max_grad_norm=max_grad_norm,
            device=device,
        )
        common = dict(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            action_features=action_features,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
            action_hidden=action_hidden,
            residual_scale=residual_scale,
        )
        self.action_hidden = int(action_hidden)
        self.residual_scale = float(residual_scale)
        self.actor = ActionConditionedResidualNetwork(
            **common, output_gain=0.01
        ).to(self.device)
        self.q1 = ActionConditionedResidualNetwork(**common, output_gain=1.0).to(
            self.device
        )
        self.q2 = ActionConditionedResidualNetwork(**common, output_gain=1.0).to(
            self.device
        )
        self.target_q1 = copy.deepcopy(self.q1).to(self.device).eval()
        self.target_q2 = copy.deepcopy(self.q2).to(self.device).eval()
        self.actor_optimizer = torch.optim.Adam(
            self.actor.parameters(), lr=float(actor_lr)
        )
        self.q_optimizer = torch.optim.Adam(
            list(self.q1.parameters()) + list(self.q2.parameters()),
            lr=float(critic_lr),
        )
        self.reference_actor = None

    def initialize_from_history(self, state):
        """Load the current HistoryGRU policy/Q exactly into each base network."""

        self.actor.base.load_state_dict(state["actor"])
        self.q1.base.load_state_dict(state["q1"])
        self.q2.base.load_state_dict(state["q2"])
        self.target_q1.base.load_state_dict(state.get("target_q1", state["q1"]))
        self.target_q2.base.load_state_dict(state.get("target_q2", state["q2"]))
        if "log_alpha" in state:
            with torch.no_grad():
                self.log_alpha.copy_(state["log_alpha"].to(self.device))

    @staticmethod
    def _load_expanded_network(target, source_state):
        """Load a smaller observation encoder and zero-init new input columns."""

        target_state = target.state_dict()
        expansion_key = "base.state_encoder.0.weight"
        for key, source in source_state.items():
            if key not in target_state:
                raise ValueError("expanded warmstart has an unknown key: %s" % key)
            destination = target_state[key]
            source = source.to(device=destination.device, dtype=destination.dtype)
            if destination.shape == source.shape:
                destination.copy_(source)
            elif (
                key == expansion_key
                and destination.ndim == 2
                and source.ndim == 2
                and destination.shape[0] == source.shape[0]
                and destination.shape[1] > source.shape[1]
            ):
                destination.zero_()
                destination[:, : source.shape[1]].copy_(source)
            else:
                raise ValueError(
                    "unsupported expanded warmstart shape for %s: %s -> %s"
                    % (key, tuple(source.shape), tuple(destination.shape))
                )
        target.load_state_dict(target_state)

    def initialize_from_expanded_action_conditioned(self, state):
        """Preserve an existing P10 agent while adding observable state inputs."""

        for target, key in (
            (self.actor, "actor"),
            (self.q1, "q1"),
            (self.q2, "q2"),
            (self.target_q1, "target_q1"),
            (self.target_q2, "target_q2"),
        ):
            source_key = key if key in state else key.replace("target_", "")
            self._load_expanded_network(target, state[source_key])
        if "log_alpha" in state:
            with torch.no_grad():
                self.log_alpha.copy_(state["log_alpha"].to(self.device))

    def initialize_from_feedforward(self, state):
        for target, key in (
            (self.actor.base, "actor"),
            (self.q1.base, "q1"),
            (self.q2.base, "q2"),
        ):
            self._initialize_network_from_feedforward(target, state[key])
        self._initialize_network_from_feedforward(
            self.target_q1.base, state.get("target_q1", state["q1"])
        )
        self._initialize_network_from_feedforward(
            self.target_q2.base, state.get("target_q2", state["q2"])
        )
        if "log_alpha" in state:
            with torch.no_grad():
                self.log_alpha.copy_(state["log_alpha"].to(self.device))

    def state_dict(self):
        state = super().state_dict()
        state.update(
            {
                "architecture": "action_conditioned_residual",
                "action_hidden": self.action_hidden,
                "residual_scale": self.residual_scale,
            }
        )
        return state


class AlignedCriticActionConditionedHistorySAC(ActionConditionedHistorySAC):
    """Action-conditioned actor with action-local twin critics."""

    def __init__(
        self,
        state_dim,
        history_dim,
        action_dim,
        action_features,
        action_state_selector,
        hidden=192,
        history_hidden=64,
        history_mode="gru",
        action_hidden=96,
        residual_scale=1.0,
        dueling_critic=False,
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
        super().__init__(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            action_features=action_features,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
            action_hidden=action_hidden,
            residual_scale=residual_scale,
            actor_lr=actor_lr,
            critic_lr=critic_lr,
            alpha_lr=alpha_lr,
            alpha_init=alpha_init,
            target_entropy_ratio=target_entropy_ratio,
            gamma=gamma,
            time_discount_rate=time_discount_rate,
            tau=tau,
            max_grad_norm=max_grad_norm,
            device=device,
        )
        common = dict(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            action_features=action_features,
            action_state_selector=action_state_selector,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
            action_hidden=action_hidden,
            residual_scale=residual_scale,
            dueling=dueling_critic,
        )
        self.q1 = ActionAlignedQNetwork(**common).to(self.device)
        self.q2 = ActionAlignedQNetwork(**common).to(self.device)
        self.target_q1 = copy.deepcopy(self.q1).to(self.device).eval()
        self.target_q2 = copy.deepcopy(self.q2).to(self.device).eval()
        self.q_optimizer = torch.optim.Adam(
            list(self.q1.parameters()) + list(self.q2.parameters()),
            lr=float(critic_lr),
        )
        self.dueling_critic = bool(dueling_critic)

    def initialize_from_action_conditioned(self, state):
        """Load a P10 actor/Q exactly; aligned Q residuals start at zero."""

        self.actor.load_state_dict(state["actor"])
        self.q1.base.load_state_dict(state["q1"])
        self.q2.base.load_state_dict(state["q2"])
        self.target_q1.base.load_state_dict(state.get("target_q1", state["q1"]))
        self.target_q2.base.load_state_dict(state.get("target_q2", state["q2"]))
        if "log_alpha" in state:
            with torch.no_grad():
                self.log_alpha.copy_(state["log_alpha"].to(self.device))

    def initialize_from_expanded_action_conditioned(self, state):
        """Expand observable state inputs while adding aligned Q residuals."""

        self._load_expanded_network(self.actor, state["actor"])
        self._load_expanded_network(self.q1.base, state["q1"])
        self._load_expanded_network(self.q2.base, state["q2"])
        self._load_expanded_network(
            self.target_q1.base, state.get("target_q1", state["q1"])
        )
        self._load_expanded_network(
            self.target_q2.base, state.get("target_q2", state["q2"])
        )
        if "log_alpha" in state:
            with torch.no_grad():
                self.log_alpha.copy_(state["log_alpha"].to(self.device))

    def state_dict(self):
        state = super().state_dict()
        state["architecture"] = (
            "action_aligned_dueling_critic"
            if self.dueling_critic
            else "action_aligned_critic"
        )
        return state


class SoftLoadMixtureActorAlignedCriticSAC(
    AlignedCriticActionConditionedHistorySAC
):
    """Soft low/mid/high policy experts with one shared aligned twin critic."""

    def __init__(
        self,
        state_dim,
        history_dim,
        action_dim,
        action_features,
        action_state_selector,
        hidden=192,
        history_hidden=64,
        history_mode="gru",
        action_hidden=96,
        residual_scale=1.0,
        moe_load_feature_index=1,
        moe_load_centers=(0.45, 0.675, 0.875),
        moe_gate_temperature=0.12,
        moe_gate_prior_strength=1.0,
        moe_gate_residual_scale=0.5,
        dueling_critic=False,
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
        super().__init__(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            action_features=action_features,
            action_state_selector=action_state_selector,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
            action_hidden=action_hidden,
            residual_scale=residual_scale,
            dueling_critic=dueling_critic,
            actor_lr=actor_lr,
            critic_lr=critic_lr,
            alpha_lr=alpha_lr,
            alpha_init=alpha_init,
            target_entropy_ratio=target_entropy_ratio,
            gamma=gamma,
            time_discount_rate=time_discount_rate,
            tau=tau,
            max_grad_norm=max_grad_norm,
            device=device,
        )
        self.actor = SoftLoadMixtureActor(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            action_features=action_features,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
            action_hidden=action_hidden,
            residual_scale=residual_scale,
            load_feature_index=moe_load_feature_index,
            load_centers=moe_load_centers,
            gate_temperature=moe_gate_temperature,
            gate_prior_strength=moe_gate_prior_strength,
            gate_residual_scale=moe_gate_residual_scale,
        ).to(self.device)
        self.actor_optimizer = torch.optim.Adam(
            self.actor.parameters(), lr=float(actor_lr)
        )
        self.moe_load_feature_index = int(moe_load_feature_index)
        self.moe_load_centers = tuple(float(value) for value in moe_load_centers)
        self.moe_gate_temperature = float(moe_gate_temperature)
        self.moe_gate_prior_strength = float(moe_gate_prior_strength)
        self.moe_gate_residual_scale = float(moe_gate_residual_scale)
        self.reference_actor = None

    def state_dict(self):
        state = super().state_dict()
        state.update(
            {
                "architecture": "soft_load_moe_actor_action_aligned_critic",
                "moe_load_feature_index": self.moe_load_feature_index,
                "moe_load_centers": self.moe_load_centers,
                "moe_gate_temperature": self.moe_gate_temperature,
                "moe_gate_prior_strength": self.moe_gate_prior_strength,
                "moe_gate_residual_scale": self.moe_gate_residual_scale,
            }
        )
        return state


class PressureGatedAlignedCriticSAC(AlignedCriticActionConditionedHistorySAC):
    """Preserve the W1 critic and learn an overload-only Q correction."""

    def __init__(
        self,
        state_dim,
        history_dim,
        action_dim,
        action_features,
        action_state_selector,
        hidden=192,
        history_hidden=64,
        history_mode="gru",
        action_hidden=96,
        residual_scale=1.0,
        pressure_low=0.55,
        pressure_high=0.80,
        joint_train_base=False,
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
        **unused,
    ):
        super().__init__(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            action_features=action_features,
            action_state_selector=action_state_selector,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
            action_hidden=action_hidden,
            residual_scale=residual_scale,
            dueling_critic=False,
            actor_lr=actor_lr,
            critic_lr=critic_lr,
            alpha_lr=alpha_lr,
            alpha_init=alpha_init,
            target_entropy_ratio=target_entropy_ratio,
            gamma=gamma,
            time_discount_rate=time_discount_rate,
            tau=tau,
            max_grad_norm=max_grad_norm,
            device=device,
        )
        del unused
        common = dict(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            action_features=action_features,
            action_state_selector=action_state_selector,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
            action_hidden=action_hidden,
            residual_scale=residual_scale,
            pressure_low=pressure_low,
            pressure_high=pressure_high,
        )
        self.q1 = PressureGatedActionAlignedQNetwork(**common).to(self.device)
        self.q2 = PressureGatedActionAlignedQNetwork(**common).to(self.device)
        self.target_q1 = copy.deepcopy(self.q1).to(self.device).eval()
        self.target_q2 = copy.deepcopy(self.q2).to(self.device).eval()
        self.pressure_low = float(pressure_low)
        self.pressure_high = float(pressure_high)
        self.joint_train_base = bool(joint_train_base)
        if not self.joint_train_base:
            self._freeze_general_critics()
        critic_parameters = (
            list(self.q1.parameters()) + list(self.q2.parameters())
            if self.joint_train_base
            else list(self.q1.overload.parameters())
            + list(self.q2.overload.parameters())
        )
        self.q_optimizer = torch.optim.Adam(
            critic_parameters,
            lr=float(critic_lr),
        )

    def _freeze_general_critics(self):
        for network in (self.q1, self.q2, self.target_q1, self.target_q2):
            network.freeze_base()

    def initialize_from_aligned(self, state):
        """Load the W1 actor/general critics; overload corrections remain zero."""

        self.actor.load_state_dict(state["actor"])
        self.q1.base.load_state_dict(state["q1"])
        self.q2.base.load_state_dict(state["q2"])
        self.target_q1.base.load_state_dict(state.get("target_q1", state["q1"]))
        self.target_q2.base.load_state_dict(state.get("target_q2", state["q2"]))
        if "log_alpha" in state:
            with torch.no_grad():
                self.log_alpha.copy_(state["log_alpha"].to(self.device))
        if not self.joint_train_base:
            self._freeze_general_critics()

    def _critic_forward(
        self,
        network,
        states,
        histories,
        history_lengths,
        queue_pressures,
    ):
        return network(
            states,
            histories,
            history_lengths,
            queue_pressures,
        )

    def state_dict(self):
        state = super().state_dict()
        state.update(
            {
                "architecture": "pressure_gated_action_aligned_critic",
                "pressure_low": self.pressure_low,
                "pressure_high": self.pressure_high,
                "joint_train_base": self.joint_train_base,
            }
        )
        return state


class LoadGatedActorPressureCriticSAC(PressureGatedAlignedCriticSAC):
    """W1-preserving actor and critic with deployable overload-only experts."""

    def __init__(
        self,
        state_dim,
        history_dim,
        action_dim,
        action_features,
        action_state_selector,
        hidden=192,
        history_hidden=64,
        history_mode="gru",
        action_hidden=96,
        residual_scale=1.0,
        pressure_low=0.55,
        pressure_high=0.80,
        actor_load_low=0.78,
        actor_load_high=0.90,
        joint_train_base=False,
        joint_base_actor_lr=None,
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
        **unused,
    ):
        super().__init__(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            action_features=action_features,
            action_state_selector=action_state_selector,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
            action_hidden=action_hidden,
            residual_scale=residual_scale,
            pressure_low=pressure_low,
            pressure_high=pressure_high,
            joint_train_base=joint_train_base,
            actor_lr=actor_lr,
            critic_lr=critic_lr,
            alpha_lr=alpha_lr,
            alpha_init=alpha_init,
            target_entropy_ratio=target_entropy_ratio,
            gamma=gamma,
            time_discount_rate=time_discount_rate,
            tau=tau,
            max_grad_norm=max_grad_norm,
            device=device,
        )
        del unused
        self.actor = LoadGatedOverloadActor(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            action_features=action_features,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
            action_hidden=action_hidden,
            residual_scale=residual_scale,
            load_low=actor_load_low,
            load_high=actor_load_high,
            freeze_base=not bool(joint_train_base),
        ).to(self.device)
        self.actor_load_low = float(actor_load_low)
        self.actor_load_high = float(actor_load_high)
        self.joint_train_base = bool(joint_train_base)
        self.joint_base_actor_lr = (
            float(actor_lr)
            if joint_base_actor_lr is None
            else float(joint_base_actor_lr)
        )
        if self.joint_train_base:
            actor_parameters = [
                {
                    "params": self.actor.base.parameters(),
                    "lr": self.joint_base_actor_lr,
                },
                {
                    "params": self.actor.overload.parameters(),
                    "lr": float(actor_lr),
                },
            ]
            self.actor_optimizer = torch.optim.Adam(actor_parameters)
        else:
            self.actor_optimizer = torch.optim.Adam(
                self.actor.overload.parameters(), lr=float(actor_lr)
            )
        self.reference_actor = None

    def initialize_from_aligned(self, state):
        self.actor.base.load_state_dict(state["actor"])
        self.q1.base.load_state_dict(state["q1"])
        self.q2.base.load_state_dict(state["q2"])
        self.target_q1.base.load_state_dict(state.get("target_q1", state["q1"]))
        self.target_q2.base.load_state_dict(state.get("target_q2", state["q2"]))
        if "log_alpha" in state:
            with torch.no_grad():
                self.log_alpha.copy_(state["log_alpha"].to(self.device))
        if not self.joint_train_base:
            self.actor.freeze_base()
            self._freeze_general_critics()

    def state_dict(self):
        state = super().state_dict()
        state.update(
            {
                "architecture": "load_gated_actor_pressure_critic",
                "actor_load_low": self.actor_load_low,
                "actor_load_high": self.actor_load_high,
                "joint_train_base": self.joint_train_base,
                "joint_base_actor_lr": self.joint_base_actor_lr,
            }
        )
        return state


class FactorizedActorAlignedCriticSAC(AlignedCriticActionConditionedHistorySAC):
    """Pure factorized centralized actor with the action-aligned twin critic."""

    def __init__(
        self,
        state_dim,
        history_dim,
        action_dim,
        action_features,
        action_state_selector,
        action_components,
        n_models,
        n_servers,
        n_batches,
        hidden=192,
        history_hidden=64,
        history_mode="gru",
        action_hidden=96,
        residual_scale=1.0,
        dueling_critic=False,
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
        super().__init__(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            action_features=action_features,
            action_state_selector=action_state_selector,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
            action_hidden=action_hidden,
            residual_scale=residual_scale,
            dueling_critic=dueling_critic,
            actor_lr=actor_lr,
            critic_lr=critic_lr,
            alpha_lr=alpha_lr,
            alpha_init=alpha_init,
            target_entropy_ratio=target_entropy_ratio,
            gamma=gamma,
            time_discount_rate=time_discount_rate,
            tau=tau,
            max_grad_norm=max_grad_norm,
            device=device,
        )
        self.actor = FactorizedActionActor(
            state_dim=state_dim,
            history_dim=history_dim,
            action_dim=action_dim,
            action_components=action_components,
            n_models=n_models,
            n_servers=n_servers,
            n_batches=n_batches,
            hidden=hidden,
            history_hidden=history_hidden,
            history_mode=history_mode,
            factor_hidden=action_hidden,
            output_gain=0.01,
        ).to(self.device)
        self.actor_optimizer = torch.optim.Adam(
            self.actor.parameters(), lr=float(actor_lr)
        )
        self.n_models = int(n_models)
        self.n_servers = int(n_servers)
        self.n_batches = int(n_batches)

    def state_dict(self):
        state = super().state_dict()
        state["architecture"] = (
            "factorized_actor_action_aligned_dueling_critic"
            if self.dueling_critic
            else "factorized_actor_action_aligned_critic"
        )
        state.update(
            {
                "n_models": self.n_models,
                "n_servers": self.n_servers,
                "n_batches": self.n_batches,
            }
        )
        return state


class HierarchicalActorAlignedCriticSAC(FactorizedActorAlignedCriticSAC):
    """Normalized dispatch/model/option actor with an action-aligned critic."""

    def __init__(self, *args, **kwargs):
        actor_lr = float(kwargs.get("actor_lr", 3e-4))
        super().__init__(*args, **kwargs)
        self.actor = HierarchicalNormalizedActionActor(
            state_dim=self.state_dim,
            history_dim=self.history_dim,
            action_dim=self.action_dim,
            action_components=self.actor.action_components.detach().cpu().numpy(),
            n_models=self.n_models,
            n_servers=self.n_servers,
            n_batches=self.n_batches,
            hidden=int(kwargs.get("hidden", 192)),
            history_hidden=int(kwargs.get("history_hidden", 64)),
            history_mode=str(kwargs.get("history_mode", "gru")),
            factor_hidden=int(kwargs.get("action_hidden", 96)),
            output_gain=0.01,
        ).to(self.device)
        self.actor_optimizer = torch.optim.Adam(
            self.actor.parameters(), lr=actor_lr
        )

    def state_dict(self):
        state = super().state_dict()
        state["architecture"] = (
            "hierarchical_actor_action_aligned_dueling_critic"
            if self.dueling_critic
            else "hierarchical_actor_action_aligned_critic"
        )
        return state
