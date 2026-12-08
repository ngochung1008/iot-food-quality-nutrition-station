"""Driver điều khiển màn hình LCD 16x2 giao tiếp I2C (chip PCF8574) trên Raspberry Pi 4.

- Tự động bỏ dấu tiếng Việt (ASCII-safe) và căn vừa đúng 16 ký tự mỗi dòng.
- Cơ chế dirty-check: chỉ ghi I2C khi nội dung thay đổi để giảm tải bus và tránh nhấp nháy.
- Xử lý try-except chặt chẽ khi mất kết nối LCD để không làm sập server.
- Khi MOCK_HARDWARE=True: lưu nội dung vào MockLCDDriver để xem trực tiếp trên Web Diagnostics.
"""

from __future__ import annotations

import logging
import threading
import time
import unicodedata
from typing import Any

from backend.core.config import settings
from tests.mock_hardware import MockLCDDriver

logger = logging.getLogger("nutrition_station.hardware.lcd")

try:
    from RPLCD.i2c import CharLCD  # type: ignore

    HAS_RPLCD = True
except ImportError:
    CharLCD = None  # type: ignore
    HAS_RPLCD = False


def strip_vietnamese_diacritics(text: str) -> str:
    """Chuyển tiếng Việt có dấu sang chuỗi ASCII sạch cho LCD 16x2."""
    replacements = str.maketrans(
        "àáảãạăằắẳẵặâầấẩẫậÀÁẢÃẠĂẰẮẲẴẶÂẦẤẨẪẬ"
        "èéẻẽẹêềếểễệÈÉẺẼẸÊỀẾỂỄỆ"
        "ìíỉĩịÌÍỈĨỊ"
        "òóỏõọôồốổỗộơờớởỡợÒÓỎÕỌÔỒỐỔỖỘƠỜỚỞỠỢ"
        "ùúủũụưừứửữựÙÚỦŨỤƯỪỨỬỮỰ"
        "ỳýỷỹỵỲÝỶỸỴđĐ",
        "aaaaaaaaaaaaaaaaaAAAAAAAAAAAAAAAAA"
        "eeeeeeeeeeeEEEEEEEEEEE"
        "iiiiiIIIII"
        "oooooooooooooooooOOOOOOOOOOOOOOOOO"
        "uuuuuuuuuuuUUUUUUUUUUU"
        "yyyyyYYYYYdD",
    )
    normalized = unicodedata.normalize("NFKD", text.translate(replacements))
    ascii_only = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    return "".join(ch if (32 <= ord(ch) <= 126 and ch not in ("\\", "~")) else " " for ch in ascii_only)


def format_lcd_line(text: str, cols: int = 16) -> str:
    """Cắt hoặc đệm khoảng trắng đúng độ rộng LCD."""
    clean = strip_vietnamese_diacritics(str(text))
    return clean[:cols].ljust(cols)


