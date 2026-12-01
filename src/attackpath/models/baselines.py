"""Learned baselines for Stage 2. Both keep the TemporalGNN's link and hop heads, pair
features, training loop and tuning budget, so only the node encoder differs.

    static_gat   the same heterogeneous GAT, run on the cumulative graph of everything seen so
                 far (edge weight log(1 + total count), node features = running mean over
                 windows). No snapshots and no GRU: no temporal modelling.
    graphmixer   GraphMixer-style (Cong et al., ICLR 2023), simplified: each computer's last K
                 machine-to-machine interactions become tokens [log count, direction, fixed
                 cosine encoding of their age, the neighbour's current features], mixed by an
                 MLP-Mixer and mean-pooled, plus an MLP of the node's own features. No message
                 passing and no recurrent memory.

The model "state" carries the running cumulative graph / interaction buffers between windows,
so both plug into the same replay code (models/train.py, eval/harness.py) as the TemporalGNN.
"""

from __future__ import annotations

import math

import torch
import torch.nn as nn
import torch.nn.functional as F
from torch_geometric.data import HeteroData

from attackpath.graph.builder import C2C, C2C_REV, COMPUTER_FEATURES, U2C, U2C_REV, TemporalGraph
from attackpath.models.tgnn import TemporalGNN


class StaticGAT(TemporalGNN):
    ARCH = "static_gat"

    def __init__(self, **kw):
        kw = {**kw, "use_gru": False}
        super().__init__(**kw)

    def init_state(self, g: TemporalGraph) -> dict[str, torch.Tensor]:
        nc, nu = g.num_computers, g.num_users
        return {
            "computer": torch.zeros(nc, self.hidden),
            "user": torch.zeros(nu, self.hidden),
            "c2c": torch.zeros(nc, nc),
            "u2c": torch.zeros(nu, nc),
            "xc": torch.zeros(nc, g.x_computer.shape[-1]),
            "xu": torch.zeros(nu, g.x_user.shape[-1]),
            "n": torch.zeros(()),
        }

    def step(self, snap, state):
        c2c, u2c = state["c2c"].clone(), state["u2c"].clone()
        for mat, et in ((c2c, C2C), (u2c, U2C)):
            ei = snap[et].edge_index
            mat.index_put_((ei[0], ei[1]), torch.expm1(snap[et].edge_attr.squeeze(-1)), accumulate=True)
        n = state["n"] + 1
        xc = state["xc"] + (snap["computer"].x - state["xc"]) / n
        xu = state["xu"] + (snap["user"].x - state["xu"]) / n
        d = HeteroData()
        d["computer"].x, d["user"].x = xc, xu
        for mat, fwd, rev in ((c2c, C2C, C2C_REV), (u2c, U2C, U2C_REV)):
            ei = torch.nonzero(mat > 0).T
            w = torch.log1p(mat[ei[0], ei[1]]).unsqueeze(-1)
            d[fwd].edge_index, d[fwd].edge_attr = ei, w
            d[rev].edge_index, d[rev].edge_attr = ei.flip(0), w
        z = self.encode(d)
        return {**state, **z, "c2c": c2c, "u2c": u2c, "xc": xc, "xu": xu, "n": n}


class GraphMixer(TemporalGNN):
    ARCH = "graphmixer"

    def __init__(self, hidden: int = 64, k_recent: int = 20, time_dim: int = 8, dropout: float = 0.2,
                 use_pair: bool = True, **_ignored):
        nn.Module.__init__(self)
        self.config = dict(hidden=hidden, k_recent=k_recent, time_dim=time_dim, dropout=dropout, use_pair=use_pair)
        self.hidden, self.k, self.dropout, self.use_pair = hidden, k_recent, dropout, use_pair
        self.use_gru, self.homogeneous, self.edge_features = False, True, True
        nf = len(COMPUTER_FEATURES)
        # fixed (not learned) time encoding, as in GraphMixer: cos(age * 10^(-j * 4 / d))
        self.register_buffer("omega", torch.tensor([10 ** (-j * 4 / time_dim) for j in range(time_dim)]))
        tok = 2 + time_dim + nf
        self.tok_in = nn.Linear(tok, hidden)
        self.tok_norm1, self.tok_norm2 = nn.LayerNorm(hidden), nn.LayerNorm(hidden)
        self.token_mix = nn.Sequential(nn.Linear(k_recent, k_recent), nn.GELU(), nn.Linear(k_recent, k_recent))
        self.channel_mix = nn.Sequential(nn.Linear(hidden, hidden), nn.GELU(), nn.Linear(hidden, hidden))
        self.node_mlp = nn.Sequential(nn.Linear(nf, hidden), nn.ReLU(), nn.Linear(hidden, hidden))
        self.out_norm = nn.LayerNorm(hidden)
        from attackpath.models.tgnn import PAIR_FEATURES, PairMLP

        n_pair = len(PAIR_FEATURES) if use_pair else 0
        self.link_head = PairMLP(hidden, n_pair, dropout)
        self.hop_head = PairMLP(hidden, n_pair, dropout)

    def init_state(self, g: TemporalGraph) -> dict[str, torch.Tensor]:
        n, k = g.num_computers, self.k
        return {
            "computer": torch.zeros(n, self.hidden),
            "nbr": torch.full((n, k), -1, dtype=torch.long),  # newest token last
            "when": torch.zeros(n, k),
            "cnt": torch.zeros(n, k),
            "dir": torch.zeros(n, k),
            "t": torch.zeros(()),
        }

    @staticmethod
    def _push(buf: dict, node: int, nbr: int, t: float, cnt: float, direction: float) -> None:
        for key, val in (("nbr", nbr), ("when", t), ("cnt", cnt), ("dir", direction)):
            row = buf[key][node]
            buf[key][node] = torch.cat([row[1:], row.new_tensor([val])])

    def step(self, snap, state):
        buf = {k: state[k].clone() for k in ("nbr", "when", "cnt", "dir")}
        t = float(snap.t) if hasattr(snap, "t") else float(state["t"]) + 1
        ei = snap[C2C].edge_index
        cnt = torch.expm1(snap[C2C].edge_attr.squeeze(-1))
        for (u, v), c in zip(ei.T.tolist(), cnt.tolist()):
            if u == v:
                continue
            self._push(buf, u, v, t, c, 1.0)
            self._push(buf, v, u, t, c, -1.0)
        x = snap["computer"].x
        valid = buf["nbr"] >= 0  # [N, K]
        nbr_x = x[buf["nbr"].clamp_min(0)]  # [N, K, F]
        age = (t - buf["when"]).unsqueeze(-1)
        tok = torch.cat([torch.log1p(buf["cnt"]).unsqueeze(-1), buf["dir"].unsqueeze(-1),
                         torch.cos(age * self.omega), nbr_x], dim=-1) * valid.unsqueeze(-1)
        h = self.tok_in(tok)  # [N, K, H]
        h = h + self.token_mix(self.tok_norm1(h).transpose(1, 2)).transpose(1, 2)
        h = h + self.channel_mix(self.tok_norm2(h))
        h = F.dropout(h, self.dropout, self.training)
        pooled = (h * valid.unsqueeze(-1)).sum(1) / valid.sum(1, keepdim=True).clamp_min(1)
        z = self.out_norm(pooled + self.node_mlp(x))
        return {**state, **buf, "computer": z, "t": torch.tensor(t)}


ARCHS = {StaticGAT.ARCH: StaticGAT, GraphMixer.ARCH: GraphMixer}
