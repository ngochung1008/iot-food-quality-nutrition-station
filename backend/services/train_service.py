from __future__ import annotations
import logging
import math
import threading
import time
import uuid
from pathlib import Path
from typing import Any
import cv2
import numpy as np
from ai_engine.detector import DEFAULT_64_CLASSES,NCNNYoloDetector,read_head,write_head
from ai_engine.nutrition_mapper import get_nutrition_profile
from backend.core.config import settings
from backend.database.crud import add_ai_sam,add_ai_ver,cnt_ai_sam,del_ai_sam,del_ai_ver,get_ai_sam,get_ai_ver,get_food_by_label,list_ai_sam,list_ai_ver,set_active_ver,upd_ai_sam,utc_now_iso
logger=logging.getLogger("nutrition_station.services.train")
def _save_jpg(frame:np.ndarray,out_pth:Path)->bool:
	out_pth.parent.mkdir(parents=True,exist_ok=True)
	ok,Buf=cv2.imencode(".jpg",frame,[int(cv2.IMWRITE_JPEG_QUALITY),92])
	if not ok:return False
	out_pth.write_bytes(Buf.tobytes())
	return True
def _read_img(img_pth:Path)->np.ndarray|None:
	if not img_pth.exists():return None
	Buf=np.fromfile(str(img_pth),dtype=np.uint8)
	if Buf.size==0:return None
	return cv2.imdecode(Buf,cv2.IMREAD_COLOR)
