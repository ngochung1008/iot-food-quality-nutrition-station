"""Endpoints vận hành trạm cân: Trạng thái, Tare, Nhận diện AI, Chốt phiếu & Giả lập Mock."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend.api.deps import (
    require_admin,
    require_receiver,
    require_station_viewer,
    verify_admin_pin,
)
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


@router.get("/state", dependencies=[Depends(require_station_viewer)])
def get_station_state():
    """Trả về trạng thái thời gian thực hiện tại của trạm cân (RECEIVER & ADMIN phần cứng)."""
    return station_service.state_machine.snapshot()


@router.post("/tare", dependencies=[Depends(require_station_viewer)])
def tare_scale():
    """Trừ bì (Tare) đưa bàn cân về 0.0g (RECEIVER trừ bì rổ đựng & ADMIN test phần cứng)."""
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


@router.post("/calibrate", dependencies=[Depends(require_admin), Depends(verify_admin_pin)])
def calibrate_station_alias():
    """Điểm cuối tương thích cho kiểm thử/hiệu chuẩn cân tại trạm (Chỉ ADMIN)."""
    ok = station_service.scale.tare(samples=21)
    if not ok:
        raise HTTPException(status_code=503, detail=station_service.scale.last_error or "Tare hiệu chuẩn thất bại.")
    return {
        "ok": True,
        "offset": round(station_service.scale.offset, 1),
        "scale_ratio": round(station_service.scale.scale_ratio, 4),
    }


@router.post("/reset", dependencies=[Depends(require_receiver)])
def reset_station_session(body: ResetSessionRequest | None = None):
    """Reset phiên cân hiện tại về IDLE, xóa bbox & kết quả AI (Chỉ RECEIVER; reset phiếu do CHEF thực hiện)."""
    req = body or ResetSessionRequest()
    if req.reset_order:
        raise HTTPException(
            status_code=403,
            detail="Chỉ Đầu bếp trưởng (CHEF) mới có quyền reset tiến độ phiếu nguyên liệu.",
        )
    snap = station_service.state_machine.reset_session()
    return {"ok": True, "snapshot": snap, "order": None}


@router.post("/inspect", dependencies=[Depends(require_receiver)])
def trigger_inspection(body: InspectRequest | None = None):
    """Kích hoạt chụp ảnh & chạy suy luận AI YOLO26n ngay lập tức (Chỉ RECEIVER)."""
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


@router.post("/session/start", dependencies=[Depends(require_receiver)])
def start_station_session(body: SessionStartRequest | None = None):
    """Bắt đầu Phiên kiểm tra (Chỉ RECEIVER)."""
    req = body or SessionStartRequest()
    snap = station_service.state_machine.start_session(order_id=req.order_id)
    return {
        "ok": True,
        "session_active": snap["session_active"],
        "active_order_id": snap["active_order_id"],
        "session_stats": snap["session_stats"],
        "snapshot": snap,
    }


@router.post("/session/end", dependencies=[Depends(require_receiver)])
def end_station_session():
    """Kết thúc Phiên kiểm tra & Tổng kết (Chỉ RECEIVER)."""
    res = station_service.state_machine.end_session()
    return {
        "ok": True,
        "session_active": False,
        "session_summary": res["summary"],
        "snapshot": res["snapshot"],
    }


@router.post("/session/toggle", dependencies=[Depends(require_receiver)])
def toggle_station_session(body: SessionStartRequest | None = None):
    """Đảo trạng thái Bắt đầu / Kết thúc & Tổng kết phiên (Chỉ RECEIVER)."""
    req = body or SessionStartRequest()
    res = station_service.state_machine.toggle_session(order_id=req.order_id)
    return {"ok": True, **res}


@router.post("/free-mode", dependencies=[Depends(require_receiver)])
def toggle_free_mode(body: FreeModeRequest):
    """Bật/tắt chế độ tự do tại quầy (Chỉ RECEIVER)."""
    snap = station_service.state_machine.set_free_mode(body.enabled)
    return {"ok": True, "free_mode": snap["free_mode"], "snapshot": snap}


@router.post("/commit", dependencies=[Depends(require_receiver)])
def commit_receipt(body: CommitRequest | None = None):
    """Chốt đơn / Lưu phiếu kiểm định dinh dưỡng vào SQLite (Chỉ RECEIVER)."""
    req = body or CommitRequest()
    return station_service.commit_current_inspection(
        override_class=req.override_class,
        quality_override=req.quality_override,
        note=req.note,
        confirmed_by=req.confirmed_by,
    )


@router.post("/reject", dependencies=[Depends(require_receiver)])
def reject_goods(body: RejectRequest):
    """Từ chối lô hàng không đạt cảm quan, lưu bản ghi REJECTED (Chỉ RECEIVER)."""
    try:
        return station_service.reject_current_inspection(
            reason=body.reason,
            note=body.note,
            confirmed_by=body.confirmed_by,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/override-food", dependencies=[Depends(require_receiver)])
def override_food(body: OverrideFoodRequest):
    """Chọn lại loại thực phẩm khi AI nhận nhầm tại trạm (Chỉ RECEIVER)."""
    insp = station_service.state_machine.override_current_food(body.class_name)
    if settings.mock_hardware and station_service.camera:
        station_service.camera.set_mock_scene(food_label=body.class_name)
    return {"ok": True, "inspection": insp}


@router.post("/auto-commit", dependencies=[Depends(require_receiver)])
def toggle_auto_commit(body: AutoCommitRequest):
    """Bật/tắt tự động lưu phiếu ngay khi cân ổn định (Chỉ RECEIVER)."""
    enabled = station_service.state_machine.set_auto_commit(body.enabled)
    return {"ok": True, "auto_commit": enabled}


@router.post("/active-order", dependencies=[Depends(require_receiver)])
def set_active_order(body: ActiveOrderRequest):
    """Chọn Phiếu Yêu Cầu Nguyên Liệu đang tiếp nhận tại trạm (Chỉ RECEIVER)."""
    active_id = station_service.state_machine.set_active_order(body.order_id)
    return {"ok": True, "active_order_id": active_id}


@router.post("/simulate/weight", dependencies=[Depends(require_station_viewer)])
def simulate_weight(body: SimulateWeightRequest):
    """Giả lập trọng lượng trên bàn cân khi MOCK_HARDWARE=True (RECEIVER & ADMIN)."""
    if not settings.mock_hardware:
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ giả lập khi MOCK_HARDWARE=True.")
    station_service.scale.set_simulated_weight(body.weight_gram)
    station_service.camera.set_mock_scene(weight_g=body.weight_gram)
    return {"ok": True, "weight_gram": body.weight_gram}


@router.post("/simulate/ai", dependencies=[Depends(require_station_viewer)])
def simulate_ai(body: SimulateAIRequest):
    """Giả lập loại thực phẩm và chất lượng tươi/hỏng khi MOCK_HARDWARE=True (RECEIVER & ADMIN)."""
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


@router.post("/simulate/button", dependencies=[Depends(require_station_viewer)])
def simulate_hardware_button(body: SimulateButtonRequest):
    """Giả lập nhấn 3 nút bấm vật lý (BTN_SESSION, BTN_INSPECT, BTN_POWER) khi MOCK_HARDWARE=True (RECEIVER & ADMIN)."""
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
