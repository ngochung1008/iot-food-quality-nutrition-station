"""Driver điều khiển bảng 3 Nút bấm vật lý & 3 Đèn LED trạng thái (BCM GPIO) trên Raspberry Pi 4.

- Nút 1 (`BTN_POWER_PIN = 27`, Pin 13): Nhấn giữ >= 3.0s để hiển thị LCD, đặt `SHUTDOWN_EVENT` và tắt máy Pi an toàn.
- Nút 2 (`BTN_SESSION_PIN = 17`, Pin 11): Nhấn ngắn (< 2.5s) để Bắt đầu / Kết thúc phiên; giữ >= 2.5s để Tare nhanh.
- Nút 3 (`BTN_INSPECT_PIN = 22`, Pin 15): Nhấn để chụp ảnh & nhận diện AI ngay lập tức (Luồng 2 - Chủ động).
- 3 Đèn LED phi chặn (`LED_STATUS_PIN = 23`, `LED_SUCCESS_PIN = 24`, `LED_ALERT_PIN = 25`):
  - `LED_STATUS` (Xanh dương): Tắt khi chưa mở phiên; sáng liên tục khi đang mở phiên; nhấp nháy nhanh (0.15s) khi STABILIZING / INSPECTING.
  - `LED_SUCCESS` (Xanh lá): Sáng/chớp 2.0 giây khi nhận diện FRESH & tích xanh thành công.
  - `LED_ALERT` (Đỏ): Chỉ sáng cố định khi mất kết nối cảm biến liên tục (`scale_online == False` / lỗi Camera); cảnh báo nghiệp vụ (`WARNING` / `REJECTED` / cân trống `< 5g`) chớp sáng `2.0 giây` rồi tự tắt.
- Khi `MOCK_HARDWARE=True`: giả lập đầy đủ trạng thái 3 LED và mô phỏng nhấn 3 nút qua API/Mock Bar.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable

from backend.core.config import settings
from backend.core.events import SHUTDOWN_EVENT

logger = logging.getLogger("nutrition_station.hardware.gpio_panel")

try:
    import RPi.GPIO as GPIO  # type: ignore

    HAS_RPI_GPIO = True
except ImportError:
    GPIO = None  # type: ignore
    HAS_RPI_GPIO = False


class GPIOPanelManager:
    """Singleton quản lý 3 nút bấm vật lý (debounce 250ms, short/long press) và 3 đèn LED phi chặn."""

    DEBOUNCE_SEC = 0.25
    SESSION_TARE_HOLD_SEC = 2.5
    POWER_OFF_HOLD_SEC = 3.0
    STATUS_BLINK_SEC = 0.15

    _instance: GPIOPanelManager | None = None
    _init_lock = threading.Lock()

    def __new__(cls) -> GPIOPanelManager:
        with cls._init_lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self) -> None:
        if self._initialized:
            return

        self.mock_mode: bool = settings.mock_hardware
        self.btn_session_pin: int = settings.btn_session_pin
        self.btn_inspect_pin: int = settings.btn_inspect_pin
        self.btn_power_pin: int = settings.btn_power_pin
        self.led_status_pin: int = settings.led_status_pin
        self.led_success_pin: int = settings.led_success_pin
        self.led_alert_pin: int = settings.led_alert_pin

        self._lock = threading.RLock()
        self.hardware_available: bool = False
        self.last_error: str | None = None
        self.last_button_event: dict[str, Any] | None = None

        # Callbacks được StationService gắn vào khi start()
        self._on_session_toggle: Callable[[], Any] | None = None
        self._on_tare: Callable[[], Any] | None = None
        self._on_manual_inspect: Callable[[], Any] | None = None
        self._on_shutdown: Callable[[], Any] | None = None
        self._lcd = None

        # Trạng thái điều khiển 3 LED phi chặn
        self._session_active: bool = False
        self._station_state: str = "IDLE"
        self._hardware_error: bool = False
        self._success_until: float = 0.0
        self._alert_until: float = 0.0
        self._last_gpio_leds: dict[str, bool | None] = {
            "status": None,
            "success": None,
            "alert": None,
        }

        # Bộ theo dõi chống dội (250ms) và thời gian nhấn giữ cho 3 nút bấm
        self._btn_tracker: dict[str, dict[str, Any]] = {
            name: {
                "pressed": False,
                "press_start": 0.0,
                "last_event_ts": -10.0,
                "long_triggered": False,
            }
            for name in ("BTN_SESSION", "BTN_INSPECT", "BTN_POWER")
        }

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        if self.mock_mode:
            logger.info("[GPIO] Khởi động bảng 3 Nút + 3 LED ở chế độ MOCK_HARDWARE=True.")
        else:
            self._init_gpio()

        self._initialized = True

    def bind_handlers(
        self,
        *,
        on_session_toggle: Callable[[], Any] | None = None,
        on_tare: Callable[[], Any] | None = None,
        on_manual_inspect: Callable[[], Any] | None = None,
        on_shutdown: Callable[[], Any] | None = None,
        lcd: Any = None,
    ) -> None:
        """Gắn callbacks xử lý nghiệp vụ từ StationService."""
        with self._lock:
            self._on_session_toggle = on_session_toggle
            self._on_tare = on_tare
            self._on_manual_inspect = on_manual_inspect
            self._on_shutdown = on_shutdown
            self._lcd = lcd

    def _init_gpio(self) -> None:
        """Cấu hình 3 chân nút bấm PUD_UP (LOW khi nhấn) và 3 chân LED OUT trên Pi 4."""
        if not HAS_RPI_GPIO or GPIO is None:
            self.last_error = "MOCK_HARDWARE=False nhưng thiếu thư viện RPi.GPIO trên hệ thống."
            self.hardware_available = False
            logger.warning(f"[GPIO] {self.last_error}")
            return

        try:
            GPIO.setwarnings(False)
            GPIO.setmode(GPIO.BCM)
            for pin in (self.btn_session_pin, self.btn_inspect_pin, self.btn_power_pin):
                GPIO.setup(pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)
            for pin in (self.led_status_pin, self.led_success_pin, self.led_alert_pin):
                GPIO.setup(pin, GPIO.OUT, initial=GPIO.LOW)
            self.hardware_available = True
            self.last_error = None
            logger.info(
                "[GPIO] Khởi tạo 3 Nút (GPIO %s/%s/%s) & 3 LED (GPIO %s/%s/%s) thành công.",
                self.btn_session_pin,
                self.btn_inspect_pin,
                self.btn_power_pin,
                self.led_status_pin,
                self.led_success_pin,
                self.led_alert_pin,
            )
        except Exception as exc:
            self.hardware_available = False
            self.last_error = f"Lỗi khởi tạo GPIO Nút/LED: {exc}"
            logger.warning(f"[GPIO] {self.last_error}")

    def start(self) -> None:
        """Bắt đầu luồng nền điều khiển 3 LED phi chặn và đọc 3 nút bấm vật lý."""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._panel_loop, name="gpio-panel-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Dừng luồng nền bảng điều khiển và tắt an toàn các đèn LED."""
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._write_gpio_leds({"status": False, "success": False, "alert": False})

    def cleanup(self) -> None:
        """Dừng thread và giải phóng các chân GPIO của riêng bảng Nút/LED."""
        self.stop()
        if HAS_RPI_GPIO and GPIO is not None and not self.mock_mode and self.hardware_available:
            try:
                pins = [
                    self.btn_session_pin,
                    self.btn_inspect_pin,
                    self.btn_power_pin,
                    self.led_status_pin,
                    self.led_success_pin,
                    self.led_alert_pin,
                ]
                GPIO.cleanup(pins)
                logger.info("[GPIO] Đã giải phóng chân GPIO bảng 3 Nút & 3 LED.")
            except Exception as exc:
                logger.warning(f"[GPIO] Lỗi cleanup GPIO panel: {exc}")
            finally:
                self.hardware_available = False

    def set_station_context(
        self,
        *,
        session_active: bool,
        state: str,
        hardware_error: bool = False,
    ) -> None:
        """Cập nhật ngữ cảnh trạng thái phiên/cân để tính mẫu nháy 3 LED."""
        with self._lock:
            self._session_active = bool(session_active)
            self._station_state = str(state or "IDLE").upper()
            self._hardware_error = bool(hardware_error)
        self._sync_hardware_leds()

    def trigger_success_led(self, duration_sec: float = 2.0) -> None:
        """Bật LED Xanh lá trong `duration_sec` giây (mặc định 2.0s) khi FRESH & tích xanh."""
        with self._lock:
            self._success_until = max(self._success_until, time.monotonic() + max(0.2, float(duration_sec)))
        self._sync_hardware_leds()

    def trigger_alert_led(self, duration_sec: float = 2.0) -> None:
        """Bật LED Đỏ trong `duration_sec` giây (mặc định 2.0s) rồi tự tắt cho cảnh báo WARNING / REJECTED / cân trống."""
        with self._lock:
            self._alert_until = max(self._alert_until, time.monotonic() + max(0.2, float(duration_sec)))
        self._sync_hardware_leds()

    def get_led_states(self, now: float | None = None) -> dict[str, bool]:
        """Tính toán trạng thái Bật/Tắt hiện tại của 3 LED theo mẫu quy định."""
        cur = time.monotonic() if now is None else float(now)
        with self._lock:
            st = self._station_state
            session_on = self._session_active
            hw_err = self._hardware_error
            succ_until = self._success_until
            alert_until = self._alert_until

        if st in {"STABILIZING", "INSPECTING"}:
            status_led = (int(cur / self.STATUS_BLINK_SEC) % 2) == 0
        elif session_on:
            status_led = True
        else:
            status_led = False

        success_led = cur < succ_until
        alert_led = (cur < alert_until) or hw_err
        return {
            "status": bool(status_led),
            "success": bool(success_led),
            "alert": bool(alert_led),
        }

    def _write_gpio_leds(self, states: dict[str, bool]) -> None:
        """Ghi mức HIGH/LOW ra 3 chân LED trên Raspberry Pi 4 khi có thay đổi."""
        if self.mock_mode or not self.hardware_available or not HAS_RPI_GPIO or GPIO is None:
            return
        pin_map = {
            "status": self.led_status_pin,
            "success": self.led_success_pin,
            "alert": self.led_alert_pin,
        }
        for key, pin in pin_map.items():
            val = bool(states.get(key, False))
            if self._last_gpio_leds.get(key) != val:
                try:
                    GPIO.output(pin, GPIO.HIGH if val else GPIO.LOW)
                    self._last_gpio_leds[key] = val
                except Exception as exc:
                    logger.debug(f"[GPIO] Lỗi ghi LED {key} (GPIO {pin}): {exc}")

    def _sync_hardware_leds(self) -> None:
        self._write_gpio_leds(self.get_led_states())

    def _dispatch_action(self, button: str, action: str) -> Any:
        """Thực thi callback gắn với sự kiện nút và ghi nhận dấu vết gần nhất."""
        with self._lock:
            self.last_button_event = {
                "button": button,
                "action": action,
                "ts": time.time(),
            }
            cb_session = self._on_session_toggle
            cb_tare = self._on_tare
            cb_inspect = self._on_manual_inspect
            cb_shutdown = self._on_shutdown

        try:
            if action == "session_toggle" and cb_session:
                return cb_session()
            if action == "tare" and cb_tare:
                return cb_tare()
            if action == "manual_inspect" and cb_inspect:
                return cb_inspect()
            if action == "shutdown":
                if cb_shutdown:
                    return cb_shutdown()
                return self.execute_safe_shutdown()
        except Exception as exc:
            logger.exception(f"[GPIO] Lỗi xử lý nút {button} ({action}): {exc}")
        return None

    def execute_safe_shutdown(self) -> dict[str, Any]:
        """Hiển thị thông báo tắt máy, xóa trắng/tắt đèn nền LCD, tắt LED, đặt SHUTDOWN_EVENT và tắt Pi."""
        lcd = self._lcd
        if lcd is not None:
            try:
                lcd.write_lines("DANG TAT MAY...", "NGAT NGUON AN TO")
                if not self.mock_mode:
                    time.sleep(1.0)
                if hasattr(lcd, "shutdown_display"):
                    lcd.shutdown_display()
            except Exception:
                pass
        self.stop()
        SHUTDOWN_EVENT.set()
        if not self.mock_mode:
            logger.warning("[GPIO] Nhấn giữ BTN 1 >= 3.0s -> Thực thi tắt máy an toàn không chờ mật khẩu sudo!")
            try:
                os.system("sudo -n shutdown -h now || sudo -n systemctl poweroff || systemctl poweroff")
            except Exception as exc:
                logger.error(f"[GPIO] Lỗi gọi lệnh shutdown: {exc}")
        else:
            logger.info("[GPIO] [MOCK] Đã tắt đèn nền LCD/LED giả lập & kích hoạt SHUTDOWN_EVENT.")
        return {"ok": True, "shutdown_triggered": True, "mock_mode": self.mock_mode}

    def process_pin_sample(self, btn_name: str, is_pressed_low: bool, now: float | None = None) -> str | None:
        """Xử lý 1 mẫu đọc mức chân GPIO với chống dội 250ms và phân biệt nhấn ngắn / giữ lâu."""
        cur = time.monotonic() if now is None else float(now)
        action_to_run: str | None = None

        with self._lock:
            st = self._btn_tracker[btn_name]
            if is_pressed_low:
                if not st["pressed"]:
                    if (cur - float(st["last_event_ts"])) >= self.DEBOUNCE_SEC:
                        st["pressed"] = True
                        st["press_start"] = cur
                        st["long_triggered"] = False
                else:
                    held = cur - float(st["press_start"])
                    if not st["long_triggered"]:
                        if btn_name == "BTN_SESSION" and held >= self.SESSION_TARE_HOLD_SEC:
                            st["long_triggered"] = True
                            st["last_event_ts"] = cur
                            action_to_run = "tare"
                        elif btn_name == "BTN_POWER" and held >= self.POWER_OFF_HOLD_SEC:
                            st["long_triggered"] = True
                            st["last_event_ts"] = cur
                            action_to_run = "shutdown"
            else:
                if st["pressed"]:
                    held = cur - float(st["press_start"])
                    st["pressed"] = False
                    if not st["long_triggered"] and held >= 0.03:
                        st["last_event_ts"] = cur
                        if btn_name == "BTN_SESSION":
                            action_to_run = "session_toggle"
                        elif btn_name == "BTN_INSPECT":
                            action_to_run = "manual_inspect"

        if action_to_run:
            self._dispatch_action(btn_name, action_to_run)
        return action_to_run

    def simulate_button(self, button: str, hold_seconds: float = 0.0) -> dict[str, Any]:
        """Giả lập nhấn nút vật lý từ API / MockControlBar / pytest."""
        norm = str(button or "").strip().upper()
        alias_map = {
            "BTN1": "BTN_POWER",
            "POWER": "BTN_POWER",
            "BTN_POWER": "BTN_POWER",
            "BTN2": "BTN_SESSION",
            "SESSION": "BTN_SESSION",
            "BTN_SESSION": "BTN_SESSION",
            "BTN3": "BTN_INSPECT",
            "INSPECT": "BTN_INSPECT",
            "BTN_INSPECT": "BTN_INSPECT",
        }
        canonical = alias_map.get(norm)
        if not canonical:
            raise ValueError(f"Nút không hợp lệ: {button}. Hỗ trợ BTN_SESSION, BTN_INSPECT, BTN_POWER.")

        hold = max(0.0, float(hold_seconds))
        if canonical == "BTN_SESSION":
            action = "tare" if hold >= self.SESSION_TARE_HOLD_SEC else "session_toggle"
        elif canonical == "BTN_INSPECT":
            action = "manual_inspect"
        else:
            if hold >= self.POWER_OFF_HOLD_SEC:
                action = "shutdown"
            else:
                with self._lock:
                    self.last_button_event = {
                        "button": canonical,
                        "action": "power_short_ignored",
                        "ts": time.time(),
                    }
                return {
                    "ok": True,
                    "button": canonical,
                    "action": "power_short_ignored",
                    "message": "Nhấn giữ nút nguồn >= 3.0s để tắt máy Pi an toàn.",
                    "result": None,
                }

        res = self._dispatch_action(canonical, action)
        return {
            "ok": True,
            "button": canonical,
            "action": action,
            "result": res,
        }

    def _panel_loop(self) -> None:
        """Vòng lặp 20Hz cập nhật 3 LED phi chặn và thăm dò 3 nút vật lý trên Pi 4."""
        pin_map = {
            "BTN_SESSION": self.btn_session_pin,
            "BTN_INSPECT": self.btn_inspect_pin,
            "BTN_POWER": self.btn_power_pin,
        }
        while not self._stop_event.is_set() and not SHUTDOWN_EVENT.is_set():
            now = time.monotonic()
            self._write_gpio_leds(self.get_led_states(now=now))
            if not self.mock_mode and self.hardware_available and HAS_RPI_GPIO and GPIO is not None:
                for btn_name, pin in pin_map.items():
                    try:
                        is_low = GPIO.input(pin) == GPIO.LOW
                        self.process_pin_sample(btn_name, is_low, now=now)
                    except Exception as exc:
                        logger.debug(f"[GPIO] Lỗi đọc nút {btn_name} (GPIO {pin}): {exc}")
            time.sleep(0.05)

    def get_status(self) -> dict[str, Any]:
        """Trả về trạng thái bảng nút bấm & 3 đèn LED cho API / Diagnostics."""
        leds = self.get_led_states()
        if self.mock_mode:
            status = "PASS (MOCK)"
            msg = "Bảng 3 Nút + 3 LED đang chạy giả lập (MOCK_HARDWARE=True)"
        elif self.hardware_available:
            status = "PASS"
            msg = "Bảng 3 Nút bấm & 3 LED GPIO sẵn sàng trên Raspberry Pi 4"
        else:
            status = "FAIL"
            msg = self.last_error or "Chưa khởi tạo được chân GPIO cho Nút/LED"

        with self._lock:
            last_btn = dict(self.last_button_event) if self.last_button_event else None

        return {
            "status": status,
            "mode": "mock" if self.mock_mode else "real",
            "available": True if self.mock_mode else self.hardware_available,
            "message": msg,
            "leds": leds,
            "last_button_event": last_btn,
            "pins": {
                "btn_session": self.btn_session_pin,
                "btn_inspect": self.btn_inspect_pin,
                "btn_power": self.btn_power_pin,
                "led_status": self.led_status_pin,
                "led_success": self.led_success_pin,
                "led_alert": self.led_alert_pin,
            },
        }
