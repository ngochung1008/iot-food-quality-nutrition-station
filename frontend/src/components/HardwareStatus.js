/**
 * Component sơ đồ kết nối phần cứng Raspberry Pi 4 (Camera, HX711, LCD I2C, NCNN AI).
 */
function nodeClass(status) {
  if (!status) return "";
  if (status.includes("MOCK")) return "mock";
  if (status === "PASS") return "ok";
  return "fail";
}

function badgeClass(status) {
  if (!status) return "badge-info";
  if (status.includes("MOCK")) return "badge-warning";
  if (status === "PASS") return "badge-success";
  return "badge-danger";
}

export function renderHardwareStatus(container, hwData) {
  if (!hwData) {
    container.innerHTML = `<div class="card">Đang tải thông số phần cứng...</div>`;
    return;
  }

  const cam = hwData.camera || {};
  const hx = hwData.hx711 || {};
  const lcd = hwData.lcd || {};
  const ai = hwData.ai || {};
  const gpioPanel = hwData.gpio_panel || {};

  const camD = cam.details || {};
  const hxD = hx.details || {};
  const lcdD = lcd.details || {};
  const aiF = ai.files || {};
  const gpioPins = gpioPanel.pins || {};
  const leds = gpioPanel.leds || hwData.leds || {};

  container.innerHTML = `
    <div class="card">
      <div class="card-head">
        <h3 class="card-title">Sơ Đồ Kết Nối &amp; Kiểm Định Phần Cứng Raspberry Pi 4</h3>
        <div style="display:flex; gap:8px; align-items:center;">
          <span class="badge ${badgeClass(hwData.overall)}">TỔNG THỂ: ${hwData.overall}</span>
          <button id="btn-refresh-hw" class="btn btn-sm btn-primary" type="button">Kiểm tra lại</button>
        </div>
      </div>

      <div class="topo-diagram">
        <div style="display:flex; flex-direction:column; gap:12px;">
          <div class="hw-node ${nodeClass(hx.status)}">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
              <strong>Loadcell 5kg + HX711</strong>
              <span class="badge ${badgeClass(hx.status)}">${hx.status}</span>
            </div>
            <div style="font-size:14.5px; color:var(--text-secondary);">
              <div>Chân GPIO BCM: <strong>DT=GPIO${hxD.dt_pin ?? 5}</strong>, <strong>SCK=GPIO${hxD.sck_pin ?? 6}</strong> (3.3V)</div>
              <div>Trọng lượng hiện tại: <strong class="tabular-nums">${Number(hx.last_grams || 0).toFixed(1)} g</strong></div>
              <div>Hệ số <code>scale_ratio</code>: <strong>${hxD.scale_ratio ?? "—"}</strong></div>
              <div style="margin-top:4px; color:var(--text-muted);">${hx.message || ""}</div>
            </div>
          </div>

          <div class="hw-node ${nodeClass(cam.status)}">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
              <strong>USB Camera (UVC)</strong>
              <span class="badge ${badgeClass(cam.status)}">${cam.status}</span>
            </div>
            <div style="font-size:14.5px; color:var(--text-secondary);">
              <div>Thiết bị: <strong>${camD.device || "/dev/video0"}</strong> (Index ${camD.index ?? 0})</div>
              <div>Chuẩn luồng: <strong>${camD.resolution || "640x480"} @ ${camD.fps || 30}fps (${camD.fourcc || "MJPG"})</strong></div>
              <div style="margin-top:4px; color:var(--text-muted);">${cam.message || ""}</div>
            </div>
          </div>
        </div>

        <div class="pi-core-box">
          <div style="font-weight:800; font-size:15px;">RASPBERRY PI 4</div>
          <div style="font-size:14px; color:#94A3B8; margin-bottom:10px;">ARM Cortex-A72 | Edge Node</div>
          <span class="badge ${hwData.mock_hardware ? "badge-warning" : "badge-success"}">
            ${hwData.mock_hardware ? "MOCK_HARDWARE=True" : "REAL HARDWARE"}
          </span>
          <div style="margin-top:12px; font-size:14px; color:#CBD5E1; text-align:left; line-height:1.7;">
            <div>GPIO 5/6: HX711 24-bit</div>
            <div>I2C-1 (GPIO 2/3): LCD 16x2</div>
            <div>GPIO ${gpioPins.btn_power ?? 27}/${gpioPins.btn_session ?? 17}/${gpioPins.btn_inspect ?? 22}: 3 Nút (BTN 1-2-3)</div>
            <div>GPIO ${gpioPins.led_status ?? 23}/${gpioPins.led_success ?? 24}/${gpioPins.led_alert ?? 25}: 3 Đèn LED</div>
            <div>USB 3.0: Webcam V4L2</div>
            <div>CPU NEON: YOLO26n NCNN</div>
          </div>
        </div>

        <div style="display:flex; flex-direction:column; gap:12px;">
          <div class="hw-node ${nodeClass(lcd.status)}">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
              <strong>LCD 16x2 I2C (PCF8574)</strong>
              <span class="badge ${badgeClass(lcd.status)}">${lcd.status}</span>
            </div>
            <div style="font-size:14.5px; color:var(--text-secondary); margin-bottom:6px;">
              Địa chỉ I2C: <strong>${lcdD.address || "0x27"}</strong> (Port ${lcdD.port ?? 1} | SDA=GPIO2, SCL=GPIO3)
            </div>
            <div class="lcd-preview">${(lcdD.line1 || "                ")}\n${(lcdD.line2 || "                ")}</div>
          </div>

          <div class="hw-node ${nodeClass(ai.status)}">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
              <strong>AI ${ai.task==="classify"?"YOLO26n-cls":"YOLO26n"} (NCNN)</strong>
              <span class="badge ${badgeClass(ai.status)}">${ai.status}</span>
            </div>
            <div style="font-size:14.5px; color:var(--text-secondary);">
              <div>Backend: <strong>${String(ai.backend || "mock").toUpperCase()}</strong> | Input: <strong>${ai.input_size || (ai.task==="classify"?224:416)}x${ai.input_size || (ai.task==="classify"?224:416)}</strong></div>
              <div>Số lớp mô hình: <strong>${ai.classes_count || 64} loại thực phẩm</strong></div>
              <div>Model files: param=${aiF.param_exists ? "OK" : "MISSING"}, bin=${aiF.bin_exists ? "OK" : "MISSING"}, meta=${aiF.metadata_exists ? "OK" : "MISSING"}</div>
              <div style="margin-top:4px; color:var(--text-muted);">${ai.message || ""}</div>
            </div>
          </div>

          <div class="hw-node ${nodeClass(gpioPanel.status)}">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
              <strong>Bảng 3 Nút Bấm &amp; 3 LED (GPIO)</strong>
              <span class="badge ${badgeClass(gpioPanel.status)}">${gpioPanel.status || "PASS"}</span>
            </div>
            <div style="font-size:14.5px; color:var(--text-secondary);">
              <div>Nút (PUD_UP): <strong>BTN 1=GPIO${gpioPins.btn_power ?? 27}</strong> (Nguồn), <strong>BTN 2=GPIO${gpioPins.btn_session ?? 17}</strong> (Phiên), <strong>BTN 3=GPIO${gpioPins.btn_inspect ?? 22}</strong> (Quét AI)</div>
              <div class="led-cluster" style="margin:6px 0;">
                <span class="led-pill"><span class="led-dot led-blue ${leds.status ? "is-on" : ""}"></span> Phiên (GPIO${gpioPins.led_status ?? 23})</span>
                <span class="led-pill"><span class="led-dot led-green ${leds.success ? "is-on" : ""}"></span> Đạt (GPIO${gpioPins.led_success ?? 24})</span>
                <span class="led-pill"><span class="led-dot led-red ${leds.alert ? "is-on" : ""}"></span> Lỗi (GPIO${gpioPins.led_alert ?? 25})</span>
              </div>
              <div style="color:var(--text-muted);">${gpioPanel.message || ""}</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  `;
}
