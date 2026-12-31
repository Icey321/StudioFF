import os
from typing import Dict, List, Optional

from PySide6.QtCore import QEvent, QObject, QRect, Qt, QTimer
from PySide6.QtGui import QColor, QIcon
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget
from qfluentwidgets import CaptionLabel, DotInfoBadge, FluentIcon, FluentWindow, InfoBar, InfoBarPosition, NavigationItemPosition, Theme, ToolTipFilter, TransparentPushButton, isDarkTheme, setTheme, setThemeColor

from ffstudio import APP_NAME, APP_VERSION_TEXT, BETA_COMMIT, FACEFUSION_MANAGEMENT, splash
from ffstudio.config import APP_DIR
from ffstudio.session import Session
from ffstudio.widgets import PreviewView, beta_tag

THEMES = { 'auto': Theme.AUTO, 'light': Theme.LIGHT, 'dark': Theme.DARK }
DEFAULT_ACCENT = '#7c5cff'
UPDATE_DOT_COLOR = QColor('#ff8c00')
# unused files are removed this long after the window opened, once the start is over
CLEANUP_DELAY = 20000


def apply_theme(name : str, accents : Optional[Dict[str, str]] = None) -> None:
	"""switches the theme, and the accent color to the one picked for the light or dark look it ends up in"""
	setTheme(THEMES.get(name, Theme.AUTO))
	accents = accents or {}
	setThemeColor(accents.get('dark' if isDarkTheme() else 'light') or DEFAULT_ACCENT)


class DragOpener(QObject):
	"""a file drag resting on a page's side bar item for a moment switches to that page. the item takes the drag only
	to see it come and go, the drop itself is refused there (no-drop cursor), it belongs on the page"""
	DELAY = 350

	def __init__(self, window : 'MainWindow', pages : List[QWidget]) -> None:
		super().__init__(window)
		self.main = window
		self.pages : Dict[QWidget, QWidget] = {}
		self.waiting : Optional[QWidget] = None
		self.timer = QTimer(self)
		self.timer.setSingleShot(True)
		self.timer.setInterval(self.DELAY)
		self.timer.timeout.connect(self.open_page)
		for page in pages:
			item = window.navigationInterface.widget(page.objectName())
			if item:
				item.setAcceptDrops(True)
				item.installEventFilter(self)
				self.pages[item] = page

	def eventFilter(self, watched, event) -> bool:
		kind = event.type()
		if kind == QEvent.Type.DragEnter and watched in self.pages:
			if not event.mimeData().hasUrls():
				return False
			event.acceptProposedAction()
			self.waiting = self.pages[watched]
			self.timer.start()
			return True
		if kind == QEvent.Type.DragMove and watched in self.pages:
			event.ignore()
			return True
		if kind in (QEvent.Type.DragLeave, QEvent.Type.Drop) and watched in self.pages:
			# a drop on the item itself still opens the page, the files are not taken
			if kind == QEvent.Type.Drop and self.waiting is self.pages[watched]:
				self.open_page()
			self.timer.stop()
			self.waiting = None
			event.ignore()
			return True
		return False

	def open_page(self) -> None:
		if self.waiting is not None and self.main.stackedWidget.currentWidget() is not self.waiting:
			self.main.switchTo(self.waiting)


