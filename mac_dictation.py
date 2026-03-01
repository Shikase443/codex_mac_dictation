# macOS menubar 音声文字入力ツール
# ・menubar常駐
# ・ホットキーで録音開始/停止
# ・開始直後は record_grace_sec 秒だけ無音判定しない
# ・その後は無音検出で自動停止
# ・Whisper APIで文字起こし
# ・自動貼り付け（Cmd+V）をQuartzで送出（アクセシビリティ許可が必要）
#
# 依存:
# python3 -m pip install rumps sounddevice soundfile requests numpy pynput pyobjc-framework-Quartz
#
# 設定ファイル:
# ~/Library/Application Support/Dictation/config.json

import json
import os
import subprocess
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional

import numpy as np
import objc
import requests
import rumps
import sounddevice as sd
import soundfile as sf
from Foundation import NSBundle
from HIServices import (
    AXIsProcessTrusted,
    AXIsProcessTrustedWithOptions,
    kAXTrustedCheckOptionPrompt,
)
from pynput import keyboard
from PyObjCTools import AppHelper

from Quartz import (
    CGEventCreateKeyboardEvent,
    CGEventPost,
    CGPreflightListenEventAccess,
    CGRequestListenEventAccess,
    CGEventSetFlags,
    kCGEventFlagMaskCommand,
    kCGHIDEventTap,
)

# ===== Defaults =====
DEFAULTS: Dict[str, Any] = {
    "whisper_url": "https://api.openai.com/v1/audio/transcriptions",
    "api_key": None,
    "hotkey": "<f8>",
    "record_grace_sec": 5.0,
    "silence_rms": 0.008,
    "silence_sec": 1.2,
    "min_record_sec": 0.8,
    "sample_rate": 16000,
    "channels": 1,
    "language": "ja",
    "api_timeout_sec": 30.0,
    "auto_paste": True,
    "adaptive_silence": True,
    "adaptive_multiplier": 2.2,
    "user_dictionary": {},
    "input_device": None,
}
STRING_ENV_OVERRIDES = {
    "WHISPER_API_KEY": "api_key",
    "WHISPER_URL": "whisper_url",
    "HOTKEY": "hotkey",
    "LANGUAGE": "language",
    "INPUT_DEVICE": "input_device",
}
NUMERIC_ENV_OVERRIDES = {
    "RECORD_GRACE_SEC": "record_grace_sec",
    "SILENCE_RMS": "silence_rms",
    "SILENCE_SEC": "silence_sec",
    "MIN_RECORD_SEC": "min_record_sec",
    "SAMPLE_RATE": "sample_rate",
    "CHANNELS": "channels",
    "API_TIMEOUT_SEC": "api_timeout_sec",
    "ADAPTIVE_MULTIPLIER": "adaptive_multiplier",
}
BOOLEAN_ENV_OVERRIDES = {
    "AUTO_PASTE": "auto_paste",
    "ADAPTIVE_SILENCE": "adaptive_silence",
}
INTEGER_CONFIG_KEYS = {"sample_rate", "channels"}

CONFIG_PATH = os.path.expanduser("~/Library/Application Support/Dictation/config.json")
DEFAULT_APP_NAME = "WhisperPad"
AV_MEDIA_TYPE_AUDIO = "soun"
AV_AUTH_NOT_DETERMINED = 0
AV_AUTH_RESTRICTED = 1
AV_AUTH_DENIED = 2
AV_AUTH_AUTHORIZED = 3


def cfg_value(cfg: Dict[str, Any], key: str) -> Any:
    value = cfg.get(key)
    if value is None:
        return DEFAULTS.get(key)
    return value


def as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def normalize_user_dictionary(value: Any) -> Dict[str, str]:
    if not isinstance(value, dict):
        return {}

    normalized: Dict[str, str] = {}
    for src, dst in value.items():
        src_text = str(src).strip()
        if not src_text:
            continue
        normalized[src_text] = str(dst)
    return normalized


def current_app_name() -> str:
    try:
        bundle = NSBundle.mainBundle()
        if bundle:
            for key in ("CFBundleDisplayName", "CFBundleName"):
                value = bundle.objectForInfoDictionaryKey_(key)
                if value:
                    name = str(value).strip()
                    if name and name.lower() not in {"python", "python3"}:
                        return name
    except Exception:
        pass
    return DEFAULT_APP_NAME