def _aug_views(Img:np.ndarray,full:bool=True)->list[np.ndarray]:
	Views=[Img,cv2.flip(Img,1)]
	if not full:return Views
	Views.append(cv2.convertScaleAbs(Img,alpha=1.08,beta=10))
	h,w=Img.shape[:2]
	if h>=40 and w>=40:
		dy=max(1,h//20);dx=max(1,w//20)
		Views.append(Img[dy:h-dy,dx:w-dx])
	else:
		Views.append(cv2.convertScaleAbs(Img,alpha=0.92,beta=-10))
	return Views
def _eval_cls(X:np.ndarray,Y:np.ndarray,W:np.ndarray,b:np.ndarray)->tuple[float,float]:
	if X.shape[0]==0:return 0.0,0.0
	Z=X@W.T+b
	Z=Z-Z.max(axis=1,keepdims=True)
	Exp=np.exp(Z)
	Probs=Exp/np.maximum(Exp.sum(axis=1,keepdims=True),1e-12)
	Pred=np.argmax(Probs,axis=1)
	acc=float(np.mean(Pred==Y))
	P_tgt=np.clip(Probs[np.arange(len(Y)),Y],1e-12,1.0)
	loss=float(-np.mean(np.log(P_tgt)))
	return round(acc,4),round(loss,4)
def _adam_stp(P:np.ndarray,G:np.ndarray,M:np.ndarray,V:np.ndarray,lr:float,stp:int,wd:float=1e-4)->None:
	b1,b2,eps=0.9,0.999,1e-8
	M[:]=b1*M+(1.0-b1)*G
	V[:]=b2*V+(1.0-b2)*(G*G)
	Mh=M/(1.0-b1**stp)
	Vh=V/(1.0-b2**stp)
	P[:]=P*(1.0-lr*wd)-lr*Mh/(np.sqrt(Vh)+eps)
class TrainService:
	def __init__(self)->None:
		self._lock=threading.RLock()
		self._job_thr:threading.Thread|None=None
		self._state:dict[str,Any]={
			"state":"idle",
			"progress_pct":0,
			"epoch":0,
			"total_epochs":0,
			"message":"Sẵn sàng huấn luyện trên thiết bị",
			"logs":[],
			"last_ver":None,
			"started_at":None,
			"finished_at":None,
			"error":None,
		}
	def _emit(self,ev_typ:str,Data:dict[str,Any])->None:
		try:
			from backend.services.station_service import station_service
			station_service.ws_hub.broadcast_sync({"event":ev_typ,"data":Data})
		except Exception:pass
	def _log(self,msg:str,pct:int|None=None,ep:int|None=None)->None:
		with self._lock:
			if pct is not None:self._state["progress_pct"]=int(pct)
			if ep is not None:self._state["epoch"]=int(ep)
			self._state["message"]=msg
			Logs=list(self._state["logs"])
			Logs.append(f"[{time.strftime('%H:%M:%S')}] {msg}")
			self._state["logs"]=Logs[-40:]
			Snap=dict(self._state)
		self._emit("ai_train_progress",Snap)
	def get_status(self)->dict[str,Any]:
		with self._lock:
			return dict(self._state)
	def init_base(self)->dict[str,Any]|None:
		Base=get_ai_ver("v5_base")
		if Base is not None and Path(Base["weights_path"]).exists():
			if not Base.get("classes"):
				from backend.database.crud import get_db_conn
				with get_db_conn() as conn:
					import json
					conn.execute("UPDATE ai_versions SET num_classes=64,classes_json=? WHERE id='v5_base'",(json.dumps(DEFAULT_64_CLASSES,ensure_ascii=False),))
				return get_ai_ver("v5_base")
			return Base
		try:
			W0,b0=read_head(num_cls=64)
		except Exception as exc:
			logger.warning(f"[TRAIN] Không đọc được head gốc: {exc}")
			return None
		settings.ver_dir.mkdir(parents=True,exist_ok=True)
		npz_pth=settings.ver_dir/"v5_base.npz"
		Cls64=list(DEFAULT_64_CLASSES)
		np.savez_compressed(str(npz_pth),W=W0,b=b0,classes=np.array(Cls64,dtype=str))
		Vers=list_ai_ver()
		has_act=any(v.get("is_active") for v in Vers)
		if Base is not None:return Base
		return add_ai_ver({
			"id":"v5_base",
			"name":"YOLO26n-cls v5 (Gốc)",
			"base_version":"v5_base",
			"weights_path":str(npz_pth),
			"sample_count":0,
			"train_count":0,
			"val_count":0,
			"epochs":0,
			"learning_rate":0.0,
			"anchor_lambda":0.0,
			"val_acc_before":None,
			"val_acc_after":None,
			"val_loss_before":None,
			"val_loss_after":None,
			"probe_top1_class":"",
			"probe_top1_conf":0.0,
			"num_classes":64,
			"classes":Cls64,
			"metrics":{"note":"Bản gốc fish_classifier_v5_calibrated"},
			"is_active":0 if has_act else 1,
			"is_base":1,
			"created_by":"system",
		})
	def norm_cls(self,raw_cls:str)->str:
		Row=get_food_by_label(raw_cls)
		if Row is not None:return str(Row["class_name"])
		prof=get_nutrition_profile(raw_cls)
		if prof is not None:return prof.class_name
		raise ValueError(f"Lớp thực phẩm '{raw_cls}' chưa có trong danh mục.")
	def queue_raw(self,frame:np.ndarray,ai_cls:str,ai_cf:float,lbl_cls:str,src:str="STATION_AUTO",note:str="",crt_by:str="")->dict[str,Any]|None:
		try:
			Row=get_food_by_label(lbl_cls)
			if Row is not None:clean_lbl=str(Row["class_name"])
			else:
				prof=get_nutrition_profile(lbl_cls)
				clean_lbl=prof.class_name if prof is not None else "Unknown"
			if clean_lbl=="Unknown":return None
			sam_id=f"sam_{uuid.uuid4().hex[:10]}"
			rel=f"pending/{sam_id}.jpg"
			out_pth=settings.train_dir/rel
			if not _save_jpg(frame,out_pth):return None
			return add_ai_sam(sam_id,str(out_pth),f"/finetune_samples/{rel}",src,ai_cls,ai_cf,clean_lbl,"PENDING",note,crt_by)
		except Exception as exc:
			logger.debug(f"[TRAIN] Lỗi lưu mẫu hàng chờ: {exc}")
			return None
	def cap_sam(self,frame:np.ndarray|None,lbl_cls:str,crt_by:str="admin")->dict[str,Any]:
		if frame is None or frame.size==0:raise ValueError("Camera chưa sẵn sàng khung hình.")
		clean_lbl=self.norm_cls(lbl_cls)
		sam_id=f"sam_{uuid.uuid4().hex[:10]}"
		slug=clean_lbl.lower().replace(" ","_")
		rel=f"approved/{slug}/{sam_id}.jpg"
		out_pth=settings.train_dir/rel
		if not _save_jpg(frame,out_pth):raise ValueError("Không thể lưu ảnh chụp từ camera.")
		return add_ai_sam(sam_id,str(out_pth),f"/finetune_samples/{rel}","ADMIN_CAMERA",clean_lbl,1.0,clean_lbl,"APPROVED","Chụp trực tiếp trên Web Huấn Luyện",crt_by)
	def upl_sam(self,raw_byt:bytes,orig_nm:str,lbl_cls:str,crt_by:str="admin")->dict[str,Any]:
		if not raw_byt or len(raw_byt)>10*1024*1024:raise ValueError(f"Ảnh {orig_nm} trống hoặc vượt quá 10MB.")
		clean_lbl=self.norm_cls(lbl_cls)
		Arr=np.frombuffer(raw_byt,dtype=np.uint8)
		Img=cv2.imdecode(Arr,cv2.IMREAD_COLOR)
		if Img is None or Img.size==0:raise ValueError(f"Tệp {orig_nm} không phải ảnh hợp lệ.")
		sam_id=f"sam_{uuid.uuid4().hex[:10]}"
		slug=clean_lbl.lower().replace(" ","_")
		rel=f"approved/{slug}/{sam_id}.jpg"
		out_pth=settings.train_dir/rel
		if not _save_jpg(Img,out_pth):raise ValueError(f"Lỗi lưu ảnh {orig_nm}.")
		return add_ai_sam(sam_id,str(out_pth),f"/finetune_samples/{rel}","UPLOAD",clean_lbl,1.0,clean_lbl,"APPROVED",f"Tải lên: {orig_nm[:60]}",crt_by)
	def rev_sam(self,sam_id:str,lbl_cls:str|None=None,st:str|None=None,rev_by:str="admin")->dict[str,Any]|None:
		Cur=get_ai_sam(sam_id)
		if not Cur:return None
		clean_lbl=self.norm_cls(lbl_cls) if lbl_cls else Cur["label_class"]
		new_st=st.strip().upper() if st else Cur["status"]
		if new_st not in {"PENDING","APPROVED","REJECTED"}:raise ValueError("Trạng thái mẫu không hợp lệ.")
		return upd_ai_sam(sam_id,lbl_cls=clean_lbl,st=new_st,rev_by=rev_by)
	def rm_sam(self,sam_id:str)->bool:
		Row=del_ai_sam(sam_id)
		if not Row:return False
		try:Path(Row["image_path"]).unlink(missing_ok=True)
		except Exception:pass
		return True
	def start_job(self,epochs:int=25,lr:float=0.001,anc_lam:float=0.05,val_rat:float=0.2,base_id:str|None=None,ver_nm:str="",auto_act:bool=False,crt_by:str="admin")->dict[str,Any]:
		self.init_base()
		with self._lock:
			if self._state["state"]=="running":raise RuntimeError("Đang có tiến trình huấn luyện chạy nền.")
		Samples=list_ai_sam(st="APPROVED",lim=2000)
		if len(Samples)<1:raise ValueError("Cần ít nhất 1 ảnh đã duyệt để bắt đầu fine-tune.")
		use_base=base_id or "v5_base"
		Base_ver=get_ai_ver(use_base)
		if Base_ver is None:raise ValueError(f"Không tìm thấy phiên bản nền '{use_base}'.")
		ep=max(1,min(100,int(epochs)))
		lr_v=max(1e-5,min(0.1,float(lr)))
		anc_v=max(0.0,min(5.0,float(anc_lam)))
		val_v=max(0.0,min(0.5,float(val_rat)))
		with self._lock:
			self._state={
				"state":"running",
				"progress_pct":2,
				"epoch":0,
				"total_epochs":ep,
				"message":"Đang khởi tạo bộ rút trích đặc trưng trên thiết bị...",
				"logs":[],
				"last_ver":None,
				"started_at":utc_now_iso(),
				"finished_at":None,
				"error":None,
			}
		Cfg={
			"epochs":ep,
			"lr":lr_v,
			"anchor_lambda":anc_v,
			"val_ratio":val_v,
			"base_id":use_base,
			"version_name":ver_nm.strip(),
			"auto_activate":bool(auto_act),
			"created_by":crt_by,
			"samples":Samples,
		}
		self._job_thr=threading.Thread(target=self._run_job,args=(Cfg,),name="ai-finetune-worker",daemon=True)
		self._job_thr.start()
		return self.get_status()
	def _run_job(self,Cfg:dict[str,Any])->None:
		try:
			Samples:list[dict[str,Any]]=Cfg["samples"]
			ep=int(Cfg["epochs"])
			lr=float(Cfg["lr"])
			anc_lam=float(Cfg["anchor_lambda"])
			val_rat=float(Cfg["val_ratio"])
			base_id=str(Cfg["base_id"])
			Det=NCNNYoloDetector(allow_ts=True)
			Ref_ver=get_ai_ver("v5_base")
			Base_ver=get_ai_ver(base_id) or Ref_ver
			if Ref_ver is None or Base_ver is None:raise RuntimeError("Thiếu tệp trọng số phiên bản nền v5_base.")
			Base_npz=np.load(Base_ver["weights_path"])
			W_base=Base_npz["W"].astype(np.float32)
			b_base=Base_npz["b"].astype(np.float32)
			if "classes" in Base_npz:Base_cls=[str(c) for c in Base_npz["classes"].tolist()]
			else:Base_cls=list(Base_ver.get("classes") or DEFAULT_64_CLASSES)
			Classes=list(Base_cls)
			Cls_map={c.lower():i for i,c in enumerate(Classes)}
			New_ids:list[int]=[]
			for s in Samples:
				lbl=str(s["label_class"]).strip()
				if not lbl:continue
				low=lbl.lower()
				if low not in Cls_map:
					cid=len(Classes)
					Classes.append(lbl)
					Cls_map[low]=cid
					New_ids.append(cid)
			num_cls=len(Classes)
			dim=W_base.shape[1]
			use_full_aug=len(Samples)<=30
			self._log(f"Bắt đầu rút trích đặc trưng {len(Samples)} ảnh ({num_cls} lớp, {len(New_ids)} lớp mới, backend={Det.backend or 'mock-feat'})...",pct=8)
			By_cls:dict[int,list[list[np.ndarray]]]={}
			feat_mode="unknown"
			tot_s=len(Samples)
			for idx,s in enumerate(Samples):
				cid=Cls_map.get(str(s["label_class"]).strip().lower(),-1)
				if cid<0:continue
				Img=_read_img(Path(s["image_path"]))
				if Img is None:continue
				Views=_aug_views(Img,full=use_full_aug)
				Feats:list[np.ndarray]=[]
				for vw in Views:
					Ft,feat_mode=Det.extract_feat(vw)
					Feats.append(Ft)
				By_cls.setdefault(cid,[]).append(Feats)
				if (idx+1)%5==0 or idx+1==tot_s:
					pct=8+int(30*(idx+1)/max(1,tot_s))
					self._log(f"Đã rút trích {idx+1}/{tot_s} ảnh ({feat_mode})",pct=pct)
			if not By_cls:raise RuntimeError("Không có ảnh hợp lệ để huấn luyện.")
			Rng=np.random.default_rng(2045)
			X_trn_l:list[np.ndarray]=[]
			Y_trn_l:list[int]=[]
			X_val_l:list[np.ndarray]=[]
			Y_val_l:list[int]=[]
			X_real_l:list[np.ndarray]=[]
			Y_real_l:list[int]=[]
			raw_trn=0
			raw_val=0
			Trn_by_cls:dict[int,list[np.ndarray]]={}
			for cid,Sam_list in sorted(By_cls.items()):
				Ord=np.arange(len(Sam_list))
				Rng.shuffle(Ord)
				n_val=max(1,min(len(Sam_list)-1,int(round(len(Sam_list)*val_rat)))) if len(Sam_list)>=2 and val_rat>0 else 0
				for k in Ord[:n_val]:
					X_val_l.append(Sam_list[int(k)][0])
					Y_val_l.append(cid)
					raw_val+=1
				for k in Ord[n_val:]:
					Feats=Sam_list[int(k)]
					X_real_l.append(Feats[0]);Y_real_l.append(cid)
					for ft in Feats:
						X_trn_l.append(ft);Y_trn_l.append(cid)
						Trn_by_cls.setdefault(cid,[]).append(ft)
					raw_trn+=1
			if raw_trn==0:raise RuntimeError("Không có ảnh hợp lệ trong tập huấn luyện.")
			W=np.zeros((num_cls,dim),dtype=np.float32)
			b=np.zeros((num_cls,),dtype=np.float32)
			m_base=len(Base_cls)
			W[:m_base]=W_base.copy()
			b[:m_base]=b_base.copy()
			w_com=np.mean(W_base,axis=0)
			b_com=float(np.mean(b_base))
			for cid in New_ids:
				C_fts=np.vstack(Trn_by_cls[cid]).astype(np.float32)
				mu=np.mean(C_fts,axis=0)
				mu_n=max(1.0,float(np.linalg.norm(mu)))
				mu_u=mu/mu_n
				top_old=float(np.max(mu@W_base.T+b_base))
				z_com=float(mu@w_com+b_com)
				sc=max(0.25,min(2.0,(top_old+2.5-z_com)/mu_n))
				W[cid]=w_com+sc*mu_u
				b[cid]=b_com
			W_ref=W.copy()
			b_ref=b.copy()
			X_real=np.vstack(X_real_l).astype(np.float32)
			Y_real=np.array(Y_real_l,dtype=np.int64)
			X_aug=np.vstack(X_trn_l).astype(np.float32)
			Y_aug=np.array(Y_trn_l,dtype=np.int64)
			ft_bg,_=Det.extract_feat(np.full((224,224,3),180,dtype=np.uint8))
			W_diff=W_ref-W_ref.mean(axis=0)
			X_prx_l:list[np.ndarray]=[]
			Y_prx_l:list[int]=[]
			for cid in range(num_cls):
				if cid not in Trn_by_cls:
					wu=W_diff[cid]/max(1e-8,float(np.linalg.norm(W_diff[cid])))
					fc=np.maximum(-0.27,0.5*ft_bg+8.0*wu).astype(np.float32)
					X_prx_l.append(fc)
					Y_prx_l.append(cid)
			if X_prx_l:
				X_prx=np.vstack(X_prx_l).astype(np.float32)
				Y_prx=np.array(Y_prx_l,dtype=np.int64)
				rep=max(1,min(3,len(X_prx)//max(1,3*len(X_aug))))
				X_trn=np.vstack([np.tile(X_aug,(rep,1)),X_prx])
				Y_trn=np.concatenate([np.tile(Y_aug,rep),Y_prx])
			else:
				X_prx=np.empty((0,dim),dtype=np.float32)
				Y_prx=np.empty((0,),dtype=np.int64)
				X_trn=X_aug
				Y_trn=Y_aug
			has_val=raw_val>0
			X_eval=np.vstack(X_val_l).astype(np.float32) if has_val else X_real
			Y_eval=np.array(Y_val_l,dtype=np.int64) if has_val else Y_real
			acc_bef,loss_bef=_eval_cls(X_eval,Y_eval,W,b)
			prx_bef,_=_eval_cls(X_prx,Y_prx,W,b) if len(X_prx) else (1.0,0.0)
			self._log(f"Trước train ({'Val' if has_val else 'Train'}): Acc={acc_bef*100:.1f}%, Loss={loss_bef:.4f}, Giữ lớp cũ={prx_bef*100:.1f}%",pct=42)
			M_w=np.zeros_like(W);V_w=np.zeros_like(W)
			M_b=np.zeros_like(b);V_b=np.zeros_like(b)
			W_bst=W.copy();b_bst=b.copy()
			bst_scr=-1.0;bst_acc=acc_bef;bst_loss=loss_bef;bst_ep=0
			smooth=0.02
			bs=min(32,max(1,X_trn.shape[0]))
			stp=0
			for e in range(ep):
				ratio=0.2+0.8*(1.0+math.cos(math.pi*e/max(1,ep-1)))/2.0
				cur_lr=lr*ratio
				Perm=Rng.permutation(X_trn.shape[0])
				ep_loss=0.0
				for s0 in range(0,X_trn.shape[0],bs):
					Idx=Perm[s0:s0+bs]
					Xb=X_trn[Idx];Yb=Y_trn[Idx]
					nb=float(len(Yb))
					Z=Xb@W.T+b
					Z=Z-Z.max(axis=1,keepdims=True)
					Exp=np.exp(Z)
					P=Exp/np.maximum(Exp.sum(axis=1,keepdims=True),1e-12)
					Y_oh=np.full((len(Yb),num_cls),smooth/num_cls,dtype=np.float32)
					Y_oh[np.arange(len(Yb)),Yb]+=1.0-smooth
					ce=-float(np.sum(Y_oh*np.log(np.clip(P,1e-12,1.0)))/nb)
					ep_loss+=ce*nb
					dZ=(P-Y_oh)/nb
					Gw=dZ.T@Xb+anc_lam*(W-W_ref)
					Gb=dZ.sum(axis=0)+anc_lam*(b-b_ref)
					stp+=1
					_adam_stp(W,Gw,M_w,V_w,cur_lr,stp)
					_adam_stp(b,Gb,M_b,V_b,cur_lr,stp)
				v_acc,v_loss=_eval_cls(X_eval,Y_eval,W,b)
				prx_acc,_=_eval_cls(X_prx,Y_prx,W,b) if len(X_prx) else (1.0,0.0)
				scr=0.75*v_acc+0.25*prx_acc-0.01*v_loss
				if scr>bst_scr:
					bst_scr=scr;bst_acc=v_acc;bst_loss=v_loss;bst_ep=e+1
					W_bst=W.copy();b_bst=b.copy()
				pct=45+int(48*(e+1)/ep)
				self._log(f"Epoch {e+1}/{ep}: loss={ep_loss/X_trn.shape[0]:.4f}, acc={v_acc*100:.1f}%, giữ lớp cũ={prx_acc*100:.1f}%",pct=pct,ep=e+1)
			if bst_ep==0:
				W_bst=W.copy();b_bst=b.copy()
				bst_acc,bst_loss=_eval_cls(X_eval,Y_eval,W_bst,b_bst)
			prb_cls="";prb_cf=0.0
			prb_pth=settings.root_dir.parent/"AI"/"fish_classifier_v5"/"fish_probe.png"
			Prb_img=_read_img(prb_pth)
			if Prb_img is not None:
				Ft_p,_=Det.extract_feat(Prb_img)
				zp=Ft_p@W_bst.T+b_bst
				zp=zp-zp.max()
				ep_p=np.exp(zp)
				pp=ep_p/np.maximum(ep_p.sum(),1e-12)
				top_i=int(np.argmax(pp))
				prb_cls=Classes[top_i] if top_i<len(Classes) else f"class_{top_i}"
				prb_cf=round(float(pp[top_i]),4)
			ver_id=f"ver_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}"
			ver_nm=Cfg["version_name"] or f"Fine-tune {num_cls} lớp ({time.strftime('%d/%m %H:%M')})"
			npz_pth=settings.ver_dir/f"{ver_id}.npz"
			np.savez_compressed(str(npz_pth),W=W_bst,b=b_bst,classes=np.array(Classes,dtype=str))
			Ver=add_ai_ver({
				"id":ver_id,
				"name":ver_nm,
				"base_version":base_id,
				"weights_path":str(npz_pth),
				"sample_count":raw_trn+raw_val,
				"train_count":raw_trn,
				"val_count":raw_val,
				"epochs":ep,
				"learning_rate":lr,
				"anchor_lambda":anc_lam,
				"val_acc_before":acc_bef,
				"val_acc_after":bst_acc,
				"val_loss_before":loss_bef,
				"val_loss_after":bst_loss,
				"probe_top1_class":prb_cls,
				"probe_top1_conf":prb_cf,
				"num_classes":num_cls,
				"classes":Classes,
				"metrics":{"best_epoch":bst_ep,"new_classes":[Classes[i] for i in New_ids],"classes_trained":[Classes[c] for c in By_cls if c<num_cls],"feat_backend":feat_mode,"eval_split":"val" if has_val else "train"},
				"is_active":0,
				"is_base":0,
				"created_by":Cfg["created_by"],
			})
			if Cfg.get("auto_activate") and bst_acc>=acc_bef:
				Ver=self.act_ver(ver_id)
			with self._lock:
				self._state["state"]="completed"
				self._state["progress_pct"]=100
				self._state["last_ver"]=Ver
				self._state["finished_at"]=utc_now_iso()
				self._state["message"]=f"Hoàn tất! {num_cls} lớp | Acc: {acc_bef*100:.1f}% -> {bst_acc*100:.1f}% (Bản: {ver_nm})"
				Snap=dict(self._state)
			self._emit("ai_train_progress",Snap)
		except Exception as exc:
			logger.exception(f"[TRAIN] Lỗi huấn luyện: {exc}")
			with self._lock:
				self._state["state"]="failed"
				self._state["error"]=str(exc)
				self._state["finished_at"]=utc_now_iso()
				self._state["message"]=f"Huấn luyện thất bại: {exc}"
				Snap=dict(self._state)
			self._emit("ai_train_progress",Snap)
	def act_ver(self,ver_id:str)->dict[str,Any]:
		with self._lock:
			if self._state["state"]=="running":raise RuntimeError("Không thể đổi mô hình khi đang huấn luyện.")
		Ver=get_ai_ver(ver_id)
		if Ver is None:raise ValueError("Không tìm thấy phiên bản mô hình.")
		w_pth=Path(Ver["weights_path"])
		if not w_pth.exists():raise FileNotFoundError(f"Thiếu file trọng số: {w_pth}")
		Npz=np.load(w_pth)
		W=Npz["W"].astype(np.float32)
		b=Npz["b"].astype(np.float32)
		if "classes" in Npz:Cls_list=[str(c) for c in Npz["classes"].tolist()]
		else:Cls_list=list(Ver.get("classes") or DEFAULT_64_CLASSES)
		write_head(W,b,cls_list=Cls_list)
		from backend.services.station_service import station_service
		station_service.reload_detector()
		Updated=set_active_ver(ver_id)
		assert Updated is not None
		self._emit("ai_version_changed",{"version":Updated})
		return Updated
	def rm_ver(self,ver_id:str)->bool:
		Row=del_ai_ver(ver_id)
		if not Row:return False
		try:Path(Row["weights_path"]).unlink(missing_ok=True)
		except Exception:pass
		return True
train_svc=TrainService()
