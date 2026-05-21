#!/usr/bin/env python3
"""macOS menu bar monitor.

Display modes (cycle from the menu or with the global hotkey Cmd+.):
  - net : "{us-flag} {proxy-cumulative-bytes}"   e.g.  "🇺🇸 12MB"
          (running total of bytes received via proxy since this app started)
  - mem : "M used/total"
  - disk: "D used/total"
  - todos loaded from a Markdown file configured in menubar-monitor.json

Config lives at  ~/.config/menubar-monitor.json  (auto-created on first run).
"""

import http.client
import json
import os
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import psutil
import requests
import rumps

from AppKit import NSEvent, NSImage
from PyObjCTools.AppHelper import callAfter

from todo_items import MarkdownTodoSource, TodoItem

# NSCellImagePosition constants. Hard-coded because pyobjc's exposure of these
# enum names varies by version; the numeric values are stable Cocoa constants.
NS_NO_IMAGE = 0
NS_IMAGE_LEFT = 2   # icon left of title
NS_IMAGE_RIGHT = 3  # icon right of title

# NSEvent mask + modifier flags (also stable Cocoa constants).
NS_EVENT_MASK_KEY_DOWN = 1 << 10
NS_MOD_CAPSLOCK = 1 << 16
NS_MOD_SHIFT    = 1 << 17
NS_MOD_CONTROL  = 1 << 18
NS_MOD_OPTION   = 1 << 19
NS_MOD_COMMAND  = 1 << 20
# Modifiers we care about when comparing — ignore CapsLock and Fn etc.
_MOD_MATCH_MASK = NS_MOD_SHIFT | NS_MOD_CONTROL | NS_MOD_OPTION | NS_MOD_COMMAND


PROJECT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path.home() / ".config" / "menubar-monitor.json"

DEFAULT_CONFIG = {
    # Clash Verge controller. Two forms accepted:
    #   "unix:///tmp/verge/verge-mihomo.sock"  (Clash Verge Rev default IPC socket)
    #   "http://127.0.0.1:9097"                (only works if External Controller
    #                                           is enabled in Verge settings)
    "clash_controller": "unix:///tmp/verge/verge-mihomo.sock",
    "clash_secret": "",
    # How often we re-sample Clash + refresh the menu bar title (seconds).
    "poll_interval": 1.0,
    # On modern macOS, "/" is read-only; user data lives on the Data volume.
    "disk_path": "/System/Volumes/Data",
    # Flag SVG shown next to the cumulative PROXY download (now lives in the
    # project folder; override with an absolute path if you want a different one).
    "us_svg": str(PROJECT_DIR / "us.svg"),
    # Logo height in points. Width auto-scales to preserve 4:3.
    "logo_height": 14,
    # Global hotkey to cycle modes. Set to "" to disable.
    "cycle_hotkey": "cmd+.",
    # Optional Markdown file. Every unchecked task like "- [ ] task" becomes a
    # selectable menu/status-bar option and participates in hotkey cycling.
    "todo_md_path": "",
    # Logo shown next to the selected todo item.
    "todo_svg": str(PROJECT_DIR / "todo.svg"),
    # Keep the menu bar compact when a todo is selected.
    "todo_title_max_chars": 28,
}

MODE_LABELS = {"net": "网络 (Net)", "mem": "内存 (Mem)", "disk": "硬盘 (Disk)"}


@dataclass(frozen=True)
class DisplayOption:
    key: str
    label: str
    kind: str
    todo: Optional[TodoItem] = None


def load_config():
    """Load config, creating defaults on first run. Always returns a full dict."""
    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH) as f:
                user = json.load(f)
            merged = {**DEFAULT_CONFIG, **user}
            if any(key not in user for key in DEFAULT_CONFIG):
                try:
                    with open(CONFIG_PATH, "w") as f:
                        json.dump(merged, f, indent=2, ensure_ascii=False)
                except Exception:
                    pass
            return merged
        except Exception:
            return DEFAULT_CONFIG.copy()
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_PATH, "w") as f:
        json.dump(DEFAULT_CONFIG, f, indent=2, ensure_ascii=False)
    return DEFAULT_CONFIG.copy()