def normalize_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    normalized = dict(cfg)
    normalized["auto_paste"] = as_bool(
        normalized.get("auto_paste"), bool(DEFAULTS["auto_paste"])
    )
    normalized["adaptive_silence"] = as_bool(
        normalized.get("adaptive_silence"), bool(DEFAULTS["adaptive_silence"])
    )
    normalized["user_dictionary"] = normalize_user_dictionary(normalized.get("user_dictionary"))

    hotkey = str(normalized.get("hotkey") or DEFAULTS["hotkey"]).strip()
    normalized["hotkey"] = hotkey or str(DEFAULTS["hotkey"])

    language = str(normalized.get("language") or DEFAULTS["language"]).strip()
    normalized["language"] = language or str(DEFAULTS["language"])

    input_device = str(normalized.get("input_device") or "").strip()
    normalized["input_device"] = input_device or None

    return normalized


def load_config() -> Dict[str, Any]:
    cfg = dict(DEFAULTS)

    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                user_cfg = json.load(f)
            if isinstance(user_cfg, dict):
                cfg.update(user_cfg)
        except Exception:
            pass

    for env_name, cfg_key in STRING_ENV_OVERRIDES.items():
        env_value = os.getenv(env_name)
        if env_value:
            cfg[cfg_key] = env_value

    for env_name, cfg_key in NUMERIC_ENV_OVERRIDES.items():
        env_value = os.getenv(env_name)
        if not env_value:
            continue
        try:
            if cfg_key in INTEGER_CONFIG_KEYS:
                cfg[cfg_key] = int(env_value)
            else:
                cfg[cfg_key] = float(env_value)
        except Exception:
            pass

    for env_name, cfg_key in BOOLEAN_ENV_OVERRIDES.items():
        env_value = os.getenv(env_name)
        if env_value:
            cfg[cfg_key] = env_value

    return normalize_config(cfg)


