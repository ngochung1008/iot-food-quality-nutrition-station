from __future__ import annotations
import os
import sys
from pathlib import Path

os.environ["MOCK_HARDWARE"]="True"
ROOT=Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:sys.path.insert(0,str(ROOT))

from fastapi.testclient import TestClient
from ai_engine.detector import _pack_prediction, evaluate_quality
from backend.core.constants import CONFIDENCE_HIGH_THRESHOLD, QualityStatus
from backend.main import app
from backend.services.quality_service import assess_food_quality
from backend.services.station_service import station_service

def _login(cli:TestClient,usr:str,pwd:str)->dict[str,str]:
	r=cli.post("/api/auth/login",json={"username":usr,"password":pwd})
	assert r.status_code==200,r.text
	return {"Authorization":f"Bearer {r.json()['access_token']}"}

def test_warning_below_50_and_auto_accumulate_above_50():
	assert CONFIDENCE_HIGH_THRESHOLD==0.50
	assert evaluate_quality("Tomato",0.49)==QualityStatus.WARNING.value
	assert assess_food_quality("Tomato",0.49)["status"]==QualityStatus.WARNING.value
	assert evaluate_quality("Tomato",0.51)==QualityStatus.FRESH.value
	assert assess_food_quality("Tomato",0.51)["status"]==QualityStatus.FRESH.value

	with TestClient(app) as cli:
		chef_hdr=_login(cli,"chef","chef123")
		recv_hdr=_login(cli,"receiver","receiver123")
		Dishes=cli.get("/api/kitchen/dishes",headers=chef_hdr).json()
		fish_dish=next(d for d in Dishes if any(i["class_name"]=="Fish" for i in d["ingredients"]))
		r_ord=cli.post("/api/kitchen/orders",headers=chef_hdr,json={"title":"Test Threshold 50%","meal_date":"2026-12-08","meal_shift":"Bữa trưa","servings":1,"dish_ids":[fish_dish["id"]],"tolerance_percent":5.0})
		assert r_ord.status_code==200,r_ord.text
		Ord=r_ord.json()
		oid=Ord["id"]
		fish_it=next(i for i in Ord["items"] if i["class_name"]=="Fish")

		class _FixedConfDet:
			def __init__(self,cf:float)->None:self._cf=cf
			def predict(self,img,weight_gram=0.0,expected_classes=None):
				return _pack_prediction([{"class_id":27,"label":"Fish","confidence":self._cf,"box":{"x1":50,"y1":50,"x2":250,"y2":250},"top_candidates":[{"class_id":27,"label":"Fish","confidence":self._cf}]}],frame=img,inference_time_ms=10,strategy="ncnn",weight_gram=weight_gram,expected_classes=None,conf_threshold=0.35)

		orig_det=station_service.state_machine.detector
		try:
			cli.post("/api/station/reset",headers=recv_hdr,json={"reset_order":False})
			cli.post("/api/station/active-order",headers=recv_hdr,json={"order_id":oid})

			station_service.state_machine.detector=_FixedConfDet(0.49)
			cli.post("/api/station/simulate/weight",headers=recv_hdr,json={"weight_gram":120.0})
			r_low=cli.post("/api/station/inspect",headers=recv_hdr,json={"workflow_mode":"AUTO"})
			assert r_low.status_code==200,r_low.text
			ins_low=r_low.json()["inspection"]
			assert ins_low["detected_class"]=="Fish"
			assert ins_low["quality_status"]=="WARNING"
			assert ins_low["committed"] is False
			ord_low=cli.get(f"/api/kitchen/orders/{oid}",headers=recv_hdr).json()
			it_low=next(i for i in ord_low["items"] if i["id"]==fish_it["id"])
			assert float(it_low.get("actual_gram") or 0.0)==0.0

			cli.post("/api/station/reset",headers=recv_hdr,json={"reset_order":False})
			station_service.state_machine.detector=_FixedConfDet(0.51)
			cli.post("/api/station/simulate/weight",headers=recv_hdr,json={"weight_gram":120.0})
			r_ok=cli.post("/api/station/inspect",headers=recv_hdr,json={"workflow_mode":"AUTO"})
			assert r_ok.status_code==200,r_ok.text
			ins_ok=r_ok.json()["inspection"]
			assert ins_ok["detected_class"]=="Fish"
			assert ins_ok["quality_status"]=="FRESH"
			assert ins_ok["committed"] is True
			ord_ok=cli.get(f"/api/kitchen/orders/{oid}",headers=recv_hdr).json()
			it_ok=next(i for i in ord_ok["items"] if i["id"]==fish_it["id"])
			assert float(it_ok.get("actual_gram") or 0.0)==120.0
			if it_ok.get("log_id"):cli.delete(f"/api/logs/{it_ok['log_id']}",headers=chef_hdr)
			cli.delete(f"/api/kitchen/orders/{oid}",headers=chef_hdr)
		finally:
			station_service.state_machine.detector=orig_det
