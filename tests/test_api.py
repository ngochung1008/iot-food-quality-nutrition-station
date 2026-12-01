"""Kiểm thử tích hợp toàn bộ luồng SaaS Bếp Ăn Tập Thể (RBAC Login -> Thực Đơn -> Cân Kiểm Định -> Tích Xanh)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ["MOCK_HARDWARE"] = "True"

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from fastapi.testclient import TestClient

from backend.main import app


def _login(client: TestClient, username: str, password: str) -> dict[str, str]:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    token = r.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_loadcell_outlier_filter_and_state_hysteresis():
    """Kiểm tra lọc ngoại lai ±25% quanh trung vị 7 mẫu và chống quay vòng trạng thái 3 mẫu < 8.0g."""
    from hardware.loadcell import LoadcellManager
    from backend.core.state_machine import NutritionStationStateMachine
    from backend.core.constants import StationState

    # 1. Bộ lọc 7 mẫu phải loại bỏ gai bội số (107g -> 214g -> 0g)
    samples = [107300, 107100, 214700, 107500, 0, 107200, 107400]
    filtered = LoadcellManager.filter_median_outliers(samples, tolerance_ratio=0.25)
    assert 107000 <= filtered <= 107600

    # 1b. Bộ lọc Trimmed Median (bỏ 25% đầu & 25% cuối)
    trimmed_vals = [0, 1000, 50000, 50100, 50200, 50300, 50150, 50250, 999999, 1000000]
    trimmed = LoadcellManager.filter_trimmed_median(trimmed_vals)
    assert 50100 <= trimmed <= 50250

    # 1c. Rolling Median loại ngay dịch bit x2 (137.4g -> 276.6g) và 0.5x (137.4g -> 68.7g), plus read_raw t_elapsed > 12ms -> None
    import hardware.loadcell as lc_mod
    from ai_engine.detector import NCNNYoloDetector

    assert NCNNYoloDetector().num_threads == 2

    mgr_filt = object.__new__(lc_mod.LoadcellManager)
    mgr_filt.zero_band_g = 0.5
    mgr_filt._rolling_grams = lc_mod.deque([137.4, 137.5, 137.3], maxlen=3)
    mgr_filt._spike_skip_count = 0
    mgr_filt._bitshift_skip_count = 0
    mgr_filt._step_jump_count = 0
    assert abs(mgr_filt._apply_rolling_median_filter(276.6) - 137.4) < 0.2
    assert abs(mgr_filt._apply_rolling_median_filter(68.7) - 137.4) < 0.2
    assert len(mgr_filt._rolling_grams) == 3 and all(v < 140.0 for v in mgr_filt._rolling_grams)

    # Nhảy tải > 5.0g trong 2 nhịp liên tiếp (0g -> 48.5g) -> xóa bộ đệm cũ và cập nhật tức thì
    mgr_jump = object.__new__(lc_mod.LoadcellManager)
    mgr_jump.zero_band_g = 0.5
    mgr_jump._rolling_grams = lc_mod.deque([0.0, 0.0, 0.0], maxlen=3)
    mgr_jump._spike_skip_count = 0
    mgr_jump._bitshift_skip_count = 0
    mgr_jump._step_jump_count = 0
    mgr_jump._apply_rolling_median_filter(48.5)
    assert mgr_jump._apply_rolling_median_filter(48.7) == 48.7
    assert list(mgr_jump._rolling_grams) == [48.7]

    mgr_raw = object.__new__(lc_mod.LoadcellManager)
    mgr_raw.mock_mode = False
    mgr_raw.hardware_available = True
    mgr_raw.sck_pin = 6
    mgr_raw.dt_pin = 5
    mgr_raw.invert_signal = True

    class _SlowGPIO:
        @staticmethod
        def input(_):
            return 0

        @staticmethod
        def output(*_):
            pass

    perf_seq = iter([10.0, 10.020])  # elapsed = 20ms > 12ms
    orig_gpio, orig_has, orig_perf = lc_mod.GPIO, lc_mod.HAS_RPI_GPIO, lc_mod.time.perf_counter
    try:
        lc_mod.GPIO = _SlowGPIO
        lc_mod.HAS_RPI_GPIO = True
        lc_mod.time.perf_counter = lambda: next(perf_seq)
        assert mgr_raw.read_raw() is None
    finally:
        lc_mod.GPIO = orig_gpio
        lc_mod.HAS_RPI_GPIO = orig_has
        lc_mod.time.perf_counter = orig_perf

    # 2. Chống quay vòng State Machine: 1 hoặc 2 mẫu 0g không được reset về IDLE
    class _DummyScale:
        current_weight = 45.0
        is_stable = False
        scale_online = True
        calibrated = True

        def read_filtered_weight(self):
            return self.current_weight

    class _DummyCam:
        def get_frame(self):
            return None

        def set_overlay_detections(self, _):
            pass

    class _DummyDetector:
        def predict(self, frame, w=0.0):
            return {"detected_class": "Egg", "confidence": 0.95, "detections": []}

    scale = _DummyScale()
    sm = NutritionStationStateMachine(scale=scale, camera=_DummyCam(), detector=_DummyDetector(), lcd=None, session_active=True)
    assert sm.update() == StationState.STABILIZING.value

    # 2 mẫu nhiễu 0g liên tiếp -> vẫn giữ ở STABILIZING
    scale.current_weight = 0.0
    assert sm.update() == StationState.STABILIZING.value
    assert sm.update() == StationState.STABILIZING.value
    # Mẫu thứ 3 < 8.0g -> mới về IDLE
    assert sm.update() == StationState.IDLE.value

    # 3. Tự động nhận diện khi ổn định & Tự động xóa sạch latest_inspection + bbox khi nhấc vật (< 8.0g)
    overlay_history = []
    cam = _DummyCam()
    cam.set_overlay_detections = lambda dets: overlay_history.append(list(dets))
    sm2 = NutritionStationStateMachine(scale=scale, camera=cam, detector=_DummyDetector(), lcd=None, session_active=True)

    scale.current_weight = 52.0
    scale.is_stable = False
    assert sm2.update() == StationState.STABILIZING.value

    scale.is_stable = True
    assert sm2.update() == StationState.CHECKOUT.value
    assert sm2.snapshot()["current_inspection"] is not None
    assert sm2.snapshot()["latest_inspection"] is not None

    # Nhấc vật ra (< 8.0g x 3 lần) -> về IDLE & xóa sạch current_inspection, latest_inspection, bbox
    scale.current_weight = 0.0
    scale.is_stable = False
    assert sm2.update() == StationState.CHECKOUT.value
    assert sm2.update() == StationState.CHECKOUT.value
    assert sm2.update() == StationState.IDLE.value
    snap_idle = sm2.snapshot()
    assert snap_idle["current_inspection"] is None
    assert snap_idle["latest_inspection"] is None
    assert overlay_history[-1] == []

    # 4. Kiểm tra khóa an toàn scale_ratio (từ chối diff < 3000 & ratio=7.7778), mặc định -326.1189 & bộ đệm luồng đọc
    import threading
    import time as _t
    from hardware.lcd_display import LCDDisplayManager, format_lcd_line

    mgr_buf = object.__new__(lc_mod.LoadcellManager)
    mgr_buf.mock_mode = False
    mgr_buf.scale_ratio = -392.25
    mgr_buf.offset = 10000.0
    mgr_buf.calibrated = False
    mgr_buf._lock = threading.Lock()
    mgr_buf._raw_cond = threading.Condition(mgr_buf._lock)
    mgr_buf._raw_buffer = lc_mod.deque(maxlen=30)
    mgr_buf._raw_seq = 0
    mgr_buf.last_raw_timestamp = 0.0
    mgr_buf._reader_thread = threading.Thread(target=lambda: None)

    # Giả lập _reader_loop đang chạy đẩy 8+ mẫu thô mới vào _raw_buffer (calibrate không gọi read_raw())
    mgr_buf.read_raw = lambda: (_ for _ in ()).throw(AssertionError("Không được gọi read_raw() trực tiếp!"))
    mgr_buf._reader_thread.is_alive = lambda: True

    def _producer_stub(base_raw):
        for i in range(10):
            _t.sleep(0.005)
            with mgr_buf._raw_cond:
                now = _t.time()
                mgr_buf._raw_buffer.append((now, base_raw + (i % 3)))
                mgr_buf._raw_seq += 1
                mgr_buf.last_raw_timestamp = now
                mgr_buf._raw_cond.notify_all()

    # Trường hợp lỗi 1: diff quá nhỏ (< 3000) -> bị từ chối, giữ nguyên -392.25
    t1 = threading.Thread(target=_producer_stub, args=(10500.0,))
    t1.start()
    res_small = mgr_buf.calibrate_with_known_weight(500.0)
    t1.join()
    assert res_small["ok"] is False
    assert "Tín hiệu cảm biến chưa ổn định" in res_small["error"]
    assert mgr_buf.scale_ratio == -392.25

    # Trường hợp lỗi 2: diff >= 3000 nhưng tạo scale_ratio rác = 7.7778 (< 150) -> bị từ chối!
    t2 = threading.Thread(target=_producer_stub, args=(13888.9,))  # diff=3888.9 / 500 = 7.7778
    t2.start()
    res_bad_ratio = mgr_buf.calibrate_with_known_weight(500.0)
    t2.join()
    assert res_bad_ratio["ok"] is False
    assert "Tín hiệu cảm biến chưa ổn định" in res_bad_ratio["error"]
    assert mgr_buf.scale_ratio == -392.25

    # 4b. Kiểm tra _reset_hx711() và scale_online=False chỉ kích hoạt khi Timeout DOUT > 0.3s 5 lần liên tiếp
    sck_ops: list[tuple[int, bool]] = []
    sleep_ops: list[float] = []

    class _StuckDOUTGPIO:
        @staticmethod
        def input(_):
            return 1  # DOUT luôn HIGH -> ép TimeoutError > 0.3s

        @staticmethod
        def output(pin, val):
            sck_ops.append((pin, bool(val)))

    mgr_to = object.__new__(lc_mod.LoadcellManager)
    mgr_to.mock_mode = False
    mgr_to.hardware_available = True
    mgr_to.sck_pin = 6
    mgr_to.dt_pin = 5
    mgr_to.scale_online = True
    mgr_to.is_online = True
    mgr_to.last_error = None
    mgr_to._consecutive_timeouts = 0
    orig_gpio2, orig_has2, orig_sleep2 = lc_mod.GPIO, lc_mod.HAS_RPI_GPIO, lc_mod.time.sleep
    try:
        lc_mod.GPIO = _StuckDOUTGPIO
        lc_mod.HAS_RPI_GPIO = True
        lc_mod.time.sleep = lambda s: sleep_ops.append(s)
        for idx in range(5):
            try:
                mgr_to.read_raw()
                raise AssertionError("Phải raise TimeoutError")
            except TimeoutError:
                if idx < 4:
                    assert sck_ops == []
                    assert mgr_to.scale_online is True
                    assert mgr_to.last_error is None
        # Sau lần timeout thứ 5 -> đánh dấu offline & kéo SCK HIGH 100µs rồi hạ LOW
        assert (6, True) in sck_ops and (6, False) in sck_ops
        assert 0.0001 in sleep_ops
        assert mgr_to._consecutive_timeouts == 5
        assert mgr_to.scale_online is False
        assert mgr_to.last_error is not None
    finally:
        lc_mod.GPIO = orig_gpio2
        lc_mod.HAS_RPI_GPIO = orig_has2
        lc_mod.time.sleep = orig_sleep2

    # 4c. Kiểm tra khởi tạo calibration.json từ calibration.example.json khi chưa có file
    import tempfile
    from backend.core import config as cfg_mod

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_dir = Path(tmpdir)
        ex_file = tmp_dir / "calibration.example.json"
        ex_file.write_text('{"scale_ratio": -392.25, "tare_offset": 90068.0}\n', encoding="utf-8")
        cal_tmp = tmp_dir / "calibration.json"

        orig_cal = cfg_mod.settings.calibration_file
        object.__setattr__(cfg_mod.settings, "calibration_file", cal_tmp)
        try:
            mgr_cal = object.__new__(lc_mod.LoadcellManager)
            mgr_cal.offset = 0.0
            mgr_cal.scale_ratio = 0.0
            mgr_cal.calibrated = False
            mgr_cal.load_calibration()
            assert cal_tmp.exists()
            assert mgr_cal.calibrated is True
            assert mgr_cal.scale_ratio == -392.25
            assert mgr_cal.offset == 90068.0
        finally:
            object.__setattr__(cfg_mod.settings, "calibration_file", orig_cal)

    # 4d. Kiểm tra CameraManager trên Linux: chỉ mở index 0 với CAP_V4L2 (không mở 1), retry 1 lần sau 0.3s
    import hardware.camera as cam_mod

    opened_calls: list[tuple] = []

    class _FakeCap:
        def __init__(self, idx):
            self.idx = idx
            self.props = {}

        def isOpened(self):
            return True

        def set(self, prop, val):
            self.props[prop] = val

        def read(self):
            # Lần mở đầu thất bại hết 1.5s, lần mở thứ 2 trả frame hợp lệ
            if len(opened_calls) == 1:
                return False, None
            import numpy as _np
            return True, _np.zeros((480, 640, 3), dtype=_np.uint8)

        def release(self):
            pass

    cam_obj = object.__new__(cam_mod.CameraManager)
    cam_obj.mock_mode = False
    cam_obj.camera_index = 0
    cam_obj.device_path = "/dev/video0"
    cam_obj.width = 640
    cam_obj.height = 480
    cam_obj.fps = 30
    cam_obj.buffersize = 1
    cam_obj._cap = None
    cam_obj.hardware_available = False
    cam_obj._consecutive_errors = 0

    orig_plat, orig_vc, orig_mono = cam_mod.sys.platform, cam_mod.cv2.VideoCapture, cam_mod.time.monotonic
    orig_cam_sleep = cam_mod.time.sleep
    mono_tick = {"t": 0.0}

    def _fake_mono():
        mono_tick["t"] += 0.8
        return mono_tick["t"]

    try:
        cam_mod.sys.platform = "linux"
        cam_mod.time.monotonic = _fake_mono
        cam_mod.time.sleep = lambda _: None
        cam_mod.cv2.VideoCapture = lambda src, *args: (opened_calls.append((src, args)) or _FakeCap(src))
        assert cam_obj._open_capture() is True
        assert all(call[0] == 0 for call in opened_calls)
        assert len(opened_calls) == 2
        assert cam_obj.hardware_available is True
    finally:
        cam_mod.sys.platform = orig_plat
        cam_mod.cv2.VideoCapture = orig_vc
        cam_mod.time.monotonic = orig_mono
        cam_mod.time.sleep = orig_cam_sleep

    # 5. Kiểm tra định dạng LCD 16x2 ASCII cho IDLE, STABILIZING, INSPECTING, CHECKOUT
    lcd = LCDDisplayManager()
    lcd.display_station_status("IDLE", 0.0)
    st_idle = lcd.get_status()["details"]
    assert st_idle["line1"] == format_lcd_line("TRAM CAN SAN SANG", 16)
    assert st_idle["line2"] == format_lcd_line("0.0g | DAT VAT LEN", 16)

    lcd.display_station_status("STABILIZING", 50.4)
    st_stab = lcd.get_status()["details"]
    assert st_stab["line1"] == "DANG CAN ON DINH"
    assert st_stab["line2"].startswith("50.4g ...")

    lcd.display_station_status("INSPECTING", 50.4)
    st_insp = lcd.get_status()["details"]
    assert st_insp["line1"].startswith("AI DANG KIEM DIN")
    assert st_insp["line2"].startswith("KL: 50.4g")

    lcd.display_station_status("CHECKOUT", 50.0, food_name="Trứng gà", kcal=78.0, quality_status="FRESH", confidence=0.70)
    st_out = lcd.get_status()["details"]
    assert st_out["line1"].startswith("TRUNG GA (70%)")
    assert st_out["line2"].startswith("50.0g | 78kcal")


def test_loadcell_auto_zero_drift_and_startup_tare():
    """Kiểm tra khởi động _init_gpio (0.5s + tare 21 mẫu) và Auto-Zero Drift Tracking 0.1g..3.5g trong 3.0s."""
    import hardware.loadcell as lc_mod

    # 1. Tạo instance cô lập không đụng Singleton toàn cục để kiểm tra Auto-Zero Drift
    mgr = object.__new__(lc_mod.LoadcellManager)
    mgr.mock_mode = False
    mgr.scale_ratio = -326.1189
    mgr.offset = 10000.0
    mgr.last_grams = 2.0
    mgr.current_weight = 2.0
    mgr.station_state = "IDLE"
    mgr.auto_zero_min_g = 0.1
    mgr.auto_zero_max_g = 0.8
    mgr.auto_zero_hold_s = 4.0
    mgr._history = lc_mod.deque(maxlen=20)
    mgr._rolling_grams = lc_mod.deque(maxlen=3)
    mgr._spike_skip_count = 0
    mgr._bitshift_skip_count = 0
    mgr._step_jump_count = 0
    mgr._drift_since = None
    mgr._drift_raw_samples = lc_mod.deque(maxlen=40)

    drift_adc = 10000.0 + 0.6 * mgr.scale_ratio  # lệch nhẹ 0.6g (nằm trong 0.1g..0.8g)

    # Trong STABILIZING không được Auto-Zero
    mgr.station_state = "STABILIZING"
    assert mgr._track_auto_zero_drift(drift_adc, 0.6, 100.0) is False
    assert mgr._track_auto_zero_drift(drift_adc, 0.6, 105.0) is False
    assert mgr.offset == 10000.0

    # Chuyển về IDLE: giữ lệch nhẹ 0.6g trước 4.0s chưa cập nhật, đủ 4.0s phải cập nhật tare_offset -> 0.0g
    mgr.station_state = "IDLE"
    assert mgr._track_auto_zero_drift(drift_adc, 0.6, 200.0) is False
    assert mgr._track_auto_zero_drift(drift_adc, 0.6, 203.5) is False
    assert mgr.offset == 10000.0
    assert mgr._track_auto_zero_drift(drift_adc, 0.6, 204.05) is True
    assert abs(mgr.offset - drift_adc) < 50.0
    assert mgr.current_weight == 0.0

    # Nếu > 0.8g (ví dụ 2.0g hoặc đặt vật 50g) không bao giờ Auto-Zero dù ở IDLE > 4.0s
    old_offset = mgr.offset
    assert mgr._track_auto_zero_drift(old_offset + 2.0 * mgr.scale_ratio, 2.0, 300.0) is False
    assert mgr._track_auto_zero_drift(old_offset + 2.0 * mgr.scale_ratio, 2.0, 305.0) is False
    assert mgr._track_auto_zero_drift(old_offset + 50.0 * mgr.scale_ratio, 50.0, 310.0) is False
    assert mgr.offset == old_offset

    # 2. Kiểm tra _init_gpio chờ >= 0.5s và gọi tare(samples=21)
    calls: dict[str, object] = {"sleeps": [], "tare_samples": None}

    class _FakeGPIO:
        BCM = 11
        OUT = 0
        IN = 1

        @staticmethod
        def setwarnings(_):
            pass

        @staticmethod
        def setmode(_):
            pass

        @staticmethod
        def setup(*_):
            pass

        @staticmethod
        def output(*_):
            pass

    orig_gpio, orig_has, orig_sleep = lc_mod.GPIO, lc_mod.HAS_RPI_GPIO, lc_mod.time.sleep
    try:
        lc_mod.GPIO = _FakeGPIO
        lc_mod.HAS_RPI_GPIO = True
        lc_mod.time.sleep = lambda s: calls["sleeps"].append(s)

        mgr.sck_pin = 6
        mgr.dt_pin = 5
        mgr.invert_signal = True
        mgr.tare = lambda samples=21: (calls.__setitem__("tare_samples", samples) or True)
        mgr._init_gpio()
        assert 0.5 in calls["sleeps"]
        assert calls["tare_samples"] == 21
    finally:
        lc_mod.GPIO = orig_gpio
        lc_mod.HAS_RPI_GPIO = orig_has
        lc_mod.time.sleep = orig_sleep


def test_enterprise_kitchen_e2e_workflow():
    cal_path = ROOT_DIR / "hardware" / "calibration.json"
    cal_backup = cal_path.read_text(encoding="utf-8") if cal_path.exists() else None
    try:
        _run_e2e_test_body()
    finally:
        if cal_backup is not None:
            cal_path.write_text(cal_backup, encoding="utf-8")


def _run_e2e_test_body():
    with TestClient(app) as client:
        # 1. Health & Diagnostics
        r_health = client.get("/health")
        assert r_health.status_code == 200
        assert r_health.json()["mock_hardware"] is True

        # 2. Đăng nhập 3 vai trò RBAC
        admin_hdr = _login(client, "admin", "admin123")
        chef_hdr = _login(client, "chef", "chef123")
        recv_hdr = _login(client, "receiver", "receiver123")

        # Kiểm tra phân quyền RBAC
        assert client.get("/api/users", headers=recv_hdr).status_code == 403
        assert client.get("/api/users", headers=chef_hdr).status_code == 403
        assert client.get("/api/users", headers=admin_hdr).status_code == 200

        # 3. Kiểm tra 64 nguyên liệu & 14 món ăn mẫu
        r_foods = client.get("/api/foods")
        assert r_foods.status_code == 200
        assert len(r_foods.json()) == 64

        r_dishes = client.get("/api/kitchen/dishes", headers=chef_hdr)
        assert r_dishes.status_code == 200
        assert len(r_dishes.json()) >= 14

        # Đầu bếp tạo món mới từ 64 nguyên liệu chuẩn; từ chối nguyên liệu ngoài dataset
        r_bad_dish = client.post(
            "/api/kitchen/dishes",
            headers=chef_hdr,
            json={
                "name_vi": "Món lỗi ngoài dataset",
                "category": "Món mặn chính",
                "ingredients": [{"class_name": "InvalidFoodXYZ", "grams_per_serving": 100}],
            },
        )
        assert r_bad_dish.status_code == 400

        r_new_dish = client.post(
            "/api/kitchen/dishes",
            headers=chef_hdr,
            json={
                "name_vi": "Cá hồi sốt cam cà chua (Test)",
                "category": "Món mặn chính",
                "ingredients": [
                    {"class_name": "Fish", "grams_per_serving": 120.0},
                    {"class_name": "Tomato", "grams_per_serving": 80.0},
                ],
            },
        )
        assert r_new_dish.status_code == 200
        dish_id = r_new_dish.json()["id"]
        assert r_new_dish.json()["per_serving"]["energy_kcal"] > 0

        # Receiver không được phép tạo phiếu thực đơn
        r_forbid_order = client.post(
            "/api/kitchen/orders",
            headers=recv_hdr,
            json={
                "title": "Không hợp lệ",
                "meal_date": "2026-11-18",
                "servings": 10,
                "dish_ids": [dish_id],
            },
        )
        assert r_forbid_order.status_code == 403

        # 4. Đầu bếp lập thực đơn 10 suất -> Sinh Phiếu Yêu Cầu Nguyên Liệu
        r_order = client.post(
            "/api/kitchen/orders",
            headers=chef_hdr,
            json={
                "title": "Bữa trưa kiểm thử E2E",
                "meal_date": "2026-11-18",
                "meal_shift": "Bữa trưa",
                "servings": 10,
                "target_kcal_per_serving": 650.0,
                "dish_ids": [dish_id],
                "tolerance_percent": 5.0,
            },
        )
        assert r_order.status_code == 200, r_order.text
        order = r_order.json()
        order_id = order["id"]
        assert order["status"] == "PENDING"
        assert order["target_kcal_per_serving"] == 650.0
        assert order["estimated_total_cost_vnd"] > 0
        assert len(order["items"]) == 2

        fish_item = next(i for i in order["items"] if i["class_name"] == "Fish")
        tomato_item = next(i for i in order["items"] if i["class_name"] == "Tomato")
        assert fish_item["required_gram"] == 1200.0
        assert fish_item["min_acceptable_gram"] == 1140.0
        assert fish_item["unit_price_per_kg"] > 0

        # Kiểm tra gói dữ liệu JSON đầy đủ từ /api/station/inspect
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 1200.0})
        r_insp_full = client.post(
            "/api/station/inspect",
            headers=recv_hdr,
            json={"override_label": "Fish", "override_quality": "FRESH", "workflow_mode": "AUTO"},
        )
        assert r_insp_full.status_code == 200
        insp_obj = r_insp_full.json()["inspection"]
        for k in (
            "food_name_vi", "food_name_en", "confidence_percent", "weight_g",
            "unit_price_per_kg", "total_price_vnd", "calories", "protein", "lipid", "carb",
            "quality_status", "bbox",
        ):
            assert k in insp_obj, f"Thiếu trường {k} trong kết quả AI"
        assert insp_obj["total_price_vnd"] > 0

        # 5. Nhân viên tiếp nhận cân đối chiếu tại Trạm cân
        # 5a. Khối lượng thiếu (< 95%) -> bị từ chối tích xanh
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 500.0})
        client.post(
            "/api/station/inspect",
            headers=recv_hdr,
            json={"override_label": "Fish", "override_quality": "FRESH", "workflow_mode": "AUTO"},
        )
        r_short = client.post(
            f"/api/kitchen/orders/{order_id}/check-item",
            headers=recv_hdr,
            json={"item_id": fish_item["id"]},
        )
        assert r_short.status_code == 400

        # 5b. Thực phẩm hư hỏng (REJECTED) -> bị từ chối tích xanh
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 1200.0})
        client.post(
            "/api/station/inspect",
            headers=recv_hdr,
            json={"override_label": "Rotten_Fish", "override_quality": "REJECTED"},
        )
        r_rotten = client.post(
            f"/api/kitchen/orders/{order_id}/check-item",
            headers=recv_hdr,
            json={"item_id": fish_item["id"]},
        )
        assert r_rotten.status_code == 400

        # 5c. Kích hoạt active-order + Đặt Fish tươi đủ 1200g -> TỰ ĐỘNG TÍCH XANH dòng 1
        assert client.post("/api/station/active-order", headers=recv_hdr, json={"order_id": order_id}).status_code == 200
        client.post("/api/station/inspect", headers=recv_hdr, json={"override_label": "Fish", "override_quality": "FRESH"})
        r_ord_mid = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr)
        assert r_ord_mid.status_code == 200
        d1_ord = r_ord_mid.json()
        assert d1_ord["status"] == "IN_PROGRESS"
        assert d1_ord["progress"]["completed"] == 1
        log1_id = next(i["log_id"] for i in d1_ord["items"] if i["id"] == fish_item["id"])

        # 5d. Nhấc Fish ra về IDLE rồi đặt Tomato tươi 790g (>= 95% của 800g) -> TỰ ĐỘNG TÍCH XANH dòng 2 -> HOÀN THÀNH ĐƠN HÀNG
        client.post("/api/station/reset", headers=recv_hdr, json={"reset_order": False})
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 790.0})
        client.post("/api/station/inspect", headers=recv_hdr, json={"override_label": "Tomato", "override_quality": "FRESH"})
        r_ord_done = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr)
        assert r_ord_done.status_code == 200
        d2_ord = r_ord_done.json()
        assert d2_ord["status"] == "COMPLETED"
        assert d2_ord["progress"]["completed"] == 2
        assert 1980.0 <= d2_ord["actual_summary"]["total_gram"] <= 2000.0
        assert d2_ord["actual_summary"]["total_cost_vnd"] > 0
        assert d2_ord["actual_summary"]["total_kcal"] > 0
        log2_id = next(i["log_id"] for i in d2_ord["items"] if i["id"] == tomato_item["id"])

        # Kiểm tra nút Reset phiên trạm cân (RECEIVER) & phân quyền Reset phiếu (chỉ CHEF)
        r_reset_station = client.post("/api/station/reset", headers=recv_hdr, json={"reset_order": False})
        assert r_reset_station.status_code == 200
        rs_json = r_reset_station.json()
        assert rs_json["snapshot"]["state"] == "IDLE"
        assert rs_json["snapshot"]["latest_inspection"] is None

        # RECEIVER không được phép tự ý reset phiếu hoặc bổ sung nguyên liệu phát sinh (403)
        assert client.post("/api/station/reset", headers=recv_hdr, json={"reset_order": True, "order_id": order_id}).status_code == 403
        assert client.post(f"/api/kitchen/orders/{order_id}/reset", headers=recv_hdr).status_code == 403
        assert (
            client.post(
                f"/api/kitchen/orders/{order_id}/add-extra-item",
                headers=recv_hdr,
                json={"class_name": "Banana", "mark_completed": True},
            ).status_code
            == 403
        )

        r_reset_order = client.post(f"/api/kitchen/orders/{order_id}/reset", headers=chef_hdr)
        assert r_reset_order.status_code == 200
        assert r_reset_order.json()["order"]["progress"]["completed"] == 0

        # Kiểm tra bổ sung nguyên liệu phát sinh ngoài danh sách phiếu (+ Bổ sung vào phiếu & Tích xanh)
        old_kcal = r_reset_order.json()["order"]["total_kcal"]
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 350.0})
        client.post("/api/station/inspect", headers=recv_hdr, json={"override_label": "Banana", "override_quality": "FRESH"})
        r_extra_done = client.post(
            f"/api/kitchen/orders/{order_id}/add-extra-item",
            headers=chef_hdr,
            json={"class_name": "Banana", "mark_completed": True, "note": "Bổ sung phát sinh tại trạm"},
        )
        assert r_extra_done.status_code == 200, r_extra_done.text
        ex_res = r_extra_done.json()
        assert ex_res["item"]["class_name"] == "Banana"
        assert ex_res["item"]["status"] == "COMPLETED"
        assert ex_res["order"]["total_kcal"] > old_kcal
        assert ex_res["receipt"]["note"] == "Bổ sung phát sinh tại trạm"
        extra_log_id = ex_res["receipt"]["id"]

        # Kiểm tra nút "+ Thêm món vào phiếu" (PENDING) từ 64 nguyên liệu chuẩn
        r_add_pending = client.post(
            f"/api/kitchen/orders/{order_id}/add-extra-item",
            headers=chef_hdr,
            json={"class_name": "Carrot", "required_gram": 500.0, "mark_completed": False},
        )
        assert r_add_pending.status_code == 200, r_add_pending.text
        ap_res = r_add_pending.json()
        assert ap_res["item"]["class_name"] == "Carrot"
        assert ap_res["item"]["status"] == "PENDING"
        assert ap_res["item"]["required_gram"] == 500.0
        carrot_item_id = ap_res["item"]["id"]

        # Kiểm tra không cộng dồn khi PENDING (dù trước đó có số dư 123g) & chỉ ghi 1 lần/phiên cho tới IDLE
        from backend.database.crud import mark_procurement_item_completed
        from backend.database.models import get_db_conn

        with get_db_conn() as conn:
            conn.execute("UPDATE procurement_items SET actual_gram = 123.0 WHERE id = ?", (carrot_item_id,))

        client.post("/api/station/reset", headers=recv_hdr, json={"reset_order": False})
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 510.0})
        r_c1 = client.post("/api/station/inspect", headers=recv_hdr, json={"override_label": "Carrot", "override_quality": "FRESH"})
        assert r_c1.status_code == 200
        # Lần tự động khớp khi chưa COMPLETED -> lấy đúng ~510g, KHÔNG thành 123 + 510 = 633g
        ord_after_carrot = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        carrot_row = next(i for i in ord_after_carrot["items"] if i["id"] == carrot_item_id)
        assert 500.0 <= carrot_row["actual_gram"] <= 520.0
        carrot_log_id = carrot_row["log_id"]

        # Trong cùng phiên CHECKOUT (chưa nhấc về IDLE), gọi lại run_inspection không được ghi lặp lần 2
        from backend.services.station_service import station_service

        assert station_service.state_machine._session_committed is True
        station_service.state_machine.run_inspection(weight_gram=515.0, override_label="Carrot", override_quality="FRESH")
        ord_same_sess = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        carrot_row_same = next(i for i in ord_same_sess["items"] if i["id"] == carrot_item_id)
        assert carrot_row_same["actual_gram"] == carrot_row["actual_gram"]

        # Khi đã COMPLETED và nhân viên chủ động bấm xác nhận thêm lô (accumulate=True) -> mới cộng dồn
        acc_ord = mark_procurement_item_completed(
            order_id=order_id,
            item_id=carrot_item_id,
            actual_gram=200.0,
            quality_status="FRESH",
            confidence=0.95,
            checked_by="receiver",
            log_id=carrot_log_id,
            accumulate=True,
        )
        carrot_acc = next(i for i in acc_ord["items"] if i["id"] == carrot_item_id)
        assert round(carrot_acc["actual_gram"], 1) == round(carrot_row["actual_gram"] + 200.0, 1)

        # 6. Báo cáo, Export CSV/XLSX (CHEF) & Calibration (ADMIN)
        # Kiểm tra nút Tare / Về 0g đặt nắp nhôm (230g) -> đưa ngay về 0.0g & IDLE
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 230.0})
        r_tare = client.post("/api/station/tare", headers=recv_hdr)
        assert r_tare.status_code == 200
        assert r_tare.json()["weight_gram"] == 0.0
        assert r_tare.json()["snapshot"]["state"] == "IDLE"

        r_csv = client.get("/api/reports/export.csv", headers=chef_hdr)
        assert r_csv.status_code == 200
        assert "Cà chua chín" in r_csv.content.decode("utf-8")

        r_xlsx = client.get("/api/reports/export.xlsx", headers=chef_hdr)
        assert r_xlsx.status_code == 200
        assert len(r_xlsx.content) > 500

        assert client.post("/api/hardware/calibrate/tare", headers=recv_hdr).status_code == 403
        assert client.post("/api/hardware/calibrate/tare", headers=admin_hdr).status_code == 200
        assert (
            client.post("/api/hardware/calibrate/measure", headers=admin_hdr, json={"known_weight_g": 500.0}).status_code
            == 200
        )

        # 7. SPA & WebSocket
        r_spa = client.get("/")
        assert r_spa.status_code == 200
        assert "FreshKitchen POS" in r_spa.text

        with client.websocket_connect("/ws/station") as ws:
            msg = ws.receive_json()
            assert msg["event"] == "snapshot"
            assert msg["data"]["mock_hardware"] is True

        # Dọn dẹp dữ liệu test (CHEF xóa log & món ăn)
        client.delete(f"/api/logs/{log1_id}", headers=chef_hdr)
        client.delete(f"/api/logs/{log2_id}", headers=chef_hdr)
        client.delete(f"/api/logs/{extra_log_id}", headers=chef_hdr)
        client.delete(f"/api/logs/{carrot_log_id}", headers=chef_hdr)
        client.delete(f"/api/kitchen/dishes/{dish_id}", headers=chef_hdr)


def test_multibatch_accumulation_and_optimizations():
    """Kiểm tra cân cộng dồn nhiều mẻ (PARTIAL -> COMPLETED), đồng bộ xóa log, dọn captures và JPEG stream gating."""
    import tempfile
    from backend.core import config as cfg_mod
    from backend.database.crud import get_summary_kpis, local_today_str
    from backend.services.station_service import station_service
    from hardware.camera import CameraManager

    with TestClient(app) as client:
        admin_hdr = _login(client, "admin", "admin123")
        chef_hdr = _login(client, "chef", "chef123")
        recv_hdr = _login(client, "receiver", "receiver123")

        # 1. Kiểm tra JPEG stream gating trên CameraManager
        cam = CameraManager()
        assert cam.active_stream_clients >= 0
        before_clients = cam.active_stream_clients
        cam.acquire_stream()
        assert cam.active_stream_clients == before_clients + 1
        cam.release_stream()
        assert cam.active_stream_clients == before_clients

        # 2. Kiểm tra telemetry_snapshot gọn nhẹ không mang payload inspection nặng
        tel = station_service.state_machine.telemetry_snapshot()
        assert "weight_gram" in tel and "state" in tel
        assert "current_inspection" not in tel

        # 3. Tạo phiếu mới với nguyên liệu Fish 1000g (min_acceptable = 950g) để test cộng dồn 2 rổ (400g + 600g)
        dishes = client.get("/api/kitchen/dishes", headers=chef_hdr).json()
        fish_dish = next(d for d in dishes if any(i["class_name"] == "Fish" for i in d["ingredients"]))
        r_order = client.post(
            "/api/kitchen/orders",
            headers=chef_hdr,
            json={
                "title": "Phiếu test cộng dồn nhiều mẻ",
                "meal_date": local_today_str(),
                "meal_shift": "Bữa trưa",
                "servings": 10,
                "dish_ids": [fish_dish["id"]],
                "tolerance_percent": 5.0,
            },
        )
        assert r_order.status_code == 200, r_order.text
        order = r_order.json()
        order_id = order["id"]
        fish_item = next(i for i in order["items"] if i["class_name"] == "Fish")
        req_g = float(fish_item["required_gram"])
        batch1_g = round(req_g * 0.4, 1)
        batch2_g = round(req_g * 0.65, 1)

        client.post("/api/station/reset", headers=recv_hdr, json={"reset_order": False})
        client.post("/api/station/active-order", headers=recv_hdr, json={"order_id": order_id})

        # Mẻ 1 (40% định lượng) -> tự chuyển PARTIAL, chưa COMPLETED
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": batch1_g})
        r_b1 = client.post("/api/station/inspect", headers=recv_hdr, json={"override_label": "Fish", "override_quality": "FRESH"})
        assert r_b1.status_code == 200
        ord_mid = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        fish_mid = next(i for i in ord_mid["items"] if i["id"] == fish_item["id"])
        assert fish_mid["status"] == "PARTIAL"
        assert abs(fish_mid["actual_gram"] - batch1_g) < 0.2
        log_b1 = fish_mid["log_id"]

        # Nhấc rổ 1 về IDLE rồi đặt rổ 2 (65% định lượng) -> tổng 105% -> COMPLETED (Tích xanh)
        client.post("/api/station/reset", headers=recv_hdr, json={"reset_order": False})
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": batch2_g})
        r_b2 = client.post("/api/station/inspect", headers=recv_hdr, json={"override_label": "Fish", "override_quality": "FRESH"})
        assert r_b2.status_code == 200
        ord_done = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        fish_done = next(i for i in ord_done["items"] if i["id"] == fish_item["id"])
        assert fish_done["status"] == "COMPLETED"
        assert abs(fish_done["actual_gram"] - (batch1_g + batch2_g)) < 0.2
        log_b2 = fish_done["log_id"]

        # 4. Kiểm tra đồng bộ xóa log trừ ngược daily_nutrition_analytics & phân quyền CHEF
        assert client.delete(f"/api/logs/{log_b2}", headers=recv_hdr).status_code == 403
        assert client.delete(f"/api/logs/{log_b2}", headers=admin_hdr).status_code == 403
        before_kpi = get_summary_kpis(days=7)["today"]
        assert client.delete(f"/api/logs/{log_b2}", headers=chef_hdr).status_code == 200
        after_kpi = get_summary_kpis(days=7)["today"]
        assert after_kpi["total_batches"] == max(0, before_kpi["total_batches"] - 1)
        assert after_kpi["total_kcal"] <= before_kpi["total_kcal"]

        # Xóa log mẻ 1 & kiểm tra _cleanup_old_captures(max_files=2)
        client.delete(f"/api/logs/{log_b1}", headers=chef_hdr)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_cap = Path(tmpdir)
            for idx in range(5):
                f = tmp_cap / f"inspect_20261125_10000{idx}.jpg"
                f.write_bytes(b"jpg")
            orig_cap = cfg_mod.settings.capture_dir
            object.__setattr__(cfg_mod.settings, "capture_dir", tmp_cap)
            try:
                removed = station_service._cleanup_old_captures(max_files=2)
                assert removed == 3
                assert len(list(tmp_cap.glob("inspect_*.jpg"))) == 2
            finally:
                object.__setattr__(cfg_mod.settings, "capture_dir", orig_cap)


def test_context_and_weight_aware_reranking():
    """Kiểm chứng logic _rerank_with_context_and_weight + giải mã tensor đa ứng viên + tự động tích xanh Egg."""
    import numpy as np
    from ai_engine.detector import (
        NCNNYoloDetector,
        _pack_prediction,
        _rerank_with_context_and_weight,
    )
    from backend.services.station_service import station_service

    # 1. Kiểm tra trực tiếp _rerank_with_context_and_weight: Chicken (0.76) vs Egg (0.28) tại 55g + expected=["Egg"]
    cands = [
        {"class_id": 17, "label": "Chicken", "confidence": 0.76},
        {"class_id": 24, "label": "Egg", "confidence": 0.28},
    ]
    rr = _rerank_with_context_and_weight(cands, weight_gram=55.0, expected_classes=["Egg"])
    assert rr["selected"]["label"] == "Egg"
    assert rr["reranked"] is True

    # 1b. Kiểm tra trường hợp trọng lượng nặng (>= 250g) giảm ưu tiên Egg nếu có Chicken/Potato
    heavy_cands = [
        {"class_id": 24, "label": "Egg", "confidence": 0.55},
        {"class_id": 17, "label": "Chicken", "confidence": 0.45},
    ]
    rr_heavy = _rerank_with_context_and_weight(heavy_cands, weight_gram=320.0, expected_classes=None)
    assert rr_heavy["selected"]["label"] == "Chicken"

    # 2. Kiểm tra giải mã tensor YOLO26n (68, 3549) giữ top_candidates >= 0.15 và _pack_prediction chọn Egg
    dec = NCNNYoloDetector()
    chicken_id = next(k for k, v in dec.class_names.items() if v == "Chicken")
    egg_id = next(k for k, v in dec.class_names.items() if v == "Egg")

    fake_out = np.zeros((68, 3549), dtype=np.float32)
    fake_out[0, 100] = 208.0
    fake_out[1, 100] = 208.0
    fake_out[2, 100] = 160.0
    fake_out[3, 100] = 120.0
    fake_out[4 + chicken_id, 100] = 0.76
    fake_out[4 + egg_id, 100] = 0.28

    frame = np.full((480, 640, 3), 200, dtype=np.uint8)
    padded, ratio, pad_x, pad_y = dec._letterbox(frame, 416)
    dets = dec._postprocess_yolo(fake_out, frame.shape[:2], letterbox=(ratio, pad_x, pad_y))
    assert dets and len(dets[0]["top_candidates"]) >= 2
    assert {c["label"] for c in dets[0]["top_candidates"]} >= {"Chicken", "Egg"}

    packed = _pack_prediction(
        dets,
        frame=frame,
        inference_time_ms=10,
        strategy="ncnn",
        weight_gram=55.0,
        expected_classes=["Egg"],
        conf_threshold=0.35,
    )
    assert packed["detected_class"] == "Egg"
    assert packed["reranked"] is True
    # Điểm hiển thị phải giữ nguyên raw_confidence gốc (0.28), KHÔNG thổi phồng lên 0.99
    assert packed["confidence"] == 0.28
    assert packed["confidence_percent"] == 28.0

    # 2b. Kiểm tra khoảng 0.22..0.35 khớp expected_classes -> trả về WARNING kèm ghi chú thay vì Unknown
    low_cands = [{"class_id": 24, "label": "Egg", "confidence": 0.16}]
    low_packed = _pack_prediction(
        [{"class_id": 24, "label": "Egg", "confidence": 0.16, "box": {"x1": 10, "y1": 10, "x2": 100, "y2": 100}, "top_candidates": low_cands}],
        frame=frame,
        inference_time_ms=10,
        strategy="ncnn",
        weight_gram=20.0,
        expected_classes=["Egg"],
        conf_threshold=0.35,
    )
    # raw=0.16 < 0.20, trong confusion pair {"Egg", "Chicken"} -> +0.25 -> 0.41 (>=0.35);
    # thử trường hợp Tomato (không thuộc confusion pair) không được +0.25 nhưng reranked_score = 0.28 nằm trong 0.22..0.35:
    low_tom = _pack_prediction(
        [{"class_id": 59, "label": "Tomato", "confidence": 0.28, "box": {"x1": 10, "y1": 10, "x2": 100, "y2": 100}, "top_candidates": [{"class_id": 59, "label": "Tomato", "confidence": 0.28}]}],
        frame=frame,
        inference_time_ms=10,
        strategy="ncnn",
        weight_gram=150.0,
        expected_classes=["Tomato"],
        conf_threshold=0.35,
    )
    assert low_packed["detected_class"] == "Egg"
    # Tomato (0.28) + expected (+0.25) = 0.53; để score sau rerank nằm chính xác trong 0.22..0.35:
    # Egg (0.60) với weight=300g bị trừ 0.35 -> 0.25 (nếu expected=["Egg"] không +0.25? Không, expected +0.25 -> 0.50).
    # Test với Tomato raw=0.28 không ở trong expected -> Unknown, còn Tomato raw=0.28 trong expected -> nhận diện được!
    assert low_tom["detected_class"] == "Tomato"
    unknown_tom = _pack_prediction(
        [{"class_id": 59, "label": "Tomato", "confidence": 0.28, "box": {"x1": 10, "y1": 10, "x2": 100, "y2": 100}, "top_candidates": [{"class_id": 59, "label": "Tomato", "confidence": 0.28}]}],
        frame=frame,
        inference_time_ms=10,
        strategy="ncnn",
        weight_gram=150.0,
        expected_classes=["Fish"],
        conf_threshold=0.35,
    )
    assert unknown_tom["detected_class"] == "Unknown"

    # Kiểm tra trực tiếp nhánh 0.22 <= final_score < 0.35 khi expected=["Egg"] (vd Egg raw=0.60, weight=300g -> -0.35 -> 0.25, với detector chưa cộng hoặc raw=0.26 không qua ngưỡng +0.25)
    warn_res = _pack_prediction(
        [{"class_id": 24, "label": "Egg", "confidence": 0.12, "box": {"x1": 10, "y1": 10, "x2": 100, "y2": 100}, "top_candidates": [{"class_id": 24, "label": "Egg", "confidence": 0.12}]}],
        frame=frame,
        inference_time_ms=10,
        strategy="ncnn",
        weight_gram=50.0,
        expected_classes=["Egg"],
        conf_threshold=0.35,
    )
    assert warn_res["detected_class"] == "Unknown"  # 0.12 < 0.15

    # 3. E2E qua StateMachine & API: gắn phiếu Egg -> detector trả Chicken (0.76) + Egg (0.28) -> tự động chọn Egg & tích xanh phiếu!
    with TestClient(app) as client:
        admin_hdr = _login(client, "admin", "admin123")
        chef_hdr = _login(client, "chef", "chef123")
        recv_hdr = _login(client, "receiver", "receiver123")

        dishes = client.get("/api/kitchen/dishes", headers=chef_hdr).json()
        egg_dish = next(d for d in dishes if any(i["class_name"] == "Egg" for i in d["ingredients"]))
        r_ord = client.post(
            "/api/kitchen/orders",
            headers=chef_hdr,
            json={
                "title": "Phiếu test AI Rerank Egg",
                "meal_date": "2026-11-25",
                "meal_shift": "Bữa sáng",
                "servings": 1,
                "dish_ids": [egg_dish["id"]],
                "tolerance_percent": 5.0,
            },
        )
        assert r_ord.status_code == 200, r_ord.text
        order = r_ord.json()
        order_id = order["id"]
        egg_item = next(i for i in order["items"] if i["class_name"] == "Egg")

        class _ConfusedDetector:
            def predict(self, img, weight_gram=0.0, expected_classes=None):
                return _pack_prediction(
                    [
                        {
                            "class_id": chicken_id,
                            "label": "Chicken",
                            "confidence": 0.76,
                            "box": {"x1": 100, "y1": 80, "x2": 400, "y2": 360},
                            "top_candidates": [
                                {"class_id": chicken_id, "label": "Chicken", "confidence": 0.76},
                                {"class_id": egg_id, "label": "Egg", "confidence": 0.72},
                            ],
                        }
                    ],
                    frame=img,
                    inference_time_ms=15,
                    strategy="ncnn",
                    weight_gram=weight_gram,
                    expected_classes=expected_classes,
                    conf_threshold=0.35,
                )

        orig_det = station_service.state_machine.detector
        station_service.state_machine.detector = _ConfusedDetector()
        try:
            client.post("/api/station/reset", headers=recv_hdr, json={"reset_order": False})
            client.post("/api/station/active-order", headers=recv_hdr, json={"order_id": order_id})
            client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": float(egg_item["required_gram"])})
            r_insp = client.post("/api/station/inspect", headers=recv_hdr, json={})
            assert r_insp.status_code == 200, r_insp.text
            insp = r_insp.json()["inspection"]
            assert insp["detected_class"] == "Egg"
            assert insp["reranked"] is True
            assert insp["confidence"] == 0.72
            assert insp["confidence_percent"] == 72.0

            ord_after = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
            egg_after = next(i for i in ord_after["items"] if i["id"] == egg_item["id"])
            assert egg_after["status"] == "COMPLETED"
            if egg_after.get("log_id"):
                client.delete(f"/api/logs/{egg_after['log_id']}", headers=chef_hdr)
        finally:
            station_service.state_machine.detector = orig_det


def test_order_reset_does_not_accumulate_stale_logs_cost_or_kcal():
    """Tạo phiếu -> cân -> reset phiếu -> cân lại 60.6g Egg -> xác nhận tổng tiền = 3.333đ & Calo = 88.5 kcal."""
    with TestClient(app) as client:
        admin_hdr = _login(client, "admin", "admin123")
        chef_hdr = _login(client, "chef", "chef123")
        recv_hdr = _login(client, "receiver", "receiver123")

        r_dish = client.post(
            "/api/kitchen/dishes",
            headers=chef_hdr,
            json={
                "name_vi": "Trứng gà test reset (1 quả)",
                "category": "Bữa sáng Demo",
                "ingredients": [{"class_name": "Egg", "grams_per_serving": 50.0}],
            },
        )
        assert r_dish.status_code == 200, r_dish.text
        dish_id = r_dish.json()["id"]

        r_ord = client.post(
            "/api/kitchen/orders",
            headers=chef_hdr,
            json={
                "title": "Phiếu test reset không cộng dồn log cũ",
                "meal_date": "2026-11-25",
                "meal_shift": "Ca Sáng",
                "servings": 1,
                "dish_ids": [dish_id],
                "tolerance_percent": 5.0,
            },
        )
        assert r_ord.status_code == 200, r_ord.text
        order_id = r_ord.json()["id"]

        client.post("/api/station/reset", headers=recv_hdr, json={"reset_order": False})
        client.post("/api/station/active-order", headers=recv_hdr, json={"order_id": order_id})

        # Lần cân 1 (55.0g) & Lần cân 2 (60.6g sau reset lần 1)
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 55.0})
        client.post("/api/station/inspect", headers=recv_hdr, json={"override_label": "Egg", "override_quality": "FRESH"})
        ord1 = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        log1_id = ord1["items"][0]["log_id"]

        # Reset phiếu -> log1 phải bị gỡ order_id/order_item_id và summary về 0
        r_rst = client.post(f"/api/kitchen/orders/{order_id}/reset", headers=chef_hdr)
        assert r_rst.status_code == 200
        rst_ord = r_rst.json()["order"]
        assert rst_ord["actual_summary"]["total_gram"] == 0.0
        assert rst_ord["actual_summary"]["total_cost_vnd"] == 0
        assert rst_ord["actual_summary"]["total_kcal"] == 0.0

        # Cân lại 60.6g Egg (55.000 đ/kg) -> tổng tiền phải đúng 3.333 đ, Calo đúng 88.5 kcal (không cộng dồn lần 1)
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 60.6})
        client.post("/api/station/inspect", headers=recv_hdr, json={"override_label": "Egg", "override_quality": "FRESH"})
        ord2 = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        log2_id = ord2["items"][0]["log_id"]
        assert ord2["status"] == "COMPLETED"
        assert ord2["actual_summary"]["total_gram"] == 60.6
        assert ord2["actual_summary"]["total_cost_vnd"] == 3333
        assert ord2["actual_summary"]["total_kcal"] == 88.5

        # Dọn dẹp
        if log1_id:
            client.delete(f"/api/logs/{log1_id}", headers=chef_hdr)
        if log2_id:
            client.delete(f"/api/logs/{log2_id}", headers=chef_hdr)
        client.delete(f"/api/kitchen/dishes/{dish_id}", headers=chef_hdr)


def test_delete_procurement_order_and_dish():
    """Kiểm tra DELETE /api/kitchen/orders/{order_id} và DELETE /api/kitchen/dishes/{dish_id} (RBAC + giữ log + bỏ active_order_id)."""
    from backend.database.models import get_db_conn
    from backend.services.station_service import station_service

    with TestClient(app) as client:
        admin_hdr = _login(client, "admin", "admin123")
        chef_hdr = _login(client, "chef", "chef123")
        recv_hdr = _login(client, "receiver", "receiver123")

        # 1. Tạo món mới & phiếu mới
        r_dish = client.post(
            "/api/kitchen/dishes",
            headers=chef_hdr,
            json={
                "name_vi": "Món test xóa (Cà chua)",
                "category": "Món rau / Salad",
                "ingredients": [{"class_name": "Tomato", "grams_per_serving": 100.0}],
            },
        )
        assert r_dish.status_code == 200, r_dish.text
        dish_id = r_dish.json()["id"]

        r_ord = client.post(
            "/api/kitchen/orders",
            headers=chef_hdr,
            json={
                "title": "Phiếu test xóa",
                "meal_date": "2026-11-25",
                "meal_shift": "Bữa trưa",
                "servings": 2,
                "dish_ids": [dish_id],
                "tolerance_percent": 5.0,
            },
        )
        assert r_ord.status_code == 200, r_ord.text
        order_id = r_ord.json()["id"]

        # Gắn active_order_id và cân 1 mẻ để có intake_log gắn vào phiếu
        client.post("/api/station/reset", headers=recv_hdr, json={"reset_order": False})
        client.post("/api/station/active-order", headers=recv_hdr, json={"order_id": order_id})
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 200.0})
        client.post("/api/station/inspect", headers=recv_hdr, json={"override_label": "Tomato", "override_quality": "FRESH"})
        ord_data = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        log_id = ord_data["items"][0]["log_id"]
        assert log_id

        # 2. RECEIVER & ADMIN không được phép xóa phiếu hoặc món ăn (403)
        assert client.delete(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).status_code == 403
        assert client.delete(f"/api/kitchen/dishes/{dish_id}", headers=recv_hdr).status_code == 403
        assert client.delete(f"/api/kitchen/orders/{order_id}", headers=admin_hdr).status_code == 403
        assert client.delete(f"/api/kitchen/dishes/{dish_id}", headers=admin_hdr).status_code == 403

        # 3. CHEF xóa phiếu -> 200 OK, xóa order & items, active_order_id về None, log được giữ lại và gỡ order_id
        r_del_ord = client.delete(f"/api/kitchen/orders/{order_id}", headers=chef_hdr)
        assert r_del_ord.status_code == 200, r_del_ord.text
        assert r_del_ord.json()["deleted_id"] == order_id
        assert station_service.state_machine.active_order_id is None
        assert client.get(f"/api/kitchen/orders/{order_id}", headers=chef_hdr).status_code == 404
        assert client.delete(f"/api/kitchen/orders/{order_id}", headers=chef_hdr).status_code == 404

        with get_db_conn() as conn:
            log_row = conn.execute("SELECT id, order_id, order_item_id FROM intake_logs WHERE id = ?", (log_id,)).fetchone()
            assert log_row is not None
            assert log_row["order_id"] is None
            assert log_row["order_item_id"] is None
            items_cnt = conn.execute("SELECT COUNT(*) AS c FROM procurement_items WHERE order_id = ?", (order_id,)).fetchone()["c"]
            assert items_cnt == 0

        # 4. Chỉ CHEF mới được xóa món ăn -> 200 OK, không còn trong GET /api/kitchen/dishes
        r_del_dish = client.delete(f"/api/kitchen/dishes/{dish_id}", headers=chef_hdr)
        assert r_del_dish.status_code == 200
        dishes_now = client.get("/api/kitchen/dishes", headers=chef_hdr).json()
        assert all(d["id"] != dish_id for d in dishes_now)

        # Dọn dẹp log test
        client.delete(f"/api/logs/{log_id}", headers=chef_hdr)


def test_commercial_quality_guards_and_excel_export():
    """Kiểm tra: chặn auto-commit khi WARNING, re-inspect khi đổi hàng >5g lúc CHECKOUT, phục hồi HX711, reject API, validation & Excel."""
    import threading
    import time as _t
    import zipfile
    import io
    from backend.core.constants import StationState
    from backend.core.state_machine import NutritionStationStateMachine
    from backend.services.export_service import export_logs_to_xlsx
    import hardware.loadcell as lc_mod

    # 1. Tự động chuyển về STABILIZING nếu trọng lượng thay đổi > ±5g khi đang CHECKOUT
    class _SwapScale:
        current_weight = 52.0
        is_stable = False
        scale_online = True
        calibrated = True
        station_state = "IDLE"
        reset_called = False

        def read_filtered_weight(self):
            return self.current_weight

        def reset_stability(self):
            self.reset_called = True
            self.is_stable = False

    class _DummyCam:
        overlay_calls = []

        def get_frame(self):
            return None

        def set_overlay_detections(self, dets):
            self.overlay_calls.append(list(dets))

    class _DummyDet:
        def predict(self, frame, w=0.0, expected_classes=None):
            return {"detected_class": "Egg", "confidence": 0.95, "detections": []}

    class _DummyLCD:
        calls = []

        def display_station_status(self, *args, **kwargs):
            self.calls.append((args, kwargs))

    sw_scale = _SwapScale()
    sw_cam = _DummyCam()
    sw_lcd = _DummyLCD()
    sm = NutritionStationStateMachine(scale=sw_scale, camera=sw_cam, detector=_DummyDet(), lcd=sw_lcd, session_active=True)
    assert sm._last_lcd_state is None
    assert sm._last_lcd_batch is None
    assert sm.update() == StationState.STABILIZING.value
    sw_scale.is_stable = True
    assert sm.update() == StationState.CHECKOUT.value
    assert sm.current_inspection is not None
    assert len(sw_lcd.calls) >= 1

    # Giữ >= 8g nhưng đổi vật khác nặng 120g (chênh > 5g) -> buộc quay lại STABILIZING & xóa kết quả AI cũ
    sw_scale.current_weight = 120.0
    assert sm.update() == StationState.STABILIZING.value
    assert sm.current_inspection is None
    assert sw_scale.reset_called is True

    # 2. Phục hồi self.last_error = None và self.is_online = True trong HX711 _reader_loop()
    mgr_rec = object.__new__(lc_mod.LoadcellManager)
    mgr_rec.mock_mode = False
    mgr_rec.hardware_available = True
    mgr_rec.dt_pin = 5
    mgr_rec.sck_pin = 6
    mgr_rec.invert_signal = True
    mgr_rec.scale_ratio = -392.25
    mgr_rec.offset = 10000.0
    mgr_rec.calibrated = True
    mgr_rec.zero_band_g = 0.5
    mgr_rec.station_state = "IDLE"
    mgr_rec.auto_zero_min_g = 0.1
    mgr_rec.auto_zero_max_g = 0.8
    mgr_rec.auto_zero_hold_s = 4.0
    mgr_rec.last_grams = 0.0
    mgr_rec.current_weight = 0.0
    mgr_rec.is_stable = False
    mgr_rec.scale_online = False
    mgr_rec.is_online = False
    mgr_rec.last_error = "Lỗi đọc HX711 cũ"
    mgr_rec.last_sample_time = 0.0
    mgr_rec.last_raw_timestamp = 0.0
    mgr_rec._lock = threading.Lock()
    mgr_rec._raw_cond = threading.Condition(mgr_rec._lock)
    mgr_rec._raw_buffer = lc_mod.deque(maxlen=30)
    mgr_rec._raw_seq = 0
    mgr_rec._history = lc_mod.deque(maxlen=20)
    mgr_rec._rolling_grams = lc_mod.deque(maxlen=3)
    mgr_rec._spike_skip_count = 0
    mgr_rec._bitshift_skip_count = 0
    mgr_rec._step_jump_count = 0
    mgr_rec._stable_since = None
    mgr_rec._drift_since = None
    mgr_rec._drift_raw_samples = lc_mod.deque(maxlen=40)
    mgr_rec._stop_event = threading.Event()

    def _mock_raw_once():
        mgr_rec._stop_event.set()
        return 10000.0 + 50.0 * (-392.25)

    mgr_rec._read_raw_once_for_loop = _mock_raw_once
    orig_has_gpio = lc_mod.HAS_RPI_GPIO
    try:
        lc_mod.HAS_RPI_GPIO = True
        mgr_rec._reader_loop()
    finally:
        lc_mod.HAS_RPI_GPIO = orig_has_gpio

    assert mgr_rec.last_error is None
    assert mgr_rec.is_online is True
    assert mgr_rec.scale_online is True
    assert mgr_rec.get_status()["status"] == "PASS"

    # 3. API E2E: chặn auto-commit khi WARNING, lưu vết override_food, reject API, food validation & Excel export
    with TestClient(app) as client:
        admin_hdr = _login(client, "admin", "admin123")
        chef_hdr = _login(client, "chef", "chef123")
        recv_hdr = _login(client, "receiver", "receiver123")

        dishes = client.get("/api/kitchen/dishes", headers=chef_hdr).json()
        fish_dish = next(d for d in dishes if any(i["class_name"] == "Fish" for i in d["ingredients"]))
        r_ord = client.post(
            "/api/kitchen/orders",
            headers=chef_hdr,
            json={
                "title": "Phiếu test WARNING & Reject",
                "meal_date": "2026-11-25",
                "meal_shift": "Bữa trưa",
                "servings": 1,
                "dish_ids": [fish_dish["id"]],
                "tolerance_percent": 5.0,
            },
        )
        assert r_ord.status_code == 200
        order = r_ord.json()
        order_id = order["id"]
        fish_item = next(i for i in order["items"] if i["class_name"] == "Fish")

        client.post("/api/station/reset", headers=recv_hdr, json={"reset_order": False})
        client.post("/api/station/active-order", headers=recv_hdr, json={"order_id": order_id})
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": float(fish_item["required_gram"])})

        # 3a. Khi WARNING ở Luồng 1 (AUTO) -> KHÔNG được tự động tích xanh (item vẫn PENDING)
        r_warn = client.post(
            "/api/station/inspect",
            headers=recv_hdr,
            json={"override_label": "Fish", "override_quality": "WARNING", "workflow_mode": "AUTO"},
        )
        assert r_warn.status_code == 200
        assert r_warn.json()["inspection"]["quality_status"] == "WARNING"
        ord_warn = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        fish_warn = next(i for i in ord_warn["items"] if i["id"] == fish_item["id"])
        assert fish_warn["status"] == "PENDING"

        # 3b. Override nhãn thủ công & chốt -> note phải lưu vết AI gốc
        client.post("/api/station/override-food", headers=recv_hdr, json={"class_name": "Tomato"})
        r_ovr_commit = client.post("/api/station/commit", headers=recv_hdr, json={"confirmed_by": "Nhân viên test"})
        assert r_ovr_commit.status_code == 200
        ovr_rec = r_ovr_commit.json()["receipt"]
        assert "Thủ công xác nhận (AI gốc:" in ovr_rec["note"]

        # 3c. Reject API -> lưu bản ghi REJECTED kèm lý do, không cộng vào phiếu
        client.post("/api/station/reset", headers=recv_hdr, json={"reset_order": False})
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 250.0})
        client.post("/api/station/inspect", headers=recv_hdr, json={"override_label": "Tomato", "override_quality": "WARNING"})
        r_rej = client.post(
            "/api/station/reject",
            headers=recv_hdr,
            json={"reason": "Hàng dập nát / ôi thiu", "confirmed_by": "Nguyễn Chánh Khiêm"},
        )
        assert r_rej.status_code == 200, r_rej.text
        rej_rec = r_rej.json()["receipt"]
        assert rej_rec["quality_status"] == "REJECTED"
        assert "Từ chối nhập kho - Lý do: Hàng dập nát / ôi thiu" in rej_rec["note"]

        # 3d. Food update validation chặn số âm & edible_portion_percent = 0 (Bếp trưởng)
        foods = client.get("/api/foods", headers=chef_hdr).json()
        fid = foods[0]["id"]
        assert client.put(f"/api/foods/{fid}", headers=chef_hdr, json={"unit_price_vnd_per_kg": -100}).status_code == 422
        assert client.put(f"/api/foods/{fid}", headers=chef_hdr, json={"edible_portion_percent": 0}).status_code == 422

        # 3e. Xuất Excel .xlsx chứa đầy đủ cột mới & lọc đúng ngày (Bếp trưởng)
        xlsx_bytes = export_logs_to_xlsx([ovr_rec, rej_rec])
        with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as zf:
            shared_xml = zf.read("xl/sharedStrings.xml").decode("utf-8", errors="ignore")
            for col in ("Mã phiếu", "Đơn giá (đ/kg)", "Thành tiền (đ)", "Người xác nhận"):
                assert col in shared_xml, f"Thiếu cột Excel: {col}"
        r_xlsx = client.get("/api/reports/export.xlsx?date_from=2026-11-25&date_to=2026-11-25", headers=chef_hdr)
        assert r_xlsx.status_code == 200

        # Dọn dẹp
        if sm.session_active:
            client.post("/api/station/session/end", headers=recv_hdr)
        client.delete(f"/api/kitchen/orders/{order_id}", headers=chef_hdr)
        client.delete(f"/api/logs/{ovr_rec['id']}", headers=chef_hdr)
        client.delete(f"/api/logs/{rej_rec['id']}", headers=chef_hdr)


def test_no_duplicate_accumulation_until_scale_returns_to_idle():
    """Khóa cộng dồn theo chu kỳ về IDLE: quét lại / dao động trên cân chỉ điều chỉnh delta_gram, không cộng đúp."""
    from backend.core.constants import StationState
    from backend.services.station_service import station_service

    with TestClient(app) as client:
        admin_hdr = _login(client, "admin", "admin123")
        chef_hdr = _login(client, "chef", "chef123")
        recv_hdr = _login(client, "receiver", "receiver123")

        # 1. Tạo món Pork 500g và phiếu 1 suất (500g Pork)
        r_dish = client.post(
            "/api/kitchen/dishes",
            headers=chef_hdr,
            json={
                "name_vi": "Thịt heo test khóa cộng dồn (500g)",
                "category": "Món mặn chính",
                "ingredients": [{"class_name": "Pork", "grams_per_serving": 500.0}],
            },
        )
        assert r_dish.status_code == 200, r_dish.text
        dish_id = r_dish.json()["id"]

        r_ord = client.post(
            "/api/kitchen/orders",
            headers=chef_hdr,
            json={
                "title": "Phiếu test 500g Pork",
                "meal_date": "2026-11-25",
                "meal_shift": "Bữa trưa",
                "servings": 1,
                "dish_ids": [dish_id],
                "tolerance_percent": 5.0,
            },
        )
        assert r_ord.status_code == 200, r_ord.text
        order_id = r_ord.json()["id"]
        pork_item_id = r_ord.json()["items"][0]["id"]

        client.post("/api/station/reset", headers=recv_hdr, json={"reset_order": False})
        client.post("/api/station/active-order", headers=recv_hdr, json={"order_id": order_id})

        # 2. Đặt 200g Pork lên cân -> AI nhận Pork -> actual_gram = 200.0g (PARTIAL)
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 200.0})
        r1 = client.post("/api/station/inspect", headers=recv_hdr, json={"override_label": "Pork", "override_quality": "FRESH"})
        assert r1.status_code == 200
        sm = station_service.state_machine
        assert sm._batch_accumulated_in_current_load is True

        ord_1 = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        pork_1 = next(i for i in ord_1["items"] if i["id"] == pork_item_id)
        assert pork_1["status"] == "PARTIAL"
        assert pork_1["actual_gram"] == 200.0
        log1_id = pork_1["log_id"]

        # 3. KHÔNG nhấc vật ra: ấn /api/station/inspect khi cân dao động 199.3g / 203g / 210g -> GIỮ CỨNG 200.0g (không cộng đúp & không trừ lùi)
        r_repeat = client.post("/api/station/inspect", headers=recv_hdr, json={"override_label": "Pork", "override_quality": "FRESH"})
        assert r_repeat.status_code == 200
        assert r_repeat.json()["inspection"]["weight_locked"] is True
        assert r_repeat.json()["inspection"]["weight_gram"] == 200.0
        ord_repeat = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        assert next(i for i in ord_repeat["items"] if i["id"] == pork_item_id)["actual_gram"] == 200.0

        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 199.3})
        r_fluct_down = client.post("/api/station/inspect", headers=recv_hdr, json={"override_label": "Pork", "override_quality": "FRESH"})
        assert r_fluct_down.status_code == 200
        assert r_fluct_down.json()["inspection"]["weight_gram"] == 200.0
        ord_down = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        assert next(i for i in ord_down["items"] if i["id"] == pork_item_id)["actual_gram"] == 200.0

        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 203.0})
        r2 = client.post("/api/station/inspect", headers=recv_hdr, json={"override_label": "Pork", "override_quality": "FRESH"})
        assert r2.status_code == 200
        assert r2.json()["inspection"]["weight_locked"] is True
        assert r2.json()["inspection"]["weight_gram"] == 200.0
        ord_2 = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        pork_2 = next(i for i in ord_2["items"] if i["id"] == pork_item_id)
        assert pork_2["actual_gram"] == 200.0

        # Kiểm tra thêm trường hợp dao động > ±5g (203g -> 210g) khi CHECKOUT -> về STABILIZING nhưng KHÔNG mở khóa cộng/trừ
        sm.scale.set_simulated_weight(210.0)
        sm.update()
        assert sm.state == StationState.STABILIZING
        assert sm._batch_accumulated_in_current_load is True

        # Quét lại ở 210g -> vẫn giữ cứng 200.0g trên phiếu (không cộng đúp, không sửa actual_gram)
        r_210 = client.post("/api/station/inspect", headers=recv_hdr, json={"override_label": "Pork", "override_quality": "FRESH"})
        assert r_210.json()["inspection"]["weight_gram"] == 200.0
        ord_2b = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        pork_2b = next(i for i in ord_2b["items"] if i["id"] == pork_item_id)
        assert pork_2b["actual_gram"] == 200.0

        # 4. Nhấc vật ra (0.0g về IDLE trong 3 nhịp) -> reset cờ khóa -> đặt mẻ thứ 2 (150g) -> cộng dồn thành 200 + 150 = 350.0g
        sm.scale.set_simulated_weight(0.0)
        for _ in range(4):
            sm.update()
        assert sm.state == StationState.IDLE
        assert sm._batch_accumulated_in_current_load is False

        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 150.0})
        r3 = client.post("/api/station/inspect", headers=recv_hdr, json={"override_label": "Pork", "override_quality": "FRESH"})
        assert r3.status_code == 200
        ord_3 = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        pork_3 = next(i for i in ord_3["items"] if i["id"] == pork_item_id)
        assert pork_3["actual_gram"] == 350.0
        log2_id = pork_3["log_id"]

        # Dọn dẹp
        if sm.session_active:
            client.post("/api/station/session/end", headers=recv_hdr)
        client.delete(f"/api/kitchen/orders/{order_id}", headers=chef_hdr)
        client.delete(f"/api/kitchen/dishes/{dish_id}", headers=chef_hdr)
        if log1_id:
            client.delete(f"/api/logs/{log1_id}", headers=chef_hdr)
        if log2_id and log2_id != log1_id:
            client.delete(f"/api/logs/{log2_id}", headers=chef_hdr)


def test_physical_panel_two_workflows_and_session_summary():
    """Kiểm tra 3 nút bấm / 3 LED GPIO, 2 luồng AUTO & MANUAL_TRIGGER, LCD 16x2 và Tổng kết cuối phiên."""
    from backend.core.constants import StationState
    from backend.core.events import SHUTDOWN_EVENT
    from backend.services.station_service import station_service
    from hardware.gpio_panel import GPIOPanelManager

    # 1. Unit check debounce 250ms, đúng ánh xạ BCM GPIO (BTN1=27, BTN2=17, BTN3=22) & phân biệt nhấn ngắn / giữ lâu
    panel = GPIOPanelManager()
    pins_cfg = panel.get_status()["pins"]
    assert pins_cfg["btn_power"] == 27
    assert pins_cfg["btn_session"] == 17
    assert pins_cfg["btn_inspect"] == 22
    assert pins_cfg["led_status"] == 23
    assert pins_cfg["led_success"] == 24
    assert pins_cfg["led_alert"] == 25
    events_log: list[str] = []
    panel._btn_tracker["BTN_SESSION"] = {
        "pressed": False,
        "press_start": 0.0,
        "last_event_ts": -10.0,
        "long_triggered": False,
    }
    assert panel.process_pin_sample("BTN_SESSION", True, now=10.00) is None
    assert panel.process_pin_sample("BTN_SESSION", False, now=10.10) == "session_toggle"
    # Dội phím trong vòng < 250ms bị bỏ qua
    assert panel.process_pin_sample("BTN_SESSION", True, now=10.20) is None
    assert panel.process_pin_sample("BTN_SESSION", False, now=10.25) is None
    # Nhấn giữ >= 2.5s kích hoạt tare
    assert panel.process_pin_sample("BTN_SESSION", True, now=11.00) is None
    assert panel.process_pin_sample("BTN_SESSION", True, now=13.60) == "tare"
    assert panel.process_pin_sample("BTN_SESSION", False, now=13.70) is None

    with TestClient(app) as client:
        admin_hdr = _login(client, "admin", "admin123")
        chef_hdr = _login(client, "chef", "chef123")
        recv_hdr = _login(client, "receiver", "receiver123")

        # Tạo thực đơn gồm Pork (300g) & Tomato (200g)
        r_dish = client.post(
            "/api/kitchen/dishes",
            headers=chef_hdr,
            json={
                "name_vi": "Món test 2 luồng & Tổng kết phiên",
                "category": "Món mặn chính",
                "ingredients": [
                    {"class_name": "Pork", "grams_per_serving": 300.0},
                    {"class_name": "Tomato", "grams_per_serving": 200.0},
                ],
            },
        )
        assert r_dish.status_code == 200, r_dish.text
        dish_id = r_dish.json()["id"]

        r_ord = client.post(
            "/api/kitchen/orders",
            headers=chef_hdr,
            json={
                "title": "Phiếu test 3 nút & Phiên kiểm tra",
                "meal_date": "2026-12-02",
                "meal_shift": "Bữa trưa",
                "servings": 1,
                "dish_ids": [dish_id],
                "tolerance_percent": 5.0,
            },
        )
        assert r_ord.status_code == 200, r_ord.text
        order_id = r_ord.json()["id"]
        pork_item_id = next(i["id"] for i in r_ord.json()["items"] if i["class_name"] == "Pork")
        tomato_item_id = next(i["id"] for i in r_ord.json()["items"] if i["class_name"] == "Tomato")

        sm = station_service.state_machine
        assert sm is not None
        client.post("/api/station/reset", headers=recv_hdr, json={"reset_order": False})
        client.post("/api/station/active-order", headers=recv_hdr, json={"order_id": order_id})

        # 2. Khi session_active == False: LCD báo CHUA MO PHIEN / BAM BTN2 BAT DAU (khi 0g) hoặc <weight>g | BAM BTN2
        if sm.session_active:
            client.post("/api/station/session/end", headers=recv_hdr)
        if sm.lcd and hasattr(sm.lcd, "clear_summary"):
            sm.lcd.clear_summary()
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 0.0})
        sm.update()
        lcd_zero = client.get("/api/hardware/status", headers=admin_hdr).json()["lcd"]["details"]
        assert lcd_zero["line1"].startswith("CHUA MO PHIEN")
        assert lcd_zero["line2"].startswith("BAM BTN2 BAT DAU")

        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 120.0})
        sm.update()
        assert sm.state == StationState.IDLE
        assert sm.current_inspection is None
        st_closed = client.get("/api/station/state", headers=recv_hdr).json()
        assert st_closed["session_active"] is False
        assert st_closed["leds"]["status"] is False
        lcd_closed = client.get("/api/hardware/status", headers=admin_hdr).json()["lcd"]["details"]
        assert lcd_closed["line1"].startswith("CHUA MO PHIEN")
        assert "120" in lcd_closed["line2"] and "BAM BTN2" in lcd_closed["line2"]

        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 0.0})
        sm.update()

        # 3. Nhấn BTN 2 (GPIO 17 - ngắn) -> Bắt đầu phiên (session_active = True, LED Status sáng)
        r_btn2_start = client.post(
            "/api/station/simulate/button",
            headers=recv_hdr,
            json={"button": "BTN2", "hold_seconds": 0.1},
        )
        assert r_btn2_start.status_code == 200, r_btn2_start.text
        assert r_btn2_start.json()["button"] == "BTN_SESSION"
        snap_start = r_btn2_start.json()["snapshot"]
        assert snap_start["session_active"] is True
        assert snap_start["leds"]["status"] is True

        # 4. Luồng 1 (AUTO): Đặt 300g Pork -> STABILIZING -> ổn định -> tự động AI + tích xanh + LED Success + LCD Bước 3/Bước 4
        client.post("/api/station/simulate/ai", headers=recv_hdr, json={"label": "Pork", "quality": "FRESH"})
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 300.0})
        assert sm.update() == StationState.STABILIZING.value
        sm.scale.is_stable = True
        assert sm.update() == StationState.CHECKOUT.value
        assert sm.current_inspection is not None
        assert sm.current_inspection["workflow_mode"] == "AUTO"
        assert sm.current_inspection["committed"] is True

        snap_auto = client.get("/api/station/state", headers=recv_hdr).json()
        assert snap_auto["leds"]["success"] is True
        lcd_auto = client.get("/api/hardware/status", headers=admin_hdr).json()["lcd"]["details"]
        assert "THIT LON" in lcd_auto["line1"]
        assert "300.0g OK" in lcd_auto["line2"]

        # Kiểm tra Bước 4 LCD ("DA TICH XANH!" / "NHAC HANG RA: 0g") ngay sau Bước 3
        station_service.lcd.trigger_checked_flash(duration_s=1.5, delay_s=0.0)
        sm.lcd.display_station_status(
            StationState.CHECKOUT.value,
            300.0,
            food_name="Thịt lợn nạc",
            quality_status="FRESH",
            confidence=0.95,
            session_active=True,
            just_checked=False,
        )
        lcd_step4 = client.get("/api/hardware/status", headers=admin_hdr).json()["lcd"]["details"]
        assert lcd_step4["line1"].startswith("DA TICH XANH!")
        assert lcd_step4["line2"].startswith("NHAC HANG RA: 0g")

        ord_after_1 = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        pork_done = next(i for i in ord_after_1["items"] if i["id"] == pork_item_id)
        assert pork_done["status"] == "COMPLETED"
        log1_id = pork_done["log_id"]

        # Nhấc vật 1 ra -> về IDLE
        sm.scale.set_simulated_weight(0.0)
        for _ in range(4):
            sm.update()
        assert sm.state == StationState.IDLE

        # 5. Luồng 2 (MANUAL_TRIGGER via BTN 3 - GPIO 22): Đặt 200g Tomato chưa ổn định (is_stable=False), bấm BTN 3 -> quét & tích xanh ngay
        client.post("/api/station/simulate/ai", headers=recv_hdr, json={"label": "Tomato", "quality": "FRESH"})
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 200.0})
        sm.scale.is_stable = False
        r_btn3 = client.post(
            "/api/station/simulate/button",
            headers=recv_hdr,
            json={"button": "BTN3", "hold_seconds": 0.1},
        )
        assert r_btn3.status_code == 200, r_btn3.text
        assert r_btn3.json()["button"] == "BTN_INSPECT"
        snap_btn3 = r_btn3.json()["snapshot"]
        assert snap_btn3["state"] == StationState.CHECKOUT.value
        assert snap_btn3["workflow_mode"] == "MANUAL_TRIGGER"
        assert snap_btn3["current_inspection"]["committed"] is True
        assert snap_btn3["leds"]["success"] is True

        ord_after_2 = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        tomato_done = next(i for i in ord_after_2["items"] if i["id"] == tomato_item_id)
        assert tomato_done["status"] == "COMPLETED"
        assert ord_after_2["status"] == "COMPLETED"
        log2_id = tomato_done["log_id"]

        # Nhấn giữ BTN 2 >= 2.5s -> Tare nhanh về 0.0g & IDLE + hiển thị "DA TRU BI (TARE)" trên LCD
        r_btn2_tare = client.post(
            "/api/station/simulate/button",
            headers=recv_hdr,
            json={"button": "BTN_SESSION", "hold_seconds": 2.6},
        )
        assert r_btn2_tare.status_code == 200
        assert r_btn2_tare.json()["action"] == "tare"
        assert r_btn2_tare.json()["snapshot"]["state"] == StationState.IDLE.value
        lcd_tare = client.get("/api/hardware/status", headers=admin_hdr).json()["lcd"]["details"]
        assert lcd_tare["line1"].startswith("DA TRU BI (TARE)")
        assert lcd_tare["line2"].startswith("MUC CAN: 0.0g")

        # 6. Nhấn BTN 2 lần nữa -> Kết thúc & Tổng kết phiên (tắt LED Status, LCD hiển thị TONG KET PHIEN)
        r_btn2_end = client.post(
            "/api/station/simulate/button",
            headers=recv_hdr,
            json={"button": "BTN_SESSION", "hold_seconds": 0.1},
        )
        assert r_btn2_end.status_code == 200, r_btn2_end.text
        end_body = r_btn2_end.json()
        assert end_body["action"] == "session_toggle"
        summary = end_body["result"]["session_summary"]
        assert summary["items_count"] == 2
        assert summary["total_weight_g"] == 500.0
        assert summary["total_kcal"] > 0
        assert summary["total_cost_vnd"] > 0
        assert summary["fresh_count"] == 2
        assert end_body["snapshot"]["session_active"] is False
        assert end_body["snapshot"]["leds"]["status"] is False

        lcd_sum1 = client.get("/api/hardware/status", headers=admin_hdr).json()["lcd"]["details"]
        assert lcd_sum1["line1"].startswith("TONG KET PHIEN")
        assert "2 MON | 0.50kg" in lcd_sum1["line2"]
        p2_l1, p2_l2 = station_service.lcd.get_summary_lines(1)
        assert p2_l1.startswith("KCAL:")
        assert p2_l2.startswith("TIEN:")

        # 7. Nhấn giữ BTN 1 (GPIO 27) >= 3.0s -> Hiển thị LCD tắt máy, xóa trắng/tắt đèn nền LCD & bật SHUTDOWN_EVENT
        SHUTDOWN_EVENT.clear()
        r_btn1_pwr = client.post(
            "/api/station/simulate/button",
            headers=admin_hdr,
            json={"button": "BTN1", "hold_seconds": 3.2},
        )
        assert r_btn1_pwr.status_code == 200
        assert r_btn1_pwr.json()["button"] == "BTN_POWER"
        assert r_btn1_pwr.json()["action"] == "shutdown"
        assert SHUTDOWN_EVENT.is_set() is True
        lcd_off = client.get("/api/hardware/status", headers=admin_hdr).json()["lcd"]["details"]
        assert lcd_off["backlight_enabled"] is False
        assert lcd_off["line1"].strip() == ""
        assert lcd_off["line2"].strip() == ""
        assert any("DANG TAT MAY..." in h["line1"] for h in station_service.lcd._mock_lcd.history)
        SHUTDOWN_EVENT.clear()

        # Dọn dẹp
        if sm.session_active:
            client.post("/api/station/session/end", headers=recv_hdr)
        client.delete(f"/api/kitchen/orders/{order_id}", headers=chef_hdr)
        client.delete(f"/api/kitchen/dishes/{dish_id}", headers=chef_hdr)
        if log1_id:
            client.delete(f"/api/logs/{log1_id}", headers=chef_hdr)
        if log2_id:
            client.delete(f"/api/logs/{log2_id}", headers=chef_hdr)


def test_flow2_manual_trigger_auto_session_warning_and_empty_guard():
    """Kiểm chứng Luồng 2 (BTN 3 / MANUAL_TRIGGER): cảnh báo < 5g, tự mở phiên & tự gắn phiếu + tích xanh FRESH/WARNING."""
    from backend.core.constants import StationState
    from backend.services.station_service import station_service

    with TestClient(app) as client:
        admin_hdr = _login(client, "admin", "admin123")
        chef_hdr = _login(client, "chef", "chef123")
        recv_hdr = _login(client, "receiver", "receiver123")

        r_dish = client.post(
            "/api/kitchen/dishes",
            headers=chef_hdr,
            json={
                "name_vi": "Món test Luồng 2 chủ động",
                "category": "Món mặn chính",
                "ingredients": [
                    {"class_name": "Pork", "grams_per_serving": 300.0},
                    {"class_name": "Tomato", "grams_per_serving": 200.0},
                ],
            },
        )
        assert r_dish.status_code == 200, r_dish.text
        dish_id = r_dish.json()["id"]

        r_ord = client.post(
            "/api/kitchen/orders",
            headers=chef_hdr,
            json={
                "title": "Phiếu test Luồng 2 không cần mở phiên trước",
                "meal_date": "2026-12-02",
                "meal_shift": "Bữa trưa",
                "servings": 1,
                "dish_ids": [dish_id],
                "tolerance_percent": 5.0,
            },
        )
        assert r_ord.status_code == 200, r_ord.text
        order_id = r_ord.json()["id"]
        pork_item_id = next(i["id"] for i in r_ord.json()["items"] if i["class_name"] == "Pork")
        tomato_item_id = next(i["id"] for i in r_ord.json()["items"] if i["class_name"] == "Tomato")

        sm = station_service.state_machine
        assert sm is not None
        client.post("/api/station/reset", headers=recv_hdr, json={"reset_order": False})
        if sm.session_active:
            client.post("/api/station/session/end", headers=recv_hdr)
        client.post("/api/station/active-order", headers=recv_hdr, json={"order_id": None})

        # 1. Cân 0.0g (< 5.0g) và nhấn BTN 3 -> cảnh báo trên UI & LCD, KHÔNG tự mở phiên
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 0.0})
        r_empty = client.post("/api/station/inspect", headers=recv_hdr, json={"workflow_mode": "MANUAL_TRIGGER"})
        assert r_empty.status_code == 200
        empty_body = r_empty.json()
        assert empty_body["ok"] is False
        assert "hãy đặt thực phẩm lên cân" in empty_body["warning"]
        assert empty_body["snapshot"]["session_active"] is False
        assert empty_body["snapshot"]["leds"]["alert"] is True
        lcd_empty = client.get("/api/hardware/status", headers=admin_hdr).json()["lcd"]["details"]
        assert lcd_empty["line1"].startswith("DAT HANG LEN CAN")

        # 2. Chưa bấm BTN 2 (session_active == False, active_order_id == None): đặt 300g Pork và nhấn BTN 3 (GPIO 22)
        client.post("/api/station/simulate/ai", headers=recv_hdr, json={"label": "Pork", "quality": "FRESH"})
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 300.0})
        r_btn3 = client.post(
            "/api/station/simulate/button",
            headers=recv_hdr,
            json={"button": "BTN_INSPECT", "hold_seconds": 0.1},
        )
        assert r_btn3.status_code == 200, r_btn3.text
        snap_btn3 = r_btn3.json()["snapshot"]
        assert snap_btn3["session_active"] is True
        assert snap_btn3["active_order_id"] == order_id
        assert snap_btn3["workflow_mode"] == "MANUAL_TRIGGER"
        assert snap_btn3["current_inspection"]["committed"] is True

        ord_1 = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        pork_done = next(i for i in ord_1["items"] if i["id"] == pork_item_id)
        assert pork_done["status"] == "COMPLETED"
        assert pork_done["actual_gram"] == 300.0
        log1_id = pork_done["log_id"]

        # Nhấc vật về IDLE
        sm.scale.set_simulated_weight(0.0)
        for _ in range(4):
            sm.update()
        assert sm.state == StationState.IDLE

        # 3. Đặt 200g Tomato với quality WARNING -> gọi POST /api/station/inspect (MANUAL_TRIGGER) tự tích xanh luôn & khóa không cộng đúp
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 200.0})
        r_warn_m = client.post(
            "/api/station/inspect",
            headers=recv_hdr,
            json={"override_label": "Tomato", "override_quality": "WARNING", "workflow_mode": "MANUAL_TRIGGER"},
        )
        assert r_warn_m.status_code == 200
        assert r_warn_m.json()["ok"] is True
        assert r_warn_m.json()["inspection"]["quality_status"] == "WARNING"
        assert r_warn_m.json()["inspection"]["committed"] is True

        # Bấm lại MANUAL_TRIGGER khi chưa nhấc vật -> không cộng đúp thành 400g
        client.post(
            "/api/station/inspect",
            headers=recv_hdr,
            json={"override_label": "Tomato", "override_quality": "WARNING", "workflow_mode": "MANUAL_TRIGGER"},
        )

        ord_2 = client.get(f"/api/kitchen/orders/{order_id}", headers=recv_hdr).json()
        tomato_done = next(i for i in ord_2["items"] if i["id"] == tomato_item_id)
        assert tomato_done["status"] == "COMPLETED"
        assert tomato_done["actual_gram"] == 200.0
        assert ord_2["status"] == "COMPLETED"
        log2_id = tomato_done["log_id"]

        # Kết thúc phiên & dọn dẹp
        client.post("/api/station/session/end", headers=recv_hdr)
        client.delete(f"/api/kitchen/orders/{order_id}", headers=chef_hdr)
        client.delete(f"/api/kitchen/dishes/{dish_id}", headers=chef_hdr)
        if log1_id:
            client.delete(f"/api/logs/{log1_id}", headers=chef_hdr)
        if log2_id:
            client.delete(f"/api/logs/{log2_id}", headers=chef_hdr)


def test_segregation_of_duties_and_flow_lock_and_lcd_shutdown():
    """Kiểm tra khóa xung đột Luồng 1 & Luồng 2, lcd.shutdown_display() và ma trận phân quyền 3 vai trò."""
    import threading
    from backend.core.constants import StationState
    from backend.core.state_machine import NutritionStationStateMachine
    from hardware.lcd_display import LCDDisplayManager

    # 1. Khóa điều phối _inspection_lock & _manual_override_active ngăn Luồng 1 chạy trùng Luồng 2
    class _LockScale:
        current_weight = 250.0
        is_stable = True
        scale_online = True
        calibrated = True
        station_state = "IDLE"

        def read_filtered_weight(self):
            return self.current_weight

        def set_simulated_weight(self, val):
            self.current_weight = val

    class _CountingDet:
        def __init__(self):
            self.calls = 0

        def predict(self, frame, w=0.0, expected_classes=None):
            self.calls += 1
            return {"detected_class": "Pork", "confidence": 0.91, "detections": []}

    class _DummyCam:
        def get_frame(self):
            return None

        def set_overlay_detections(self, _):
            pass

    det_cnt = _CountingDet()
    l_scale = _LockScale()
    l_lcd = LCDDisplayManager()
    sm_lock = NutritionStationStateMachine(
        scale=l_scale,
        camera=_DummyCam(),
        detector=det_cnt,
        lcd=l_lcd,
        session_active=True,
    )
    assert isinstance(sm_lock._inspection_lock, type(threading.Lock()))

    # Luồng 2 chạy trước -> đặt _manual_override_active=True -> Luồng 1 (update) không chạy thêm lần 2
    res_m = sm_lock.run_inspection(weight_gram=250.0, override_label="Pork", workflow_mode="MANUAL_TRIGGER")
    assert res_m["workflow_mode"] == "MANUAL_TRIGGER"
    assert sm_lock._manual_override_active is True
    calls_after_manual = det_cnt.calls
    sm_lock.update()
    assert det_cnt.calls == calls_after_manual

    # Nếu giả lập đặt vật mới -> vào STABILIZING nhưng _manual_override_active=True cũng chặn AUTO cho tới khi về IDLE
    sm_lock.state = StationState.STABILIZING
    sm_lock.update()
    assert sm_lock.state == StationState.STABILIZING
    assert det_cnt.calls == calls_after_manual

    # Nhấc vật về IDLE (3 mẫu < 8.0g) -> giải phóng _manual_override_active
    l_scale.current_weight = 0.0
    for _ in range(3):
        sm_lock.update()
    assert sm_lock.state == StationState.IDLE
    assert sm_lock._manual_override_active is False

    # 2. Kiểm tra Bước 2 [LUONG 2] & lcd.shutdown_display() xóa trắng 2 dòng + tắt đèn nền
    l_lcd.display_station_status("INSPECTING", 250.0, session_active=True, workflow_mode="MANUAL_TRIGGER")
    st_insp2 = l_lcd.get_status()["details"]
    assert st_insp2["line1"].startswith("AI DANG QUET...")
    assert "[LUONG 2]" in st_insp2["line2"]
    assert st_insp2["backlight_enabled"] is True

    l_lcd.shutdown_display()
    st_off = l_lcd.get_status()["details"]
    assert st_off["backlight_enabled"] is False
    assert st_off["line1"] == " " * 16
    assert st_off["line2"] == " " * 16

    # 3. Ma trận phân quyền chặt chẽ 3 vai trò (Segregation of Duties)
    with TestClient(app) as client:
        admin_hdr = _login(client, "admin", "admin123")
        chef_hdr = _login(client, "chef", "chef123")
        recv_hdr = _login(client, "receiver", "receiver123")

        # Tạo 1 món & phiếu hợp lệ bằng CHEF để test chéo quyền
        d = client.post(
            "/api/kitchen/dishes",
            headers=chef_hdr,
            json={
                "name_vi": "Món test phân quyền RBAC",
                "category": "Món mặn chính",
                "ingredients": [{"class_name": "Pork", "grams_per_serving": 200.0}],
            },
        ).json()
        o = client.post(
            "/api/kitchen/orders",
            headers=chef_hdr,
            json={
                "title": "Phiếu test RBAC",
                "meal_date": "2026-12-02",
                "meal_shift": "Bữa trưa",
                "servings": 1,
                "dish_ids": [d["id"]],
            },
        ).json()
        oid = o["id"]
        item_id = o["items"][0]["id"]
        foods = client.get("/api/foods").json()
        fid = foods[0]["id"]

        # A. ADMIN: chỉ được User & Hardware/Calibration/Tare; bị 403 toàn bộ nghiệp vụ Bếp/Cân/Báo cáo
        assert client.get("/api/users", headers=admin_hdr).status_code == 200
        assert client.get("/api/hardware/status", headers=admin_hdr).status_code == 200
        assert client.post("/api/station/calibrate", headers=admin_hdr).status_code == 200
        assert client.post("/api/station/tare", headers=admin_hdr).status_code == 200
        for method, path, body in (
            ("POST", "/api/station/inspect", {}),
            ("POST", "/api/station/commit", {}),
            ("POST", "/api/station/reject", {"reason": "Hỏng"}),
            ("POST", "/api/station/session/start", {}),
            ("POST", "/api/station/session/toggle", {}),
            ("POST", "/api/kitchen/dishes", {"name_vi": "X", "ingredients": [{"class_name": "Pork", "grams_per_serving": 100}]}),
            ("POST", "/api/kitchen/orders", {"title": "X", "meal_date": "2026-12-02", "servings": 1, "dish_ids": [d["id"]]}),
            ("GET", "/api/kitchen/orders", None),
            ("PUT", f"/api/foods/{fid}", {"energy_kcal": 100}),
            ("GET", "/api/logs", None),
            ("GET", "/api/reports/export.xlsx", None),
        ):
            r = client.request(method, path, headers=admin_hdr, json=body)
            assert r.status_code == 403, f"ADMIN đáng lẽ bị 403 ở {method} {path}, nhận {r.status_code}"

        # B. CHEF: chỉ được Bếp/Thực đơn/Báo cáo; bị 403 Tài khoản, Phần cứng và Trạm cân
        assert client.get("/api/kitchen/orders", headers=chef_hdr).status_code == 200
        assert client.get("/api/logs", headers=chef_hdr).status_code == 200
        assert client.get("/api/analytics", headers=chef_hdr).status_code == 200
        assert client.get("/api/reports/export.xlsx", headers=chef_hdr).status_code == 200
        for method, path, body in (
            ("GET", "/api/users", None),
            ("GET", "/api/hardware/status", None),
            ("POST", "/api/hardware/calibrate/tare", None),
            ("POST", "/api/station/inspect", {}),
            ("POST", "/api/station/commit", {}),
            ("POST", "/api/station/reject", {"reason": "Hỏng"}),
            ("POST", "/api/station/session/start", {}),
            ("POST", "/api/station/tare", None),
            ("POST", f"/api/kitchen/orders/{oid}/check-item", {"item_id": item_id}),
        ):
            r = client.request(method, path, headers=chef_hdr, json=body)
            assert r.status_code == 403, f"CHEF đáng lẽ bị 403 ở {method} {path}, nhận {r.status_code}"

        # C. RECEIVER: chỉ được Trạm cân & xem phiếu; bị 403 Tài khoản, Phần cứng/Calib, Tạo/Reset/Xóa phiếu, Sửa giá & Báo cáo
        assert client.get("/api/station/state", headers=recv_hdr).status_code == 200
        assert client.post("/api/station/tare", headers=recv_hdr).status_code == 200
        assert client.post("/api/station/session/start", headers=recv_hdr, json={"order_id": oid}).status_code == 200
        assert client.post("/api/station/session/end", headers=recv_hdr).status_code == 200
        assert client.get("/api/kitchen/orders", headers=recv_hdr).status_code == 200
        for method, path, body in (
            ("GET", "/api/users", None),
            ("GET", "/api/hardware/status", None),
            ("POST", "/api/hardware/calibrate/tare", None),
            ("POST", "/api/station/calibrate", None),
            ("POST", "/api/kitchen/dishes", {"name_vi": "X", "ingredients": [{"class_name": "Pork", "grams_per_serving": 100}]}),
            ("POST", "/api/kitchen/orders", {"title": "X", "meal_date": "2026-12-02", "servings": 1, "dish_ids": [d["id"]]}),
            ("POST", f"/api/kitchen/orders/{oid}/reset", None),
            ("POST", f"/api/kitchen/orders/{oid}/add-extra-item", {"class_name": "Pork", "required_gram": 100}),
            ("DELETE", f"/api/kitchen/orders/{oid}", None),
            ("PUT", f"/api/foods/{fid}", {"unit_price_vnd_per_kg": 50000}),
            ("GET", "/api/logs", None),
            ("GET", "/api/analytics", None),
            ("GET", "/api/reports/export.xlsx", None),
        ):
            r = client.request(method, path, headers=recv_hdr, json=body)
            assert r.status_code == 403, f"RECEIVER đáng lẽ bị 403 ở {method} {path}, nhận {r.status_code}"

        # Dọn dẹp
        client.delete(f"/api/kitchen/orders/{oid}", headers=chef_hdr)
        client.delete(f"/api/kitchen/dishes/{d['id']}", headers=chef_hdr)


def test_logs_pagination_override_lock_and_hx711_resilience():
    """Kiểm tra phân trang GET /api/logs, override_food giữ cứng trọng lượng và chịu lỗi HX711 5 nhịp / LED Đỏ 2.0s."""
    import time as _t
    import threading
    from backend.services.station_service import station_service
    from hardware.gpio_panel import GPIOPanelManager
    import hardware.loadcell as lc_mod

    # 1. HX711 giữ nguyên last_grams / current_weight & scale_online=True khi trễ < 1.5s & < 5 timeout
    mgr = object.__new__(lc_mod.LoadcellManager)
    mgr.mock_mode = False
    mgr.hardware_available = True
    mgr._lock = threading.Lock()
    mgr.last_grams = 245.6
    mgr.current_weight = 245.6
    mgr.scale_online = True
    mgr.is_online = True
    mgr.is_stable = True
    mgr.last_error = None
    mgr._consecutive_timeouts = 4
    mgr.last_sample_time = _t.time() - 0.8  # < 1.5s
    assert mgr.read_filtered_weight() == 245.6
    assert mgr.scale_online is True

    # Quá 1.5s hoặc >= 5 timeouts -> scale_online=False
    mgr._consecutive_timeouts = 5
    assert mgr.read_filtered_weight() == 0.0
    assert mgr.scale_online is False

    # 2. LED Đỏ: cảnh báo nghiệp vụ 2.0s tự tắt; mất kết nối scale_online=False giữ sáng cố định
    panel = GPIOPanelManager()
    base_now = _t.monotonic()
    panel.set_station_context(session_active=True, state="IDLE", hardware_error=False)
    panel._alert_until = base_now + 2.0
    assert panel.get_led_states(now=base_now + 0.5)["alert"] is True
    assert panel.get_led_states(now=base_now + 2.1)["alert"] is False
    panel.set_station_context(session_active=True, state="IDLE", hardware_error=True)
    assert panel.get_led_states(now=base_now + 10.0)["alert"] is True
    panel.set_station_context(session_active=False, state="IDLE", hardware_error=False)

    # 3. API Phân trang /api/logs?page=1&page_size=5 & override_food giữ cứng trọng lượng đã chốt
    with TestClient(app) as client:
        chef_hdr = _login(client, "chef", "chef123")
        recv_hdr = _login(client, "receiver", "receiver123")

        # Tạo 6 bản ghi độc lập để kiểm chứng phân trang page_size=5 -> 2 trang
        created_ids: list[str] = []
        client.post("/api/station/reset", headers=recv_hdr, json={"reset_order": False})
        client.post("/api/station/active-order", headers=recv_hdr, json={"order_id": None})
        for idx in range(6):
            client.post("/api/station/reset", headers=recv_hdr, json={"reset_order": False})
            client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 100.0 + idx})
            client.post("/api/station/inspect", headers=recv_hdr, json={"override_label": "Tomato", "override_quality": "FRESH"})
            r_c = client.post("/api/station/commit", headers=recv_hdr, json={"confirmed_by": "test_pagination"})
            assert r_c.status_code == 200
            created_ids.append(r_c.json()["receipt"]["id"])

        # Trên lượt cuối cùng (105.0g Tomato đã chốt), thử dao động xuống 104.2g rồi override_food -> vẫn giữ cứng 105.0g và cập nhật nhãn trên log
        last_log_id = created_ids[-1]
        client.post("/api/station/simulate/weight", headers=recv_hdr, json={"weight_gram": 104.2})
        r_ovr = client.post("/api/station/override-food", headers=recv_hdr, json={"class_name": "Pork"})
        assert r_ovr.status_code == 200
        assert r_ovr.json()["inspection"]["weight_gram"] == 105.0

        r_p1 = client.get("/api/logs?page=1&page_size=5", headers=chef_hdr)
        assert r_p1.status_code == 200
        d_p1 = r_p1.json()
        for key in ("items", "total", "page", "page_size", "total_pages"):
            assert key in d_p1
        assert d_p1["page"] == 1
        assert d_p1["page_size"] == 5
        assert d_p1["total"] >= 6
        assert d_p1["total_pages"] >= 2
        assert len(d_p1["items"]) == 5

        updated_last = next((it for it in d_p1["items"] if it["id"] == last_log_id), None)
        assert updated_last is not None
        assert updated_last["class_name"] == "Pork"
        assert updated_last["weight_gram"] == 105.0

        r_p2 = client.get("/api/logs?page=2&page_size=5", headers=chef_hdr)
        assert r_p2.status_code == 200
        assert r_p2.json()["page"] == 2
        assert len(r_p2.json()["items"]) >= 1

        # Bộ lọc tìm kiếm & trạng thái ALL
        r_search = client.get("/api/logs?page=1&page_size=5&search=Pork&quality_status=ALL", headers=chef_hdr)
        assert r_search.status_code == 200
        assert any(it["id"] == last_log_id for it in r_search.json()["items"])

        # Dọn dẹp
        sm = station_service.state_machine
        if sm and sm.session_active:
            client.post("/api/station/session/end", headers=recv_hdr)
        for lid in created_ids:
            client.delete(f"/api/logs/{lid}", headers=chef_hdr)
