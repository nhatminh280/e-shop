"""Tests for /recommend/user/{user_id}. Needs numpy, fastapi, httpx; no lightfm, Qdrant or Redis."""
from __future__ import annotations

import json
import os

import numpy as np
import pytest

from etl.Content_Base_Model.user_recommender import UserRecommender


def publish(root, version, item_bias, user_ids=("user-a", "user-b")):
    """Four items, items 0 and 1 are variants of product p0. user-a has seen item 3."""
    path = root / version
    path.mkdir(parents=True)
    np.savez(
        path / "bundle.npz",
        user_ids=np.array(user_ids),
        item_ids=np.array(["v0", "v1", "v2", "v3"]),
        user_embeddings=np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32),
        item_embeddings=np.array([[3, 0], [2, 0], [1, 5], [9, 9]], dtype=np.float32),
        item_biases=np.array(item_bias, dtype=np.float32),
        popularity=np.array([1, 2, 3, 4]),
        seen_indptr=np.array([0, 1, 1]),
        seen_indices=np.array([3]),
    )
    products = ["p0", "p0", "p2", "p3"]
    (path / "items.json").write_text(json.dumps(
        [{"variant_id": f"v{i}", "product_id": p, "product_name": p, "price": 10.0} for i, p in enumerate(products)]))
    (path / "metadata.json").write_text(json.dumps({"data_type": "synthetic"}))
    (root / "tmp.json").write_text(json.dumps({"version": version}))
    os.replace(root / "tmp.json", root / "current.json")


def ids(results):
    return [variant for variant, _, _ in results]


def test_known_user_gets_personal_ranking_without_seen_products_or_duplicates(tmp_path):
    publish(tmp_path, "v1", [0, 0, 0, 0])
    _, model = UserRecommender(tmp_path).current()
    source, results = model.recommend("user-a", 10)
    assert source == "lightfm"
    assert ids(results) == ["v0", "v2"]  # v3 already seen, v1 is another variant of p0


def test_item_bias_changes_the_ranking(tmp_path):
    publish(tmp_path, "v1", [0, 0, 10, 0])
    _, model = UserRecommender(tmp_path).current()
    assert ids(model.recommend("user-a", 10)[1]) == ["v2", "v0"]


def test_unknown_user_gets_popular_items(tmp_path):
    publish(tmp_path, "v1", [0, 0, 0, 0])
    _, model = UserRecommender(tmp_path).current()
    source, results = model.recommend("nobody", 2)
    assert source == "popularity"
    assert ids(results) == ["v3", "v2"]


def test_new_version_is_picked_up_and_broken_version_is_ignored(tmp_path):
    recommender = UserRecommender(tmp_path)
    assert recommender.current() is None
    publish(tmp_path, "v1", [0, 0, 0, 0])
    assert recommender.current()[0] == "v1"
    publish(tmp_path, "v2", [0, 0, 0, 0])
    assert recommender.current()[0] == "v2"
    (tmp_path / "current.json").write_text(json.dumps({"version": "missing"}))
    assert recommender.current()[0] == "v2"
    (tmp_path / "current.json").write_text("not json")
    assert recommender.current()[0] == "v2"


@pytest.fixture
def client(tmp_path, monkeypatch):
    pytest.importorskip("qdrant_client")
    pytest.importorskip("redis")
    from fastapi.testclient import TestClient

    from etl.Content_Base_Model import recommendation_api as api

    monkeypatch.setattr(api, "user_recommender", UserRecommender(tmp_path))
    return TestClient(api.eshop)  # no "with": startup would connect to Qdrant


def test_endpoint_returns_503_until_a_model_is_published(client, tmp_path):
    response = client.get("/recommend/user/user-a")
    assert response.status_code == 503
    assert response.json()["detail"] == "personalized_model_unavailable"

    publish(tmp_path, "v1", [0, 0, 0, 0])
    body = client.get("/recommend/user/USER-A", params={"k": 1}).json()
    assert body["source"] == "lightfm"
    assert body["model_version"] == "v1"
    assert body["data_type"] == "synthetic"
    assert [r["variant_id"] for r in body["recommendations"]] == ["v0"]
    assert client.get("/recommend/user/user-a", params={"k": 0}).status_code == 422
