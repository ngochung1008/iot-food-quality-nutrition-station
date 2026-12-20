"""State Machine điều phối quy trình cân & kiểm định thực phẩm (2 luồng AUTO / MANUAL_TRIGGER + Phiên tổng kết)."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any, Callable

from backend.core.config import settings
from backend.core.constants import StationState
from backend.database.crud import (
    get_procurement_order,
    list_procurement_orders,
    local_today_str,
    update_intake_log_label,
    utc_now_iso,
)
from backend.services.nutrition_service import calculate_nutrition
from backend.services.quality_service import assess_food_quality

logger = logging.getLogger("nutrition_station.state_machine")


class NutritionStationStateMachine:
    """Máy trạng thái trạm cân kiểm định thực phẩm, dinh dưỡng & chu trình Phiên kiểm tra."""

    def __init__(
        self,
        scale,
        camera,
        detector,
        lcd,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        gpio_panel: Any = None,
        session_active: bool = False,
    ) -> None:
        self.scale = scale
        self.camera = camera
        self.detector = detector
        self.lcd = lcd
        self.gpio_panel = gpio_panel
        self.on_event = on_event or (lambda *_: None)

        self._lock = threading.RLock()
        self._inspection_lock = threading.Lock()
        self.state: StationState = StationState.IDLE
        self.auto_commit: bool = False
        self.session_active: bool = bool(session_active)
        self.free_mode: bool = False
        self.workflow_mode: str = "AUTO"
        self._manual_override_active: bool = False
        self.active_order_id: str | None = None
        self.current_inspection: dict[str, Any] | None = None
        self.last_committed_receipt: dict[str, Any] | None = None

        self._session_committed: bool = False
        self._current_load_committed: bool = False
        self._current_load_log_id: str | None = None
        self._active_batch_order_id: str | None = None
        self._active_batch_item_id: str | None = None
        self._active_batch_class: str | None = None
        self._active_batch_weight_g: float = 0.0
        self._below_idle_count: int = 0
        self._manual_grace_until: float = 0.0

        # Thống kê Phiên kiểm tra & tổng kết cuối phiên
        self._session_id: str | None = f"ses_{uuid.uuid4().hex[:8]}" if self.session_active else None
        self._session_started_at: str | None = utc_now_iso() if self.session_active else None
        self._session_seq: int = 0
        self._session_entries: dict[str, dict[str, Any]] = {}
        self._current_session_entry_key: str | None = None
        self.last_session_summary: dict[str, Any] | None = None

        # Bộ nhớ đệm theo dõi cập nhật LCD 16x2
        self._last_lcd_state: str | None = None
        self._last_lcd_weight: float = -999.0
        self._last_lcd_update_ts: float = 0.0
        self._last_lcd_batch: str | None = None
        self._last_lcd_session_active: bool | None = None
        self._last_lcd_progress: str | None = None
        self._order_progress_label: str | None = None
        self._lcd_hold_until: float = 0.0

    @property
    def _batch_accumulated_in_current_load(self) -> bool:
        return self._current_load_committed

    @property
    def session_stats(self) -> dict[str, Any]:
        """Thống kê cộng dồn trong phiên hiện tại (trả về bản sao an toàn)."""
        with self._lock:
            return self._compute_session_stats_locked()

    def _compute_session_stats_locked(self) -> dict[str, Any]:
        entries = list(self._session_entries.values())
        accepted = [e for e in entries if e.get("quality_status") != "REJECTED"]
        total_weight_g = round(sum(float(e.get("weight_g", 0.0)) for e in accepted), 1)
        return {
            "items_count": len(accepted),
            "total_inspected_count": len(entries),
            "total_weight_g": total_weight_g,
            "total_weight_kg": round(total_weight_g / 1000.0, 3),
            "total_kcal": round(sum(float(e.get("kcal", 0.0)) for e in accepted), 1),
            "total_cost_vnd": int(sum(int(e.get("cost_vnd", 0)) for e in accepted)),
            "fresh_count": sum(1 for e in entries if e.get("quality_status") == "FRESH"),
            "warning_count": sum(1 for e in entries if e.get("quality_status") == "WARNING"),
            "rejected_count": sum(1 for e in entries if e.get("quality_status") == "REJECTED"),
        }

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        try:
            self.on_event(event_type, payload)
        except Exception as exc:
            logger.debug(f"[STATE] Lỗi emit {event_type}: {exc}")

    def _get_leds_locked(self) -> dict[str, bool]:
        if self.gpio_panel is not None:
            return self.gpio_panel.get_led_states()
        return {
            "status": bool(self.session_active or self.free_mode),
            "success": False,
            "alert": False,
        }

    def _sync_gpio_context_locked(self) -> None:
        if self.gpio_panel is None:
            return
        hw_err = (not bool(self.scale.scale_online)) or (
            not settings.mock_hardware
            and self.camera is not None
            and not bool(getattr(self.camera, "hardware_available", True))
        )
        self.gpio_panel.set_station_context(
            session_active=bool(self.session_active or self.free_mode),
            state=self.state.value,
            hardware_error=hw_err,
        )

    def refresh_order_progress(self, order_data: dict[str, Any] | None = None) -> str | None:
        """Cập nhật nhãn tiến độ ngắn cho LCD (vd: '1/3 MON')."""
        with self._lock:
            oid = self.active_order_id
        if not oid:
            with self._lock:
                self._order_progress_label = None
            return None
        order = order_data or get_procurement_order(oid)
        if not order:
            with self._lock:
                self._order_progress_label = None
            return None
        prog = order.get("progress") or {}
        label = f"{int(prog.get('completed', 0))}/{int(prog.get('total', 0))} MON"
        with self._lock:
            self._order_progress_label = label
        return label

    def record_session_entry(self, inspection_result: dict[str, Any] | None) -> None:
        """Ghi nhận hoặc cập nhật lượt kiểm định hiện tại vào bộ đếm tổng kết phiên."""
        if not inspection_result:
            return
        with self._lock:
            if not self.session_active:
                return
            w = float(inspection_result.get("weight_gram") or inspection_result.get("weight_g") or 0.0)
            if w < settings.idle_weight_g and not inspection_result.get("committed"):
                return
            if self._current_session_entry_key is None:
                self._session_seq += 1
                self._current_session_entry_key = f"load_{self._session_seq}"
            nut = inspection_result.get("nutrition") or {}
            act = nut.get("actual") or {}
            q_status = str(
                inspection_result.get("quality_status")
                or (inspection_result.get("quality") or {}).get("status")
                or "FRESH"
            ).upper()
            self._session_entries[self._current_session_entry_key] = {
                "batch_code": inspection_result.get("batch_code"),
                "class_name": nut.get("class_name") or inspection_result.get("detected_class", "Unknown"),
                "food_name_vi": nut.get("vietnamese_name") or inspection_result.get("food_name_vi", "Thực phẩm"),
                "weight_g": round(w, 1),
                "kcal": round(float(act.get("energy_kcal", inspection_result.get("calories", 0.0))), 1),
                "cost_vnd": int(nut.get("total_price_vnd", inspection_result.get("total_price_vnd", 0))),
                "quality_status": q_status,
                "workflow_mode": inspection_result.get("workflow_mode", self.workflow_mode),
                "committed": bool(inspection_result.get("committed", False)),
            }

    def snapshot(self) -> dict[str, Any]:
        """Ảnh chụp trạng thái đầy đủ để đẩy khi kết nối/đổi trạng thái hoặc GET /api/station/state."""
        with self._lock:
            weight_g = round(abs(float(self.scale.current_weight)), 1)
            return {
                "station_id": settings.station_id,
                "station_name": settings.station_name,
                "mock_hardware": settings.mock_hardware,
                "state": self.state.value,
                "weight_gram": weight_g,
                "is_stable": bool(self.scale.is_stable),
                "scale_online": bool(self.scale.scale_online),
                "scale_calibrated": bool(self.scale.calibrated),
                "auto_commit": self.auto_commit,
                "session_active": self.session_active,
                "free_mode": self.free_mode,
                "workflow_mode": self.workflow_mode,
                "session_stats": self._compute_session_stats_locked(),
                "last_session_summary": self.last_session_summary,
                "leds": self._get_leds_locked(),
                "active_order_id": self.active_order_id,
                "current_inspection": self.current_inspection,
                "latest_inspection": self.current_inspection,
                "last_committed_receipt": self.last_committed_receipt,
                "ts": time.time(),
            }

    def telemetry_snapshot(self) -> dict[str, Any]:
        """Gói telemetry gọn nhẹ ở tần số 10Hz qua WebSocket (không gửi kèm inspection/bbox nặng)."""
        with self._lock:
            weight_g = round(abs(float(self.scale.current_weight)), 1)
            return {
                "station_id": settings.station_id,
                "station_name": settings.station_name,
                "mock_hardware": settings.mock_hardware,
                "state": self.state.value,
                "weight_gram": weight_g,
                "is_stable": bool(self.scale.is_stable),
                "scale_online": bool(self.scale.scale_online),
                "scale_calibrated": bool(self.scale.calibrated),
                "auto_commit": self.auto_commit,
                "session_active": self.session_active,
                "free_mode": self.free_mode,
                "workflow_mode": self.workflow_mode,
                "session_stats": self._compute_session_stats_locked(),
                "leds": self._get_leds_locked(),
                "active_order_id": self.active_order_id,
                "ts": time.time(),
            }

    def set_auto_commit(self, enabled: bool) -> bool:
        with self._lock:
            self.auto_commit = bool(enabled)
            return self.auto_commit

    def set_free_mode(self, enabled: bool) -> dict[str, Any]:
        """Bật/tắt chế độ kiểm định tự do trên Web (cho phép quét tự động không cần mở phiên)."""
        with self._lock:
            self.free_mode = bool(enabled)
            self._last_lcd_session_active = None
            self._sync_gpio_context_locked()
            snap = self.snapshot()
        self._emit("state_change", snap)
        return snap

    def set_active_order(self, order_id: str | None) -> str | None:
        with self._lock:
            self.active_order_id = order_id.strip() if order_id else None
        self.refresh_order_progress()
        with self._lock:
            self._last_lcd_progress = None
            return self.active_order_id

    def start_session(self, order_id: str | None = None) -> dict[str, Any]:
        """Bắt đầu Phiên kiểm tra: chọn phiếu gần nhất còn chờ (nếu có) và reset bộ đếm phiên."""
        if self.lcd and hasattr(self.lcd, "clear_summary"):
            self.lcd.clear_summary()

        selected_order: dict[str, Any] | None = None
        if order_id is not None and order_id.strip():
            selected_order = get_procurement_order(order_id.strip())
        else:
            with self._lock:
                existing_id = self.active_order_id
            if existing_id:
                existing = get_procurement_order(existing_id)
                if existing and existing.get("status") in {"PENDING", "IN_PROGRESS"}:
                    selected_order = existing
            if selected_order is None:
                orders = list_procurement_orders(limit=25)
                selected_order = next(
                    (o for o in orders if o.get("status") in {"IN_PROGRESS", "PENDING"}),
                    None,
                )

        with self._lock:
            self.session_active = True
            self.workflow_mode = "AUTO"
            self._session_id = f"ses_{uuid.uuid4().hex[:8]}"
            self._session_started_at = utc_now_iso()
            self._session_seq = 0
            self._session_entries = {}
            self._current_session_entry_key = None
            self.last_session_summary = None
            if selected_order is not None:
                self.active_order_id = selected_order["id"]
                prog = selected_order.get("progress") or {}
                self._order_progress_label = f"{int(prog.get('completed', 0))}/{int(prog.get('total', 0))} MON"
            elif order_id is not None:
                self.active_order_id = None
                self._order_progress_label = None
            else:
                self.active_order_id = None
                self._order_progress_label = None

            self._clear_to_idle_locked()
            self._last_lcd_state = None
            self._last_lcd_session_active = None
            self._last_lcd_progress = None
            self._sync_gpio_context_locked()
            snap = self.snapshot()

        if self.lcd:
            self.lcd.display_station_status(
                self.state.value,
                snap["weight_gram"],
                session_active=True,
                order_progress=self._order_progress_label,
            )

        self._emit("state_change", snap)
        logger.info(
            f"[SESSION] Bắt đầu phiên {self._session_id} (active_order_id={self.active_order_id or 'TU_DO'})"
        )
        return snap

    def end_session(self) -> dict[str, Any]:
        """Kết thúc Phiên kiểm tra, tính tổng kết phiên, phát WebSocket và xoay trang LCD 10s."""
        with self._lock:
            stats = self._compute_session_stats_locked()
            summary = {
                **stats,
                "session_id": self._session_id or f"ses_{uuid.uuid4().hex[:8]}",
                "started_at": self._session_started_at,
                "ended_at": utc_now_iso(),
                "active_order_id": self.active_order_id,
                "entries": list(self._session_entries.values()),
            }
            self.last_session_summary = summary
            self.session_active = False
            self._clear_to_idle_locked()
            self._last_lcd_state = None
            self._last_lcd_session_active = None
            self._sync_gpio_context_locked()
            snap = self.snapshot()

        if self.lcd and hasattr(self.lcd, "start_session_summary"):
            self.lcd.start_session_summary(summary, duration_s=10.0, page_interval_s=2.5)

        self._emit("session_summary", {"summary": summary, "snapshot": snap})
        self._emit("state_change", snap)
        logger.info(
            f"[SESSION] Kết thúc phiên: {summary['items_count']} món | {summary['total_weight_g']}g | {summary['total_cost_vnd']}đ"
        )
        return {"summary": summary, "snapshot": snap}

    def toggle_session(self, order_id: str | None = None) -> dict[str, Any]:
        """Bật/tắt phiên kiểm tra (dùng cho BTN 2 ngắn và API /session/toggle)."""
        with self._lock:
            currently_active = self.session_active
        if currently_active:
            res = self.end_session()
            return {"action": "ended", "session_active": False, "session_summary": res["summary"], "snapshot": res["snapshot"]}
        snap = self.start_session(order_id=order_id)
        return {"action": "started", "session_active": True, "session_summary": None, "snapshot": snap}

    def reset_session(self) -> dict[str, Any]:
        """Reset toàn bộ phiên cân về IDLE, xóa kết quả AI và khung bounding box trên camera."""
        if self.lcd and hasattr(self.lcd, "clear_summary"):
            self.lcd.clear_summary()
        with self._lock:
            self.state = StationState.IDLE
            self.current_inspection = None
            self._session_committed = False
            self._current_load_committed = False
            self._current_load_log_id = None
            self._active_batch_order_id = None
            self._active_batch_item_id = None
            self._active_batch_class = None
            self._active_batch_weight_g = 0.0
            self._below_idle_count = 0
            self._manual_override_active = False
            self._current_session_entry_key = None
            self._manual_grace_until = 0.0
            self._last_lcd_state = None
            self._last_lcd_batch = None
            self._last_lcd_weight = -999.0
            self._last_lcd_update_ts = 0.0
            self._last_lcd_session_active = None
            self._last_lcd_progress = None
            self._lcd_hold_until = 0.0
            self.scale.station_state = self.state.value
            if hasattr(self.scale, "reset_stability"):
                self.scale.reset_stability()
            if self.camera:
                self.camera.set_overlay_detections([])
            self._sync_gpio_context_locked()
            snap = self.snapshot()
        self._emit("state_change", snap)
        return snap

    def mark_session_committed(
        self,
        *,
        weight_g: float | None = None,
        log_id: str | None = None,
        order_id: str | None = None,
        order_item_id: str | None = None,
        class_name: str | None = None,
    ) -> None:
        """Đánh dấu lượt đặt vật hiện tại đã ghi nhận vào phiếu/CSDL và khóa cứng khối lượng tới khi về IDLE."""
        with self._lock:
            self._session_committed = True
            self._current_load_committed = True
            if log_id:
                self._current_load_log_id = log_id
            if order_id:
                self._active_batch_order_id = order_id
            if order_item_id:
                self._active_batch_item_id = order_item_id
            if class_name:
                self._active_batch_class = class_name
            if weight_g is not None and float(weight_g) > 0:
                self._active_batch_weight_g = round(float(weight_g), 1)
            elif self.current_inspection is not None and self._active_batch_weight_g <= 0:
                self._active_batch_weight_g = round(float(self.current_inspection.get("weight_gram") or 0.0), 1)
            if self.current_inspection is not None:
                self.current_inspection["committed"] = True
                self.current_inspection["weight_locked"] = True
                if self.session_active:
                    self.record_session_entry(self.current_inspection)

    def reset_after_tare(self) -> dict[str, Any]:
        """Đưa ngay State Machine về IDLE sau khi người dùng bấm Tare / Về 0g và hiển thị lên LCD."""
        snap = self.reset_session()
        if self.lcd:
            self.lcd.write_lines("DA TRU BI (TARE)", "MUC CAN: 0.0g")
            with self._lock:
                self._lcd_hold_until = time.time() + 1.5
        return snap

    def _clear_to_idle_locked(self) -> None:
        """Reset sạch phiên cân & xóa bounding box khi đĩa cân trống (< idle_weight_g)."""
        self.state = StationState.IDLE
        self.current_inspection = None
        self._session_committed = False
        self._current_load_committed = False
        self._current_load_log_id = None
        self._active_batch_order_id = None
        self._active_batch_item_id = None
        self._active_batch_class = None
        self._active_batch_weight_g = 0.0
        self._below_idle_count = 0
        self._manual_override_active = False
        self._current_session_entry_key = None
        self._manual_grace_until = 0.0
        if self.camera:
            self.camera.set_overlay_detections([])

    def _run_auto_inspect(self, w: float, from_async: bool = False) -> None:
        try:
            self._execute_inspection_unlocked(weight_gram=w, workflow_mode="AUTO", from_async=from_async)
        except Exception as exc:
            logger.exception(f"[STATE] Lỗi run_inspection tự động: {exc}")
            with self._lock:
                if self.scale.read_filtered_weight() < settings.idle_weight_g:
                    self._clear_to_idle_locked()
                else:
                    self.state = StationState.CHECKOUT
            self._emit("state_change", self.snapshot())
        finally:
            self._inspection_lock.release()

    def update(self, async_inspect: bool = False) -> str:
        """Cập nhật một chu kỳ State Machine."""
        w = self.scale.read_filtered_weight()
        need_inspect = False
        cleared_to_idle = False
        with self._lock:
            prev = self.state
            active_for_auto = bool(self.session_active or self.free_mode)
            self.scale.station_state = self.state.value

            if self.state == StationState.IDLE:
                if active_for_auto and w >= settings.detect_weight_g:
                    if self.lcd and hasattr(self.lcd, "clear_summary"):
                        self.lcd.clear_summary()
                    self._below_idle_count = 0
                    self.current_inspection = None
                    self.workflow_mode = "AUTO"
                    if self.camera:
                        self.camera.set_overlay_detections([])
                    self.state = StationState.STABILIZING
                    logger.info(f"[STATE] Phát hiện khay thực phẩm ({w:.1f}g) -> STABILIZING")
                elif w < settings.idle_weight_g and self.current_inspection is not None:
                    if not self.current_inspection.get("manual_empty"):
                        self._below_idle_count += 1
                        if self._below_idle_count >= 3:
                            self._clear_to_idle_locked()
                            cleared_to_idle = True
                    else:
                        self._below_idle_count = 0
                else:
                    self._below_idle_count = 0

            elif self.state == StationState.STABILIZING:
                if w < settings.idle_weight_g:
                    self._below_idle_count += 1
                    if self._below_idle_count >= 3:
                        self._clear_to_idle_locked()
                        cleared_to_idle = True
                        logger.info("[STATE] Cân trống (3 mẫu < 8.0g) -> IDLE (đã xóa kết quả AI & bbox)")
                else:
                    self._below_idle_count = 0
                    if active_for_auto and not self._manual_override_active and not self._current_load_committed and self.scale.is_stable:
                        self.workflow_mode = "AUTO"
                        self.state = StationState.INSPECTING
                        need_inspect = True
                        logger.info(f"[STATE] Trọng lượng ổn định {w:.1f}g -> INSPECTING (Luồng 1 AUTO)")

            elif self.state == StationState.INSPECTING:
                if w < settings.idle_weight_g:
                    self._below_idle_count += 1
                    if self._below_idle_count >= 3:
                        self._clear_to_idle_locked()
                        cleared_to_idle = True
                        logger.info("[STATE] Nhấc vật khi đang INSPECTING -> IDLE")

            elif self.state == StationState.CHECKOUT:
                if w < settings.idle_weight_g:
                    self._below_idle_count += 1
                    if self._below_idle_count >= 3:
                        logger.info("[STATE] Đã nhấc thực phẩm khỏi cân (3 mẫu < 8.0g) -> IDLE (đã xóa kết quả AI & bbox)")
                        self._clear_to_idle_locked()
                        cleared_to_idle = True
                else:
                    self._below_idle_count = 0
                    insp_w = float((self.current_inspection or {}).get("weight_gram") or 0.0)
                    if self.current_inspection is not None and abs(w - insp_w) > 5.0:
                        logger.info(
                            f"[STATE] Phát hiện đổi hàng/trọng lượng lệch ±5g khi CHECKOUT ({insp_w:.1f}g -> {w:.1f}g) -> STABILIZING để quét lại"
                        )
                        self.current_inspection = None
                        self._session_committed = False
                        self._manual_override_active = False
                        self.state = StationState.STABILIZING
                        if hasattr(self.scale, "reset_stability"):
                            self.scale.reset_stability()
                        if self.camera:
                            self.camera.set_overlay_detections([])

            self.scale.station_state = self.state.value
            self._sync_gpio_context_locked()

        if need_inspect:
            acquired = self._inspection_lock.acquire(blocking=False)
            if not acquired:
                logger.info("[STATE] Bỏ qua Luồng 1 AUTO vì Luồng 2 (_inspection_lock) đang chạy.")
                need_inspect = False
            else:
                cancel_inspect = False
                with self._lock:
                    if self._manual_override_active or self._current_load_committed:
                        cancel_inspect = True
                if cancel_inspect:
                    need_inspect = False
                    self._inspection_lock.release()
                else:
                    try:
                        if self.lcd:
                            self.lcd.display_station_status(
                                StationState.INSPECTING.value,
                                w,
                                session_active=bool(self.session_active or self.free_mode),
                                order_progress=self._order_progress_label,
                                workflow_mode="AUTO",
                            )
                        self._emit("state_change", self.snapshot())
                    except Exception:
                        self._inspection_lock.release()
                        raise
                    if async_inspect:
                        threading.Thread(
                            target=self._run_auto_inspect,
                            args=(w, True),
                            name="auto-ai-inspect",
                            daemon=True,
                        ).start()
                    else:
                        self._run_auto_inspect(w, False)

        # Cập nhật LCD 16x2 real-time (ưu tiên chu trình xoay trang tổng kết phiên 10s)
        if self.lcd:
            summary_showing = (
                hasattr(self.lcd, "refresh_summary_if_active")
                and self.lcd.refresh_summary_if_active()
            )
            if not summary_showing:
                now_lcd = time.time()
                if w >= 5.0:
                    self._lcd_hold_until = 0.0
                if now_lcd >= self._lcd_hold_until or w >= 5.0:
                    insp = self.current_inspection
                    food_name = insp["nutrition"]["vietnamese_name"] if insp else None
                    kcal = insp["nutrition"]["actual"]["energy_kcal"] if insp else None
                    qual = insp["quality"]["status"] if insp else None
                    conf_val = insp.get("confidence") if insp else None
                    batch_code = insp.get("batch_code", "") if insp else ""
                    eff_session = bool(self.session_active or self.free_mode)
                    display_state = (
                        StationState.CHECKOUT.value
                        if (insp and self.state == StationState.IDLE)
                        else self.state.value
                    )
                    flash_active = hasattr(self.lcd, "is_flash_active") and self.lcd.is_flash_active()

                    state_changed = (
                        display_state != self._last_lcd_state
                        or batch_code != self._last_lcd_batch
                        or eff_session != self._last_lcd_session_active
                        or self._order_progress_label != self._last_lcd_progress
                    )
                    weight_changed = abs(w - self._last_lcd_weight) >= 1.0 and (now_lcd - self._last_lcd_update_ts) >= 0.5
                    if state_changed or weight_changed or flash_active:
                        self.lcd.display_station_status(
                            display_state,
                            w,
                            food_name=food_name,
                            kcal=kcal,
                            quality_status=qual,
                            confidence=conf_val,
                            session_active=eff_session,
                            order_progress=self._order_progress_label,
                            just_checked=False,
                            workflow_mode=self.workflow_mode,
                        )
                        self._last_lcd_state = display_state
                        self._last_lcd_batch = batch_code
                        self._last_lcd_weight = w
                        self._last_lcd_update_ts = now_lcd
                        self._last_lcd_session_active = eff_session
                        self._last_lcd_progress = self._order_progress_label

        if (self.state != prev or cleared_to_idle) and not need_inspect:
            self._emit("state_change", self.snapshot())

        return self.state.value

    def run_inspection(
        self,
        weight_gram: float | None = None,
        override_label: str | None = None,
        override_quality: str | None = None,
        workflow_mode: str = "AUTO",
    ) -> dict[str, Any]:
        """Chụp khung hình camera, chạy YOLO26n NCNN và tính toán dinh dưỡng (đồng bộ khóa _inspection_lock)."""
        wf_mode = "MANUAL_TRIGGER" if str(workflow_mode).upper() == "MANUAL_TRIGGER" else "AUTO"
        if wf_mode == "MANUAL_TRIGGER":
            with self._lock:
                self._manual_override_active = True
                if self.state != StationState.INSPECTING and float(self.scale.current_weight) >= settings.idle_weight_g:
                    self.state = StationState.INSPECTING
                    self.scale.station_state = self.state.value
        with self._inspection_lock:
            return self._execute_inspection_unlocked(
                weight_gram=weight_gram,
                override_label=override_label,
                override_quality=override_quality,
                workflow_mode=wf_mode,
            )

    def _execute_inspection_unlocked(
        self,
        weight_gram: float | None = None,
        override_label: str | None = None,
        override_quality: str | None = None,
        workflow_mode: str = "AUTO",
        from_async: bool = False,
    ) -> dict[str, Any]:
        """Thực thi nhận diện AI và ghi nhận phiếu bên trong _inspection_lock."""
        if self.lcd and hasattr(self.lcd, "clear_summary"):
            self.lcd.clear_summary()

        wf_mode = "MANUAL_TRIGGER" if str(workflow_mode).upper() == "MANUAL_TRIGGER" else "AUTO"
        w = float(weight_gram if weight_gram is not None else self.scale.read_filtered_weight())
        if wf_mode == "MANUAL_TRIGGER" and weight_gram is None and w < 5.0:
            w = float(self.scale.read_weight() if hasattr(self.scale, "read_weight") else self.scale.read_filtered_weight())

        if wf_mode == "MANUAL_TRIGGER" and w < 5.0:
            if self.camera:
                self.camera.set_overlay_detections([])
            warning_msg = f"Cân đang {w:.1f}g — hãy đặt thực phẩm lên cân trước khi nhận diện"
            nutrition = calculate_nutrition("Unknown", w)
            quality = assess_food_quality("Unknown", 0.0, [])
            quality["status"] = "WARNING"
            quality["badge_text"] = "DAT HANG LEN CAN"
            quality["recommendation"] = warning_msg
            quality["alert_level"] = "warning"
            quality["is_acceptable"] = False
            act = nutrition.get("actual", {})
            batch_code = f"LOT-{time.strftime('%Y%m%d-%H%M%S')}"
            warn_result = {
                "batch_code": batch_code,
                "timestamp": utc_now_iso(),
                "local_date": local_today_str(),
                "workflow_mode": wf_mode,
                "weight_gram": round(w, 1),
                "weight_g": round(w, 1),
                "detected_class": "Unknown",
                "ai_origin_class": "Unknown",
                "ai_origin_confidence": 0.0,
                "manual_overridden": False,
                "override_note": "",
                "food_name_en": "Unknown",
                "food_name_vi": "Chưa có hàng trên cân",
                "confidence": 0.0,
                "confidence_percent": 0.0,
                "unit_price_per_kg": 0,
                "total_price_vnd": 0,
                "calories": float(act.get("energy_kcal", 0.0)),
                "protein": float(act.get("protein_g", 0.0)),
                "lipid": float(act.get("fat_g", 0.0)),
                "carb": float(act.get("carbohydrate_g", 0.0)),
                "quality_status": "WARNING",
                "bbox": None,
                "inference_time_ms": 0,
                "fps": 0.0,
                "strategy": "weight-guard",
                "warning": warning_msg,
                "no_weight_warning": True,
                "detections": [],
                "top_candidates": [],
                "reranked": False,
                "image_url": None,
                "quality": quality,
                "nutrition": nutrition,
                "committed": False,
                "batch_adjusted": False,
                "manual_empty": True,
            }
            with self._lock:
                self.workflow_mode = wf_mode
                self.state = StationState.IDLE
                self.scale.station_state = self.state.value
                self.current_inspection = warn_result
                self._lcd_hold_until = time.time() + 2.5
                self._sync_gpio_context_locked()
            if self.lcd:
                self.lcd.write_lines("DAT HANG LEN CAN", f"KL: {w:.1f}g < 5.0g")
            if self.gpio_panel:
                self.gpio_panel.trigger_alert_led(2.0)
            self._emit("inspection_result", self.snapshot())
            return warn_result

        # Khóa cứng khối lượng đầu tiên nếu lượt cân hiện tại đã chốt (chưa nhấc về IDLE < 8.0g)
        with self._lock:
            load_locked = bool(self._current_load_committed and self._active_batch_weight_g > 0.0)
            locked_w = float(self._active_batch_weight_g)
        if load_locked:
            w = locked_w

        if wf_mode == "MANUAL_TRIGGER" and not self.session_active:
            self.start_session()

        with self._lock:
            self._lcd_hold_until = 0.0
            self.workflow_mode = wf_mode
            if wf_mode == "MANUAL_TRIGGER":
                self._manual_override_active = True
                self._manual_grace_until = time.time() + 1.5
                if self.state != StationState.INSPECTING:
                    self.state = StationState.INSPECTING
                    self.scale.station_state = self.state.value
                self._sync_gpio_context_locked()

        if wf_mode == "MANUAL_TRIGGER" and self.lcd:
            self.lcd.display_station_status(
                StationState.INSPECTING.value,
                w,
                session_active=True,
                order_progress=self._order_progress_label,
                workflow_mode="MANUAL_TRIGGER",
            )

        frame = self.camera.get_frame()

        with self._lock:
            ctx_order_id = self.active_order_id
        expected_classes: list[str] = []
        if ctx_order_id:
            ctx_order = get_procurement_order(ctx_order_id)
            if ctx_order and ctx_order.get("status") in {"PENDING", "IN_PROGRESS"}:
                expected_classes = list(
                    dict.fromkeys(
                        it["class_name"]
                        for it in ctx_order.get("items", [])
                        if it.get("status") in {"PENDING", "PARTIAL"}
                    )
                )

        if frame is None:
            prediction = {
                "detected_class": override_label or "Unknown",
                "quality_status": "WARNING",
                "confidence": 0.0,
                "inference_time_ms": 0,
                "fps": 0.0,
                "detections": [],
                "top_candidates": [],
                "strategy": "no-frame",
            }
            image_url = None
        else:
            try:
                prediction = self.detector.predict(frame, w, expected_classes=expected_classes)
            except TypeError:
                prediction = self.detector.predict(frame, w)
            annotated = prediction.pop("annotated_frame", frame)
            self.camera.set_overlay_detections(prediction.get("detections", []))
            image_url = self.camera.save_capture(annotated, prefix="inspect")
            if image_url:
                from backend.services.station_service import station_service

                station_service._cleanup_old_captures(max_files=300)

        raw_ai_class = str(prediction.get("detected_class", "Unknown"))
        raw_ai_conf = float(prediction.get("confidence", 0.0))
        detected_class = override_label or raw_ai_class
        confidence = raw_ai_conf
        if override_label:
            confidence = max(confidence, 0.99)

        quality = assess_food_quality(
            detected_class=detected_class,
            confidence=confidence,
            detections=prediction.get("detections", []),
        )
        if prediction.get("quality_note"):
            quality["badge_text"] = prediction["quality_note"]
            quality["recommendation"] = (
                f"{prediction['quality_note']} - Khớp phiếu yêu cầu ({confidence * 100:.0f}%). "
                "Vui lòng kiểm tra cảm quan và xác nhận thủ công trước khi chốt nhập."
            )
            quality["status"] = "WARNING"
            quality["alert_level"] = "warning"
            quality["is_acceptable"] = True
        if prediction.get("warning"):
            quality["badge_text"] = prediction["warning"]
            quality["recommendation"] = (
                f"{prediction['warning']}. Vui lòng cài đặt thư viện ncnn trên Raspberry Pi 4 "
                "hoặc chọn thực phẩm thủ công."
            )
            quality["alert_level"] = "warning"
        if override_quality in {"FRESH", "WARNING", "REJECTED"}:
            quality["status"] = override_quality
            quality["is_acceptable"] = override_quality != "REJECTED"

        nutrition = calculate_nutrition(detected_class, w)
        batch_code = f"LOT-{time.strftime('%Y%m%d-%H%M%S')}"
        act = nutrition.get("actual", {})
        manual_overridden = bool(override_label and override_label.strip().lower() != raw_ai_class.strip().lower())
        sam_id:str|None=None
        if frame is not None and w>=5.0:
            try:
                from backend.services.train_service import train_svc
                q_src="STATION_OVERRIDE" if manual_overridden else "STATION_AUTO"
                Sam=train_svc.queue_raw(frame,raw_ai_class,raw_ai_conf,detected_class,src=q_src,note=f"KL {w:.1f}g")
                if Sam:sam_id=Sam["id"]
            except Exception:pass
        override_note = (
            f"Thủ công xác nhận (AI gốc: {raw_ai_class} {round(raw_ai_conf * 100):.0f}%)"
            if manual_overridden
            else ""
        )

        inspection_result = {
            "batch_code": batch_code,
            "sample_id":sam_id,
            "timestamp": utc_now_iso(),
            "local_date": local_today_str(),
            "workflow_mode": wf_mode,
            "weight_gram": round(w, 1),
            "weight_g": round(w, 1),
            "detected_class": detected_class,
            "ai_origin_class": raw_ai_class,
            "ai_origin_confidence": round(raw_ai_conf, 3),
            "manual_overridden": manual_overridden,
            "override_note": override_note,
            "food_name_en": nutrition.get("class_name", detected_class),
            "food_name_vi": nutrition.get("vietnamese_name", detected_class),
            "confidence": round(confidence, 3),
            "confidence_percent": round(confidence * 100.0, 1),
            "unit_price_per_kg": int(nutrition.get("unit_price_per_kg", 0)),
            "total_price_vnd": int(nutrition.get("total_price_vnd", 0)),
            "calories": float(act.get("energy_kcal", 0.0)),
            "protein": float(act.get("protein_g", 0.0)),
            "lipid": float(act.get("fat_g", 0.0)),
            "carb": float(act.get("carbohydrate_g", 0.0)),
            "quality_status": quality.get("status", "FRESH"),
            "bbox": prediction.get("bbox"),
            "inference_time_ms": int(prediction.get("inference_time_ms", 0)),
            "fps": float(prediction.get("fps", 0.0)),
            "strategy": prediction.get("strategy", "ncnn"),
            "warning": prediction.get("warning"),
            "detections": prediction.get("detections", []),
            "top_candidates": prediction.get("top_candidates", []),
            "reranked": bool(prediction.get("reranked", False)),
            "image_url": image_url,
            "quality": quality,
            "nutrition": nutrition,
            "committed": False,
            "batch_adjusted": False,
            "weight_locked": load_locked,
            "manual_empty": bool(weight_gram is None and w < settings.idle_weight_g),
        }

        with self._lock:
            if from_async and self.state != StationState.INSPECTING:
                if self.camera:
                    self.camera.set_overlay_detections([])
                return inspection_result
            self.current_inspection = inspection_result
            if w >= settings.idle_weight_g:
                self.state = StationState.CHECKOUT
            else:
                self.state = StationState.IDLE
            self.scale.station_state = self.state.value
            target_order_id = self.active_order_id
            already_committed_in_session = self._session_committed
            batch_accumulated = self._current_load_committed
            active_batch_log_id = self._current_load_log_id
            active_batch_order_id = self._active_batch_order_id
            active_batch_item_id = self._active_batch_item_id
            active_batch_class = self._active_batch_class
            active_batch_weight_g = self._active_batch_weight_g

        # Khóa cứng khối lượng đã chốt của lượt đặt hàng hiện tại cho tới khi cân về IDLE (< 8.0g):
        # tuyệt đối không cộng thêm hoặc trừ bớt delta_gram; nếu ghi đè nhãn khác thì chỉ cập nhật nhãn trên intake_logs.
        auto_checked = False
        just_checked_new = False
        updated_order_data: dict[str, Any] | None = None
        min_w_for_auto = 5.0 if wf_mode == "MANUAL_TRIGGER" else settings.detect_weight_g
        allowed_auto_qualities = {"FRESH", "WARNING"} if wf_mode == "MANUAL_TRIGGER" else {"FRESH"}
        valid_detected_food = nutrition["class_name"].strip().lower() != "unknown"
        same_active_class = bool(
            active_batch_class and active_batch_class.lower() == nutrition["class_name"].lower()
        )
        if batch_accumulated:
            if (
                valid_detected_food
                and override_label is not None
                and not same_active_class
                and active_batch_log_id
            ):
                try:
                    updated_log = update_intake_log_label(
                        log_id=active_batch_log_id,
                        class_name=nutrition["class_name"],
                        food_name_vi=nutrition.get("vietnamese_name", detected_class),
                        food_group=nutrition.get("food_group", "Khác"),
                        edible_gram=float(nutrition.get("edible_gram", 0.0)),
                        nutrition_actual=act,
                        total_price_vnd=int(nutrition.get("total_price_vnd", 0)),
                        quality_status=quality.get("status", "FRESH"),
                        override_note=override_note or f"Thủ công xác nhận ({nutrition.get('vietnamese_name', detected_class)})",
                    )
                    with self._lock:
                        self._active_batch_class = nutrition["class_name"]
                        if (
                            updated_log is not None
                            and self.last_committed_receipt is not None
                            and self.last_committed_receipt.get("id") == active_batch_log_id
                        ):
                            self.last_committed_receipt = updated_log
                except Exception as exc:
                    logger.warning(f"[STATE] Lỗi cập nhật nhãn trên intake_logs: {exc}")
            inspection_result["committed"] = True
            inspection_result["batch_adjusted"] = False
            inspection_result["weight_locked"] = True
            auto_checked = True
        elif (
            target_order_id
            and valid_detected_food
            and w >= min_w_for_auto
            and quality.get("status") in allowed_auto_qualities
            and not already_committed_in_session
        ):
            from backend.services.station_service import station_service

            order = get_procurement_order(target_order_id)
            if order and order.get("status") in {"PENDING", "IN_PROGRESS"}:
                matched_item = next(
                    (
                        it
                        for it in order["items"]
                        if it["status"] != "COMPLETED"
                        and (
                            it["status"] in {"PENDING", "PARTIAL"}
                            or float(it.get("actual_gram") or 0.0) < float(it.get("min_acceptable_gram") or 0.0)
                        )
                        and it["class_name"].lower() == nutrition["class_name"].lower()
                    ),
                    None,
                )
                if matched_item is not None:
                    try:
                        commit_res = station_service.commit_current_inspection(
                            order_id=target_order_id,
                            order_item_id=matched_item["id"],
                            confirmed_by="Trạm cân AI (Tự động đối chiếu)",
                            note="Tự động đối chiếu & cộng dồn tại trạm",
                            accumulate=True,
                            allow_partial=True,
                        )
                        auto_checked = True
                        just_checked_new = True
                        updated_order_data = commit_res.get("order")
                        with self._lock:
                            self._session_committed = True
                            self._current_load_committed = True
                            self._current_load_log_id = (commit_res.get("receipt") or {}).get("id")
                            self._active_batch_order_id = target_order_id
                            self._active_batch_item_id = matched_item["id"]
                            self._active_batch_class = nutrition["class_name"]
                            self._active_batch_weight_g = round(w, 1)
                    except Exception as exc:
                        logger.warning(f"[STATE] Auto đối chiếu bỏ qua: {exc}")

        if (
            (not batch_accumulated)
            and (not already_committed_in_session)
            and not auto_checked
            and valid_detected_food
            and (self.auto_commit or self.free_mode)
            and w >= settings.idle_weight_g
            and quality.get("status") in allowed_auto_qualities
        ):
            from backend.services.station_service import station_service

            commit_res = station_service.commit_current_inspection(note="Tự động lưu khi cân ổn định", accumulate=False)
            just_checked_new = True
            with self._lock:
                self._session_committed = True
                self._current_load_committed = True
                self._current_load_log_id = (commit_res.get("receipt") or {}).get("id")
                self._active_batch_class = nutrition["class_name"]
                self._active_batch_weight_g = round(w, 1)

        if updated_order_data is not None:
            self.refresh_order_progress(updated_order_data)
        elif target_order_id:
            self.refresh_order_progress()

        self.record_session_entry(inspection_result)

        # Điều khiển 3 đèn LED theo kết quả kiểm định
        q_final = quality.get("status", "FRESH")
        if self.gpio_panel is not None:
            with self._lock:
                self._sync_gpio_context_locked()
            if q_final == "REJECTED":
                self.gpio_panel.trigger_alert_led(2.0)
            elif q_final == "WARNING" and not (just_checked_new or auto_checked or inspection_result.get("committed")):
                self.gpio_panel.trigger_alert_led(2.0)
            elif q_final in {"FRESH", "WARNING"} and (
                just_checked_new or auto_checked or inspection_result.get("committed") or not target_order_id
            ):
                self.gpio_panel.trigger_success_led(2.0)

        # Cập nhật LCD ngay với tên món rút gọn + độ tin cậy + trạng thái tích xanh
        if self.lcd:
            eff_session = bool(self.session_active or self.free_mode or wf_mode == "MANUAL_TRIGGER")
            self.lcd.display_station_status(
                StationState.CHECKOUT.value,
                w,
                food_name=nutrition.get("vietnamese_name"),
                kcal=act.get("energy_kcal"),
                quality_status=q_final,
                confidence=confidence,
                session_active=eff_session,
                order_progress=self._order_progress_label,
                just_checked=just_checked_new,
                workflow_mode=wf_mode,
            )
            self._last_lcd_state = StationState.CHECKOUT.value
            self._last_lcd_batch = batch_code
            self._last_lcd_weight = w
            self._last_lcd_update_ts = time.time()
            self._last_lcd_session_active = bool(self.session_active or self.free_mode)
            self._last_lcd_progress = self._order_progress_label

        self._emit("inspection_result", self.snapshot())
        return inspection_result

    def override_current_food(self, class_name: str, weight_gram: float | None = None) -> dict[str, Any] | None:
        """Cho phép chọn lại tên thực phẩm cho lượt cân hiện tại; giữ cứng weight_gram nếu lượt cân đã chốt."""
        with self._lock:
            has_insp = self.current_inspection is not None
            load_locked = bool(self._current_load_committed and self._active_batch_weight_g > 0.0)
            w = float(
                self._active_batch_weight_g
                if load_locked
                else (weight_gram if weight_gram is not None else self.scale.current_weight)
            )
            if not has_insp:
                pass
            else:
                orig_cls = self.current_inspection.get("ai_origin_class") or self.current_inspection.get("detected_class", "Unknown")
                orig_conf = float(self.current_inspection.get("ai_origin_confidence") or self.current_inspection.get("confidence", 0.0))
                nutrition = calculate_nutrition(class_name, w)
                quality = assess_food_quality(class_name, 1.0, [])
                act = nutrition.get("actual", {})
                override_note = f"Thủ công xác nhận (AI gốc: {orig_cls} {round(orig_conf * 100):.0f}%)"
                self.current_inspection["ai_origin_class"] = orig_cls
                self.current_inspection["ai_origin_confidence"] = round(orig_conf, 3)
                self.current_inspection["manual_overridden"] = True
                self.current_inspection["override_note"] = override_note
                self.current_inspection["detected_class"] = class_name
                self.current_inspection["food_name_en"] = nutrition.get("class_name", class_name)
                self.current_inspection["food_name_vi"] = nutrition.get("vietnamese_name", class_name)
                self.current_inspection["confidence"] = 1.0
                self.current_inspection["confidence_percent"] = 100.0
                self.current_inspection["weight_gram"] = round(w, 1)
                self.current_inspection["weight_g"] = round(w, 1)
                self.current_inspection["unit_price_per_kg"] = int(nutrition.get("unit_price_per_kg", 0))
                self.current_inspection["total_price_vnd"] = int(nutrition.get("total_price_vnd", 0))
                self.current_inspection["calories"] = float(act.get("energy_kcal", 0.0))
                self.current_inspection["protein"] = float(act.get("protein_g", 0.0))
                self.current_inspection["lipid"] = float(act.get("fat_g", 0.0))
                self.current_inspection["carb"] = float(act.get("carbohydrate_g", 0.0))
                self.current_inspection["quality_status"] = quality.get("status", "FRESH")
                self.current_inspection["nutrition"] = nutrition
                self.current_inspection["quality"] = quality
                self.current_inspection["committed"] = bool(load_locked)
                self.current_inspection["weight_locked"] = bool(load_locked)
                locked_log_id = self._current_load_log_id if load_locked else None
                sam_id=self.current_inspection.get("sample_id")
                if sam_id:
                    try:
                        from backend.database.crud import upd_ai_sam
                        upd_ai_sam(sam_id,lbl_cls=nutrition.get("class_name",class_name),st="PENDING",src="STATION_OVERRIDE",note=override_note)
                    except Exception:pass
                if load_locked:
                    self._active_batch_class = nutrition.get("class_name", class_name)
                self.record_session_entry(self.current_inspection)
                result_insp = self.current_inspection

        if not has_insp:
            return self.run_inspection(
                weight_gram=w,
                override_label=class_name,
                override_quality="FRESH",
                workflow_mode="MANUAL_TRIGGER",
            )

        if load_locked and locked_log_id:
            updated_log = update_intake_log_label(
                log_id=locked_log_id,
                class_name=nutrition.get("class_name", class_name),
                food_name_vi=nutrition.get("vietnamese_name", class_name),
                food_group=nutrition.get("food_group", "Khác"),
                edible_gram=float(nutrition.get("edible_gram", 0.0)),
                nutrition_actual=act,
                total_price_vnd=int(nutrition.get("total_price_vnd", 0)),
                quality_status=quality.get("status", "FRESH"),
                override_note=override_note,
            )
            if updated_log is not None and self.last_committed_receipt and self.last_committed_receipt.get("id") == locked_log_id:
                self.last_committed_receipt = updated_log

        snap = self.snapshot()
        self._emit("inspection_result", snap)
        return result_insp
