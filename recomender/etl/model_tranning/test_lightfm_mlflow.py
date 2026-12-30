"""Tests for the MLflow tracking in LightFM_tranning.py, on tiny SYNTHETIC data in tmp_path."""

import json

import numpy as np
import pandas as pd
import pytest
from scipy.sparse import csr_matrix

pytest.importorskip("lightfm")
mlflow = pytest.importorskip("mlflow")

import make_synthetic_data as synth
from LightFM_tranning import LightFMTrainer

EPOCHS = 3


@pytest.fixture
def data_dir(tmp_path):
    """Tiny catalogue, invented here so the test does not depend on the repo's data files."""
    n = 80
    items = pd.DataFrame({
        "variant_id": [f"variant-{i}" for i in range(n)],
        "category_id": [i % 4 + 1 for i in range(n)],
        "category_name": [f"category-{i % 4}" for i in range(n)],
        "size": "M",
        "color_id": [i // 4 % 4 + 1 for i in range(n)],
        "color_name": [f"color-{i // 4 % 4}" for i in range(n)],
        "gender": "unisex",
        "price_range": "mid",
    })
    embeddings = np.random.default_rng(0).normal(size=(n, 16)).astype(np.float16)
    path = tmp_path / "data"
    synth.write(path, *synth.generate(items, embeddings, n_users=30, n_items=n, n_groups=4))
    return path


@pytest.fixture
def tracking(tmp_path, monkeypatch):
    """Isolated MLflow store; chdir so that default artifacts also land in tmp_path."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MLFLOW_DISABLE_TELEMETRY", "true")
    previous = mlflow.get_tracking_uri()
    mlflow.set_tracking_uri(f"sqlite:///{tmp_path / 'mlflow.db'}")
    yield mlflow.MlflowClient()
    mlflow.set_tracking_uri(previous)


def make_trainer(data_dir, output_dir, **kwargs):
    trainer = LightFMTrainer(data_dir=str(data_dir), output_dir=str(output_dir), **kwargs)
    trainer.config.update(no_components=8, epochs=EPOCHS, patience=EPOCHS + 1)
    return trainer


def test_run_is_fully_tracked(data_dir, tracking, tmp_path):
    trainer = make_trainer(data_dir, tmp_path / "out", use_mlflow=True,
                           experiment_name="test", run_name="tiny")
    result = trainer.run()

    experiment = tracking.get_experiment_by_name("test")
    runs = tracking.search_runs([experiment.experiment_id])
    assert len(runs) == 1
    run = runs[0]
    assert run.info.status == "FINISHED"
    assert run.info.run_name == "synthetic-tiny"
    assert run.data.tags["data_type"] == "synthetic"
    assert run.data.params == {k: str(v) for k, v in trainer.config.items()}

    for name in ("train_p10", "val_p10", "gap"):
        history = tracking.get_metric_history(run.info.run_id, name)
        assert [m.step for m in history] == list(range(1, EPOCHS + 1))

    logged = run.data.metrics
    for k in (5, 10, 20):
        for metric in ("precision", "recall"):
            assert logged[f"test_{metric}_at_{k}"] == pytest.approx(result["metrics"][f"{metric}@{k}"])
    assert logged["test_auc"] == pytest.approx(result["metrics"]["auc"])
    assert logged["best_val_p10"] == pytest.approx(
        max(h["val_score"] for h in result["training_history"]))
    assert "test_baseline_random_precision_at_10" in logged

    local = mlflow.artifacts.download_artifacts(
        run_id=run.info.run_id, artifact_path="model_metadata.json", dst_path=str(tmp_path / "dl"))
    with open(local) as f:
        assert json.load(f)["data_type"] == "synthetic"


def test_without_mlflow_nothing_is_tracked(data_dir, tracking, tmp_path):
    make_trainer(data_dir, tmp_path / "out").run()
    assert (tmp_path / "out" / "lightfm_model.pkl").exists()
    assert [e.name for e in tracking.search_experiments()] == ["Default"]
    assert tracking.search_runs(["0"]) == []


def test_failed_training_is_marked_failed(tracking, tmp_path):
    trainer = make_trainer(tmp_path / "missing", tmp_path / "out",
                           use_mlflow=True, experiment_name="test")
    with pytest.raises(FileNotFoundError):
        trainer.run()
    experiment = tracking.get_experiment_by_name("test")
    assert tracking.search_runs([experiment.experiment_id])[0].info.status == "FAILED"


def test_baselines_match_hand_computed_values(tmp_path):
    # Item popularity in train: item0=2, item1=1, item2=0 (no ties).
    train = csr_matrix(np.array([[1, 0, 0], [1, 1, 0], [0, 0, 0]], dtype=np.float32))
    held_out = csr_matrix(np.array([[0, 1, 0], [0, 0, 0], [1, 0, 1]], dtype=np.float32))
    values = make_trainer(tmp_path, tmp_path).evaluate_baselines(held_out, train, k=1)
    # user0: candidates {1, 2}, positive {1}, popularity ranks 1 first -> hit, AUC 1.
    # user1: nothing held out -> skipped.
    # user2: candidates {0, 1, 2}, positives {0, 2}, ranking 0 > 1 > 2 -> hit, AUC 1/2.
    assert values["random_precision@1"] == pytest.approx((1 / 2 + 2 / 3) / 2)
    assert values["random_recall@1"] == pytest.approx((1 / 2 + 1 / 3) / 2)
    assert values["popularity_precision@1"] == 1.0
    assert values["popularity_recall@1"] == pytest.approx((1 + 1 / 2) / 2)
    assert values["popularity_auc"] == pytest.approx((1 + 1 / 2) / 2)
    assert values["max_precision@1"] == 1.0


@pytest.mark.parametrize("protected", [synth.PROCESSED_DIR, synth.MODELS_DIR / "sub"])
def test_generator_refuses_protected_directories(protected):
    with pytest.raises(ValueError):
        synth.write(protected, None, None, None, None)
