"""
Retrain LightFM on the shop's interactions and publish the model only if it is good enough.

    PostgreSQL -> export -> enough data? -> train candidates -> pick by validation AUC
               -> quality gate on the test set -> publish -> API picks it up

Usage (DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD come from the environment):
    python retrain.py
    python retrain.py --data-dir ../data/synthetic/hidden_prefs   # skip the database

The last line printed is a JSON summary whose "status" is:
    skipped   not enough data yet, nothing was trained
    rejected  a model was trained but did not beat the baselines; the live model is unchanged
    promoted  the new model is live
"""

import argparse
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from lightfm.evaluation import auc_score

sys.path.insert(0, str(Path(__file__).resolve().parent))
import LightFM_tranning as lt
from export_training_data import ETL_DIR, PROCESSED_DIR, export

logger = logging.getLogger(__name__)

DEFAULT_ROOT = ETL_DIR / "data" / "lightfm"
CANDIDATES = {
    "bpr-clip": {"loss": "bpr", "use_clip": True},
    "bpr-noclip": {"loss": "bpr", "use_clip": False},
    "warp-clip": {"loss": "warp", "use_clip": True},
}
TRAINING = {
    "no_components": 256, "learning_rate": 0.15, "epochs": 100, "clip_target_dims": 64,
    "early_stopping_metric": "auc", "eval_every": 5, "patience": 4,
}
MIN_CLIP_COVERAGE = 0.9
ITEM_METADATA = ["variant_id", "product_id", "product_name", "category_name", "price", "primary_image_url"]


def check_data(data_dir: Path, min_users: int, min_interactions: int):
    """Return (reason to skip or None, statistics after the trainer's own filtering)."""
    interactions = pd.read_pickle(data_dir / "interactions.pkl")
    if len(interactions):
        interactions = lt.filter_by_interaction_count(interactions, 2, 2)
    per_user = interactions.groupby("user_id").size()
    embedded = np.load(data_dir / "variant_ids.npy", allow_pickle=False)
    items = interactions["variant_id"].unique()
    stats = {
        "usable_interactions": len(interactions),
        "evaluable_users": int((per_user >= 3).sum()),  # fewer than 3 never reach the test set
        "usable_items": len(items),
        "clip_coverage": float(np.isin(items.astype(str), embedded).mean()) if len(items) else 0.0,
    }
    if stats["evaluable_users"] < min_users:
        return f"{stats['evaluable_users']} users with 3+ interactions, need {min_users}", stats
    if stats["usable_interactions"] < min_interactions:
        return f"{stats['usable_interactions']} usable interactions, need {min_interactions}", stats
    return None, stats


def quality_gate(model_auc, popularity_auc, margin: float, n_boot: int = 2000) -> dict:
    """
    Pass only if per-user test AUC beats the stronger of popularity and random (0.5) by
    `margin`, using the lower end of a 95% bootstrap interval so that luck is not enough.
    """
    model_auc, popularity_auc = np.asarray(model_auc, float), np.asarray(popularity_auc, float)
    baseline = popularity_auc if popularity_auc.mean() > 0.5 else np.full_like(model_auc, 0.5)
    gain = model_auc - baseline
    rng = np.random.default_rng(42)
    boot = [gain[rng.integers(0, len(gain), len(gain))].mean() for _ in range(n_boot)]
    lower = float(np.percentile(boot, 2.5))
    return {
        "passed": bool(np.isfinite(gain).all() and lower > margin),
        "test_auc": float(model_auc.mean()),
        "popularity_auc": float(popularity_auc.mean()),
        "gain": float(gain.mean()),
        "gain_lower_bound": lower,
        "required_margin": margin,
        "test_users": len(gain),
    }


def write_bundle(trainer, data_dir: Path, version_dir: Path, metadata: dict):
    """Plain arrays and JSON, so the API needs neither lightfm nor pickle."""
    m = trainer.matrices
    _, user_embeddings = trainer.model.get_user_representations(m["user_features"])
    item_biases, item_embeddings = trainer.model.get_item_representations(m["item_features"])
    if not all(np.isfinite(a).all() for a in (user_embeddings, item_biases, item_embeddings)):
        raise ValueError("Model contains NaN or infinite weights")
    seen = m["all"].tocsr()
    item_ids = list(trainer.item_id_map)
    np.savez(
        version_dir / "bundle.npz",
        user_ids=np.array(list(trainer.user_id_map), dtype=str),
        item_ids=np.array(item_ids, dtype=str),
        user_embeddings=user_embeddings.astype(np.float32),
        item_embeddings=item_embeddings.astype(np.float32),
        item_biases=item_biases.astype(np.float32),
        popularity=np.asarray((seen > 0).sum(axis=0)).ravel().astype(np.int64),
        seen_indptr=seen.indptr.astype(np.int64),
        seen_indices=seen.indices.astype(np.int64),
    )
    items = pd.read_pickle(data_dir / "item_features.pkl")
    items = items[[c for c in ITEM_METADATA if c in items]].set_index("variant_id").loc[item_ids]
    items.reset_index().to_json(version_dir / "items.json", orient="records")
    (version_dir / "metadata.json").write_text(json.dumps(metadata, indent=2))


