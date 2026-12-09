"""Faces without landmark labels (WIDER FACE without the RetinaFace file) must not train landmarks."""
import math

import torch

from sentinel_ml.detection import detection_loss
from sentinel_ml.models.face_det import build_face_detector


def _loss(kpts):
    torch.manual_seed(0)
    m = build_face_detector(input_size=96)
    x = torch.rand(1, 3, 96, 96)
    levels = m(x)[:3]
    t = [{"boxes": torch.tensor([[20.0, 20.0, 60.0, 64.0]]), "kpts": kpts}]
    return detection_loss(list(levels), t, n_kpt=5)


def test_nan_keypoints_are_masked():
    loss, parts = _loss(torch.full((1, 10), float("nan")))
    assert math.isfinite(float(loss)) and parts["kpt"] == 0.0 and parts["box"] > 0


def test_labelled_keypoints_still_train():
    _, parts = _loss(torch.tensor([[30.0, 35, 50, 35, 40, 45, 32, 55, 48, 55]]))
    assert parts["kpt"] > 0
