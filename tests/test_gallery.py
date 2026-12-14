"""Exercise the real gallery with a disabled browser and no personal data."""

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from src.graphics.duck import ALL_ANIMATIONS, get_durations
from src.ui import gallery, gallery_phone


def test_gallery_motion_desktop_and_missing_browser(monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(gallery_phone, "find_browser", lambda: None)
    widget = gallery.PaperduckGallery()
    widget.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    widget.show()
    app.processEvents()
    try:
        motion = widget.motion
        assert motion.timer.isActive()
        motion.play.click()
        for index, name in enumerate(ALL_ANIMATIONS):
            motion.choices.button(index).click()
            assert motion.stage.name == name
            motion.slider.setValue(motion.slider.maximum())
            assert motion.stage.frame == len(get_durations(name)) - 1
        motion.flip.click()
        assert motion.stage.mirrored and not motion.timer.isActive()
        motion.play.click()
        widget.tabs.setCurrentIndex(1)
        assert not motion.timer.isActive()
        page = widget.pages.currentWidget()
        for i in range(page.scene.count()):
            page.scene.setCurrentIndex(i)
            assert not page.preview.pixmap().isNull()
        page.scene.setCurrentIndex(0)
        compact = page.preview.pixmap().width()
        page.size_picker.setCurrentIndex(1)
        assert page.preview.pixmap().width() > compact
        widget.tabs.setCurrentIndex(2)
        assert "Edge" in widget.phone.preview.text()
    finally:
        widget.close()
        app.processEvents()


def test_phone_previews_offline_and_use_real_layout():
    for scene in gallery_phone.SCENES:
        sample = gallery_phone.phone_sample(scene, True)
        assert "default-src 'none'" in sample and "function recoverConnection()" not in sample
        assert "(prefers-color-scheme: dark)" not in sample
    chat = gallery_phone.phone_sample("Chat", False)
    assert "turn-usage" in chat and "DeepSeek Flash" in chat and "82% cached" in chat
    assert "Add three sightings" in gallery_phone.phone_sample("Approval", True)
