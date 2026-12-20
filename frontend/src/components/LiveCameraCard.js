/**
 * Khung Camera AI tỷ lệ chuẩn 4:3 (không cắt xén) + Thẻ 4 thông số nhận diện Real-time ngay bên dưới.
 */
export function renderLiveCameraCard(container, foodsList = []) {
  const optionsHtml = foodsList
    .map((f) => `<option value="${f.class_name}">${f.vietnamese_name} (${f.class_name})</option>`)
    .join("");

  container.innerHTML = `
    <div class="card">
      <div class="card-head">
        <h3 class="card-title">Camera AI</h3>
        <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
          <span id="cam-ai-badge" class="badge badge-info">Sẵn sàng</span>
          <button id="btn-inspect-now" class="btn btn-sm btn-primary" type="button">
            Nhận diện ngay
          </button>
        </div>
      </div>

      <div class="camera-box camera-compact">
        <img id="live-video-img" src="/video_feed" alt="Luồng Camera Kiểm Định" />
      </div>

      <div class="camera-meta-bar" style="margin-top:8px; font-size:13px;">
        <span id="cam-detect-summary">Đặt thực phẩm từ 15g để tự nhận diện.</span>
        <span id="cam-fps-badge" class="badge badge-neutral">640x480 | Sẵn sàng</span>
      </div>

      <div class="detect-grid-2">
        <div class="stat-tile">
          <div class="stat-tile-label" style="display:flex; justify-content:space-between; gap:6px;">
            <span>Nguyên liệu</span>
            <span class="tabular-nums" id="det-confidence" style="color:var(--brand); font-weight:700;">0.0%</span>
          </div>
          <div class="stat-tile-value" id="det-food-name">Chờ nhận diện</div>
          <div class="stat-tile-sub" id="det-food-en">Sẵn sàng</div>
        </div>

        <div class="stat-tile">
          <div class="stat-tile-label">Thành tiền ước tính</div>
          <div class="stat-tile-value tabular-nums" id="det-total-price" style="color:var(--brand);">0 đ</div>
          <div class="stat-tile-sub tabular-nums" id="det-unit-price">0 đ/kg</div>
        </div>
      </div>

      <div style="margin-top:10px; display:flex; align-items:center; gap:8px;">
        <label for="nt-food-select" style="font-size:13.5px; font-weight:600; color:var(--text-secondary); white-space:nowrap;">
          Đổi tên:
        </label>
        <select id="nt-food-select" class="select" style="flex:1; min-width:0; min-height:38px; font-size:14px;">
          <option value="">-- Tự động theo AI YOLO26n --</option>
          ${optionsHtml}
        </select>
      </div>
    </div>
  `;
}

export function updateLiveCameraCard(snapshot) {
  if (!snapshot) return;
  const insp = snapshot.current_inspection;
  const weightG = Number(snapshot.weight_gram || 0);

  const aiBadge = document.getElementById("cam-ai-badge");
  const fpsBadge = document.getElementById("cam-fps-badge");
  const summaryEl = document.getElementById("cam-detect-summary");
  const selectEl = document.getElementById("nt-food-select");

  const setText = (id, text) => {
    const el = document.getElementById(id);
    if (el) el.textContent = text;
  };

  setText("det-weight-g", `${weightG.toFixed(1)} g`);

  const isIdleEmpty = !insp || (snapshot.state === "IDLE" && weightG < 8.0);
  if (isIdleEmpty) {
    if (aiBadge) {
      aiBadge.className = "badge badge-info";
      aiBadge.textContent = snapshot.state === "STABILIZING" ? "Đang ổn định cân" : "Sẵn sàng";
    }
    if (fpsBadge) fpsBadge.textContent = "640x480 | Sẵn sàng";
    if (summaryEl) {
      summaryEl.textContent = "Đặt thực phẩm từ 15g để hệ thống tự động nhận diện.";
    }
    setText("det-food-name", "Chờ nhận diện");
    setText("det-food-en", "Sẵn sàng");
    setText("det-total-price", "0 đ");
    setText("det-unit-price", "0 đ/kg");
    setText("det-confidence", "0.0%");
    if (selectEl && document.activeElement !== selectEl) selectEl.value = "";
    return;
  }

  if (insp.warning) {
    if (aiBadge) {
      aiBadge.className = "badge badge-danger";
      aiBadge.textContent = insp.warning;
    }
    if (summaryEl) {
      summaryEl.innerHTML = `<span style="color:var(--danger); font-weight:700;">${insp.warning}</span>`;
    }
  } else {
    const qStatus = insp.quality_status || insp.quality?.status || "FRESH";
    if (aiBadge) {
      aiBadge.className =
        qStatus === "REJECTED" ? "badge badge-danger" : qStatus === "WARNING" ? "badge badge-warning" : "badge badge-success";
      aiBadge.textContent = `${insp.food_name_vi || insp.detected_class} (${Number(insp.confidence_percent || 0).toFixed(1)}%)`;
    }
    if (summaryEl) {
      summaryEl.innerHTML = `Mã lô: <strong>${insp.batch_code}</strong> | Engine: <strong>${String(insp.strategy || "ncnn").toUpperCase()}</strong>`;
    }
  }

  if (fpsBadge) {
    fpsBadge.textContent = `${insp.inference_time_ms || 0} ms | ${insp.fps || 0} FPS`;
  }

  setText("det-food-name", insp.food_name_vi || insp.detected_class || "Không xác định");
  setText("det-food-en", `${insp.food_name_en || insp.detected_class || "—"} | ${insp.nutrition?.food_group || "—"}`);

  const unitPrice = Number(insp.unit_price_per_kg || 0);
  const totalPrice = Number(insp.total_price_vnd || 0);
  setText("det-total-price", `${totalPrice.toLocaleString("vi-VN")} đ`);
  setText("det-unit-price", `Đơn giá: ${unitPrice.toLocaleString("vi-VN")} đ/kg`);

  setText("det-confidence", `${Number(insp.confidence_percent ?? (insp.confidence || 0) * 100).toFixed(1)}%`);

  if (selectEl && document.activeElement !== selectEl && insp.food_name_en) {
    selectEl.value = insp.food_name_en;
  }
}
