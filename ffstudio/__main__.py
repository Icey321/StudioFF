import argparse
import hashlib
import os
import sys
from typing import Dict

from PySide6.QtCore import Qt, QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QWidget

from ffstudio import splash
from ffstudio.config import DATA_DIR, migrate_data_dir
from ffstudio.platforms import UI_FONT


def instance_name() -> str:
	# one per data folder, so a test copy with its own data does not count as the app
	return 'FaceFusionStudio-' + hashlib.sha1(os.path.normcase(os.path.abspath(DATA_DIR)).encode()).hexdigest()[:12]


def wake_running_instance(message : bytes = b'show') -> bool:
	"""asks an app that is already open to come to the front, or to restart, true when there was one"""
	socket = QLocalSocket()
	socket.connectToServer(instance_name())
	if not socket.waitForConnected(500):
		return False
	if sys.platform == 'win32':
		import ctypes
		# this process got the focus from the double-click, let the open app take it
		ctypes.windll.user32.AllowSetForegroundWindow(-1)
	socket.write(message)
	socket.waitForBytesWritten(500)
	socket.disconnectFromServer()
	return True


def listen_for_instances(app : QApplication, opened : Dict[str, QWidget]) -> None:
	server = QLocalServer(app)
	QLocalServer.removeServer(instance_name())
	server.listen(instance_name())

	def on_connection() -> None:
		socket = server.nextPendingConnection()
		if socket:
			socket.readyRead.connect(lambda: on_message(bytes(socket.readAll().data())))
			socket.disconnected.connect(socket.deleteLater)

	def on_message(message : bytes) -> None:
		window = opened.get('window')
		# while still starting, the splash already shows it is on its way
		if window and message == b'restart':
			window.quit_app(restart = True)
		elif window:
			if window.isMinimized() or not window.isVisible():
				# back to how it was, maximized stays maximized, also from the tray
				window.show_from_tray()
			window.raise_()
			window.activateWindow()

	server.newConnection.connect(on_connection)


def main() -> None:
	parser = argparse.ArgumentParser(prog = 'ffstudio')
	parser.add_argument('--screenshot', help = 'save a screenshot of the window to this png and quit')
	parser.add_argument('--page', default = 'studio', help = 'page to show for --screenshot')
	parser.add_argument('--theme', help = 'override the theme (auto, light, dark)')
	parser.add_argument('--size', default = '1500x960')
	parser.add_argument('--restart', action = 'store_true', help = 'ask the open app to close and open again, the taskbar menu\'s Restart StudioFF')
	parser.add_argument('--after', type = int, help = 'wait for this process to end first, a restarting app passes its own')
	args = parser.parse_args()
	from ffstudio import taskbar
	if args.after:
		taskbar.wait_for_exit(args.after)
	migrate_data_dir()
	from ffstudio.updater import remove_retired_files
	remove_retired_files()

	if sys.platform == 'win32':
		import ctypes
		ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(taskbar.APP_ID)
		# no Windows error boxes for helper programs (FaceFusion's ffmpeg) that are stopped while they start, every program
		# StudioFF starts takes this on. SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX
		ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002)

	QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
	app = QApplication(sys.argv)
	app.setApplicationName('StudioFF')
	# wayland and x11 match the window to studioff.desktop by this name, for its icon in the taskbar
	app.setDesktopFileName('studioff')

	if not args.screenshot:
		if wake_running_instance(b'restart' if args.restart else b'show'):
			return
		from ffstudio import crash_log
		crash_log.start()
		opened : Dict[str, QWidget] = {}
		listen_for_instances(app, opened)
		splash.show()
		splash.step('Loading the interface…')

	from ffstudio.main_window import MainWindow, apply_theme
	from ffstudio.session import Session
	from qfluentwidgets import setFontFamilies

	splash.step('Reading your settings…')
	session = Session()
	splash.step()
	apply_theme(args.theme or session.config.get('theme') or 'auto', session.config.get('accent_colors'))
	# one family only: with fallback families the first text box takes a second to appear, windows fills in other scripts anyway
	setFontFamilies([ UI_FONT ])
	splash.step()
	window = MainWindow(session)

	if args.screenshot:
		width, height = (int(part) for part in args.size.split('x'))
		# mica is composited by windows and does not show up in grab()
		window.setMicaEffectEnabled(False)
		window.resize(width, height)
		window.show()
		page = getattr(window, args.page + '_page', window.studio_page)

		def capture() -> None:
			window.switchTo(page)
			QTimer.singleShot(1200, save)

		def save() -> None:
			os.makedirs(os.path.dirname(os.path.abspath(args.screenshot)), exist_ok = True)
			window.grab().save(args.screenshot)
			# a live preview may still run, quitting must not stop at the window's question about it
			if session.runner.is_running():
				session.runner.stop()
				session.clear_facefusion_temp()
			app.quit()

		QTimer.singleShot(1500, capture)
	else:
		opened['window'] = window
		splash.step()
		window.restore_window_state()
		taskbar.set_window_relaunch(window)
		taskbar.set_jump_list()
		QTimer.singleShot(0, splash.finish)

	sys.exit(app.exec())


if __name__ == '__main__':
	main()
