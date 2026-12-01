#!/usr/bin/env python3
"""Script kiểm tra phần cứng độc lập cho Bảng 3 Nút bấm & 3 Đèn LED trên Raspberry Pi 4.

- Đọc cấu hình chân BCM GPIO trực tiếp từ `backend/core/config.py`.
- Không khởi động FastAPI Web Server, không ghi SQLite database, không tắt máy Pi thật.
- Bước 1: Tự động chạy test tuần tự và nháy đồng thời 3 đèn LED để quan sát trực quan.
- Bước 2: Đọc mức logic ban đầu và thăm dò 3 nút bấm (polling 20ms, debounce 250ms).

Chạy trực tiếp trên Raspberry Pi 4:
    python3 scripts/test_gpio_panel.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from backend.core.config import settings

try:
    import RPi.GPIO as GPIO  # type: ignore

    HAS_RPI_GPIO = True
except ImportError:
    GPIO = None  # type: ignore
    HAS_RPI_GPIO = False

POLL_INTERVAL_SEC = 0.02   # 20ms polling
DEBOUNCE_SEC = 0.25        # 250ms chống dội phím
BTN_SESSION_HOLD_SEC = 2.5
BTN_POWER_HOLD_SEC = 3.0
LED_FEEDBACK_SEC = 1.0


def run_led_self_test(led_pins: list[tuple[str, int]]) -> None:
    """Bước 1: Lần lượt bật từng đèn LED 1 giây, sau đó nháy cả 3 đèn 2 lần."""
    print("\n" + "-" * 72)
    print("BUOC 1: TU DONG KIEM TRA 3 DEN LED (QUAN SAT BANG MAT THUONG)")
    print("-" * 72)

    for label, pin in led_pins:
        print(f"  -> Dang bat {label} (GPIO {pin}) trong 1.0 giay...")
        GPIO.output(pin, GPIO.HIGH)
        time.sleep(1.0)
        GPIO.output(pin, GPIO.LOW)
        time.sleep(0.15)

    print("  -> Nhay dong thoi ca 3 den LED 2 lan...")
    all_pins = [pin for _, pin in led_pins]
    for cycle in range(1, 3):
        print(f"     * Lan {cycle}/2: TAT CA SANG")
        for pin in all_pins:
            GPIO.output(pin, GPIO.HIGH)
        time.sleep(0.45)
        for pin in all_pins:
            GPIO.output(pin, GPIO.LOW)
        time.sleep(0.35)

    print("[XONG BUOC 1] Hay xac nhan bang mat xem ca 3 den deu da sang dung mau.")


def run_button_poll_loop(
    btn_session_pin: int,
    btn_inspect_pin: int,
    btn_power_pin: int,
    led_status_pin: int,
    led_success_pin: int,
    led_alert_pin: int,
) -> None:
    """Bước 2: Kiểm tra mức logic ban đầu và vòng lặp polling 20ms (chống dội 250ms)."""
    print("\n" + "-" * 72)
    print("BUOC 2: KIEM TRA TRUC TIEP 3 NUT BAM (Nhan Ctrl+C de thoat)")
    print("-" * 72)

    button_defs = [
        ("BTN_POWER", f"BTN 1 (GPIO {btn_power_pin} - Nguon - Test)", btn_power_pin, led_alert_pin),
        ("BTN_SESSION", f"BTN 2 (GPIO {btn_session_pin} - Phien / Tare)", btn_session_pin, led_status_pin),
        ("BTN_INSPECT", f"BTN 3 (GPIO {btn_inspect_pin} - Quet AI ngay)", btn_inspect_pin, led_success_pin),
    ]

    print("Trang thai muc logic ban dau (PUD_UP: mac dinh HIGH=1, nhan xuong GND = LOW=0):")
    stuck_found = False
    for _, desc, pin, _ in button_defs:
        lvl = GPIO.input(pin)
        lvl_text = "HIGH (1 - Nha, binh thuong)" if lvl == GPIO.HIGH else "LOW (0 - CANH BAO: Dang ket nut hoac chap GND!)"
        if lvl == GPIO.LOW:
            stuck_found = True
        print(f"  - GPIO {pin:<2} | {desc:<34} : {lvl_text}")

    if stuck_found:
        print("\n[CANH BAO] Phat hien chan nut bam dang o muc LOW ngay luc khoi dong!")
        print("           Kiem tra lai day GND, dien tro keo len hoac nut bam co bi ket khong.")

    print("\nSan sang! Hay thu bam tung nut (nhan ngan / nhan giu). Nhan Ctrl+C de ket thuc.")

    tracker: dict[str, dict[str, float | bool]] = {
        key: {
            "pressed": False,
            "press_start": 0.0,
            "last_event_ts": -10.0,
            "long_triggered": False,
        }
        for key, _, _, _ in button_defs
    }
    led_until: dict[int, float] = {
        led_status_pin: 0.0,
        led_success_pin: 0.0,
        led_alert_pin: 0.0,
    }
    led_state: dict[int, bool] = {
        led_status_pin: False,
        led_success_pin: False,
        led_alert_pin: False,
    }

    while True:
        now = time.monotonic()

        for key, _, pin, feedback_led in button_defs:
            is_low = GPIO.input(pin) == GPIO.LOW
            st = tracker[key]

            if is_low:
                if not st["pressed"]:
                    if (now - float(st["last_event_ts"])) >= DEBOUNCE_SEC:
                        st["pressed"] = True
                        st["press_start"] = now
                        st["long_triggered"] = False
                else:
                    held = now - float(st["press_start"])
                    if not st["long_triggered"]:
                        if key == "BTN_SESSION" and held >= BTN_SESSION_HOLD_SEC:
                            st["long_triggered"] = True
                            st["last_event_ts"] = now
                            print(f"[OK] Nhan Giu >= 2.5s (Tare) | BTN 2 (GPIO {pin} - Phien/Tare) -> Bat LED_STATUS 1s")
                            led_until[feedback_led] = now + LED_FEEDBACK_SEC
                        elif key == "BTN_POWER" and held >= BTN_POWER_HOLD_SEC:
                            st["long_triggered"] = True
                            st["last_event_ts"] = now
                            print(
                                f"[OK] Nhan BTN 1 (GPIO {pin} - Nguon - Giu >= 3.0s - Chi test, KHONG tat may) "
                                f"-> Bat LED_ALERT 1s"
                            )
                            led_until[feedback_led] = now + LED_FEEDBACK_SEC
            else:
                if st["pressed"]:
                    held = now - float(st["press_start"])
                    st["pressed"] = False
                    if not st["long_triggered"] and held >= 0.02:
                        st["last_event_ts"] = now
                        if key == "BTN_SESSION":
                            print(f"[OK] Nhan Ngan BTN 2 (GPIO {pin} - Phien/Tare) ({held:.2f}s) -> Bat LED_STATUS 1s")
                        elif key == "BTN_INSPECT":
                            print(f"[OK] Nhan BTN 3 (GPIO {pin} - Quet AI ngay) ({held:.2f}s) -> Bat LED_SUCCESS 1s")
                        elif key == "BTN_POWER":
                            print(
                                f"[OK] Nhan BTN 1 (GPIO {pin} - Nguon - Chi test, KHONG tat may) "
                                f"({held:.2f}s) -> Bat LED_ALERT 1s"
                            )
                        led_until[feedback_led] = now + LED_FEEDBACK_SEC

        # Cập nhật trạng thái bật/tắt 3 đèn LED phi chặn theo led_until
        for lpin, until_ts in led_until.items():
            should_on = now < until_ts
            if led_state[lpin] != should_on:
                GPIO.output(lpin, GPIO.HIGH if should_on else GPIO.LOW)
                led_state[lpin] = should_on

        time.sleep(POLL_INTERVAL_SEC)


def main() -> None:
    btn_session_pin = settings.btn_session_pin
    btn_inspect_pin = settings.btn_inspect_pin
    btn_power_pin = settings.btn_power_pin
    led_status_pin = settings.led_status_pin
    led_success_pin = settings.led_success_pin
    led_alert_pin = settings.led_alert_pin

    print("=" * 72)
    print("  KIEM TRA PHAN CUNG DOC LAP: 3 NUT BAM & 3 DEN LED (RASPBERRY PI 4)")
    print("=" * 72)
    print(
        f"  Nut bam (PUD_UP): BTN 1 (Nguon)=GPIO {btn_power_pin} | "
        f"BTN 2 (Phien/Tare)=GPIO {btn_session_pin} | BTN 3 (Quet AI ngay)=GPIO {btn_inspect_pin}"
    )
    print(f"  Den LED (OUT)   : LED_STATUS=GPIO {led_status_pin} (Xanh duong) | LED_SUCCESS=GPIO {led_success_pin} (Xanh la) | LED_ALERT=GPIO {led_alert_pin} (Do)")

    if not HAS_RPI_GPIO or GPIO is None:
        print("\n[LOI] Khong tim thay thu vien RPi.GPIO.")
        print("      Script nay danh cho Raspberry Pi 4 (cai bang: sudo apt install python3-rpi.gpio hoac pip install RPi.GPIO).")
        sys.exit(1)

    all_used_pins = [
        btn_session_pin,
        btn_inspect_pin,
        btn_power_pin,
        led_status_pin,
        led_success_pin,
        led_alert_pin,
    ]
    led_pins = [
        ("LED_STATUS (Xanh duong)", led_status_pin),
        ("LED_SUCCESS (Xanh la)", led_success_pin),
        ("LED_ALERT (Do)", led_alert_pin),
    ]

    try:
        GPIO.setwarnings(False)
        GPIO.setmode(GPIO.BCM)
        for pin in (btn_session_pin, btn_inspect_pin, btn_power_pin):
            GPIO.setup(pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)
        for _, pin in led_pins:
            GPIO.setup(pin, GPIO.OUT, initial=GPIO.LOW)

        run_led_self_test(led_pins)
        run_button_poll_loop(
            btn_session_pin=btn_session_pin,
            btn_inspect_pin=btn_inspect_pin,
            btn_power_pin=btn_power_pin,
            led_status_pin=led_status_pin,
            led_success_pin=led_success_pin,
            led_alert_pin=led_alert_pin,
        )
    except KeyboardInterrupt:
        print("\n\n[DUNG] Nhan Ctrl+C -> Dang tat 3 LED va don dep GPIO...")
    finally:
        try:
            for _, pin in led_pins:
                GPIO.output(pin, GPIO.LOW)
        except Exception:
            pass
        try:
            GPIO.cleanup(all_used_pins)
        except Exception:
            try:
                GPIO.cleanup()
            except Exception:
                pass
        print("[HOAN TAT] Da tat 3 LED va goi GPIO.cleanup() an toan.")


if __name__ == "__main__":
    main()
