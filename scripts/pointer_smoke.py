"""Windows-only local input test. Only click and type in this temporary editor."""
import ctypes
import subprocess
import sys
import threading
from ctypes import wintypes
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QLineEdit

from src.tools import computer


class Receiver(QLineEdit):
    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        if self.cursorPosition() == 6 and not self.hasSelectedText():
            print("caret ready", flush=True)


def switch_test():
    """Start in a disposable source window, then focus a separate editor process."""
    app = QApplication([])
    source = QLineEdit("unchanged")
    source.setWindowTitle("Paperduck switch test source")
    source.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
    source.move(app.primaryScreen().availableGeometry().center().x() - 100, 80)
    source.show()
    source.activateWindow()
    QTest.qWait(350)
    if computer.foreground_window() != int(source.winId()):
        raise SystemExit("Source did not gain foreground. No input sent.")
    with subprocess.Popen([sys.executable, __file__, "--receive"], stdout=subprocess.PIPE, text=True) as child:
        hwnd, x, y = map(int, child.stdout.readline().split())
        if computer.foreground_window() != int(source.winId()):
            raise SystemExit("Source lost focus before switch.")
        results = []
        worker = threading.Thread(target=lambda: results.append(computer.focus_window(hwnd=hwnd)), daemon=True)
        worker.start()
        while worker.is_alive():
            QTest.qWait(20)
        if not results or results[0].startswith("error"):
            raise SystemExit(f"Switch test failed: {results}")

        def focused(_=0):
            return child.poll() is None and computer.foreground_window() == hwnd and computer.point_in_window(hwnd, x, y)

        original = computer.cursor_pos()
        try:
            if not focused() or not computer.glide(x, y, hwnd, threading.Event()) or not focused():
                raise SystemExit("Receiver unavailable. No click sent.")
            computer.click(x, y, expected_window=hwnd)
            if child.stdout.readline().strip() != "caret ready" or not focused():
                raise SystemExit("Receiver did not confirm caret. No typing attempted.")
            count = computer.type_text("Suffix", guard=focused)
            if count != 6 or child.stdout.readline().strip() != "verified" or source.text() != "unchanged":
                raise SystemExit("Cross-process typing verification failed.")
            print("PASS switched windows, clicked and typed sampleSuffix in the other process only.")
        finally:
            if original and computer.cursor_pos() == (x, y) and focused():
                computer.restore_cursor_and_window(0, original)
    source.close()


def run():
    app = QApplication([])
    receive = "--receive" in sys.argv
    editor = Receiver("sample") if receive else QLineEdit("sample")
    editor.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, receive)
    editor.setWindowTitle("Paperduck temporary input test")
    editor.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
    editor.resize(420, 64)
    editor.move(app.primaryScreen().availableGeometry().center() - editor.rect().center())
    original = computer.cursor_pos()
    editor.show()
    if not receive:
        editor.raise_()
        editor.activateWindow()
    QTest.qWait(300)
    hwnd = int(editor.winId())
    user = ctypes.WinDLL("user32")
    user.WindowFromPoint.argtypes = [wintypes.POINT]
    user.WindowFromPoint.restype = wintypes.HWND
    user.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    rect = wintypes.RECT()
    if not user.GetWindowRect(hwnd, ctypes.byref(rect)):
        raise SystemExit("Could not locate the test window.")
    x, y = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2

    if receive:
        editor.setCursorPosition(0)
        print(hwnd, x, y, flush=True)

        def verify(text):
            if text == "sampleSuffix":
                print("verified", flush=True)
                QTimer.singleShot(200, app.quit)

        editor.textEdited.connect(verify)
        QTimer.singleShot(6000, app.quit)
        return app.exec()

    def focused(_=0):
        return computer.foreground_window() == hwnd and user.WindowFromPoint(wintypes.POINT(x, y)) == hwnd

    try:
        for _ in range(300 if "--wait-focus" in sys.argv else 0):
            if focused():
                break
            QTest.qWait(100)
        if not focused():
            raise SystemExit("Test editor is not in front. No input sent.")
        editor.deselect()
        editor.setCursorPosition(0)
        if not computer.glide(x, y, hwnd, threading.Event()) or not focused():
            raise SystemExit("Pointer interrupted or editor unavailable. No click sent.")
        computer.click(x, y, expected_window=hwnd)
        QTest.qWait(100)
        if editor.cursorPosition() != 6 or not focused():
            raise SystemExit("Click did not place the caret. No typing attempted.")
        count = computer.type_text("Suffix", guard=focused)
        QTest.qWait(150)
        if count != 6 or editor.text() != "sampleSuffix":
            raise SystemExit("Text verification failed.")
        print("PASS cursor glide and native click moved the caret and Windows typed sampleSuffix.")
    except OSError as exc:
        raise SystemExit(f"Native input unavailable: {exc}. Windows error {ctypes.get_last_error()}.") from None
    finally:
        if focused() and original and computer.cursor_pos() == (x, y):
            computer.restore_cursor_and_window(0, original)
        editor.close()


if __name__ == "__main__":
    if "--switch" in sys.argv:
        switch_test()
    else:
        run()