def fmt_size(b):
    """Compact byte/byte-rate formatter: '12MB', '120KB', '1.5GB'. No '/s'."""
    if b >= 1024 ** 3:
        return f"{b / 1024 ** 3:.1f}GB"
    if b >= 1024 ** 2:
        return f"{b / 1024 ** 2:.0f}MB"
    if b >= 1024:
        return f"{b / 1024:.0f}KB"
    return f"{int(b)}B"


def fmt_pair(used, total):
    gb = 1024 ** 3
    tb = 1024 ** 4
    if total >= tb:
        return f"{used / tb:.2f}/{total / tb:.2f}TB"
    return f"{used / gb:.1f}/{total / gb:.1f}GB"


def ellipsize(text, max_chars):
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    if max_chars <= 1:
        return text[:max_chars]
    return text[: max_chars - 1] + "…"


def _parse_hotkey(spec):
    """Parse 'cmd+shift+.' style strings into (modifier_mask, char).

    Returns None if spec is empty or unparseable. The char is the printable
    character that NSEvent.charactersIgnoringModifiers() will return for the
    expected key (e.g. '.', 'a', '/').
    """
    if not spec:
        return None
    tokens = [t.strip().lower() for t in spec.split("+") if t.strip()]
    if not tokens:
        return None
    mod_map = {
        "cmd": NS_MOD_COMMAND, "command": NS_MOD_COMMAND, "⌘": NS_MOD_COMMAND,
        "shift": NS_MOD_SHIFT, "⇧": NS_MOD_SHIFT,
        "ctrl": NS_MOD_CONTROL, "control": NS_MOD_CONTROL, "⌃": NS_MOD_CONTROL,
        "opt": NS_MOD_OPTION, "option": NS_MOD_OPTION, "alt": NS_MOD_OPTION, "⌥": NS_MOD_OPTION,
    }
    mods = 0
    char = None
    for tok in tokens:
        if tok in mod_map:
            mods |= mod_map[tok]
        else:
            char = tok
    if char is None or len(char) != 1:
        return None
    return (mods, char)


def load_flag_image(svg_path, height=14):
    """Load an SVG into an NSImage scaled to (height*4/3, height) preserving 4:3.

    Returns None if the file can't be loaded — caller should treat that as
    'no icon available' and fall back to text-only.
    """
    if not svg_path or not Path(svg_path).exists():
        return None
    img = NSImage.alloc().initWithContentsOfFile_(str(svg_path))
    if img is None:
        return None
    natural = img.size()
    if natural.height <= 0:
        return None
    scale = height / natural.height
    img.setSize_((natural.width * scale, height))
    img.setTemplate_(False)  # keep flag colors instead of recoloring for dark/light mode
    return img


class _UnixHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that talks to a UNIX domain socket instead of TCP."""

    def __init__(self, sock_path, timeout=2):
        super().__init__("localhost", timeout=timeout)
        self._sock_path = sock_path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._sock_path)
        self.sock = s


def fetch_json(controller, path, secret=None, timeout=2):
    """GET <controller><path> and parse JSON. Accepts http(s):// or unix:// URLs."""
    headers = {"Authorization": f"Bearer {secret}"} if secret else {}
    if controller.startswith("unix://"):
        sock_path = controller[len("unix://"):]
        conn = _UnixHTTPConnection(sock_path, timeout=timeout)
        try:
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            return json.loads(body)
        finally:
            conn.close()
    else:
        r = requests.get(controller.rstrip("/") + path, headers=headers, timeout=timeout)
        r.raise_for_status()
        return r.json()


