#!/usr/bin/env python3
"""Root launcher khởi chạy toàn bộ Trạm Tiếp Nhận & Kiểm Định Thực Phẩm AI.

Chạy trực tiếp từ thư mục gốc:
    python main.py
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from backend.core.config import settings


def get_lan_ipv4_addresses() -> list[str]:
    """Tự động thu thập toàn bộ địa chỉ IPv4 mạng LAN của máy qua socket."""
    ips: list[str] = []
    seen: set[str] = set()

    def _add(ip: str) -> None:
        clean = ip.strip()
        if not clean or clean.startswith("127.") or clean == "0.0.0.0" or clean in seen:
            return
        seen.add(clean)
        ips.append(clean)

    # 1. Xác định IP tuyến mặc định ra mạng LAN/Internet
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(0.5)
            sock.connect(("8.8.8.8", 80))
            _add(sock.getsockname()[0])
    except Exception:
        pass

    # 2. Thu thập tất cả interface IPv4 gắn với hostname
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET, socket.SOCK_STREAM):
            _add(info[4][0])
    except Exception:
        pass

    return ips


def _find_tailscale_bin() -> str | None:
    exe = shutil.which("tailscale")
    if exe:
        return exe
    if os.name == "nt":
        win_path = Path(r"C:\Program Files\Tailscale\tailscale.exe")
        if win_path.exists():
            return str(win_path)
    return None


def _probe_tailscale(ts_bin: str | None) -> tuple[bool, str, bool, bool]:
    if not ts_bin:
        return False, "", False, False
    try:
        raw = subprocess.check_output(
            [ts_bin, "status", "--json"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.5,
        )
        data = json.loads(raw)
        if data.get("BackendState") != "Running":
            return False, "", False, False
        dns_name = ((data.get("Self") or {}).get("DNSName") or "").rstrip(".")
        if not dns_name:
            return False, "", False, False
        cert_domains = data.get("CertDomains") or []
        https_ready = len(cert_domains) > 0
        serve_raw = subprocess.check_output(
            [ts_bin, "serve", "status", "--json"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        ).strip()
        had_prior = bool(serve_raw and serve_raw != "{}")
        return True, dns_name, had_prior, https_ready
    except Exception:
        return False, "", False, False


def _start_funnel_worker(
    ts_bin: str,
    port: int,
    dns_name: str,
    https_ready: bool,
    stop_event: threading.Event,
    holder: dict[str, subprocess.Popen[str] | None],
) -> threading.Thread:
    def _run() -> None:
        health_url = f"http://127.0.0.1:{port}/health"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        ready = False
        for _ in range(80):
            if stop_event.is_set():
                return
            try:
                with opener.open(health_url, timeout=0.8) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.25)
        if not ready or stop_event.is_set():
            return
        try:
            proc = subprocess.Popen(
                [ts_bin, "funnel", "--yes", str(port)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
            )
            holder["proc"] = proc
            announced = False
            if proc.stdout:
                for raw_line in proc.stdout:
                    if stop_event.is_set():
                        break
                    line = raw_line.strip()
                    if not line:
                        continue
                    print(f"[TUNNEL] {line}", flush=True)
                    if not announced and "Available on the internet" in line:
                        print(f"[TUNNEL] SAN SANG TRUY CAP NGOAI MANG: https://{dns_name}", flush=True)
                        announced = True
            rc = proc.wait()
            if not stop_event.is_set() and rc != 0:
                print(f"[TUNNEL] LOI (ma {rc}): Chua mo duoc https://{dns_name} ra Internet!", flush=True)
                if not https_ready:
                    print("[TUNNEL] Tai khoan Tailscale chua bat HTTPS Certificates.", flush=True)
                    print("[TUNNEL] Hay vao https://login.tailscale.com/admin/dns -> bam 'Enable HTTPS',", flush=True)
                print("[TUNNEL] Sau do chay 1 lan tren Pi: sudo tailscale set --operator=$USER && tailscale funnel 8000", flush=True)
        except Exception as exc:
            if not stop_event.is_set():
                print(f"[TUNNEL] Khong the mo Tailscale Funnel: {exc}", flush=True)

    th = threading.Thread(target=_run, name="tailscale-funnel", daemon=True)
    th.start()
    return th


def _stop_funnel_worker(
    ts_bin: str | None,
    had_prior: bool,
    stop_event: threading.Event,
    holder: dict[str, subprocess.Popen[str] | None],
) -> None:
    stop_event.set()
    proc = holder.get("proc")
    if proc and proc.poll() is None:
        if os.name != "nt":
            try:
                proc.send_signal(signal.SIGINT)
            except Exception:
                pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
    if ts_bin and not had_prior:
        try:
            serve_raw = subprocess.check_output(
                [ts_bin, "serve", "status", "--json"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2.0,
            ).strip()
            if serve_raw and serve_raw != "{}":
                subprocess.run([ts_bin, "funnel", "reset"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3.0)
        except Exception:
            pass


def print_startup_banner(lan_ips: list[str], public_url: str | None = None, tunnel_hint: str | None = None) -> None:
    """In khung thông tin khởi động kèm URL Local, LAN và API Docs."""
    port = settings.port
    mode_label = "MOCK (Giả lập Windows/Dev)" if settings.mock_hardware else "PRODUCTION (Phần cứng Pi 4)"
    border = "=" * 74
    print(border)
    print("  FRESH KITCHEN AI — TRẠM TIẾP NHẬN & KIỂM ĐỊNH DINH DƯỠNG THỰC PHẨM")
    print(border)
    print(f"  Trạm vận hành : {settings.station_name} ({settings.station_id})")
    print(f"  Phần cứng     : MOCK_HARDWARE={settings.mock_hardware} -> {mode_label}")
    print(f"  Chiến lược AI : {settings.ai_strategy} | Ngưỡng ổn định: {settings.stability_hold_s}s")
    print("-" * 74)
    print(f"  Truy cập Local     : http://127.0.0.1:{port}")
    if lan_ips:
        for idx, ip in enumerate(lan_ips):
            prefix = "  Truy cập LAN       :" if idx == 0 else "                      "
            print(f"{prefix} http://{ip}:{port}")
    else:
        print(f"  Truy cập LAN       : http://<LAN-IP>:{port} (chưa phát hiện IP mạng LAN)")
    if public_url:
        print(f"  Truy cập Ngoài Mạng: {public_url} (đang kích hoạt Tailscale Funnel...)")
    elif tunnel_hint:
        print(f"  Truy cập Ngoài Mạng: {tunnel_hint}")
    print(f"  Tài liệu API Docs  : http://127.0.0.1:{port}/docs")
    print(border)
    print("  Nhấn Ctrl+C để dừng trạm an toàn (tự động giải phóng Camera & GPIO).")
    print(border)


def main() -> None:
    import uvicorn

    argv = set(sys.argv[1:])
    mode = settings.public_tunnel
    if "--local" in argv or "--no-public" in argv:
        mode = "off"
    elif "--public" in argv:
        mode = "tailscale"

    ts_bin = _find_tailscale_bin() if mode != "off" else None
    ts_ok, dns_name, had_prior, https_ready = _probe_tailscale(ts_bin) if mode != "off" else (False, "", False, False)
    public_url = f"https://{dns_name}" if ts_ok else None
    tunnel_hint = None
    if mode != "off" and not ts_ok:
        tunnel_hint = "Chưa bật (cần cài & chạy 'tailscale up' 1 lần nếu muốn mở link Internet)"

    lan_ips = get_lan_ipv4_addresses()
    print_startup_banner(lan_ips, public_url=public_url, tunnel_hint=tunnel_hint)

    stop_event = threading.Event()
    holder: dict[str, subprocess.Popen[str] | None] = {"proc": None}
    if ts_ok and ts_bin:
        _start_funnel_worker(ts_bin, settings.port, dns_name, https_ready, stop_event, holder)

    try:
        uvicorn.run(
            "backend.main:app",
            host=settings.host,
            port=settings.port,
            reload=False,
            log_level="info",
            timeout_graceful_shutdown=1,
            proxy_headers=True,
            forwarded_allow_ips="*",
        )
    finally:
        if ts_ok:
            _stop_funnel_worker(ts_bin, had_prior, stop_event, holder)


if __name__ == "__main__":
    main()
