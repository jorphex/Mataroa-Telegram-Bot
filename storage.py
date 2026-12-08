import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from json import JSONDecodeError
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiofiles

from constants import (
    ALLOWED_PREVIEW_FORMATS,
    ALLOWED_PREVIEW_LENGTHS,
    DEFAULT_PREVIEW_LENGTH,
    DRAFTS_MAX,
)

logger = logging.getLogger(__name__)

# Repo-local state dir and users.json path
CONFIG_DIR = os.getenv(
    "MATAROA_BOT_DIR", str(Path(__file__).resolve().parent / ".state")
)
USERS_JSON_PATH = os.path.join(CONFIG_DIR, "users.json")

users_data: Dict[int, "UserData"] = {}  # user_id -> UserData
_users_data_lock: Optional[asyncio.Lock] = None
_ensured_config_dir: Optional[str] = None


@dataclass
class UserData:
    api_key: str
    title: str = ""
    body: str = ""
    published_at: Optional[str] = None
    draft_title: str = ""
    draft_parts: List[str] = field(default_factory=list)
    drafts: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    undo_stack: List[str] = field(default_factory=list)
    last_action: Dict[str, Any] = field(default_factory=dict)
    settings: Dict[str, Any] = field(
        default_factory=lambda: {
            "default_publish_mode": "draft",  # draft|publish
            "preview_length": DEFAULT_PREVIEW_LENGTH,
            "preview_format": "markdown",  # markdown|plain
            "confirm_before_delete": True,
        }
    )


