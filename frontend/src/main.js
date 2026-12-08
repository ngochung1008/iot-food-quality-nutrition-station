/**
 * Điểm khởi chạy FreshKitchen Enterprise SPA:
 * - Xác thực phiên đăng nhập JWT & Phân quyền RBAC cho 3 vai trò (ADMIN, CHEF, RECEIVER).
 * - Kết nối WebSocket real-time từ Raspberry Pi 4.
 * - Tích hợp ngăn kéo Mock thu gọn ở góc dưới bên phải khi MOCK_HARDWARE=True.
 */
import { mountMockDrawer, updateMockLedPanel } from "./components/MockControlBar.js";
import { AITrainingPage } from "./pages/AITrainingPage.js";
import { ChefMenuPage } from "./pages/ChefMenuPage.js";
import { DiagnosticsPage } from "./pages/DiagnosticsPage.js";
import { HistoryReportsPage } from "./pages/HistoryReportsPage.js";
import { LiveStationPage } from "./pages/LiveStationPage.js";
import { LoginPage } from "./pages/LoginPage.js";
import { UsersPage } from "./pages/UsersPage.js";
import { apiClient, clearAuthSession, getAuthSession } from "./services/apiClient.js";
import { StationWebSocketClient } from "./services/wsClient.js";

const appShell = document.getElementById("app-shell");
const mockDrawerRoot = document.getElementById("mock-drawer-root");
const toastContainer = document.getElementById("toast-container");

function showToast(message, type = "info") {
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = message;
  toastContainer.appendChild(el);
  setTimeout(() => el.remove(), 3600);
}

const ROLE_TABS = {
  ADMIN: [
    { key: "diagnostics", label: "Phần Cứng & Hiệu Chuẩn" },
    { key: "training", label: "Huấn Luyện AI" },
    { key: "users", label: "Quản Lý Tài Khoản" },
  ],
  CHEF: [
    { key: "chef", label: "Thực Đơn & Phiếu Nguyên Liệu" },
    { key: "reports", label: "Báo Cáo & Dữ Liệu" },
  ],
  RECEIVER: [
    { key: "station", label: "Trạm Cân & Kiểm Định" },
  ],
};

const ROLE_LABEL = {
  ADMIN: "ADMIN",
  CHEF: "Đầu bếp",
  RECEIVER: "Thủ kho",
};

const ROLE_BADGE_CLASS = {
  ADMIN: "badge-info",
  CHEF: "badge-success",
  RECEIVER: "badge-warning",
};

const pages = {
  station: new LiveStationPage(showToast),
  chef: new ChefMenuPage(showToast),
  reports: new HistoryReportsPage(showToast),
  diagnostics: new DiagnosticsPage(showToast),
  training: new AITrainingPage(showToast),
  users: new UsersPage(showToast),
};

let activePageKey = "station";
let latestSnapshot = null;
let wsClient = null;
let currentUser = null;

function renderLoginScreen() {
  if (wsClient) {
    wsClient.disconnect();
    wsClient = null;
  }
  mockDrawerRoot.innerHTML = "";
  const loginPage = new LoginPage(showToast, async (user) => {
    currentUser = user;
    await enterAuthenticatedShell();
  });
  loginPage.mount(appShell);
}

async function switchPage(key) {
  pages[activePageKey]?.unmount?.();
  const allowedTabs = ROLE_TABS[currentUser?.role] || [];
  if (!allowedTabs.some((t) => t.key === key)) {
    key = allowedTabs[0]?.key || "station";
  }
  activePageKey = key;
  document.querySelectorAll(".nav-tab").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.page === key);
  });
  const rootEl = document.getElementById("app-root");
  if (rootEl && pages[key]) {
    await pages[key].mount(rootEl, latestSnapshot);
  }
}

function updateTopBadges(snap) {
  if (!snap) return;
  const sub = document.getElementById("station-subtitle");
  const modePill = document.getElementById("mode-pill");
  if (sub && snap.station_name) {
    sub.textContent = snap.station_name;
    sub.title = `${snap.station_name} (${snap.station_id || ""})`;
  }
  if (modePill) {
    modePill.className = snap.mock_hardware ? "status-chip badge-warning" : "status-chip badge-success";
    modePill.textContent = snap.mock_hardware ? "MOCK" : "PI 4";
    modePill.title = snap.mock_hardware ? "Chế độ giả lập Windows/Dev" : "Phần cứng Raspberry Pi 4";
  }
}