class LCDDisplayManager:
    """Singleton điều khiển LCD 16x2 I2C với tự phục hồi và giả lập Mock."""

    _instance: LCDDisplayManager | None = None
    _init_lock = threading.Lock()

    def __new__(cls) -> LCDDisplayManager:
        with cls._init_lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self) -> None:
        if self._initialized:
            return

        self.mock_mode: bool = settings.mock_hardware
        self.address: int = settings.lcd_i2c_address
        self.port: int = settings.lcd_i2c_port
        self.cols: int = settings.lcd_cols
        self.rows: int = settings.lcd_rows

        self._lock = threading.Lock()
        self._io_lock = threading.RLock()
        self._lcd = None
        self.hardware_available: bool = False
        self.last_error: str | None = None
        self._last_line1: str = ""
        self._last_line2: str = ""
        self._hw_l1: str = ""
        self._hw_l2: str = ""
        self._wr_cnt: int = 0
        self._last_reconn: float = 0.0
        self._backlight_enabled: bool = True
        self._mock_lcd = MockLCDDriver(cols=self.cols, rows=self.rows)
        self._summary_payload: dict[str, Any] | None = None
        self._summary_start: float = 0.0
        self._summary_until: float = 0.0
        self._summary_interval: float = 2.5
        self._checked_flash_start: float = 0.0
        self._checked_flash_delay: float = 0.6
        self._checked_flash_until: float = 0.0

        if self.mock_mode:
            logger.info("[LCD] Khởi động ở chế độ MOCK_HARDWARE=True.")
            self.write_lines("TRAM DINH DUONG", "SAN SANG CAN...")
        else:
            self._connect_hardware()

        self._initialized = True

    def _get_io_lock(self) -> threading.RLock:
        io_lk = getattr(self, "_io_lock", None)
        if io_lk is None:
            io_lk = threading.RLock()
            self._io_lock = io_lk
        return io_lk

    def _resync_4bit(self, lcd: Any) -> None:
        cmd_fn = getattr(lcd, "command", None)
        if not callable(cmd_fn):
            return
        try:
            cmd_fn(0x33)
            time.sleep(0.004)
            cmd_fn(0x33)
            time.sleep(0.001)
            cmd_fn(0x32)
            time.sleep(0.001)
            cmd_fn(0x28)
            cmd_fn(0x0C)
        except Exception:
            pass

    def _connect_hardware(self) -> bool:
        """Kết nối I2C tới PCF8574 trên Raspberry Pi 4."""
        if not HAS_RPLCD:
            self.last_error = "Thiếu thư viện RPLCD / smbus2."
            self.hardware_available = False
            logger.warning(f"[LCD] {self.last_error}")
            return False

        try:
            with self._get_io_lock():
                lcd = CharLCD(
                    i2c_expander="PCF8574",
                    address=self.address,
                    port=self.port,
                    cols=self.cols,
                    rows=self.rows,
                    dotsize=8,
                    charmap="A00",
                    auto_linebreaks=False,
                )
                self._resync_4bit(lcd)
                lcd.clear()
                self._lcd = lcd
                self._hw_l1 = ""
                self._hw_l2 = ""
                self._wr_cnt = 0
                self.hardware_available = True
                self.last_error = None
            logger.info(f"[LCD] Kết nối thành công LCD I2C 0x{self.address:02X}")
            self.write_lines("TRAM DINH DUONG", "KHOI DONG OK", force=True)
            return True
        except Exception as exc:
            self.last_error = f"Không tìm thấy LCD I2C 0x{self.address:02X}: {exc}"
            self.hardware_available = False
            self._lcd = None
            logger.warning(f"[LCD] {self.last_error} (Hệ thống vẫn tiếp tục chạy)")
            return False

    def write_lines(self, line1: str, line2: str, force: bool = False) -> None:
        """Ghi 2 dòng nội dung lên LCD (độc quyền I2C lock + tự phục hồi 4-bit chống lỗi ký tự)."""
        l1 = format_lcd_line(line1, self.cols)
        l2 = format_lcd_line(line2, self.cols)

        with self._get_io_lock():
            with self._lock:
                self._backlight_enabled = True
                if not force and l1 == self._last_line1 and l2 == self._last_line2:
                    return

            if self.mock_mode:
                with self._lock:
                    self._last_line1 = l1
                    self._last_line2 = l2
                self._mock_lcd.write(l1, l2)
                return

            lcd = self._lcd
            if (lcd is None or not self.hardware_available) and (time.monotonic() - getattr(self, "_last_reconn", 0.0)) > 2.0:
                self._last_reconn = time.monotonic()
                self._connect_hardware()
                lcd = self._lcd

            if lcd is not None and self.hardware_available:
                try:
                    wr_cnt = getattr(self, "_wr_cnt", 0)
                    need_sync = force or (wr_cnt > 0 and wr_cnt % 25 == 0)
                    if need_sync:
                        self._resync_4bit(lcd)
                    chg1 = need_sync or (l1 != getattr(self, "_hw_l1", ""))
                    chg2 = need_sync or (l2 != getattr(self, "_hw_l2", ""))
                    if chg1:
                        lcd.cursor_pos = (0, 0)
                        lcd.write_string(l1)
                        self._hw_l1 = l1
                    if chg2:
                        lcd.cursor_pos = (1, 0)
                        lcd.write_string(l2)
                        self._hw_l2 = l2
                    self._wr_cnt = wr_cnt + 1
                    with self._lock:
                        self._last_line1 = l1
                        self._last_line2 = l2
                except Exception as exc:
                    self.last_error = f"Lỗi ghi I2C LCD: {exc}"
                    logger.warning(f"[LCD] {self.last_error}")
                    self.hardware_available = False
                    self._lcd = None
                    self._hw_l1 = ""
                    self._hw_l2 = ""
            else:
                with self._lock:
                    self._last_line1 = l1
                    self._last_line2 = l2

    def trigger_checked_flash(self, duration_s: float = 1.5, delay_s: float = 0.6) -> None:
        """Kích hoạt hiển thị Bước 4 'DA TICH XANH! / NHAC HANG RA: 0g' trong 1.5s ngay sau Bước 3."""
        now = time.monotonic()
        with self._lock:
            self._checked_flash_start = now
            self._checked_flash_delay = max(0.0, float(delay_s))
            self._checked_flash_until = now + self._checked_flash_delay + max(0.5, float(duration_s))

    def is_flash_active(self) -> bool:
        """Kiểm tra chu kỳ chuyển Bước 3 -> Bước 4 'DA TICH XANH!' có đang hoạt động hay không."""
        with self._lock:
            return time.monotonic() < self._checked_flash_until

    def shutdown_display(self) -> None:
        """Xóa trắng 2 dòng, ẩn con trỏ và tắt đèn nền LCD 16x2 khi tắt máy / dừng server."""
        self.clear_summary()
        with self._lock:
            self._last_line1 = " " * self.cols
            self._last_line2 = " " * self.cols
            self._backlight_enabled = False
            lcd_dev = self._lcd
            self._lcd = None
            self.hardware_available = False

        if self.mock_mode:
            self._mock_lcd.write("", "")
            logger.info("[LCD MOCK] Đã xóa trắng màn hình và tắt đèn nền LCD 16x2.")
            return

        if lcd_dev is not None:
            try:
                with self._get_io_lock():
                    lcd_dev.clear()
                    try:
                        lcd_dev.cursor_mode = "hide"
                    except Exception:
                        pass
                    lcd_dev.backlight_enabled = False
                    try:
                        lcd_dev.close(clear=True)
                    except Exception:
                        pass
                logger.info("[LCD] Đã xóa trắng và tắt đèn nền LCD 16x2 I2C.")
            except Exception as exc:
                logger.debug(f"[LCD] Lỗi khi tắt màn hình LCD: {exc}")

    def start_session_summary(
        self,
        summary: dict[str, Any],
        duration_s: float = 10.0,
        page_interval_s: float = 2.5,
    ) -> None:
        """Hiển thị luân phiên Trang 1 & Trang 2 tổng kết phiên trên LCD 16x2 trong 10 giây."""
        now = time.monotonic()
        with self._lock:
            self._summary_payload = dict(summary)
            self._summary_start = now
            self._summary_until = now + max(1.0, float(duration_s))
            self._summary_interval = max(0.5, float(page_interval_s))
        l1, l2 = self.get_summary_lines(0)
        self.write_lines(l1, l2)

    def clear_summary(self) -> None:
        """Hủy hiển thị tổng kết phiên (ví dụ khi mở phiên mới hoặc quét hàng mới)."""
        with self._lock:
            self._summary_payload = None
            self._summary_until = 0.0

    def is_summary_active(self) -> bool:
        """Kiểm tra LCD có đang chạy chu trình hiển thị tổng kết phiên hay không."""
        with self._lock:
            if self._summary_payload is None:
                return False
            if time.monotonic() < self._summary_until:
                return True
            self._summary_payload = None
            self._summary_until = 0.0
            return False

    def get_summary_lines(self, page: int = 0) -> tuple[str, str]:
        """Định dạng Trang 1 hoặc Trang 2 tổng kết phiên chuẩn ASCII 16 ký tự."""
        with self._lock:
            summary = dict(self._summary_payload or {})
        if (page % 2) == 0:
            items_cnt = int(summary.get("items_count", 0))
            total_kg = float(summary.get("total_weight_g", 0.0)) / 1000.0
            l1 = "TONG KET PHIEN"
            l2 = f"{items_cnt} MON | {total_kg:.2f}kg"
            if len(l2) > self.cols:
                l2 = f"{items_cnt} MON|{total_kg:.1f}kg"
            return l1, l2

        total_kcal = int(round(float(summary.get("total_kcal", 0.0))))
        total_cost = int(round(float(summary.get("total_cost_vnd", 0))))
        l1 = f"KCAL: {total_kcal}"
        l2 = f"TIEN: {total_cost}d"
        if len(l2) > self.cols:
            l2 = f"TIEN:{total_cost}d"
        return l1, l2

    def refresh_summary_if_active(self) -> bool:
        """Cập nhật luân phiên Trang 1 <-> Trang 2 mỗi 2.5s; trả về True nếu đang hiển thị tổng kết."""
        with self._lock:
            if self._summary_payload is None:
                return False
            now = time.monotonic()
            if now >= self._summary_until:
                self._summary_payload = None
                self._summary_until = 0.0
                return False
            page = int((now - self._summary_start) / self._summary_interval) % 2
        l1, l2 = self.get_summary_lines(page)
        self.write_lines(l1, l2)
        return True

    def _fit_weight_tag(self, grams: float, tag: str) -> str:
        """Định dạng `<weight>g <tag>` vừa khít 16 ký tự LCD."""
        candidate = f"{grams:.1f}g {tag}".strip()
        if len(candidate) <= self.cols:
            return candidate
        candidate_int = f"{grams:.0f}g {tag}".strip()
        if len(candidate_int) <= self.cols:
            return candidate_int
        return candidate_int[: self.cols]

    def display_station_status(
        self,
        state: str,
        weight_gram: float,
        food_name: str | None = None,
        kcal: float | None = None,
        quality_status: str | None = None,
        confidence: float | None = None,
        session_active: bool | None = None,
        order_progress: str | None = None,
        just_checked: bool = False,
        workflow_mode: str = "AUTO",
    ) -> None:
        """Hiển thị thông tin cân nặng, tên thực phẩm và trạng thái kiểm định lên LCD 16x2 (ASCII 16 ký tự)."""
        st = state.upper().strip()
        grams = max(0.0, float(weight_gram))

        # Chế độ tương thích cũ khi caller không truyền session_active
        if session_active is None:
            if st == "IDLE":
                l1 = "TRAM CAN SAN SANG"
                l2 = "0.0g | DAT VAT LEN"
            elif st == "STABILIZING":
                l1 = "DANG CAN ON DINH"
                l2 = f"{grams:.1f}g ..."
            elif st == "INSPECTING":
                l1 = "AI DANG KIEM DINH"
                l2 = f"KL: {grams:.1f}g"
            elif st == "CHECKOUT":
                name_clean = strip_vietnamese_diacritics(food_name or "THUC PHAM").upper().strip()
                if quality_status == "REJECTED":
                    l1 = f"{name_clean[:11]} LOI"
                elif confidence is not None and confidence > 0:
                    pct = int(round(confidence * 100.0 if confidence <= 1.0 else confidence))
                    suffix = f" ({pct}%)"
                    l1 = f"{name_clean[: max(1, 16 - len(suffix))]}{suffix}"
                else:
                    l1 = name_clean[:16]

                kcal_int = int(round(kcal or 0))
                line_detail = f"{grams:.1f}g | {kcal_int}kcal"
                if len(line_detail) > 16:
                    line_detail = f"{grams:.0f}g|{kcal_int}kcal"
                l2 = line_detail
            else:
                l1 = st
                l2 = f"{grams:.1f}g"

            self.write_lines(l1, l2)
            return

        if just_checked:
            self.trigger_checked_flash(duration_s=1.5, delay_s=0.6)

        if st == "CHECKOUT":
            now = time.monotonic()
            with self._lock:
                flash_start = self._checked_flash_start
                flash_delay = self._checked_flash_delay
                flash_until = self._checked_flash_until
            in_step4_checked = (flash_start + flash_delay) <= now < flash_until

            if in_step4_checked:
                l1 = "DA TICH XANH!"
                l2 = "NHAC HANG RA: 0g"
            else:
                name_clean = strip_vietnamese_diacritics(food_name or "THUC PHAM").upper().strip()
                if confidence is not None and confidence > 0:
                    pct = int(round(confidence * 100.0 if confidence <= 1.0 else confidence))
                    suffix = f" {pct}%"
                    l1 = f"{name_clean[: max(1, self.cols - len(suffix))]}{suffix}"
                else:
                    l1 = name_clean[: self.cols]

                if quality_status == "REJECTED":
                    l2 = self._fit_weight_tag(grams, "TU CHOI")
                elif quality_status == "WARNING":
                    l2 = self._fit_weight_tag(grams, "CANH BAO")
                else:
                    l2 = self._fit_weight_tag(grams, "OK")
        elif not session_active:
            l1 = "CHUA MO PHIEN"
            if grams >= 5.0:
                l2 = self._fit_weight_tag(grams, "| BAM BTN2")
            else:
                l2 = "BAM BTN2 BAT DAU"
        elif st == "IDLE":
            l1 = f"PHIEN: {order_progress}" if order_progress else "PHIEN: TU DO"
            if grams >= 1.0:
                l2 = self._fit_weight_tag(grams, "| DAT HANG")
            else:
                l2 = "0.0g | DAT HANG"
        elif st == "STABILIZING":
            l1 = "DANG CAN ON DINH"
            l2 = f"{grams:.1f}g ..."
        elif st == "INSPECTING":
            l1 = "AI DANG QUET..."
            flow_tag = "[LUONG 2]" if str(workflow_mode).upper() == "MANUAL_TRIGGER" else "[LUONG 1]"
            l2 = self._fit_weight_tag(grams, flow_tag)
        else:
            l1 = st
            l2 = f"{grams:.1f}g"

        self.write_lines(l1, l2)

    def get_status(self) -> dict[str, Any]:
        """Trả về trạng thái LCD và nội dung 2 dòng hiện tại cho Diagnostics."""
        with self._lock:
            l1 = self._last_line1
            l2 = self._last_line2
            err = self.last_error
            backlight_on = self._backlight_enabled

        if self.mock_mode:
            status = "PASS (MOCK)"
            msg = "LCD 16x2 đang chạy giả lập (MOCK_HARDWARE=True)"
        elif self.hardware_available:
            status = "PASS"
            msg = f"LCD 16x2 I2C (PCF8574 @ 0x{self.address:02X}) hoạt động bình thường"
        else:
            status = "FAIL"
            msg = err or f"Chưa kết nối được LCD I2C 0x{self.address:02X}"

        return {
            "status": status,
            "mode": "mock" if self.mock_mode else "real",
            "available": True if self.mock_mode else self.hardware_available,
            "message": msg,
            "details": {
                "address": f"0x{self.address:02X}",
                "port": self.port,
                "cols": self.cols,
                "rows": self.rows,
                "line1": l1,
                "line2": l2,
                "backlight_enabled": backlight_on,
                "last_error": err,
            },
        }
