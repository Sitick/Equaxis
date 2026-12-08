"""Entry point for the installed Windows GUI launcher."""

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import threading


def main() -> int:
    directory = Path(os.environ["LOCALAPPDATA"]) / "Equaxis" / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    log_path = directory / "Equaxis.log"
    handler = RotatingFileHandler(log_path, maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(process)d %(levelname)s %(message)s"))
    logger = logging.getLogger(__name__)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

    def report_exception(kind, error, traceback):
        logger.error("Unhandled Python exception", exc_info=(kind, error, traceback))

    sys.excepthook = report_exception
    threading.excepthook = lambda args: report_exception(args.exc_type, args.exc_value, args.exc_traceback)

    windows = Path(os.environ["SystemRoot"])
    os.environ["PATH"] = os.pathsep.join(map(str, (windows / "System32", windows)))
    for variable in ("QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH", "PYQTGRAPH_QT_LIB"):
        os.environ.pop(variable, None)

    logger.info("Starting Equaxis with %s", sys.executable)
    try:
        from ctypes import WinDLL, WinError, get_last_error, windll
        from ctypes.wintypes import BOOL, HANDLE, LPCWSTR

        # Inno Setup waits for running instances to close before uninstalling.
        kernel = WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = (HANDLE, BOOL, LPCWSTR)
        kernel.CreateMutexW.restype = HANDLE
        if not kernel.CreateMutexW(None, False, "Equaxis.Equaxis.WindowsApp"):
            raise WinError(get_last_error())

        # Match the Start menu and desktop shortcuts to the window on the taskbar.
        windll.shell32.SetCurrentProcessExplicitAppUserModelID("Equaxis.Equaxis")
        from PySide6.QtCore import qInstallMessageHandler

        def log_qt_message(kind, context, message):
            logger.warning("Qt %s: %s", kind.name, message)

        previous_handler = qInstallMessageHandler(log_qt_message)
        try:
            from .__main__ import main as run_application

            return run_application()
        finally:
            qInstallMessageHandler(previous_handler)
    except SystemExit as error:
        code = int(error.code or 0)
        if code:
            logger.error("Invalid command line (exit code %d)", code)
        return code
    except Exception:
        logger.exception("Equaxis startup failed")
        # Qt itself may be the source of the startup failure.
        from ctypes import windll

        windll.user32.MessageBoxW(None, f"Не удалось запустить Equaxis.\n\nЖурнал: {log_path}", "Equaxis", 0x10)
        return 1
