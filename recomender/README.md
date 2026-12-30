# Recommender: huấn luyện LightFM và theo dõi bằng MLflow

> **SYNTHETIC:** mọi con số trong file này đến từ dữ liệu **giả lập (synthetic)**. Chúng chỉ chứng minh pipeline chạy được, không chứng minh chất lượng gợi ý, và không được dùng như số liệu thật.

Trạng thái: luồng retrain và endpoint gợi ý theo user đã có, nhưng **chưa có model nào được huấn luyện trên người dùng thật**. Endpoint trả 503 cho đến khi một model vượt qua cổng chất lượng. Backend và giao diện web chưa gọi endpoint này. Các gợi ý đang phục vụ vẫn là content-based (CLIP + Qdrant).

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

Trên bộ này, đổi một trong hai (loss hoặc CLIP bins) đều cải thiện rõ. Nhưng CLIP bins không phải nguyên nhân duy nhất: khi retrain từ một database thử nghiệm, cũng synthetic nhưng không có user feature, BPR + CLIP đạt validation AUC 0.642 (bỏ CLIP: 0.669, WARP: 0.648). Các user feature ngẫu nhiên trong `hidden_prefs` nhiều khả năng cũng góp phần gây nhiễu; điều này chưa được tách riêng để kiểm chứng. Sở thích synthetic chỉ dựa vào category và màu, nên điều này chưa chứng minh CLIP gây hại trên dữ liệu thật. Ablation chọn epoch theo validation AUC, còn trainer chọn theo validation P@10, vì vậy cùng cấu hình mặc định lại có hai giá trị P@10 (0.0036 và 0.0008). Mọi kết quả chỉ chạy với một seed. Oracle và ablation là script chạy một lần, không nằm trong repo; ablation được lưu trong experiment `lightfm-synthetic-ablation`.

## Hạn chế đã biết

- `normalized_score` không được truyền vào `fit_partial`, nên mua hàng và xem hàng có trọng số như nhau.
- Khi chấm test, chỉ item trong train bị loại khỏi danh sách xếp hạng, item trong validation thì không.
- `preferred_*` trong ETL được tính từ toàn bộ đơn hàng trước khi chia tập, nên có nguy cơ data leakage.
- `num_threads=4` khiến kết quả thay đổi nhẹ giữa các lần chạy.

## Retrain trên dữ liệu thật

```
PostgreSQL → xuất dữ liệu (chỉ đọc) → đủ dữ liệu? → train 3 cấu hình → chọn theo validation AUC
           → cổng chất lượng trên tập test → publish → API tự nạp model mới
```

Cần thêm `pip install psycopg2-binary python-dotenv`. Phải khai báo database, vì mặc định trong `config.py` khác với file compose:

```bash
mkdir -p recomender/etl/data/mlflow
cd recomender/etl/data/mlflow          # MLflow ghi artifact vào ./mlruns của thư mục hiện tại
export DB_HOST=localhost DB_PORT=5433 DB_NAME=eshop DB_USER=app DB_PASSWORD=...
export MLFLOW_TRACKING_URI="sqlite:///$PWD/mlflow.db"
python ../../model_tranning/retrain.py --mlflow
```

Dòng cuối in ra JSON với `status`:

| status | Ý nghĩa |
|---|---|
| `skipped` | Chưa đủ dữ liệu: mặc định cần 100 user có từ 3 tương tác và 1.000 tương tác. Chạy lại sau |
| `rejected` | Đã train nhưng không hơn baseline đủ rõ. Model đang dùng giữ nguyên |
| `promoted` | Model mới được đưa vào dùng |

Cổng chất lượng yêu cầu AUC trên tập test hơn baseline tốt nhất (popularity hoặc 0.5) ít nhất 0.02, tính ở cận dưới của khoảng tin cậy bootstrap 95%. Ngưỡng 100/1.000/0.02 là kinh nghiệm, chỉnh bằng `--min-users`, `--min-interactions`, `--margin`. Tập test được chia ngẫu nhiên, không theo thời gian.

Mỗi lần chạy tạo một thư mục trong `etl/data/lightfm/<version>/`; `current.json` trỏ tới bản đang dùng. Muốn quay lại bản cũ thì sửa `version` trong file đó. Thư mục cũ không tự bị xóa.

Khác với `etl_pipeline.py` (ghi đè `data/processed` và `TRUNCATE` hai bảng feature), bước xuất dữ liệu chỉ đọc database. Nó giữ `variant_id` của database và nối CLIP embedding qua `variant_sku`, vì UUID thay đổi mỗi lần seed. Nó cũng không dùng các cột `preferred_*`, tránh data leakage.

### Sự kiện nào được dùng

Chỉ sự kiện có cả `user_id` và `variant_id`. Hiện web gửi lượt xem trang sản phẩm **không kèm** `variantId` (chỉ có khi khách chọn màu và size); wishlist và rating cũng vậy. Các sự kiện này bị bỏ qua, và số lượng được in trong `export.events_by_type`.

### API

`GET /recommend/user/{user_id}?k=10` trả về `source` là `lightfm`, hoặc `popularity` nếu model chưa biết user. API chỉ cần `numpy`, không cần `lightfm`. Đường dẫn model đổi được bằng `LIGHTFM_MODEL_ROOT`. Service không có xác thực, nên chỉ cho backend gọi, không mở ra trình duyệt.

### Chạy định kỳ

Bật `lightfm.enabled` trong `Docker/scheduler_config.json` (mặc định tắt, hằng tuần). `scheduler.py` chỉ đọc file này khi có `--config`. Docker image hiện chưa cài `lightfm`; nếu LightFM nằm ở venv riêng, thêm `"python": "/đường/dẫn/venv/bin/python"` vào mục `lightfm`. Chạy scheduler trong Docker chưa được thử.

### Giới hạn

- Mua hàng và xem hàng vẫn có trọng số như nhau khi train.
- Món đã xem và biến thể còn bán được chốt tại lúc train; thay đổi sau đó chỉ có hiệu lực ở lần retrain kế tiếp.

### Test

```bash
python -m pytest recomender/etl/model_tranning/test_lightfm_mlflow.py recomender/etl/model_tranning/test_retrain.py
cd recomender && python -m pytest etl/Content_Base_Model/tests   # cần fastapi, httpx, redis, qdrant-client
```

Cảnh báo: `scripts/load_patagonia_seed.sh` chạy `TRUNCATE ... CASCADE` trên bảng sản phẩm, xóa luôn các tương tác. Đừng chạy trên database cần giữ dữ liệu.
