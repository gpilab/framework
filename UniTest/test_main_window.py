import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import psutil

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from gpi import QtCore, QtGui, QtWidgets
from gpi.launch import _configure_wslg_platform
from gpi.mainWindow import MainCanvas
from gpi.node import Node
from gpi.widgets import GPIFileDialog
from gpi.window_geometry import place_initial_window


class CloseConfirmationWindow(MainCanvas):
    def __init__(self):
        QtWidgets.QMainWindow.__init__(self)
        self.already_closed = False
        self._restart_in_progress = False
        self._cleanup_temp_on_exit = False


class TestCloseConfirmation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.window = CloseConfirmationWindow()
        self.addCleanup(self.window.deleteLater)
        self.addCleanup(self.window.hide)

    def answer_dialog(self, answer, *, uncheck_cleanup=False):
        self.observed = {}

        def respond():
            dialog = self.app.activeModalWidget()
            self.observed['is_message_box'] = isinstance(dialog, QtWidgets.QMessageBox)
            self.observed['parent_visible'] = self.window.isVisible()
            self.observed['parent_minimized'] = self.window.isMinimized()
            self.observed['parent_maximized'] = self.window.isMaximized()
            if isinstance(dialog, QtWidgets.QMessageBox):
                self.observed['dialog_visible'] = dialog.isVisible()
                self.observed['default_no'] = dialog.defaultButton() == dialog.button(QtWidgets.QMessageBox.No)
                checkbox = dialog.checkBox()
                if checkbox is not None:
                    self.observed['cleanup_checked'] = checkbox.isChecked()
                    if uncheck_cleanup:
                        checkbox.setChecked(False)
                dialog.button(answer).click()

        QtCore.QTimer.singleShot(0, respond)

    def test_minimized_window_restored_before_confirmation(self):
        self.window.showMinimized()
        self.app.processEvents()
        self.assertTrue(self.window.isMinimized())
        self.window.raise_ = Mock(wraps=self.window.raise_)
        self.window.activateWindow = Mock(wraps=self.window.activateWindow)
        self.answer_dialog(QtWidgets.QMessageBox.No)
        self.assertFalse(self.window.quitConfirmed())
        self.assertTrue(self.observed['is_message_box'])
        self.assertTrue(self.observed['parent_visible'])
        self.assertFalse(self.observed['parent_minimized'])
        self.assertTrue(self.observed['dialog_visible'])
        self.assertTrue(self.observed['default_no'])
        self.window.raise_.assert_called_once()
        self.window.activateWindow.assert_called_once()
        self.assertFalse(self.window.already_closed)

    def test_maximized_state_preserved_when_restoring(self):
        self.window.showMaximized()
        self.app.processEvents()
        self.window.showMinimized()
        self.app.processEvents()
        self.answer_dialog(QtWidgets.QMessageBox.No)
        self.assertFalse(self.window.quitConfirmed())
        self.assertFalse(self.observed['parent_minimized'])
        self.assertTrue(self.observed['parent_maximized'])

    def test_yes_confirms_quit(self):
        self.answer_dialog(QtWidgets.QMessageBox.Yes)
        self.assertTrue(self.window.quitConfirmed())
        self.assertTrue(self.window.already_closed)

    def test_no_cancels_close_event(self):
        self.window.showMinimized()
        self.app.processEvents()
        self.answer_dialog(QtWidgets.QMessageBox.No)
        event = QtGui.QCloseEvent()
        self.window.closeEvent(event)
        self.assertFalse(event.isAccepted())
        self.assertTrue(self.window.isVisible())
        self.assertFalse(self.window.isMinimized())
        self.assertFalse(self.window.already_closed)

    def close_with_temp_cleanup(self, answer=None, *, uncheck_cleanup=False):
        self.window.tabs = QtWidgets.QTabWidget()
        self.addCleanup(self.window.tabs.deleteLater)
        self.window.consoleWdg = None
        self.window._stop_native_output_capture = Mock()
        self.window._executor_prewarm_thread = Mock()
        event = QtGui.QCloseEvent()
        if answer is not None:
            self.answer_dialog(answer, uncheck_cleanup=uncheck_cleanup)
        with patch('gpi.functor._shutdown_executor') as stop_workers, \
                patch.object(self.window, '_schedule_temp_file_cleanup') as schedule, \
                patch.object(QtWidgets.QMessageBox, 'question',
                             return_value=QtWidgets.QMessageBox.No) as extra_question:
            self.window.closeEvent(event)
        extra_question.assert_not_called()
        if answer == QtWidgets.QMessageBox.No:
            self.assertFalse(event.isAccepted())
            stop_workers.assert_not_called()
        else:
            self.assertTrue(event.isAccepted())
            stop_workers.assert_called_once()
        return schedule

    def test_quit_with_cleanup_schedules_cleanup(self):
        schedule = self.close_with_temp_cleanup(QtWidgets.QMessageBox.Yes)
        self.assertTrue(self.observed['cleanup_checked'])
        schedule.assert_called_once()

    def test_quit_without_cleanup_does_not_schedule_cleanup(self):
        self.close_with_temp_cleanup(
            QtWidgets.QMessageBox.Yes, uncheck_cleanup=True).assert_not_called()

    def test_cancel_quit_with_cleanup_checked_does_not_schedule_cleanup(self):
        self.close_with_temp_cleanup(QtWidgets.QMessageBox.No).assert_not_called()

    def test_restart_does_not_schedule_cleanup(self):
        self.window._restart_in_progress = True
        self.close_with_temp_cleanup().assert_not_called()


