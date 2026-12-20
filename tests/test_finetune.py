from __future__ import annotations
import json
import os
import sys
import time
from pathlib import Path
import cv2
import numpy as np
os.environ["MOCK_HARDWARE"]="True"
ROOT_DIR=Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:sys.path.insert(0,str(ROOT_DIR))
from fastapi.testclient import TestClient
from ai_engine.detector import get_cls_cnt,read_head
from backend.core.config import settings
from backend.main import app
from backend.services.nutrition_service import calculate_nutrition
from backend.services.station_service import station_service
from backend.services.train_service import train_svc
def _lgn(cli:TestClient,usr:str,pwd:str)->dict[str,str]:
	r=cli.post("/api/auth/login",json={"username":usr,"password":pwd})
	assert r.status_code==200,r.text
	return {"Authorization":f"Bearer {r.json()['access_token']}"}
def _mk_tofu()->bytes:
	Img=np.full((240,320,3),(195,205,215),dtype=np.uint8)
	cv2.rectangle(Img,(85,60),(235,185),(245,248,250),-1)
	cv2.rectangle(Img,(85,60),(235,185),(210,215,220),2)
	ok,Buf=cv2.imencode(".jpg",Img)
	assert ok
	return Buf.tobytes()
def test_ai_new_class_oneshot_train_and_rollback():
	W0,b0=read_head(num_cls=64)
	Created_sam:list[str]=[]
	Created_ver:list[str]=[]
	tofu_food_id:int|None=None
	try:
		with TestClient(app) as cli:
			adm_hdr=_lgn(cli,"admin","admin123")
			chf_hdr=_lgn(cli,"chef","chef123")
			rcv_hdr=_lgn(cli,"receiver","receiver123")
			for hdr in (chf_hdr,rcv_hdr):
				assert cli.get("/api/ai/overview",headers=hdr).status_code==403
				assert cli.get("/api/ai/classes",headers=hdr).status_code==403
				assert cli.post("/api/ai/classes",headers=hdr,json={"class_name":"Tofu"}).status_code==403
				assert cli.post("/api/ai/train",headers=hdr,json={"epochs":2}).status_code==403
			assert cli.delete("/api/ai/classes/1",headers=adm_hdr).status_code==400
			r_cls=cli.post("/api/ai/classes",headers=adm_hdr,json={"class_name":"Tofu","vietnamese_name":"Đậu phụ"})
			assert r_cls.status_code==200,r_cls.text
			tofu_food_id=int(r_cls.json()["food"]["id"])
			assert r_cls.json()["food"]["is_custom"] is True
			assert cli.post("/api/ai/classes",headers=adm_hdr,json={"class_name":"Tofu"}).status_code==400
			nut=calculate_nutrition("Tofu",250.0)
			assert nut["matched"] is True and nut["vietnamese_name"]=="Đậu phụ"
			tofu_byt=_mk_tofu()
			r_up=cli.post(
				"/api/ai/samples/upload",
				headers=adm_hdr,
				data={"label_class":"Tofu"},
				files=[("files",("tofu1.jpg",tofu_byt,"image/jpeg"))],
			)
			assert r_up.status_code==200,r_up.text
			Created_sam.append(r_up.json()["samples"][0]["id"])
			assert cli.post("/api/ai/samples/upload",headers=adm_hdr,data={"label_class":"Tofu"},files=[("files",("bad.txt",b"bad","text/plain"))]).status_code==400
			r_trn=cli.post(
				"/api/ai/train",
				headers=adm_hdr,
				json={"epochs":15,"learning_rate":0.002,"anchor_lambda":0.05,"val_ratio":0.2,"version_name":"Test 65 Tofu 1-shot"},
			)
			assert r_trn.status_code==200,r_trn.text
			job=r_trn.json()["job"]
			for _ in range(120):
				job=cli.get("/api/ai/train/status",headers=adm_hdr).json()
				if job["state"] in {"completed","failed"}:break
				time.sleep(0.2)
			assert job["state"]=="completed",job
			New_ver=job["last_ver"]
			assert New_ver is not None and New_ver["num_classes"]==65
			assert "Tofu" in New_ver["classes"]
			Created_ver.append(New_ver["id"])
			assert cli.delete(f"/api/ai/classes/{tofu_food_id}",headers=adm_hdr).status_code==400
			r_act=cli.post(f"/api/ai/versions/{New_ver['id']}/activate",headers=adm_hdr)
			assert r_act.status_code==200,r_act.text
			assert get_cls_cnt()==65
			Meta=json.loads(settings.ncnn_metadata_path.read_text(encoding="utf-8"))
			assert len(Meta["classes"])==65 and Meta["classes"][-1]=="Tofu"
			tofu_frm=cv2.imdecode(np.frombuffer(tofu_byt,dtype=np.uint8),cv2.IMREAD_COLOR)
			pred_t=station_service.detector.predict(tofu_frm,weight_gram=300.0)
			assert pred_t["detected_class"]=="Tofu",pred_t
			prb_pth=settings.root_dir.parent/"AI"/"fish_classifier_v5"/"fish_probe.png"
			if prb_pth.exists():
				prb_frm=cv2.imdecode(np.fromfile(str(prb_pth),dtype=np.uint8),cv2.IMREAD_COLOR)
				pred_f=station_service.detector.predict(prb_frm,weight_gram=500.0)
				assert pred_f["detected_class"]=="Fish",pred_f
			cli.post("/api/station/reset",headers=rcv_hdr,json={"reset_order":False})
			cli.post("/api/station/simulate/weight",headers=rcv_hdr,json={"weight_gram":220.0})
			r_ins=cli.post("/api/station/inspect",headers=rcv_hdr,json={})
			assert r_ins.status_code==200,r_ins.text
			sam_id=r_ins.json()["inspection"].get("sample_id")
			assert sam_id
			Created_sam.append(sam_id)
			assert cli.post("/api/station/override-food",headers=rcv_hdr,json={"class_name":"Tofu"}).status_code==200
			Pend=cli.get("/api/ai/samples?status=PENDING",headers=adm_hdr).json()["items"]
			Hit=next((x for x in Pend if x["id"]==sam_id),None)
			assert Hit is not None and Hit["source"]=="STATION_OVERRIDE" and Hit["label_class"]=="Tofu"
			r_rst=cli.post("/api/ai/versions/v5_base/activate",headers=adm_hdr)
			assert r_rst.status_code==200,r_rst.text
			assert get_cls_cnt()==64
			W2,b2=read_head(num_cls=64)
			assert np.array_equal(W0,W2) and np.array_equal(b0,b2)
			for vid in Created_ver:
				assert cli.delete(f"/api/ai/versions/{vid}",headers=adm_hdr).status_code==200
			for sid in Created_sam:
				cli.delete(f"/api/ai/samples/{sid}",headers=adm_hdr)
			assert cli.delete(f"/api/ai/classes/{tofu_food_id}",headers=adm_hdr).status_code==200
			tofu_food_id=None
	finally:
		if get_cls_cnt()!=64:
			from ai_engine.detector import DEFAULT_64_CLASSES,write_head
			write_head(W0,b0,cls_list=list(DEFAULT_64_CLASSES))
		try:
			with TestClient(app) as cli:
				adm_hdr=_lgn(cli,"admin","admin123")
				cli.post("/api/ai/versions/v5_base/activate",headers=adm_hdr)
				for vid in Created_ver:
					cli.delete(f"/api/ai/versions/{vid}",headers=adm_hdr)
				for sid in Created_sam:
					cli.delete(f"/api/ai/samples/{sid}",headers=adm_hdr)
				if tofu_food_id is not None:
					cli.delete(f"/api/ai/classes/{tofu_food_id}",headers=adm_hdr)
		except Exception:pass
	assert train_svc.get_status()["state"] in {"completed","idle"}
