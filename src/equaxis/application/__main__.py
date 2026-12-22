"""Desktop entry point; the editor demo retains its independent entry point."""

import argparse
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


def main() -> int:
    arguments = argparse.ArgumentParser(prog="equaxis", description="Расчётные документы Equaxis")
    arguments.add_argument("document", nargs="?", help="путь к документу Equaxis")
    # Qt may round-trip QApplication.arguments() through the Windows code page.
    path = arguments.parse_args(sys.argv[1:]).document

    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication
    from equaxis.qt_dialogs import install_dialog_translations
    from .main_window import MainWindow

    application = QApplication(sys.argv[:1])
    install_dialog_translations(application)
    application.setApplicationName("Equaxis")
    application.setOrganizationName("Equaxis")
    application.setApplicationDisplayName("Equaxis")
    application.setWindowIcon(QIcon(str(Path(__file__).parents[1] / "resources" / "Equaxis.ico")))
    try:
        application.setApplicationVersion(version("equaxis"))
    except PackageNotFoundError:
        pass
    window = MainWindow()
    window.show()
    if path:
        QTimer.singleShot(0, window, lambda: window.files.open(path, finished=window.files.recovery.offer))
    else:
        QTimer.singleShot(0, window, window.files.recovery.offer)
    QTimer.singleShot(1000, window, window.updates.check_on_startup)
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())
