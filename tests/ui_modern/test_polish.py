from dataclasses import replace

from PySide6.QtGui import QGuiApplication, QCursor
from PySide6.QtWidgets import QWidget
from qfluentwidgets import Theme, setTheme

from app_core import events
from app_core.models import SlotInfo
from ui_modern.main_window import MainWindow
from ui_modern.widgets.common import SettingRow, ExpandSettingRow
from conftest import FakeCore


def test_empty_state_transitions_keep_cards(window, pump):
    w, core = window
    page = w.devices
    cards = dict(page.cards)
    core.bus.publish(events.CONTROLLERS_CHANGED, tuple(SlotInfo(i, i+1) for i in range(4)))
    pump()
    assert page.controller_stack.currentWidget() is page.empty
    assert page.connection_route.text() == core.status.connection_route
    assert 0 < page.pair_image.height() < page.empty.height() and page.pair_image.width() > 400
    assert not page.pair_image.pixmap.isNull()
    core.bus.publish(events.CONTROLLERS_CHANGED, core.slots[:1])
    pump()
    assert page.controller_stack.currentWidget() is page.card_panel
    assert page.cards == cards
    assert page.cards[1].model.text()
    assert not page.cards[2].model.text()
    assert len({card.height() for card in cards.values()}) == 1
    assert page.cards[0].battery.isVisible()
    assert page.cards[0].transport.text() == 'Bluetooth'


def test_inline_warning_and_gyro_copy(window, pump):
    w, core = window
    page = w.devices
    page.apply_driver(replace(core.driver_state, needs_attention=True))
    pump()
    assert page.attention.isVisible()
    assert page.attention.titleLabel.isVisible()
    assert page.attention.titleLabel.text() == "WinUHid driver isn't installed"
    assert 'unavailable' in page.attention.contentLabel.text()
    assert page.driver_action.text() == 'Install'
    page.apply_driver(replace(core.driver_state, needs_attention=True, action_kind='repair'))
    assert page.driver_action.text() == 'Repair'
    page.apply_driver(core.driver_state)
    assert not page.attention.isVisible()
    assert page.gyro_row.titleLabel.text() == 'Calibrate gyro'
    assert page.gyro_status.text() == 'Place controllers on a flat surface and keep them still'
    assert page.gyro_button.text() == 'Calibrate'


def test_setting_row_alignment_and_disclosure(app, pump):
    control = QWidget(); control.setFixedSize(100, 30)
    row = SettingRow('Title', 'Two-line setting', control)
    row.resize(600, 64); row.show(); pump()
    assert abs(control.geometry().center().y() - row.rect().center().y()) <= 1
    assert row.contentLabel.text() == "Two-line setting"
    row.close()
    disclosure = ExpandSettingRow('Advanced')
    content = QWidget(); disclosure.add_body_widget(content)
    assert not disclosure.isExpand
    disclosure.setExpand(True)
    assert disclosure.isExpand
    disclosure.setExpand(False)
    assert not disclosure.isExpand
    assert disclosure.viewLayout.itemAt(0).widget() is content
    disclosure.deleteLater()


def test_window_placement_and_hidden_persistence(app, pump, isolated_preferences, monkeypatch):
    prefs = isolated_preferences
    screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
    w = MainWindow(FakeCore())
    assert (w.geometry().center() - screen.availableGeometry().center()).manhattanLength() <= 2
    assert not w.windowIcon().isNull()
    assert w.titleBar.iconLabel.width() == 16
    w.show(); pump(); w.save_placement()
    saved = prefs.value('geometry')
    assert saved is not None
    w.hide(); w.move(99999, 99999); w.save_placement()
    assert prefs.value('geometry') == saved
    # qframelesswindow calls Win32 on state changes; offscreen has no HWND.
    w.show(); pump()
    with monkeypatch.context() as patch:
        patch.setattr(w, "isMinimized", lambda: True)
        w.save_placement()
    assert prefs.value('geometry') == saved
    w.hide(); w.move(99999, 99999)
    prefs.setValue('geometry', w.saveGeometry())
    restored = MainWindow(FakeCore())
    assert any(restored.frameGeometry().intersects(s.availableGeometry()) for s in QGuiApplication.screens())
    for window in (w, restored):
        window.bridge.close(); window.hide(); window.deleteLater()
    pump()


def test_theme_art_and_real_options(window, pump):
    w, core = window
    assert dict(core.driver_state.mode_options) == {
        'WinUHid': ('Xbox One', 'PS4', 'PS5'),
        'ViGEmBus': ('Xbox360', 'PS4'),
        'USBIP': ('Switch1', 'Switch2', 'PS5'),
    }
    for theme in (Theme.DARK, Theme.LIGHT):
        setTheme(theme); pump()
        assert not w.devices.pair_image.pixmap.isNull()
        assert not w.devices.cards[0].illustration.pixmap.isNull()
    w.devices.apply_slots((replace(core.slots[0], controllers=(replace(core.slots[0].controllers[0], battery_level=None),)),))
    assert w.devices.cards[0].battery.levels == (None,)


def test_fluent_accent_validation_and_unfocused_wheel_guard(app, pump):
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from qfluentwidgets import Slider
    from ui_modern import theme
    from ui_modern.app import NativeWheelScrolling

    assert not theme._usable_accent("#000000")
    assert not theme._usable_accent("#ffffff")
    assert not theme._usable_accent("#333333")
    assert theme._usable_accent("#0067C0")
    assert theme._usable_accent("#57768c")

    guard = NativeWheelScrolling()
    app.installEventFilter(guard)
    slider = Slider(Qt.Horizontal)
    slider.setRange(0, 10)
    slider.setValue(5)
    slider.show()
    pump()
    try:
        slider.clearFocus()
        event = QWheelEvent(QPointF(10, 10), QPointF(10, 10), QPoint(), QPoint(0, 120),
                            Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        app.sendEvent(slider, event)
        assert slider.value() == 5
    finally:
        app.removeEventFilter(guard)
        slider.close()


def test_fluent_navigation_and_tray_caption_sync(window, pump):
    from qfluentwidgets import NavigationDisplayMode
    w, _ = window
    assert w.navigationInterface.panel.displayMode == NavigationDisplayMode.EXPAND
    assert not w.navigationInterface.panel.isCollapsed()
    assert w.navigationInterface.panel.returnButton.isHidden()
    w.settings.close_behavior.setCurrentIndex(w.settings.close_behavior.findData("Hide to tray"))
    pump()
    assert "system tray" in w.settings.tray_row.captionLabel.text()
    w.settings.close_behavior.setCurrentIndex(w.settings.close_behavior.findData("Quit"))
    pump()
    assert "quits" in w.settings.tray_row.captionLabel.text()


def test_merge_target_card_click_triggers_merge(app, pump):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from app_core.models import ControllerInfo, SlotInfo
    from ui_modern.widgets.player_card import PlayerCard, CARD_HEIGHT

    calls = []
    card = PlayerCard(lambda *args: calls.append(args))
    card.resize(230, CARD_HEIGHT)
    slot = SlotInfo(1, 2, controllers=(ControllerInfo("joycon_right", "Joy-Con R", "b", "ble"),),
                    is_empty=False, slot_token=(1, 13), merge_available=True,
                    pending_merge_index=0, merge_target=True)
    card.update_snapshot(slot)
    card.show(); pump()
    QTest.mouseClick(card, Qt.LeftButton)
    assert calls == [("merge_select", (1, 13))]
    card.hide(); card.deleteLater()