class ClashPoller(threading.Thread):
    """Polls Clash /connections and tallies cumulative bytes via PROXY vs DIRECT.

    For each polled connection we compute the positive byte delta since last
    sample and add it to either the proxy or direct running total based on
    whether `chains[0] == "DIRECT"`.
    """

    def __init__(self, cfg):
        super().__init__(daemon=True)
        self.cfg = cfg
        self._prev_bytes = {}   # conn_id -> last seen download bytes
        self._proxy_total = 0   # cumulative proxy bytes since this app started
        self._direct_total = 0  # cumulative DIRECT bytes since this app started
        self._lock = threading.Lock()
        self._state = {
            "proxy_total_bytes": 0,
            "direct_total_bytes": 0,
            "err": None,
        }
        self._stop_evt = threading.Event()

    def _poll_once(self):
        try:
            data = fetch_json(
                self.cfg["clash_controller"],
                "/connections",
                secret=self.cfg.get("clash_secret") or None,
                timeout=2,
            )
        except Exception as e:
            with self._lock:
                self._state = {
                    "proxy_total_bytes": self._proxy_total,
                    "direct_total_bytes": self._direct_total,
                    "err": str(e),
                }
            return

        conns = data.get("connections") or []
        new_prev = {}
        have_prev = bool(self._prev_bytes)

        for c in conns:
            cid = c.get("id")
            dl = int(c.get("download", 0))
            new_prev[cid] = dl
            if not have_prev or cid not in self._prev_bytes:
                continue
            delta = dl - self._prev_bytes[cid]
            if delta <= 0:
                continue
            chains = c.get("chains") or []
            if chains and chains[0] == "DIRECT":
                self._direct_total += delta
            else:
                self._proxy_total += delta

        with self._lock:
            self._state = {
                "proxy_total_bytes": self._proxy_total,
                "direct_total_bytes": self._direct_total,
                "err": None,
            }
        self._prev_bytes = new_prev

    def run(self):
        while not self._stop_evt.is_set():
            self._poll_once()
            self._stop_evt.wait(self.cfg["poll_interval"])

    def stop(self):
        self._stop_evt.set()

    def snapshot(self):
        with self._lock:
            return dict(self._state)


