import { apiClient } from "../services/apiClient.js";
import { initSubtabs } from "../components/subtabs.js";
const esc=(s)=>String(s??"").replace(/[&<>"']/g,(c)=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
export class AITrainingPage{
	constructor(toast){
		this.toast=toast;
		this.foods=[];
		this.overview=null;
		this.versions=[];
		this.samples=[];
		this.tabStatus="PENDING";
		this.filterClass="";
		this.selectedClass="Fish";
		this.pollTimer=null;
		this.mounted=false;
	}
	unmount(){
		this.mounted=false;
		if(this.pollTimer){
			clearInterval(this.pollTimer);
			this.pollTimer=null;
		}
	}
	_clsOptions(selected=""){
		return this.foods.map((f)=>`<option value="${esc(f.class_name)}" ${f.class_name===selected?"selected":""}>${esc(f.vietnamese_name)} (${esc(f.class_name)})${f.is_custom?" [Mới]":""}</option>`).join("");
	}
	async mount(rootEl){
		this.mounted=true;
		rootEl.innerHTML=`
			<div>
				<div class="kpi-grid compact">
					<div class="stat-tile">
						<div class="stat-tile-label">Phiên bản mô hình đang chạy</div>
						<div class="stat-tile-value" id="ai-kpi-active">YOLO26n-cls v5</div>
						<div class="stat-tile-sub" id="ai-kpi-backend">Backend: —</div>
					</div>
					<div class="stat-tile">
						<div class="stat-tile-label">Ảnh chờ duyệt từ trạm cân</div>
						<div class="stat-tile-value tabular-nums" id="ai-kpi-pending">0</div>
						<div class="stat-tile-sub">Ưu tiên các mẫu thủ kho sửa nhãn</div>
					</div>
					<div class="stat-tile">
						<div class="stat-tile-label">Ảnh đã duyệt sẵn sàng train</div>
						<div class="stat-tile-value tabular-nums" id="ai-kpi-approved">0</div>
						<div class="stat-tile-sub" id="ai-kpi-classes">0 / 64 lớp có mẫu</div>
					</div>
					<div class="stat-tile">
						<div class="stat-tile-label">Phiên bản đã lưu trên Pi 4</div>
						<div class="stat-tile-value tabular-nums" id="ai-kpi-versions">1</div>
						<div class="stat-tile-sub">Chuyển đổi nóng không cần khởi động lại</div>
					</div>
				</div>
				<div class="subtab-bar" role="tablist" aria-label="Phân khu huấn luyện AI">
					<button class="subtab-btn active" data-subtab="data" type="button">Dữ liệu &amp; Class mới</button>
					<button class="subtab-btn" data-subtab="train" type="button">Huấn luyện trên Pi</button>
					<button class="subtab-btn" data-subtab="versions" type="button">Phiên bản mô hình</button>
				</div>
				<section class="subtab-panel" data-subtab="data" style="display:flex;flex-direction:column;gap:14px;">
				<div class="card">
					<div class="card-head">
						<h3 class="card-title">Thêm Class Thực Phẩm Mới</h3>
						<span class="badge badge-info" id="ai-cls-total-badge">64 lớp</span>
					</div>
					<form id="ai-new-class-form" style="display:flex;flex-direction:column;gap:12px;">
						<div style="display:grid;grid-template-columns:1fr 1fr auto;gap:10px;align-items:end;">
							<div>
								<label for="ai-new-en" style="display:block;font-size:14px;font-weight:700;margin-bottom:4px;">Tên nhãn AI (bắt buộc)</label>
								<input id="ai-new-en" class="input" style="width:100%;" placeholder="vd: Tofu, Salmon, Duck" required />
							</div>
							<div>
								<label for="ai-new-vi" style="display:block;font-size:14px;font-weight:700;margin-bottom:4px;">Tên tiếng Việt (tùy chọn)</label>
								<input id="ai-new-vi" class="input" style="width:100%;" placeholder="vd: Đậu phụ, Cá hồi" />
							</div>
							<button class="btn btn-green" type="submit">+ Thêm class mới</button>
						</div>
						<details class="ai-adv-box">
							<summary>Thông số dinh dưỡng &amp; đơn giá tùy chọn (per 100g)</summary>
							<div class="ai-adv-grid">
								<div>
									<label style="display:block;font-size:13.5px;font-weight:700;margin-bottom:4px;">Nhóm thực phẩm</label>
									<input id="ai-new-grp" class="input" style="width:100%;" value="Thực phẩm mới" />
								</div>
								<div>
									<label style="display:block;font-size:13.5px;font-weight:700;margin-bottom:4px;">Đơn giá (đ/kg)</label>
									<input id="ai-new-price" type="number" class="input" style="width:100%;" value="0" min="0" step="1000" />
								</div>
								<div>
									<label style="display:block;font-size:13.5px;font-weight:700;margin-bottom:4px;">Năng lượng (Kcal)</label>
									<input id="ai-new-kcal" type="number" class="input" style="width:100%;" value="0" min="0" step="0.1" />
								</div>
								<div>
									<label style="display:block;font-size:13.5px;font-weight:700;margin-bottom:4px;">Chất đạm (g)</label>
									<input id="ai-new-pro" type="number" class="input" style="width:100%;" value="0" min="0" step="0.1" />
								</div>
								<div>
									<label style="display:block;font-size:13.5px;font-weight:700;margin-bottom:4px;">Chất béo (g)</label>
									<input id="ai-new-fat" type="number" class="input" style="width:100%;" value="0" min="0" step="0.1" />
								</div>
								<div>
									<label style="display:block;font-size:13.5px;font-weight:700;margin-bottom:4px;">Tinh bột (g)</label>
									<input id="ai-new-carb" type="number" class="input" style="width:100%;" value="0" min="0" step="0.1" />
								</div>
								<div>
									<label style="display:block;font-size:13.5px;font-weight:700;margin-bottom:4px;">Chất xơ (g)</label>
									<input id="ai-new-fib" type="number" class="input" style="width:100%;" value="0" min="0" step="0.1" />
								</div>
								<div>
									<label style="display:block;font-size:13.5px;font-weight:700;margin-bottom:4px;">Tỷ lệ ăn được (%)</label>
									<input id="ai-new-edible" type="number" class="input" style="width:100%;" value="100" min="1" max="100" step="1" />
								</div>
							</div>
						</details>
					</form>
					<div id="ai-custom-cls-list" class="ai-chip-row" style="margin-top:12px;"></div>
				</div>
				<div class="grid-2">
					<div class="card">
						<div class="card-head">
							<h3 class="card-title">Thu Thập Dữ Liệu Mẫu</h3>
							<span class="badge badge-info" id="ai-collect-badge">Từ 1 ảnh trở lên</span>
						</div>
						<div style="display:flex;flex-direction:column;gap:12px;">
							<div>
								<label for="ai-class-select" style="display:block;font-size:14.5px;font-weight:700;margin-bottom:4px;">Chọn loại thực phẩm cần gán nhãn</label>
								<select id="ai-class-select" class="select" style="width:100%;"></select>
							</div>
							<div class="camera-box camera-compact">
								<img src="/video_feed" alt="Camera trạm cân trực tiếp" />
							</div>
							<div style="display:flex;flex-wrap:wrap;gap:10px;">
								<button id="btn-ai-capture" class="btn btn-green" type="button">Chụp ảnh từ Camera trạm</button>
								<label class="btn btn-outline" for="ai-upload-input" style="margin:0;">Chọn ảnh từ thiết bị</label>
								<input id="ai-upload-input" type="file" accept="image/*" multiple style="display:none;" />
								<button id="btn-ai-upload" class="btn btn-primary" type="button" disabled>Tải ảnh lên tập train</button>
							</div>
							<div id="ai-upload-note" style="font-size:14px;color:var(--text-muted);">Chưa chọn tệp ảnh nào.</div>
							<div>
								<div style="font-size:14px;font-weight:700;color:var(--text-secondary);margin-bottom:6px;">Phân bố ảnh đã duyệt theo lớp</div>
								<div id="ai-class-chips" class="ai-chip-row"></div>
							</div>
						</div>
					</div>
					<div class="card">
						<div class="card-head">
							<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
								<h3 class="card-title">Kho Dữ Liệu Mẫu</h3>
								<button id="tab-sam-pending" class="btn btn-sm btn-primary" type="button">Chờ duyệt</button>
								<button id="tab-sam-approved" class="btn btn-sm btn-outline" type="button">Đã duyệt</button>
							</div>
							<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
								<select id="ai-sam-filter" class="select" style="min-height:36px;"></select>
								<button id="btn-ai-refresh-sam" class="btn btn-sm btn-outline" type="button">Làm mới</button>
							</div>
						</div>
						<div id="ai-samples-grid" class="ai-sample-grid" style="max-height:460px;overflow-y:auto;"></div>
					</div>
				</div>
				</section>
				<section class="subtab-panel is-hidden" data-subtab="train">
					<div class="grid-2">
						<div class="card">
							<div class="card-head">
								<h3 class="card-title">Huấn Luyện Tinh Chỉnh Trên Thiết Bị</h3>
								<span class="badge badge-info">NCNN Edge</span>
							</div>
							<div style="display:flex;flex-direction:column;gap:14px;flex:1;">
								<p style="margin:0;font-size:15px;color:var(--text-secondary);">
									Hệ thống dùng chính NCNN rút trích đặc trưng trên Raspberry Pi 4, tự mở rộng đầu ra cho class mới từ 1 ảnh trở lên và giữ ổn định 64 lớp cũ.
								</p>
								<details class="ai-adv-box" open>
									<summary>Cài đặt nâng cao</summary>
									<div class="ai-adv-grid">
										<div>
											<label style="display:block;font-size:13.5px;font-weight:700;margin-bottom:4px;">Tên phiên bản mới</label>
											<input id="ai-cfg-name" class="input" style="width:100%;" placeholder="Tự động theo thời gian nếu để trống" />
										</div>
										<div>
											<label style="display:block;font-size:13.5px;font-weight:700;margin-bottom:4px;">Phiên bản nền xuất phát</label>
											<select id="ai-cfg-base" class="select" style="width:100%;"></select>
										</div>
										<div>
											<label style="display:block;font-size:13.5px;font-weight:700;margin-bottom:4px;">Số Epoch (1 - 100)</label>
											<input id="ai-cfg-epochs" type="number" class="input" style="width:100%;" value="25" min="1" max="100" />
										</div>
										<div>
											<label style="display:block;font-size:13.5px;font-weight:700;margin-bottom:4px;">Learning rate</label>
											<input id="ai-cfg-lr" type="number" class="input" style="width:100%;" value="0.001" step="0.0002" min="0.00001" max="0.1" />
										</div>
										<div>
											<label style="display:block;font-size:13.5px;font-weight:700;margin-bottom:4px;">Hệ số giữ tri thức cũ</label>
											<input id="ai-cfg-anchor" type="number" class="input" style="width:100%;" value="0.05" step="0.01" min="0" max="5" />
										</div>
										<div>
											<label style="display:block;font-size:13.5px;font-weight:700;margin-bottom:4px;">Tỷ lệ kiểm chứng (Val)</label>
											<input id="ai-cfg-val" type="number" class="input" style="width:100%;" value="0.2" step="0.05" min="0" max="0.5" />
										</div>
									</div>
									<label style="display:flex;align-items:center;gap:8px;margin-top:10px;font-size:14px;font-weight:600;">
										<input id="ai-cfg-auto" type="checkbox" /> Tự động kích hoạt nếu độ chính xác tập kiểm chứng tăng hoặc giữ nguyên
									</label>
								</details>
								<button id="btn-ai-train" class="btn btn-lg btn-primary" type="button" style="margin-top:auto;">Bắt đầu Fine-tune</button>
							</div>
						</div>

						<div class="card">
							<div class="card-head">
								<h3 class="card-title">Tiến Trình &amp; Nhật Ký Huấn Luyện</h3>
								<span id="ai-job-badge" class="badge badge-neutral">Sẵn sàng</span>
							</div>
							<div style="display:flex;flex-direction:column;gap:14px;flex:1;">
								<div>
									<div style="display:flex;justify-content:space-between;font-size:14px;font-weight:600;margin-bottom:6px;">
										<span id="ai-job-msg">Chưa chạy lượt huấn luyện nào</span>
										<span id="ai-job-pct" class="tabular-nums">0%</span>
									</div>
									<div class="ai-progress-track">
										<div id="ai-job-bar" class="ai-progress-fill" style="width:0%;"></div>
									</div>
								</div>
								<div id="ai-job-logs" class="ai-log-box" style="flex:1;min-height:220px;">Sẵn sàng nhận lệnh huấn luyện.</div>
							</div>
						</div>
					</div>
				</section>
				<section class="subtab-panel is-hidden" data-subtab="versions">
				<div class="card">
					<div class="card-head">
						<h3 class="card-title">Quản Lý Phiên Bản Mô Hình</h3>
						<button id="btn-ai-refresh-ver" class="btn btn-sm btn-outline" type="button">Làm mới</button>
					</div>
					<div class="table-wrap">
						<table>
							<thead>
								<tr>
									<th>Phiên bản</th>
									<th>Nền</th>
									<th>Số lớp</th>
									<th>Mẫu (Train / Val)</th>
									<th>Độ chính xác</th>
									<th>Epochs</th>
									<th>Thời gian</th>
									<th>Trạng thái</th>
									<th>Thao tác</th>
								</tr>
							</thead>
							<tbody id="ai-versions-tbody"></tbody>
						</table>
					</div>
				</div>
				</section>
			</div>
		`;
		initSubtabs(rootEl,"data");
		this._bindEvents();
		await this.refreshAll();
	}
	onTrainingEvent(msg){
		if(!this.mounted||!msg?.data)return;
		if(msg.event==="ai_train_progress"){
			this._renderJob(msg.data);
			if(msg.data.state==="completed"||msg.data.state==="failed"){
				this.stopPolling();
				this.refreshAll();
			}
		}else if(msg.event==="ai_version_changed"){
			this.refreshAll();
		}
	}
	startPolling(){
		if(this.pollTimer)return;
		this.pollTimer=setInterval(async()=>{
			if(!this.mounted){this.stopPolling();return;}
			try{
				const job=await apiClient.getAiTrainStatus();
				this._renderJob(job);
				if(job.state!=="running"){
					this.stopPolling();
					await this.refreshAll();
				}
			}catch{this.stopPolling();}
		},1200);
	}
	stopPolling(){
		if(this.pollTimer){
			clearInterval(this.pollTimer);
			this.pollTimer=null;
		}
	}
	async refreshAll(){
		await this.refreshClasses();
		await Promise.all([this.refreshOverview(),this.refreshSamples(),this.refreshVersions()]);
	}
	async refreshClasses(){
		try{
			const res=await apiClient.getAiClasses();
			this.foods=res.items||[];
			if(!this.foods.some((f)=>f.class_name===this.selectedClass)&&this.foods.length){
				this.selectedClass=this.foods[0].class_name;
			}
			const sel=document.getElementById("ai-class-select");
			if(sel)sel.innerHTML=this._clsOptions(this.selectedClass);
			const flt=document.getElementById("ai-sam-filter");
			if(flt)flt.innerHTML=`<option value="">Tất cả ${this.foods.length} lớp</option>`+this._clsOptions(this.filterClass);
			const badge=document.getElementById("ai-cls-total-badge");
			if(badge)badge.textContent=`${this.foods.length} lớp`;
			this._renderCustomClasses();
		}catch(e){
			this.toast(`Không tải được danh sách class: ${e.message}`,"error");
		}
	}
	_renderCustomClasses(){
		const el=document.getElementById("ai-custom-cls-list");
		if(!el)return;
		const custom=this.foods.filter((f)=>f.is_custom);
		if(!custom.length){
			el.innerHTML=`<span style="font-size:14px;color:var(--text-muted);">Chưa có class mới nào ngoài 64 lớp gốc.</span>`;
			return;
		}
		el.innerHTML=custom.map((f)=>`
			<div class="badge ${f.in_active_model?"badge-success":"badge-warning"}" style="gap:8px;padding:6px 10px;">
				<span>${esc(f.vietnamese_name)} (${esc(f.class_name)}) - ${f.sample_count} ảnh${f.in_active_model?" | Đã kích hoạt":" | Chờ train"}</span>
				<button type="button" class="btn btn-sm btn-outline cls-pick-btn" data-cls="${esc(f.class_name)}" style="min-height:28px;padding:2px 8px;font-size:12.5px;">Chọn</button>
				<button type="button" class="btn btn-sm btn-danger cls-del-btn" data-id="${f.id}" data-cls="${esc(f.class_name)}" style="min-height:28px;padding:2px 8px;font-size:12.5px;">Xóa</button>
			</div>
		`).join("");
		el.querySelectorAll(".cls-pick-btn").forEach((btn)=>{
			btn.addEventListener("click",()=>{
				this.selectedClass=btn.dataset.cls;
				const sel=document.getElementById("ai-class-select");
				if(sel)sel.value=this.selectedClass;
				this.toast(`Đã chọn lớp ${this.selectedClass} để thu thập ảnh`,"info");
			});
		});
		el.querySelectorAll(".cls-del-btn").forEach((btn)=>{
			btn.addEventListener("click",async()=>{
				try{
					await apiClient.deleteAiClass(btn.dataset.id);
					this.toast(`Đã xóa class ${btn.dataset.cls}`,"info");
					await this.refreshAll();
				}catch(e){this.toast(e.message,"error");}
			});
		});
	}
	async refreshOverview(){
		try{
			const ov=await apiClient.getAiOverview();
			this.overview=ov;
			const act=ov.active_version;
			const det=ov.detector||{};
			const cnt=ov.counts||{};
			const setT=(id,txt)=>{const e=document.getElementById(id);if(e)e.textContent=txt;};
			setT("ai-kpi-active",act?act.name:"YOLO26n-cls v5");
			setT("ai-kpi-backend",`Backend: ${String(det.backend||"mock").toUpperCase()} | ${det.classes_count||64} lớp | ${det.input_size||224}x${det.input_size||224}`);
			setT("ai-kpi-pending",String(cnt.pending??0));
			setT("ai-kpi-approved",String(cnt.approved??0));
			setT("ai-kpi-classes",`${cnt.classes_with_data??0} / ${ov.total_classes||64} lớp có mẫu`);
			setT("ai-kpi-versions",String(ov.versions_count??1));
			this._renderClassChips(cnt.per_class||{});
			if(ov.job){
				this._renderJob(ov.job);
				if(ov.job.state==="running")this.startPolling();
			}
		}catch(e){
			this.toast(`Không tải được tổng quan AI: ${e.message}`,"error");
		}
	}
	_renderClassChips(perClass){
		const el=document.getElementById("ai-class-chips");
		if(!el)return;
		const keys=Object.keys(perClass);
		if(!keys.length){
			el.innerHTML=`<span style="font-size:14px;color:var(--text-muted);">Chưa có ảnh đã duyệt. Hãy chụp từ camera, duyệt ảnh trạm cân hoặc tải ảnh lên.</span>`;
			return;
		}
		el.innerHTML=keys.map((k)=>`<button type="button" class="ai-chip ${this.selectedClass===k?"active":""}" data-cls="${esc(k)}">${esc(k)}: ${perClass[k]}</button>`).join("");
		el.querySelectorAll(".ai-chip").forEach((btn)=>{
			btn.addEventListener("click",()=>{
				this.selectedClass=btn.dataset.cls;
				const sel=document.getElementById("ai-class-select");
				if(sel)sel.value=this.selectedClass;
				this._renderClassChips(perClass);
			});
		});
	}
	_renderJob(job){
		if(!job)return;
		const badge=document.getElementById("ai-job-badge");
		const msgEl=document.getElementById("ai-job-msg");
		const pctEl=document.getElementById("ai-job-pct");
		const barEl=document.getElementById("ai-job-bar");
		const logEl=document.getElementById("ai-job-logs");
		const btn=document.getElementById("btn-ai-train");
		const st=job.state||"idle";
		if(badge){
			badge.className=st==="running"?"badge badge-warning":st==="completed"?"badge badge-success":st==="failed"?"badge badge-danger":"badge badge-neutral";
			badge.textContent=st==="running"?"Đang huấn luyện":st==="completed"?"Hoàn tất":st==="failed"?"Thất bại":"Sẵn sàng";
		}
		if(msgEl)msgEl.textContent=job.message||"Sẵn sàng";
		const pct=Math.max(0,Math.min(100,Number(job.progress_pct||0)));
		if(pctEl)pctEl.textContent=`${pct}%`;
		if(barEl)barEl.style.width=`${pct}%`;
		if(logEl&&Array.isArray(job.logs)&&job.logs.length){
			logEl.textContent=job.logs.join("\n");
			logEl.scrollTop=logEl.scrollHeight;
		}
		if(btn)btn.disabled=st==="running";
	}
	async refreshSamples(){
		try{
			const res=await apiClient.getAiSamples(this.tabStatus,this.filterClass,200);
			this.samples=res.items||[];
			this._renderSamples();
		}catch(e){
			this.toast(`Không tải được danh sách ảnh: ${e.message}`,"error");
		}
	}
	_renderSamples(){
		const grid=document.getElementById("ai-samples-grid");
		if(!grid)return;
		if(!this.samples.length){
			grid.innerHTML=`<div style="grid-column:1/-1;color:var(--text-muted);padding:12px 0;">Không có ảnh nào trong mục ${this.tabStatus==="PENDING"?"chờ duyệt":"đã duyệt"}.</div>`;
			return;
		}
		const srcLabel=(s)=>s==="STATION_OVERRIDE"?"Thủ kho sửa nhãn":s==="STATION_AUTO"?"Trạm cân tự lưu":s==="ADMIN_CAMERA"?"Camera Admin":"Tải lên";
		const srcBadge=(s)=>s==="STATION_OVERRIDE"?"badge-warning":s==="ADMIN_CAMERA"?"badge-info":"badge-neutral";
		grid.innerHTML=this.samples.map((sam)=>{
			const opts=this._clsOptions(sam.label_class);
			const aiMeta=sam.ai_class?`AI gốc: ${esc(sam.ai_class)} ${Math.round(Number(sam.ai_conf||0)*100)}%`:"Mẫu gán nhãn trực tiếp";
			return `
				<div class="ai-sample-card" data-sam-id="${esc(sam.id)}">
					<img class="ai-sample-thumb" src="${esc(sam.image_url)}" alt="${esc(sam.label_class)}" loading="lazy" />
					<div class="ai-sample-body">
						<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">
							<span class="badge ${srcBadge(sam.source)}">${srcLabel(sam.source)}</span>
							<span style="font-size:12.5px;color:var(--text-muted);">${esc(sam.created_at||"").slice(0,16).replace("T"," ")}</span>
						</div>
						<div style="font-size:13.5px;color:var(--text-secondary);">${aiMeta}</div>
						<select class="select sam-cls-sel" style="min-height:38px;font-size:14px;">${opts}</select>
						<div style="display:flex;gap:6px;flex-wrap:wrap;">
							${sam.status==="PENDING"?`<button class="btn btn-sm btn-green sam-approve-btn" style="flex:1;" type="button">Duyệt</button>`:`<button class="btn btn-sm btn-outline sam-save-btn" style="flex:1;" type="button">Lưu nhãn</button>`}
							<button class="btn btn-sm btn-danger sam-del-btn" type="button">Xóa</button>
						</div>
					</div>
				</div>
			`;
		}).join("");
		grid.querySelectorAll(".ai-sample-card").forEach((card)=>{
			const id=card.dataset.samId;
			const getLbl=()=>card.querySelector(".sam-cls-sel")?.value;
			card.querySelector(".sam-approve-btn")?.addEventListener("click",async()=>{
				try{
					await apiClient.reviewAiSample(id,{label_class:getLbl(),status:"APPROVED"});
					this.toast("Đã duyệt ảnh vào tập huấn luyện","success");
					await this.refreshAll();
				}catch(e){this.toast(e.message,"error");}
			});
			card.querySelector(".sam-save-btn")?.addEventListener("click",async()=>{
				try{
					await apiClient.reviewAiSample(id,{label_class:getLbl(),status:"APPROVED"});
					this.toast("Đã cập nhật nhãn ảnh","success");
					await this.refreshAll();
				}catch(e){this.toast(e.message,"error");}
			});
			card.querySelector(".sam-del-btn")?.addEventListener("click",async()=>{
				try{
					await apiClient.deleteAiSample(id);
					this.toast("Đã xóa mẫu ảnh","info");
					await this.refreshAll();
				}catch(e){this.toast(e.message,"error");}
			});
		});
	}
	async refreshVersions(){
		try{
			const res=await apiClient.getAiVersions();
			this.versions=res.items||[];
			this._renderVersions();
		}catch(e){
			this.toast(`Không tải được danh sách phiên bản: ${e.message}`,"error");
		}
	}
	_renderVersions(){
		const tbody=document.getElementById("ai-versions-tbody");
		const baseSel=document.getElementById("ai-cfg-base");
		if(baseSel){
			const prev=baseSel.value;
			baseSel.innerHTML=this.versions.map((v)=>`<option value="${esc(v.id)}">${esc(v.name)} (${v.num_classes||64} lớp)</option>`).join("");
			if(prev&&this.versions.some((v)=>v.id===prev))baseSel.value=prev;
			else{
				const b=this.versions.find((v)=>v.is_base)||this.versions[0];
				if(b)baseSel.value=b.id;
			}
		}
		if(!tbody)return;
		if(!this.versions.length){
			tbody.innerHTML=`<tr><td colspan="9">Chưa có phiên bản nào.</td></tr>`;
			return;
		}
		tbody.innerHTML=this.versions.map((v)=>{
			const splitLbl=v.metrics?.eval_split==="train"?"Train":"Val";
			const accTxt=(v.val_acc_before!==null&&v.val_acc_after!==null)
				?`${splitLbl}: ${(Number(v.val_acc_before)*100).toFixed(1)}% -> ${(Number(v.val_acc_after)*100).toFixed(1)}%`
				:"Bản gốc chuẩn";
			const samTxt=v.is_base?"Gốc":`${v.train_count} / ${v.val_count}`;
			const nCls=v.num_classes||64;
			const stBadge=v.is_active?`<span class="badge badge-success">Đang dùng</span>`:`<span class="badge badge-neutral">Đã lưu</span>`;
			return `
				<tr>
					<td><strong>${esc(v.name)}</strong><div style="font-size:12.5px;color:var(--text-muted);">${esc(v.id)}</div></td>
					<td>${esc(v.base_version)}</td>
					<td class="tabular-nums"><strong>${nCls}</strong></td>
					<td class="tabular-nums">${samTxt}</td>
					<td class="tabular-nums">${accTxt}</td>
					<td class="tabular-nums">${v.epochs}</td>
					<td class="tabular-nums">${esc(v.created_at||"").slice(0,16).replace("T"," ")}</td>
					<td>${stBadge}</td>
					<td>
						<div style="display:flex;gap:6px;flex-wrap:wrap;">
							<button class="btn btn-sm ${v.is_active?"btn-outline":"btn-green"} ver-act-btn" data-id="${esc(v.id)}" ${v.is_active?"disabled":""} type="button">${v.is_active?"Đang chạy":"Kích hoạt"}</button>
							<button class="btn btn-sm btn-danger ver-del-btn" data-id="${esc(v.id)}" ${v.is_active||v.is_base?"disabled":""} type="button">Xóa</button>
						</div>
					</td>
				</tr>
			`;
		}).join("");
		tbody.querySelectorAll(".ver-act-btn").forEach((btn)=>{
			btn.addEventListener("click",async()=>{
				btn.disabled=true;
				try{
					const res=await apiClient.activateAiVersion(btn.dataset.id);
					this.toast(`Đã chuyển sang mô hình: ${res.version?.name||btn.dataset.id}`,"success");
					await this.refreshAll();
				}catch(e){
					this.toast(e.message,"error");
					btn.disabled=false;
				}
			});
		});
		tbody.querySelectorAll(".ver-del-btn").forEach((btn)=>{
			btn.addEventListener("click",async()=>{
				try{
					await apiClient.deleteAiVersion(btn.dataset.id);
					this.toast("Đã xóa phiên bản mô hình","info");
					await this.refreshAll();
				}catch(e){this.toast(e.message,"error");}
			});
		});
	}
	_bindEvents(){
		document.getElementById("ai-new-class-form")?.addEventListener("submit",async(e)=>{
			e.preventDefault();
			const enEl=document.getElementById("ai-new-en");
			const viEl=document.getElementById("ai-new-vi");
			const payload={
				class_name:enEl?.value||"",
				vietnamese_name:viEl?.value||"",
				food_group:document.getElementById("ai-new-grp")?.value||"Thực phẩm mới",
				unit_price_vnd_per_kg:Number(document.getElementById("ai-new-price")?.value||0),
				energy_kcal:Number(document.getElementById("ai-new-kcal")?.value||0),
				protein_g:Number(document.getElementById("ai-new-pro")?.value||0),
				fat_g:Number(document.getElementById("ai-new-fat")?.value||0),
				carbohydrate_g:Number(document.getElementById("ai-new-carb")?.value||0),
				fiber_g:Number(document.getElementById("ai-new-fib")?.value||0),
				edible_portion_percent:Number(document.getElementById("ai-new-edible")?.value||100),
			};
			try{
				const res=await apiClient.createAiClass(payload);
				this.selectedClass=res.food.class_name;
				if(enEl)enEl.value="";
				if(viEl)viEl.value="";
				this.toast(`Đã thêm class mới: ${res.food.vietnamese_name} (${res.food.class_name})`,"success");
				await this.refreshAll();
			}catch(err){this.toast(err.message,"error");}
		});
		document.getElementById("ai-class-select")?.addEventListener("change",(e)=>{
			this.selectedClass=e.target.value;
			this._renderClassChips(this.overview?.counts?.per_class||{});
		});
		document.getElementById("btn-ai-capture")?.addEventListener("click",async()=>{
			const btn=document.getElementById("btn-ai-capture");
			if(btn)btn.disabled=true;
			try{
				await apiClient.captureAiSample(this.selectedClass);
				this.toast(`Đã chụp mẫu cho lớp ${this.selectedClass}`,"success");
				await this.refreshAll();
			}catch(e){this.toast(e.message,"error");}
			finally{if(btn)btn.disabled=false;}
		});
		const fileIn=document.getElementById("ai-upload-input");
		const upBtn=document.getElementById("btn-ai-upload");
		const noteEl=document.getElementById("ai-upload-note");
		fileIn?.addEventListener("change",()=>{
			const n=fileIn.files?.length||0;
			if(upBtn)upBtn.disabled=n===0;
			if(noteEl)noteEl.textContent=n?`Đã chọn ${n} tệp ảnh sẵn sàng tải lên lớp ${this.selectedClass}.`:"Chưa chọn tệp ảnh nào.";
		});
		upBtn?.addEventListener("click",async()=>{
			const files=fileIn?.files;
			if(!files?.length)return;
			upBtn.disabled=true;
			try{
				const res=await apiClient.uploadAiSamples(this.selectedClass,files);
				this.toast(`Đã tải lên ${res.uploaded} ảnh cho lớp ${this.selectedClass}`,"success");
				if(fileIn)fileIn.value="";
				if(noteEl)noteEl.textContent="Chưa chọn tệp ảnh nào.";
				await this.refreshAll();
			}catch(e){
				this.toast(e.message,"error");
				upBtn.disabled=false;
			}
		});
		document.getElementById("btn-ai-train")?.addEventListener("click",async()=>{
			const payload={
				version_name:document.getElementById("ai-cfg-name")?.value||"",
				base_version_id:document.getElementById("ai-cfg-base")?.value||"v5_base",
				epochs:Number(document.getElementById("ai-cfg-epochs")?.value||25),
				learning_rate:Number(document.getElementById("ai-cfg-lr")?.value||0.001),
				anchor_lambda:Number(document.getElementById("ai-cfg-anchor")?.value||0.05),
				val_ratio:Number(document.getElementById("ai-cfg-val")?.value||0.2),
				auto_activate:Boolean(document.getElementById("ai-cfg-auto")?.checked),
			};
			try{
				const res=await apiClient.startAiTrain(payload);
				this._renderJob(res.job);
				this.startPolling();
				this.toast("Đã bắt đầu fine-tune trên thiết bị","info");
			}catch(e){this.toast(e.message,"error");}
		});
		const setTab=(st)=>{
			this.tabStatus=st;
			const pBtn=document.getElementById("tab-sam-pending");
			const aBtn=document.getElementById("tab-sam-approved");
			if(pBtn)pBtn.className=`btn btn-sm ${st==="PENDING"?"btn-primary":"btn-outline"}`;
			if(aBtn)aBtn.className=`btn btn-sm ${st==="APPROVED"?"btn-primary":"btn-outline"}`;
			this.refreshSamples();
		};
		document.getElementById("tab-sam-pending")?.addEventListener("click",()=>setTab("PENDING"));
		document.getElementById("tab-sam-approved")?.addEventListener("click",()=>setTab("APPROVED"));
		document.getElementById("ai-sam-filter")?.addEventListener("change",(e)=>{
			this.filterClass=e.target.value;
			this.refreshSamples();
		});
		document.getElementById("btn-ai-refresh-sam")?.addEventListener("click",()=>this.refreshSamples());
		document.getElementById("btn-ai-refresh-ver")?.addEventListener("click",()=>this.refreshVersions());
	}
}
