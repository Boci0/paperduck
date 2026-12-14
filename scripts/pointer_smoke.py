"""Windows-only local input test. Only click and type in this temporary editor."""
import ctypes
import sys
import threading
from ctypes import wintypes
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QLineEdit

from src.tools import computer


def run():
    app = QApplication([])
    editor = QLineEdit("sample")
    editor.setWindowTitle("Paperduck temporary input test")
    editor.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
    editor.resize(420, 64)
    editor.move(app.primaryScreen().availableGeometry().center() - editor.rect().center())
    original = computer.cursor_pos()
    editor.show()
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
        computer.click(x, y)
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
    run()
