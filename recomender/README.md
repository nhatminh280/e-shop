# Recommender: huấn luyện LightFM và theo dõi bằng MLflow

> **SYNTHETIC:** mọi con số trong file này đến từ dữ liệu **giả lập (synthetic)**. Chúng chỉ chứng minh pipeline chạy được, không chứng minh chất lượng gợi ý, và không được dùng như số liệu thật.

Trạng thái: LightFM được huấn luyện offline. Chưa có API nào trong repo nạp `lightfm_model.pkl`; FastAPI hiện phục vụ gợi ý content-based (CLIP + Qdrant).

## Cài đặt (Python 3.12)

`pip install lightfm==1.17` thất bại trên Python 3.12 vì hai lý do: `setup.py` gán thuộc tính lên `__builtins__` (lỗi `'dict' object has no attribute '__LIGHTFM_SETUP__'`), và file C đi kèm do Cython 0.29.33 sinh ra dùng trường nội bộ đã bị bỏ (`ob_digit`, `curexc_traceback`). Cách build đã dùng, chạy trong một thư mục tạm với venv đang bật:

```bash
pip install numpy pandas scipy scikit-learn mlflow pytest setuptools wheel "Cython==0.29.37"
pip install requests
curl -LO https://files.pythonhosted.org/packages/1f/96/5ec230f5c27811534af0faaa8525f11c1000ee1c24c8a82c0546d0724aea/lightfm-1.17.tar.gz
tar xzf lightfm-1.17.tar.gz
sed -i 's/^__builtins__.__LIGHTFM_SETUP__ = True/import builtins\nbuiltins.__LIGHTFM_SETUP__ = True/' lightfm-1.17/setup.py
curl -Lo lightfm-1.17/lightfm/_lightfm_fast.pyx.template https://raw.githubusercontent.com/lyst/lightfm/1.17/lightfm/_lightfm_fast.pyx.template
(cd lightfm-1.17 && python setup.py cythonize)
pip install --no-build-isolation --no-deps ./lightfm-1.17
```

## Chạy với dữ liệu synthetic

Item và CLIP embedding là catalogue thật; user và tương tác là bịa. Luôn truyền cả `--data-dir` và `--output-dir`, vì giá trị mặc định trỏ vào `data/processed` và `Models`.

```bash
mkdir -p recomender/etl/data/mlflow
cd recomender/etl/data/mlflow          # MLflow ghi artifact vào ./mlruns của thư mục hiện tại
export MLFLOW_TRACKING_URI="sqlite:///$PWD/mlflow.db"

python ../../model_tranning/make_synthetic_data.py --output-dir ../synthetic/main
python ../../model_tranning/LightFM_tranning.py --data-dir ../synthetic/main \
    --output-dir ../synthetic_models/main \
    --mlflow --experiment-name lightfm-synthetic --run-name synthetic-main

mlflow ui --backend-store-uri "$MLFLOW_TRACKING_URI" --host 127.0.0.1 --port 5000
python -m pytest ../../model_tranning/test_lightfm_mlflow.py
```

Generator ghi file `SYNTHETIC.txt`; trainer thấy file này thì tự thêm `synthetic-` vào tên run và tag `data_type=synthetic`. Hai bộ đối chứng: `--no-signal` (tương tác ngẫu nhiên) và `--hide-preferences` (có tín hiệu nhưng không đưa `preferred_*` cho model).

## Kết quả SYNTHETIC trên tập test (500 user, 1.500 item, seed 42)

| Run | P@10 | R@10 | AUC |
|---|---|---|---|
| `main`: model được cho biết sở thích | 0.0060 | 0.0225 | 0.657 |
| `hidden_prefs`: phải tự học từ tương tác | 0.0008 | 0.0035 | 0.517 |
| `no_signal`: đối chứng, không có gì để học | 0.0032 | 0.0150 | 0.503 |
| Ngẫu nhiên (kỳ vọng) | 0.0018 | 0.0068 | 0.500 |
| Popularity | 0.0024 | 0.0097 | 0.506 |
| Oracle: biết đúng trọng số sinh dữ liệu | 0.0164 | 0.0648 | 0.717 |

Với cấu hình mặc định, model tận dụng được sở thích có sẵn trong user feature nhưng gần như không học được từ lịch sử tương tác. Ablation trên `hidden_prefs`, mỗi dòng chỉ đổi một yếu tố so với mặc định (BPR, lr 0.15, 256 components, có CLIP bins):

