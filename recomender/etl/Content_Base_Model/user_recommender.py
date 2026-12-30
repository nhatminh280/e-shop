"""Serve the LightFM model published by model_tranning/retrain.py (numpy only, no pickle)."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

DEFAULT_ROOT = Path(__file__).resolve().parent.parent / "data" / "lightfm"


class _Model:
    """One immutable model version held in memory."""

    def __init__(self, version_dir: Path):
        with np.load(version_dir / "bundle.npz", allow_pickle=False) as bundle:
            arrays = {name: bundle[name] for name in bundle.files}
        self.metadata = json.loads((version_dir / "metadata.json").read_text())
        self.items: list[dict[str, Any]] = json.loads((version_dir / "items.json").read_text())
        self.user_row = {uid: row for row, uid in enumerate(arrays["user_ids"].tolist())}
        self.item_ids = arrays["item_ids"].tolist()
        self.user_embeddings = arrays["user_embeddings"]
        self.item_embeddings = arrays["item_embeddings"]
        self.item_biases = arrays["item_biases"]
        self.popularity = arrays["popularity"].astype(np.float64)
        self.indptr, self.indices = arrays["seen_indptr"], arrays["seen_indices"]
        if len(self.items) != len(self.item_ids):
            raise ValueError("items.json and bundle.npz do not match")

    def recommend(self, user_id: str, k: int) -> tuple[str, list[tuple[str, float, dict[str, Any]]]]:
        row = self.user_row.get(user_id)
        seen_products: set[str] = set()
        if row is None:  # new or anonymous user: nothing to personalise with
            source, scores = "popularity", self.popularity
        else:
            source = "lightfm"
            scores = self.item_embeddings @ self.user_embeddings[row] + self.item_biases
            for item in self.indices[self.indptr[row]:self.indptr[row + 1]]:
                seen_products.add(self._product(int(item)))

        results: list[tuple[str, float, dict[str, Any]]] = []
        for item in np.argsort(-scores, kind="stable"):
            product = self._product(int(item))
            if product in seen_products:  # already seen, or another variant already listed
                continue
            seen_products.add(product)
            results.append((self.item_ids[item], float(scores[item]), self.items[item]))
            if len(results) == k:
                break
        return source, results

    def _product(self, item: int) -> str:
        return str(self.items[item].get("product_id") or self.item_ids[item])


class UserRecommender:
    """Follows <root>/current.json, so a newly published model is used without a restart."""

    def __init__(self, root: Path | None = None):
        self.root = Path(root or os.getenv("LIGHTFM_MODEL_ROOT") or DEFAULT_ROOT)
        self._loaded: tuple[str, _Model] | None = None
        self._failed_version: str | None = None

    def current(self) -> tuple[str, _Model] | None:
        """(version, model), or None when nothing has been published."""
        try:
            version = json.loads((self.root / "current.json").read_text())["version"]
        except FileNotFoundError:
            return self._loaded
        except (OSError, ValueError, KeyError, TypeError):
            logger.exception("Unreadable current.json in %s", self.root)
            return self._loaded

        if version == self._failed_version or (self._loaded and self._loaded[0] == version):
            return self._loaded
        try:
            self._loaded = (version, _Model(self.root / version))
            logger.info("Loaded LightFM model %s", version)
        except Exception:
            self._failed_version = version  # keep the previous model, do not retry every request
            logger.exception("Failed to load LightFM model %s", version)
        return self._loaded
