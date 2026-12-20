# coding=utf-8
# Copyright 2026 The Google Research Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# Modified for Photo Scout: translated from JAX/Flax and TensorFlow to PyTorch
# and NumPy. Ported from google-research/musiq (model/preprocessing.py,
# model/multiscale_transformer.py, model/multiscale_transformer_utils.py,
# model/resnet.py and run_predict_image.py). Training-only paths (dropout,
# stochastic depth, multi-crop input, sinusoid embeddings) are left out.
"""
MUSIQ: Multi-scale Image Quality Transformer (Ke et al., ICCV 2021), in PyTorch.

Loads Google's released .npz checkpoints directly - no TensorFlow or JAX - and
reproduces Google's preprocessing exactly: an aspect-preserving Gaussian resize
to 224 and 384 on the long side, 32x32 patches with hash-based spatial
positions, and every patch of the image at the resolution it is given.

    model = load_musiq("ava_ckpt.npz", device="cuda")
    score = model.score(rgb_uint8_array)      # AVA: 1-10, KonIQ: about 0-100
"""
from __future__ import annotations

import io
import math
from pathlib import Path
from typing import Sequence

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

PATCH = 32
HSE_GRID = 10
SCALES = (224, 384)
HIDDEN = 384
HEADS = 6
MLP_DIM = 1152
LAYERS = 14
RESNET_TOKEN_DIM = 64


# ---------------------------------------------------------------------------
# Preprocessing
# ---------------------------------------------------------------------------

def _gaussian_weights(in_size: int, out_size: int) -> np.ndarray:
    """
    The (out_size, in_size) matrix TensorFlow's tf.image.resize applies along
    one axis for ResizeMethod.GAUSSIAN with antialias=False: a radius-1.5,
    sigma-0.5 Gaussian that is not widened when shrinking, each output's
    weights normalized to sum to one (scale_and_translate_op.cc).
    """
    scale = np.float32(out_size) / np.float32(in_size)
    inv_scale = np.float32(1.0) / scale
    radius, inv_sigma = np.float32(1.5), np.float32(2.0)
    w = np.zeros((out_size, in_size), dtype=np.float32)
    for x in range(out_size):
        sample = np.float32(x + 0.5) * inv_scale
        if sample < 0 or sample > in_size:
            continue
        start = int(math.ceil(sample - radius - np.float32(0.5)))
        end = int(math.floor(sample + radius - np.float32(0.5)))
        start = min(max(start, 0), in_size - 1)
        end = min(max(end, 0), in_size - 1) + 1
        src = np.arange(start, end, dtype=np.float32)
        d = np.abs(src + np.float32(0.5) - sample)
        k = np.where(d >= radius, 0.0,
                     np.exp(-d * d * inv_sigma * inv_sigma / np.float32(2.0)))
        k = k.astype(np.float32)
        total = k.sum(dtype=np.float32)
        if abs(total) >= 1000.0 * np.finfo(np.float32).tiny:
            w[x, start:end] = k / total
    return w


def _resize_long_side(img: torch.Tensor, longer: int) -> torch.Tensor:
    """Aspect-preserving Gaussian resize of an (H, W, 3) float tensor."""
    h, w = img.shape[0], img.shape[1]
    ratio = np.float32(longer) / np.float32(max(h, w))
    rh = int(np.round(np.float32(h) * ratio))      # round half to even, as tf.round
    rw = int(np.round(np.float32(w) * ratio))
    wy = torch.from_numpy(_gaussian_weights(h, rh)).to(img)
    wx = torch.from_numpy(_gaussian_weights(w, rw)).to(img)
    out = torch.einsum("yh,hwc->ywc", wy, img)
    return torch.einsum("xw,ywc->yxc", wx, out)


def _hash_positions(count_h: int, count_w: int) -> torch.Tensor:
    """
    Hash-based spatial position of each patch on a HSE_GRID x HSE_GRID grid.
    TensorFlow v1 nearest-neighbor resize, no half-pixel centers: index
    floor(i * grid / count).
    """
    def nearest(count):
        return np.minimum(np.floor(np.arange(count) * (HSE_GRID / count)),
                          HSE_GRID - 1).astype(np.int64)
    hh, ww = nearest(count_h), nearest(count_w)
    return torch.from_numpy((hh[:, None] * HSE_GRID + ww[None, :]).reshape(-1))