| Biến thể | P@10 test | AUC test |
|---|---|---|
| Mặc định | 0.0036 | 0.517 |
| Bỏ 64 chiều CLIP bins | 0.0108 | 0.673 |
| Đổi loss BPR sang WARP, giữ CLIP | 0.0090 | 0.660 |
| Giảm lr xuống 0.05 | 0.0020 | 0.507 |

Vấn đề nằm ở sự kết hợp BPR với CLIP bins; đổi một trong hai đều cải thiện rõ. Sở thích synthetic chỉ dựa vào category và màu, nên điều này chưa chứng minh CLIP gây hại trên dữ liệu thật. Ablation chọn epoch theo validation AUC, còn trainer chọn theo validation P@10, vì vậy cùng cấu hình mặc định lại có hai giá trị P@10 (0.0036 và 0.0008). Mọi kết quả chỉ chạy với một seed. Oracle và ablation là script chạy một lần, không nằm trong repo; ablation được lưu trong experiment `lightfm-synthetic-ablation`.

## Hạn chế đã biết

- `normalized_score` không được truyền vào `fit_partial`, nên mua hàng và xem hàng có trọng số như nhau.
- Khi chấm test, chỉ item trong train bị loại khỏi danh sách xếp hạng, item trong validation thì không.
- `preferred_*` trong ETL được tính từ toàn bộ đơn hàng trước khi chia tập, nên có nguy cơ data leakage.
- `num_threads=4` khiến kết quả thay đổi nhẹ giữa các lần chạy.

## Chạy trên dữ liệu thật

Không chạy thẳng `etl_pipeline.py`: nó ghi đè `data/processed`, `TRUNCATE` hai bảng feature trong database, và không lọc sự kiện thiếu `user_id`/`variant_id` (wishlist, rating, khách ẩn danh), khiến trainer dừng với `Null variant_id found`. Đoạn dưới chỉ đọc database và ghi ra thư mục mới. Phần nối SKU đã được thử với file seed trong repo; phần truy vấn database **chưa được chạy thử** vì chưa có database nào có dữ liệu. Chạy từ `recomender/etl`, cần `pip install psycopg2-binary`:

```python
import os, pickle, shutil
import numpy as np, pandas as pd, psycopg2
from etl_pipeline import ETLPipeline

out = "data/real/2026-01"
etl = ETLPipeline({})
etl.conn = psycopg2.connect(os.environ["DATABASE_URL"])
etl.conn.set_session(readonly=True)

ids = np.load("data/processed/variant_ids.npy", allow_pickle=False)
items = pd.read_csv("data/processed/item_features.csv")
events = etl.build_interaction_matrix(lookback_days=3650).dropna(subset=["user_id", "variant_id"])
db_variants = pd.read_sql("SELECT id::text AS db_id, variant_sku FROM product_variants", etl.conn)

# UUID của variant thay đổi theo từng lần seed, còn SKU thì không: đổi sang UUID mà embedding dùng.
joined = db_variants.merge(items[["variant_id", "variant_sku"]], on="variant_sku")
events["variant_id"] = events["variant_id"].map(dict(zip(joined["db_id"], joined["variant_id"])))
known = events["variant_id"].isin(ids)
print(f"{known.sum()}/{len(events)} tương tác khớp với embedding")
assert known.mean() > 0.9, "Quá ít tương tác khớp embedding: kiểm tra lại variant_sku"
users = etl.extract_user_features()

os.makedirs(out)  # báo lỗi nếu đã tồn tại, để không ghi đè
events[known].to_pickle(f"{out}/interactions.pkl")
users.to_pickle(f"{out}/user_features.pkl")
items.to_pickle(f"{out}/item_features.pkl")
for name in ("clip_item_embeddings.npy", "variant_ids.npy"):
    shutil.copy(f"data/processed/{name}", out)
with open(f"{out}/variant_id_mapping.pkl", "wb") as f:
    pickle.dump({v: i for i, v in enumerate(ids.tolist())}, f)
```

Sau đó huấn luyện, từ `recomender/etl/data/mlflow` với `MLFLOW_TRACKING_URI` như trên:

```bash
python ../../model_tranning/LightFM_tranning.py --data-dir ../real/2026-01 \
    --output-dir ../real_models/2026-01 \
    --mlflow --experiment-name lightfm-real --run-name real-2026-01
```

Cảnh báo: `scripts/load_patagonia_seed.sh` chạy `clean_catalog.sql` trước khi nạp seed. Đừng chạy script này trên database đang có tương tác cần giữ.
