from __future__ import annotations
from fastapi import APIRouter,Depends,File,Form,HTTPException,UploadFile
from pydantic import BaseModel,Field
from backend.api.deps import get_current_user,require_admin,verify_admin_pin
from backend.core.config import settings
from backend.database.crud import add_food_cls,cnt_ai_sam,del_food_cls,list_ai_sam,list_ai_ver,list_foods
from backend.services.station_service import station_service
from backend.services.train_service import train_svc
router=APIRouter(prefix="/api/ai",tags=["AI Training"])
class CapReq(BaseModel):
	label_class:str=Field(...,min_length=1)
class ClsReq(BaseModel):
	class_name:str=Field(...,min_length=1,max_length=64)
	vietnamese_name:str=Field("",max_length=120)
	food_group:str=Field("Thực phẩm mới",max_length=80)
	edible_portion_percent:float=Field(100.0,gt=0.0,le=100.0)
	energy_kcal:float=Field(0.0,ge=0.0)
	protein_g:float=Field(0.0,ge=0.0)
	fat_g:float=Field(0.0,ge=0.0)
	carbohydrate_g:float=Field(0.0,ge=0.0)
	fiber_g:float=Field(0.0,ge=0.0)
	unit_price_vnd_per_kg:int=Field(0,ge=0)
class RevReq(BaseModel):
	label_class:str|None=None
	status:str|None=None
class TrnReq(BaseModel):
	epochs:int=Field(25,ge=1,le=100)
	learning_rate:float=Field(0.001,ge=1e-5,le=0.1)
	anchor_lambda:float=Field(0.05,ge=0.0,le=5.0)
	val_ratio:float=Field(0.2,ge=0.0,le=0.5)
	base_version_id:str|None=None
	version_name:str=""
	auto_activate:bool=False
@router.get("/overview",dependencies=[Depends(require_admin)])
def ai_ovr():
	train_svc.init_base()
	Vers=list_ai_ver()
	Act=next((v for v in Vers if v.get("is_active")),Vers[0] if Vers else None)
	Foods=list_foods()
	return {
		"counts":cnt_ai_sam(),
		"total_classes":len(Foods),
		"active_version":Act,
		"versions_count":len(Vers),
		"job":train_svc.get_status(),
		"detector":{
			"backend":getattr(station_service.detector,"backend","mock"),
			"task":getattr(station_service.detector,"task","classify"),
			"classes_count":getattr(station_service.detector,"num_classes",64),
			"input_size":getattr(station_service.detector,"input_size",settings.ai_input_size),
			"is_ready":bool(getattr(station_service.detector,"is_ready",False)),
		},
	}
@router.get("/classes",dependencies=[Depends(require_admin)])
def get_cls():
	Foods=list_foods()
	Cnt=cnt_ai_sam().get("per_class",{})
	Act_cls=set(getattr(station_service.detector,"class_names",{}).values())
	Act_low={c.lower() for c in Act_cls}
	Items=[]
	for f in Foods:
		D=dict(f)
		D["sample_count"]=int(Cnt.get(f["class_name"],0))
		D["in_active_model"]=f["class_name"].lower() in Act_low
		Items.append(D)
	return {"items":Items,"active_classes":list(getattr(station_service.detector,"class_names",{}).values())}
@router.post("/classes",dependencies=[Depends(require_admin),Depends(verify_admin_pin)])
def new_cls(Body:ClsReq):
	try:
		Food=add_food_cls(
			cls_nm=Body.class_name,
			vi_nm=Body.vietnamese_name,
			grp=Body.food_group,
			ed_pct=Body.edible_portion_percent,
			kcal=Body.energy_kcal,
			pro=Body.protein_g,
			fat=Body.fat_g,
			carb=Body.carbohydrate_g,
			fib=Body.fiber_g,
			prc=Body.unit_price_vnd_per_kg,
		)
		return {"ok":True,"food":Food}
	except ValueError as exc:raise HTTPException(status_code=400,detail=str(exc))
@router.delete("/classes/{food_id}",dependencies=[Depends(require_admin),Depends(verify_admin_pin)])
def rm_cls(food_id:int):
	try:
		Del=del_food_cls(food_id)
	except ValueError as exc:raise HTTPException(status_code=400,detail=str(exc))
	if not Del:raise HTTPException(status_code=404,detail="Không tìm thấy class thực phẩm.")
	return {"ok":True,"deleted":Del}