def save_config(cfg: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    stored = normalize_config(cfg)

    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(stored, f, ensure_ascii=False, indent=2)
        f.write("\n")


def send_modified_key(key_code: int, flags: int) -> None:
    event_down = CGEventCreateKeyboardEvent(None, key_code, True)
    event_up = CGEventCreateKeyboardEvent(None, key_code, False)

    CGEventSetFlags(event_down, flags)
    CGEventSetFlags(event_up, flags)

    CGEventPost(kCGHIDEventTap, event_down)
    CGEventPost(kCGHIDEventTap, event_up)


def send_cmd_v() -> None:
    send_modified_key(0x09, kCGEventFlagMaskCommand)


def send_cmd_z() -> None:
    send_modified_key(0x06, kCGEventFlagMaskCommand)


class DictationApp(rumps.App):
    def __init__(self, cfg: Dict[str, Any]):
        super().__init__("🎙", quit_button=None)

        self.cfg = cfg
        self._app_name = current_app_name()
        self._app_bundle_name = f"{self._app_name}.app"

        self.replace_item = rumps.MenuItem("Replace Last Input", callback=self.menu_replace_last)
        self.device_status_item = rumps.MenuItem("Microphone: -", callback=self.menu_noop)
        self.level_item = rumps.MenuItem("Input Level: 0%", callback=self.menu_noop)
        self.threshold_item = rumps.MenuItem("Silence Threshold: 0.0000", callback=self.menu_noop)

        self.menu = [
            self.replace_item,
            self.device_status_item,
            self.level_item,
            self.threshold_item,
            rumps.separator,
            rumps.MenuItem("Check Permissions", callback=self.menu_check_permissions),
            rumps.MenuItem("Select Microphone...", callback=self.menu_select_microphone),
            rumps.MenuItem("Settings...", callback=self.menu_settings),
            rumps.MenuItem("Edit User Dictionary...", callback=self.menu_edit_user_dictionary),
            rumps.MenuItem("Config Path", callback=self.menu_show_config_path),
            rumps.MenuItem("Reload Config", callback=self.menu_reload),
            rumps.separator,
            rumps.MenuItem("Quit", callback=self.menu_quit),
        ]

        self._is_recording = False
        self._frames: List[np.ndarray] = []
        self._stream: Optional[sd.InputStream] = None
        self._silence_samples = 0
        self._total_samples = 0
        self._record_started_at = 0.0
        self._stop_lock = threading.Lock()

        self._hotkeys: Optional[keyboard.GlobalHotKeys] = None
        self._registered_hotkey = str(cfg_value(self.cfg, "hotkey"))
        self._status_timer = rumps.Timer(self._refresh_status_ui, 0.25)

        self._replace_next_result = False
        self._last_pasted_text = ""
        self._did_warn_accessibility = False
        self._did_warn_input_monitoring = False
        self._did_warn_microphone = False
        self._current_rms = 0.0
        self._effective_silence_rms = float(cfg_value(self.cfg, "silence_rms"))
        self._noise_floor_rms: List[float] = []
        self._current_device_label = "-"
        self._avfoundation_ready = False
        self._avcapture_device = None

        self._set_idle()
        self._apply_runtime_config(restart_hotkey=False)
        self._status_timer.start()
        self._start_hotkey()
        AppHelper.callAfter(self._check_permissions_on_launch)

    # ----- UI -----
    def _set_idle(self) -> None:
        self._current_rms = 0.0
        self.title = "🎙"

    def _set_rec(self) -> None:
        self._update_title()

    def _update_title(self) -> None:
        if not self._is_recording:
            self.title = "🎙"
            return

        self.title = f"🔴 {self._level_percent(self._current_rms):3d}%"

    def _notify(self, title: str, subtitle: str, message: str) -> None:
        rumps.notification(title, subtitle, message)

    def _notify_once(self, flag_name: str, subtitle: str, message: str) -> None:
        if getattr(self, flag_name):
            return
        setattr(self, flag_name, True)
        self._notify(self._app_name, subtitle, message)

    def _load_avfoundation(self) -> bool:
        if self._avfoundation_ready:
            return self._avcapture_device is not None

        self._avfoundation_ready = True
        try:
            bundle = NSBundle.bundleWithPath_("/System/Library/Frameworks/AVFoundation.framework")
            if not bundle or not bundle.load():
                return False
            self._avcapture_device = objc.lookUpClass("AVCaptureDevice")
        except Exception:
            self._avcapture_device = None

        return self._avcapture_device is not None

    def _microphone_permission_status(self) -> Optional[int]:
        if not self._load_avfoundation():
            return None

        try:
            return int(self._avcapture_device.authorizationStatusForMediaType_(AV_MEDIA_TYPE_AUDIO))
        except Exception:
            return None

    def _request_microphone_permission(self) -> None:
        if not self._load_avfoundation():
            return

        try:
            self._avcapture_device.requestAccessForMediaType_completionHandler_(
                AV_MEDIA_TYPE_AUDIO,
                lambda granted: AppHelper.callAfter(
                    self._handle_microphone_permission_result, bool(granted)
                ),
            )
        except Exception:
            pass

    def _handle_microphone_permission_result(self, granted: bool) -> None:
        self._did_warn_microphone = False
        if granted:
            self._notify(self._app_name, "Microphone ready", "マイク権限が許可されました。")
        else:
            self._notify(self._app_name, "Microphone denied", "システム設定でマイクを許可してください。")

    def _check_permissions_on_launch(self) -> None:
        self.menu_check_permissions(None)

    def menu_check_permissions(self, _sender):
        self._ensure_accessibility_permission(prompt=True)
        self._ensure_input_monitoring_permission(prompt=True)
        self._ensure_microphone_permission(prompt=True)

    def _ensure_accessibility_permission(self, prompt: bool) -> bool:
        if AXIsProcessTrusted():
            self._did_warn_accessibility = False
            return True

        if prompt:
            try:
                AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: True})
            except Exception:
                pass

        self._notify_once(
            "_did_warn_accessibility",
            "Accessibility required",
            f"{self._app_bundle_name} をアクセシビリティで許可してください。",
        )
        return False

    def _ensure_input_monitoring_permission(self, prompt: bool) -> bool:
        try:
            granted = bool(CGPreflightListenEventAccess())
        except Exception:
            granted = True

        if granted:
            self._did_warn_input_monitoring = False
            return True

        if prompt:
            try:
                CGRequestListenEventAccess()
            except Exception:
                pass

        self._notify_once(
            "_did_warn_input_monitoring",
            "Input Monitoring required",
            f"{self._app_bundle_name} を入力監視で許可してください。",
        )
        return False

    def _ensure_microphone_permission(self, prompt: bool) -> bool:
        status = self._microphone_permission_status()
        if status is None:
            return True

        if status == AV_AUTH_AUTHORIZED:
            self._did_warn_microphone = False
            return True

        if status == AV_AUTH_NOT_DETERMINED and prompt:
            self._request_microphone_permission()

        self._notify_once(
            "_did_warn_microphone",
            "Microphone required",
            f"{self._app_bundle_name} をマイクで許可してください。",
        )
        return False

    def _level_percent(self, rms: float) -> int:
        level = int(round((max(rms, 0.0) / 0.12) * 100))
        return max(0, min(100, level))

    def _refresh_status_ui(self, _sender) -> None:
        self.device_status_item.title = f"Microphone: {self._current_device_label}"
        self.level_item.title = f"Input Level: {self._level_percent(self._current_rms)}%"
        self.threshold_item.title = f"Silence Threshold: {self._effective_silence_rms:.4f}"
        self._update_title()

    def _require_idle(self, action_label: str) -> bool:
        if self._is_recording:
            self._notify(self._app_name, "Busy", f"{action_label} は録音停止後に実行してください。")
            return False
        return True

    def _prompt(self, title: str, message: str, default_text: str = "") -> Optional[str]:
        response = rumps.Window(
            title=title,
            message=message,
            default_text=default_text,
            dimensions=(420, 120),
        ).run()
        if not response.clicked:
            return None
        return str(response.text).strip()

    def _parse_bool_text(self, value: str) -> bool:
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
        raise ValueError("1/0 または true/false で入力してください。")

    def _parse_non_negative_float(self, value: str, label: str) -> float:
        parsed = float(value)
        if parsed < 0:
            raise ValueError(f"{label} は 0 以上で入力してください。")
        return parsed

    def _parse_positive_float(self, value: str, label: str) -> float:
        parsed = float(value)
        if parsed <= 0:
            raise ValueError(f"{label} は 0 より大きい値で入力してください。")
        return parsed

    def _apply_runtime_config(self, restart_hotkey: bool = True) -> None:
        self._effective_silence_rms = float(cfg_value(self.cfg, "silence_rms"))
        if not as_bool(self.cfg.get("auto_paste"), True):
            self._last_pasted_text = ""
        self._refresh_device_label()
        if restart_hotkey:
            self._restart_hotkey()
        self._refresh_status_ui(None)

    def menu_noop(self, _sender):
        return None

    def menu_show_config_path(self, _sender):
        rumps.alert(title="Config Path", message=CONFIG_PATH)

    def menu_reload(self, _sender):
        if not self._require_idle("設定再読み込み"):
            return

        try:
            self.cfg = load_config()
            self._apply_runtime_config()
        except Exception as exc:
            self._notify(self._app_name, "Reload error", str(exc))
            return

        self._notify(self._app_name, "Config reloaded", f"hotkey={cfg_value(self.cfg, 'hotkey')}")

    def menu_quit(self, _sender):
        try:
            if self._hotkeys:
                self._hotkeys.stop()
        except Exception:
            pass

        try:
            self._status_timer.stop()
        except Exception:
            pass

        rumps.quit_application()

    def menu_replace_last(self, _sender):
        if self._is_recording:
            return
        if not as_bool(self.cfg.get("auto_paste"), True):
            self._notify(self._app_name, "Replace unavailable", "auto_paste を有効にしてください。")
            return
        if not self._last_pasted_text:
            self._notify(self._app_name, "Replace unavailable", "置換できる直前入力がありません。")
            return
        self.start_recording(replace_last=True)

    def menu_select_microphone(self, _sender):
        if not self._require_idle("マイク変更"):
            return

        devices = self._list_input_devices()
        if not devices:
            rumps.alert(title="Microphone", message="入力デバイスが見つかりません。")
            return

        current_name = str(self.cfg.get("input_device") or "")
        current_choice = "0"
        lines = ["0: system default"]

        for display_index, device in enumerate(devices, start=1):
            marker = ""
            if device["name"] == current_name:
                marker = " (current)"
                current_choice = str(display_index)
            lines.append(
                f"{display_index}: {device['name']} [{device['channels']}ch]{marker}"
            )

        message = "番号でマイクを選択してください。\n空欄は変更なし。\n\n" + "\n".join(lines)
        text = self._prompt("Select Microphone", message, current_choice)
        if text is None or not text:
            return

        if text == "0":
            self.cfg["input_device"] = None
        else:
            try:
                selected = devices[int(text) - 1]
            except Exception:
                rumps.alert(title="Microphone", message="有効な番号を入力してください。")
                return
            self.cfg["input_device"] = selected["name"]

        try:
            save_config(self.cfg)
            self._apply_runtime_config(restart_hotkey=False)
        except Exception as exc:
            self._notify(self._app_name, "Microphone error", str(exc))
            return
        self._notify(self._app_name, "Microphone updated", self._current_device_label)

    def menu_settings(self, _sender):
        if not self._require_idle("設定変更"):
            return

        draft = dict(self.cfg)
        previous_hotkey = self._registered_hotkey or str(cfg_value(self.cfg, "hotkey"))
        prompts = [
            ("hotkey", "Hotkey", "例: <f8>", str(cfg_value(draft, "hotkey"))),
            ("language", "Language", "例: ja / en", str(cfg_value(draft, "language"))),
            (
                "auto_paste",
                "Auto Paste",
                "1=貼り付け / 0=クリップボードのみ",
                "1" if as_bool(draft.get("auto_paste"), True) else "0",
            ),
            (
                "record_grace_sec",
                "Record Grace",
                "録音開始直後に無音判定しない秒数",
                str(cfg_value(draft, "record_grace_sec")),
            ),
            (
                "silence_rms",
                "Silence RMS",
                "基本の無音閾値",
                str(cfg_value(draft, "silence_rms")),
            ),
            (
                "silence_sec",
                "Silence Sec",
                "この秒数だけ無音が続いたら停止",
                str(cfg_value(draft, "silence_sec")),
            ),
            (
                "min_record_sec",
                "Min Record",
                "最低録音秒数",
                str(cfg_value(draft, "min_record_sec")),
            ),
            (
                "adaptive_silence",
                "Adaptive Silence",
                "1=有効 / 0=無効",
                "1" if as_bool(draft.get("adaptive_silence"), True) else "0",
            ),
            (
                "adaptive_multiplier",
                "Adaptive Multiplier",
                "周囲ノイズに掛ける倍率",
                str(cfg_value(draft, "adaptive_multiplier")),
            ),
            (
                "api_timeout_sec",
                "API Timeout",
                "Whisper API タイムアウト秒数",
                str(cfg_value(draft, "api_timeout_sec")),
            ),
        ]

        for key, title, message, default_text in prompts:
            text = self._prompt(title, f"{message}\n空欄は変更なし。", default_text)
            if text is None:
                return
            if not text:
                continue

            try:
                if key in {"hotkey", "language"}:
                    draft[key] = text
                elif key in {"auto_paste", "adaptive_silence"}:
                    draft[key] = self._parse_bool_text(text)
                elif key in {"record_grace_sec", "silence_rms"}:
                    draft[key] = self._parse_non_negative_float(text, title)
                else:
                    draft[key] = self._parse_positive_float(text, title)
            except ValueError as exc:
                rumps.alert(title=title, message=str(exc))
                return

        draft["hotkey"] = str(draft.get("hotkey") or DEFAULTS["hotkey"]).strip() or str(
            DEFAULTS["hotkey"]
        )
        draft["language"] = str(draft.get("language") or DEFAULTS["language"]).strip() or str(
            DEFAULTS["language"]
        )

        self.cfg = draft
        hotkey_changed = draft["hotkey"] != previous_hotkey
        try:
            save_config(self.cfg)
            self._apply_runtime_config(restart_hotkey=hotkey_changed)
        except Exception as exc:
            self._notify(self._app_name, "Settings error", str(exc))
            return
        self._notify(self._app_name, "Settings saved", "メニューから再調整できます。")

    def menu_edit_user_dictionary(self, _sender):
        if not self._require_idle("辞書編集"):
            return

        current = json.dumps(
            normalize_user_dictionary(self.cfg.get("user_dictionary")),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        message = (
            "JSON object で入力してください。\n"
            "例: {\"Open AI\":\"OpenAI\",\"マイク入力\":\"MicInput\"}\n"
            "空欄は変更なし。{} で全削除。"
        )
        text = self._prompt("User Dictionary", message, current)
        if text is None or not text:
            return

        try:
            parsed = json.loads(text)
        except Exception as exc:
            rumps.alert(title="User Dictionary", message=f"JSON エラー: {exc}")
            return

        normalized = normalize_user_dictionary(parsed)
        self.cfg["user_dictionary"] = normalized
        try:
            save_config(self.cfg)
        except Exception as exc:
            self._notify(self._app_name, "Dictionary error", str(exc))
            return
        self._notify(self._app_name, "Dictionary saved", f"{len(normalized)} 件")

    # ----- Device -----
    def _list_input_devices(self) -> List[Dict[str, Any]]:
        try:
            raw_devices = sd.query_devices()
        except Exception:
            return []

        devices: List[Dict[str, Any]] = []
        for index, info in enumerate(raw_devices):
            channels = int(info.get("max_input_channels") or 0)
            if channels <= 0:
                continue
            devices.append(
                {
                    "index": index,
                    "name": str(info.get("name") or f"Input {index}"),
                    "channels": channels,
                }
            )
        return devices

    def _default_input_device_name(self) -> str:
        devices = self._list_input_devices()
        if not devices:
            return "Unavailable"

        try:
            default_index = sd.default.device[0]
        except Exception:
            default_index = None

        if isinstance(default_index, int):
            for device in devices:
                if device["index"] == default_index:
                    return f"{device['name']} (default)"

        return f"{devices[0]['name']} (default)"

    def _selected_input_device_name(self) -> Optional[str]:
        selected_name = str(self.cfg.get("input_device") or "").strip()
        if not selected_name:
            return None

        for device in self._list_input_devices():
            if device["name"] == selected_name:
                return device["name"]
        return None

    def _refresh_device_label(self) -> None:
        selected_name = str(self.cfg.get("input_device") or "").strip()
        resolved_name = self._selected_input_device_name()
        if resolved_name:
            self._current_device_label = resolved_name
            return

        if selected_name:
            self._current_device_label = f"{selected_name} (missing)"
            return

        self._current_device_label = self._default_input_device_name()

    # ----- Hotkey -----
    def _restart_hotkey(self) -> None:
        try:
            if self._hotkeys:
                self._hotkeys.stop()
        except Exception:
            pass
        self._hotkeys = None
        self._registered_hotkey = ""
        self._start_hotkey()

    def _start_hotkey(self) -> None:
        hotkey_text = str(cfg_value(self.cfg, "hotkey"))

        def toggle():
            AppHelper.callAfter(self._toggle_from_hotkey)

        try:
            self._hotkeys = keyboard.GlobalHotKeys({hotkey_text: toggle})
            self._hotkeys.daemon = True
            self._hotkeys.start()
            self._registered_hotkey = hotkey_text
        except Exception as exc:
            self._notify(self._app_name, "Hotkey error", str(exc))

    def _toggle_from_hotkey(self) -> None:
        if self._is_recording:
            self.stop_recording()
        else:
            self.start_recording()

    # ----- Core -----
    def start_recording(self, replace_last: bool = False) -> None:
        if self._is_recording:
            return

        if not self._ensure_microphone_permission(prompt=True):
            return

        api_key = self.cfg.get("api_key")
        if not api_key:
            self._notify(
                self._app_name,
                "Missing api_key",
                "config.json または環境変数で設定してください。",
            )
            return

        self._frames = []
        self._silence_samples = 0
        self._total_samples = 0
        self._record_started_at = time.monotonic()
        self._current_rms = 0.0
        self._noise_floor_rms = []
        self._replace_next_result = replace_last
        self._effective_silence_rms = float(cfg_value(self.cfg, "silence_rms"))
        self._is_recording = True
        self._refresh_device_label()
        self._set_rec()

        sample_rate = int(cfg_value(self.cfg, "sample_rate"))
        channels = int(cfg_value(self.cfg, "channels"))
        record_grace_sec = float(cfg_value(self.cfg, "record_grace_sec"))
        silence_rms = float(cfg_value(self.cfg, "silence_rms"))
        silence_sec = float(cfg_value(self.cfg, "silence_sec"))
        min_record_sec = float(cfg_value(self.cfg, "min_record_sec"))
        adaptive_silence = as_bool(self.cfg.get("adaptive_silence"), True)
        adaptive_multiplier = float(cfg_value(self.cfg, "adaptive_multiplier"))

        silence_limit = int(sample_rate * silence_sec)
        min_samples = int(sample_rate * min_record_sec)
        selected_device = self._selected_input_device_name()

        def callback(indata, frames, *_):
            if not self._is_recording:
                return

            self._frames.append(indata.copy())
            self._total_samples += frames

            rms = float(np.sqrt(np.mean(indata.astype("float32") ** 2)))
            self._current_rms = rms

            if (time.monotonic() - self._record_started_at) < record_grace_sec:
                if adaptive_silence:
                    self._noise_floor_rms.append(rms)
                    baseline = float(np.median(np.asarray(self._noise_floor_rms, dtype="float32")))
                    self._effective_silence_rms = max(silence_rms, baseline * adaptive_multiplier)
                else:
                    self._effective_silence_rms = silence_rms
                self._silence_samples = 0
                return

            threshold = self._effective_silence_rms if adaptive_silence else silence_rms
            if rms < threshold:
                self._silence_samples += frames
            else:
                self._silence_samples = 0

            if self._total_samples >= min_samples and self._silence_samples >= silence_limit:
                threading.Thread(target=self.stop_recording, daemon=True).start()

        try:
            self._stream = sd.InputStream(
                samplerate=sample_rate,
                channels=channels,
                dtype="float32",
                callback=callback,
                device=selected_device,
            )
            self._stream.start()
        except Exception as exc:
            self._is_recording = False
            self._replace_next_result = False
            self._stream = None
            self._set_idle()
            self._notify(self._app_name, "Audio error", str(exc))

    def stop_recording(self) -> None:
        if not self._stop_lock.acquire(False):
            return

        try:
            if not self._is_recording:
                return

            replace_last = self._replace_next_result
            self._replace_next_result = False
            self._is_recording = False

            try:
                if self._stream:
                    self._stream.stop()
                    self._stream.close()
            finally:
                self._stream = None
                self._set_idle()

            if not self._frames:
                return

            audio = np.concatenate(self._frames, axis=0)

            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as temp_file:
                wav_path = temp_file.name

            try:
                sr = int(cfg_value(self.cfg, "sample_rate"))
                sf.write(wav_path, audio, sr, subtype="PCM_16")

                text = self._transcribe(wav_path)
                text = self._apply_user_dictionary(text)
                if not text:
                    self._notify(self._app_name, "No text", "文字起こし結果が空でした。")
                    return

                self._commit_text(text, replace_last=replace_last)
            except Exception as exc:
                self._notify(self._app_name, "Transcription error", str(exc))
            finally:
                try:
                    os.unlink(wav_path)
                except Exception:
                    pass
        finally:
            self._stop_lock.release()

    def _transcribe(self, wav_path: str) -> str:
        url = str(cfg_value(self.cfg, "whisper_url"))
        api_key = str(self.cfg.get("api_key") or "")
        language = str(cfg_value(self.cfg, "language"))
        timeout_sec = float(cfg_value(self.cfg, "api_timeout_sec"))
        headers = {"Authorization": api_key}

        with open(wav_path, "rb") as audio_file:
            response = requests.post(
                url,
                headers=headers,
                files={"file": ("audio.wav", audio_file, "audio/wav")},
                data={"model": "whisper-1", "language": language},
                timeout=timeout_sec,
            )

        if response.status_code >= 400:
            raise RuntimeError(f"HTTP {response.status_code}\n{response.text}")

        try:
            payload = response.json()
        except Exception as exc:
            raise RuntimeError(f"JSON decode error: {exc}") from exc

        return str(payload.get("text", "")).strip()

    def _apply_user_dictionary(self, text: str) -> str:
        adjusted = text
        for src, dst in normalize_user_dictionary(self.cfg.get("user_dictionary")).items():
            adjusted = adjusted.replace(src, dst)
        return adjusted.strip()

    def _copy_text(self, text: str) -> None:
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)

    def _paste_text(self, text: str) -> None:
        self._copy_text(text)
        if not AXIsProcessTrusted():
            self._notify_once(
                "_did_warn_accessibility",
                "Accessibility required",
                f"{self._app_bundle_name} にアクセシビリティ許可を付与してください。",
            )
            return
        self._did_warn_accessibility = False
        send_cmd_v()

    def _commit_text(self, text: str, replace_last: bool = False) -> None:
        auto_paste = as_bool(self.cfg.get("auto_paste"), True)

        if replace_last and not auto_paste:
            raise RuntimeError("replace_last は auto_paste 有効時のみ使えます。")

        if replace_last:
            send_cmd_z()
            time.sleep(0.05)

        if auto_paste:
            self._paste_text(text)
            self._last_pasted_text = text
            return

        self._copy_text(text)
        self._last_pasted_text = ""
        self._notify(self._app_name, "Copied", "クリップボードに転送しました。")


if __name__ == "__main__":
    DictationApp(load_config()).run()