def _string_list(value: Any) -> List[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


def _string_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _valid_publish_mode(value: Any) -> str:
    return value if value in ("draft", "publish") else "draft"


def trim_saved_drafts(drafts: Dict[str, Dict[str, Any]]) -> None:
    excess = len(drafts) - DRAFTS_MAX
    if DRAFTS_MAX and excess > 0:
        oldest_first = sorted(drafts, key=lambda draft_id: drafts[draft_id]["updated_ts"])
        for draft_id in oldest_first[:excess]:
            del drafts[draft_id]


def _get_users_data_lock() -> asyncio.Lock:
    global _users_data_lock
    if _users_data_lock is None:
        _users_data_lock = asyncio.Lock()
    return _users_data_lock


# ---------- Secure Config Helpers ----------
async def ensure_config_dir() -> None:
    """Ensure the config directory exists with secure permissions where possible."""
    global _ensured_config_dir
    if _ensured_config_dir == CONFIG_DIR and os.path.isdir(CONFIG_DIR):
        return
    try:
        Path(CONFIG_DIR).mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(CONFIG_DIR, 0o700)
        except Exception:
            pass
        _ensured_config_dir = CONFIG_DIR
    except Exception as e:
        logger.error("Failed to ensure config dir: %s", e)


def enforce_config_permissions() -> None:
    """Enforce secure permissions on config dir and users.json (raise on fatal errors)."""
    if os.name != "posix":
        try:
            Path(CONFIG_DIR).mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.error("Failed to create config dir: %s", e)
        logger.warning(
            "Skipping strict permission enforcement on non-POSIX platform: %s", os.name
        )
        return
    try:
        Path(CONFIG_DIR).mkdir(parents=True, exist_ok=True)
    except Exception as e:
        logger.error("Failed to create config dir: %s", e)
        raise RuntimeError("Failed to create config directory") from e
    try:
        st = os.stat(CONFIG_DIR)
        mode = st.st_mode & 0o777
        if mode != 0o700:
            try:
                os.chmod(CONFIG_DIR, 0o700)
            except Exception:
                pass
            st2 = os.stat(CONFIG_DIR)
            if (st2.st_mode & 0o777) != 0o700:
                logger.error("Insecure permissions on %s (expected 0700).", CONFIG_DIR)
                raise RuntimeError("Insecure config dir permissions")
    except Exception as e:
        logger.error("Permission check failed for %s: %s", CONFIG_DIR, e)
        raise RuntimeError("Config dir permission check failed") from e
    if os.path.exists(USERS_JSON_PATH):
        try:
            stf = os.stat(USERS_JSON_PATH)
            fmode = stf.st_mode & 0o777
            if fmode != 0o600:
                try:
                    os.chmod(USERS_JSON_PATH, 0o600)
                except Exception:
                    pass
                stf2 = os.stat(USERS_JSON_PATH)
                if (stf2.st_mode & 0o777) != 0o600:
                    logger.error(
                        "Insecure permissions on %s (expected 0600).", USERS_JSON_PATH
                    )
                    raise RuntimeError("Insecure users.json permissions")
        except Exception as e:
            logger.error("Permission check failed for %s: %s", USERS_JSON_PATH, e)
            raise RuntimeError("users.json permission check failed") from e


# ---------- Async File I/O Helpers ----------
async def load_users_data() -> None:
    """Load users.json into memory; tolerate empty/malformed files and warn on parse errors."""
    await ensure_config_dir()
    if os.path.exists(USERS_JSON_PATH):
        try:
            async with aiofiles.open(USERS_JSON_PATH, "r") as f:
                data = await f.read()
        except OSError as e:
            logger.warning("Failed to read %s: %s", USERS_JSON_PATH, e)
            users_data.clear()
            return
        if not data.strip():
            users_data.clear()
            return
        try:
            json_data = await asyncio.to_thread(json.loads, data)
        except JSONDecodeError as e:
            logger.warning("Failed to parse %s: %s", USERS_JSON_PATH, e)
            users_data.clear()
            return
        # Support both legacy and structured format
        if isinstance(json_data, dict) and "users" in json_data:
            users_json = _string_dict(json_data["users"])
        else:
            users_json = _string_dict(json_data)

        parsed: Dict[int, UserData] = {}
        for k, v in users_json.items():
            try:
                uid = int(k)
            except (TypeError, ValueError):
                continue
            if isinstance(v, str):
                parsed[uid] = UserData(api_key=v)
            elif isinstance(v, dict):
                settings = _string_dict(v.get("settings"))
                preview_len = settings.get("preview_length", DEFAULT_PREVIEW_LENGTH)
                if not isinstance(preview_len, int) or preview_len not in ALLOWED_PREVIEW_LENGTHS:
                    preview_len = DEFAULT_PREVIEW_LENGTH
                preview_fmt = settings.get("preview_format", "markdown")
                if not isinstance(preview_fmt, str) or preview_fmt not in ALLOWED_PREVIEW_FORMATS:
                    preview_fmt = "markdown"
                raw_drafts = _string_dict(v.get("drafts"))
                drafts: Dict[str, Dict[str, Any]] = {}
                for did, dval in raw_drafts.items():
                    if not isinstance(dval, dict):
                        continue
                    title = dval.get("title")
                    updated_at = dval.get("updated_at")
                    updated_ts = dval.get("updated_ts")
                    drafts[did] = {
                        "title": title if isinstance(title, str) else "",
                        "parts": _string_list(dval.get("parts")),
                        "updated_at": updated_at if isinstance(updated_at, str) else "",
                        "updated_ts": float(updated_ts) if isinstance(updated_ts, (int, float)) else 0.0,
                    }
                trim_saved_drafts(drafts)
                parsed[uid] = UserData(
                    api_key=str(v.get("api_key", "")),
                    title=str(v.get("title", "")),
                    body=str(v.get("body", "")),
                    published_at=v.get("published_at")
                    if isinstance(v.get("published_at"), str)
                    else None,
                    draft_title=str(v.get("draft_title", "")),
                    draft_parts=_string_list(v.get("draft_parts")),
                    drafts=drafts,
                    undo_stack=_string_list(v.get("undo_stack")),
                    last_action=_string_dict(v.get("last_action")),
                    settings={
                        "default_publish_mode": _valid_publish_mode(settings.get("default_publish_mode")),
                        "preview_length": preview_len,
                        "preview_format": preview_fmt,
                        "confirm_before_delete": bool(settings.get("confirm_before_delete", True)),
                    },
                )
            else:
                parsed[uid] = UserData(api_key="")
        users_data.clear()
        users_data.update(parsed)
    else:
        users_data.clear()


def _serialize_user(
    user: UserData, *, last_action: Optional[dict[str, Any]] = None
) -> dict[str, Any]:
    return {
        "api_key": user.api_key,
        "draft_title": user.draft_title,
        "draft_parts": user.draft_parts,
        "drafts": user.drafts,
        "last_action": user.last_action if last_action is None else last_action,
        "settings": user.settings,
    }


async def save_users_data(
    *, updated_user: tuple[int, UserData] | None = None, updated_retry: tuple[int, dict[str, Any]] | None = None
) -> None:
    await ensure_config_dir()
    async with _get_users_data_lock():
        snapshot = {str(k): _serialize_user(v) for k, v in users_data.items()}
        if updated_user is not None:
            user_id, user = updated_user
            snapshot[str(user_id)] = _serialize_user(user)
        elif updated_retry is not None:
            user_id, action = updated_retry
            user = users_data[user_id]
            snapshot[str(user_id)] = _serialize_user(user, last_action=action)
        encoded = json.dumps({"users": snapshot}, separators=(",", ":"), sort_keys=True)
        tmp_path = USERS_JSON_PATH + ".tmp"
        async with aiofiles.open(tmp_path, "w") as f:
            await f.write(encoded)
        try:
            os.chmod(tmp_path, 0o600)
        except Exception:
            pass
        os.replace(tmp_path, USERS_JSON_PATH)
        if updated_user is not None:
            users_data[user_id] = user
        elif updated_retry is not None:
            user.last_action = action
