"""Endpoints vận hành trạm cân: Trạng thái, Tare, Nhận diện AI, Chốt phiếu & Giả lập Mock."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from backend.core.config import settings
from backend.services.station_service import station_service

router = APIRouter(prefix="/api/station", tags=["Station"])


class InspectRequest(BaseModel):
    override_label: str | None = None
    override_quality: str | None = None
    workflow_mode: str = "MANUAL_TRIGGER"


class CommitRequest(BaseModel):
    override_class: str | None = None
    quality_override: str | None = None
    note: str = ""
    confirmed_by: str = "Nhân viên bếp"


class RejectRequest(BaseModel):
    reason: str = Field(..., min_length=2, max_length=200)
    note: str = ""
    confirmed_by: str = "Nhân viên bếp"


class OverrideFoodRequest(BaseModel):
    class_name: str = Field(..., min_length=1)


class AutoCommitRequest(BaseModel):
    enabled: bool


class ActiveOrderRequest(BaseModel):
    order_id: str | None = None


class SimulateWeightRequest(BaseModel):
    weight_gram: float = Field(..., ge=0.0, le=50000.0)


class SimulateAIRequest(BaseModel):
    label: str | None = None
    quality: str | None = None


class ResetSessionRequest(BaseModel):
    reset_order: bool = False
    order_id: str | None = None


class SessionStartRequest(BaseModel):
    order_id: str | None = None


class FreeModeRequest(BaseModel):
    enabled: bool


class SimulateButtonRequest(BaseModel):
    button: str = Field(..., min_length=2, max_length=32)
    hold_seconds: float = Field(0.0, ge=0.0, le=15.0)


@router.get("/state")
def get_station_state():
    """Trả về trạng thái thời gian thực hiện tại của trạm cân."""
    return station_service.state_machine.snapshot()


@router.post("/tare")
def tare_scale():
    """Trừ bì (Tare) đưa bàn cân (kèm nắp/khay) về 0.0g và reset trạng thái về IDLE ngay lập tức."""
    ok = station_service.scale.tare(samples=21)
    if not ok:
        raise HTTPException(status_code=503, detail=station_service.scale.last_error or "Tare thất bại.")
    snap = station_service.state_machine.reset_after_tare()
    return {
        "ok": True,
        "weight_gram": float(station_service.scale.current_weight),
        "scale_online": station_service.scale.scale_online,
        "snapshot": snap,
    }


@router.post("/reset")
def reset_station_session(body: ResetSessionRequest | None = None):
    """Reset toàn bộ phiên cân về IDLE, xóa bounding box + kết quả AI cũ (tùy chọn reset phiếu đang chọn)."""
    req = body or ResetSessionRequest()
    snap = station_service.state_machine.reset_session()
    updated_order = None
    if req.reset_order:
        from backend.database.crud import reset_procurement_order

        target_order_id = req.order_id or station_service.state_machine.active_order_id
        if target_order_id:
            updated_order = reset_procurement_order(target_order_id)
            if updated_order:
                station_service._on_station_event("order_updated", {"order": updated_order})
    return {"ok": True, "snapshot": snap, "order": updated_order}


@router.post("/inspect")
def trigger_inspection(body: InspectRequest | None = None):
    """Kích hoạt chụp ảnh & chạy suy luận AI YOLO26n ngay lập tức (mặc định Luồng 2 - Chủ động)."""
    req = body or InspectRequest()
    wf_mode = "AUTO" if str(req.workflow_mode).upper() == "AUTO" else "MANUAL_TRIGGER"
    result = station_service.state_machine.run_inspection(
        override_label=req.override_label,
        override_quality=req.override_quality,
        workflow_mode=wf_mode,
    )
    return {
        "ok": not bool(result.get("no_weight_warning")),
        "warning": result.get("warning"),
        "inspection": result,
        "snapshot": station_service.state_machine.snapshot(),
    }


@router.post("/session/start")
def start_station_session(body: SessionStartRequest | None = None):
    """Bắt đầu Phiên kiểm tra (tự động chọn phiếu PENDING/IN_PROGRESS gần nhất hoặc phiên tự do)."""
    req = body or SessionStartRequest()
    snap = station_service.state_machine.start_session(order_id=req.order_id)
    return {
        "ok": True,
        "session_active": snap["session_active"],
        "active_order_id": snap["active_order_id"],
        "session_stats": snap["session_stats"],
        "snapshot": snap,
    }


@router.post("/session/end")
def end_station_session():
    """Kết thúc Phiên kiểm tra, tính tổng kết phiên, phát WebSocket và hiển thị LCD 16x2."""
    res = station_service.state_machine.end_session()
    return {
        "ok": True,
        "session_active": False,
        "session_summary": res["summary"],
        "snapshot": res["snapshot"],
    }


@router.post("/session/toggle")
def toggle_station_session(body: SessionStartRequest | None = None):
    """Đảo trạng thái Bắt đầu / Kết thúc & Tổng kết phiên (tương đương nhấn BTN 2)."""
    req = body or SessionStartRequest()
    res = station_service.state_machine.toggle_session(order_id=req.order_id)
    return {"ok": True, **res}


@router.post("/free-mode")
def toggle_free_mode(body: FreeModeRequest):
    """Bật/tắt chế độ tự do trên Web (cho phép cân AI tự động không cần mở phiên theo phiếu)."""
    snap = station_service.state_machine.set_free_mode(body.enabled)
    return {"ok": True, "free_mode": snap["free_mode"], "snapshot": snap}


@router.post("/commit")
def commit_receipt(body: CommitRequest | None = None):
    """Chốt đơn / Lưu phiếu kiểm định dinh dưỡng vào SQLite."""
    req = body or CommitRequest()
    return station_service.commit_current_inspection(
        override_class=req.override_class,
        quality_override=req.quality_override,
        note=req.note,
        confirmed_by=req.confirmed_by,
    )


@router.post("/reject")
def reject_goods(body: RejectRequest):
    """Từ chối lô hàng không đạt cảm quan, lưu bản ghi REJECTED (không cộng vào phiếu nhập kho)."""
    try:
        return station_service.reject_current_inspection(
            reason=body.reason,
            note=body.note,
            confirmed_by=body.confirmed_by,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/override-food")
def override_food(body: OverrideFoodRequest):
    """Cho phép đầu bếp chọn lại loại thực phẩm và tính lại dinh dưỡng theo trọng lượng đang cân."""
    insp = station_service.state_machine.override_current_food(body.class_name)
    if settings.mock_hardware and station_service.camera:
        station_service.camera.set_mock_scene(food_label=body.class_name)
    return {"ok": True, "inspection": insp}


@router.post("/auto-commit")
def toggle_auto_commit(body: AutoCommitRequest):
    """Bật/tắt tự động lưu phiếu ngay khi cân ổn định."""
    enabled = station_service.state_machine.set_auto_commit(body.enabled)
    return {"ok": True, "auto_commit": enabled}


@router.post("/active-order")
def set_active_order(body: ActiveOrderRequest):
    """Chọn Phiếu Yêu Cầu Nguyên Liệu đang tiếp nhận tại trạm để tự động tích xanh."""
    active_id = station_service.state_machine.set_active_order(body.order_id)
    return {"ok": True, "active_order_id": active_id}


@router.post("/simulate/weight")
def simulate_weight(body: SimulateWeightRequest):
    """Giả lập trọng lượng trên bàn cân khi MOCK_HARDWARE=True."""
    if not settings.mock_hardware:
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ giả lập khi MOCK_HARDWARE=True.")
    station_service.scale.set_simulated_weight(body.weight_gram)
    station_service.camera.set_mock_scene(weight_g=body.weight_gram)
    return {"ok": True, "weight_gram": body.weight_gram}


@router.post("/simulate/ai")
def simulate_ai(body: SimulateAIRequest):
    """Giả lập loại thực phẩm và chất lượng tươi/hỏng khi MOCK_HARDWARE=True."""
    if not settings.mock_hardware:
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ giả lập khi MOCK_HARDWARE=True.")
    if hasattr(station_service.detector, "force_next"):
        station_service.detector.force_next(label=body.label, quality=body.quality)
    is_rotten = (body.quality or "").upper() == "REJECTED"
    station_service.camera.set_mock_scene(
        food_label=body.label,
        is_rotten=is_rotten if body.quality else None,
    )
    return {"ok": True, "label": body.label, "quality": body.quality}


@router.post("/simulate/button")
def simulate_hardware_button(body: SimulateButtonRequest):
    """Giả lập nhấn 3 nút bấm vật lý (BTN_SESSION, BTN_INSPECT, BTN_POWER) khi MOCK_HARDWARE=True."""
    if not settings.mock_hardware:
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ giả lập nút bấm khi MOCK_HARDWARE=True.")
    try:
        res = station_service.simulate_button(body.button, hold_seconds=body.hold_seconds)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        **res,
        "snapshot": station_service.state_machine.snapshot(),
    }
