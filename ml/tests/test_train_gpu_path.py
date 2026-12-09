"""The GPU training path (worker-side target assignment, epoch checkpoints/resume) is the same maths as
the CPU path. Runs on CPU; the device only changes where tensors live."""
import torch

from sentinel_ml.data.synthetic_person import SyntheticPersonDataset
from sentinel_ml.detection import detection_loss
from sentinel_ml.models import build_person_detector
from sentinel_ml.train import PrebuiltCollate, _collate, train_detector


def test_prebuilt_targets_give_identical_loss():
    """Loss with targets assigned in the collate (as on GPU) == loss assigned inline: exact (same ops)."""
    torch.manual_seed(0)
    ds = SyntheticPersonDataset(6, seed=11, size=128)
    m = build_person_detector(width=0.5, input_size=128).eval()
    batch = [ds[i] for i in range(6)]
    x, tg = _collate(batch)
    x2, tg2, pre = PrebuiltCollate(128, 0)(batch)
    assert torch.equal(x, x2)
    with torch.no_grad():
        outs = list(m(x)[:3])
        a, pa = detection_loss(outs, tg)
        b, pb = detection_loss(outs, tg2, prebuilt=pre)
    assert torch.equal(a, b) and pa == pb


def test_epoch_state_resume(tmp_path):
    """A run interrupted after epoch 0 and resumed reaches the same step count and saves its state."""
    ds = SyntheticPersonDataset(8, seed=3, size=128)
    state = str(tmp_path / "s.pt")
    torch.manual_seed(0)
    m = build_person_detector(width=0.5, input_size=128)
    h1 = train_detector(m, ds, epochs=1, bs=4, lr=1e-3, log=lambda *a: None, state_path=state)
    assert len(h1) == 2 and torch.load(state, weights_only=False)["epoch"] == 0
    h2 = train_detector(m, ds, epochs=2, bs=4, lr=1e-3, log=lambda *a: None, state_path=state)
    st = torch.load(state, weights_only=False)
    assert st["epoch"] == 1 and st["step"] == 4 and len(h2) == 4


def test_time_budget_cuts_epochs(tmp_path):
    """A budget far below one epoch's time stops after the first epoch, and the cut survives a resume."""
    ds = SyntheticPersonDataset(8, seed=3, size=128)
    state = str(tmp_path / "s.pt")
    m = build_person_detector(width=0.5, input_size=128)
    h = train_detector(m, ds, epochs=50, bs=4, lr=1e-3, log=lambda *a: None, state_path=state, budget_min=1e-6)
    assert len(h) == 2 and torch.load(state, weights_only=False)["budget_epochs"] == 1
    h2 = train_detector(m, ds, epochs=50, bs=4, lr=1e-3, log=lambda *a: None, state_path=state)
    assert len(h2) == 2   # nothing left to run: the budget cut is kept
