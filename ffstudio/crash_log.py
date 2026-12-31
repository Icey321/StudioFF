"""keeps what went wrong in crash.log in the data folder: every python error nobody caught, and where each thread was when
the app went down hard (in Qt or a driver). StudioFF runs without a console, so nothing else would show it"""
import faulthandler
import os
import platform
import sys
import threading
import time
import traceback
from typing import Any, Optional

from ffstudio import APP_VERSION_TEXT
from ffstudio.config import DATA_DIR

LOG_FILE = os.path.join(DATA_DIR, 'crash.log')
# a log bigger than this at the start is put aside as crash.old.log, one older log is kept
LOG_LIMIT = 1024 * 1024
# an error that comes back many times a second must not fill the drive
ERRORS_PER_START = 200


class CrashLog:
	def __init__(self, path : str) -> None:
		self.path = path
		self.file : Any = None
		self.lock = threading.Lock()
		self.errors = 0
		self.last_error = ''

	def open(self) -> bool:
		try:
			os.makedirs(os.path.dirname(self.path), exist_ok = True)
			if os.path.isfile(self.path) and os.path.getsize(self.path) > LOG_LIMIT:
				os.replace(self.path, os.path.splitext(self.path)[0] + '.old.log')
		except OSError:
			pass
		try:
			self.file = open(self.path, 'a', encoding = 'utf-8', errors = 'replace')
		except OSError:
			return False
		self.write('StudioFF %s started, Python %s, %s' % (APP_VERSION_TEXT, platform.python_version(), platform.platform()))
		return True

	def write(self, text : str) -> None:
		with self.lock:
			try:
				self.file.write('%s  %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), text))
				self.file.flush()
			except (OSError, ValueError):
				pass

	def add_error(self, kind : type, error : Optional[BaseException], trace : Any, where : str = '') -> None:
		text = ''.join(traceback.format_exception(kind, error, trace)).rstrip()
		# the same error over and over is written once
		if text == self.last_error or self.errors >= ERRORS_PER_START:
			return
		self.last_error = text
		self.errors += 1
		self.write('Error%s\n%s' % (where, text))


def start() -> None:
	log = CrashLog(LOG_FILE)
	if not log.open():
		return
	# faulthandler keeps the file's number, the hooks below keep the log and with it the file open
	faulthandler.enable(log.file)
	show_error, show_thread_error = sys.excepthook, threading.excepthook

	def on_error(kind : type, error : BaseException, trace : Any) -> None:
		if not issubclass(kind, KeyboardInterrupt):
			log.add_error(kind, error, trace)
		show_error(kind, error, trace)

	def on_thread_error(args : Any) -> None:
		if not issubclass(args.exc_type, SystemExit):
			log.add_error(args.exc_type, args.exc_value, args.exc_traceback, ' in thread ' + (args.thread.name if args.thread else '?'))
		show_thread_error(args)

	sys.excepthook = on_error
	threading.excepthook = on_thread_error