def publish(root: Path, version: str):
    """Point the API at a version. os.replace is atomic, so readers never see half a file."""
    tmp = root / "current.json.tmp"
    tmp.write_text(json.dumps({"version": version}))
    os.replace(tmp, root / "current.json")


def retrain(data_dir: Path, version_dir: Path, *, min_users=100, min_interactions=1000, margin=0.02,
            use_mlflow=False, allow_synthetic=False, training=None, candidates=None) -> dict:
    """Train, select and gate. Publishes to version_dir.parent when the gate passes."""
    data_dir, version_dir = Path(data_dir), Path(version_dir)
    root, version = version_dir.parent, version_dir.name
    synthetic = (data_dir / "SYNTHETIC.txt").exists()
    if synthetic and allow_synthetic and root.resolve() == DEFAULT_ROOT.resolve():
        raise ValueError("Synthetic models may only be published to a separate --model-root")

    reason, stats = check_data(data_dir, min_users, min_interactions)
    result = {"version": version, "data_type": "synthetic" if synthetic else "database", "data": stats}
    if reason:
        return {**result, "status": "skipped", "reason": reason}

    trainers, scores = {}, {}
    for name, overrides in (candidates or CANDIDATES).items():
        if overrides.get("use_clip", True) and stats["clip_coverage"] < MIN_CLIP_COVERAGE:
            logger.warning("Skipping %s: only %.0f%% of items have a CLIP vector", name, 100 * stats["clip_coverage"])
            continue
        trainer = lt.LightFMTrainer(str(data_dir), str(version_dir / "candidates" / name), use_mlflow=use_mlflow,
                                    experiment_name="lightfm-retrain", run_name=f"{version}-{name}")
        trainer.config.update({**TRAINING, **(training or {}), **overrides})
        history = trainer.run(evaluate=False)["training_history"]
        trainers[name], scores[name] = trainer, float(max(h["val_auc"] for h in history))
    if not trainers:
        return {**result, "status": "skipped", "reason": "no candidate can be trained without CLIP vectors"}

    # Candidates are compared on validation only; the test set is used once, by the gate.
    winner = max(scores, key=scores.get)
    trainer, m = trainers[winner], trainers[winner].matrices
    metrics = trainer.evaluate_model(m["test"], m["train"], m["user_features"], m["item_features"])
    model_auc = auc_score(trainer.model, m["test"], train_interactions=m["train"],
                          user_features=m["user_features"], item_features=m["item_features"], num_threads=4)
    gate = quality_gate(model_auc, trainer.baselines_per_user(m["test"], m["train"])["popularity_auc"], margin)
    result.update(candidate=winner, validation_auc=scores, gate=gate,
                  test_metrics={k: float(v) for k, v in metrics.items()})

    if not gate["passed"]:
        result.update(status="rejected", reason="gain over the baseline is below the required margin")
    elif synthetic and not allow_synthetic:
        result.update(status="rejected", reason="synthetic data is never published")
    else:
        result["status"] = "promoted"
        write_bundle(trainer, data_dir, version_dir,
                     {**result, "config": trainer.config, "trained_at": datetime.now(timezone.utc).isoformat()})
        publish(root, version)

    if use_mlflow:
        with lt.mlflow.start_run(run_id=trainer.mlflow_run_id):
            lt.mlflow.log_metrics({trainer._mlflow_name(k, "test"): v for k, v in result["test_metrics"].items()})
            lt.mlflow.log_metrics({"gate_gain": gate["gain"], "gate_gain_lower_bound": gate["gain_lower_bound"],
                                   "test_popularity_auc": gate["popularity_auc"]})
            lt.mlflow.set_tag("status", result["status"])
    return result


def main():
    parser = argparse.ArgumentParser(description="Retrain LightFM and publish it if it passes the quality gate")
    parser.add_argument("--data-dir", type=Path, help="use an existing export instead of the database")
    parser.add_argument("--model-root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--lookback-days", type=int, default=365)
    parser.add_argument("--min-users", type=int, default=100)
    parser.add_argument("--min-interactions", type=int, default=1000)
    parser.add_argument("--margin", type=float, default=0.02, help="required test AUC gain over the baseline")
    parser.add_argument("--mlflow", action="store_true")
    parser.add_argument("--synthetic", action="store_true", help="the database holds invented events")
    parser.add_argument("--allow-synthetic-promotion", action="store_true",
                        help="testing only; needs a separate --model-root")
    args = parser.parse_args()

    root = args.model_root.resolve()
    for protected in (PROCESSED_DIR, ETL_DIR / "Models"):
        if root == protected or protected in root.parents:
            parser.error(f"--model-root must not be inside {protected}")
    version_dir = root / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    version_dir.mkdir(parents=True)

    exported = None
    data_dir = args.data_dir
    if data_dir is None:
        import psycopg2
        from config import Config

        conn = psycopg2.connect(**Config.DB_CONFIG)
        try:
            conn.set_session(readonly=True)
            data_dir = version_dir / "data"
            exported = export(conn, data_dir, args.lookback_days, synthetic=args.synthetic)
        finally:
            conn.close()

    result = retrain(data_dir, version_dir, min_users=args.min_users, min_interactions=args.min_interactions,
                     margin=args.margin, use_mlflow=args.mlflow, allow_synthetic=args.allow_synthetic_promotion)
    if exported:
        result["export"] = exported
    (version_dir / "result.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result))


if __name__ == "__main__":
    main()
