"""WeChat 4.x monitoring and diagnostics powered by wxauto4."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta
import logging
import re
import signal
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import psutil

from workbench.db import WorkbenchDB, compute_message_uid, now_iso

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class WeChatDiagnostic:
    """Result of probing the local Windows WeChat client."""

    process_running: bool
    detected_versions: list[str]
    visible_windows: list[str]
    wxauto_connected: bool
    desktop_name: str = ""
    nickname: str = ""
    session_count: int = 0
    error: str = ""


def _current_desktop_name() -> str:
    """Return the current thread's Windows desktop name (e.g. 'Default' or 'exebox-...')."""
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hdesk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
        buf = ctypes.create_unicode_buffer(256)
        needed = wintypes.DWORD()
        if user32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
            return buf.value
    except Exception:
        return ""
    return ""


def _configure_wxauto_params(download_dir: Path) -> None:
    from wxauto4 import WxParam

    download_dir.mkdir(parents=True, exist_ok=True)
    WxParam.TELEMETRY_ENABLED = False
    WxParam.ENABLE_FILE_LOGGER = False
    WxParam.DEFAULT_SAVE_PATH = str(download_dir)


def _inspect_weixin_processes() -> tuple[bool, list[str]]:
    running = False
    versions: set[str] = set()
    for proc in psutil.process_iter(["name", "cmdline"]):
        name = (proc.info.get("name") or "").lower()
        if "weixin" not in name and "wechat" not in name:
            continue
        running = True
        for arg in proc.info.get("cmdline") or []:
            match = re.search(r"(\d+\.\d+\.\d+\.\d+)", str(arg))
            if match:
                versions.add(match.group(1))
    return running, sorted(versions)


