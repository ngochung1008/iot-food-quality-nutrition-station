"""Dịch vụ điều phối trung tâm (Singleton): kết nối Hardware, AI Engine, State Machine và WebSocket."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from typing import Any

from ai_engine.detector import build_detector
from backend.core.config import settings
from backend.core.state_machine import NutritionStationStateMachine
from backend.database.crud import (
    add_procurement_order_item,
    adjust_current_batch_item_tx,
    commit_intake_and_order_item_tx,
    get_procurement_order,
    init_database,
    insert_intake_log,
    local_today_str,
    utc_now_iso,
)
from hardware.camera import CameraManager
from hardware.gpio_panel import GPIOPanelManager
from hardware.lcd_display import LCDDisplayManager
from hardware.loadcell import LoadcellManager

logger = logging.getLogger("nutrition_station.services.station")


class WebSocketHub:
    """Quản lý tập kết nối WebSocket bất đồng bộ phát broadcast từ thread nền."""

    def __init__(self) -> None:
        self._clients: set[Any] = set()
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def add(self, ws: Any) -> None:
        with self._lock:
            self._clients.add(ws)

    def remove(self, ws: Any) -> None:
        with self._lock:
            self._clients.discard(ws)

    def close_all(self) -> None:
        """Đóng toàn bộ kết nối WebSocket đang mở khi tắt server."""
        if self._loop is None or self._loop.is_closed():
            return
        with self._lock:
            clients = list(self._clients)
        if not clients:
            return

        async def _close_clients() -> None:
            for ws in clients:
                try:
                    await ws.close(code=1001)
                except Exception:
                    pass

        try:
            asyncio.run_coroutine_threadsafe(_close_clients(), self._loop)
        except Exception:
            pass

    def broadcast_sync(self, message: dict[str, Any]) -> None:
        """Gửi bản tin JSON tới tất cả WebSocket clients từ luồng đọc phần cứng."""
        if self._loop is None or self._loop.is_closed():
            return
        with self._lock:
            clients = list(self._clients)
        if not clients:
            return

        async def _send_all() -> None:
            dead = []
            for ws in clients:
                try:
                    await ws.send_json(message)
                except Exception:
                    dead.append(ws)
            if dead:
                with self._lock:
                    for d in dead:
                        self._clients.discard(d)

        try:
            asyncio.run_coroutine_threadsafe(_send_all(), self._loop)
        except Exception:
            pass


class StationService:
    """Singleton điều phối toàn bộ hoạt động của trạm cân kiểm định thực phẩm."""

    def __init__(self) -> None:
        self._started = False
        self._stop_event = threading.Event()
        self._loop_ev = threading.Event()
        self._ws_lock = threading.Lock()
        self._last_ws_sig: tuple[float, bool, bool] | None = None
        self._last_ws_ts: float = 0.0
        self._worker_thread: threading.Thread | None = None
        self._commit_lock = threading.RLock()
        self.ws_hub = WebSocketHub()

        self.scale: LoadcellManager | None = None
        self.camera: CameraManager | None = None
        self.lcd: LCDDisplayManager | None = None
        self.gpio_panel: GPIOPanelManager | None = None
        self.detector = None
        self.state_machine: NutritionStationStateMachine | None = None

    def _cleanup_old_captures(self, max_files: int = 300) -> int:
        """Giữ lại tối đa max_files ảnh inspect_*.jpg mới nhất trong captures/, xóa các ảnh cũ hơn."""
        try:
            capture_dir = settings.capture_dir
            if not capture_dir.exists():
                return 0
            files = sorted(
                capture_dir.glob("inspect_*.jpg"),
                key=lambda p: (p.stat().st_mtime, p.name),
                reverse=True,
            )
            removed = 0
            for old_file in files[max(0, int(max_files)):]:
                try:
                    old_file.unlink(missing_ok=True)
                    removed += 1
                except Exception:
                    pass
            if removed:
                logger.info(f"[STATION] Đã dọn dẹp {removed} ảnh kiểm định cũ (giữ {max_files} ảnh mới nhất).")
            return removed
        except Exception as exc:
            logger.debug(f"[STATION] Lỗi dọn dẹp captures/: {exc}")
            return 0

    def start(self) -> None:
        """Khởi tạo DB, phần cứng, AI và chạy vòng lặp giám sát 10Hz."""
        if self._started:
            return
        init_database()
        self._cleanup_old_captures(max_files=300)

        self.scale = LoadcellManager()
        self.camera = CameraManager()
        self.lcd = LCDDisplayManager()
        self.gpio_panel = GPIOPanelManager()
        self.detector = build_detector()
        try:
            from backend.services.train_service import train_svc
            train_svc.init_base()
        except Exception as exc:
            logger.warning(f"[STATION] Lỗi khởi tạo base version AI: {exc}")
        self.camera.start()

        self.state_machine = NutritionStationStateMachine(
            scale=self.scale,
            camera=self.camera,
            detector=self.detector,
            lcd=self.lcd,
            on_event=self._on_station_event,
            gpio_panel=self.gpio_panel,
            session_active=False,
        )
        self.gpio_panel.bind_handlers(
            on_session_toggle=self.toggle_session,
            on_tare=self.tare_from_hardware,
            on_manual_inspect=self.trigger_manual_inspection_action,
            on_shutdown=self.handle_hardware_shutdown,
            lcd=self.lcd,
        )
        self.gpio_panel.start()
        if hasattr(self.scale, "set_on_sample"):
            self.scale.set_on_sample(self._on_scale_sample)

        self._stop_event.clear()
        self._loop_ev.clear()
        self._worker_thread = threading.Thread(
            target=self._run_loop,
            name="station-orchestrator",
            daemon=True,
        )
        self._worker_thread.start()
        self._started = True
        logger.info(
            f"[STATION] Khởi động hoàn tất (MOCK_HARDWARE={settings.mock_hardware}, AI={self.detector.backend})"
        )

    def stop(self) -> None:
        """Dừng sạch luồng nền và giải phóng phần cứng khi tắt server."""
        if not self._started:
            return
        self._stop_event.set()
        self._loop_ev.set()
        if self.scale and hasattr(self.scale, "set_on_sample"):
            self.scale.set_on_sample(None)
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=1.5)
        if self.gpio_panel:
            self.gpio_panel.cleanup()
        if self.lcd and hasattr(self.lcd, "shutdown_display"):
            self.lcd.shutdown_display()
        if self.camera:
            self.camera.stop()
        if self.scale:
            self.scale.cleanup()
        self._started = False
        logger.info("[STATION] Đã dừng hệ thống và giải phóng phần cứng.")

    def reload_detector(self)->Any:
        det=build_detector()
        if self.state_machine is not None:
            with self.state_machine._inspection_lock:
                self.detector=det
                self.state_machine.detector=det
        else:
            self.detector=det
        logger.info(f"[STATION] Đã nạp nóng AI Detector (backend={det.backend})")
        return det
    def toggle_session(self, order_id: str | None = None) -> dict[str, Any]:
        """Bắt đầu hoặc Kết thúc & Tổng kết phiên kiểm tra (gọi từ BTN 2 hoặc Web)."""
        assert self.state_machine
        return self.state_machine.toggle_session(order_id=order_id)

    def tare_from_hardware(self) -> dict[str, Any]:
        """Thực hiện Tare nhanh về 0.0g khi giữ nút BTN 2 >= 2.5s."""
        assert self.scale and self.state_machine
        ok = self.scale.tare(samples=21)
        if not ok:
            if self.gpio_panel:
                self.gpio_panel.trigger_alert_led(2.0)
            return {"ok": False, "error": self.scale.last_error or "Tare thất bại."}
        snap = self.state_machine.reset_after_tare()
        if self.gpio_panel:
            self.gpio_panel.trigger_success_led(1.2)
        return {"ok": True, "weight_gram": float(self.scale.current_weight), "snapshot": snap}

    def trigger_manual_inspection_action(
        self,
        override_label: str | None = None,
        override_quality: str | None = None,
    ) -> dict[str, Any]:
        """Chạy nhận diện AI tức thì bỏ qua chờ ổn định 0.8s (Luồng 2 - BTN 3 / Web)."""
        assert self.state_machine
        return self.state_machine.run_inspection(
            override_label=override_label,
            override_quality=override_quality,
            workflow_mode="MANUAL_TRIGGER",
        )

    def handle_hardware_shutdown(self) -> dict[str, Any]:
        """Xử lý tắt máy Raspberry Pi an toàn khi nhấn giữ nút BTN 1 >= 3.0s."""
        self._on_station_event("system_shutdown", {"mock_hardware": settings.mock_hardware, "ts": time.time()})
        if self.gpio_panel:
            return self.gpio_panel.execute_safe_shutdown()
        return {"ok": True, "shutdown_triggered": True}

    def simulate_button(self, button: str, hold_seconds: float = 0.0) -> dict[str, Any]:
        """Giả lập thao tác 3 nút bấm vật lý trên Windows/Test (MOCK_HARDWARE=True)."""
        assert self.gpio_panel
        return self.gpio_panel.simulate_button(button, hold_seconds=hold_seconds)

    def _on_station_event(self, event_type: str, payload: dict[str, Any]) -> None:
        self.ws_hub.broadcast_sync({"event": event_type, "data": payload})

    def _broadcast_telemetry(self, snap: dict[str, Any] | None = None) -> None:
        sm = self.state_machine
        if sm is None:
            return
        data = snap if snap is not None else sm.telemetry_snapshot()
        with self._ws_lock:
            self._last_ws_sig = (
                round(float(data.get("weight_gram", 0.0)), 1),
                bool(data.get("scale_online", False)),
                bool(data.get("is_stable", False)),
            )
            self._last_ws_ts = time.monotonic()
        self.ws_hub.broadcast_sync({"event": "telemetry", "data": data})

    def _on_scale_sample(self, grams: float, online: bool, stable: bool) -> None:
        sm = self.state_machine
        if sm is None or self._stop_event.is_set():
            return
        sig = (round(float(grams), 1), bool(online), bool(stable))
        now = time.monotonic()
        emit_now = False
        wake_sm = False
        with self._ws_lock:
            prev = self._last_ws_sig
            elapsed = now - self._last_ws_ts
            if prev is None:
                emit_now = True
                wake_sm = True
            else:
                state_flip = (sig[1] != prev[1]) or (sig[2] != prev[2])
                delta_w = abs(sig[0] - prev[0])
                if state_flip or (delta_w >= 0.5 and elapsed >= 0.015) or (delta_w >= 0.1 and elapsed >= 0.02):
                    emit_now = True
                    wake_sm = True
                elif elapsed >= max(0.02, 1.0 / max(1, settings.weight_sample_hz)):
                    emit_now = True
        if wake_sm:
            self._loop_ev.set()
        if emit_now:
            self._broadcast_telemetry()

    def _run_loop(self) -> None:
        interval = 1.0 / max(1, settings.weight_sample_hz)
        while not self._stop_event.is_set():
            started = time.time()
            try:
                if self.state_machine is not None:
                    self.state_machine.update(async_inspect=True)
                    with self._ws_lock:
                        need_beat = (time.monotonic() - self._last_ws_ts) >= (interval * 0.85)
                    if need_beat:
                        self._broadcast_telemetry()
            except Exception as exc:
                logger.exception(f"[STATION] Lỗi trong vòng lặp điều phối: {exc}")
            elapsed = time.time() - started
            wait_s = max(0.005, interval - elapsed)
            self._loop_ev.wait(timeout=wait_s)
            self._loop_ev.clear()

    def get_hardware_diagnostics(self) -> dict[str, Any]:
        """Tổng hợp trạng thái Raspberry Pi 4, Camera, HX711, LCD và AI NCNN."""
        assert self.scale and self.camera and self.lcd and self.detector
        cam_st = self.camera.get_status()
        hx_st = self.scale.get_status()
        lcd_st = self.lcd.get_status()
        gpio_st = self.gpio_panel.get_status() if self.gpio_panel else {"status": "WARN", "leds": {}}

        ai_ready = bool(self.detector.is_ready)
        ai_tsk=getattr(self.detector,"task","detect")
        ai_lbl="YOLO26n-cls" if ai_tsk=="classify" else "YOLO26n"
        ai_st = {
            "status": "PASS" if ai_ready else "PASS (MOCK)" if settings.mock_hardware else "WARN",
            "strategy": getattr(self.detector, "name", "ncnn"),
            "backend": getattr(self.detector, "backend", "mock"),
            "task": ai_tsk,
            "is_ready": ai_ready,
            "classes_count": getattr(self.detector, "num_classes", 64),
            "input_size": getattr(self.detector,"input_size",settings.ai_input_size),
            "message": (
                f"{ai_lbl} sẵn sàng ({getattr(self.detector, 'backend', '').upper()})"
                if ai_ready
                else "Đang chạy Mock AI (MOCK_HARDWARE=True)"
                if settings.mock_hardware
                else (getattr(self.detector, "last_error", None) or "Chưa cài thư viện ncnn trên Pi 4")
            ),
            "files": {
                "param_exists": settings.ncnn_param_path.exists(),
                "bin_exists": settings.ncnn_bin_path.exists(),
                "metadata_exists": settings.ncnn_metadata_path.exists(),
                "metadata_name": settings.ncnn_metadata_path.name,
                "torchscript_exists": (settings.model_dir/"model.pt").exists(),
                "model_dir": str(settings.model_dir),
            },
        }

        if settings.mock_hardware:
            overall = "PASS (MOCK)"
        else:
            ok_all = (
                cam_st["status"] == "PASS"
                and hx_st["status"] == "PASS"
                and lcd_st["status"] == "PASS"
            )
            overall = "PASS" if ok_all else "DEGRADED"

        return {
            "overall": overall,
            "mock_hardware": settings.mock_hardware,
            "station_id": settings.station_id,
            "station_name": settings.station_name,
            "camera": cam_st,
            "hx711": hx_st,
            "lcd": lcd_st,
            "gpio_panel": gpio_st,
            "leds": gpio_st.get("leds", {}),
            "ai": ai_st,
            "timestamp": time.time(),
        }

    def commit_current_inspection(
        self,
        override_class: str | None = None,
        quality_override: str | None = None,
        note: str = "",
        confirmed_by: str = "Nhân viên bếp",
        order_id: str | None = None,
        order_item_id: str | None = None,
        accumulate: bool = False,
        allow_partial: bool = False,
    ) -> dict[str, Any]:
        """Chốt đơn / Lưu phiếu tiếp nhận vào SQLite trong 1 transaction đồng bộ thread-safe."""
        assert self.state_machine and self.scale

        with self._commit_lock:
            if override_class:
                self.state_machine.override_current_food(override_class)

            insp = self.state_machine.current_inspection
            if insp is None:
                insp = self.state_machine.run_inspection(
                    weight_gram=self.scale.read_filtered_weight(),
                    override_label=override_class,
                    override_quality=quality_override,
                )

            if insp.get("committed") or getattr(self.state_machine, "_current_load_committed", False):
                return {"ok": True, "already_committed": True, "receipt": self.state_machine.last_committed_receipt}

            if quality_override in {"FRESH", "WARNING", "REJECTED"}:
                insp["quality"]["status"] = quality_override
                insp["quality"]["is_acceptable"] = quality_override != "REJECTED"

            nut = insp["nutrition"]
            act = nut["actual"]
            weight_g = float(insp["weight_gram"])
            quality_st = insp["quality"]["status"]

            # Nếu đang đối chiếu với một dòng nguyên liệu trong Phiếu Yêu Cầu Nguyên Liệu
            if order_id and order_item_id:
                order = get_procurement_order(order_id)
                if not order:
                    raise ValueError("Không tìm thấy Phiếu yêu cầu nguyên liệu.")
                target_item = next((it for it in order["items"] if it["id"] == order_item_id), None)
                if not target_item:
                    raise ValueError("Không tìm thấy nguyên liệu cần đối chiếu trong phiếu.")
                if nut["class_name"].lower() != target_item["class_name"].lower():
                    raise ValueError(
                        f"Sai loại thực phẩm: đang cân '{nut['vietnamese_name']}' ({nut['class_name']}) "
                        f"nhưng dòng cần nhập là '{target_item['food_name_vi']}' ({target_item['class_name']})."
                    )
                if quality_st == "REJECTED":
                    raise ValueError("Thực phẩm bị đánh giá HƯ HỎNG (REJECTED), không thể tích xanh nhập kho.")
                cur_status = str(target_item.get("status") or "PENDING").upper()
                existing_actual = (
                    float(target_item.get("actual_gram") or 0.0)
                    if (cur_status == "PARTIAL" or (accumulate and cur_status == "COMPLETED"))
                    else 0.0
                )
                projected_gram = existing_actual + weight_g
                if not allow_partial and projected_gram < float(target_item["min_acceptable_gram"]):
                    raise ValueError(
                        f"Khối lượng chưa đạt tối thiểu 95%: hiện có {projected_gram:.1f}g "
                        f"(yêu cầu tối thiểu {target_item['min_acceptable_gram']:.1f}g / {target_item['required_gram']:.1f}g)."
                    )

            final_note = (note or "").strip()
            override_trace = str(insp.get("override_note") or "").strip()
            if override_trace and override_trace not in final_note:
                final_note = f"{final_note} | {override_trace}" if final_note else override_trace

            receipt = {
                "id": f"rec_{uuid.uuid4().hex[:12]}",
                "batch_code": insp["batch_code"],
                "timestamp": utc_now_iso(),
                "local_date": local_today_str(),
                "station_id": settings.station_id,
                "class_name": nut["class_name"],
                "food_name_vi": nut["vietnamese_name"],
                "food_group": nut["food_group"],
                "weight_gram": weight_g,
                "edible_gram": float(nut["edible_gram"]),
                "quality_status": quality_st,
                "confidence": float(insp["confidence"]),
                "inference_time_ms": int(insp["inference_time_ms"]),
                "strategy": insp["strategy"],
                "energy_kcal": float(act["energy_kcal"]),
                "protein_g": float(act["protein_g"]),
                "fat_g": float(act["fat_g"]),
                "carbohydrate_g": float(act["carbohydrate_g"]),
                "fiber_g": float(act["fiber_g"]),
                "calcium_mg": float(act["calcium_mg"]),
                "iron_mg": float(act["iron_mg"]),
                "vitamin_c_mg": float(act["vitamin_c_mg"]),
                "image_url": insp.get("image_url"),
                "note": final_note,
                "confirmed_by": confirmed_by,
                "order_id": order_id or "",
                "order_item_id": order_item_id or "",
                "unit_price_per_kg": int(nut.get("unit_price_per_kg", 0)),
                "total_price_vnd": int(nut.get("total_price_vnd", 0)),
            }

            updated_order = commit_intake_and_order_item_tx(
                receipt=receipt,
                order_id=order_id,
                order_item_id=order_item_id,
                actual_gram=weight_g,
                quality_status=quality_st,
                confidence=float(insp["confidence"]),
                checked_by=confirmed_by,
                image_url=insp.get("image_url"),
                accumulate=accumulate,
                allow_partial=allow_partial,
            )

            insp["committed"] = True
            self.state_machine.last_committed_receipt = receipt
            self.state_machine.mark_session_committed(
                weight_g=weight_g,
                log_id=receipt["id"],
                order_id=order_id,
                order_item_id=order_item_id,
                class_name=nut["class_name"],
            )

            if self.gpio_panel:
                if quality_st in {"WARNING", "REJECTED"}:
                    self.gpio_panel.trigger_alert_led(2.0)
                else:
                    self.gpio_panel.trigger_success_led(2.0)

            if updated_order is not None:
                self.state_machine.refresh_order_progress(updated_order)
                if self.lcd and hasattr(self.lcd, "trigger_checked_flash"):
                    self.lcd.trigger_checked_flash(2.4)
                self._on_station_event("order_updated", {"order": updated_order})

            self._on_station_event("receipt_committed", {"receipt": receipt, "snapshot": self.state_machine.snapshot()})
            return {"ok": True, "already_committed": False, "receipt": receipt, "order": updated_order}

    def adjust_current_batch_item(
        self,
        log_id: str,
        order_id: str,
        order_item_id: str,
        delta_gram: float,
        inspection: dict[str, Any],
    ) -> dict[str, Any]:
        """Điều chỉnh phần chênh lệch trọng lượng (delta_gram) của chính mẻ đang nằm trên cân, không cộng đúp."""
        assert self.state_machine
        with self._commit_lock:
            nut = inspection["nutrition"]
            act = nut["actual"]
            new_w = float(inspection["weight_gram"])
            quality_st = inspection["quality"]["status"]
            updated_order = adjust_current_batch_item_tx(
                log_id=log_id,
                order_id=order_id,
                order_item_id=order_item_id,
                delta_gram=delta_gram,
                new_weight_gram=new_w,
                new_edible_gram=float(nut["edible_gram"]),
                new_nutrition_actual=act,
                new_total_price_vnd=int(nut.get("total_price_vnd", 0)),
                quality_status=quality_st,
                confidence=float(inspection["confidence"]),
                image_url=inspection.get("image_url"),
            )
            inspection["committed"] = True
            if updated_order is not None:
                self._on_station_event("order_updated", {"order": updated_order})
            return {"ok": True, "adjusted": True, "delta_gram": round(delta_gram, 1), "order": updated_order}

    def reject_current_inspection(
        self,
        reason: str,
        note: str = "",
        confirmed_by: str = "Nhân viên bếp",
    ) -> dict[str, Any]:
        """Ghi nhận từ chối lô hàng không đạt cảm quan vào intake_logs (không cộng vào phiếu nhập kho)."""
        assert self.state_machine and self.scale

        clean_reason = (reason or "").strip()
        if not clean_reason:
            raise ValueError("Vui lòng chọn hoặc nhập lý do từ chối hàng.")

        with self._commit_lock:
            insp = self.state_machine.current_inspection
            if insp is None:
                insp = self.state_machine.run_inspection(
                    weight_gram=self.scale.read_filtered_weight(),
                    override_quality="REJECTED",
                )

            if insp.get("committed") and insp.get("quality_status") == "REJECTED":
                return {"ok": True, "already_committed": True, "receipt": self.state_machine.last_committed_receipt}

            insp["quality"]["status"] = "REJECTED"
            insp["quality"]["is_acceptable"] = False
            insp["quality"]["badge_text"] = "TỪ CHỐI NHẬP KHO - KHÔNG ĐẠT CẢM QUAN"
            insp["quality"]["recommendation"] = f"Đã từ chối nhập kho: {clean_reason}"
            insp["quality"]["alert_level"] = "danger"
            insp["quality_status"] = "REJECTED"

            nut = insp["nutrition"]
            act = nut["actual"]
            weight_g = float(insp["weight_gram"])

            reject_note = f"Từ chối nhập kho - Lý do: {clean_reason}"
            if note and note.strip():
                reject_note = f"{reject_note} | {note.strip()}"
            if insp.get("override_note"):
                reject_note = f"{reject_note} | {insp['override_note']}"

            receipt = {
                "id": f"rec_{uuid.uuid4().hex[:12]}",
                "batch_code": insp["batch_code"],
                "timestamp": utc_now_iso(),
                "local_date": local_today_str(),
                "station_id": settings.station_id,
                "class_name": nut["class_name"],
                "food_name_vi": nut["vietnamese_name"],
                "food_group": nut["food_group"],
                "weight_gram": weight_g,
                "edible_gram": float(nut["edible_gram"]),
                "quality_status": "REJECTED",
                "confidence": float(insp["confidence"]),
                "inference_time_ms": int(insp["inference_time_ms"]),
                "strategy": insp["strategy"],
                "energy_kcal": float(act["energy_kcal"]),
                "protein_g": float(act["protein_g"]),
                "fat_g": float(act["fat_g"]),
                "carbohydrate_g": float(act["carbohydrate_g"]),
                "fiber_g": float(act["fiber_g"]),
                "calcium_mg": float(act["calcium_mg"]),
                "iron_mg": float(act["iron_mg"]),
                "vitamin_c_mg": float(act["vitamin_c_mg"]),
                "image_url": insp.get("image_url"),
                "note": reject_note,
                "confirmed_by": confirmed_by,
                "order_id": "",
                "order_item_id": "",
                "unit_price_per_kg": int(nut.get("unit_price_per_kg", 0)),
                "total_price_vnd": int(nut.get("total_price_vnd", 0)),
            }

            commit_intake_and_order_item_tx(receipt=receipt)
            insp["committed"] = True
            self.state_machine.last_committed_receipt = receipt
            self.state_machine.mark_session_committed(
                weight_g=weight_g,
                log_id=receipt["id"],
                class_name=nut["class_name"],
            )
            if self.gpio_panel:
                self.gpio_panel.trigger_alert_led(2.0)

            snap = self.state_machine.snapshot()
            self._on_station_event("receipt_committed", {"receipt": receipt, "snapshot": snap})
            self._on_station_event("state_change", snap)
            return {"ok": True, "already_committed": False, "receipt": receipt, "snapshot": snap}

    def add_extra_item_to_order(
        self,
        order_id: str,
        class_name: str | None = None,
        required_gram: float | None = None,
        tolerance_percent: float = 5.0,
        mark_completed: bool = True,
        note: str = "Bổ sung phát sinh tại trạm",
        confirmed_by: str = "Nhân viên tiếp nhận",
    ) -> dict[str, Any]:
        """Bổ sung nguyên liệu phát sinh (đang cân -> tích xanh ngay) hoặc thêm thủ công vào phiếu."""
        assert self.state_machine and self.scale

        if not mark_completed:
            if not class_name or required_gram is None:
                raise ValueError("Vui lòng chọn nguyên liệu và nhập khối lượng (g).")
            updated_order, new_item = add_procurement_order_item(
                order_id=order_id,
                class_name=class_name,
                required_gram=float(required_gram),
                tolerance_percent=tolerance_percent,
                mark_completed=False,
            )
            self._on_station_event("order_updated", {"order": updated_order})
            return {"ok": True, "order": updated_order, "item": new_item, "receipt": None}

        if class_name and self.state_machine.current_inspection is not None:
            cur_cls = self.state_machine.current_inspection["nutrition"]["class_name"]
            if cur_cls.lower() != class_name.strip().lower():
                self.state_machine.override_current_food(class_name)

        insp = self.state_machine.current_inspection
        if insp is None:
            insp = self.state_machine.run_inspection(
                weight_gram=float(required_gram) if required_gram is not None else self.scale.read_filtered_weight(),
                override_label=class_name,
            )

        nut = insp["nutrition"]
        act = nut["actual"]
        quality_st = insp["quality"]["status"]
        if quality_st == "REJECTED":
            raise ValueError("Thực phẩm bị đánh giá HƯ HỎNG (REJECTED), không thể bổ sung tích xanh.")

        weight_g = round(float(required_gram if required_gram is not None else insp["weight_gram"]), 1)
        if weight_g <= 0:
            raise ValueError("Khối lượng cân phải lớn hơn 0g để bổ sung vào phiếu.")

        receipt_id = f"rec_{uuid.uuid4().hex[:12]}"
        updated_order, new_item = add_procurement_order_item(
            order_id=order_id,
            class_name=nut["class_name"],
            required_gram=weight_g,
            tolerance_percent=tolerance_percent,
            mark_completed=True,
            actual_gram=weight_g,
            quality_status=quality_st,
            confidence=float(insp["confidence"]),
            checked_by=confirmed_by,
            log_id=receipt_id,
            image_url=insp.get("image_url"),
        )

        receipt = {
            "id": receipt_id,
            "batch_code": insp["batch_code"],
            "timestamp": utc_now_iso(),
            "local_date": local_today_str(),
            "station_id": settings.station_id,
            "class_name": nut["class_name"],
            "food_name_vi": nut["vietnamese_name"],
            "food_group": nut["food_group"],
            "weight_gram": weight_g,
            "edible_gram": float(nut["edible_gram"]),
            "quality_status": quality_st,
            "confidence": float(insp["confidence"]),
            "inference_time_ms": int(insp["inference_time_ms"]),
            "strategy": insp["strategy"],
            "energy_kcal": float(act["energy_kcal"]),
            "protein_g": float(act["protein_g"]),
            "fat_g": float(act["fat_g"]),
            "carbohydrate_g": float(act["carbohydrate_g"]),
            "fiber_g": float(act["fiber_g"]),
            "calcium_mg": float(act["calcium_mg"]),
            "iron_mg": float(act["iron_mg"]),
            "vitamin_c_mg": float(act["vitamin_c_mg"]),
            "image_url": insp.get("image_url"),
            "note": note or "Bổ sung phát sinh tại trạm",
            "confirmed_by": confirmed_by,
            "order_id": order_id,
            "order_item_id": new_item["id"],
            "unit_price_per_kg": int(nut.get("unit_price_per_kg", 0)),
            "total_price_vnd": int(nut.get("total_price_vnd", 0)),
        }

        insert_intake_log(receipt)
        insp["committed"] = True
        self.state_machine.last_committed_receipt = receipt
        self.state_machine.mark_session_committed(
            weight_g=weight_g,
            log_id=receipt["id"],
            order_id=order_id,
            order_item_id=new_item["id"],
            class_name=nut["class_name"],
        )
        self.state_machine.refresh_order_progress(updated_order)
        if self.gpio_panel:
            self.gpio_panel.trigger_success_led(2.0)
        if self.lcd and hasattr(self.lcd, "trigger_checked_flash"):
            self.lcd.trigger_checked_flash(2.4)

        self._on_station_event("order_updated", {"order": updated_order})
        self._on_station_event("receipt_committed", {"receipt": receipt, "snapshot": self.state_machine.snapshot()})
        return {"ok": True, "order": updated_order, "item": new_item, "receipt": receipt}


station_service = StationService()