async function enterAuthenticatedShell() {
  const tabs = ROLE_TABS[currentUser.role] || ROLE_TABS.RECEIVER;
  const tabsHtml = tabs
    .map((t) => `<button class="nav-tab" data-page="${t.key}" type="button">${t.label}</button>`)
    .join("");

  appShell.innerHTML = `
    <header class="topbar">
      <div class="brand-wrap">
        <div class="brand-mark">FK</div>
        <div>
          <h1 class="brand-title">FreshKitchen AI</h1>
          <p class="brand-sub" id="station-subtitle">Bếp Ăn Tập Thể | Raspberry Pi 4 Edge</p>
        </div>
      </div>

      <nav class="nav-tabs" aria-label="Điều hướng">${tabsHtml}</nav>

      <div class="user-cluster">
        <span id="ws-status-pill" class="status-chip badge-warning" title="Đang kết nối WebSocket">
          <span class="dot dot-warn"></span> WS
        </span>
        <span id="mode-pill" class="status-chip badge-neutral">—</span>
        <span class="status-chip ${ROLE_BADGE_CLASS[currentUser.role] || "badge-success"}">${currentUser.full_name} · ${ROLE_LABEL[currentUser.role] || currentUser.role}</span>
        <button id="btn-logout" class="btn btn-sm btn-outline" type="button">Đăng xuất</button>
      </div>
    </header>

    <main class="container" id="app-root">
      <div class="card">Đang khởi tạo không gian làm việc...</div>
    </main>
  `;

  document.querySelectorAll(".nav-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchPage(btn.dataset.page));
  });

  document.getElementById("btn-logout")?.addEventListener("click", () => {
    pages[activePageKey]?.unmount?.();
    clearAuthSession();
    currentUser = null;
    showToast("Đã đăng xuất", "info");
    renderLoginScreen();
  });

  let foodsList = [];
  const canUseStation = currentUser.role === "ADMIN" || currentUser.role === "RECEIVER";
  try {
    if (canUseStation) {
      const [snap, foods] = await Promise.all([apiClient.getState(), apiClient.getFoods()]);
      latestSnapshot = snap;
      foodsList = foods;
    } else {
      const [healthRes, foods] = await Promise.all([fetch("/health").then((r) => r.json()), apiClient.getFoods()]);
      latestSnapshot = {
        mock_hardware: Boolean(healthRes?.mock_hardware),
        station_id: healthRes?.station_id || "STATION-KITCHEN-01",
      };
      foodsList = foods;
    }
    updateTopBadges(latestSnapshot);
  } catch (e) {
    showToast(`Cảnh báo kết nối trạm: ${e.message}`, "error");
  }

  mountMockDrawer(mockDrawerRoot, canUseStation && Boolean(latestSnapshot?.mock_hardware), foodsList, showToast);
  updateMockLedPanel(latestSnapshot);

  await switchPage(tabs[0].key);

  wsClient = new StationWebSocketClient(
    (msg) => {
      if (!msg?.data) return;
      if (msg.event === "order_created" || msg.event === "order_updated" || msg.event === "order_deleted") {
        pages[activePageKey]?.onOrderEvent?.(msg.data?.order || null);
        return;
      }
      if (msg.event === "ai_train_progress" || msg.event === "ai_version_changed") {
        pages[activePageKey]?.onTrainingEvent?.(msg);
        return;
      }
      if (msg.event === "system_shutdown") {
        showToast("Nút nguồn đã kích hoạt tắt máy Raspberry Pi an toàn...", "warning");
        return;
      }
      if (msg.event === "session_summary") {
        if (msg.data.snapshot) {
          latestSnapshot = msg.data.snapshot;
        }
        updateTopBadges(latestSnapshot);
        updateMockLedPanel(latestSnapshot);
        pages[activePageKey]?.update?.(latestSnapshot, false);
        pages[activePageKey]?.onSessionSummary?.(msg.data.summary);
        return;
      }
      if (msg.event === "receipt_committed") {
        latestSnapshot = msg.data.snapshot;
      } else if (msg.event === "telemetry") {
        latestSnapshot = { ...(latestSnapshot || {}), ...msg.data };
      } else {
        latestSnapshot = msg.data;
      }
      updateTopBadges(latestSnapshot);
      updateMockLedPanel(latestSnapshot);
      pages[activePageKey]?.update?.(latestSnapshot, msg.event === "telemetry");
    },
    (connected) => {
      const wsPill = document.getElementById("ws-status-pill");
      if (!wsPill) return;
      if (connected) {
        wsPill.className = "status-chip badge-success";
        wsPill.title = "WebSocket Online";
        wsPill.innerHTML = `<span class="dot dot-ok"></span> WS`;
      } else {
        wsPill.className = "status-chip badge-danger";
        wsPill.title = "Mất kết nối WebSocket";
        wsPill.innerHTML = `<span class="dot dot-err"></span> Mất WS`;
      }
    }
  );
  wsClient.connect();
}

window.addEventListener("auth:unauthorized", () => {
  if (currentUser) {
    currentUser = null;
    showToast("Phiên đăng nhập hết hạn, vui lòng đăng nhập lại.", "error");
    renderLoginScreen();
  }
});

async function bootstrap() {
  const { token, user } = getAuthSession();
  if (!token || !user) {
    renderLoginScreen();
    return;
  }
  try {
    const res = await apiClient.getMe();
    currentUser = res.user;
    await enterAuthenticatedShell();
  } catch {
    clearAuthSession();
    renderLoginScreen();
  }
}

bootstrap();