def _list_weixin_windows() -> list[str]:
    found: list[str] = []
    user32 = ctypes.windll.user32
    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _get_text(hwnd: int) -> str:
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 2)
        user32.GetWindowTextW(hwnd, buf, length + 2)
        return buf.value

    def _get_class(hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(512)
        user32.GetClassNameW(hwnd, buf, 512)
        return buf.value

    def _enum_cb(hwnd: int, _: Any) -> bool:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        try:
            pname = psutil.Process(pid.value).name().lower()
        except Exception:
            return True
        if "weixin" not in pname and "wechat" not in pname:
            return True
        title = _get_text(hwnd)
        cls = _get_class(hwnd)
        visible = bool(user32.IsWindowVisible(hwnd))
        if visible or title:
            found.append(f"{cls}:{title or '<untitled>'}(visible={visible})")
        return True

    user32.EnumWindows(enum_proc_type(_enum_cb), 0)
    return found


def diagnose_wechat(download_dir: Path) -> WeChatDiagnostic:
    """Probe running WeChat client processes, visible windows, and wxauto4 connectivity."""
    running, versions = _inspect_weixin_processes()
    windows = _list_weixin_windows()
    desktop_name = _current_desktop_name()
    if not running:
        return WeChatDiagnostic(
            process_running=False,
            detected_versions=versions,
            visible_windows=windows,
            wxauto_connected=False,
            desktop_name=desktop_name,
            error="未检测到 Weixin/WeChat 进程，请先启动并登录 PC 微信。",
        )

    try:
        _configure_wxauto_params(download_dir)
        from wxauto4 import WeChat

        wx = WeChat(ads=False, debug=False, resize=False)
        sessions = wx.GetSession()
        return WeChatDiagnostic(
            process_running=True,
            detected_versions=versions,
            visible_windows=windows,
            wxauto_connected=True,
            desktop_name=desktop_name,
            nickname=str(getattr(wx, "nickname", "") or ""),
            session_count=len(sessions),
        )
    except Exception as exc:
        err = str(exc)
        if desktop_name and desktop_name.lower() != "default" and not windows:
            err = (
                f"当前终端位于隔离桌面 ({desktop_name})，无法访问常规桌面 (Default) 上的微信窗口；"
                "请在 Windows 本机打开普通 PowerShell / 终端运行。\n原始错误: " + err
            )
        return WeChatDiagnostic(
            process_running=True,
            detected_versions=versions,
            visible_windows=windows,
            wxauto_connected=False,
            desktop_name=desktop_name,
            error=err,
        )


def parse_wechat_time_label(label: str, *, reference: datetime | None = None) -> str:
    """Parse WeChat UI time separator labels (e.g. '昨天 21:30', '11月30日 14:20') to ISO-8601."""
    ref = reference or datetime.now().astimezone()
    text = (label or "").strip()
    if not text:
        return ref.isoformat(timespec="seconds")

    # HH:MM (today)
    m = re.match(r"^(\d{1,2}):(\d{2})$", text)
    if m:
        dt = ref.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        return dt.isoformat(timespec="seconds")

    # 昨天 HH:MM / 前天 HH:MM
    m = re.match(r"^(昨天|前天)\s+(\d{1,2}):(\d{2})$", text)
    if m:
        days = 1 if m.group(1) == "昨天" else 2
        base = ref - timedelta(days=days)
        dt = base.replace(hour=int(m.group(2)), minute=int(m.group(3)), second=0, microsecond=0)
        return dt.isoformat(timespec="seconds")

    # 星期X HH:MM
    weekday_map = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
    m = re.match(r"^(?:星期|周)([一二三四五六日天])\s+(\d{1,2}):(\d{2})$", text)
    if m:
        target_wd = weekday_map[m.group(1)]
        delta = (ref.weekday() - target_wd) % 7 or 7
        base = ref - timedelta(days=delta)
        dt = base.replace(hour=int(m.group(2)), minute=int(m.group(3)), second=0, microsecond=0)
        return dt.isoformat(timespec="seconds")

    # YYYY年M月D日 HH:MM or YYYY/M/D HH:MM
    m = re.match(r"^(\d{4})[年/-](\d{1,2})[月/-](\d{1,2})日?\s+(\d{1,2}):(\d{2})$", text)
    if m:
        dt = ref.replace(
            year=int(m.group(1)),
            month=int(m.group(2)),
            day=int(m.group(3)),
            hour=int(m.group(4)),
            minute=int(m.group(5)),
            second=0,
            microsecond=0,
        )
        return dt.isoformat(timespec="seconds")

    # M月D日 HH:MM
    m = re.match(r"^(\d{1,2})月(\d{1,2})日\s+(\d{1,2}):(\d{2})$", text)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        year = ref.year - 1 if (month, day) > (ref.month, ref.day) else ref.year
        dt = ref.replace(
            year=year,
            month=month,
            day=day,
            hour=int(m.group(3)),
            minute=int(m.group(4)),
            second=0,
            microsecond=0,
        )
        return dt.isoformat(timespec="seconds")

    return ref.isoformat(timespec="seconds")


def list_wechat_sessions(download_dir: Path) -> list[dict[str, str]]:
    """Return active chat session names currently visible in the PC WeChat sidebar."""
    _configure_wxauto_params(download_dir)
    from wxauto4 import WeChat

    wx = WeChat(ads=False, debug=False, resize=False)
    sessions = wx.GetSession()
    results: list[dict[str, str]] = []
    for item in sessions:
        name = str(getattr(item, "name", "") or "").strip()
        if not name:
            continue
        results.append(
            {
                "name": name,
                "time": str(getattr(item, "time", "") or ""),
                "content": str(getattr(item, "content", "") or ""),
            }
        )
    return results


def extract_message_payload(
    msg: Any,
    fallback_chat_name: str,
    *,
    received_at: str | None = None,
    time_bucket: str | None = None,
) -> dict[str, Any] | None:
    """Normalize a wxauto4 Message object into a database-ready dictionary."""
    attr = str(getattr(msg, "attr", "") or "").lower()
    msg_type = str(getattr(msg, "type", "") or "text").lower()
    content = str(getattr(msg, "content", "") or "").strip()

    # Skip UI timestamp separators and completely empty placeholders
    if attr == "time" or not content:
        return None
    if attr == "system":
        msg_type = "system"

    chat_info = getattr(msg, "chat_info", None)
    chat_name = fallback_chat_name
    chat_type = "unknown"
    if isinstance(chat_info, dict):
        chat_name = str(chat_info.get("chat_name") or fallback_chat_name)
        raw_chat_type = str(chat_info.get("chat_type") or "").lower()
        if raw_chat_type in ("group", "friend", "private"):
            chat_type = "private" if raw_chat_type == "friend" else raw_chat_type

    sender = str(getattr(msg, "sender", "") or "").strip()
    if not sender:
        sender = "Self" if attr == "self" else ("System" if attr == "system" else chat_name)

    native_id_raw = getattr(msg, "id", None) or getattr(msg, "hash", None)
    native_id = str(native_id_raw) if native_id_raw else None
    ts = received_at or now_iso()
    bucket = time_bucket or (ts[:16] if len(ts) >= 16 else ts)
    msg_uid = compute_message_uid(
        chat_name=chat_name,
        sender=sender,
        msg_type=msg_type,
        content=content,
        native_id=native_id,
        time_bucket=bucket,
    )

    return {
        "msg_uid": msg_uid,
        "chat_name": chat_name,
        "chat_type": chat_type,
        "sender": sender,
        "msg_type": msg_type,
        "content": content,
        "received_at": ts,
        "raw_payload": {
            "attr": attr,
            "type": msg_type,
            "native_id": native_id,
            "chat_info": chat_info if isinstance(chat_info, dict) else None,
        },
    }


def _scroll_chat_pane_up(target: Any, raw_msgs: list[Any], *, wheel_times: int = 6) -> bool:
    """Scroll the chat message pane up by one page using UIA WheelUp when LoadMoreCache is unavailable."""
    scroll_ctrl = None
    chatbox = getattr(target, "ChatBox", None)
    if chatbox is not None:
        scroll_ctrl = getattr(chatbox, "msgbox", None) or getattr(chatbox, "control", None)

    if scroll_ctrl is None and raw_msgs:
        mid_ctrl = getattr(raw_msgs[len(raw_msgs) // 2], "control", None)
        if mid_ctrl is not None:
            get_parent = getattr(mid_ctrl, "GetParentControl", None)
            parent_ctrl = get_parent() if callable(get_parent) else None
            scroll_ctrl = parent_ctrl or mid_ctrl

    if scroll_ctrl is None:
        return False

    wheel_up = getattr(scroll_ctrl, "WheelUp", None)
    if callable(wheel_up):
        wheel_up(ratioX=0.5, ratioY=0.5, wheelTimes=wheel_times, interval=0.03, waitTime=0.35)
        return True

    try:
        from wxauto4 import uia

        uia.WheelUp(wheelTimes=wheel_times, interval=0.03, waitTime=0.35)
        return True
    except Exception:
        return False


def _ingest_message_snapshot(
    db: WorkbenchDB,
    chat_name: str,
    raw_msgs: list[Any],
    seen_uids: set[str],
) -> tuple[int, int]:
    """Normalize and insert a single GetAllMessage() snapshot idempotently."""
    current_ts = now_iso()
    bucket_counts: dict[tuple[str, str, str, str], int] = {}
    seen = 0
    inserted = 0

    for msg in raw_msgs:
        attr = str(getattr(msg, "attr", "") or "").lower()
        if attr == "time":
            label = str(getattr(msg, "content", "") or "")
            current_ts = parse_wechat_time_label(label)
            continue

        sender = str(getattr(msg, "sender", "") or "").strip()
        msg_type = str(getattr(msg, "type", "") or "text").lower()
        content = str(getattr(msg, "content", "") or "").strip()
        occ_key = (current_ts[:16], sender, msg_type, content)
        occ = bucket_counts.get(occ_key, 0)
        bucket_counts[occ_key] = occ + 1

        payload = extract_message_payload(
            msg,
            chat_name,
            received_at=current_ts,
            time_bucket=f"{current_ts[:16]}#{occ}",
        )
        if not payload:
            continue

        uid = payload["msg_uid"]
        if uid in seen_uids:
            continue
        seen_uids.add(uid)
        seen += 1
        if db.insert_wechat_message(**payload):
            inserted += 1

    return seen, inserted


def pull_chat_messages(
    db: WorkbenchDB,
    chats: list[str],
    *,
    download_dir: Path,
    load_times: int = 0,
    exact: bool = False,
) -> dict[str, Any]:
    """Pull current or historical messages from WeChat windows into SQLite."""
    target_chats = [c.strip() for c in chats if c.strip()]
    if not target_chats:
        raise ValueError("请指定至少一个要拉取的微信群聊或联系人名称。")

    _configure_wxauto_params(download_dir)
    from wxauto4 import WeChat

    db.init_schema()
    wx = WeChat(ads=False, debug=False, resize=False)

    total_seen = 0
    total_inserted = 0
    per_chat: dict[str, dict[str, int]] = {}

    for chat_name in target_chats:
        sub_win = wx.GetSubWindow(chat_name)
        target = sub_win if sub_win is not None else wx
        if sub_win is None:
            wx.ChatWith(chat_name, exact=exact)

        has_native_load_more = hasattr(getattr(target, "core", None), "load_more_message")
        seen_uids: set[str] = set()
        seen = 0
        inserted = 0
        prev_sig: tuple[str, str, int] | None = None

        for step in range(max(0, load_times) + 1):
            raw_msgs = list(target.GetAllMessage() or [])
            step_seen, step_inserted = _ingest_message_snapshot(db, chat_name, raw_msgs, seen_uids)
            seen += step_seen
            inserted += step_inserted

            if step >= load_times:
                break

            cur_sig = (
                str(getattr(raw_msgs[0], "content", "") or "") if raw_msgs else "",
                str(getattr(raw_msgs[-1], "content", "") or "") if raw_msgs else "",
                len(raw_msgs),
            )
            if prev_sig is not None and cur_sig == prev_sig:
                break
            prev_sig = cur_sig

            if has_native_load_more:
                target.LoadMoreCache(load_times=1)
            elif not _scroll_chat_pane_up(target, raw_msgs):
                break

        total_seen += seen
        total_inserted += inserted
        per_chat[chat_name] = {"seen": seen, "inserted": inserted}

    return {
        "chats": target_chats,
        "load_times": load_times,
        "total_seen": total_seen,
        "total_inserted": total_inserted,
        "per_chat": per_chat,
    }


class WeChatWatcher:
    """Attach to configured WeChat chats via wxauto4 and persist messages to SQLite."""

    def __init__(
        self,
        db: WorkbenchDB,
        chats: list[str],
        *,
        download_dir: Path,
        poll_seconds: float = 3.0,
        on_message: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.db = db
        self.chats = [c.strip() for c in chats if c.strip()]
        self.download_dir = download_dir
        self.poll_seconds = poll_seconds
        self.on_message = on_message
        self._stop_event = threading.Event()
        self._wx: Any = None

    def _handle_incoming(self, msg: Any, chat: Any) -> None:
        fallback_name = str(getattr(chat, "who", "") or "unknown")
        payload = extract_message_payload(msg, fallback_name)
        if not payload:
            return
        inserted = self.db.insert_wechat_message(**payload)
        if inserted and self.on_message:
            self.on_message(payload)

    def start_listening(self) -> None:
        """Initialize wxauto4 and begin background message callbacks."""
        if not self.chats:
            raise ValueError("未配置要监听的群聊或联系人（请设置 WECHAT_LISTEN_CHATS 或传入 --chats）。")

        _configure_wxauto_params(self.download_dir)
        from wxauto4 import WeChat

        self.db.init_schema()
        self._stop_event.clear()
        self._wx = WeChat(ads=False, debug=False, resize=False)

        for chat_name in self.chats:
            resp = self._wx.AddListenChat(nickname=chat_name, callback=self._handle_incoming)
            logger.info("AddListenChat(%s) -> %s", chat_name, resp)

        self._wx.StartListening()
        logger.info("WeChatWatcher started for %d chats", len(self.chats))

    def wait_until_stopped(self) -> None:
        """Block current thread until stop() or SIGINT (on main thread) occurs."""
        is_main = threading.current_thread() is threading.main_thread()
        prev_sigint = signal.getsignal(signal.SIGINT) if is_main else None

        def _request_stop(*_: Any) -> None:
            self._stop_event.set()

        if is_main:
            signal.signal(signal.SIGINT, _request_stop)
        try:
            while not self._stop_event.is_set():
                time.sleep(min(self.poll_seconds, 1.0))
        finally:
            if is_main and prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)
            self.stop()

    def run_forever(self) -> None:
        """Start listening to all configured chats until interrupted."""
        self.start_listening()
        self.wait_until_stopped()

    def stop(self) -> None:
        """Stop wxauto4 listener cleanly."""
        self._stop_event.set()
        if self._wx is not None:
            try:
                self._wx.StopListening(remove=True)
            except Exception as exc:
                logger.warning("StopListening warning: %s", exc)
            self._wx = None
