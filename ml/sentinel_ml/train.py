"""Training / evaluation loops shared by the CLIs (train_detector.py, train_embedder.py)
and the end-to-end pipeline. CPU by default; ``device="cuda"`` (train_detector) is for training on
real datasets, where target assignment runs in the DataLoader workers on CPU (identical maths)."""
from __future__ import annotations

import math
import time

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.utils.data import DataLoader

import os

from .detection import STRIDES, build_targets, decode, detection_loss
from .eval.metrics import average_precision, tar_at_far, verification_pairs


def _collate(batch):
    xs, ts = zip(*batch)
    return torch.stack(xs), list(ts)


class PrebuiltCollate:
    """Collate that also assigns detection targets (``build_targets``) on CPU, in the worker processes,
    for a fixed input size. Used on GPU so the per-GT Python loop never syncs the device."""

    def __init__(self, size: int, n_kpt: int):
        self.shapes = [(size // s, size // s) for s in STRIDES]
        self.n_kpt = n_kpt

    def __call__(self, batch):
        x, ts = _collate(batch)
        return x, ts, build_targets(ts, self.shapes, STRIDES, self.n_kpt)


def _seed_worker(worker_id):
    info = torch.utils.data.get_worker_info()
    ds = info.dataset
    if hasattr(ds, "rng"):
        ds.rng = np.random.default_rng(torch.initial_seed() % 2**32)


def _to(prebuilt, device):
    return [tuple(t.to(device, non_blocking=True) for t in lv) for lv in prebuilt]


def cosine_lr(opt, base, step, total, warmup=50):
    lr = base * min(1.0, (step + 1) / warmup) * 0.5 * (1 + math.cos(math.pi * min(step, total) / max(total, 1)))
    for g in opt.param_groups:
        g["lr"] = lr
    return lr


def train_detector(model, ds, epochs=10, bs=32, lr=3e-3, n_kpt=0, aux_weight=0.2, log=print, wd=1e-4,
                   max_steps=None, freeze_bn=False, device="cpu", workers=0, input_size=None,
                   state_path=None, seed=0, budget_min=None):
    """``state_path``: if given, model/optimiser/step are saved there at the end of every epoch and
    training resumes from it when it exists (Colab disconnects). Resuming restarts at the next epoch
    boundary with a reshuffled loader (seeded by epoch), so a resumed run is not bit-identical to an
    uninterrupted one. ``budget_min``: after the first epoch, cut ``epochs`` so the whole run fits the
    wall-clock budget (the cosine schedule is re-targeted to the new total from then on)."""
    model.to(device)
    model.train()
    if freeze_bn:
        for m in model.modules():
            if isinstance(m, nn.BatchNorm2d):
                m.eval()
    prebuild = device != "cpu" and input_size is not None
    collate = PrebuiltCollate(input_size, n_kpt) if prebuild else _collate
    dl = DataLoader(ds, batch_size=bs, shuffle=True, collate_fn=collate, drop_last=True, num_workers=workers,
                    worker_init_fn=_seed_worker if workers else None, pin_memory=device != "cpu",
                    persistent_workers=workers > 0, generator=torch.Generator().manual_seed(seed))
    opt = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=lr, weight_decay=wd)
    total = epochs * len(dl) if max_steps is None else min(max_steps, epochs * len(dl))
    has_aux = getattr(model, "cfg", None) is not None and model.cfg.feat_dim > 0
    step, t0, hist, ep0, budget_epochs = 0, time.time(), [], 0, None
    if state_path and os.path.exists(state_path):
        st = torch.load(state_path, map_location=device, weights_only=False)
        model.load_state_dict(st["model"])
        opt.load_state_dict(st["opt"])
        step, ep0, hist = st["step"], st["epoch"] + 1, st["hist"]
        if st.get("budget_epochs") and st["budget_epochs"] < epochs:   # keep a budget cut across restarts
            epochs = budget_epochs = st["budget_epochs"]
            total = epochs * len(dl) if max_steps is None else min(max_steps, epochs * len(dl))
        log(f"  resumed from {state_path}: epoch {ep0}, step {step}")
    ep = ep0
    while ep < epochs:
        t_ep = time.time()
        dl.generator.manual_seed(seed * 100003 + ep)
        for batch in dl:
            if prebuild:
                x, tg, pre = batch
                pre = _to(pre, device)
            else:
                (x, tg), pre = batch, None
            x = x.to(device, non_blocking=True)
            cosine_lr(opt, lr, step, total)
            outs = model(x, with_aux=True) if has_aux else model(x)
            levels = outs[:3]
            loss, parts = detection_loss(list(levels), tg, n_kpt=n_kpt, prebuilt=pre)
            if has_aux:
                y = torch.tensor([float(len(t["boxes"]) > 0) for t in tg], device=x.device)
                la = F.binary_cross_entropy_with_logits(outs[-1], y)
                loss = loss + aux_weight * la
                parts["aux"] = float(la)
            opt.zero_grad(set_to_none=True)
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 10.0)
            opt.step()
            hist.append(float(loss))
            step += 1
            if step % 25 == 0 or step == 1:
                log(f"  ep {ep} step {step}/{total} loss {float(loss):.3f} " +
                    " ".join(f"{k}={v:.3f}" for k, v in parts.items()) + f" ({time.time() - t0:.0f}s)")
            if step >= total:
                break
        if budget_min and ep == ep0 and max_steps is None:
            fit = max(ep + 1, int(budget_min * 60 / max(time.time() - t_ep, 1e-6)))
            if fit < epochs:
                log(f"  time budget {budget_min} min: {epochs} -> {fit} epochs")
                epochs, total, budget_epochs = fit, fit * len(dl), fit
        if state_path:
            tmp = state_path + ".tmp"
            torch.save({"model": model.state_dict(), "opt": opt.state_dict(), "step": step, "epoch": ep,
                        "hist": hist, "budget_epochs": budget_epochs}, tmp)
            os.replace(tmp, state_path)
        if step >= total:
            break
        ep += 1
    train_detector.epochs_run = ep + 1 - ep0
    return hist