def _patches(img: torch.Tensor, scale_id: int, max_len: int | None):
    """
    Cuts an (H, W, 3) image into 32x32 patches, padding 'SAME' as TensorFlow
    does (the extra row or column at the bottom and right). Returns
    (patches [L, 3072], spatial [L], scale [L], mask [L]), padded with empty
    patches or cut to max_len when it is given.
    """
    h, w = img.shape[0], img.shape[1]
    ch, cw = -(-h // PATCH), -(-w // PATCH)
    ph, pw = ch * PATCH - h, cw * PATCH - w
    img = F.pad(img.permute(2, 0, 1), (pw // 2, pw - pw // 2, ph // 2, ph - ph // 2))
    p = img.reshape(3, ch, PATCH, cw, PATCH).permute(1, 3, 2, 4, 0)
    p = p.reshape(ch * cw, PATCH * PATCH * 3)
    spatial = _hash_positions(ch, cw).to(img.device)
    scale = torch.full_like(spatial, scale_id)
    mask = torch.ones_like(spatial, dtype=torch.bool)
    if max_len is not None:
        n = p.shape[0]
        if n < max_len:
            pad = max_len - n
            p = torch.cat([p, p.new_zeros(pad, p.shape[1])])
            spatial = torch.cat([spatial, spatial.new_zeros(pad)])
            scale = torch.cat([scale, scale.new_zeros(pad)])
            mask = torch.cat([mask, mask.new_zeros(pad)])
        p, spatial, scale, mask = p[:max_len], spatial[:max_len], scale[:max_len], mask[:max_len]
    return p, spatial, scale, mask


def preprocess(rgb: np.ndarray, device="cpu", scales: Sequence[int] = SCALES):
    """
    An (H, W, 3) uint8 RGB image into MUSIQ's multi-scale token sequence:
    each resized scale padded to a fixed length, then every patch of the image
    as given. Everything Google's preprocessing computes, minus the JPEG decode.
    """
    img = torch.from_numpy(np.array(rgb, dtype=np.uint8)).to(device).float()
    img = img / 127.5 - 1.0
    parts = []
    for sid, longer in enumerate(sorted(scales)):
        resized = _resize_long_side(img, longer)
        parts.append(_patches(resized, sid, int(math.ceil(longer / PATCH)) ** 2))
    parts.append(_patches(img, len(scales), None))
    return tuple(torch.cat(t) for t in zip(*parts))


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------

def _same_pad(size: int, k: int, s: int) -> tuple[int, int]:
    out = -(-size // s)
    total = max((out - 1) * s + k - size, 0)
    return total // 2, total - total // 2


class _StdConv(nn.Module):
    """Convolution with TensorFlow 'SAME' padding. Weights arrive standardized."""

    def __init__(self, cin, cout, k, s=1):
        super().__init__()
        self.k, self.s = k, s
        self.weight = nn.Parameter(torch.empty(cout, cin, k, k))

    def forward(self, x):
        t, b = _same_pad(x.shape[2], self.k, self.s)
        l, r = _same_pad(x.shape[3], self.k, self.s)
        return F.conv2d(F.pad(x, (l, r, t, b)), self.weight, stride=self.s)


class _Unit(nn.Module):
    """The bottleneck residual unit of MUSIQ's patch embedding."""

    def __init__(self, cin, features):
        super().__init__()
        nout = features * 4
        self.conv_proj = _StdConv(cin, nout, 1)
        self.gn_proj = nn.GroupNorm(32, nout, eps=1e-4)
        self.conv1 = _StdConv(cin, features, 1)
        self.gn1 = nn.GroupNorm(32, features, eps=1e-4)
        self.conv2 = _StdConv(features, features, 3)
        self.gn2 = nn.GroupNorm(32, features, eps=1e-4)
        self.conv3 = _StdConv(features, nout, 1)
        self.gn3 = nn.GroupNorm(32, nout, eps=1e-4)

    def forward(self, x):
        res = self.gn_proj(self.conv_proj(x))
        x = F.relu(self.gn1(self.conv1(x)))
        x = F.relu(self.gn2(self.conv2(x)))
        x = self.gn3(self.conv3(x))
        return F.relu(res + x)


class _Block(nn.Module):
    def __init__(self):
        super().__init__()
        self.ln1 = nn.LayerNorm(HIDDEN, eps=1e-6)
        self.qkv = nn.Linear(HIDDEN, 3 * HIDDEN)
        self.out = nn.Linear(HIDDEN, HIDDEN)
        self.ln2 = nn.LayerNorm(HIDDEN, eps=1e-6)
        self.fc1 = nn.Linear(HIDDEN, MLP_DIM)
        self.fc2 = nn.Linear(MLP_DIM, HIDDEN)

    def forward(self, x, key_mask):
        n, l, _ = x.shape
        q, k, v = self.qkv(self.ln1(x)).reshape(n, l, 3, HEADS, -1).permute(2, 0, 3, 1, 4)
        a = F.scaled_dot_product_attention(q, k, v, attn_mask=key_mask[:, None, None, :])
        x = x + self.out(a.transpose(1, 2).reshape(n, l, HIDDEN))
        return x + self.fc2(F.gelu(self.fc1(self.ln2(x)), approximate="tanh"))


class MUSIQ(nn.Module):
    def __init__(self, num_classes: int):
        super().__init__()
        self.num_classes = num_classes
        self.conv_root = _StdConv(3, RESNET_TOKEN_DIM, 7, 2)
        self.gn_root = nn.GroupNorm(32, RESNET_TOKEN_DIM, eps=1e-6)
        self.unit1 = _Unit(RESNET_TOKEN_DIM, RESNET_TOKEN_DIM)
        self.embedding = nn.Linear(8 * 8 * RESNET_TOKEN_DIM * 4, HIDDEN)
        self.pos_embedding = nn.Parameter(torch.zeros(HSE_GRID * HSE_GRID, HIDDEN))
        self.scale_embedding = nn.Parameter(torch.zeros(len(SCALES) + 1, HIDDEN))
        self.cls = nn.Parameter(torch.zeros(1, 1, HIDDEN))
        self.blocks = nn.ModuleList(_Block() for _ in range(LAYERS))
        self.encoder_norm = nn.LayerNorm(HIDDEN, eps=1e-6)
        self.head = nn.Linear(HIDDEN, num_classes)

    def embed(self, patches):
        x = patches.reshape(-1, PATCH, PATCH, 3).permute(0, 3, 1, 2)
        x = F.relu(self.gn_root(self.conv_root(x)))
        t, b = _same_pad(x.shape[2], 3, 2)
        l, r = _same_pad(x.shape[3], 3, 2)
        x = F.max_pool2d(F.pad(x, (l, r, t, b), value=-math.inf), 3, 2)
        x = self.unit1(x)
        return self.embedding(x.permute(0, 2, 3, 1).reshape(x.shape[0], -1))

    def forward(self, patches, spatial, scale, mask):
        """One image's tokens -> raw head output, shape (num_classes,)."""
        x = self.embed(patches)
        x = x + self.pos_embedding[spatial] + self.scale_embedding[scale]
        x = torch.cat([self.cls[0], x])[None]
        key_mask = torch.cat([mask.new_ones(1), mask])[None]
        for blk in self.blocks:
            x = blk(x, key_mask)
        return self.head(self.encoder_norm(x)[0, 0])

    @torch.inference_mode()
    def score(self, rgb: np.ndarray) -> float:
        """
        The model's score for an (H, W, 3) uint8 RGB image, which it sees at the
        size it is given - resize first. AVA: the mean of the predicted 1-10
        rating distribution. Single-output checkpoints: that output.
        """
        dev = self.head.weight.device
        out = self(*preprocess(rgb, dev)).float()
        if self.num_classes > 1:
            probs = torch.softmax(out, -1)
            return float((probs * torch.arange(1, self.num_classes + 1, device=dev)).sum())
        return float(out[0])


# ---------------------------------------------------------------------------
# Checkpoint loading
# ---------------------------------------------------------------------------

def _standardize(w: np.ndarray) -> np.ndarray:
    """MUSIQ's weight standardization, over (H, W, in) for each output channel."""
    w = w - w.mean(axis=(0, 1, 2))
    return w / (w.std(axis=(0, 1, 2)) + 1e-5)


def _conv(w):
    return torch.from_numpy(np.ascontiguousarray(_standardize(w).transpose(3, 2, 0, 1)))


def _t(a):
    return torch.from_numpy(np.ascontiguousarray(a))


def load_musiq(path, device="cpu") -> MUSIQ:
    """Builds MUSIQ from one of Google's .npz checkpoints."""
    raw = np.load(io.BytesIO(Path(path).read_bytes()), allow_pickle=False)
    prefix = "opt/target/"
    p = {k[len(prefix):]: raw[k].astype(np.float32) for k in raw.files
         if k.startswith(prefix)}
    used = set()

    def g(name):
        used.add(name)
        return p[name]

    def child(prefix, kind):
        """Flax numbers submodules in call order: LayerNorm_0, ..._1, ..._2."""
        names = sorted({k[len(prefix):].split("/")[0] for k in p
                        if k.startswith(prefix) and k[len(prefix):].split("/")[0]
                        .rsplit("_", 1)[0] == kind},
                       key=lambda n: int(n.rsplit("_", 1)[1]))
        return [prefix + n + "/" for n in names]

    def gn(name):
        return _t(g(name).reshape(-1))

    model = MUSIQ(num_classes=g("head/kernel").shape[1])
    sd = {"conv_root.weight": _conv(g("conv_root/kernel")),
          "gn_root.weight": gn("gn_root/scale"), "gn_root.bias": gn("gn_root/bias")}
    for name in ("conv_proj", "conv1", "conv2", "conv3"):
        sd[f"unit1.{name}.weight"] = _conv(g(f"block1/unit1/{name}/kernel"))
    for name in ("gn_proj", "gn1", "gn2", "gn3"):
        sd[f"unit1.{name}.weight"] = gn(f"block1/unit1/{name}/scale")
        sd[f"unit1.{name}.bias"] = gn(f"block1/unit1/{name}/bias")
    sd["embedding.weight"] = _t(g("embedding/kernel").T)
    sd["embedding.bias"] = _t(g("embedding/bias"))
    tr = "Transformer/"
    sd["pos_embedding"] = _t(g(tr + "posembed_input/pos_embedding")[0])
    sd["scale_embedding"] = _t(g(tr + "scaleembed_input/scale_embedding")[0])
    sd["cls"] = _t(g(tr + "cls"))
    for i in range(LAYERS):
        b = f"{tr}encoderblock_{i}/"
        att = (child(b, "MultiHeadDotProductAttention") or child(b, "SelfAttention"))[0]
        lns = child(b, "LayerNorm")
        mlp = child(b, "MlpBlock")[0]
        qkv_w = [g(att + f"{n}/kernel").reshape(HIDDEN, HIDDEN).T for n in ("query", "key", "value")]
        qkv_b = [g(att + f"{n}/bias").reshape(HIDDEN) for n in ("query", "key", "value")]
        sd[f"blocks.{i}.qkv.weight"] = _t(np.concatenate(qkv_w))
        sd[f"blocks.{i}.qkv.bias"] = _t(np.concatenate(qkv_b))
        sd[f"blocks.{i}.out.weight"] = _t(g(att + "out/kernel").reshape(HIDDEN, HIDDEN).T)
        sd[f"blocks.{i}.out.bias"] = _t(g(att + "out/bias"))
        for j, ln in ((1, lns[0]), (2, lns[1])):
            sd[f"blocks.{i}.ln{j}.weight"] = _t(g(ln + "scale"))
            sd[f"blocks.{i}.ln{j}.bias"] = _t(g(ln + "bias"))
        for j, d in ((1, "Dense_0"), (2, "Dense_1")):
            sd[f"blocks.{i}.fc{j}.weight"] = _t(g(mlp + f"{d}/kernel").T)
            sd[f"blocks.{i}.fc{j}.bias"] = _t(g(mlp + f"{d}/bias"))
    sd["encoder_norm.weight"] = _t(g(tr + "encoder_norm/scale"))
    sd["encoder_norm.bias"] = _t(g(tr + "encoder_norm/bias"))
    sd["head.weight"] = _t(g("head/kernel").T)
    sd["head.bias"] = _t(g("head/bias"))

    unused = sorted(set(p) - used)
    if unused:
        raise ValueError(f"checkpoint has parameters this port does not use: {unused[:5]}")
    model.load_state_dict(sd, strict=True)
    return model.to(device).eval()