class MonitorApp(rumps.App):
    def __init__(self, cfg):
        # title="" so rumps doesn't draw anything before our first _tick fills it in.
        super().__init__("MM", title="", quit_button=None)
        self.cfg = cfg
        self.todo_source = MarkdownTodoSource(cfg.get("todo_md_path"))
        self.mode_options = []
        self.menu_mode_items = {}
        self.todo_menu_status = None
        self.mode_idx = 0

        self._us_img = load_flag_image(cfg.get("us_svg"), height=cfg.get("logo_height", 14))
        self._todo_img = load_flag_image(cfg.get("todo_svg"), height=cfg.get("logo_height", 14))

        self.poller = ClashPoller(cfg)
        self.poller.start()
        # Defer hotkey install until the Cocoa run loop is up — calling
        # NSEvent.addGlobalMonitor… before NSApplication.sharedApplication() is
        # initialised can leave Cocoa in a half-set-up state that breaks the
        # status item's click → menu binding.
        self._hotkey_monitor = None
        callAfter(self._install_hotkey, cfg.get("cycle_hotkey", ""))

        self.cycle_item = rumps.MenuItem("", callback=self._on_cycle)
        self.info_item = rumps.MenuItem("", callback=None)
        self.open_cfg_item = rumps.MenuItem("打开配置文件…", callback=self._open_config)
        self.reload_item = rumps.MenuItem("重新加载配置", callback=self._reload_config)
        self.quit_item = rumps.MenuItem("退出", callback=self._quit)

        self._refresh_mode_options(force_todos=True)
        self._rebuild_menu()
        self._refresh_menu_state()

        self._timer = rumps.Timer(self._tick, self.cfg["poll_interval"])
        self._timer.start()

    @property
    def mode(self):
        if not self.mode_options:
            self._refresh_mode_options(force_todos=True)
        return self.mode_options[self.mode_idx]

    def _set_mode(self, key):
        keys = [option.key for option in self.mode_options]
        if key not in keys:
            return
        self.mode_idx = keys.index(key)
        self._refresh_menu_state()
        self._tick()

    def _on_cycle(self, _=None):
        self._refresh_mode_options()
        self.mode_idx = (self.mode_idx + 1) % len(self.mode_options)
        self._refresh_menu_state()
        self._tick()

    def _refresh_mode_options(self, force_todos=False):
        current_key = self.mode_options[self.mode_idx].key if self.mode_options else None
        todo_items = self.todo_source.items(force=force_todos)
        options = [
            DisplayOption("net", MODE_LABELS["net"], "net"),
            DisplayOption("mem", MODE_LABELS["mem"], "mem"),
            DisplayOption("disk", MODE_LABELS["disk"], "disk"),
        ]
        options.extend(
            DisplayOption(todo.key, f"待办 {todo.index + 1}: {todo.text}", "todo", todo)
            for todo in todo_items
        )

        old_keys = [option.key for option in self.mode_options]
        new_keys = [option.key for option in options]
        todo_status = None
        if self.cfg.get("todo_md_path") and not todo_items:
            todo_status = f"err:{self.todo_source.err}" if self.todo_source.err else "empty"
        status_changed = todo_status != self.todo_menu_status
        self.todo_menu_status = todo_status
        changed = old_keys != new_keys or status_changed
        self.mode_options = options

        if current_key in new_keys:
            self.mode_idx = new_keys.index(current_key)
        else:
            self.mode_idx = min(self.mode_idx, len(self.mode_options) - 1)

        if changed and self.menu_mode_items:
            self._rebuild_menu()
        return changed

    def _rebuild_menu(self):
        self.menu_mode_items = {}
        mode_menu = []
        for option in self.mode_options:
            item = rumps.MenuItem(
                option.label,
                callback=lambda _, key=option.key: self._set_mode(key),
            )
            self.menu_mode_items[option.key] = item
            mode_menu.append(item)

        todo_path = self.cfg.get("todo_md_path")
        if todo_path and not any(option.kind == "todo" for option in self.mode_options):
            err = self.todo_source.err
            title = f"待办读取失败: {err[:50]}" if err else "没有未完成待办"
            mode_menu.append(rumps.MenuItem(title, callback=None))

        self.menu.clear()
        self.menu = [
            self.cycle_item,
            None,
            *mode_menu,
            None,
            self.info_item,
            None,
            self.open_cfg_item,
            self.reload_item,
            self.quit_item,
        ]
        self._refresh_menu_state()

    def _refresh_menu_state(self):
        current = self.mode
        for key, item in self.menu_mode_items.items():
            item.state = 1 if current.key == key else 0
        nxt = self.mode_options[(self.mode_idx + 1) % len(self.mode_options)]
        hk = self.cfg.get("cycle_hotkey") or ""
        suffix = f"   [{hk}]" if hk else ""
        self.cycle_item.title = f"⟳ 切换到 {nxt.label}{suffix}"

    def _open_config(self, _):
        os.system(f"open {str(CONFIG_PATH)!r}")

    def _reload_config(self, _):
        self.cfg = load_config()
        self.poller.stop()
        self.poller = ClashPoller(self.cfg)
        self.poller.start()
        self.todo_source = MarkdownTodoSource(self.cfg.get("todo_md_path"))
        # Rebind hotkey in case the spec changed.
        if getattr(self, "_hotkey_monitor", None) is not None:
            try:
                NSEvent.removeMonitor_(self._hotkey_monitor)
            except Exception:
                pass
            self._hotkey_monitor = None
        self._install_hotkey(self.cfg.get("cycle_hotkey", ""))
        self._us_img = load_flag_image(self.cfg.get("us_svg"), height=self.cfg.get("logo_height", 14))
        self._todo_img = load_flag_image(self.cfg.get("todo_svg"), height=self.cfg.get("logo_height", 14))
        self._refresh_mode_options(force_todos=True)
        self._rebuild_menu()
        self._refresh_menu_state()
        try:
            rumps.notification("Menubar Monitor", "配置已重新加载", "")
        except Exception:
            pass

    def _quit(self, _):
        self.poller.stop()
        if getattr(self, "_hotkey_monitor", None) is not None:
            try:
                NSEvent.removeMonitor_(self._hotkey_monitor)
            except Exception:
                pass
            self._hotkey_monitor = None
        rumps.quit_application()

    def _apply_display(self, title, ns_image=None, image_position=NS_IMAGE_LEFT):
        """Push title + (optional) icon to the NSStatusItem, bypassing rumps' icon resizer.

        Safe to call before the Cocoa app delegate has finished initialising — it
        just stashes values that rumps' initializeStatusBar() will read.
        """
        # Stash for rumps' first-render path.
        self._title = title or ""
        self._icon_nsimage = ns_image
        self._icon = "x" if ns_image is not None else None

        nsapp = getattr(self, "_nsapp", None)
        if nsapp is None:
            return
        try:
            si = nsapp.nsstatusitem
        except AttributeError:
            return
        si.setTitle_(title or "")
        si.setImage_(ns_image)
        btn = si.button()
        if btn is not None:
            btn.setImagePosition_(image_position if ns_image is not None else NS_NO_IMAGE)
        # Don't let rumps fall back to "MM" if both title and image are empty.
        if not (si.title() or si.image()):
            si.setTitle_(" ")

    def _tick(self, _=None):
        self._refresh_mode_options()
        m = self.mode
        if m.kind == "net":
            title, img, pos, info = self._compute_net_display()
            self._apply_display(title, img, pos)
            self.info_item.title = info
        elif m.kind == "mem":
            vm = psutil.virtual_memory()
            self._apply_display(f"M {fmt_pair(vm.used, vm.total)}", None, NS_NO_IMAGE)
            self.info_item.title = f"内存 {vm.percent:.0f}% used"
        elif m.kind == "disk":
            du = self._disk_usage()
            self._apply_display(f"D {fmt_pair(du.used, du.total)}", None, NS_NO_IMAGE)
            self.info_item.title = f"硬盘 {du.percent:.0f}% used"
        else:
            self._apply_todo_display(m.todo)

    def _compute_net_display(self):
        """Return (title, ns_image, image_position, info_line) for Net mode."""
        st = self.poller.snapshot()
        if st.get("err"):
            return ("⚠", None, NS_NO_IMAGE, f"Clash API 错误: {st['err'][:60]}")
        title = fmt_size(st["proxy_total_bytes"])
        info = (
            f"PROXY 累计: {fmt_size(st['proxy_total_bytes'])}   "
            f"DIRECT 累计: {fmt_size(st['direct_total_bytes'])}"
        )
        return (title, self._us_img, NS_IMAGE_LEFT, info)

    def _apply_todo_display(self, todo):
        try:
            title_max = int(self.cfg.get("todo_title_max_chars") or 28)
        except (TypeError, ValueError):
            title_max = 28
        title = ellipsize(todo.text, title_max)
        self._apply_display(title, self._todo_img, NS_IMAGE_LEFT)
        self.info_item.title = f"待办: {todo.text}"

    def _install_hotkey(self, spec):
        """Wire up a global NSEvent monitor for the cycle-mode hotkey (e.g. 'cmd+.').

        Called via callAfter() from __init__, so this runs once the Cocoa run
        loop is active — guaranteeing NSApp is fully initialised before we
        register the monitor. Any failure here must not break the rest of the
        app, so we swallow exceptions and just leave the hotkey unbound.
        """
        parsed = _parse_hotkey(spec)
        if parsed is None:
            return
        wanted_mods, wanted_char = parsed

        def handler(event):
            try:
                mods = event.modifierFlags() & _MOD_MATCH_MASK
                if mods != wanted_mods:
                    return
                chars = event.charactersIgnoringModifiers()
                if chars and chars == wanted_char:
                    callAfter(self._on_cycle)
            except Exception:
                pass

        try:
            self._hotkey_monitor = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
                NS_EVENT_MASK_KEY_DOWN, handler
            )
        except Exception as e:
            print(f"[menubar-monitor] hotkey install failed: {e!r}", flush=True)
            self._hotkey_monitor = None

    def _disk_usage(self):
        path = self.cfg.get("disk_path") or "/"
        try:
            return psutil.disk_usage(path)
        except Exception:
            return psutil.disk_usage("/")


def main():
    cfg = load_config()
    MonitorApp(cfg).run()


if __name__ == "__main__":
    main()
