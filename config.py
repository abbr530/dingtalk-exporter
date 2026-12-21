import os
import sys
import re
import logging

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))

logger = logging.getLogger(__name__)


def clean_uid(uid):
    """Normalize a DingTalk UID (strip whitespace and the @dingding suffix)."""
    uid = str(uid or "").strip()
    if uid.endswith("@dingding"):
        uid = uid[: -len("@dingding")]
    return uid


def _detect_real_uid_from_logs(dingtalk_base):
    """Detect the numeric DingTalk UID from the client's logs.

    V3 data directories are named with a 20-char hex hash (<hash>_v3) instead
    of the numeric UID. The real numeric UID is needed for key derivation and
    for identifying single chats; DingTalk writes it to gaea.log as
    ``real_uid=<uid>@dingding``.
    """
    log_dir = os.path.join(dingtalk_base, "log")
    if not os.path.isdir(log_dir):
        return None

    try:
        log_files = [
            os.path.join(log_dir, f)
            for f in os.listdir(log_dir)
            if f.lower().startswith("gaea.log")
            and os.path.isfile(os.path.join(log_dir, f))
        ]
    except OSError:
        return None

    # Newest logs first
    log_files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    pattern = re.compile(rb"real_uid=(\d+)")

    for path in log_files[:5]:
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError:
            continue
        matches = pattern.findall(data)
        if matches:
            return matches[-1].decode("ascii")

    return None


def _detect_dingtalk_user():
    """Auto-detect DingTalk user data directory and UID.

    Scans multiple possible DingTalk data directories for *_v2 (or *_v3) folders.
    Returns (data_dir, uid) or (None, None) if not found.

    Override with environment variables:
      DINGTALK_UID       — your DingTalk user UID
      DINGTALK_DATA_DIR  — full path to the *_v2 directory
    """
    # Environment variables take highest priority
    env_uid = clean_uid(os.environ.get("DINGTALK_UID", ""))
    env_dir = os.environ.get("DINGTALK_DATA_DIR", "").strip()

    if env_uid and env_dir:
        logger.info(f"Using config from environment: UID={env_uid}")
        return env_dir, env_uid

    # Multiple possible DingTalk base directories (ordered by likelihood)
    search_bases = []
    appdata = os.environ.get("APPDATA", "")
    local_appdata = os.environ.get("LOCALAPPDATA", "")
    userprofile = os.environ.get("USERPROFILE", "")

    if appdata:
        search_bases.append(os.path.join(appdata, "DingTalk"))
    if local_appdata and local_appdata != appdata:
        search_bases.append(os.path.join(local_appdata, "DingTalk"))
    if userprofile:
        search_bases.append(os.path.join(userprofile, "AppData", "Roaming", "DingTalk"))
        search_bases.append(os.path.join(userprofile, "AppData", "Local", "DingTalk"))
        search_bases.append(os.path.join(userprofile, "DingTalk"))

    # macOS and Linux paths
    home = os.path.expanduser("~")
    if sys.platform == "darwin":
        search_bases.append(os.path.join(home, "Library", "Application Support", "DingTalk"))
    elif sys.platform.startswith("linux"):
        search_bases.append(os.path.join(home, ".config", "DingTalk"))
        search_bases.append(os.path.join(home, ".local", "share", "DingTalk"))

    # Deduplicate while preserving order
    seen = set()
    unique_bases = []
    for b in search_bases:
        b_norm = os.path.normcase(os.path.normpath(b))
        if b_norm not in seen:
            seen.add(b_norm)
            unique_bases.append(b)
    search_bases = unique_bases

    # Find all *_v2 / *_v3 user directories that have a database file
    v2_dirs = []
    for dingtalk_base in search_bases:
        if not os.path.isdir(dingtalk_base):
            continue
        for entry in os.listdir(dingtalk_base):
            if entry.endswith(("_v2", "_v3")):
                full_path = os.path.join(dingtalk_base, entry)
                if os.path.isdir(full_path):
                    db_file = os.path.join(full_path, "DBFiles", "dingtalk.db")
                    if os.path.exists(db_file):
                        folder_uid = entry.rsplit("_v", 1)[0]
                        mtime = os.path.getmtime(db_file)
                        v2_dirs.append((folder_uid, full_path, mtime, dingtalk_base))

    if not v2_dirs:
        return None, None

    if len(v2_dirs) == 1:
        selected = v2_dirs[0]
    else:
        # Multiple users: pick the one with most recently modified database
        v2_dirs.sort(key=lambda x: x[2], reverse=True)
        selected = v2_dirs[0]
        all_uids = [f"  UID={u} (path={p})" for u, p, _, _ in v2_dirs]
        logger.warning(
            f"Multiple DingTalk users found, using the most recent:\n"
            + "\n".join(all_uids)
            + "\nTo use a different user, set DINGTALK_UID and DINGTALK_DATA_DIR environment variables."
        )

    folder_uid, path, _, dingtalk_base = selected
    uid = folder_uid
    if path.rstrip("\\/").endswith("_v3"):
        # V3 directories are named with a hash, not the numeric UID
        real_uid = _detect_real_uid_from_logs(dingtalk_base)
        if real_uid:
            uid = real_uid
        else:
            logger.warning(
                f"Could not detect the numeric DingTalk UID from logs for V3 directory: {path}\n"
                f"Set DINGTALK_UID to your numeric DingTalk UID (e.g. 1234567890)."
            )
    if env_uid:
        uid = env_uid

    logger.info(f"Auto-detected DingTalk user: UID={uid} (dir={path})")
    return path, uid


