"""Tests for retrain.py and export_training_data.py, on tiny SYNTHETIC data in tmp_path."""

import json

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("lightfm")

import make_synthetic_data as synth
import retrain as rt
from export_training_data import align_embeddings
from test_lightfm_mlflow import data_dir  # noqa: F401  (fixture: 30 users, 80 items)

FAST = {"no_components": 8, "epochs": 4, "eval_every": 2, "patience": 5}
NO_CLIP = {"bpr-noclip": rt.CANDIDATES["bpr-noclip"]}


def run(data, version_dir, **kwargs):
    options = dict(min_users=10, min_interactions=100, training=FAST, candidates=NO_CLIP)
    return rt.retrain(data, version_dir, **{**options, **kwargs})


def test_too_little_data_is_skipped_not_failed(data_dir, tmp_path):  # noqa: F811
    result = run(data_dir, tmp_path / "root" / "v1", min_users=1000)
    assert result["status"] == "skipped"
    assert "need 1000" in result["reason"]
    assert not (tmp_path / "root" / "current.json").exists()


def test_empty_export_is_skipped(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    pd.DataFrame(columns=["user_id", "variant_id", "normalized_score"]).to_pickle(empty / "interactions.pkl")
    np.save(empty / "variant_ids.npy", np.array([], dtype=str))
    assert run(empty, tmp_path / "root" / "v1")["status"] == "skipped"


def test_rejected_model_leaves_the_live_model_alone(data_dir, tmp_path):  # noqa: F811
    root = tmp_path / "root"
    root.mkdir()
    (root / "current.json").write_text('{"version": "old"}')
    result = run(data_dir, root / "v1", margin=0.9, allow_synthetic=True)
    assert result["status"] == "rejected"
    assert json.loads((root / "current.json").read_text()) == {"version": "old"}


def test_synthetic_model_is_not_published_by_default(data_dir, tmp_path):  # noqa: F811
    result = run(data_dir, tmp_path / "root" / "v1", margin=-1)
    assert result["gate"]["passed"]
    assert result["status"] == "rejected"
    assert not (tmp_path / "root" / "current.json").exists()


def test_synthetic_model_can_never_reach_the_default_root(data_dir):  # noqa: F811
    with pytest.raises(ValueError, match="separate --model-root"):
        run(data_dir, rt.DEFAULT_ROOT / "v1", allow_synthetic=True)


def test_published_bundle_gives_the_same_scores_as_lightfm(data_dir, tmp_path, monkeypatch):  # noqa: F811
    trainers = []
    original = rt.write_bundle
    monkeypatch.setattr(rt, "write_bundle", lambda t, *a: (trainers.append(t), original(t, *a)))
    result = run(data_dir, tmp_path / "root" / "v1", margin=-1, allow_synthetic=True)
    assert result["status"] == "promoted"
    assert json.loads((tmp_path / "root" / "current.json").read_text()) == {"version": "v1"}

    trainer, m = trainers[0], trainers[0].matrices
    with np.load(tmp_path / "root" / "v1" / "bundle.npz", allow_pickle=False) as b:
        user, n_items = 7, len(b["item_ids"])
        served = b["item_embeddings"] @ b["user_embeddings"][user] + b["item_biases"]
        assert b["user_ids"][user] == list(trainer.user_id_map)[user]
    expected = trainer.model.predict(user, np.arange(n_items), item_features=m["item_features"],
                                     user_features=m["user_features"])
    # LightFM also adds a per-user constant, which does not change the ranking.
    np.testing.assert_allclose(served - served[0], expected - expected[0], atol=1e-4)


def test_gate_needs_a_reliable_gain_over_the_stronger_baseline():
    rng = np.random.default_rng(0)
    noise = rng.uniform(0, 1, 500)
    weak_popularity, strong_popularity = np.full(500, 0.4), np.full(500, 0.7)
    good = np.clip(rng.normal(0.65, 0.2, 500), 0, 1)
    assert not rt.quality_gate(noise, weak_popularity, 0.02)["passed"]
    assert rt.quality_gate(good, weak_popularity, 0.02)["passed"]
    assert not rt.quality_gate(good, strong_popularity, 0.02)["passed"]


def test_embeddings_follow_the_sku_not_the_id(tmp_path):
    pd.DataFrame({"variant_id": ["old-1", "old-2"], "variant_sku": ["A", "B"]}).to_csv(
        tmp_path / "item_features.csv", index=False)
    np.save(tmp_path / "variant_ids.npy", np.array(["old-2", "old-1"]))
    np.save(tmp_path / "clip_item_embeddings.npy", np.array([[2.0], [1.0]]))
    items = pd.DataFrame({"variant_id": ["new-1", "new-x", "new-2"], "variant_sku": ["A", "X", "B"]})
    ids, embeddings = align_embeddings(items, tmp_path)
    assert ids.tolist() == ["new-1", "new-2"]
    assert embeddings.ravel().tolist() == [1.0, 2.0]
