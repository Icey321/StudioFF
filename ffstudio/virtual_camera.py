"""hands the swapped webcam picture to a virtual camera that Zoom, Discord or OBS can pick, through pyvirtualcam

pyvirtualcam is not one of StudioFF's own packages, it is installed into StudioFF's Python the first time it is asked for
(after asking). On Windows it sends to the virtual camera that OBS Studio installs"""
import importlib
import importlib.util
import os
import shutil
import sys
import threading
from typing import Any, List, Optional

from PySide6.QtCore import QObject, QProcess, Signal

from ffstudio.platforms import IS_WINDOWS

PACKAGE = 'pyvirtualcam'
INSTALL_TITLE = 'Install pyvirtualcam?'
INSTALL_TEXT = ('Sending the webcam picture to other apps needs pyvirtualcam, a small Python package (about 1 MB). '
	'It is installed into StudioFF\'s own Python environment and nowhere else.%s\n\n'
	'It also needs a virtual camera driver: install OBS Studio and press its Start Virtual Camera button once. '
	'Then pick "OBS Virtual Camera" as the camera in Zoom, Discord or Teams.')
ADD_PIP_TEXT = ' That environment has no pip, Python\'s package installer (about 10 MB), so pip is added to it first.'
NO_DRIVER_TEXT = 'No virtual camera found. Install OBS Studio and press its Start Virtual Camera button once, then try again.'


def is_installed() -> bool:
	return importlib.util.find_spec(PACKAGE) is not None


def install_commands() -> List[List[str]]:
	"""the commands that put the package into the Python StudioFF runs on, one after the other. install.ps1 makes that
	environment with uv when it can, and then it has no pip"""
	python = sys.executable
	if IS_WINDOWS and os.path.basename(python).lower() == 'pythonw.exe':
		# the one with a console, its output can be read
		python = os.path.join(os.path.dirname(python), 'python.exe')
	pip = [ python, '-m', 'pip', 'install', '--disable-pip-version-check', PACKAGE ]
	if importlib.util.find_spec('pip'):
		return [ pip ]
	uv = shutil.which('uv')
	if uv:
		return [ [ uv, 'pip', 'install', '--python', python, PACKAGE ] ]
	return [ [ python, '-m', 'ensurepip' ], pip ]


def install_text() -> str:
	return INSTALL_TEXT % (ADD_PIP_TEXT if len(install_commands()) > 1 else '')


class PackageInstaller(QObject):
	"""installs pyvirtualcam into the Python StudioFF runs on"""
	finished = Signal(bool, str)

	def __init__(self, parent : Optional[QObject] = None) -> None:
		super().__init__(parent)
		self.process : Optional[QProcess] = None
		self.output = ''
		self.commands : List[List[str]] = []

	def is_running(self) -> bool:
		return self.process is not None

	def start(self) -> None:
		if self.process:
			return
		self.output = ''
		self.commands = install_commands()
		self.start_next()

	def start_next(self) -> None:
		program, *args = self.commands.pop(0)
		self.process = QProcess(self)
		self.process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
		self.process.readyReadStandardOutput.connect(lambda: setattr(self, 'output', self.output + bytes(self.process.readAllStandardOutput().data()).decode(errors = 'replace')))
		self.process.finished.connect(self.on_finished)
		self.process.errorOccurred.connect(lambda error: self.on_finished(-1, None) if error == QProcess.ProcessError.FailedToStart else None)
		self.process.start(program, args)

	def on_finished(self, exit_code : int, _ : Any) -> None:
		if not self.process:
			return
		self.process.deleteLater()
		self.process = None
		if exit_code == 0 and self.commands:
			self.start_next()
			return
		importlib.invalidate_caches()
		installed = exit_code == 0 and is_installed()
		tail = '\n'.join(line for line in self.output.strip().splitlines()[-3:])
		self.finished.emit(installed, '' if installed else (tail or 'The installer ended with exit code %d' % exit_code))


class VirtualCamera:
	"""sends frames to the virtual camera off the ui thread, a frame that comes while the last one is still being sent replaces
	the one waiting, so the camera never falls behind. it opens again when the picture changes size"""

	def __init__(self, fps : float = 30.0) -> None:
		self.fps = fps
		self.condition = threading.Condition()
		self.waiting : Any = None
		self.running = False
		self.thread : Optional[threading.Thread] = None
		# the error that ended the thread, read by the page
		self.error = ''
		self.device = ''

	def start(self) -> None:
		if self.running:
			return
		self.error = ''
		self.running = True
		self.thread = threading.Thread(target = self.run, name = 'virtual camera', daemon = True)
		self.thread.start()

	def stop(self) -> None:
		with self.condition:
			self.running = False
			self.waiting = None
			self.condition.notify_all()
		if self.thread:
			self.thread.join(2)
			self.thread = None

	def send(self, frame : Any) -> None:
		"""a bgr numpy frame"""
		with self.condition:
			if self.running:
				self.waiting = frame
				self.condition.notify_all()

	def run(self) -> None:
		pyvirtualcam = importlib.import_module(PACKAGE)
		camera = None
		try:
			while True:
				with self.condition:
					while self.running and self.waiting is None:
						self.condition.wait()
					if not self.running:
						return
					frame, self.waiting = self.waiting, None
				height, width = frame.shape[:2]
				if camera is None or (camera.width, camera.height) != (width, height):
					if camera is not None:
						camera.close()
					camera = pyvirtualcam.Camera(width, height, self.fps, fmt = pyvirtualcam.PixelFormat.BGR)
					self.device = camera.device
				camera.send(frame)
		except Exception as exception:
			self.error = NO_DRIVER_TEXT if 'backend' in str(exception).lower() or 'not installed' in str(exception).lower() else str(exception)
			self.running = False
		finally:
			if camera is not None:
				camera.close()