def _detect_dingwave():
    """Auto-detect the dingwave binary in the tools/ directory.

    Checks multiple possible filenames to handle:
    - Platform differences (dingwave.exe vs dingwave)
    - Users who rename or download with different names
    """
    tools_dir = os.path.join(PROJECT_DIR, "tools")
    candidates = []

    if sys.platform == "win32":
        candidates = ["dingwave.exe", "dingwave"]
    else:
        candidates = ["dingwave", "dingwave.exe"]

    # Check exact names first
    for name in candidates:
        full = os.path.join(tools_dir, name)
        if os.path.isfile(full):
            return full

    # Fallback: find any executable-like file in tools/ with 'dingwave' in name
    if os.path.isdir(tools_dir):
        for f in os.listdir(tools_dir):
            lower = f.lower()
            if "dingwave" in lower and not lower.endswith((".md", ".txt", ".zip", ".tar", ".gz")):
                full = os.path.join(tools_dir, f)
                if os.path.isfile(full):
                    logger.info(f"Found dingwave binary: {f}")
                    return full

    # Return default (will fail later with clear message)
    return os.path.join(tools_dir, candidates[0])


# --- DingTalk data paths ---
# Auto-detection is tried first. If it fails (e.g. DingTalk not installed),
# set environment variables or edit the defaults below.
#
# Environment variables (recommended for override):
#   DINGTALK_UID       = your user UID (the number in the _v2 folder name)
#   DINGTALK_DATA_DIR  = full path to your DingTalk data directory
#
# Manual defaults (fallback when auto-detection and env vars both fail):
_detected_dir, _detected_uid = _detect_dingtalk_user()

DINGTALK_DATA_DIR = _detected_dir or r"C:\Users\<YOUR_USERNAME>\AppData\Roaming\DingTalk\<YOUR_UID>_v2"
USER_UID = _detected_uid or "<YOUR_UID>"

# Database encryption format: V2 (dir *_v2) or V3 (dir *_v3)
DINGTALK_DB_VERSION = 3 if DINGTALK_DATA_DIR.rstrip("\\/").endswith("_v3") else 2

ENCRYPTED_DB_DIR = os.path.join(DINGTALK_DATA_DIR, "DBFiles")
ENCRYPTED_DB = os.path.join(ENCRYPTED_DB_DIR, "dingtalk.db")

# dingwave tool — optional (only V2; native decryption supports V2 and V3)
DINGWAVE_PATH = _detect_dingwave()

# Sync settings
SYNC_INTERVAL_HOURS = 4
COPY_RETRY_COUNT = 3
COPY_RETRY_DELAY = 30  # seconds

# Data directories
DATA_DIR = os.path.join(PROJECT_DIR, "data")
DECRYPTED_DIR = os.path.join(DATA_DIR, "decrypted")
EXPORT_DIR = os.path.join(DATA_DIR, "exports")
LOGS_DIR = os.path.join(PROJECT_DIR, "logs")

# File paths
DECRYPTED_DB_PATH = os.path.join(DECRYPTED_DIR, "dingtalk.db")
SYNC_STATE_FILE = os.path.join(DATA_DIR, "sync_state.json")

# Attachment directories (relative to DINGTALK_DATA_DIR)
ATTACHMENT_DIRS = {
    "image": "ImageFiles",
    "audio": "AudioFiles",
    "video": "VideoFiles",
    "resource_cache": "resource_cache",
}

# Message content types
CONTENT_TYPE_TEXT = 1
CONTENT_TYPE_IMAGE = 2
CONTENT_TYPE_VOICE = 300
CONTENT_TYPE_FILE = 501
CONTENT_TYPE_RICH_TEXT = 1200
CONTENT_TYPE_INTERACTIVE_CARD = 2900
CONTENT_TYPE_MINI_APP_CARD = 2950
CONTENT_TYPE_QUOTE = 3100
CONTENT_TYPE_VIDEO_CALL = 1101
CONTENT_TYPE_APPROVAL = 1400

# Content type names for display
CONTENT_TYPE_NAMES = {
    1: "文本",
    2: "图片",
    4: "文件",
    102: "系统消息",
    104: "系统通知",
    202: "链接",
    300: "语音",
    400: "视频",
    500: "位置",
    501: "文件",
    503: "文件",
    1101: "通话",
    1200: "富文本",
    1201: "交互卡片",
    1202: "系统提示",
    1400: "审批",
    1500: "任务",
    1600: "日程",
    2900: "互动卡片",
    2950: "小程序卡片",
    3100: "引用消息",
}

# Web server settings
WEB_HOST = "0.0.0.0"
WEB_PORT = 8090

# Ensure directories exist
for d in [DATA_DIR, DECRYPTED_DIR, EXPORT_DIR, LOGS_DIR]:
    os.makedirs(d, exist_ok=True)
