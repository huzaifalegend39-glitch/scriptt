"""Gavio Cloud · VPS deployment bot (single-file edition).

Discord bot that deploys and manages LXD/LXC containers as VPS. 100% Components V2
(discord.ui.LayoutView, no embeds, no content=). Needs: Python 3.11+, discord.py>=2.6,
aiosqlite, python-dotenv, LXD. See README.md for setup.
"""
from __future__ import annotations

import asyncio
import copy
import functools
import ipaddress
import inspect
import json
import logging
import logging.handlers
import os
import re
import secrets
import shlex
import shutil
import string
import sys
import time
import urllib.parse
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Optional, Sequence

import aiohttp
import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

log = logging.getLogger("gavio")


# ══════════════════════════════════════════════════════════════════════
# CONFIG
# ══════════════════════════════════════════════════════════════════════


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

DEFAULTS: dict[str, Any] = {
    "prefix": ".",
    "backend": "lxc",
    "status_interval": 60,
    "brand": {
        "name": "Gavio Cloud",
        "tagline": "Premium Hosting",
        "logo_url": "",
        "banner_url": "",
        "colors": {
            "primary": "#8B5CF6",
            "secondary": "#3B82F6",
            "success": "#22C55E",
            "error": "#EF4444",
            "warning": "#F59E0B",
        },
    },
    "lxc": {
        "default_os": "ubuntu22",
        "storage_pool": "default",
        "network": "lxdbr0",
        "name_prefix": "gavio",
        "nesting": True,
        "privileged": False,
        "enforce_disk_limit": True,
    },
    "limits": {
        "min_ram_mb": 512,
        "max_ram_mb": 65536,
        "min_cpu": 1,
        "max_cpu": 16,
        "min_disk_mb": 2048,
        "max_disk_mb": 512000,
        "default_max_vps": 2,
        "overcommit_ram": 1.0,
        "overcommit_cpu": 2.0,
        "overcommit_disk": 1.0,
        "reserve_ram_mb": 1024,
        "reserve_disk_mb": 10240,
    },
    "proxmox": {
        "host": "127.0.0.1", "port": 8006, "user": "discordbot@pve", "token_name": "discordbot",
        "verify_ssl": False, "node": "pve", "storage": "local-lvm", "template_storage": "local",
        "bridge": "vmbr1", "subnet": "10.20.0.0/24", "gateway": "10.20.0.1",
        "pool_start": "10.20.0.10", "pool_end": "10.20.0.250", "dns": "1.1.1.1",
        "unprivileged": True, "nesting": False, "swap_mb": 0,
        "node_ssh": {"enabled": True, "host": "127.0.0.1", "user": "root", "port": 22, "key_file": ""},
        "os_choices": {
            "ubuntu24": {"label": "Ubuntu 24.04", "template": "local:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst", "family": "debian", "emoji": "🟠"},
            "debian12": {"label": "Debian 12", "template": "local:vztmpl/debian-12-standard_12.12-1_amd64.tar.zst", "family": "debian", "emoji": "🔴"},
        },
    },
    "convoy": {
        "url": "", "verify_ssl": True, "node_id": 1, "user_id": 1, "address_ids": [],
        "create_extra": {},
        "power_states": {"start": "start", "stop": "shutdown", "restart": "restart"},
        "endpoints": {
            "create": ["POST", "/api/application/servers"],
            "show": ["GET", "/api/application/servers/{id}"],
            "delete": ["DELETE", "/api/application/servers/{id}"],
            "power": ["PUT", "/api/client/servers/{uuid}/state"],
            "ping": ["GET", "/api/application/nodes"],
        },
        "os_choices": {},
    },
    "os_choices": {
        "ubuntu20": {"label": "Ubuntu 20.04 LTS", "image": "ubuntu:20.04", "family": "debian", "emoji": "🟠"},
        "ubuntu22": {"label": "Ubuntu 22.04 LTS", "image": "ubuntu:22.04", "family": "debian", "emoji": "🟠"},
        "ubuntu24": {"label": "Ubuntu 24.04 LTS", "image": "ubuntu:24.04", "family": "debian", "emoji": "🟠"},
        "debian11": {"label": "Debian 11 (Bullseye)", "image": "images:debian/11", "family": "debian", "emoji": "🔴"},
        "debian12": {"label": "Debian 12 (Bookworm)", "image": "images:debian/12", "family": "debian", "emoji": "🔴"},
        "alma9": {"label": "AlmaLinux 9", "image": "images:almalinux/9", "family": "rhel", "emoji": "🔵"},
        "rocky9": {"label": "Rocky Linux 9", "image": "images:rockylinux/9", "family": "rhel", "emoji": "🟢"},
    },
}


def _merge(base: dict, extra: dict) -> dict:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict) and key != "os_choices":
            _merge(base[key], value)
        else:
            base[key] = value
    return base


def _ids(name: str) -> set[int]:
    raw = os.getenv(name, "")
    return {int(x) for x in raw.replace(" ", "").split(",") if x.strip().isdigit()}


def _int(name: str) -> int:
    raw = os.getenv(name, "0").strip()
    return int(raw) if raw.isdigit() else 0


class Config:
    def __init__(self) -> None:
        data = copy.deepcopy(DEFAULTS)
        path = BASE_DIR / "config.json"
        if path.exists():
            _merge(data, json.loads(path.read_text(encoding="utf-8")))
        self.data = data
        self.token: str = os.getenv("DISCORD_TOKEN", "").strip()
        self.backend = (os.getenv("BACKEND") or data.get("backend") or "lxc").strip().lower()
        self.proxmox_secret: str = os.getenv("PROXMOX_TOKEN_SECRET", "").strip()
        self.convoy_token: str = os.getenv("CONVOY_API_TOKEN", "").strip()
        self.admin_ids = _ids("ADMIN_IDS")
        self.admin_role_ids = _ids("ADMIN_ROLE_IDS")
        self.log_channel_id = _int("LOG_CHANNEL_ID")
        self.status_channel_id = _int("STATUS_CHANNEL_ID")
        self.guild_id = _int("GUILD_ID")
        (BASE_DIR / "data").mkdir(exist_ok=True)
        self.db_path = str(BASE_DIR / "data" / "gavio.db")

    # ── brand ────────────────────────────────────────────
    @property
    def prefix(self) -> str:
        return self.data["prefix"]

    @property
    def brand(self) -> str:
        return self.data["brand"]["name"]

    @property
    def tagline(self) -> str:
        return self.data["brand"]["tagline"]

    @property
    def logo_url(self) -> str:
        return (self.data["brand"].get("logo_url") or "").strip()

    @property
    def banner_url(self) -> str:
        return (self.data["brand"].get("banner_url") or "").strip()

    def color(self, name: str) -> discord.Colour:
        raw = self.data["brand"]["colors"].get(name, "#8B5CF6")
        return discord.Colour(int(raw.lstrip("#"), 16))

    # ── sections ─────────────────────────────────────────
    @property
    def lxc(self) -> dict:
        return self.data["lxc"]

    @property
    def limits(self) -> dict:
        return self.data["limits"]

    @property
    def os_choices(self) -> dict:
        if self.backend in ("proxmox", "convoy"):
            return self.data[self.backend].get("os_choices") or {}
        return self.data["os_choices"]

    def backend_errors(self) -> list[str]:
        errs: list[str] = []
        if self.backend not in ("lxc", "proxmox", "convoy"):
            return [f"Unknown backend '{self.backend}' (use lxc, proxmox or convoy)."]
        if self.backend == "proxmox":
            p = self.data["proxmox"]
            if not self.proxmox_secret:
                errs.append("PROXMOX_TOKEN_SECRET is missing in .env")
            errs += [f"proxmox.{k} is missing in config.json" for k in ("host", "node", "user", "token_name", "storage", "bridge") if not p.get(k)]
        elif self.backend == "convoy":
            c = self.data["convoy"]
            if not self.convoy_token:
                errs.append("CONVOY_API_TOKEN is missing in .env")
            if not str(c.get("url", "")).startswith("http"):
                errs.append("convoy.url must be set in config.json (https://panel.example.com)")
        if not self.os_choices:
            errs.append(f"No os_choices configured for the '{self.backend}' backend in config.json")
        return errs

    @property
    def status_interval(self) -> int:
        return max(30, int(self.data.get("status_interval", 60)))


cfg = Config()


# ══════════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════════


class UserError(Exception):
    """An error whose message is safe to show to the end user."""

    def __init__(self, message: str, title: str = "Something went wrong") -> None:
        super().__init__(message)
        self.message = message
        self.title = title


_SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(mb|mib|m|gb|gib|g|tb|tib|t)?$", re.IGNORECASE)
_UNITS = {"m": 1, "mb": 1, "mib": 1, "g": 1024, "gb": 1024, "gib": 1024, "t": 1024**2, "tb": 1024**2, "tib": 1024**2}


def parse_size_mb(text: str, default_unit: str = "gb") -> int:
    """'4' -> 4096, '4gb' -> 4096, '512mb' -> 512, '1.5g' -> 1536."""
    match = _SIZE_RE.match(str(text).strip())
    if not match:
        raise UserError(
            f"`{str(text)[:30]}` is not a valid size. Use values like `4`, `4gb` or `512mb`.",
            "Invalid size",
        )
    value = float(match.group(1))
    unit = (match.group(2) or default_unit).lower()
    mb = int(round(value * _UNITS[unit]))
    if mb <= 0:
        raise UserError("Sizes must be greater than zero.", "Invalid size")
    return mb


def fmt_mb(mb: float) -> str:
    if mb >= 1024:
        gb = mb / 1024
        return f"{gb:.0f} GB" if abs(gb - round(gb)) < 0.05 else f"{gb:.1f} GB"
    return f"{mb:.0f} MB"


def fmt_bytes(n: float) -> str:
    return fmt_mb(n / (1024 * 1024))


def fmt_duration(seconds: float) -> str:
    seconds = int(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    parts.append(f"{minutes}m")
    return " ".join(parts)


def bar(percent: float, width: int = 10) -> str:
    """▰▰▰▰▱▱▱▱▱▱ 40%"""
    percent = max(0.0, min(100.0, float(percent)))
    filled = int(round(percent / 100 * width))
    return "▰" * filled + "▱" * (width - filled) + f" {percent:.0f}%"


def pct(used: float, total: float) -> float:
    return (used / total * 100) if total else 0.0


def ts(unix: float | None = None, style: str = "R") -> str:
    return f"<t:{int(unix if unix is not None else time.time())}:{style}>"


def gen_password(length: int = 20) -> str:
    alphabet = string.ascii_letters + string.digits
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(length))
        if any(c.islower() for c in pw) and any(c.isupper() for c in pw) and any(c.isdigit() for c in pw):
            return pw


def is_admin_user(user: discord.abc.User) -> bool:
    if user.id in cfg.admin_ids:
        return True
    roles = getattr(user, "roles", None) or []
    return any(r.id in cfg.admin_role_ids for r in roles)


def is_admin():
    """Prefix + slash compatible admin check."""

    async def predicate(ctx: commands.Context) -> bool:
        if is_admin_user(ctx.author):
            return True
        raise commands.CheckFailure(f"This command is restricted to {cfg.brand} administrators.")

    return commands.check(predicate)


# ══════════════════════════════════════════════════════════════════════
# DATABASE
# ══════════════════════════════════════════════════════════════════════


SCHEMA = """
CREATE TABLE IF NOT EXISTS vps (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL DEFAULT '',
    owner_id    INTEGER NOT NULL,
    ram_mb      INTEGER NOT NULL,
    cpu         INTEGER NOT NULL,
    disk_mb     INTEGER NOT NULL,
    os_key      TEXT    NOT NULL,
    image       TEXT    NOT NULL,
    status      TEXT    NOT NULL DEFAULT 'creating',   -- creating | active | suspended | broken
    created_at  INTEGER NOT NULL,
    created_by  INTEGER NOT NULL,
    meta        TEXT    NOT NULL DEFAULT '{}'      -- backend specific ids (vmid, uuid, ip…)
);
CREATE INDEX IF NOT EXISTS idx_vps_owner ON vps(owner_id);

CREATE TABLE IF NOT EXISTS user_limits (
    user_id  INTEGER PRIMARY KEY,
    max_vps  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS panels (
    message_id  INTEGER PRIMARY KEY,
    channel_id  INTEGER NOT NULL,
    vps_id      INTEGER NOT NULL,
    secret      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_panels_vps ON panels(vps_id);

CREATE TABLE IF NOT EXISTS settings (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);
"""