@torch.no_grad()
def predict_torch(model, x):
    model.eval()
    dev = next(model.parameters()).device
    outs = model(x.to(dev))
    return [o.cpu().numpy() for o in outs[:3]]


def eval_detector(predict, ds, n_kpt=0, bs=32, conf_thr=0.05):
    """``predict(x_numpy NCHW) -> list of 3 level arrays [N,C,H,W]``. Returns (mAP@0.5, dets)."""
    dets, gts = [], []
    for i in range(0, len(ds), bs):
        items = [ds[j] for j in range(i, min(len(ds), i + bs))]
        x = np.stack([it[0].numpy() for it in items])
        outs = predict(x)
        for b, it in enumerate(items):
            bx, sc, _ = decode([o[b] for o in outs], conf_thr=conf_thr, n_kpt=n_kpt)
            dets.append((bx, sc))
            gts.append(it[1]["boxes"].numpy())
    return average_precision(dets, gts, 0.5), dets


def torch_predictor(model):
    def f(x):
        return predict_torch(model, torch.from_numpy(x))
    return f


# ------------------------------------------------------------------ embedder

class CosFaceHead(nn.Module):
    """Large-margin cosine loss head (training only)."""

    def __init__(self, dim, n_cls, s=30.0, m=0.35):
        super().__init__()
        self.W = nn.Parameter(torch.randn(n_cls, dim) * 0.01)
        self.s, self.m = s, m

    def forward(self, emb, y):
        cos = F.linear(F.normalize(emb), F.normalize(self.W))
        onehot = F.one_hot(y, cos.shape[1]).float()
        return F.cross_entropy(self.s * (cos - self.m * onehot), y)


def train_embedder(model, ds, n_cls, epochs=10, bs=64, lr=3e-3, log=print, wd=5e-4, max_steps=None, head=None,
                   freeze_bn=False):
    model.train()
    if freeze_bn:
        for m in model.modules():
            if isinstance(m, nn.BatchNorm2d):
                m.eval()
    head = head or CosFaceHead(model.emb_dim, n_cls)
    dl = DataLoader(ds, batch_size=bs, shuffle=True, drop_last=True)
    opt = torch.optim.AdamW(list(model.parameters()) + list(head.parameters()), lr=lr, weight_decay=wd)
    total = epochs * len(dl) if max_steps is None else min(max_steps, epochs * len(dl))
    step, t0, hist = 0, time.time(), []
    for ep in range(epochs):
        for x, y in dl:
            if torch.rand(1).item() < 0.5:
                x = x.flip(3)
            cosine_lr(opt, lr, step, total)
            loss = head(model(x, normalize=False), y)
            opt.zero_grad(set_to_none=True)
            loss.backward()
            opt.step()
            hist.append(float(loss))
            step += 1
            if step % 25 == 0 or step == 1:
                log(f"  ep {ep} step {step}/{total} loss {float(loss):.3f} ({time.time() - t0:.0f}s)")
            if step >= total:
                return hist, head
    return hist, head


@torch.no_grad()
def embed_all(predict, ds, bs=64):
    """``predict(x_numpy) -> raw embeddings [N,128]``; returns L2-normalised embeddings and labels."""
    embs, labels = [], []
    for i in range(0, len(ds), bs):
        items = [ds[j] for j in range(i, min(len(ds), i + bs))]
        x = np.stack([it[0].numpy() for it in items])
        e = predict(x)
        embs.append(e / np.linalg.norm(e, axis=1, keepdims=True))
        labels += [it[1] for it in items]
    return np.concatenate(embs), np.array(labels)


def eval_verification(predict, ds, fars=(1e-2, 1e-3)):
    emb, labels = embed_all(predict, ds)
    gen, imp = verification_pairs(emb, labels)
    res = {"n_genuine": int(len(gen)), "n_impostor": int(len(imp))}
    for far in fars:
        tar, thr, a = tar_at_far(gen, imp, far)
        res[f"tar@far={far:g}"] = tar
        res[f"thr@far={far:g}"] = thr
    return res, emb, labels


def torch_embed_predictor(model):
    @torch.no_grad()
    def f(x):
        model.eval()
        return model(torch.from_numpy(x), normalize=False).numpy()
    return f
