import sys

from PySide6.QtCore import QLockFile
from PySide6.QtWidgets import QApplication, QMessageBox

from archive.config import ROOT

def main():
    if sys.platform == "win32":
        import truststore
        truststore.inject_into_ssl()
    from archive import chzzk_api
    from archive.browser_transport import BrowserTransport
    from archive.gui import Window

    ROOT.mkdir(parents=True, exist_ok=True)
    app = QApplication(sys.argv)
    app.setApplicationName("CHZZK Auto Archive")
    lock = QLockFile(str(ROOT / "app.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        QMessageBox.information(None, "CHZZK Auto Archive", "이미 실행 중입니다. 시스템 트레이를 확인하세요.")
        return 1
    app.setQuitOnLastWindowClosed(False)
    transport = BrowserTransport(app)
    chzzk_api.browser_transport = transport.get
    window = Window()
    window.show()
    return app.exec()

if __name__ == "__main__":
    raise SystemExit(main())
