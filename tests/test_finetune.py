from __future__ import annotations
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
from ai_engine.detector import read_head
from backend.core.config import settings
from backend.main import app
from backend.services.train_service import train_svc
def _lgn(cli:TestClient,usr:str,pwd:str)->dict[str,str]:
	r=cli.post("/api/auth/login",json={"username":usr,"password":pwd})
	assert r.status_code==200,r.text
	return {"Authorization":f"Bearer {r.json()['access_token']}"}
def _mk_jpg(bgr:tuple[int,int,int])->bytes:
	Img=np.full((240,320,3),bgr,dtype=np.uint8)
	cv2.circle(Img,(160,120),55,(255,255,255),-1)
	ok,Buf=cv2.imencode(".jpg",Img)
	assert ok
	return Buf.tobytes()
def test_ai_finetune_rbac_queue_train_and_hotswap():
	W0,b0=read_head()
	Created_sam:list[str]=[]
	Created_ver:list[str]=[]
	with TestClient(app) as cli:
		adm_hdr=_lgn(cli,"admin","admin123")
		chf_hdr=_lgn(cli,"chef","chef123")
		rcv_hdr=_lgn(cli,"receiver","receiver123")
		for hdr in (chf_hdr,rcv_hdr):
			assert cli.get("/api/ai/overview",headers=hdr).status_code==403
			assert cli.get("/api/ai/samples",headers=hdr).status_code==403
			assert cli.get("/api/ai/versions",headers=hdr).status_code==403
			assert cli.post("/api/ai/train",headers=hdr,json={"epochs":2}).status_code==403
			assert cli.post("/api/ai/versions/v5_base/activate",headers=hdr).status_code==403
		ov=cli.get("/api/ai/overview",headers=adm_hdr)
		assert ov.status_code==200,ov.text
		assert ov.json()["active_version"]["id"]=="v5_base"
		cli.post("/api/station/reset",headers=rcv_hdr,json={"reset_order":False})
		cli.post("/api/station/simulate/weight",headers=rcv_hdr,json={"weight_gram":220.0})
		r_ins=cli.post("/api/station/inspect",headers=rcv_hdr,json={})
		assert r_ins.status_code==200,r_ins.text
		sam_id=r_ins.json()["inspection"].get("sample_id")
		assert sam_id
		Created_sam.append(sam_id)
		r_ovr=cli.post("/api/station/override-food",headers=rcv_hdr,json={"class_name":"Fish"})
		assert r_ovr.status_code==200,r_ovr.text
		Pend=cli.get("/api/ai/samples?status=PENDING",headers=adm_hdr).json()["items"]
		Hit=next((x for x in Pend if x["id"]==sam_id),None)
		assert Hit is not None and Hit["source"]=="STATION_OVERRIDE" and Hit["label_class"]=="Fish"
		r_rev=cli.put(f"/api/ai/samples/{sam_id}",headers=adm_hdr,json={"label_class":"Fish","status":"APPROVED"})
		assert r_rev.status_code==200,r_rev.text
		r_cap=cli.post("/api/ai/samples/capture",headers=adm_hdr,json={"label_class":"Beef"})
		assert r_cap.status_code==200,r_cap.text
		Created_sam.append(r_cap.json()["sample"]["id"])
		prb_pth=settings.root_dir.parent/"AI"/"fish_classifier_v5"/"fish_probe.png"
		f_byt=prb_pth.read_bytes() if prb_pth.exists() else _mk_jpg((190,150,90))
		r_up1=cli.post(
			"/api/ai/samples/upload",
			headers=adm_hdr,
			data={"label_class":"Fish"},
			files=[("files",("fish1.jpg",f_byt,"image/jpeg")),("files",("fish2.jpg",_mk_jpg((200,160,110)),"image/jpeg"))],
		)
		assert r_up1.status_code==200,r_up1.text
		for s in r_up1.json()["samples"]:Created_sam.append(s["id"])
		r_up2=cli.post(
			"/api/ai/samples/upload",
			headers=adm_hdr,
			data={"label_class":"Beef"},
			files=[("files",("beef1.jpg",_mk_jpg((60,60,180)),"image/jpeg"))],
		)
		assert r_up2.status_code==200,r_up2.text
		for s in r_up2.json()["samples"]:Created_sam.append(s["id"])
		r_bad=cli.post(
			"/api/ai/samples/upload",
			headers=adm_hdr,
			data={"label_class":"Fish"},
			files=[("files",("bad.txt",b"not-an-image","text/plain"))],
		)
		assert r_bad.status_code==400
		r_trn=cli.post(
			"/api/ai/train",
			headers=adm_hdr,
			json={"epochs":6,"learning_rate":0.002,"anchor_lambda":0.05,"val_ratio":0.25,"version_name":"Test v5 FT"},
		)
		assert r_trn.status_code==200,r_trn.text
		job=r_trn.json()["job"]
		for _ in range(120):
			job=cli.get("/api/ai/train/status",headers=adm_hdr).json()
			if job["state"] in {"completed","failed"}:break
			time.sleep(0.2)
		assert job["state"]=="completed",job
		New_ver=job["last_ver"]
		assert New_ver is not None and New_ver["name"]=="Test v5 FT"
		Created_ver.append(New_ver["id"])
		assert Path(New_ver["weights_path"]).exists()
		assert cli.delete("/api/ai/versions/v5_base",headers=adm_hdr).status_code==400
		r_act=cli.post(f"/api/ai/versions/{New_ver['id']}/activate",headers=adm_hdr)
		assert r_act.status_code==200,r_act.text
		assert r_act.json()["version"]["is_active"] is True
		W1,b1=read_head()
		Npz1=np.load(New_ver["weights_path"])
		assert np.allclose(W1,Npz1["W"],atol=1e-6) and np.allclose(b1,Npz1["b"],atol=1e-6)
		assert cli.delete(f"/api/ai/versions/{New_ver['id']}",headers=adm_hdr).status_code==400
		r_rst=cli.post("/api/ai/versions/v5_base/activate",headers=adm_hdr)
		assert r_rst.status_code==200,r_rst.text
		W2,b2=read_head()
		assert np.array_equal(W0,W2) and np.array_equal(b0,b2)
		for vid in Created_ver:
			assert cli.delete(f"/api/ai/versions/{vid}",headers=adm_hdr).status_code==200
		for sid in Created_sam:
			cli.delete(f"/api/ai/samples/{sid}",headers=adm_hdr)
	assert train_svc.get_status()["state"] in {"completed","idle"}
