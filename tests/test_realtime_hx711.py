from __future__ import annotations
import sys
import threading
import time
from collections import deque
from pathlib import Path
import numpy as np

ROOT=Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:sys.path.insert(0,str(ROOT))

import hardware.loadcell as lc_mod
from backend.core.constants import StationState
from backend.core.state_machine import NutritionStationStateMachine
from backend.services.station_service import StationService

def test_pigpio_auto_select_dma_read_and_cleanup():
	class _FakePi:
		def __init__(self,ok:bool=True)->None:
			self.connected=ok
			self.modes=[]
			self.writes=[]
			self.trigs=[]
			self.cb_fn=None
			self.cb_cancelled=False
			self.stopped=False
			self._bits=[1 if(50000>>(23-i))&1 else 0 for i in range(24)]
			self._idx=0
		def set_mode(self,pin,mode):self.modes.append((pin,mode))
		def write(self,pin,val):self.writes.append((pin,val))
		def read(self,pin):
			if self._idx==0 and not self.trigs:return 0
			bit=self._bits[self._idx] if self._idx<24 else 0
			self._idx+=1
			return bit
		def gpio_trigger(self,pin,us,lvl):self.trigs.append((pin,us,lvl))
		def callback(self,pin,edge,fn):
			self.cb_fn=fn
			pi=self
			class _Cb:
				def cancel(self):pi.cb_cancelled=True
			return _Cb()
		def stop(self):self.stopped=True

	class _FakePigpioMod:
		OUTPUT=1
		INPUT=0
		FALLING_EDGE=1
		def __init__(self,pi):self._pi=pi
		def pi(self,show_errors=False):return self._pi

	fake_pi=_FakePi(True)
	mgr=object.__new__(lc_mod.LoadcellManager)
	mgr.mock_mode=False
	mgr.dt_pin=5
	mgr.sck_pin=6
	mgr.invert_signal=True
	mgr.scale_ratio=-392.25
	mgr.offset=10000.0
	mgr.calibrated=True
	mgr.zero_band_g=0.5
	mgr.hardware_available=False
	mgr.scale_online=False
	mgr.is_online=False
	mgr.is_stable=False
	mgr.last_grams=0.0
	mgr.last_error=None
	mgr.last_sample_time=0.0
	mgr._lock=threading.Lock()
	mgr._consecutive_timeouts=0
	mgr._driver_nm="none"
	mgr._pi=None
	mgr._dt_cb=None
	mgr._dt_ev=threading.Event()
	mgr.tare=lambda samples=21:True

	o_pg,o_hp,o_sl=lc_mod.pigpio,lc_mod.HAS_PIGPIO,lc_mod.time.sleep
	try:
		lc_mod.pigpio=_FakePigpioMod(fake_pi)
		lc_mod.HAS_PIGPIO=True
		lc_mod.time.sleep=lambda _:None
		mgr._init_gpio()
		assert mgr._driver_nm=="pigpio"
		assert mgr.hardware_available is True
		assert callable(fake_pi.cb_fn)
		mgr._dt_ev.clear()
		fake_pi.cb_fn(5,0,123)
		assert mgr._dt_ev.is_set()
		val=mgr.read_raw()
		assert val==-50000
		assert len(fake_pi.trigs)==25
		assert all(u==2 and l==1 for _,u,l in fake_pi.trigs)
		assert mgr.get_status()["details"]["driver"]=="pigpio"
		mgr._stop_event=threading.Event()
		mgr.cleanup()
		assert fake_pi.cb_cancelled is True and fake_pi.stopped is True
	finally:
		lc_mod.pigpio=o_pg
		lc_mod.HAS_PIGPIO=o_hp
		lc_mod.time.sleep=o_sl

