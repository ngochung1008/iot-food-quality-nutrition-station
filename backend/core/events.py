"""Sự kiện điều phối vòng đời toàn hệ thống (dùng chung cho FastAPI & GPIO Shutdown)."""

from __future__ import annotations

import threading

SHUTDOWN_EVENT = threading.Event()
