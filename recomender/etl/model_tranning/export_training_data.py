"""
Export LightFM training data from the shop's PostgreSQL into a new directory.

Read-only: unlike etl_pipeline.py it never truncates tables and never writes to
data/processed. Variant ids are the ids of the connected database, because the backend
looks recommendations up by id. CLIP vectors are matched through variant_sku, which stays
the same when the catalogue is re-seeded.
"""

import pickle
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ETL_DIR = Path(__file__).resolve().parent.parent
PROCESSED_DIR = ETL_DIR / "data" / "processed"
if str(ETL_DIR) not in sys.path:
    sys.path.insert(0, str(ETL_DIR))

ITEMS_SQL = """
SELECT pv.id::text AS variant_id, pv.variant_sku, p.id::text AS product_id, p.name AS product_name,
       c.id AS category_id, c.name AS category_name, COALESCE(pv.size, 'M') AS size,
       COALESCE(pv.color_id, 0) AS color_id, COALESCE(col.name, 'default') AS color_name,
       COALESCE(p.gender::text, 'unisex') AS gender, pv.price::float AS price,
       CASE WHEN pv.price < 50 THEN 'budget' WHEN pv.price < 120 THEN 'mid'
            WHEN pv.price < 300 THEN 'premium' ELSE 'luxury' END AS price_range,
       (SELECT image_url FROM product_images WHERE product_id = p.id ORDER BY id LIMIT 1) AS primary_image_url
FROM product_variants pv
JOIN products p ON pv.product_id = p.id
JOIN categories c ON p.category_id = c.id
LEFT JOIN colors col ON pv.color_id = col.id
WHERE pv.is_active
"""

UNUSABLE_SQL = """
SELECT interaction_type::text AS interaction_type, COUNT(*) AS events,
       COUNT(*) FILTER (WHERE user_id IS NULL) AS without_user,
       COUNT(*) FILTER (WHERE variant_id IS NULL) AS without_variant
FROM product_interaction_events
WHERE occurred_at >= NOW() - make_interval(days => %(days)s)
GROUP BY 1 ORDER BY 1
"""


def align_embeddings(items: pd.DataFrame, source_dir: Path = PROCESSED_DIR):
    """Return (variant_ids, embeddings) for the items whose SKU has a CLIP vector."""
    catalogue = pd.read_csv(source_dir / "item_features.csv", usecols=["variant_id", "variant_sku"])
    embeddings = np.load(source_dir / "clip_item_embeddings.npy", allow_pickle=False)
    row_of_id = {vid: row for row, vid in enumerate(
        np.load(source_dir / "variant_ids.npy", allow_pickle=False).tolist())}
    row_of_sku = {sku: row_of_id[vid] for vid, sku in catalogue.itertuples(index=False) if vid in row_of_id}
    rows = items["variant_sku"].map(row_of_sku)
    found = rows.notna()
    return items.loc[found, "variant_id"].to_numpy(dtype=str), embeddings[rows[found].astype(int)]


def export(conn, output_dir: Path, lookback_days: int = 365, source_dir: Path = PROCESSED_DIR,
           synthetic: bool = False) -> dict:
    """Write the files LightFMTrainer.load_data() reads. Returns a summary."""
    from etl_pipeline import ETLPipeline

    etl = ETLPipeline({})
    etl.conn = conn
    by_type = pd.read_sql(UNUSABLE_SQL, conn, params={"days": lookback_days})
    interactions = etl.build_interaction_matrix(lookback_days)
    interactions = interactions.dropna(subset=["user_id", "variant_id"])
    items = pd.read_sql(ITEMS_SQL, conn)

    interactions = interactions[interactions["variant_id"].isin(items["variant_id"])]
    if "normalized_score" not in interactions:  # the ETL omits it when there are no events
        interactions = interactions.assign(normalized_score=1.0)
    items = items[items["variant_id"].isin(interactions["variant_id"])].reset_index(drop=True)
    variant_ids, embeddings = align_embeddings(items, source_dir)

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True)  # never overwrite an existing export
    if synthetic:
        (output_dir / "SYNTHETIC.txt").write_text("SYNTHETIC events exported from a test database.\n")
    interactions.reset_index(drop=True).to_pickle(output_dir / "interactions.pkl")
    # Only the id: the ETL's preferred_* columns are computed from every order, held-out
    # ones included, so using them would leak the test set into the features.
    interactions[["user_id"]].drop_duplicates().reset_index(drop=True).to_pickle(output_dir / "user_features.pkl")
    items.to_pickle(output_dir / "item_features.pkl")
    np.save(output_dir / "clip_item_embeddings.npy", embeddings)
    np.save(output_dir / "variant_ids.npy", variant_ids)
    with open(output_dir / "variant_id_mapping.pkl", "wb") as f:
        pickle.dump({vid: row for row, vid in enumerate(variant_ids.tolist())}, f)

    return {
        "user_item_pairs": len(interactions),
        "users": int(interactions["user_id"].nunique()),
        "items": len(items),
        "clip_coverage": round(len(variant_ids) / len(items), 4) if len(items) else 0.0,
        "events_by_type": by_type.to_dict("records"),
    }