@router.get("/samples",dependencies=[Depends(require_admin)])
def get_sam(status:str="PENDING",label_class:str="",limit:int=200):
	return {"items":list_ai_sam(st=status,lbl_cls=label_class,lim=limit),"counts":cnt_ai_sam()}
@router.post("/samples/capture",dependencies=[Depends(require_admin),Depends(verify_admin_pin)])
def cap_sam(Body:CapReq,user:dict=Depends(get_current_user)):
	frm=station_service.camera.get_frame() if station_service.camera else None
	try:
		Sam=train_svc.cap_sam(frm,Body.label_class,crt_by=user.get("username","admin"))
		return {"ok":True,"sample":Sam,"counts":cnt_ai_sam()}
	except ValueError as exc:raise HTTPException(status_code=400,detail=str(exc))
@router.post("/samples/upload",dependencies=[Depends(require_admin),Depends(verify_admin_pin)])
async def upl_sam(label_class:str=Form(...),files:list[UploadFile]=File(...),user:dict=Depends(get_current_user)):
	Saved=[]
	for f in files:
		raw=await f.read()
		try:Saved.append(train_svc.upl_sam(raw,f.filename or "upload.jpg",label_class,crt_by=user.get("username","admin")))
		except ValueError as exc:raise HTTPException(status_code=400,detail=str(exc))
	return {"ok":True,"uploaded":len(Saved),"samples":Saved,"counts":cnt_ai_sam()}
@router.put("/samples/{sam_id}",dependencies=[Depends(require_admin),Depends(verify_admin_pin)])
def rev_sam(sam_id:str,Body:RevReq,user:dict=Depends(get_current_user)):
	try:
		Upd=train_svc.rev_sam(sam_id,lbl_cls=Body.label_class,st=Body.status,rev_by=user.get("username","admin"))
	except ValueError as exc:raise HTTPException(status_code=400,detail=str(exc))
	if not Upd:raise HTTPException(status_code=404,detail="Không tìm thấy mẫu ảnh.")
	return {"ok":True,"sample":Upd,"counts":cnt_ai_sam()}
@router.delete("/samples/{sam_id}",dependencies=[Depends(require_admin),Depends(verify_admin_pin)])
def del_sam(sam_id:str):
	if not train_svc.rm_sam(sam_id):raise HTTPException(status_code=404,detail="Không tìm thấy mẫu ảnh.")
	return {"ok":True,"deleted_id":sam_id,"counts":cnt_ai_sam()}
@router.post("/train",dependencies=[Depends(require_admin),Depends(verify_admin_pin)])
def str_trn(Body:TrnReq,user:dict=Depends(get_current_user)):
	try:
		Job=train_svc.start_job(
			epochs=Body.epochs,
			lr=Body.learning_rate,
			anc_lam=Body.anchor_lambda,
			val_rat=Body.val_ratio,
			base_id=Body.base_version_id,
			ver_nm=Body.version_name,
			auto_act=Body.auto_activate,
			crt_by=user.get("username","admin"),
		)
		return {"ok":True,"job":Job}
	except RuntimeError as exc:raise HTTPException(status_code=409,detail=str(exc))
	except ValueError as exc:raise HTTPException(status_code=400,detail=str(exc))
@router.get("/train/status",dependencies=[Depends(require_admin)])
def trn_st():
	return train_svc.get_status()
@router.get("/versions",dependencies=[Depends(require_admin)])
def get_ver():
	train_svc.init_base()
	return {"items":list_ai_ver()}
@router.post("/versions/{ver_id}/activate",dependencies=[Depends(require_admin),Depends(verify_admin_pin)])
def act_ver(ver_id:str):
	try:
		Ver=train_svc.act_ver(ver_id)
		return {"ok":True,"version":Ver}
	except RuntimeError as exc:raise HTTPException(status_code=409,detail=str(exc))
	except (ValueError,FileNotFoundError) as exc:raise HTTPException(status_code=404,detail=str(exc))
@router.delete("/versions/{ver_id}",dependencies=[Depends(require_admin),Depends(verify_admin_pin)])
def rm_ver(ver_id:str):
	if not train_svc.rm_ver(ver_id):raise HTTPException(status_code=400,detail="Không thể xóa phiên bản gốc hoặc phiên bản đang sử dụng.")
	return {"ok":True,"deleted_id":ver_id}
