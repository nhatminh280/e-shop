"""
SYNTHETIC interaction data for smoke-testing LightFM_tranning.py.

The items (attributes and CLIP embeddings) are the real catalogue. The users and
every interaction are INVENTED: each synthetic user gets one favourite category and
one favourite colour, and is more likely to interact with items that match them.

Metrics obtained on this data only show that the pipeline runs and can recover a
signal that was planted on purpose. They say nothing about recommendation quality
for real shoppers and must not be reported as real results.

Usage:
    python make_synthetic_data.py --output-dir ../data/synthetic/main
    python make_synthetic_data.py --output-dir ../data/synthetic/no_signal --no-signal
    python make_synthetic_data.py --output-dir ../data/synthetic/hidden_prefs --hide-preferences
"""

import argparse
import pickle
from pathlib import Path

import numpy as np
import pandas as pd

PROCESSED_DIR = Path(__file__).resolve().parent.parent / "data" / "processed"
MODELS_DIR = Path(__file__).resolve().parent.parent / "Models"
MARKER = "SYNTHETIC.txt"  # LightFM_tranning.py reads this to label MLflow runs

ITEM_COLUMNS = ["variant_id", "category_id", "category_name", "size",
                "color_id", "color_name", "gender", "price_range"]

# Relative chance of picking an item, by what it shares with the user's taste.
WEIGHT_NEITHER, WEIGHT_COLOR, WEIGHT_CATEGORY, WEIGHT_BOTH = 1.0, 4.0, 6.0, 20.0


def load_catalogue(source_dir: Path):
    """Real item attributes plus CLIP vectors, aligned row by row (no pickle files)."""
    items = pd.read_csv(source_dir / "item_features.csv", usecols=ITEM_COLUMNS)
    embeddings = np.load(source_dir / "clip_item_embeddings.npy", allow_pickle=False)
    variant_ids = np.load(source_dir / "variant_ids.npy", allow_pickle=False)
    row_of = {vid: row for row, vid in enumerate(variant_ids)}
    items = items[items["variant_id"].isin(row_of)].reset_index(drop=True)
    return items, embeddings[items["variant_id"].map(row_of).to_numpy()]


def generate(items, embeddings, n_users=500, n_items=1500, n_groups=8,
             signal=True, hide_preferences=False, seed=42):
    """Return (interactions, user_features, item_features, embeddings)."""
    rng = np.random.default_rng(seed)

    # Keep only common categories/colours so that each combination has several items.
    pool = items[items["category_id"].isin(items["category_id"].value_counts().index[:n_groups])]
    pool = pool[pool["color_id"].isin(pool["color_id"].value_counts().index[:n_groups])]
    chosen = np.sort(rng.choice(pool.index, size=min(n_items, len(pool)), replace=False))
    items, embeddings = items.loc[chosen].reset_index(drop=True), embeddings[chosen]

    categories, colors = items["category_id"].to_numpy(), items["color_id"].to_numpy()
    interactions, users = [], []
    for n in range(n_users):
        user_id = f"synthetic-user-{n:04d}"
        category, color = rng.choice(np.unique(categories)), rng.choice(np.unique(colors))
        same_category, same_color = categories == category, colors == color

        weights = np.full(len(items), WEIGHT_NEITHER)
        if signal:
            weights[same_color] = WEIGHT_COLOR
            weights[same_category] = WEIGHT_CATEGORY
            weights[same_category & same_color] = WEIGHT_BOTH

        size = min(int(rng.integers(20, 41)), len(items) // 2)
        for i in rng.choice(len(items), size=size, replace=False, p=weights / weights.sum()):
            interactions.append((user_id, items["variant_id"].iat[i], rng.uniform(0.05, 1.0)))

        users.append({
            "user_id": user_id,
            "customer_segment": rng.choice(["new", "occasional", "regular", "loyal"]),
            "price_segment": rng.choice(["budget", "mid", "premium", "luxury"]),
            "rating_behavior": rng.choice(["positive", "neutral", "critical", "no_rating"]),
            # 0 is what etl_pipeline.py writes when a preference is unknown
            "preferred_category_id": 0 if hide_preferences else int(category),
            "preferred_color_id": 0 if hide_preferences else int(color),
            "preferred_size": rng.choice(["S", "M", "L", "XL"]),
            "preferred_gender": rng.choice(["mens", "womens", "unisex"]),
        })

    interactions = pd.DataFrame(interactions, columns=["user_id", "variant_id", "normalized_score"])
    return interactions, pd.DataFrame(users), items, embeddings


def write(output_dir: Path, interactions, users, items, embeddings, note=""):
    """Write the files LightFMTrainer.load_data() expects, plus the SYNTHETIC marker."""
    output_dir = Path(output_dir).resolve()
    for protected in (PROCESSED_DIR, MODELS_DIR):
        if output_dir == protected or protected in output_dir.parents:
            raise ValueError(f"Refusing to write synthetic data into {protected}")
    output_dir.mkdir(parents=True, exist_ok=True)

    (output_dir / MARKER).write_text(f"SYNTHETIC data from make_synthetic_data.py. {note}\n")
    interactions.to_pickle(output_dir / "interactions.pkl")
    users.to_pickle(output_dir / "user_features.pkl")
    items.to_pickle(output_dir / "item_features.pkl")
    variant_ids = items["variant_id"].to_numpy(dtype=str)
    np.save(output_dir / "clip_item_embeddings.npy", embeddings)
    np.save(output_dir / "variant_ids.npy", variant_ids)
    with open(output_dir / "variant_id_mapping.pkl", "wb") as f:
        pickle.dump({vid: row for row, vid in enumerate(variant_ids.tolist())}, f)


def main():
    parser = argparse.ArgumentParser(description="Generate SYNTHETIC data for LightFM")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--source-dir", type=Path, default=PROCESSED_DIR)
    parser.add_argument("--users", type=int, default=500)
    parser.add_argument("--items", type=int, default=1500)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--no-signal", action="store_true",
                        help="control: interactions are uniformly random")
    parser.add_argument("--hide-preferences", action="store_true",
                        help="keep the signal but do not give preferred_* to the model")
    args = parser.parse_args()

    items, embeddings = load_catalogue(args.source_dir)
    data = generate(items, embeddings, n_users=args.users, n_items=args.items,
                    signal=not args.no_signal, hide_preferences=args.hide_preferences,
                    seed=args.seed)
    write(args.output_dir, *data,
          note=f"signal={not args.no_signal} hide_preferences={args.hide_preferences} seed={args.seed}")
    print(f"SYNTHETIC data: {len(data[0])} interactions, {len(data[1])} users, "
          f"{len(data[2])} items -> {args.output_dir}")


if __name__ == "__main__":
    main()