class TestTempCleanup(unittest.TestCase):
    def test_cleanup_waits_for_process_to_release_mapped_file(self):
        helper = Path(__file__).resolve().parents[1] / 'gpi' / 'temp_cleanup.py'
        holder_code = (
            'import mmap, sys\n'
            'with open(sys.argv[1], "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ):\n'
            '    print("ready", flush=True)\n'
            '    sys.stdin.readline()\n'
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / 'scratch'
            folder.mkdir()
            locked = folder / 'mapped'
            locked.write_bytes(b'data')
            nested = folder / 'subdir' / 'keep'
            nested.parent.mkdir()
            nested.touch()
            log_path = root / 'cleanup.log'
            with subprocess.Popen([sys.executable, '-c', holder_code, str(locked)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as holder:
                try:
                    self.assertEqual(holder.stdout.readline().strip(), 'ready')
                    started = psutil.Process(holder.pid).create_time()
                    with subprocess.Popen([sys.executable, str(helper), str(holder.pid),
                                           str(started), str(folder), str(log_path)]) as cleanup:
                        try:
                            with self.assertRaises(subprocess.TimeoutExpired):
                                cleanup.wait(timeout=1)
                            self.assertTrue(locked.is_file())
                            holder.communicate(input='\n', timeout=10)
                            self.assertEqual(cleanup.wait(timeout=10), 0)
                        finally:
                            if cleanup.poll() is None:
                                cleanup.kill()
                finally:
                    if holder.poll() is None:
                        holder.kill()
            self.assertFalse(locked.exists())
            self.assertTrue(nested.is_file())
            self.assertFalse(log_path.exists())


class TestNodeMenu(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.window = QtWidgets.QScrollArea()
        self.widget = QtWidgets.QWidget()
        self.window.setWidget(self.widget)
        self.node = SimpleNamespace(_nodeIF_scrollArea=self.window,
                                    _nodeIF=self.widget, _menuHasRaised=False,
                                    _menuPositioned=False, graph=self.widget)
        self.addCleanup(self.window.deleteLater)
        self.addCleanup(self.window.hide)
        titlebar = patch('gpi.theme.win32_set_dark_titlebar')
        titlebar.start()
        self.addCleanup(titlebar.stop)
        self.window.raise_ = Mock(wraps=self.window.raise_)
        self.window.activateWindow = Mock(wraps=self.window.activateWindow)

    def reopen_menu(self):
        Node.menu(self.node)
        self.app.processEvents()
        self.assertTrue(self.window.isVisible())
        self.assertFalse(self.window.isMinimized())
        self.window.raise_.assert_called_once()
        self.window.activateWindow.assert_called_once()

    def test_minimized_menu_is_restored(self):
        self.window.showMinimized()
        self.app.processEvents()
        self.assertTrue(self.window.isMinimized())
        self.reopen_menu()

    def test_closed_minimized_menu_is_restored(self):
        self.window.showMinimized()
        self.app.processEvents()
        self.window.close()
        self.assertFalse(self.window.isVisible())
        self.reopen_menu()

    def test_maximized_state_is_preserved(self):
        self.node._menuHasRaised = True
        self.window.showMaximized()
        self.app.processEvents()
        self.window.showMinimized()
        self.app.processEvents()
        self.reopen_menu()
        self.assertTrue(self.window.isMaximized())

    def test_closed_menu_is_shown(self):
        self.window.show()
        self.window.close()
        self.reopen_menu()

    def test_initial_menu_position_is_not_reset_after_closing(self):
        with patch('gpi.window_geometry.place_initial_window') as place:
            Node.menu(self.node)
            self.window.close()
            self.node._menuHasRaised = False
            Node.menu(self.node)
        place.assert_called_once_with(self.window, self.node.graph)


class TestWSLWindowPlacement(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.window = QtWidgets.QLabel('GPI window')
        self.window.setMinimumSize(100, 100)
        self.addCleanup(self.window.deleteLater)
        self.screen_rect = QtCore.QRect(-1920, 293, 1920, 1200)
        screen = SimpleNamespace(availableGeometry=lambda: self.screen_rect)
        self.reference = SimpleNamespace(window=lambda: SimpleNamespace(screen=lambda: screen))

    def test_initial_window_fits_nonzero_screen_origin(self):
        with patch.dict(os.environ, {'WSL_DISTRO_NAME': 'Ubuntu', 'WAYLAND_DISPLAY': 'wayland-0'}):
            place_initial_window(self.window, self.reference)
        geometry = self.window.geometry()
        self.assertTrue(self.screen_rect.contains(geometry))
        self.assertGreaterEqual(geometry.top(), self.screen_rect.top() + 32)
        self.assertGreaterEqual(geometry.left(), self.screen_rect.left() + 32)

    def test_large_startup_size_leaves_room_for_host_window_frame(self):
        with patch.dict(os.environ, {'WSL_DISTRO_NAME': 'Ubuntu', 'WAYLAND_DISPLAY': 'wayland-0'}):
            place_initial_window(
                self.window, self.reference, preferred_size=QtCore.QSize(2884, 898))
        geometry = self.window.geometry()
        self.assertLessEqual(geometry.width(), 1440)
        self.assertLessEqual(geometry.height(), 900)
        self.assertTrue(self.screen_rect.contains(geometry))

    def test_non_wsl_window_is_not_repositioned(self):
        self.window.move(123, 456)
        with patch.dict(os.environ, {'WSL_DISTRO_NAME': '', 'WAYLAND_DISPLAY': 'wayland-0'}):
            place_initial_window(self.window, self.reference)
        self.assertEqual(self.window.pos(), QtCore.QPoint(123, 456))

    def test_wslg_prefers_xwayland_without_overriding_backend(self):
        wslg = {'WSL_DISTRO_NAME': 'Ubuntu', 'WAYLAND_DISPLAY': 'wayland-0',
                'DISPLAY': ':0'}
        with patch.object(sys, 'platform', 'linux'), patch.dict(os.environ, wslg, clear=True):
            _configure_wslg_platform()
            self.assertEqual(os.environ['QT_QPA_PLATFORM'], 'xcb')
            os.environ['QT_QPA_PLATFORM'] = 'wayland'
            _configure_wslg_platform()
            self.assertEqual(os.environ['QT_QPA_PLATFORM'], 'wayland')

    def test_non_wslg_does_not_force_xwayland(self):
        with patch.object(sys, 'platform', 'linux'), \
                patch.dict(os.environ, {'WAYLAND_DISPLAY': 'wayland-0', 'DISPLAY': ':0'}, clear=True):
            _configure_wslg_platform()
            self.assertNotIn('QT_QPA_PLATFORM', os.environ)

    def test_recovers_title_bar_if_xwayland_overrides_initial_position(self):
        screen = self.reference.window().screen()
        with patch.dict(os.environ, {'WSL_DISTRO_NAME': 'Ubuntu', 'WAYLAND_DISPLAY': 'wayland-0'}), \
                patch.object(QtGui.QGuiApplication, 'platformName', return_value='xcb'), \
                patch.object(QtGui.QGuiApplication, 'screens', return_value=[screen]):
            place_initial_window(self.window, self.reference)
            self.window.show()
            self.window.move(self.screen_rect.left(), self.screen_rect.top() - 50)
            loop = QtCore.QEventLoop()
            QtCore.QTimer.singleShot(350, loop.quit)
            loop.exec()
        self.assertTrue(self.screen_rect.contains(self.window.frameGeometry()))

    def test_file_dialog_is_positioned_only_once(self):
        dialog = GPIFileDialog(self.window)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.hide)
        with patch('gpi.window_geometry.place_initial_window') as place:
            dialog.show()
            self.app.processEvents()
            dialog.hide()
            dialog.show()
            self.app.processEvents()
        place.assert_called_once_with(dialog, self.window)


if __name__ == '__main__':
    unittest.main()