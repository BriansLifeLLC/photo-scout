"""
MUSIQ: the PyTorch port in musiq.py.

Without the checkpoint - in CI, say - this checks the preprocessing and runs an
untrained model over awkward shapes. With the checkpoint already cached (any
machine that has scored a photograph), it also checks the real model still
gives the scores it gave when the port was verified against Google's own
TensorFlow release.
"""
import sys
from pathlib import Path

import _tools
_tools.need("torch")
import numpy as np
import torch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import musiq                                     # noqa: E402
import photo_scout as ps                         # noqa: E402

ok = True


def check(label, cond, extra=""):
    global ok
    ok &= bool(cond)
    print(f"{'PASS' if cond else 'FAIL'}  {label}" + (f"  {extra}" if extra else ""))


def picture(seed, h, w):
    """A deterministic stand-in for a photograph: blocks of color plus grain."""
    rng = np.random.default_rng(seed)
    base = rng.integers(0, 255, (6, 9, 3)).astype(np.float32)
    yi = np.floor(np.linspace(0, 5, h)).astype(int)[:, None]
    xi = np.floor(np.linspace(0, 8, w)).astype(int)[None, :]
    a = base[yi, xi] + rng.normal(0, 12, (h, w, 3))
    return np.clip(a, 0, 255).astype(np.uint8)


print("=== preprocessing ===")
patches, spatial, scale, mask = musiq.preprocess(picture(1, 683, 1024))
full = 22 * 32                                   # 683x1024 in 32px patches, padded
check("one fixed-length block per resized scale, then every patch of the image",
      patches.shape == (49 + 144 + full, 32 * 32 * 3), tuple(patches.shape))
check("each block tagged with its scale",
      scale[:49][mask[:49]].eq(0).all() and scale[49:193][mask[49:193]].eq(1).all()
      and scale[193:].eq(2).all())
check("padding is masked out, real patches are not",
      int(mask[:49].sum()) == 7 * 5 and int(mask[49:193].sum()) == 12 * 8
      and bool(mask[193:].all()), f"{int(mask[:49].sum())}, {int(mask[49:193].sum())}")
check("positions land on the 10x10 hash grid", int(spatial.min()) >= 0 and int(spatial.max()) < 100)
check("pixels are scaled to -1..1", float(patches.min()) >= -1.0 and float(patches.max()) <= 1.0)

print("\n=== an untrained model takes any shape ===")
torch.manual_seed(0)
model = musiq.MUSIQ(num_classes=10).eval()
with torch.no_grad():
    for p in model.parameters():
        p.normal_(0.0, 0.02)
for h, w in ((683, 1024), (1024, 683), (120, 1024), (1024, 1024), (40, 60)):
    v = model.score(picture(2, h, w))
    check(f"{w}x{h} gives a rating on AVA's 1-10 scale", 1.0 <= v <= 10.0, f"{v:.3f}")

print("\n=== the real model, when its checkpoint is cached ===")
ckpt = ps.model_cache_dir() / ps.MUSIQ_WEIGHTS_FILE
if not ckpt.exists():
    print(f"SKIP  no checkpoint at {ckpt} - score one photograph to fetch it")
elif ps.sha256_file(ckpt) != ps.MUSIQ_WEIGHTS_SHA256:
    check("the cached checkpoint is the published one", False)
else:
    real = musiq.load_musiq(ckpt)
    # Scores of these exact pictures when the port matched Google's TensorFlow
    # model to within 2.4e-6. A GPU or a different CPU may round a little
    # differently; anything beyond that is a change in behavior.
    for seed, (h, w), want in ((1, (683, 1024), 4.565165),
                               (2, (1024, 683), 4.685031),
                               (3, (300, 1024), 4.421531)):
        got = real.score(picture(seed, h, w))
        check(f"{w}x{h} still scores {want}", abs(got - want) < 1e-3, f"{got:.6f}")

print("\n" + ("ALL CHECKS PASSED" if ok else "SOME CHECKS FAILED"))
sys.exit(0 if ok else 1)
