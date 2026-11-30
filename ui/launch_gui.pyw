# -*- coding: utf-8 -*-
"""无控制台窗口启动器。

双击 ``启动_Dot离线资源维护器.bat`` 时由 pythonw.exe 执行本文件，
控制台立即消失，只剩 GUI 窗口。启动期与回调期的异常统一写进
``logs/gui_error.log``，避免 pythonw 下出错毫无痕迹。
"""
from __future__ import annotations

import os
import runpy
import sys
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "core"
LOG_DIR = ROOT / "logs"
LOG_FILE = LOG_DIR / "gui_error.log"
ENTRY = ROOT / "ui" / "dot_maintainer.py"
_POPUP = {"shown": False}


def _log(text: str) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as stream:
            stream.write(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {text}\n")
    except Exception:
        pass


def _popup_once(title: str, detail: str) -> None:
    """One dialog per launch; pythonw has no console to fall back on."""
    if _POPUP["shown"]:
        return
    _POPUP["shown"] = True
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(title, detail, parent=root)
        root.destroy()
    except Exception:
        pass


def _install_hooks() -> None:
    import tkinter as tk
    from tkinter import messagebox

    original = messagebox.showerror

    def showerror(title=None, message=None, **kwargs):
        _log(f"messagebox.showerror: {title} | {message}")
        return original(title=title, message=message, **kwargs)

    messagebox.showerror = showerror

    def report_callback_exception(self, exc_type, exc_value, exc_tb):
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        _log("回调异常:\n" + text)
        _POPUP["shown"] = False
        _popup_once("操作出错", f"{exc_type.__name__}: {exc_value}\n\n详情见 logs/gui_error.log")

    tk.Tk.report_callback_exception = report_callback_exception


def main() -> int:
    if not ENTRY.is_file():
        _popup_once("启动失败", f"找不到主程序：\n{ENTRY}")
        return 1
    os.chdir(ROOT)
    # 引擎脚本都在 core/，先把它塞进 sys.path 再跑主程序。
    for entry in (str(CORE), str(ROOT)):
        if entry not in sys.path:
            sys.path.insert(0, entry)
    try:
        _install_hooks()
        runpy.run_path(str(ENTRY), run_name="__main__")
    except SystemExit:
        raise
    except Exception:
        text = traceback.format_exc()
        _log("启动失败:\n" + text)
        _popup_once("启动失败", f"{text.strip().splitlines()[-1]}\n\n详情见 logs/gui_error.log")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