def test_rpigpio_fallback_zero_sleep_and_pin_cleanup():
	ops=[]
	sleeps=[]
	cleaned=[]
	bits=[1 if(12345>>(23-i))&1 else 0 for i in range(24)]
	state={"idx":0,"started":False}
	class _FastGPIO:
		BCM=11
		OUT=0
		IN=1
		@staticmethod
		def setwarnings(_):pass
		@staticmethod
		def setmode(_):pass
		@staticmethod
		def setup(*_):pass
		@staticmethod
		def output(pin,val):
			ops.append((pin,bool(val)))
			state["started"]=True
		@staticmethod
		def input(_):
			if not state["started"] and state["idx"]==0:return 0
			idx=state["idx"]
			if idx<24 and ops and not ops[-1][1]:
				state["idx"]+=1
				return bits[idx]
			return 0
		@staticmethod
		def cleanup(pins=None):cleaned.append(pins)

	class _DeadPiMod:
		def pi(self,show_errors=False):
			class _Dead:
				connected=False
				def stop(self):pass
			return _Dead()

	mgr=object.__new__(lc_mod.LoadcellManager)
	mgr.mock_mode=False
	mgr.dt_pin=5
	mgr.sck_pin=6
	mgr.invert_signal=False
	mgr.hardware_available=False
	mgr.scale_online=False
	mgr.is_online=False
	mgr.last_error=None
	mgr._consecutive_timeouts=0
	mgr._driver_nm="none"
	mgr._pi=None
	mgr._dt_cb=None
	mgr._dt_ev=threading.Event()
	mgr._stop_event=threading.Event()
	mgr.tare=lambda samples=21:True

	o_gp,o_hg,o_pg,o_hp,o_sl=lc_mod.GPIO,lc_mod.HAS_RPI_GPIO,lc_mod.pigpio,lc_mod.HAS_PIGPIO,lc_mod.time.sleep
	try:
		lc_mod.GPIO=_FastGPIO
		lc_mod.HAS_RPI_GPIO=True
		lc_mod.pigpio=_DeadPiMod()
		lc_mod.HAS_PIGPIO=True
		lc_mod.time.sleep=lambda s:sleeps.append(s)
		mgr._init_gpio()
		assert mgr._driver_nm=="rpi_gpio"
		sleeps.clear()
		ops.clear()
		state["started"]=False
		val=mgr.read_raw()
		assert val==12345
		assert len(ops)==50
		assert sleeps==[]
		mgr.cleanup()
		assert cleaned==[[6,5]]
	finally:
		lc_mod.GPIO=o_gp
		lc_mod.HAS_RPI_GPIO=o_hg
		lc_mod.pigpio=o_pg
		lc_mod.HAS_PIGPIO=o_hp
		lc_mod.time.sleep=o_sl

def test_async_ai_offload_idle_guard_and_realtime_telemetry():
	class _SlowDet:
		def __init__(self,ev:threading.Event)->None:self._ev=ev
		def predict(self,frame,w=0.0):
			self._ev.wait(timeout=1.0)
			return {"detected_class":"Fish","confidence":0.95,"detections":[]}
	class _StubScale:
		current_weight=120.0
		is_stable=True
		scale_online=True
		calibrated=True
		def read_filtered_weight(self):return self.current_weight
	class _StubCam:
		def get_frame(self):return np.zeros((16,16,3),dtype=np.uint8)
		def set_overlay_detections(self,_):pass
		def save_capture(self,*_,**__):return None

	ev=threading.Event()
	sc=_StubScale()
	sm=NutritionStationStateMachine(scale=sc,camera=_StubCam(),detector=_SlowDet(ev),lcd=None,session_active=True)
	t0=time.monotonic()
	assert sm.update(async_inspect=True)==StationState.STABILIZING.value
	st=sm.update(async_inspect=True)
	assert st==StationState.INSPECTING.value
	assert (time.monotonic()-t0)<0.1
	sc.current_weight=0.0
	sc.is_stable=False
	assert sm.update(async_inspect=True)==StationState.INSPECTING.value
	assert sm.update(async_inspect=True)==StationState.INSPECTING.value
	assert sm.update(async_inspect=True)==StationState.IDLE.value
	ev.set()
	time.sleep(0.05)
	assert sm.state==StationState.IDLE
	assert sm.current_inspection is None

	svc=object.__new__(StationService)
	svc._stop_event=threading.Event()
	svc._loop_ev=threading.Event()
	svc._ws_lock=threading.Lock()
	svc._last_ws_sig=None
	svc._last_ws_ts=0.0
	svc.state_machine=sm
	pushed=[]
	class _FakeHub:
		def broadcast_sync(self,msg):pushed.append(msg)
	svc.ws_hub=_FakeHub()
	sc.current_weight=55.2
	svc._on_scale_sample(55.2,True,False)
	assert svc._loop_ev.is_set()
	assert len(pushed)==1 and pushed[0]["event"]=="telemetry" and pushed[0]["data"]["weight_gram"]==55.2