class MainWindow(FluentWindow):
	def __init__(self, session : Session) -> None:
		super().__init__()
		self.session = session
		PreviewView.show_divider = session.config.get('preview_compare_divider') is not False
		self.tray : Optional[QSystemTrayIcon] = None
		self.quitting = False
		self.close_button_pressed = False
		# the StudioFF update stops the run itself after asking, so closing does not ask again
		self.update_closing = False
		# small steps through the slow imports, so the bar keeps moving instead of stopping at 10%
		# pages switched off in Settings are neither imported nor built
		show_batch = session.config.get('show_batch_page') is not False
		show_webcam = session.config.get('show_webcam_page') is not False
		show_editor = session.config.get('show_editor_page') is not False
		splash.step()
		if show_batch:
			from ffstudio.pages.batch import BatchPage
		splash.step()
		from ffstudio.pages.benchmark import BenchmarkPage
		splash.step()
		from ffstudio.pages.console import ConsolePage
		splash.step()
		from ffstudio.pages.models import ModelsPage
		splash.step()
		from ffstudio.pages.setup import SetupPage
		splash.step()
		from ffstudio.pages.studio import StudioPage
		splash.step()
		if show_webcam:
			from ffstudio.pages.webcam import WebcamPage
		if show_editor:
			from ffstudio.pages.editor import EditorPage
		from ffstudio.widgets import FaceFusionIcon

		splash.step('Building the Studio page…')
		self.studio_page = StudioPage(session, self)
		self.batch_page = None
		self.webcam_page = None
		self.editor_page = None
		splash.step('Building the Batch page…' if show_batch else None)
		if show_batch:
			self.batch_page = BatchPage(session, self)
		splash.step('Building the Webcam page…' if show_webcam else None)
		if show_webcam:
			self.webcam_page = WebcamPage(session, self)
		splash.step('Building the Video Editor page…' if show_editor else None)
		if show_editor:
			self.editor_page = EditorPage(session, self)
			self.editor_page.send_to_studio.connect(self.open_in_studio)
		splash.step('Building the Models page…')
		self.models_page = ModelsPage(session, self)
		splash.step('Building the Benchmark page…')
		self.benchmark_page = BenchmarkPage(session, self)
		splash.step('Building the Console page…')
		self.console_page = ConsolePage(session, self)
		splash.step('Building the Settings page…')
		self.setup_page = SetupPage(session, self)
		splash.step('Opening the window…')

		self.addSubInterface(self.studio_page, FluentIcon.PHOTO, 'Studio')
		if self.batch_page:
			self.addSubInterface(self.batch_page, FluentIcon.LIBRARY, 'Batch')
		if self.webcam_page:
			self.addSubInterface(self.webcam_page, FluentIcon.CAMERA, 'Webcam')
		if self.editor_page:
			self.addSubInterface(self.editor_page, FluentIcon.MOVIE, 'Video Editor')
		self.addSubInterface(self.models_page, FluentIcon.CLOUD_DOWNLOAD, 'Models')
		self.addSubInterface(self.benchmark_page, FluentIcon.SPEED_HIGH, 'Benchmark')
		self.addSubInterface(self.console_page, FluentIcon.COMMAND_PROMPT, 'Console')
		self.facefusion_page = self.setup_page.facefusion_page
		self.addSubInterface(self.facefusion_page, FaceFusionIcon(), 'FaceFusion', NavigationItemPosition.BOTTOM)
		self.addSubInterface(self.setup_page, FluentIcon.SETTING, 'Settings', NavigationItemPosition.BOTTOM)
		splash.step()

		# just wide enough for the longest page name
		self.navigationInterface.setExpandWidth(150)
		# files dragged from Explorer over Studio, Batch or Video Editor in the side bar open that page, to drop them there
		self.drag_opener = DragOpener(self, [ page for page in (self.studio_page, self.batch_page, self.editor_page) if page ])
		self.setWindowTitle(APP_NAME)
		# the version sits right after the name in the title bar, a little dimmer
		# only the X in the title bar minimizes or goes to the tray, the taskbar's Close window and Alt+F4 really quit
		self.titleBar.closeBtn.clicked.disconnect()
		self.titleBar.closeBtn.clicked.connect(self.on_close_button)
		self.version_label = CaptionLabel(APP_VERSION_TEXT, self.titleBar)
		self.version_label.setTextColor('#808080', '#9a9a9a')
		self.titleBar.hBoxLayout.insertSpacing(2, 8)
		self.titleBar.hBoxLayout.insertWidget(3, self.version_label, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
		if BETA_COMMIT:
			self.titleBar.hBoxLayout.insertSpacing(4, 8)
			self.titleBar.hBoxLayout.insertWidget(5, beta_tag(self.titleBar), 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
		# and after it, while a newer release is out, the button that installs it
		self.update_button = TransparentPushButton(FluentIcon.DOWNLOAD, '', self.titleBar)
		self.update_button.setFixedHeight(26)
		self.update_button.setToolTip('Download the new StudioFF and install it, your settings and presets stay as they are')
		self.update_button.installEventFilter(ToolTipFilter(self.update_button))
		self.update_button.clicked.connect(self.update_studio_now)
		self.update_button.hide()
		after_version = 6 if BETA_COMMIT else 4
		self.titleBar.hBoxLayout.insertSpacing(after_version, 10)
		self.titleBar.hBoxLayout.insertWidget(after_version + 1, self.update_button, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
		# graphics card, processor and memory use, left of the window buttons
		from ffstudio.monitor import MonitorBar, SystemMonitor
		self.monitor_bar = MonitorBar(self.titleBar)
		self.monitor_bar.drive_folders = lambda: [ page.output_dir() for page in (self.studio_page, self.batch_page) if page ] if self.session.config.get('show_drives_in_title_bar') else []
		# the window buttons sit in the title bar's last layout
		buttons_index = self.titleBar.hBoxLayout.count() - 1
		self.titleBar.hBoxLayout.insertWidget(buttons_index, self.monitor_bar, 0, Qt.AlignmentFlag.AlignVCenter)
		self.titleBar.hBoxLayout.insertSpacing(buttons_index + 1, 18)
		self.system_monitor = SystemMonitor(session, self)
		self.system_monitor.metrics.connect(self.monitor_bar.show_metrics)
		self.system_monitor.stopped.connect(self.monitor_bar.clear)
		session.schema_changed.connect(self.system_monitor.restart)
		self.setup_page.monitor_toggled.connect(self.set_monitor_shown)
		self.setup_page.restart_requested.connect(lambda: self.quit_app(restart = True))
		# orange dot on the Setup gear while a newer StudioFF release is out
		self.update_dot = self.add_update_dot(self.setup_page, 'A StudioFF update is available')
		self.setup_page.studio_update_found.connect(self.update_dot.setVisible)
		self.setup_page.studio_update_found.connect(self.show_update_button)
		# and on the FaceFusion FF while GitHub has a newer FaceFusion release
		if FACEFUSION_MANAGEMENT:
			self.facefusion_dot = self.add_update_dot(self.facefusion_page, 'A FaceFusion update is available')
			self.setup_page.facefusion_update_found.connect(self.facefusion_dot.setVisible)
		icon_path = os.path.join(APP_DIR, 'assets', 'icon.png')
		if os.path.exists(icon_path):
			self.setWindowIcon(QIcon(icon_path))
		self.resize(1500, 960)
		self.setMinimumSize(1100, 720)
		self.center()

		session.notify.connect(self.show_notification)
		session.schema_loading.connect(self.on_schema_loading)
		session.autosave_timer.start()
		QTimer.singleShot(300, self.startup)

	def changeEvent(self, event) -> None:
		super().changeEvent(event)
		if event.type() == QEvent.Type.WindowStateChange:
			self.pause_monitor()

	def showEvent(self, event) -> None:
		super().showEvent(event)
		self.pause_monitor()

	def hideEvent(self, event) -> None:
		super().hideEvent(event)
		self.pause_monitor()

	def pause_monitor(self) -> None:
		# events come before the window is built too
		monitor = getattr(self, 'system_monitor', None)
		if monitor:
			monitor.set_paused(self.isMinimized() or not self.isVisible())

	def clean_up_files(self) -> None:
		"""removes old copies, source faces and people pictures nothing uses any more, off the ui thread"""
		from ffstudio.cleanup import remove_unused, used_names
		used = used_names(self.session.config.data)
		self.session.background.run(lambda: remove_unused(used), lambda _: None)

	def add_update_dot(self, page, tip : str) -> DotInfoBadge:
		"""small orange dot on the top right of a page's side bar icon, hidden until an update is found"""
		item = self.navigationInterface.widget(page.objectName())
		dot = DotInfoBadge.custom(UPDATE_DOT_COLOR, UPDATE_DOT_COLOR, item)
		dot.setFixedSize(8, 8)
		dot.move(24, 7)
		dot.setToolTip(tip)
		dot.hide()
		return dot

	def center(self) -> None:
		screen = QApplication.primaryScreen()
		if screen:
			geometry = screen.availableGeometry()
			self.move(geometry.x() + (geometry.width() - self.width()) // 2, geometry.y() + (geometry.height() - self.height()) // 2)

	def set_monitor_shown(self, shown : bool) -> None:
		if shown:
			self.system_monitor.start()
		else:
			self.system_monitor.stop()

	def startup(self) -> None:
		if self.session.config.restored_day:
			self.show_notification('warning', 'Settings restored', 'The settings file could not be read, so StudioFF uses its backup from %s. The unreadable file is kept in the settings folder.' % self.session.config.restored_day)
		# only settings read from their own file say for sure what is still used
		if self.session.config.from_file:
			QTimer.singleShot(CLEANUP_DELAY, self.clean_up_files)
		from ffstudio.updater import read_update_result
		update_result = read_update_result()
		if update_result and update_result[0]:
			self.show_notification('success', 'StudioFF updated', 'You are now on %s.' % update_result[1])
		elif update_result:
			self.show_notification('error', 'The update did not install', '%s. StudioFF stayed on %s.' % (update_result[1][:1].upper() + update_result[1][1:].rstrip('.'), APP_VERSION_TEXT))
		if self.session.config.get('check_updates_at_startup') is not False:
			self.setup_page.check_studio_update(quiet = True)
		if not self.session.is_configured():
			self.switchTo(self.facefusion_page)
			self.show_notification('info', 'Welcome', 'Point the app at your FaceFusion v4 folder, or install v4 from here.' if FACEFUSION_MANAGEMENT else 'Point the app at your FaceFusion v4 folder.')
			if not self.session.facefusion_root:
				self.setup_page.find_existing_facefusion()
			return
		if self.session.config.get('show_system_monitor'):
			self.system_monitor.start()
		# the python check runs off the ui thread and fills in the session's python version
		self.setup_page.refresh_status()
		if FACEFUSION_MANAGEMENT and self.session.config.get('check_facefusion_updates_at_startup') is not False:
			self.setup_page.check_for_updates(quiet = True)
		self.session.refresh_schema()

	def on_schema_loading(self, loading : bool) -> None:
		if loading:
			self.show_notification('info', 'Reading FaceFusion options…', 'This takes a few seconds.')

	def show_notification(self, level : str, title : str, content : str) -> None:
		factory = { 'success': InfoBar.success, 'warning': InfoBar.warning, 'error': InfoBar.error }.get(level, InfoBar.info)
		factory(title, content, orient = Qt.Orientation.Horizontal, isClosable = True, position = InfoBarPosition.TOP_RIGHT, duration = 8000 if level == 'error' else 4000, parent = self)

	def show_update_button(self, newer : bool) -> None:
		self.update_button.setText('Update to %s' % self.setup_page.studio_release.get('tag', '') if newer else '')
		self.update_button.setVisible(newer)

	def update_studio_now(self) -> None:
		self.switchTo(self.setup_page)
		page = self.setup_page
		# a git checkout cannot take a release zip, its Setup card says how it updates instead
		if not page.studio_install_button.isHidden() and page.studio_install_button.isEnabled():
			page.install_studio_update()

	def open_in_studio(self, path : str) -> None:
		self.switchTo(self.studio_page)
		self.studio_page.set_target(path)

	def restore_window_state(self) -> None:
		"""puts the window back the way it was closed, maximized or at its normal size and position"""
		state = self.session.config.get('window_state') or {}
		geometry = state.get('geometry')
		if isinstance(geometry, list) and len(geometry) == 4 and all(isinstance(value, int) for value in geometry):
			x, y, width, height = geometry
			# only when the spot is still on a screen, a monitor may be gone since
			if any(screen.availableGeometry().intersects(QRect(x, y, width, height)) for screen in QApplication.screens()):
				self.setGeometry(x, y, max(width, self.minimumWidth()), max(height, self.minimumHeight()))
		if state.get('maximized', True):
			self.showMaximized()
		else:
			self.showNormal()

	def save_window_state(self) -> None:
		# normalGeometry is the restore size, also while the window is maximized
		rect = self.normalGeometry() if self.isMaximized() else self.geometry()
		self.session.config.set('window_state', { 'maximized': self.isMaximized(), 'geometry': [ rect.x(), rect.y(), rect.width(), rect.height() ] })

	def on_close_button(self) -> None:
		self.close_button_pressed = True
		try:
			self.close()
		finally:
			self.close_button_pressed = False

	def setup_tray(self) -> bool:
		# made once and kept, taking the icon away and back each time makes windows hide the new one
		if not self.tray:
			self.tray = QSystemTrayIcon(self.windowIcon(), self)
			self.tray.setToolTip(APP_NAME)
			menu = QMenu(self)
			menu.addAction('Show ' + APP_NAME, self.show_from_tray)
			menu.addAction('Restart', lambda: self.quit_app(restart = True))
			menu.addAction('Quit', self.quit_app)
			self.tray.setContextMenu(menu)
			self.tray.activated.connect(lambda reason: self.show_from_tray() if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick) else None)
		if not self.tray.isVisible():
			self.tray.show()
		return self.tray.isVisible()

	def show_from_tray(self) -> None:
		if self.tray and (self.session.config.get('close_action') or 'close') != 'tray':
			self.tray.hide()
		self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
		self.show()
		self.raise_()
		self.activateWindow()

	def quit_app(self, restart : bool = False) -> None:
		self.quitting = True
		# the window only comes back for the "Stop and quit?" question, a quit from the tray otherwise shows nothing
		if self.quit_question() and not self.isVisible():
			self.show_from_tray()
		closed = self.close()
		# a declined "Stop and quit?" leaves the app open
		self.quitting = False
		if not closed:
			return
		if self.tray:
			self.tray.hide()
		if restart:
			from ffstudio.taskbar import start_again
			start_again()
		# a hidden window closing is not the last window closing, so this ends the app
		QApplication.quit()

	def quit_question(self) -> Optional[tuple]:
		"""the title and text of the question to ask before quitting, none when nothing is lost"""
		# a run with its memory freed has no process left, but closing still loses the output it was making
		batch = self.batch_page
		freed = self.studio_page.freed or bool(batch) and batch.running and batch.paused and batch.current < 0
		saving = bool(self.editor_page) and self.editor_page.exporter.is_running()
		if not (self.session.runner.is_running() or freed or saving) or self.update_closing:
			return None
		if not (self.session.runner.is_running() or freed):
			return 'The Video Editor is still saving', 'Stop and quit? The unfinished file is removed.'
		paused = self.studio_page.paused or bool(batch) and batch.running and batch.paused
		if freed:
			return 'A run is paused with its memory freed', 'Quit anyway? The output being made is lost and the run cannot be resumed.'
		if paused:
			return 'A run is paused', 'Stop "%s" and quit? The run cannot be resumed.' % self.session.task
		return 'FaceFusion is still running', 'Stop "%s" and quit?' % self.session.task

	def closeEvent(self, event) -> None:
		action = self.session.config.get('close_action') or 'close'
		if not self.quitting and action != 'close' and self.close_button_pressed:
			self.save_window_state()
			self.session.config.save()
			event.ignore()
			# without a tray icon that really showed, hiding the window would leave no way back
			if action == 'tray' and QSystemTrayIcon.isSystemTrayAvailable() and self.setup_tray():
				self.hide()
			else:
				self.showMinimized()
			return
		self.save_window_state()
		question = self.quit_question()
		if question:
			from qfluentwidgets import MessageBox
			box = MessageBox(*question, self)
			if not box.exec():
				event.ignore()
				return
			self.session.runner.stop()
			self.session.clear_facefusion_temp()
		self.studio_page.release_result_reader()
		self.studio_page.face_probe.stop()
		if self.webcam_page:
			self.webcam_page.shutdown()
		if self.editor_page:
			self.editor_page.shutdown()
		self.system_monitor.stop()
		self.session.preview_worker.stop()
		self.session.clear_preview_files()
		# no later save makes up for this one, so it waits longer for a settings file another program holds
		self.session.save(attempts = 30)
		super().closeEvent(event)