# Columns that update_vps() may touch (guards against injection through kwargs names).
_UPDATABLE = {"meta", "name", "owner_id", "ram_mb", "cpu", "disk_mb", "os_key", "image", "status"}


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self.conn: Optional[aiosqlite.Connection] = None

    async def connect(self) -> None:
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA journal_mode=WAL")
        await self.conn.execute("PRAGMA foreign_keys=ON")
        await self.conn.executescript(SCHEMA)
        async with self.conn.execute("PRAGMA table_info(vps)") as cur:
            columns = {r["name"] for r in await cur.fetchall()}
        if "meta" not in columns:  # upgrade from the first version
            await self.conn.execute("ALTER TABLE vps ADD COLUMN meta TEXT NOT NULL DEFAULT '{}'")
        await self.conn.commit()

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()
            self.conn = None

    # ── helpers ──────────────────────────────────────────
    async def _one(self, sql: str, params: tuple = ()) -> Optional[dict[str, Any]]:
        async with self.conn.execute(sql, params) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def _all(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        async with self.conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # ── VPS ──────────────────────────────────────────────
    async def add_vps(
        self, *, owner_id: int, ram_mb: int, cpu: int, disk_mb: int, os_key: str, image: str,
        created_by: int, name_prefix: str,
    ) -> dict[str, Any]:
        cur = await self.conn.execute(
            "INSERT INTO vps (name, owner_id, ram_mb, cpu, disk_mb, os_key, image, status, created_at, created_by) "
            "VALUES ('', ?, ?, ?, ?, ?, ?, 'creating', ?, ?)",
            (owner_id, ram_mb, cpu, disk_mb, os_key, image, int(time.time()), created_by),
        )
        vps_id = cur.lastrowid
        await self.conn.execute("UPDATE vps SET name=? WHERE id=?", (f"{name_prefix}-{vps_id}", vps_id))
        await self.conn.commit()
        return await self.get_vps(vps_id)  # type: ignore[return-value]

    async def get_vps(self, vps_id: int) -> Optional[dict[str, Any]]:
        return await self._one("SELECT * FROM vps WHERE id=?", (vps_id,))

    async def list_by_owner(self, owner_id: int) -> list[dict[str, Any]]:
        return await self._all("SELECT * FROM vps WHERE owner_id=? ORDER BY id", (owner_id,))

    async def list_all(self) -> list[dict[str, Any]]:
        return await self._all("SELECT * FROM vps ORDER BY id")

    async def count_by_owner(self, owner_id: int) -> int:
        row = await self._one("SELECT COUNT(*) AS n FROM vps WHERE owner_id=?", (owner_id,))
        return int(row["n"]) if row else 0

    async def update_vps(self, vps_id: int, **fields: Any) -> None:
        bad = set(fields) - _UPDATABLE
        if bad or not fields:
            raise ValueError(f"Invalid VPS columns: {bad}")
        sets = ", ".join(f"{k}=?" for k in fields)
        await self.conn.execute(f"UPDATE vps SET {sets} WHERE id=?", (*fields.values(), vps_id))  # noqa: S608
        await self.conn.commit()

    async def delete_vps(self, vps_id: int) -> None:
        await self.conn.execute("DELETE FROM panels WHERE vps_id=?", (vps_id,))
        await self.conn.execute("DELETE FROM vps WHERE id=?", (vps_id,))
        await self.conn.commit()

    async def fail_stale(self) -> int:
        """Deployments interrupted by a crash/restart are left in 'creating'; flag them for reinstall/delete."""
        cur = await self.conn.execute("UPDATE vps SET status='broken' WHERE status='creating'")
        await self.conn.commit()
        return cur.rowcount

    async def allocated(self, exclude_id: Optional[int] = None) -> dict[str, int]:
        row = await self._one(
            "SELECT COALESCE(SUM(ram_mb),0) AS ram, COALESCE(SUM(cpu),0) AS cpu, COALESCE(SUM(disk_mb),0) AS disk "
            "FROM vps WHERE id != ?",
            (exclude_id or -1,),
        )
        return {"ram_mb": int(row["ram"]), "cpu": int(row["cpu"]), "disk_mb": int(row["disk"])}

    async def counts(self) -> dict[str, int]:
        rows = await self._all("SELECT status, COUNT(*) AS n FROM vps GROUP BY status")
        out = {r["status"]: int(r["n"]) for r in rows}
        out["total"] = sum(out.values())
        return out

    # ── limits ───────────────────────────────────────────
    async def get_limit(self, user_id: int) -> Optional[int]:
        row = await self._one("SELECT max_vps FROM user_limits WHERE user_id=?", (user_id,))
        return int(row["max_vps"]) if row else None

    async def set_limit(self, user_id: int, max_vps: int) -> None:
        await self.conn.execute(
            "INSERT INTO user_limits (user_id, max_vps) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET max_vps=excluded.max_vps",
            (user_id, max_vps),
        )
        await self.conn.commit()

    # ── panels (message → VPS mapping for persistent buttons) ──
    async def set_panel(self, message_id: int, channel_id: int, vps_id: int, secret: bool = False) -> None:
        await self.conn.execute(
            "INSERT OR REPLACE INTO panels (message_id, channel_id, vps_id, secret) VALUES (?, ?, ?, ?)",
            (message_id, channel_id, vps_id, int(secret)),
        )
        await self.conn.commit()

    async def get_panel(self, message_id: int) -> Optional[dict[str, Any]]:
        return await self._one("SELECT * FROM panels WHERE message_id=?", (message_id,))

    async def panels_for(self, vps_id: int) -> list[dict[str, Any]]:
        return await self._all("SELECT * FROM panels WHERE vps_id=?", (vps_id,))

    # ── settings ─────────────────────────────────────────
    async def get_setting(self, key: str) -> Optional[str]:
        row = await self._one("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row else None

    async def set_setting(self, key: str, value: str) -> None:
        await self.conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        await self.conn.commit()


# ══════════════════════════════════════════════════════════════════════
# LXC WRAPPER
# ══════════════════════════════════════════════════════════════════════


_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
TMATE_SOCK = "/tmp/gavio-tmate.sock"


class LXCError(Exception):
    """Raised when an lxc command fails. Message is a short, cleaned-up stderr excerpt."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _check_name(name: str) -> str:
    if not _NAME_RE.match(name):
        raise LXCError("Invalid container name.")
    return name


def _clean(text: str, limit: int = 350) -> str:
    text = (text or "").strip().replace("`", "'")
    return text[-limit:] if len(text) > limit else text


async def _spawn(argv: list[str], *, stdin: Optional[str] = None, timeout: float = 120, check: bool = True) -> tuple[int, str, str]:
    """Run a program (argument list, never a shell). stdin is never logged."""
    what = f"lxc {argv[1]}" if argv[0] == "lxc" and len(argv) > 1 else argv[0]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        hint = " Is LXD installed?" if argv[0] == "lxc" else ""
        raise LXCError(f"`{argv[0]}` was not found on the host.{hint}") from None
    try:
        out, err = await asyncio.wait_for(
            proc.communicate(stdin.encode() if stdin is not None else None), timeout=timeout
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise LXCError(f"`{what}` timed out after {int(timeout)}s.") from None
    rc = proc.returncode or 0
    out_s, err_s = out.decode(errors="replace"), err.decode(errors="replace")
    if check and rc != 0:
        raise LXCError(_clean(err_s or out_s) or f"`{what}` failed with exit code {rc}.")
    return rc, out_s, err_s


async def _run(*args: str, stdin: Optional[str] = None, timeout: float = 120, check: bool = True) -> tuple[int, str, str]:
    log.debug("lxc %s", " ".join(args))
    return await _spawn(["lxc", *args], stdin=stdin, timeout=timeout, check=check)


async def _exec(name: str, *cmd: str, stdin: Optional[str] = None, timeout: float = 120,
                check: bool = True, env: Optional[dict[str, str]] = None) -> tuple[int, str, str]:
    _check_name(name)
    env_args: list[str] = []
    for key, value in (env or {}).items():
        env_args += ["--env", f"{key}={value}"]
    return await _run("exec", name, *env_args, "--", *cmd, stdin=stdin, timeout=timeout, check=check)


# ─────────────────────────────────────────────────────────
# Lifecycle
# ─────────────────────────────────────────────────────────
async def init_container(name: str, image: str) -> None:
    _check_name(name)
    args = ["init", image, name]
    if cfg.lxc.get("storage_pool"):
        args += ["-s", cfg.lxc["storage_pool"]]
    if cfg.lxc.get("network"):
        args += ["-n", cfg.lxc["network"]]
    await _run(*args, timeout=900)

    options = []
    if cfg.lxc.get("nesting"):
        options += [
            "security.nesting=true",
            "security.syscalls.intercept.mknod=true",
            "security.syscalls.intercept.setxattr=true",
        ]
    if cfg.lxc.get("privileged"):
        options.append("security.privileged=true")
    if options:
        await _run("config", "set", name, *options)


async def set_limits(name: str, ram_mb: int, cpu: int, disk_mb: int) -> Optional[str]:
    """Apply memory / cpu / root disk limits. Returns a warning string if the disk quota was skipped."""
    _check_name(name)
    await _run("config", "set", name, f"limits.memory={int(ram_mb)}MiB", f"limits.cpu={int(cpu)}")
    return await _set_disk(name, disk_mb)


async def _set_disk(name: str, disk_mb: int) -> Optional[str]:
    size = f"size={int(disk_mb)}MiB"
    try:
        # Root device inherited from a profile -> override it on the instance.
        await _run("config", "device", "override", name, "root", size)
        return None
    except LXCError:
        pass
    try:
        # Root device already local to the instance (created with -s <pool>) -> just set the size.
        await _run("config", "device", "set", name, "root", size)
        return None
    except LXCError as exc:
        if cfg.lxc.get("enforce_disk_limit", True):
            raise LXCError(
                f"Could not apply the disk limit ({exc.message}). Use a ZFS/BTRFS/LVM storage pool, "
                "or set `enforce_disk_limit` to false in config.json."
            ) from None
        return "Disk quota not supported by the storage pool; limit was skipped."


async def start(name: str) -> None:
    _check_name(name)
    await _run("start", name, timeout=120)


async def stop(name: str) -> None:
    _check_name(name)
    try:
        await _run("stop", name, "--timeout", "30", timeout=90)
    except LXCError:
        await _run("stop", name, "--force", timeout=60)


async def restart(name: str) -> None:
    _check_name(name)
    try:
        await _run("restart", name, "--timeout", "30", timeout=120)
    except LXCError:
        await _run("restart", name, "--force", timeout=90)


async def delete(name: str, *, ignore_missing: bool = True) -> None:
    _check_name(name)
    try:
        await _run("delete", name, "--force", timeout=180)
    except LXCError as exc:
        if ignore_missing and re.search(r"not found|does not exist", exc.message, re.IGNORECASE):
            return
        raise


# ─────────────────────────────────────────────────────────
# Inspection
# ─────────────────────────────────────────────────────────
async def info(name: str) -> Optional[dict[str, Any]]:
    _check_name(name)
    _, out, _ = await _run("list", f"^{name}$", "--format", "json", timeout=30)
    for item in json.loads(out or "[]"):
        if item.get("name") == name:
            return item
    return None


async def status_map() -> dict[str, str]:
    _, out, _ = await _run("list", "--format", "json", timeout=45)
    return {i["name"]: str(i.get("status", "unknown")).lower() for i in json.loads(out or "[]")}


def ipv4_of(item: Optional[dict[str, Any]]) -> Optional[str]:
    state = (item or {}).get("state") or {}
    for iface, data in (state.get("network") or {}).items():
        if iface == "lo":
            continue
        for addr in data.get("addresses", []):
            if addr.get("family") == "inet" and addr.get("scope") == "global":
                return addr.get("address")
    return None


async def wait_ready(name: str, timeout: float = 120) -> Optional[str]:
    """Wait until the container is running and has an IPv4 address."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        item = await info(name)
        if item and str(item.get("status", "")).lower() == "running":
            ip = ipv4_of(item)
            if ip:
                return ip
        await asyncio.sleep(2)
    raise LXCError("The container started but did not get a network address in time.")


async def sample_stats(name: str, cpu_cores: int) -> dict[str, Any]:
    """Live usage numbers for a running container (two samples one second apart for CPU %)."""
    t0 = time.monotonic()
    first = await info(name)
    await asyncio.sleep(1.0)
    second = await info(name)
    dt = max(time.monotonic() - t0, 0.5)

    state = (second or {}).get("state") or {}
    cpu_a = (((first or {}).get("state") or {}).get("cpu") or {}).get("usage", 0)
    cpu_b = (state.get("cpu") or {}).get("usage", 0)
    cpu_pct = max(0.0, (cpu_b - cpu_a) / (dt * 1e9) / max(cpu_cores, 1) * 100)

    uptime = None
    try:
        _, out, _ = await _exec(name, "cat", "/proc/uptime", timeout=15)
        uptime = float(out.split()[0])
    except (LXCError, ValueError, IndexError):
        pass

    return {
        "status": str((second or {}).get("status", "unknown")).lower(),
        "cpu_pct": min(cpu_pct, 100.0),
        "ram_used_mb": ((state.get("memory") or {}).get("usage", 0)) / 1048576,
        "disk_used_mb": ((((state.get("disk") or {}).get("root")) or {}).get("usage", 0)) / 1048576,
        "uptime_s": uptime,
        "ip": ipv4_of(second),
        "processes": state.get("processes", 0),
    }


# ─────────────────────────────────────────────────────────
# In-container provisioning
# ─────────────────────────────────────────────────────────
async def install_tools(ex, family: str) -> None:
    """openssh-server, tmate, curl, wget, nano, git, neofetch."""
    if family == "rhel":
        await ex("dnf", "install", "-y", "epel-release", timeout=600, check=False)
        await ex("dnf", "install", "-y", "openssh-server", "tmate", "curl", "wget", "nano", "git", "procps-ng",
            timeout=1200,
        )
        await ex("dnf", "install", "-y", "neofetch", timeout=300, check=False)
        return

    env = {"DEBIAN_FRONTEND": "noninteractive"}
    for _ in range(6):  # DNS / DHCP can lag for a few seconds after first boot
        rc, _, _ = await ex("apt-get", "update", "-y", timeout=300, check=False, env=env)
        if rc == 0:
            break
        await asyncio.sleep(5)
    else:
        raise LXCError("The container has no working internet access (apt-get update failed).")
    await ex("apt-get", "install", "-y", "openssh-server", "tmate", "curl", "wget", "nano", "git", "procps",
        timeout=1200, env=env,
    )
    await ex("apt-get", "install", "-y", "neofetch", timeout=300, check=False, env=env)


async def configure_ssh(ex, family: str) -> None:
    service = "sshd" if family == "rhel" else "ssh"
    if family == "rhel":
        await ex("ssh-keygen", "-A", check=False)
    await ex("mkdir", "-p", "/etc/ssh/sshd_config.d")
    await ex("tee", "/etc/ssh/sshd_config.d/00-gavio.conf",
        stdin="PermitRootLogin yes\nPasswordAuthentication yes\n",
    )
    await ex("sed", "-i", "-E",
        r"s/^#?[[:space:]]*(PermitRootLogin|PasswordAuthentication)[[:space:]].*/\1 yes/",
        "/etc/ssh/sshd_config", check=False,
    )
    await ex("systemctl", "enable", "--now", service, check=False)
    await ex("systemctl", "restart", service, check=False)


async def set_root_password(ex, password: str) -> None:
    # Password goes through stdin so it never appears in a process list or in logs.
    await ex("chpasswd", stdin=f"root:{password}\n", timeout=30)


async def generate_tmate(ex) -> tuple[str, str]:
    """Kill old tmate sessions, start a new one, return (ssh_string, web_url)."""
    await ex("sh", "-c", f"pkill -x tmate; rm -f {TMATE_SOCK}; true", check=False, timeout=20)
    await ex("sh", "-c",
        f"setsid tmate -S {TMATE_SOCK} new-session -d >/dev/null 2>&1 </dev/null &",
        timeout=20,
    )
    await ex("timeout", "30", "tmate", "-S", TMATE_SOCK, "wait", "tmate-ready", check=False, timeout=45)
    _, ssh, _ = await ex("tmate", "-S", TMATE_SOCK, "display", "-p", "#{tmate_ssh}", check=False, timeout=20)
    _, web, _ = await ex("tmate", "-S", TMATE_SOCK, "display", "-p", "#{tmate_web}", check=False, timeout=20)
    ssh, web = ssh.strip(), web.strip()
    if not ssh:
        raise LXCError("tmate did not return a session. The VPS may have no outbound internet access.")
    return ssh, web


# ─────────────────────────────────────────────────────────
# Host information
# ─────────────────────────────────────────────────────────
def _read_meminfo() -> dict[str, int]:
    data: dict[str, int] = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts:
            data[key] = int(parts[0])  # kB
    return data


def _read_cpu_times() -> tuple[int, int]:
    fields = Path("/proc/stat").read_text().splitlines()[0].split()[1:]
    values = [int(x) for x in fields]
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    return idle, sum(values)


async def host_stats() -> dict[str, Any]:
    meminfo = await asyncio.to_thread(_read_meminfo)
    idle_a, total_a = await asyncio.to_thread(_read_cpu_times)
    await asyncio.sleep(0.5)
    idle_b, total_b = await asyncio.to_thread(_read_cpu_times)
    cpu_pct = (1 - (idle_b - idle_a) / max(total_b - total_a, 1)) * 100

    ram_total = meminfo.get("MemTotal", 0) / 1024
    ram_avail = meminfo.get("MemAvailable", meminfo.get("MemFree", 0)) / 1024

    disk_total = disk_used = 0.0
    pool = cfg.lxc.get("storage_pool")
    if pool:
        rc, out, _ = await _run("query", f"/1.0/storage-pools/{pool}/resources", check=False, timeout=20)
        if rc == 0:
            try:
                space = json.loads(out).get("space", {})
                disk_total = space.get("total", 0) / 1048576
                disk_used = space.get("used", 0) / 1048576
            except (ValueError, AttributeError):
                pass
    if not disk_total:
        usage = await asyncio.to_thread(shutil.disk_usage, "/")
        disk_total, disk_used = usage.total / 1048576, usage.used / 1048576

    uptime = float((await asyncio.to_thread(Path("/proc/uptime").read_text)).split()[0])
    load1, load5, load15 = os.getloadavg()
    return {
        "cpu_pct": max(0.0, min(100.0, cpu_pct)),
        "cores": os.cpu_count() or 1,
        "load": (load1, load5, load15),
        "ram_total_mb": ram_total,
        "ram_used_mb": ram_total - ram_avail,
        "disk_total_mb": disk_total,
        "disk_used_mb": disk_used,
        "uptime_s": uptime,
    }

lxc = SimpleNamespace(_NAME_RE=_NAME_RE, TMATE_SOCK=TMATE_SOCK, LXCError=LXCError, _check_name=_check_name, _clean=_clean, _run=_run, _exec=_exec, init_container=init_container, set_limits=set_limits, _set_disk=_set_disk, start=start, stop=stop, restart=restart, delete=delete, info=info, status_map=status_map, ipv4_of=ipv4_of, wait_ready=wait_ready, sample_stats=sample_stats, install_tools=install_tools, configure_ssh=configure_ssh, set_root_password=set_root_password, generate_tmate=generate_tmate, _read_meminfo=_read_meminfo, _read_cpu_times=_read_cpu_times, host_stats=host_stats)


# ══════════════════════════════════════════════════════════════════════
# SERVICE LAYER
# ══════════════════════════════════════════════════════════════════════


DEPLOY_STEPS = [
    "Creating container",
    "Applying resource limits",
    "Starting container",
    "Installing tools",
    "Securing & finalizing",
]


def validate_specs(ram_mb: int, cpu: int, disk_mb: int) -> None:
    lim = cfg.limits
    if not lim["min_ram_mb"] <= ram_mb <= lim["max_ram_mb"]:
        raise UserError(
            f"RAM must be between **{fmt_mb(lim['min_ram_mb'])}** and **{fmt_mb(lim['max_ram_mb'])}**.", "Invalid RAM"
        )
    if not lim["min_cpu"] <= cpu <= lim["max_cpu"]:
        raise UserError(f"CPU must be between **{lim['min_cpu']}** and **{lim['max_cpu']}** cores.", "Invalid CPU")
    if not lim["min_disk_mb"] <= disk_mb <= lim["max_disk_mb"]:
        raise UserError(
            f"Disk must be between **{fmt_mb(lim['min_disk_mb'])}** and **{fmt_mb(lim['max_disk_mb'])}**.",
            "Invalid disk",
        )


async def check_capacity(db: Database, ram_mb: int, cpu: int, disk_mb: int, exclude_id: Optional[int] = None) -> None:
    """Over-allocation protection: allocated + requested must fit inside the host (with reserve / overcommit)."""
    host = await BACKEND.host_resources()
    if host is None:
        return  # backend (e.g. Convoy) enforces capacity itself
    used = await db.allocated(exclude_id)
    lim = cfg.limits

    ram_cap = max(0.0, host["ram_total_mb"] - lim["reserve_ram_mb"]) * lim["overcommit_ram"]
    cpu_cap = host["cores"] * lim["overcommit_cpu"]
    disk_cap = max(0.0, host["disk_total_mb"] - lim["reserve_disk_mb"]) * lim["overcommit_disk"]

    if used["ram_mb"] + ram_mb > ram_cap:
        raise UserError(
            f"Not enough RAM on the node. Requested **{fmt_mb(ram_mb)}**, "
            f"**{fmt_mb(max(0, ram_cap - used['ram_mb']))}** still allocatable.",
            "Node is full",
        )
    if used["cpu"] + cpu > cpu_cap:
        raise UserError(
            f"Not enough CPU on the node. Requested **{cpu}** cores, "
            f"**{max(0, int(cpu_cap - used['cpu']))}** still allocatable.",
            "Node is full",
        )
    if used["disk_mb"] + disk_mb > disk_cap:
        raise UserError(
            f"Not enough disk on the node. Requested **{fmt_mb(disk_mb)}**, "
            f"**{fmt_mb(max(0, disk_cap - used['disk_mb']))}** still allocatable.",
            "Node is full",
        )


async def check_user_quota(db: Database, user_id: int) -> None:
    limit = await db.get_limit(user_id)
    if limit is None:
        limit = int(cfg.limits["default_max_vps"])
    count = await db.count_by_owner(user_id)
    if count >= limit:
        raise UserError(
            f"<@{user_id}> already has **{count}/{limit}** VPS. Raise the limit with `{cfg.prefix}setlimit`.",
            "VPS limit reached",
        )


async def provision(vps: dict[str, Any], progress: Callable[[int], Awaitable[None]]) -> tuple[str, str, Optional[str]]:
    """Create + configure the server on the active backend. Returns (root_password, ip, warning); rolls back on failure."""
    return await BACKEND.provision(vps, progress)


async def destroy(vps: dict[str, Any]) -> None:
    await BACKEND.destroy(vps)


async def power(vps: dict[str, Any], action: str) -> None:
    await BACKEND.power(vps, action)


async def reset_password(vps: dict[str, Any]) -> str:
    return await BACKEND.reset_password(vps)


async def apply_resize(vps: dict[str, Any], ram_mb: int, cpu: int, disk_mb: int) -> Optional[str]:
    return await BACKEND.resize(vps, ram_mb, cpu, disk_mb)


service = SimpleNamespace(validate_specs=validate_specs, check_capacity=check_capacity, check_user_quota=check_user_quota, provision=provision, destroy=destroy, power=power, reset_password=reset_password, apply_resize=apply_resize, DEPLOY_STEPS=DEPLOY_STEPS)


# ══════════════════════════════════════════════════════════════════════
# BACKENDS · LXC (LXD) / Proxmox (CTs) / Convoy (KVM VMs)
# One backend is active per install (config.json → "backend"). Everything above
# the UI talks to the Backend interface only.
# ══════════════════════════════════════════════════════════════════════
BACKEND: Optional["Backend"] = None  # created in main()


def _json_meta(vps: dict[str, Any]) -> dict[str, Any]:
    try:
        data = json.loads(vps.get("meta") or "{}")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _deep_merge(base: dict, extra: dict) -> dict:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


class Backend:
    """Interface implemented by every hosting backend. Raise UserError / LXCError for user-visible problems."""

    kind = "base"
    label = "Base"

    def __init__(self) -> None:
        self.db: Optional[Database] = None

    # ── helpers ──────────────────────────────────────────
    def meta(self, vps: dict[str, Any]) -> dict[str, Any]:
        return _json_meta(vps)

    async def save_meta(self, vps_id: int, meta: dict[str, Any]) -> None:
        await self.db.update_vps(vps_id, meta=json.dumps(meta))

    async def close(self) -> None:
        return None

    # ── to implement ─────────────────────────────────────
    async def provision(self, vps: dict[str, Any], progress: Callable[[int], Awaitable[None]]) -> tuple[str, str, Optional[str]]:
        """Create + configure. Returns (root_password, ip, warning). Must roll back on failure and re-raise."""
        raise NotImplementedError

    async def destroy(self, vps: dict[str, Any]) -> None:
        raise NotImplementedError

    async def status(self, vps: dict[str, Any]) -> tuple[str, Optional[str]]:
        """(running|stopped|missing|unknown|…, ip)"""
        raise NotImplementedError

    async def _do_power(self, vps: dict[str, Any], action: str) -> None:
        raise NotImplementedError

    async def _set_password(self, vps: dict[str, Any], password: str) -> None:
        raise UserError("Password resets are not supported by this backend. Use your provider's panel.", "Not supported")

    async def stats(self, vps: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    async def resize(self, vps: dict[str, Any], ram_mb: int, cpu: int, disk_mb: int) -> Optional[str]:
        raise UserError("Resizing is not supported by this backend.", "Not supported")

    async def ssh_session(self, vps: dict[str, Any]) -> tuple[str, str]:
        raise NotImplementedError

    async def host_resources(self) -> Optional[dict[str, float]]:
        """{'ram_total_mb','cores','disk_total_mb'} for over-allocation checks, or None to skip them."""
        return None

    async def host_stats(self) -> Optional[dict[str, Any]]:
        return None

    async def healthcheck(self) -> list[tuple[str, str]]:
        return []

    # ── shared logic ─────────────────────────────────────
    async def statuses(self, vpss: list[dict[str, Any]]) -> dict[str, str]:
        """name -> status for many VPS (used by lists and the status board)."""
        sem = asyncio.Semaphore(6)

        async def one(v: dict[str, Any]) -> tuple[str, str]:
            async with sem:
                try:
                    return v["name"], (await self.status(v))[0]
                except (LXCError, UserError):
                    return v["name"], "unknown"

        return dict(await asyncio.gather(*(one(v) for v in vpss[:60])))

    async def power(self, vps: dict[str, Any], action: str) -> None:
        if action not in ("start", "stop", "restart"):
            raise ValueError(action)
        state, _ = await self.status(vps)
        if state == "missing":
            raise UserError("The server for this VPS does not exist on the backend.", "Server missing")
        running = state == "running"
        if state != "unknown":
            if action == "start" and running:
                raise UserError("This VPS is already running.", "Already running")
            if action == "stop" and not running:
                raise UserError("This VPS is already stopped.", "Already stopped")
        await self._do_power(vps, "start" if (action == "restart" and not running) else action)

    async def reset_password(self, vps: dict[str, Any]) -> str:
        state, _ = await self.status(vps)
        if state != "running":
            raise UserError("Start the VPS first, the password can only be reset while it is running.", "VPS is offline")
        password = gen_password()
        await self._set_password(vps, password)
        return password


# ─────────────────────────────────────────────────────────
# LXC / LXD
# ─────────────────────────────────────────────────────────
class LXCBackend(Backend):
    kind = "lxc"
    label = "LXD / LXC containers"

    def _ex(self, vps: dict[str, Any]):
        return functools.partial(_exec, vps["name"])

    async def provision(self, vps, progress):
        name = vps["name"]
        os_info = cfg.os_choices.get(vps["os_key"])
        if not os_info:
            raise UserError("That operating system is not configured.", "Unknown OS")
        ex = self._ex(vps)
        warning: Optional[str] = None
        try:
            await progress(0)
            await init_container(name, os_info["image"])
            await progress(1)
            warning = await set_limits(name, vps["ram_mb"], vps["cpu"], vps["disk_mb"])
            await progress(2)
            await start(name)
            ip = await wait_ready(name)
            await progress(3)
            await install_tools(ex, os_info["family"])
            await progress(4)
            await configure_ssh(ex, os_info["family"])
            password = gen_password()
            await set_root_password(ex, password)
            return password, ip or "pending", warning
        except BaseException:
            log.warning("Provisioning of %s failed, rolling back", name)
            try:
                await delete(name)
            except Exception:  # noqa: BLE001 - rollback must never mask the original error
                log.exception("Rollback delete of %s failed", name)
            raise

    async def destroy(self, vps):
        await delete(vps["name"])

    async def status(self, vps):
        item = await info(vps["name"])
        if item is None:
            return "missing", None
        return str(item.get("status", "unknown")).lower(), ipv4_of(item)

    async def statuses(self, vpss):
        try:
            return await status_map()
        except LXCError:
            return {}

    async def _do_power(self, vps, action):
        name = vps["name"]
        if action == "start":
            await start(name)
        elif action == "stop":
            await stop(name)
        else:
            await restart(name)

    async def _set_password(self, vps, password):
        await set_root_password(self._ex(vps), password)

    async def stats(self, vps):
        state, _ = await self.status(vps)
        if state in ("missing",) or state != "running":
            return {"status": state}
        return await sample_stats(vps["name"], vps["cpu"])

    async def resize(self, vps, ram_mb, cpu, disk_mb):
        return await set_limits(vps["name"], ram_mb, cpu, disk_mb)

    async def ssh_session(self, vps):
        return await generate_tmate(self._ex(vps))

    async def host_resources(self):
        h = await host_stats()
        return {"ram_total_mb": h["ram_total_mb"], "cores": h["cores"], "disk_total_mb": h["disk_total_mb"]}

    async def host_stats(self):
        return await host_stats()

    async def healthcheck(self):
        rc, out, err = await _run("version", check=False, timeout=20)
        lines = [("lxc client/server", " · ".join(x.strip() for x in out.splitlines() if x.strip()) or err.strip() or "no output")]
        pool = cfg.lxc.get("storage_pool")
        if pool:
            rc, _, _ = await _run("storage", "show", pool, check=False, timeout=20)
            lines.append((f"storage pool `{pool}`", "✔ found" if rc == 0 else "✖ not found"))
        net = cfg.lxc.get("network")
        if net:
            rc, _, _ = await _run("network", "show", net, check=False, timeout=20)
            lines.append((f"network `{net}`", "✔ found" if rc == 0 else "✖ not found"))
        return lines


# ─────────────────────────────────────────────────────────
# Proxmox VE (LXC containers through the REST API; in-container setup through node SSH + `pct exec`)
# ─────────────────────────────────────────────────────────
class ProxmoxBackend(Backend):
    kind = "proxmox"
    label = "Proxmox VE containers"

    def __init__(self) -> None:
        super().__init__()
        self._session: Optional[aiohttp.ClientSession] = None
        self._create_lock = asyncio.Lock()

    @property
    def p(self) -> dict[str, Any]:
        return cfg.data["proxmox"]

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    # ── REST ─────────────────────────────────────────────
    async def _api(self, method: str, path: str, data: Optional[dict[str, Any]] = None, timeout: float = 60) -> Any:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        headers = {"Authorization": f"PVEAPIToken={self.p['user']}!{self.p['token_name']}={cfg.proxmox_secret}"}
        url = f"https://{self.p['host']}:{int(self.p.get('port', 8006))}/api2/json{path}"
        form = {k: str(v) for k, v in data.items()} if data else None
        try:
            async with self._session.request(
                method, url, headers=headers, data=form,
                ssl=None if self.p.get("verify_ssl") else False,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                text, code = await resp.text(), resp.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise LXCError(f"Cannot reach the Proxmox API ({exc.__class__.__name__}).") from None
        if code >= 400:
            msg = text
            try:
                body = json.loads(text)
                msg = body.get("message") or json.dumps(body.get("errors") or body)
            except ValueError:
                pass
            raise LXCError(f"Proxmox API {code}: {_clean(msg)}")
        try:
            return json.loads(text).get("data")
        except (ValueError, AttributeError):
            return None

    async def _wait_task(self, upid: Any, timeout: float = 600) -> None:
        if not isinstance(upid, str) or not upid.startswith("UPID"):
            return
        node = self.p["node"]
        deadline = time.monotonic() + timeout
        path = f"/nodes/{node}/tasks/{urllib.parse.quote(upid, safe='')}/status"
        while time.monotonic() < deadline:
            st = await self._api("GET", path)
            if st and st.get("status") == "stopped":
                if st.get("exitstatus") != "OK":
                    raise LXCError(f"Proxmox task failed: {_clean(str(st.get('exitstatus')))}")
                return
            await asyncio.sleep(2)
        raise LXCError("A Proxmox task timed out.")

    # ── node SSH (pct exec) ──────────────────────────────
    def _ssh_enabled(self) -> bool:
        ns = self.p.get("node_ssh") or {}
        return bool(ns.get("enabled")) and bool(ns.get("key_file")) and Path(str(ns["key_file"])).exists()

    async def _node_run(self, remote_cmd: str, stdin: Optional[str] = None, timeout: float = 120, check: bool = True):
        if not self._ssh_enabled():
            raise LXCError("Node SSH is not configured (proxmox.node_ssh), so commands inside the container are unavailable.")
        ns = self.p["node_ssh"]
        argv = ["ssh", "-i", str(ns["key_file"]), "-p", str(int(ns.get("port", 22))),
                "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=8",
                f"{ns.get('user', 'root')}@{ns.get('host', '127.0.0.1')}", remote_cmd]
        return await _spawn(argv, stdin=stdin, timeout=timeout, check=check)

    async def _ex(self, vmid: int, *cmd: str, stdin: Optional[str] = None, timeout: float = 120,
                  check: bool = True, env: Optional[dict[str, str]] = None):
        inner = list(cmd)
        if env:
            inner = ["env", *[f"{k}={v}" for k, v in env.items()], *inner]
        return await self._node_run(shlex.join(["pct", "exec", str(int(vmid)), "--", *inner]),
                                    stdin=stdin, timeout=timeout, check=check)

    # ── helpers ──────────────────────────────────────────
    def _vmid(self, vps: dict[str, Any]) -> Optional[int]:
        v = self.meta(vps).get("vmid")
        return int(v) if isinstance(v, int) or (isinstance(v, str) and v.isdigit()) else None

    async def _current(self, vmid: int) -> Optional[dict[str, Any]]:
        try:
            return await self._api("GET", f"/nodes/{self.p['node']}/lxc/{vmid}/status/current")
        except LXCError as exc:
            low = exc.message.lower()
            if "does not exist" in low or "not exist" in low or " 404" in low:
                return None
            raise

    async def _alloc_ip(self, vps_id: int) -> Optional[str]:
        if not self.p.get("pool_start"):
            return None  # DHCP bridge
        used = {self.meta(v).get("ip") for v in await self.db.list_all() if v["id"] != vps_id}
        lo, hi = int(ipaddress.ip_address(self.p["pool_start"])), int(ipaddress.ip_address(self.p["pool_end"]))
        for n in range(lo, hi + 1):
            ip = str(ipaddress.ip_address(n))
            if ip not in used:
                return ip
        raise UserError("The container IP pool is exhausted. Widen pool_start/pool_end in config.json.", "No free IPs")

    async def _wait_ip(self, vmid: int, timeout: float = 90) -> Optional[str]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                ifaces = await self._api("GET", f"/nodes/{self.p['node']}/lxc/{vmid}/interfaces") or []
            except LXCError:
                ifaces = []
            for itf in ifaces:
                if itf.get("name") != "lo" and itf.get("inet"):
                    return str(itf["inet"]).split("/")[0]
            await asyncio.sleep(3)
        return None

    async def _wait_exec(self, vmid: int, timeout: float = 90) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rc, _, _ = await self._ex(vmid, "true", check=False, timeout=20)
            if rc == 0:
                return
            await asyncio.sleep(3)
        raise LXCError("Could not run commands in the container through node SSH.")

    async def _destroy_vmid(self, vmid: int) -> None:
        node = self.p["node"]
        cur = await self._current(vmid)
        if cur is None:
            return
        if str(cur.get("status")) == "running":
            await self._wait_task(await self._api("POST", f"/nodes/{node}/lxc/{vmid}/status/stop"), 120)
        upid = await self._api("DELETE", f"/nodes/{node}/lxc/{vmid}?purge=1&destroy-unreferenced-disks=1")
        await self._wait_task(upid, 300)

    # ── interface ────────────────────────────────────────
    async def provision(self, vps, progress):
        os_info = cfg.os_choices.get(vps["os_key"])
        if not os_info or not os_info.get("template"):
            raise UserError("That operating system has no Proxmox `template` configured.", "Unknown OS")
        family, node, p = os_info.get("family", "debian"), self.p["node"], self.p
        password, vmid, warning = gen_password(), None, None
        try:
            await progress(0)
            async with self._create_lock:  # nextid + IP are only unique once the CT exists
                vmid = int(await self._api("GET", "/cluster/nextid"))
                ip = await self._alloc_ip(vps["id"])
                await self.save_meta(vps["id"], {"vmid": vmid, "ip": ip})
                if ip:
                    prefix = ipaddress.ip_network(p["subnet"], strict=False).prefixlen
                    net = f"name=eth0,bridge={p['bridge']},ip={ip}/{prefix},gw={p['gateway']}"
                else:
                    net = f"name=eth0,bridge={p['bridge']},ip=dhcp"
                params: dict[str, Any] = {
                    "vmid": vmid, "ostemplate": os_info["template"], "hostname": vps["name"],
                    "memory": vps["ram_mb"], "swap": int(p.get("swap_mb", 0)), "cores": vps["cpu"],
                    "rootfs": f"{p['storage']}:{max(1, -(-vps['disk_mb'] // 1024))}",
                    "net0": net, "password": password, "unprivileged": 1 if p.get("unprivileged", True) else 0,
                    "onboot": 1, "start": 0,
                }
                if p.get("dns"):
                    params["nameserver"] = p["dns"]
                if p.get("nesting"):
                    params["features"] = "nesting=1"
                await self._wait_task(await self._api("POST", f"/nodes/{node}/lxc", params, timeout=120), 900)

            await progress(1)  # CPU / RAM / disk limits were applied atomically at creation
            await progress(2)
            await self._wait_task(await self._api("POST", f"/nodes/{node}/lxc/{vmid}/status/start"), 120)
            ip = ip or await self._wait_ip(vmid)
            if ip:
                await self.save_meta(vps["id"], {"vmid": vmid, "ip": ip})

            await progress(3)
            if self._ssh_enabled():
                await self._wait_exec(vmid)
                ex = functools.partial(self._ex, vmid)
                await install_tools(ex, family)
                await progress(4)
                await configure_ssh(ex, family)
            else:
                await progress(4)
                warning = "Node SSH is not configured: extra tools were not installed and the SSH button is unavailable."
            return password, ip or "pending", warning
        except BaseException:
            log.warning("Provisioning of VPS %s failed, rolling back", vps["id"])
            if vmid is not None:
                try:
                    await self._destroy_vmid(vmid)
                except Exception:  # noqa: BLE001
                    log.exception("Rollback of CT %s failed", vmid)
            raise

    async def destroy(self, vps):
        vmid = self._vmid(vps)
        if vmid is not None:
            await self._destroy_vmid(vmid)

    async def status(self, vps):
        vmid = self._vmid(vps)
        if vmid is None:
            return "missing", None
        cur = await self._current(vmid)
        if cur is None:
            return "missing", None
        return str(cur.get("status", "unknown")).lower(), self.meta(vps).get("ip")

    async def statuses(self, vpss):
        try:
            rows = await self._api("GET", f"/nodes/{self.p['node']}/lxc") or []
        except LXCError:
            return {}
        by_vmid = {int(r["vmid"]): str(r.get("status", "unknown")).lower() for r in rows}
        out = {}
        for v in vpss:
            vmid = self._vmid(v)
            out[v["name"]] = by_vmid.get(vmid, "missing") if vmid is not None else "missing"
        return out

    async def _do_power(self, vps, action):
        vmid, node = self._vmid(vps), self.p["node"]
        if vmid is None:
            raise UserError("This VPS has no container on the node.", "Server missing")
        if action == "start":
            upid = await self._api("POST", f"/nodes/{node}/lxc/{vmid}/status/start")
        elif action == "stop":
            upid = await self._api("POST", f"/nodes/{node}/lxc/{vmid}/status/shutdown", {"forceStop": 1, "timeout": 30}, timeout=90)
        else:
            upid = await self._api("POST", f"/nodes/{node}/lxc/{vmid}/status/reboot")
        await self._wait_task(upid, 120)

    async def _set_password(self, vps, password):
        vmid = self._vmid(vps)
        await self._ex(vmid, "chpasswd", stdin=f"root:{password}\n", timeout=30)

    async def stats(self, vps):
        vmid = self._vmid(vps)
        cur = await self._current(vmid) if vmid is not None else None
        if cur is None:
            return {"status": "missing"}
        state = str(cur.get("status", "unknown")).lower()
        if state != "running":
            return {"status": state}
        return {
            "status": "running",
            "cpu_pct": min(100.0, float(cur.get("cpu", 0)) * 100),
            "ram_used_mb": float(cur.get("mem", 0)) / 1048576,
            "disk_used_mb": float(cur.get("disk", 0)) / 1048576,
            "uptime_s": cur.get("uptime"),
            "ip": self.meta(vps).get("ip"),
            "processes": 0,
        }

    async def resize(self, vps, ram_mb, cpu, disk_mb):
        vmid, node = self._vmid(vps), self.p["node"]
        if vmid is None:
            raise UserError("This VPS has no container on the node.", "Server missing")
        if disk_mb < vps["disk_mb"]:
            raise UserError("Proxmox cannot shrink a container's disk.", "Cannot shrink")
        await self._api("PUT", f"/nodes/{node}/lxc/{vmid}/config", {"memory": ram_mb, "cores": cpu})
        if disk_mb > vps["disk_mb"]:
            upid = await self._api("PUT", f"/nodes/{node}/lxc/{vmid}/resize",
                                   {"disk": "rootfs", "size": f"{max(1, -(-disk_mb // 1024))}G"})
            await self._wait_task(upid, 300)
        return None

    async def ssh_session(self, vps):
        vmid = self._vmid(vps)
        if vmid is None:
            raise UserError("This VPS has no container on the node.", "Server missing")
        return await generate_tmate(functools.partial(self._ex, vmid))

    async def host_resources(self):
        st = await self._api("GET", f"/nodes/{self.p['node']}/status")
        sto = await self._api("GET", f"/nodes/{self.p['node']}/storage/{self.p['storage']}/status")
        return {
            "ram_total_mb": float(st["memory"]["total"]) / 1048576,
            "cores": int((st.get("cpuinfo") or {}).get("cpus", 1)),
            "disk_total_mb": float(sto.get("total", 0)) / 1048576,
        }

    async def host_stats(self):
        st = await self._api("GET", f"/nodes/{self.p['node']}/status")
        sto = await self._api("GET", f"/nodes/{self.p['node']}/storage/{self.p['storage']}/status")
        load = [float(x) for x in (st.get("loadavg") or [0, 0, 0])][:3]
        return {
            "cpu_pct": float(st.get("cpu", 0)) * 100,
            "cores": int((st.get("cpuinfo") or {}).get("cpus", 1)),
            "load": tuple(load + [0.0] * (3 - len(load))),
            "ram_total_mb": float(st["memory"]["total"]) / 1048576,
            "ram_used_mb": float(st["memory"]["used"]) / 1048576,
            "disk_total_mb": float(sto.get("total", 0)) / 1048576,
            "disk_used_mb": float(sto.get("used", 0)) / 1048576,
            "uptime_s": float(st.get("uptime", 0)),
        }

    async def healthcheck(self):
        out: list[tuple[str, str]] = []
        try:
            ver = await self._api("GET", "/version")
            out.append(("API", f"✔ Proxmox VE {ver.get('version', '?')}"))
        except LXCError as exc:
            return [("API", f"✖ {exc.message}")]
        try:
            await self._api("GET", f"/nodes/{self.p['node']}/status")
            out.append((f"node `{self.p['node']}`", "✔ reachable"))
        except LXCError as exc:
            out.append((f"node `{self.p['node']}`", f"✖ {exc.message}"))
        try:
            content = await self._api("GET", f"/nodes/{self.p['node']}/storage/{self.p.get('template_storage', 'local')}/content?content=vztmpl") or []
            have = {c.get("volid") for c in content}
            for key, o in cfg.os_choices.items():
                out.append((f"template `{key}`", "✔ present" if o.get("template") in have else "✖ not downloaded"))
        except LXCError as exc:
            out.append(("templates", f"✖ {exc.message}"))
        if self._ssh_enabled():
            rc, _, err = await self._node_run("true", check=False, timeout=15)
            out.append(("node SSH", "✔ ok" if rc == 0 else f"✖ {_clean(err)}"))
        else:
            out.append(("node SSH", "⚠ disabled / key missing (tools install, SSH button and password reset won't work)"))
        return out


# ─────────────────────────────────────────────────────────
# Convoy (KVM virtual machines through the Convoy REST API)
# Endpoint paths live in config.json → convoy.endpoints so they can be corrected without touching the code.
# ─────────────────────────────────────────────────────────
class ConvoyBackend(Backend):
    kind = "convoy"
    label = "Convoy KVM virtual machines"

    def __init__(self) -> None:
        super().__init__()
        self._session: Optional[aiohttp.ClientSession] = None
        self._lock = asyncio.Lock()

    @property
    def c(self) -> dict[str, Any]:
        return cfg.data["convoy"]

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _req(self, key: str, body: Optional[dict[str, Any]] = None, **fmt: Any) -> Any:
        method, path = self.c["endpoints"][key]
        for k, v in fmt.items():
            if not re.fullmatch(r"[0-9A-Za-z-]{1,64}", str(v)):
                raise LXCError("Invalid identifier for the Convoy API.")
            fmt[k] = str(v)
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        url = self.c["url"].rstrip("/") + path.format(**fmt)
        headers = {"Authorization": f"Bearer {cfg.convoy_token}", "Accept": "application/json"}
        try:
            async with self._session.request(
                method, url, headers=headers, json=body,
                ssl=None if self.c.get("verify_ssl", True) else False,
                timeout=aiohttp.ClientTimeout(total=90),
            ) as resp:
                text, code = await resp.text(), resp.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise LXCError(f"Cannot reach Convoy ({exc.__class__.__name__}).") from None
        if code >= 400:
            msg = text
            try:
                j = json.loads(text)
                msg = j.get("message") or text
                if j.get("errors"):
                    msg += " " + json.dumps(j["errors"])
            except ValueError:
                pass
            err = LXCError(f"Convoy API {code}: {_clean(msg)}")
            err.status = code  # type: ignore[attr-defined]
            raise err
        if not text.strip():
            return {}
        try:
            return json.loads(text)
        except ValueError:
            return {}

    @staticmethod
    def _data(resp: Any) -> dict[str, Any]:
        if isinstance(resp, dict):
            d = resp.get("data", resp)
            return d if isinstance(d, dict) else {}
        return {}

    @staticmethod
    def _ip_of(data: dict[str, Any]) -> Optional[str]:
        for key in ("addresses", "ipv4", "ip", "ip_address", "address"):
            if key in data and data[key]:
                m = _IPV4_RE.search(json.dumps(data[key]))
                if m:
                    return m.group(0)
        return None

    @staticmethod
    def _state(data: dict[str, Any]) -> str:
        raw = str(data.get("state") or data.get("power_state") or data.get("status") or "").lower()
        if raw in ("running", "started", "on", "online"):
            return "running"
        if raw in ("stopped", "shutdown", "off", "offline", "stop"):
            return "stopped"
        if raw in ("installing", "creating", "pending"):
            return "creating"
        return "unknown"

    def _ids(self, vps: dict[str, Any]) -> dict[str, Any]:
        m = self.meta(vps)
        if not m.get("uuid"):
            raise UserError("This VPS has no Convoy server attached.", "Server missing")
        return m

    async def _show(self, m: dict[str, Any]) -> Optional[dict[str, Any]]:
        try:
            return self._data(await self._req("show", id=m.get("id") or m["uuid"]))
        except LXCError as exc:
            if getattr(exc, "status", 0) == 404:
                return None
            raise

    # ── interface ────────────────────────────────────────
    async def provision(self, vps, progress):
        os_info = cfg.os_choices.get(vps["os_key"])
        if not os_info or not os_info.get("template_uuid"):
            raise UserError("That operating system has no Convoy `template_uuid` configured.", "Unknown OS")
        c, password, meta = self.c, gen_password(), {}
        try:
            await progress(0)
            async with self._lock:
                used = {self.meta(v).get("address_id") for v in await self.db.list_all() if v["id"] != vps["id"]}
                free = [a for a in (c.get("address_ids") or []) if a not in used]
                if c.get("address_ids") and not free:
                    raise UserError("No free IP addresses are left in convoy.address_ids.", "No free IPs")
                address_ids = free[:1]
                payload: dict[str, Any] = {
                    "node_id": c["node_id"], "user_id": c["user_id"], "name": vps["name"], "hostname": vps["name"],
                    "vmid": None,
                    "limits": {
                        "cpu": vps["cpu"], "memory": vps["ram_mb"] * 1048576, "disk": vps["disk_mb"] * 1048576,
                        "snapshots": None, "backups": None, "bandwidth": None, "address_ids": address_ids,
                    },
                    "account_password": password, "should_create_server": True,
                    "template_uuid": os_info["template_uuid"], "start_on_completion": True,
                }
                _deep_merge(payload, c.get("create_extra") or {})
                data = self._data(await self._req("create", payload))
                if not data.get("uuid"):
                    raise LXCError("Convoy did not return a server UUID.")
                meta = {"uuid": data["uuid"], "id": data.get("id"), "address_id": address_ids[0] if address_ids else None}
                await self.save_meta(vps["id"], meta)

            await progress(1)
            await progress(2)
            deadline, ip = time.monotonic() + 900, None
            while time.monotonic() < deadline:
                d = await self._show(meta)
                if d is None:
                    raise LXCError("The server disappeared from Convoy during installation.")
                st = str(d.get("status") or "").lower()
                if st in ("install_failed", "failed", "error"):
                    raise LXCError("Convoy reported that the installation failed.")
                if st not in ("installing", "creating", "pending"):
                    ip = self._ip_of(d)
                    break
                await asyncio.sleep(5)
            else:
                raise LXCError("Convoy took too long to install the server.")
            await progress(3)
            await progress(4)
            if ip:
                meta["ip"] = ip
                await self.save_meta(vps["id"], meta)
            return password, ip or "pending", None
        except BaseException:
            log.warning("Provisioning of VPS %s failed, rolling back", vps["id"])
            if meta.get("uuid"):
                try:
                    await self._req("delete", id=meta.get("id") or meta["uuid"])
                except Exception:  # noqa: BLE001
                    log.exception("Rollback delete on Convoy failed")
            raise

    async def destroy(self, vps):
        m = self.meta(vps)
        if not m.get("uuid"):
            return
        try:
            await self._req("delete", id=m.get("id") or m["uuid"])
        except LXCError as exc:
            if getattr(exc, "status", 0) != 404:
                raise

    async def status(self, vps):
        m = self.meta(vps)
        if not m.get("uuid"):
            return "missing", None
        d = await self._show(m)
        if d is None:
            return "missing", None
        return self._state(d), self._ip_of(d) or m.get("ip")

    async def _do_power(self, vps, action):
        m = self._ids(vps)
        state = (self.c.get("power_states") or {}).get(action, action)
        await self._req("power", {"state": state}, uuid=m["uuid"])

    async def stats(self, vps):
        state, ip = await self.status(vps)
        return {"status": state, "ip": ip, "limited": True}

    async def ssh_session(self, vps):
        _, ip = await self.status(vps)
        if not ip:
            raise UserError("Convoy did not report an IP address for this VM yet.", "No IP")
        m = self.meta(vps)
        panel = f"{self.c['url'].rstrip('/')}/servers/{m.get('uuid', '')}"
        return f"ssh root@{ip}", panel

    async def healthcheck(self):
        try:
            await self._req("ping")
            return [("API", "✔ reachable and token accepted"), ("endpoints", "create/show/delete/power are used by the bot; verify them with a test VPS")]
        except LXCError as exc:
            return [("API", f"✖ {exc.message}")]


def make_backend() -> Backend:
    return {"lxc": LXCBackend, "proxmox": ProxmoxBackend, "convoy": ConvoyBackend}[cfg.backend]()


# ══════════════════════════════════════════════════════════════════════
# COMPONENTS V2 UI
# ══════════════════════════════════════════════════════════════════════


TextDisplay = discord.ui.TextDisplay

STATUS_LABEL = {
    "running": "🟢 Running",
    "stopped": "🔴 Stopped",
    "frozen": "🟡 Frozen",
    "suspended": "🟠 Suspended",
    "creating": "🔵 Deploying",
    "broken": "❌ Needs reinstall",
    "missing": "⚫ Container missing",
    "unknown": "⚪ Unknown",
}


# ─────────────────────────────────────────────────────────
# Primitives
# ─────────────────────────────────────────────────────────
def _footer() -> discord.ui.TextDisplay:
    return TextDisplay(f"-# {cfg.brand} • {cfg.tagline}")


def _sep(large: bool = False, visible: bool = True) -> discord.ui.Separator:
    return discord.ui.Separator(
        visible=visible,
        spacing=discord.SeparatorSpacing.large if large else discord.SeparatorSpacing.small,
    )


def _banner() -> Optional[discord.ui.MediaGallery]:
    if not cfg.banner_url:
        return None
    item = discord.MediaGalleryItem(cfg.banner_url)
    # MediaGallery takes a sequence of items; tolerate a *items signature as well.
    params = list(inspect.signature(discord.ui.MediaGallery.__init__).parameters.values())[1:2]
    if params and params[0].kind is inspect.Parameter.VAR_POSITIONAL:
        return discord.ui.MediaGallery(item)
    return discord.ui.MediaGallery([item])


def _card(*texts: str) -> discord.ui.Item:
    """Text block with the brand logo as Section thumbnail (plain text if no logo is configured)."""
    if cfg.logo_url:
        return discord.ui.Section(*[TextDisplay(t) for t in texts[:3]], accessory=discord.ui.Thumbnail(cfg.logo_url))
    return TextDisplay("\n".join(texts))


def _container(color: str, *children: Optional[discord.ui.Item]) -> discord.ui.Container:
    return discord.ui.Container(*[c for c in children if c is not None], accent_colour=cfg.color(color))


def _layout(container: discord.ui.Container, timeout: Optional[float] = None) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView(timeout=timeout)
    view.add_item(container)
    return view


def os_label(os_key: str) -> str:
    return cfg.os_choices.get(os_key, {}).get("label", os_key)


def spec_block(ram_mb: int, cpu: int, disk_mb: int, os_key: Optional[str] = None) -> str:
    os_line = f"OS    ▸ {os_label(os_key)}\n" if os_key else ""
    return (
        "```\n"
        f"RAM   ▸ {fmt_mb(ram_mb)}\n"
        f"CPU   ▸ {cpu} vCore{'s' if cpu != 1 else ''}\n"
        f"DISK  ▸ {fmt_mb(disk_mb)}\n"
        f"{os_line}"
        "```"
    )


# ─────────────────────────────────────────────────────────
# Message views: success / error / warning / info
# ─────────────────────────────────────────────────────────
def _message(color: str, icon: str, title: str, description: str,
             fields: Optional[Sequence[tuple[str, str]]] = None, banner: bool = False) -> discord.ui.LayoutView:
    body = description
    if fields:
        body += ("\n\n" if body else "") + "\n".join(f"**{k}** ›  {v}" for k, v in fields)
    container = _container(
        color,
        _banner() if banner else None,
        TextDisplay(f"## {icon} {title}"),
        _sep(),
        TextDisplay(body or "\u200b"),
        _sep(),
        _footer(),
    )
    return _layout(container)


def success_view(title: str, description: str = "", fields: Optional[Sequence[tuple[str, str]]] = None,
                 banner: bool = False) -> discord.ui.LayoutView:
    return _message("success", "✅", title, description, fields, banner)


def error_view(title: str, description: str = "", fields: Optional[Sequence[tuple[str, str]]] = None) -> discord.ui.LayoutView:
    return _message("error", "❌", title, description, fields)


def warning_view(title: str, description: str = "", fields: Optional[Sequence[tuple[str, str]]] = None) -> discord.ui.LayoutView:
    return _message("warning", "⚠️", title, description, fields)


def info_view(title: str, description: str = "", fields: Optional[Sequence[tuple[str, str]]] = None,
              banner: bool = False) -> discord.ui.LayoutView:
    return _message("secondary", "ℹ️", title, description, fields, banner)


def log_view(title: str, fields: Sequence[tuple[str, str]], color: str = "primary") -> discord.ui.LayoutView:
    lines = "\n".join(f"**{k}** ›  {v}" for k, v in fields)
    container = _container(color, TextDisplay(f"### 📜 {title}"), _sep(), TextDisplay(lines), TextDisplay(f"-# {ts()}"))
    return _layout(container)


# ─────────────────────────────────────────────────────────
# Deployment progress (edit-based animation)
# ─────────────────────────────────────────────────────────
def deploy_progress_view(step: int, *, ram_mb: int, cpu: int, disk_mb: int, os_key: Optional[str],
                         owner_id: int, error: Optional[str] = None) -> discord.ui.LayoutView:
    total = len(DEPLOY_STEPS)
    lines = []
    for i, label in enumerate(DEPLOY_STEPS):
        if error and i == step:
            icon = "❌"
        elif i < step:
            icon = "✅"
        elif i == step:
            icon = "⏳"
        else:
            icon = "▫️"
        lines.append(f"{icon}  {label}")
    percent = 100 if step >= total else step / total * 100
    color = "error" if error else "primary"
    container = _container(
        color,
        _banner(),
        _card("# 🚀 Deploying your VPS", f"-# For <@{owner_id}>"),
        _sep(),
        TextDisplay(spec_block(ram_mb, cpu, disk_mb, os_key)),
        _sep(large=True),
        TextDisplay("\n".join(lines)),
        TextDisplay(f"`{bar(percent, 16)}`"),
        TextDisplay(f"**Error:** {error}") if error else TextDisplay("-# This usually takes 1–3 minutes."),
        _sep(),
        _footer(),
    )
    return _layout(container)


# ─────────────────────────────────────────────────────────
# VPS control panel (PERSISTENT)
# ─────────────────────────────────────────────────────────
class ActionButton(discord.ui.Button):
    """Persistent panel button. custom_id is fixed per action; the VPS is resolved from the message ID."""

    def __init__(self, action: str, label: str, style: discord.ButtonStyle, emoji: str,
                 vps_id: Optional[int] = None, disabled: bool = False) -> None:
        super().__init__(style=style, label=label, emoji=emoji, custom_id=f"gavio:panel:{action}", disabled=disabled)
        self.action = action
        self.vps_id = vps_id

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("VPS")
        if cog is None:
            await interaction.response.send_message(view=error_view("Unavailable", "The VPS module is not loaded."), ephemeral=True)
            return
        await cog.handle_panel_action(interaction, self.action, self.vps_id)


def vps_panel_view(vps: Optional[dict[str, Any]], *, status: Optional[str] = None, ip: Optional[str] = None,
                   password: Optional[str] = None, disabled: bool = False,
                   notice: Optional[str] = None) -> discord.ui.LayoutView:
    """Banner → header+specs → status → (credentials) → 2 rows of controls. Call with vps=None for the persistent skeleton."""
    vid = vps["id"] if vps else None
    B = discord.ButtonStyle
    row1 = discord.ui.ActionRow(
        ActionButton("start", "Start", B.success, "🟢", vid, disabled),
        ActionButton("stop", "Stop", B.danger, "🔴", vid, disabled),
        ActionButton("restart", "Restart", B.secondary, "🔄", vid, disabled),
        ActionButton("ssh", "Generate SSH", B.primary, "🔑", vid, disabled),
    )
    row2 = discord.ui.ActionRow(
        ActionButton("stats", "Live Stats", B.secondary, "📊", vid, disabled),
        ActionButton("reinstall", "Reinstall", B.secondary, "🔁", vid, disabled),
        ActionButton("reset", "Reset Password", B.secondary, "🔐", vid, disabled),
        ActionButton("delete", "Delete", B.danger, "🗑️", vid, disabled),
    )

    if vps:
        header = _card(
            f"# 🖥️ VPS #{vps['id']}",
            f"-# `{vps['name']}` • Owner <@{vps['owner_id']}>",
            spec_block(vps["ram_mb"], vps["cpu"], vps["disk_mb"], vps["os_key"]),
        )
        shown = status or ("suspended" if vps["status"] == "suspended" else "unknown")
    else:
        header = _card("# 🖥️ VPS", "-# Control panel")
        shown = "unknown"
    status_line = TextDisplay(
        f"**Status** ›  {STATUS_LABEL.get(shown, shown)}   **IP** ›  `{ip or '—'}`\n-# Updated {ts()}"
    )

    secret = None
    if password:
        secret = TextDisplay(
            "### 🔐 Root credentials\n"
            "**User** ›  `root`\n"
            f"**Password**\n```\n{password}\n```\n"
            "-# Save this now, it is not stored anywhere. Use **Reset Password** to generate a new one."
        )

    container = _container(
        "primary",
        _banner(),
        header,
        _sep(),
        status_line,
        TextDisplay(f"> {notice}") if notice else None,
        _sep() if secret else None,
        secret,
        _sep(large=True),
        row1,
        row2,
        _sep(),
        _footer(),
    )
    return _layout(container)


def vps_deleted_view(vps_id: int) -> discord.ui.LayoutView:
    return _message("error", "🗑️", f"VPS #{vps_id} deleted", "This VPS no longer exists.")


# ─────────────────────────────────────────────────────────
# Timed (non-persistent) views
# ─────────────────────────────────────────────────────────
class CallbackButton(discord.ui.Button):
    def __init__(self, handler: Callable[[discord.Interaction], Awaitable[None]], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.handler = handler

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.handler(interaction)


class CallbackSelect(discord.ui.Select):
    def __init__(self, handler: Callable[[discord.Interaction, list[str]], Awaitable[None]], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.handler = handler

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.handler(interaction, list(self.values))


class TimedView(discord.ui.LayoutView):
    """Owner-locked view that re-renders itself in a disabled 'expired' state on timeout.

    Subclasses implement build(expired) which must add exactly the container(s) via self.add_item().
    """

    def __init__(self, owner_id: Optional[int] = None, timeout: float = 180.0) -> None:
        super().__init__(timeout=timeout)
        self.owner_id = owner_id
        self.message: Optional[discord.Message] = None

    def build(self, expired: bool = False) -> None:
        raise NotImplementedError

    def render(self, expired: bool = False) -> None:
        self.clear_items()
        self.build(expired)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.owner_id is None or interaction.user.id == self.owner_id or is_admin_user(interaction.user):
            return True
        await interaction.response.send_message(
            view=error_view("Not your menu", "Only the person who opened this menu can use it."), ephemeral=True
        )
        return False

    async def on_timeout(self) -> None:
        self.render(expired=True)
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        logging.getLogger("gavio.ui").exception("Error in %s", type(self).__name__, exc_info=error)
        view = error_view("Something went wrong", "An unexpected error occurred. Please try again.")
        if interaction.response.is_done():
            await interaction.followup.send(view=view, ephemeral=True)
        else:
            await interaction.response.send_message(view=view, ephemeral=True)


def _expired_footer(expired: bool) -> Optional[discord.ui.TextDisplay]:
    return TextDisplay("-# ⌛ This menu has expired. Run the command again.") if expired else None


async def respond(interaction: discord.Interaction, view: discord.ui.LayoutView, *, ephemeral: bool = True) -> discord.Message:
    """Send a view as the response/followup of an interaction and link it to TimedView for expiry editing."""
    if interaction.response.is_done():
        msg = await interaction.followup.send(view=view, ephemeral=ephemeral, wait=True)
    else:
        await interaction.response.send_message(view=view, ephemeral=ephemeral)
        msg = await interaction.original_response()
    if isinstance(view, TimedView):
        view.message = msg
    return msg


# ── Confirm ──────────────────────────────────────────────
class ConfirmView(TimedView):
    def __init__(self, owner_id: int, title: str, body: str,
                 on_confirm: Callable[[discord.Interaction], Awaitable[None]], *, danger: bool = True,
                 confirm_label: str = "Confirm", timeout: float = 60.0) -> None:
        super().__init__(owner_id, timeout)
        self.title, self.body, self.danger = title, body, danger
        self.on_confirm, self.confirm_label = on_confirm, confirm_label
        self.render()

    async def _confirm(self, interaction: discord.Interaction) -> None:
        self.stop()
        await self.on_confirm(interaction)

    async def _cancel(self, interaction: discord.Interaction) -> None:
        self.stop()
        await interaction.response.edit_message(view=info_view("Cancelled", "No changes were made."))

    def build(self, expired: bool = False) -> None:
        B = discord.ButtonStyle
        row = discord.ui.ActionRow(
            CallbackButton(self._confirm, style=B.danger if self.danger else B.success,
                           label=self.confirm_label, emoji="✔️", disabled=expired),
            CallbackButton(self._cancel, style=B.secondary, label="Cancel", emoji="✖️", disabled=expired),
        )
        self.add_item(_container(
            "warning",
            TextDisplay(f"## ⚠️ {self.title}"),
            _sep(),
            TextDisplay(self.body),
            _sep(),
            row,
            _expired_footer(expired),
            _footer(),
        ))


# ── OS selector for .create ──────────────────────────────
class OSSelectView(TimedView):
    def __init__(self, owner_id: int, target_id: int, ram_mb: int, cpu: int, disk_mb: int,
                 on_select: Callable[[discord.Interaction, str], Awaitable[None]], timeout: float = 120.0) -> None:
        super().__init__(owner_id, timeout)
        self.target_id, self.ram_mb, self.cpu, self.disk_mb = target_id, ram_mb, cpu, disk_mb
        self.on_select = on_select
        self.render()

    async def _selected(self, interaction: discord.Interaction, values: list[str]) -> None:
        self.stop()
        await self.on_select(interaction, values[0])

    async def _cancel(self, interaction: discord.Interaction) -> None:
        self.stop()
        await interaction.response.edit_message(view=info_view("Deployment cancelled", "Nothing was created."))

    def build(self, expired: bool = False) -> None:
        default = cfg.lxc.get("default_os")
        options = [
            discord.SelectOption(label=o["label"], value=key, emoji=o.get("emoji"),
                                 description=str(o.get("image") or o.get("template") or o.get("template_uuid") or "")[:80] + ("  •  default" if key == default else ""))
            for key, o in list(cfg.os_choices.items())[:25]
        ]
        select = CallbackSelect(self._selected, placeholder="Choose an operating system…", options=options,
                                disabled=expired)
        cancel = CallbackButton(self._cancel, style=discord.ButtonStyle.secondary, label="Cancel", emoji="✖️",
                                disabled=expired)
        self.add_item(_container(
            "primary",
            _banner(),
            _card("# 🧩 Choose an OS", f"-# Deploying for <@{self.target_id}>"),
            _sep(),
            TextDisplay(spec_block(self.ram_mb, self.cpu, self.disk_mb)),
            _sep(large=True),
            discord.ui.ActionRow(select),
            discord.ui.ActionRow(cancel),
            _expired_footer(expired),
            _footer(),
        ))


# ── Live stats ───────────────────────────────────────────
class StatsView(TimedView):
    def __init__(self, vps: dict[str, Any], stats: dict[str, Any], owner_id: int,
                 refresh: Callable[["StatsView", discord.Interaction], Awaitable[None]], timeout: float = 300.0) -> None:
        super().__init__(owner_id, timeout)
        self.vps, self.stats, self._refresh_cb = vps, stats, refresh
        self.render()

    async def _on_refresh(self, interaction: discord.Interaction) -> None:
        await self._refresh_cb(self, interaction)

    def build(self, expired: bool = False) -> None:
        v, s = self.vps, self.stats
        status = s.get("status", "unknown")
        running = status == "running"
        ram_pct = pct(s.get("ram_used_mb", 0), v["ram_mb"])
        disk_pct = pct(s.get("disk_used_mb", 0), v["disk_mb"])
        cpu_pct = s.get("cpu_pct", 0.0)
        uptime = fmt_duration(s["uptime_s"]) if s.get("uptime_s") else "—"
        body = (
            f"**CPU** ({v['cpu']} vCore{'s' if v['cpu'] != 1 else ''})\n`{bar(cpu_pct, 12)}`\n"
            f"**RAM**  {fmt_mb(s.get('ram_used_mb', 0))} / {fmt_mb(v['ram_mb'])}\n`{bar(ram_pct, 12)}`\n"
            f"**Disk**  {fmt_mb(s.get('disk_used_mb', 0))} / {fmt_mb(v['disk_mb'])}\n`{bar(disk_pct, 12)}`"
        )
        if s.get("limited"):
            body = (f"**CPU** ›  {v['cpu']} vCore{'s' if v['cpu'] != 1 else ''}   **RAM** ›  {fmt_mb(v['ram_mb'])}   "
                    f"**Disk** ›  {fmt_mb(v['disk_mb'])}\n-# Live usage metrics are not available for this backend.")
        info = (
            f"**Status** ›  {STATUS_LABEL.get(status, status)}\n"
            f"**Uptime** ›  `{uptime}`\n"
            f"**IP** ›  `{s.get('ip') or '—'}`\n"
            f"**Processes** ›  `{s.get('processes', 0) if running else '—'}`"
        )
        refresh = CallbackButton(self._on_refresh, style=discord.ButtonStyle.secondary, label="Refresh",
                                 emoji="🔄", disabled=expired)
        self.add_item(_container(
            "primary",
            _card(f"# 📊 Live Stats · VPS #{v['id']}", f"-# `{v['name']}` • sampled {ts()}"),
            _sep(),
            TextDisplay(body),
            _sep(),
            TextDisplay(info),
            _sep(large=True),
            discord.ui.ActionRow(refresh),
            _expired_footer(expired),
            _footer(),
        ))


def stats_view(vps: dict[str, Any], stats: dict[str, Any], owner_id: int,
               refresh: Callable[[StatsView, discord.Interaction], Awaitable[None]]) -> StatsView:
    return StatsView(vps, stats, owner_id, refresh)


# ── Paginated VPS list ───────────────────────────────────
class PaginatedView(TimedView):
    PER_PAGE = 5

    def __init__(self, items: list[dict[str, Any]], *, owner_id: int, title: str,
                 statuses: Optional[dict[str, str]] = None, show_owner: bool = False, page: int = 0,
                 timeout: float = 180.0) -> None:
        super().__init__(owner_id, timeout)
        self.items, self.title, self.statuses, self.show_owner = items, title, statuses or {}, show_owner
        self.page = max(0, min(page, self.pages - 1))
        self.render()

    @property
    def pages(self) -> int:
        return max(1, -(-len(self.items) // self.PER_PAGE))

    async def _go(self, interaction: discord.Interaction, delta: int) -> None:
        self.page = max(0, min(self.page + delta, self.pages - 1))
        self.render()
        await interaction.response.edit_message(view=self)

    async def _prev(self, interaction: discord.Interaction) -> None:
        await self._go(interaction, -1)

    async def _next(self, interaction: discord.Interaction) -> None:
        await self._go(interaction, 1)

    async def _noop(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()

    async def _open(self, interaction: discord.Interaction, values: list[str]) -> None:
        cog = interaction.client.get_cog("VPS")
        await cog.open_panel_ephemeral(interaction, int(values[0]))

    def _status_of(self, vps: dict[str, Any]) -> str:
        if vps["status"] in ("suspended", "creating", "broken"):
            return vps["status"]
        return self.statuses.get(vps["name"], "unknown")

    def build(self, expired: bool = False) -> None:
        start = self.page * self.PER_PAGE
        chunk = self.items[start:start + self.PER_PAGE]
        children: list[Optional[discord.ui.Item]] = [
            _banner(),
            _card(f"# 📦 {self.title}", f"-# {len(self.items)} VPS • page {self.page + 1}/{self.pages}"),
            _sep(),
        ]
        for i, vps in enumerate(chunk):
            label = STATUS_LABEL.get(self._status_of(vps), "⚪ Unknown")
            owner = f" • <@{vps['owner_id']}>" if self.show_owner else ""
            children.append(TextDisplay(
                f"### {label.split(' ')[0]} VPS #{vps['id']} · `{vps['name']}`\n"
                f"{fmt_mb(vps['ram_mb'])} RAM • {vps['cpu']} vCPU • {fmt_mb(vps['disk_mb'])} disk • "
                f"{os_label(vps['os_key'])}{owner}\n-# Created {ts(vps['created_at'])}"
            ))
            if i < len(chunk) - 1:
                children.append(_sep())
        children.append(_sep(large=True))

        if chunk:
            select = CallbackSelect(
                self._open, placeholder="Open a control panel…", disabled=expired,
                options=[
                    discord.SelectOption(
                        label=f"VPS #{v['id']} · {v['name']}"[:100], value=str(v["id"]),
                        description=f"{fmt_mb(v['ram_mb'])} • {v['cpu']} vCPU • {fmt_mb(v['disk_mb'])}"[:100],
                        emoji="🖥️",
                    ) for v in chunk
                ],
            )
            children.append(discord.ui.ActionRow(select))
        B = discord.ButtonStyle
        children.append(discord.ui.ActionRow(
            CallbackButton(self._prev, style=B.secondary, emoji="◀️", disabled=expired or self.page == 0),
            CallbackButton(self._noop, style=B.secondary, label=f"Page {self.page + 1}/{self.pages}", disabled=True),
            CallbackButton(self._next, style=B.secondary, emoji="▶️", disabled=expired or self.page >= self.pages - 1),
        ))
        children += [_expired_footer(expired), _footer()]
        self.add_item(_container("primary", *children))


def paginated_view(items: list[dict[str, Any]], page: int = 0, *, owner_id: int, title: str = "Your VPS",
                   statuses: Optional[dict[str, str]] = None, show_owner: bool = False) -> PaginatedView:
    return PaginatedView(items, owner_id=owner_id, title=title, statuses=statuses, show_owner=show_owner, page=page)


# ── Help ─────────────────────────────────────────────────
def _help_pages() -> dict[str, tuple[str, str, str]]:
    p = cfg.prefix
    return {
        "general": ("🏠", "General", (
            f"`{p}help` — this menu\n"
            f"`{p}ping` — bot latency\n"
            f"`{p}mylist` / `{p}list` — your VPS (paginated)\n"
            f"`{p}manage <id>` — open a VPS control panel\n\n"
            "Every command also exists as a **slash command**."
        )),
        "vps": ("🖥️", "Control panel", (
            "🟢 **Start** · 🔴 **Stop** · 🔄 **Restart** — power control\n"
            "🔑 **Generate SSH** — private tmate SSH + web session (only you see it)\n"
            "📊 **Live Stats** — CPU, RAM, disk, uptime and IP\n"
            "🔁 **Reinstall** — wipe and rebuild (asks for confirmation)\n"
            "🔐 **Reset Password** — new root password (only you see it)\n"
            "🗑️ **Delete** — permanently remove the VPS (asks for confirmation)"
        )),
        "admin": ("🛡️", "Administration", (
            f"`{p}create <ram> <cpu> <disk> @user` — deploy a VPS (`{p}create 4 2 20 @user`)\n"
            f"`{p}delete <id>` · `{p}suspend <id>` · `{p}unsuspend <id>`\n"
            f"`{p}resize <id> <ram> <cpu> <disk>` — change resources\n"
            f"`{p}transfer <id> @user` — change owner\n"
            f"`{p}allvps` — every VPS on the node\n"
            f"`{p}node` — host statistics · `{p}health` — backend connection check\n"
            f"`{p}setlimit @user <max_vps>` — per-user VPS quota"
        )),
    }


class HelpView(TimedView):
    def __init__(self, category: str = "general", owner_id: Optional[int] = None, timeout: float = 180.0) -> None:
        super().__init__(owner_id, timeout)
        self.category = category if category in _help_pages() else "general"
        self.render()

    async def _switch(self, interaction: discord.Interaction, values: list[str]) -> None:
        self.category = values[0]
        self.render()
        await interaction.response.edit_message(view=self)

    def build(self, expired: bool = False) -> None:
        pages = _help_pages()
        icon, title, body = pages[self.category]
        select = CallbackSelect(
            self._switch, placeholder="Browse a category…", disabled=expired,
            options=[
                discord.SelectOption(label=t, value=key, emoji=i, default=(key == self.category))
                for key, (i, t, _) in pages.items()
            ],
        )
        self.add_item(_container(
            "primary",
            _banner(),
            _card(f"# {icon} {title}", f"-# {cfg.brand} help center"),
            _sep(),
            TextDisplay(body),
            _sep(large=True),
            discord.ui.ActionRow(select),
            _expired_footer(expired),
            _footer(),
        ))


def help_view(category: str = "general", owner_id: Optional[int] = None) -> HelpView:
    return HelpView(category, owner_id)


# ─────────────────────────────────────────────────────────
# Node status board
# ─────────────────────────────────────────────────────────
def node_status_view(host: Optional[dict[str, Any]], counts: dict[str, int], running: int,
                     alloc: dict[str, int]) -> discord.ui.LayoutView:
    if host is None:  # e.g. Convoy: host metrics live in the provider panel
        return _layout(_container(
            "primary",
            _banner(),
            _card("# 📡 Node Status", f"-# {BACKEND.label} • updated {ts()}"),
            _sep(),
            TextDisplay(
                "### 🖥️ Virtual servers\n"
                f"**Total** ›  `{counts.get('total', 0)}`   **Running** ›  `{running}`   "
                f"**Suspended** ›  `{counts.get('suspended', 0)}`"
            ),
            TextDisplay(f"### 📦 Allocated by this bot\nRAM `{fmt_mb(alloc['ram_mb'])}` • CPU `{alloc['cpu']}` vCores • "
                        f"Disk `{fmt_mb(alloc['disk_mb'])}`\n-# Host metrics are managed by your provider panel."),
            _sep(),
            _footer(),
        ))
    ram_pct = pct(host["ram_used_mb"], host["ram_total_mb"])
    disk_pct = pct(host["disk_used_mb"], host["disk_total_mb"])
    l1, l5, l15 = host["load"]
    lim = cfg.limits
    ram_cap = max(0.0, host["ram_total_mb"] - lim["reserve_ram_mb"]) * lim["overcommit_ram"]
    cpu_cap = host["cores"] * lim["overcommit_cpu"]
    disk_cap = max(0.0, host["disk_total_mb"] - lim["reserve_disk_mb"]) * lim["overcommit_disk"]
    container = _container(
        "primary",
        _banner(),
        _card("# 📡 Node Status", f"-# Online • updated {ts()}"),
        _sep(),
        TextDisplay(f"### 🧠 Memory\n`{bar(ram_pct, 14)}`\n{fmt_mb(host['ram_used_mb'])} / {fmt_mb(host['ram_total_mb'])}"),
        TextDisplay(f"### ⚙️ CPU · {host['cores']} cores\n`{bar(host['cpu_pct'], 14)}`\nLoad {l1:.2f} · {l5:.2f} · {l15:.2f}"),
        TextDisplay(f"### 💾 Storage\n`{bar(disk_pct, 14)}`\n{fmt_mb(host['disk_used_mb'])} / {fmt_mb(host['disk_total_mb'])}"),
        _sep(large=True),
        TextDisplay(
            "### 🖥️ Virtual servers\n"
            f"**Total** ›  `{counts.get('total', 0)}`   **Running** ›  `{running}`   "
            f"**Suspended** ›  `{counts.get('suspended', 0)}`"
        ),
        TextDisplay(
            "### 📦 Allocation\n"
            f"RAM  `{fmt_mb(alloc['ram_mb'])}` / `{fmt_mb(ram_cap)}`\n"
            f"CPU  `{alloc['cpu']}` / `{cpu_cap:.0f}` vCores\n"
            f"Disk `{fmt_mb(alloc['disk_mb'])}` / `{fmt_mb(disk_cap)}`"
        ),
        TextDisplay(f"-# Host uptime {fmt_duration(host['uptime_s'])}"),
        _sep(),
        _footer(),
    )
    return _layout(container)


# ─────────────────────────────────────────────────────────
# Sensitive (ephemeral) views
# ─────────────────────────────────────────────────────────
def ssh_view(vps: dict[str, Any], ssh: str, web: str, direct: bool = False) -> discord.ui.LayoutView:
    children: list[Optional[discord.ui.Item]] = [
        _card(f"# 🔑 SSH · VPS #{vps['id']}", "-# Private to you • do not share this session"),
        _sep(),
        TextDisplay(f"**SSH command**\n```\n{ssh}\n```"),
    ]
    if web.startswith("http"):
        children.append(discord.ui.Section(
            TextDisplay(f"**{'Control panel' if direct else 'Web terminal'}**\n`{web}`"),
            accessory=discord.ui.Button(style=discord.ButtonStyle.link, label="Open", url=web),
        ))
    children += [
        TextDisplay("-# Log in as root with the password from your DM (use Reset Password if you lost it)." if direct else
                    "-# Anyone with this string can access your VPS. Generating a new session closes the old one."),
        _sep(),
        _footer(),
    ]
    return _layout(_container("secondary", *children))


def password_view(vps: dict[str, Any], password: str, title: str = "New root password") -> discord.ui.LayoutView:
    return _layout(_container(
        "success",
        TextDisplay(f"## 🔐 {title} · VPS #{vps['id']}"),
        _sep(),
        TextDisplay(f"**User** ›  `root`\n**Password**\n```\n{password}\n```"),
        TextDisplay("-# Shown only once and never stored. Keep it safe."),
        _sep(),
        _footer(),
    ))


def vps_created_view(vps: dict[str, Any], *, owner_id: int, admin_id: int, dm_ok: bool = True,
                     warning: Optional[str] = None) -> discord.ui.LayoutView:
    """Public success message after deployment (never contains the password)."""
    if dm_ok:
        note = ("📬 Credentials and the control panel were sent to the owner's **DMs**.\n"
                f"-# Use `{cfg.prefix}manage {vps['id']}` to open the panel again.")
    else:
        note = ("⚠️ I could not DM the owner (DMs closed). The VPS is running, but the password was **not** delivered.\n"
                f"-# Open `{cfg.prefix}manage {vps['id']}` and press **Reset Password** to generate a fresh one.")
    if warning:
        note += f"\n-# ⚠️ {warning}"
    return _layout(_container(
        "success" if dm_ok else "warning",
        _banner(),
        _card(f"# ✅ VPS #{vps['id']} is live", f"-# Deployed for <@{owner_id}> by <@{admin_id}> • {ts()}"),
        _sep(),
        TextDisplay(spec_block(vps["ram_mb"], vps["cpu"], vps["disk_mb"], vps["os_key"])),
        TextDisplay(note),
        _sep(),
        _footer(),
    ))


# ══════════════════════════════════════════════════════════════════════
# COG: VPS
# ══════════════════════════════════════════════════════════════════════


SSH_COOLDOWN = 30.0  # seconds, per user per VPS


class VPS(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._alloc_lock = asyncio.Lock()
        self._ssh_cd: dict[tuple[int, int], float] = {}

    @property
    def db(self):
        return self.bot.db

    async def cog_load(self) -> None:
        stale = await self.db.fail_stale()
        if stale:
            log.warning("Marked %d interrupted deployment(s) as broken", stale)

    # ─────────────────────────────────────────────────────
    # helpers
    # ─────────────────────────────────────────────────────
    @asynccontextmanager
    async def _busy(self, vps_id: int):
        lock = self._locks[vps_id]
        if lock.locked():
            raise UserError("Another operation is already running on this VPS. Try again in a moment.", "VPS is busy")
        async with lock:
            yield

    async def get_accessible(self, user: discord.abc.User, vps_id: int) -> dict[str, Any]:
        vps = await self.db.get_vps(vps_id)
        if vps is None:
            raise UserError(f"There is no VPS with ID `{vps_id}`.", "VPS not found")
        if user.id != vps["owner_id"] and not is_admin_user(user):
            raise UserError("You don't have access to that VPS.", "Access denied")
        return vps

    async def build_panel(self, vps: dict[str, Any]) -> discord.ui.LayoutView:
        status: Optional[str] = vps["status"] if vps["status"] in ("suspended", "creating", "broken") else None
        ip = None
        if status is None:
            try:
                status, ip = await BACKEND.status(vps)
            except (LXCError, UserError):
                status = "unknown"
        return vps_panel_view(vps, status=status, ip=ip)

    async def _statuses(self, items: list[dict[str, Any]]) -> dict[str, str]:
        try:
            return await BACKEND.statuses(items)
        except (LXCError, UserError):
            return {}

    async def _safe_edit(self, msg: discord.Message, view: discord.ui.LayoutView,
                         interaction: Optional[discord.Interaction] = None) -> None:
        try:
            await msg.edit(view=view)
        except discord.HTTPException:
            if interaction is not None:
                try:
                    await interaction.edit_original_response(view=view)
                except discord.HTTPException:
                    log.warning("Could not edit progress message")

    async def _refresh_panel(self, message: Optional[discord.Message], vps_id: int) -> None:
        """Refresh a public panel's live status. Panels that carry credentials (DM) are left untouched."""
        if message is None or message.flags.ephemeral:
            return
        panel = await self.db.get_panel(message.id)
        if panel and panel["secret"]:
            return
        vps = await self.db.get_vps(vps_id)
        if vps is None:
            return
        try:
            await message.edit(view=await self.build_panel(vps))
        except discord.HTTPException:
            pass

    async def _purge(self, vps_id: int) -> None:
        """Delete the DB row and turn every tracked panel message into a 'deleted' notice."""
        panels = await self.db.panels_for(vps_id)
        await self.db.delete_vps(vps_id)
        self._locks.pop(vps_id, None)
        for p in panels:
            try:
                channel = self.bot.get_partial_messageable(p["channel_id"])
                await channel.get_partial_message(p["message_id"]).edit(view=vps_deleted_view(vps_id))
            except discord.HTTPException:
                pass

    async def _reply_error(self, interaction: discord.Interaction, title: str, message: str) -> None:
        view = error_view(title, message)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(view=view, ephemeral=True)
            else:
                await interaction.response.send_message(view=view, ephemeral=True)
        except discord.HTTPException:
            log.warning("Could not deliver error view")

    async def _guarded(self, interaction: discord.Interaction, coro) -> None:
        try:
            await coro
        except UserError as exc:
            await self._reply_error(interaction, exc.title, exc.message)
        except LXCError as exc:
            await self._reply_error(interaction, "Node error", exc.message)
        except Exception:  # noqa: BLE001
            log.exception("Unhandled error in interaction")
            await self._reply_error(interaction, "Something went wrong", "An unexpected error occurred. The incident was logged.")

    async def collect_stats(self, vps: dict[str, Any]) -> dict[str, Any]:
        return await BACKEND.stats(vps)

    # ─────────────────────────────────────────────────────
    # .create
    # ─────────────────────────────────────────────────────
    @commands.hybrid_command(name="create", description="Deploy a new VPS for a user (admin only)")
    @app_commands.describe(
        ram="RAM in GB (examples: 4, 4gb, 512mb)",
        cpu="Number of CPU cores",
        disk="Disk in GB (examples: 20, 20gb)",
        user="The user who will own the VPS",
    )
    @is_admin()
    async def create(self, ctx: commands.Context, ram: str, cpu: int, disk: str, user: discord.User) -> None:
        await ctx.defer()
        ram_mb, disk_mb = parse_size_mb(ram), parse_size_mb(disk)
        if user.bot:
            raise UserError("Bots cannot own a VPS.", "Invalid user")
        service.validate_specs(ram_mb, cpu, disk_mb)
        await service.check_user_quota(self.db, user.id)
        await service.check_capacity(self.db, ram_mb, cpu, disk_mb)

        async def on_select(interaction: discord.Interaction, os_key: str) -> None:
            await self._guarded(interaction, self._deploy(interaction, ctx.author, user, ram_mb, cpu, disk_mb, os_key))

        view = OSSelectView(ctx.author.id, user.id, ram_mb, cpu, disk_mb, on_select)
        view.message = await ctx.send(view=view)

    async def _deploy(self, interaction: discord.Interaction, admin: discord.abc.User, target: discord.User,
                      ram_mb: int, cpu: int, disk_mb: int, os_key: str) -> None:
        os_info = cfg.os_choices.get(os_key)
        if os_info is None:
            raise UserError("That operating system is not available.", "Unknown OS")
        msg = interaction.message

        # Reserve the resources atomically so two simultaneous deployments can't over-allocate the node.
        async with self._alloc_lock:
            await service.check_user_quota(self.db, target.id)
            await service.check_capacity(self.db, ram_mb, cpu, disk_mb)
            vps = await self.db.add_vps(
                owner_id=target.id, ram_mb=ram_mb, cpu=cpu, disk_mb=disk_mb, os_key=os_key,
                image=str(os_info.get("image") or os_info.get("template") or os_info.get("template_uuid") or ""), created_by=admin.id, name_prefix=cfg.lxc["name_prefix"],
            )

        state = {"step": 0}

        def progress_view(step: int, error: Optional[str] = None) -> discord.ui.LayoutView:
            return deploy_progress_view(step, ram_mb=ram_mb, cpu=cpu, disk_mb=disk_mb, os_key=os_key,
                                           owner_id=target.id, error=error)

        async def progress(step: int) -> None:
            state["step"] = step
            await self._safe_edit(msg, progress_view(step), interaction)

        await interaction.response.edit_message(view=progress_view(0))
        try:
            async with self._busy(vps["id"]):
                password, ip, warning = await service.provision(vps, progress)
        except Exception as exc:  # noqa: BLE001 - provision() already rolled the container back
            await self.db.delete_vps(vps["id"])
            if isinstance(exc, (UserError, LXCError)):
                reason = exc.message
            else:
                log.exception("Deployment of VPS %s failed", vps["id"])
                reason = "Unexpected error, the incident was logged."
            await self._safe_edit(msg, progress_view(state["step"], error=reason), interaction)
            await self.bot.log_event("VPS deployment failed", [
                ("Admin", f"<@{admin.id}>"), ("Target", f"<@{target.id}>"), ("Reason", reason)], "error")
            return

        await self.db.update_vps(vps["id"], status="active")
        vps = await self.db.get_vps(vps["id"])

        dm_ok = True
        try:
            dm = await target.send(view=vps_panel_view(vps, status="running", ip=ip, password=password))
            await self.db.set_panel(dm.id, dm.channel.id, vps["id"], secret=True)
        except discord.HTTPException:
            dm_ok = False
        del password  # never keep it around, never log it

        await self._safe_edit(
            msg, vps_created_view(vps, owner_id=target.id, admin_id=admin.id, dm_ok=dm_ok, warning=warning),
            interaction,
        )
        await self.bot.log_event("VPS created", [
            ("VPS", f"#{vps['id']} (`{vps['name']}`)"), ("Owner", f"<@{target.id}>"), ("By", f"<@{admin.id}>"),
            ("Specs", f"{ram_mb} MB / {cpu} vCPU / {disk_mb} MB / {os_info['label']}"),
            ("DM delivered", "yes" if dm_ok else "no")], "success")

    # ─────────────────────────────────────────────────────
    # .mylist / .manage
    # ─────────────────────────────────────────────────────
    @commands.hybrid_command(name="mylist", aliases=["list"], description="Show your VPS")
    async def mylist(self, ctx: commands.Context) -> None:
        await ctx.defer()
        items = await self.db.list_by_owner(ctx.author.id)
        if not items:
            await ctx.send(view=info_view("No VPS yet", "You don't own any VPS. Contact a staff member to get one."))
            return
        view = paginated_view(items, owner_id=ctx.author.id, title="Your VPS", statuses=await self._statuses(items))
        view.message = await ctx.send(view=view)

    @commands.hybrid_command(name="manage", description="Open the control panel of a VPS")
    @app_commands.describe(vps_id="The VPS ID (see /mylist)")
    async def manage(self, ctx: commands.Context, vps_id: int) -> None:
        await ctx.defer()
        vps = await self.get_accessible(ctx.author, vps_id)
        msg = await ctx.send(view=await self.build_panel(vps))
        await self.db.set_panel(msg.id, msg.channel.id, vps["id"])

    async def open_panel_ephemeral(self, interaction: discord.Interaction, vps_id: int) -> None:
        async def run() -> None:
            vps = await self.get_accessible(interaction.user, vps_id)
            await interaction.response.defer(ephemeral=True, thinking=True)
            await interaction.followup.send(view=await self.build_panel(vps), ephemeral=True)

        await self._guarded(interaction, run())

    # ─────────────────────────────────────────────────────
    # Panel buttons (persistent)
    # ─────────────────────────────────────────────────────
    async def handle_panel_action(self, interaction: discord.Interaction, action: str, vps_id: Optional[int]) -> None:
        async def run() -> None:
            vid = vps_id
            if vid is None and interaction.message is not None:
                panel = await self.db.get_panel(interaction.message.id)
                vid = panel["vps_id"] if panel else None
            if vid is None:
                raise UserError(f"This panel is no longer linked to a VPS. Run `{cfg.prefix}manage <id>` for a fresh one.",
                                "Panel expired")
            vps = await self.get_accessible(interaction.user, vid)  # permission check on EVERY press
            if vps["status"] == "creating":
                raise UserError("This VPS is still being deployed.", "Please wait")
            if vps["status"] == "broken" and action not in ("reinstall", "delete"):
                raise UserError("This VPS failed to deploy. Use **Reinstall** to rebuild it or **Delete** to remove it.",
                                "Needs reinstall")
            handler = getattr(self, f"_act_{action}", None)
            if handler is None:
                raise UserError("Unknown action.")
            await handler(interaction, vps)

        await self._guarded(interaction, run())

    # ── power ────────────────────────────────────────────
    async def _power(self, interaction: discord.Interaction, vps: dict[str, Any], action: str, done: str) -> None:
        if vps["status"] == "suspended" and action != "stop":
            raise UserError("This VPS is suspended. An administrator must unsuspend it first.", "Suspended")
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self._busy(vps["id"]):
            await service.power(vps, action)
        await interaction.followup.send(
            view=success_view(done, f"VPS #{vps['id']} (`{vps['name']}`) is now processing your request."), ephemeral=True)
        await self._refresh_panel(interaction.message, vps["id"])

    async def _act_start(self, interaction: discord.Interaction, vps: dict[str, Any]) -> None:
        await self._power(interaction, vps, "start", "VPS started")

    async def _act_stop(self, interaction: discord.Interaction, vps: dict[str, Any]) -> None:
        await self._power(interaction, vps, "stop", "VPS stopped")

    async def _act_restart(self, interaction: discord.Interaction, vps: dict[str, Any]) -> None:
        await self._power(interaction, vps, "restart", "VPS restarted")

    # ── SSH (tmate) ──────────────────────────────────────
    async def _act_ssh(self, interaction: discord.Interaction, vps: dict[str, Any]) -> None:
        if vps["status"] == "suspended":
            raise UserError("This VPS is suspended.", "Suspended")
        key = (interaction.user.id, vps["id"])
        wait = SSH_COOLDOWN - (time.monotonic() - self._ssh_cd.get(key, -1e9))
        if wait > 0:
            raise UserError(f"Please wait **{wait:.0f}s** before generating another SSH session.", "Cooldown")
        self._ssh_cd[key] = time.monotonic()
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            async with self._busy(vps["id"]):
                state, _ip = await BACKEND.status(vps)
                if state != "running":
                    raise UserError("The VPS must be running. Press **Start** first.", "VPS is offline")
                ssh, web = await BACKEND.ssh_session(vps)
        except Exception:
            self._ssh_cd.pop(key, None)
            raise
        # Sent only to the person who pressed the button, as an ephemeral message.
        await interaction.followup.send(view=ssh_view(vps, ssh, web, direct=BACKEND.kind == "convoy"), ephemeral=True)

    # ── stats ────────────────────────────────────────────
    async def _act_stats(self, interaction: discord.Interaction, vps: dict[str, Any]) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        stats = await self.collect_stats(vps)
        view = stats_view(vps, stats, interaction.user.id, self._refresh_stats)
        await respond(interaction, view, ephemeral=True)

    async def _refresh_stats(self, view: StatsView, interaction: discord.Interaction) -> None:
        async def run() -> None:
            await interaction.response.defer()
            vps = await self.db.get_vps(view.vps["id"])
            if vps is None:
                raise UserError("This VPS no longer exists.", "VPS not found")
            view.vps = vps
            view.stats = await self.collect_stats(vps)
            view.render()
            await interaction.edit_original_response(view=view)

        await self._guarded(interaction, run())

    # ── reset password ───────────────────────────────────
    async def _act_reset(self, interaction: discord.Interaction, vps: dict[str, Any]) -> None:
        if vps["status"] == "suspended":
            raise UserError("This VPS is suspended.", "Suspended")
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self._busy(vps["id"]):
            password = await service.reset_password(vps)
        await interaction.followup.send(view=password_view(vps, password), ephemeral=True)
        del password

    # ── reinstall (confirm) ──────────────────────────────
    async def _act_reinstall(self, interaction: discord.Interaction, vps: dict[str, Any]) -> None:
        if vps["status"] == "suspended":
            raise UserError("This VPS is suspended.", "Suspended")
        panel_msg = interaction.message

        async def confirmed(i: discord.Interaction) -> None:
            await self._guarded(i, self._do_reinstall(i, vps["id"], panel_msg))

        view = ConfirmView(
            interaction.user.id, f"Reinstall VPS #{vps['id']}?",
            "This **permanently erases everything** on the VPS and rebuilds it from a clean "
            f"**{os_label(vps['os_key'])}** image with the same specs and a new root password.",
            confirmed, confirm_label="Reinstall",
        )
        await respond(interaction, view, ephemeral=True)

    async def _do_reinstall(self, i: discord.Interaction, vps_id: int, panel_msg: Optional[discord.Message]) -> None:
        vps = await self.db.get_vps(vps_id)
        if vps is None:
            raise UserError("This VPS no longer exists.", "VPS not found")
        state = {"step": 0}

        def view_for(step: int, error: Optional[str] = None) -> discord.ui.LayoutView:
            return deploy_progress_view(step, ram_mb=vps["ram_mb"], cpu=vps["cpu"], disk_mb=vps["disk_mb"],
                                           os_key=vps["os_key"], owner_id=vps["owner_id"], error=error)

        async def progress(step: int) -> None:
            state["step"] = step
            try:
                await i.edit_original_response(view=view_for(step))
            except discord.HTTPException:
                pass

        async with self._busy(vps_id):
            await i.response.edit_message(view=view_for(0))
            await self.db.update_vps(vps_id, status="creating")
            try:
                await service.destroy(vps)
                password, _ip, warning = await service.provision(vps, progress)
            except Exception as exc:  # noqa: BLE001
                await self.db.update_vps(vps_id, status="broken")
                reason = exc.message if isinstance(exc, (UserError, LXCError)) else "Unexpected error, see the logs."
                if not isinstance(exc, (UserError, LXCError)):
                    log.exception("Reinstall of VPS %s failed", vps_id)
                await i.edit_original_response(view=view_for(state["step"], error=reason))
                await self.bot.log_event("VPS reinstall failed", [("VPS", f"#{vps_id}"), ("By", f"<@{i.user.id}>"),
                                                                  ("Reason", reason)], "error")
                return
            await self.db.update_vps(vps_id, status="active")

        await i.edit_original_response(view=password_view(vps, password, "Reinstall complete"))
        del password
        await self._refresh_panel(panel_msg, vps_id)
        await self.bot.log_event("VPS reinstalled", [("VPS", f"#{vps_id}"), ("By", f"<@{i.user.id}>")], "warning")

    # ── delete (confirm) ─────────────────────────────────
    async def _act_delete(self, interaction: discord.Interaction, vps: dict[str, Any]) -> None:
        async def confirmed(i: discord.Interaction) -> None:
            await self._guarded(i, self._do_delete(i, vps["id"], i.user))

        view = ConfirmView(
            interaction.user.id, f"Delete VPS #{vps['id']}?",
            f"This **permanently destroys** `{vps['name']}` and all of its data. This cannot be undone.",
            confirmed, confirm_label="Delete forever",
        )
        await respond(interaction, view, ephemeral=True)

    async def _do_delete(self, i: discord.Interaction, vps_id: int, actor: discord.abc.User) -> None:
        vps = await self.db.get_vps(vps_id)
        if vps is None:
            raise UserError("This VPS no longer exists.", "VPS not found")
        async with self._busy(vps_id):
            await i.response.edit_message(view=warning_view("Deleting…", "Removing the container from the node."))
            await service.destroy(vps)
            await self._purge(vps_id)
        await i.edit_original_response(view=success_view("VPS deleted", f"VPS #{vps_id} was permanently removed."))
        await self.bot.log_event("VPS deleted", [("VPS", f"#{vps_id} (`{vps['name']}`)"), ("Owner", f"<@{vps['owner_id']}>"),
                                                 ("By", f"<@{actor.id}>")], "error")


# ══════════════════════════════════════════════════════════════════════
# COG: ADMIN
# ══════════════════════════════════════════════════════════════════════


class Admin(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.status_board.change_interval(seconds=cfg.status_interval)

    @property
    def db(self):
        return self.bot.db

    @property
    def vps_cog(self):
        cog = self.bot.get_cog("VPS")
        if cog is None:
            raise UserError("The VPS module is not loaded.", "Module missing")
        return cog

    async def cog_load(self) -> None:
        if cfg.status_channel_id:
            self.status_board.start()

    async def cog_unload(self) -> None:
        self.status_board.cancel()

    # ─────────────────────────────────────────────────────
    # general
    # ─────────────────────────────────────────────────────
    @commands.hybrid_command(name="ping", description="Check the bot's latency")
    async def ping(self, ctx: commands.Context) -> None:
        ms = round(self.bot.latency * 1000)
        await ctx.send(view=info_view("Pong!", fields=[("Gateway latency", f"`{ms} ms`")], banner=True))

    @commands.hybrid_command(name="help", description="Show the help menu")
    async def help(self, ctx: commands.Context) -> None:
        view = help_view("general", ctx.author.id)
        view.message = await ctx.send(view=view)

    # ─────────────────────────────────────────────────────
    # node
    # ─────────────────────────────────────────────────────
    async def _node_view(self) -> discord.ui.LayoutView:
        host = await BACKEND.host_stats()
        counts = await self.db.counts()
        alloc = await self.db.allocated()
        try:
            running = sum(1 for s in (await BACKEND.statuses(await self.db.list_all())).values() if s == "running")
        except (LXCError, UserError):
            running = 0
        return node_status_view(host, counts, running, alloc)

    @commands.hybrid_command(name="node", description="Show host statistics (admin only)")
    @is_admin()
    async def node(self, ctx: commands.Context) -> None:
        await ctx.defer()
        await ctx.send(view=await self._node_view())

    @commands.hybrid_command(name="health", description="Check the hosting backend connection (admin only)")
    @is_admin()
    async def health(self, ctx: commands.Context) -> None:
        await ctx.defer()
        try:
            rows = await BACKEND.healthcheck()
        except (LXCError, UserError) as exc:
            rows = [("Backend", f"✖ {exc.message}")]
        await ctx.send(view=info_view(f"Backend health · {BACKEND.label}", fields=rows or [("Backend", "no checks available")]))

    @tasks.loop(seconds=60)
    async def status_board(self) -> None:
        try:
            channel = self.bot.get_channel(cfg.status_channel_id) or await self.bot.fetch_channel(cfg.status_channel_id)
            view = await self._node_view()
            message_id = await self.db.get_setting("status_message_id")
            if message_id:
                try:
                    message = await channel.fetch_message(int(message_id))
                    await message.edit(view=view)
                    return
                except discord.NotFound:
                    pass
            message = await channel.send(view=view)
            await self.db.set_setting("status_message_id", str(message.id))
        except Exception:  # noqa: BLE001 - the board must never kill its own loop
            log.exception("Status board update failed")

    @status_board.before_loop
    async def _before_board(self) -> None:
        await self.bot.wait_until_ready()

    # ─────────────────────────────────────────────────────
    # VPS administration
    # ─────────────────────────────────────────────────────
    @commands.hybrid_command(name="allvps", description="List every VPS on the node (admin only)")
    @is_admin()
    async def allvps(self, ctx: commands.Context) -> None:
        await ctx.defer()
        items = await self.db.list_all()
        if not items:
            await ctx.send(view=info_view("No VPS", "Nothing has been deployed yet."))
            return
        view = paginated_view(items, owner_id=ctx.author.id, title="All VPS",
                                 statuses=await self.vps_cog._statuses(items), show_owner=True)
        view.message = await ctx.send(view=view)

    @commands.hybrid_command(name="delete", description="Delete a VPS (admin only)")
    @app_commands.describe(vps_id="The VPS ID")
    @is_admin()
    async def delete(self, ctx: commands.Context, vps_id: int) -> None:
        vps = await self.db.get_vps(vps_id)
        if vps is None:
            raise UserError(f"There is no VPS with ID `{vps_id}`.", "VPS not found")

        async def confirmed(i: discord.Interaction) -> None:
            cog = self.vps_cog
            await cog._guarded(i, cog._do_delete(i, vps_id, i.user))

        view = ConfirmView(
            ctx.author.id, f"Delete VPS #{vps_id}?",
            f"`{vps['name']}` owned by <@{vps['owner_id']}> will be **permanently destroyed**.",
            confirmed, confirm_label="Delete forever",
        )
        view.message = await ctx.send(view=view)

    @commands.hybrid_command(name="suspend", description="Suspend a VPS and stop its container (admin only)")
    @app_commands.describe(vps_id="The VPS ID")
    @is_admin()
    async def suspend(self, ctx: commands.Context, vps_id: int) -> None:
        await ctx.defer()
        vps = await self.db.get_vps(vps_id)
        if vps is None:
            raise UserError(f"There is no VPS with ID `{vps_id}`.", "VPS not found")
        if vps["status"] != "active":
            raise UserError(f"VPS #{vps_id} is **{vps['status']}** and cannot be suspended.", "Invalid state")
        async with self.vps_cog._busy(vps_id):
            state, _ip = await BACKEND.status(vps)
            if state == "running":
                await BACKEND.power(vps, "stop")
            await self.db.update_vps(vps_id, status="suspended")
        await ctx.send(view=warning_view("VPS suspended", f"VPS #{vps_id} (<@{vps['owner_id']}>) was stopped and locked."))
        await self.bot.log_event("VPS suspended", [("VPS", f"#{vps_id}"), ("Owner", f"<@{vps['owner_id']}>"),
                                                   ("By", f"<@{ctx.author.id}>")], "warning")

    @commands.hybrid_command(name="unsuspend", description="Unsuspend a VPS and start it again (admin only)")
    @app_commands.describe(vps_id="The VPS ID")
    @is_admin()
    async def unsuspend(self, ctx: commands.Context, vps_id: int) -> None:
        await ctx.defer()
        vps = await self.db.get_vps(vps_id)
        if vps is None:
            raise UserError(f"There is no VPS with ID `{vps_id}`.", "VPS not found")
        if vps["status"] != "suspended":
            raise UserError(f"VPS #{vps_id} is not suspended.", "Invalid state")
        async with self.vps_cog._busy(vps_id):
            await self.db.update_vps(vps_id, status="active")
            state, _ip = await BACKEND.status(vps)
            if state == "stopped":
                await BACKEND.power(vps, "start")
        await ctx.send(view=success_view("VPS unsuspended", f"VPS #{vps_id} is active again."))
        await self.bot.log_event("VPS unsuspended", [("VPS", f"#{vps_id}"), ("Owner", f"<@{vps['owner_id']}>"),
                                                     ("By", f"<@{ctx.author.id}>")], "success")

    @commands.hybrid_command(name="resize", description="Change a VPS's resources (admin only)")
    @app_commands.describe(vps_id="The VPS ID", ram="New RAM (4, 4gb, 512mb)", cpu="New CPU cores", disk="New disk (20, 20gb)")
    @is_admin()
    async def resize(self, ctx: commands.Context, vps_id: int, ram: str, cpu: int, disk: str) -> None:
        await ctx.defer()
        vps = await self.db.get_vps(vps_id)
        if vps is None:
            raise UserError(f"There is no VPS with ID `{vps_id}`.", "VPS not found")
        if vps["status"] in ("creating", "broken"):
            raise UserError(f"VPS #{vps_id} is **{vps['status']}** and cannot be resized.", "Invalid state")
        ram_mb, disk_mb = parse_size_mb(ram), parse_size_mb(disk)
        service.validate_specs(ram_mb, cpu, disk_mb)
        await service.check_capacity(self.db, ram_mb, cpu, disk_mb, exclude_id=vps_id)
        async with self.vps_cog._busy(vps_id):
            warning = await service.apply_resize(vps, ram_mb, cpu, disk_mb)
            await self.db.update_vps(vps_id, ram_mb=ram_mb, cpu=cpu, disk_mb=disk_mb)
        vps = await self.db.get_vps(vps_id)
        desc = spec_block(ram_mb, cpu, disk_mb, vps["os_key"])
        if warning:
            desc += f"\n-# ⚠️ {warning}"
        await ctx.send(view=success_view(f"VPS #{vps_id} resized", desc))
        await self.bot.log_event("VPS resized", [("VPS", f"#{vps_id}"), ("New specs", f"{ram_mb} MB / {cpu} vCPU / {disk_mb} MB"),
                                                 ("By", f"<@{ctx.author.id}>")], "primary")

    @commands.hybrid_command(name="transfer", description="Transfer a VPS to another user (admin only)")
    @app_commands.describe(vps_id="The VPS ID", user="The new owner")
    @is_admin()
    async def transfer(self, ctx: commands.Context, vps_id: int, user: discord.User) -> None:
        await ctx.defer()
        vps = await self.db.get_vps(vps_id)
        if vps is None:
            raise UserError(f"There is no VPS with ID `{vps_id}`.", "VPS not found")
        if user.bot:
            raise UserError("Bots cannot own a VPS.", "Invalid user")
        if user.id == vps["owner_id"]:
            raise UserError("That user already owns this VPS.", "Nothing to do")
        await service.check_user_quota(self.db, user.id)
        await self.db.update_vps(vps_id, owner_id=user.id)
        await ctx.send(view=success_view("VPS transferred", f"VPS #{vps_id} now belongs to <@{user.id}>.\n"
                                            f"-# Previously <@{vps['owner_id']}>. Open `{cfg.prefix}manage {vps_id}` for a fresh panel."))
        await self.bot.log_event("VPS transferred", [("VPS", f"#{vps_id}"), ("From", f"<@{vps['owner_id']}>"),
                                                     ("To", f"<@{user.id}>"), ("By", f"<@{ctx.author.id}>")], "primary")

    @commands.hybrid_command(name="setlimit", description="Set the maximum number of VPS a user may own (admin only)")
    @app_commands.describe(user="The user", max_vps="Maximum VPS count (0-100)")
    @is_admin()
    async def setlimit(self, ctx: commands.Context, user: discord.User, max_vps: int) -> None:
        if not 0 <= max_vps <= 100:
            raise UserError("The limit must be between **0** and **100**.", "Invalid limit")
        await self.db.set_limit(user.id, max_vps)
        await ctx.send(view=success_view("Limit updated", f"<@{user.id}> may now own up to **{max_vps}** VPS."))
        await self.bot.log_event("VPS limit changed", [("User", f"<@{user.id}>"), ("Max VPS", str(max_vps)),
                                                       ("By", f"<@{ctx.author.id}>")], "primary")


# ══════════════════════════════════════════════════════════════════════
# BOT / ENTRYPOINT
# ══════════════════════════════════════════════════════════════════════


def setup_logging() -> None:
    (BASE_DIR / "logs").mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")
    file_handler = logging.handlers.RotatingFileHandler(
        BASE_DIR / "logs" / "gavio.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(file_handler)
    root.addHandler(console)
    logging.getLogger("discord").setLevel(logging.WARNING)


class GavioBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True  # required for prefix commands
        super().__init__(
            command_prefix=commands.when_mentioned_or(cfg.prefix),
            intents=intents,
            help_command=None,
            case_insensitive=True,
            allowed_mentions=discord.AllowedMentions.none(),  # <@id> renders as a mention but never pings
        )
        self.db = Database(cfg.db_path)

    async def setup_hook(self) -> None:
        await self.db.connect()
        BACKEND.db = self.db
        await self.add_cog(VPS(self))
        await self.add_cog(Admin(self))

        # Persistent control panel: fixed custom_ids, timeout=None. The VPS is resolved from the message ID.
        self.add_view(vps_panel_view(None))

        if cfg.guild_id:
            guild = discord.Object(id=cfg.guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()

    async def on_ready(self) -> None:
        log.info("Logged in as %s (%s) in %d guild(s)", self.user, self.user.id if self.user else "?", len(self.guilds))
        await self.change_presence(activity=discord.Activity(
            type=discord.ActivityType.watching, name=f"{cfg.prefix}help • {cfg.brand}"))

    async def close(self) -> None:
        await self.db.close()
        if BACKEND is not None:
            await BACKEND.close()
        await super().close()

    # ── logging to a Discord channel (Components V2) ─────
    async def log_event(self, title: str, fields: Sequence[tuple[str, str]], color: str = "primary") -> None:
        log.info("%s | %s", title, " | ".join(f"{k}={v}" for k, v in fields))  # never contains secrets
        if not cfg.log_channel_id:
            return
        try:
            channel = self.get_channel(cfg.log_channel_id) or await self.fetch_channel(cfg.log_channel_id)
            await channel.send(view=log_view(title, fields, color))  # type: ignore[union-attr]
        except discord.HTTPException:
            log.warning("Could not post to the log channel")

    # ── global error handler → friendly V2 error views ───
    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.CommandNotFound):
            return
        while getattr(error, "original", None) is not None:
            error = error.original  # unwrap CommandInvokeError / HybridCommandError

        prefix = cfg.prefix
        view: Optional[discord.ui.LayoutView] = None
        if isinstance(error, UserError):
            view = error_view(error.title, error.message)
        elif isinstance(error, LXCError):
            view = error_view("Node error", error.message)
        elif isinstance(error, commands.CommandOnCooldown):
            view = warning_view("Slow down", f"Try again in **{error.retry_after:.1f}s**.")
        elif isinstance(error, commands.MissingRequiredArgument):
            usage = f"{prefix}{ctx.command.qualified_name} {ctx.command.signature}"
            view = error_view("Missing argument", f"`{error.param.name}` is required.\n**Usage** ›  `{usage}`")
        elif isinstance(error, (commands.BadArgument, commands.BadUnionArgument, commands.TooManyArguments)):
            usage = f"{prefix}{ctx.command.qualified_name} {ctx.command.signature}"
            view = error_view("Invalid argument", f"{error}\n**Usage** ›  `{usage}`")
        elif isinstance(error, (commands.CheckFailure, commands.NoPrivateMessage)):
            view = error_view("Permission denied", str(error) or "You can't use this command.")
        elif isinstance(error, discord.Forbidden):
            view = error_view("Missing permissions", "I don't have permission to do that here.")
        else:
            log.error("Unhandled command error in %s", ctx.command, exc_info=error)
            view = error_view("Unexpected error", "Something went wrong. The incident was logged.")

        try:
            await ctx.send(view=view, ephemeral=True)
        except discord.HTTPException:
            log.warning("Could not deliver error view")


async def main() -> None:
    global BACKEND
    setup_logging()
    errors = cfg.backend_errors()
    if errors:
        for err in errors:
            log.error("Config problem: %s", err)
        sys.exit(1)
    BACKEND = make_backend()
    log.info("Backend: %s", BACKEND.label)
    if not cfg.token:
        log.error("DISCORD_TOKEN is missing. Copy .env.example to .env and fill it in.")
        sys.exit(1)
    if not cfg.admin_ids and not cfg.admin_role_ids:
        log.warning("ADMIN_IDS / ADMIN_ROLE_IDS are empty: nobody will be able to run admin commands.")
    async with GavioBot() as bot:
        await bot.start(cfg.token)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
