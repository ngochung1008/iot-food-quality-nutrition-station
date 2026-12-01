"""Dependencies phân quyền chặt chẽ theo vai trò (Segregation of Duties: ADMIN / CHEF / RECEIVER)."""

from __future__ import annotations

from backend.core.security import (
    ALL_ROLES,
    ROLE_ADMIN,
    ROLE_CHEF,
    ROLE_RECEIVER,
    get_current_user,
    require_admin,
    require_roles,
    verify_admin_pin,
)

require_chef = require_roles(ROLE_CHEF)
require_receiver = require_roles(ROLE_RECEIVER)
require_station_viewer = require_roles(ROLE_ADMIN, ROLE_RECEIVER)
require_kitchen_reader = require_roles(ROLE_CHEF, ROLE_RECEIVER)

__all__ = [
    "ALL_ROLES",
    "ROLE_ADMIN",
    "ROLE_CHEF",
    "ROLE_RECEIVER",
    "get_current_user",
    "require_admin",
    "require_chef",
    "require_kitchen_reader",
    "require_receiver",
    "require_roles",
    "require_station_viewer",
    "verify_admin_pin",
]
