import codecs
import json
import os
import re
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal

from ffstudio.config import APP_DIR
from ffstudio.platforms import kill_process_tree, suspend_process_tree

ANSI_PATTERN = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')
# facefusion's progress line: <group> • <stage type>  <title> <white>====<reset><grey>====<reset> <status> | <description>
PROGRESS_PATTERN = re.compile(r'\x1b\[38;5;250m[^\x1b•]*•\x1b\[0m \x1b\[38;5;244m(?P<type>[^\x1b]*)\x1b\[0m\s*(?P<title>[^\x1b]*?)\s*\x1b\[38;5;250m(?P<done>=*)\x1b\[0m\x1b\[38;5;244m(?P<todo>=*)\x1b\[0m\s*(?P<status>[^|\x1b]*)(?:\|\s*(?P<description>[^\x1b]*))?')
# facefusion's log line, colors taken off: <group> ┬ or │ <module>  <message>, the group is left out under the first line of a group
# not a row of facefusion's tables, those start with │ itself
LOG_LINE_PATTERN = re.compile(r'^\S*\s+[┬│]\s(?P<module>\S+)\s+(?P<message>.*)$')
# facefusion prints the message of an error-level log line in this red, the colors are gone by the time a line is read
ERROR_COLOR = '\x1b[38;5;204m'
# the plain text of the lines facefusion printed in red, newest last, is_error_line counts them as errors
RED_LINES : Dict[str, None] = {}
RED_LINES_LIMIT = 500


def remember_red_line(line : str) -> None:
	RED_LINES.pop(line, None)
	RED_LINES[line] = None
	while len(RED_LINES) > RED_LINES_LIMIT:
		del RED_LINES[next(iter(RED_LINES))]


def plain_log_line(line : str) -> str:
	"""facefusion's log line as [module] message, the way the console and the error checks read it"""
	match = LOG_LINE_PATTERN.match(line)
	return '[%s] %s' % (match.group('module'), match.group('message')) if match else line
# preview_worker.py ends each preview with this line
WORKER_RESULT_PREFIX = 'PREVIEW_DONE '
# the worker lets go of its models after this long without a preview, unless Settings say otherwise
WORKER_IDLE_MINUTES = 5
# after this many failures in a row previews go back to starting facefusion.py each time, until the worker gets another try
WORKER_FAILURE_LIMIT = 2
WORKER_RETRY_SECONDS = 120
# a stopped preview finishes in the background so the models stay loaded, unless it still runs this long after
WORKER_CANCEL_SECONDS = 30


def quote_arg(arg : str) -> str:
	return subprocess.list2cmdline([ arg ])


class ProcessRunner(QObject):
	"""runs one external command at a time, streaming log lines and parsed facefusion progress"""
	started = Signal(str)
	log = Signal(str)
	progress = Signal(str, float, str)
	finished = Signal(int, float)
	# a run queued behind a stopped preview on the worker only now begins
	began = Signal()

	def __init__(self, parent : Optional[QObject] = None) -> None:
		super().__init__(parent)
		self.process : Optional[QProcess] = None
		self.buffer = ''
		# output arrives in chunks that can end inside a character
		self.decoder = codecs.getincrementaldecoder('utf-8')(errors = 'replace')
		self.start_time = 0.0
		self.cancelled = False
		# the preview worker running the current command, and how to run it without the worker
		self.worker : Optional['PreviewWorker'] = None
		self.fallback : Optional[Tuple[str, List[str], str, Optional[QProcessEnvironment]]] = None
		# a stopped preview finishes unseen on the worker, a stopped whole run quits the worker with it
		self.worker_keeps_on_stop = True

	def is_running(self) -> bool:
		return self.worker is not None or (self.process is not None and self.process.state() != QProcess.ProcessState.NotRunning)

	def start(self, program : str, args : List[str], working_dir : str, environment : Optional[QProcessEnvironment] = None) -> bool:
		if self.is_running():
			return False
		self.buffer = ''
		self.cancelled = False
		self.start_time = time.monotonic()
		self.decoder = codecs.getincrementaldecoder('utf-8')(errors = 'replace')
		self.process = QProcess(self)
		self.process.setProgram(program)
		self.process.setArguments(args)
		self.process.setWorkingDirectory(working_dir)
		self.process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
		if environment is not None:
			self.process.setProcessEnvironment(environment)
		self.process.readyReadStandardOutput.connect(self.on_ready_read)
		self.process.finished.connect(self.on_finished)
		self.process.errorOccurred.connect(self.on_error)
		self.started.emit(' '.join(quote_arg(part) for part in [ program ] + args))
		self.process.start()
		return True

	def start_on_worker(self, worker : 'PreviewWorker', program : str, args : List[str], working_dir : str, environment : Optional[QProcessEnvironment] = None, keeps_on_stop : bool = True) -> bool:
		"""runs the arguments of facefusion.py or gif_run.py on the preview worker, or as a process of their own when the worker fails"""
		if self.is_running():
			return False
		self.buffer = ''
		self.cancelled = False
		self.start_time = time.monotonic()
		self.worker = worker
		self.worker_keeps_on_stop = keeps_on_stop
		self.fallback = (program, args, working_dir, environment)
		worker.output.connect(self.on_worker_output)
		worker.done.connect(self.on_worker_done)
		worker.began.connect(self.on_worker_began)
		self.started.emit(' '.join(quote_arg(part) for part in [ program ] + args) + '   (on the preview worker)')
		worker.run(program, working_dir, environment, args[1:], os.path.basename(args[0]))
		return True

	def on_worker_output(self, text : str) -> None:
		self.buffer += text
		self.flush_buffer(final = False)

	def on_worker_began(self) -> None:
		self.start_time = time.monotonic()
		self.began.emit()

	def on_worker_done(self, exit_code : Optional[int]) -> None:
		worker, self.worker = self.worker, None
		worker.output.disconnect(self.on_worker_output)
		worker.done.disconnect(self.on_worker_done)
		worker.began.disconnect(self.on_worker_began)
		self.flush_buffer(final = True)
		fallback, self.fallback = self.fallback, None
		if self.cancelled:
			self.finished.emit(-1, time.monotonic() - self.start_time)
			return
		if exit_code is None:
			# the same run the usual way, only slower
			self.log.emit('The preview worker stopped, running this again with its models loaded anew')
			self.start(*fallback)
			return
		self.finished.emit(exit_code, time.monotonic() - self.start_time)

	def process_id(self) -> int:
		"""the process making the current run, the worker's when it runs there"""
		process = self.worker.process if self.worker is not None else self.process
		return int(process.processId()) if process is not None and process.state() != QProcess.ProcessState.NotRunning else 0

	def freeze(self, frozen : bool) -> bool:
		"""pauses the current run where it is, or lets it go on, its memory stays held while it is frozen"""
		return suspend_process_tree(self.process_id(), frozen)

	def stop(self) -> None:
		if self.worker is not None:
			self.cancelled = True
			if self.worker_keeps_on_stop:
				self.worker.cancel()
			else:
				self.worker.stop()
		elif self.is_running():
			self.cancelled = True
			process = self.process
			kill_process_tree(int(process.processId()))
			process.kill()
			# finished comes now rather than on a later event, so is_running is false once stop returns
			process.waitForFinished(2000)

	def on_ready_read(self) -> None:
		self.buffer += self.decoder.decode(bytes(self.process.readAllStandardOutput().data()))
		self.flush_buffer(final = False)

	def flush_buffer(self, final : bool) -> None:
		while True:
			match = PROGRESS_PATTERN.search(self.buffer)
			newline_index = self.buffer.find('\n')

			if match and (newline_index < 0 or match.start() < newline_index):
				before = self.buffer[:match.start()]
				if before.strip():
					self.emit_line(before)
				# an unterminated status could still be growing, wait for more output. what came before it is told already
				if match.end() == len(self.buffer) and not final:
					self.buffer = self.buffer[match.start():]
					return
				done = len(match.group('done'))
				total = done + len(match.group('todo'))
				ratio = done / total if total else 0.0
				title = ANSI_PATTERN.sub('', match.group('title')).strip()
				status = ANSI_PATTERN.sub('', match.group('status') or '').strip()
				description = ANSI_PATTERN.sub('', match.group('description') or '').strip()
				self.progress.emit(title, ratio, (status + ('  ·  ' + description if description else '')).strip())
				self.buffer = self.buffer[match.end():]
				continue

			if newline_index >= 0:
				self.emit_line(self.buffer[:newline_index])
				self.buffer = self.buffer[newline_index + 1:]
				continue

			if final and self.buffer.strip():
				self.emit_line(self.buffer)
				self.buffer = ''
			return

	def emit_line(self, text : str) -> None:
		for part in text.replace('\r', '\n').split('\n'):
			line = plain_log_line(ANSI_PATTERN.sub('', part).rstrip())
			if line.strip():
				if ERROR_COLOR in part:
					remember_red_line(line)
				self.log.emit(line)

	def on_finished(self, exit_code : int, exit_status : QProcess.ExitStatus) -> None:
		self.flush_buffer(final = True)
		if self.cancelled:
			exit_code = -1
		elif exit_status == QProcess.ExitStatus.CrashExit:
			exit_code = exit_code or -2
		# release before emitting, listeners may start the next process right away
		self.release_process()
		self.finished.emit(exit_code, time.monotonic() - self.start_time)

	def on_error(self, error : QProcess.ProcessError) -> None:
		if error == QProcess.ProcessError.FailedToStart and self.process:
			program = self.process.program()
			self.release_process()
			self.log.emit('Failed to start: ' + program)
			self.finished.emit(-3, 0.0)

	def release_process(self) -> None:
		if self.process:
			self.process.deleteLater()
			self.process = None


class PreviewWorker(QObject):
	"""keeps preview_worker.py running in the facefusion environment, so a preview after the first one skips loading the models

	it makes one preview or batch run at a time for a ProcessRunner. done reports facefusion's exit code, or None when the
	worker itself failed, the runner then runs it with facefusion.py. it quits after a while without runs to free the memory
	"""
	# facefusion's output as it comes, progress bars included, without the result lines
	output = Signal(str)
	done = Signal(object)
	# the run asked for while a stopped one was still being finished starts now
	began = Signal()

	def __init__(self, parent : Optional[QObject] = None) -> None:
		super().__init__(parent)
		self.process : Optional[QProcess] = None
		self.key : Tuple[str, str] = ('', '')
		self.buffer = ''
		self.decoder = codecs.getincrementaldecoder('utf-8')(errors = 'replace')
		self.request_id = 0
		self.running_id : Optional[int] = None
		# a stopped preview the worker is still making, and when it was stopped
		self.cancelled_id : Optional[int] = None
		self.cancelled_at = 0.0
		# the newest request, held back while the worker still finishes a stopped preview, so stopped ones never pile up
		self.held_line = ''
		self.failures = 0
		self.failed_at = 0.0
		self.idle_minutes = WORKER_IDLE_MINUTES
		self.idle_timer = QTimer(self)
		self.idle_timer.setSingleShot(True)
		self.idle_timer.setInterval(WORKER_IDLE_MINUTES * 60 * 1000)
		self.idle_timer.timeout.connect(self.stop)

	def set_idle_minutes(self, minutes : int) -> None:
		"""how long the models stay loaded after the last preview, 0 keeps them until the app closes or a whole run starts"""
		self.idle_minutes = minutes
		self.idle_timer.stop()
		if minutes > 0:
			self.idle_timer.setInterval(minutes * 60 * 1000)
			if self.is_running() and self.running_id is None:
				self.idle_timer.start()

	def is_running(self) -> bool:
		return self.process is not None and self.process.state() != QProcess.ProcessState.NotRunning

	def is_usable(self, python_path : str, facefusion_root : str) -> bool:
		"""false for a while after it failed several times in a row: what made it fail, such as full memory, can pass"""
		if self.key != (python_path, facefusion_root):
			# another facefusion or environment, the failures were not its own
			self.failures = 0
		return self.failures < WORKER_FAILURE_LIMIT or time.monotonic() - self.failed_at > WORKER_RETRY_SECONDS

	def count_failure(self) -> None:
		self.failures += 1
		self.failed_at = time.monotonic()

	def run(self, python_path : str, facefusion_root : str, environment : Optional[QProcessEnvironment], args : List[str], script : str = 'facefusion.py') -> None:
		self.idle_timer.stop()
		# a stopped preview that hangs would hold up this one for good
		stuck = self.cancelled_id is not None and time.monotonic() - self.cancelled_at > WORKER_CANCEL_SECONDS
		if self.key != (python_path, facefusion_root) or stuck:
			self.stop()
		if not self.is_running():
			self.start(python_path, facefusion_root, environment)
		if self.process is None:
			# it failed to start, the runner makes the preview with facefusion.py instead
			self.count_failure()
			self.done.emit(None)
			return
		self.request_id += 1
		self.running_id = self.request_id
		line = json.dumps({ 'id': self.request_id, 'script': script, 'args': args })
		if self.cancelled_id is not None:
			self.held_line = line
			return
		self.process.write((line + '\n').encode('utf-8'))

	def start(self, python_path : str, facefusion_root : str, environment : Optional[QProcessEnvironment]) -> None:
		self.key = (python_path, facefusion_root)
		self.buffer = ''
		self.decoder = codecs.getincrementaldecoder('utf-8')(errors = 'replace')
		self.process = QProcess(self)
		self.process.setProgram(python_path)
		self.process.setArguments([ '-u', os.path.join(APP_DIR, 'preview_worker.py') ])
		self.process.setWorkingDirectory(facefusion_root)
		# facefusion logs to stderr, merged its lines stay in order with the result line
		self.process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
		if environment is not None:
			self.process.setProcessEnvironment(environment)
		self.process.readyReadStandardOutput.connect(self.on_output)
		self.process.finished.connect(self.on_finished)
		self.process.errorOccurred.connect(self.on_error)
		self.process.start()

	def cancel(self) -> None:
		"""ends the running preview for its runner at once, the worker finishes it unseen and keeps its models loaded"""
		if self.running_id is None:
			return
		if self.held_line:
			# never sent, the worker is still on an earlier stopped one
			self.held_line = ''
			self.running_id = None
		else:
			self.cancelled_id, self.running_id = self.running_id, None
			self.cancelled_at = time.monotonic()
		self.done.emit(None)

	def stop(self) -> None:
		"""quits the worker and frees its models, a running preview ends as failed"""
		self.idle_timer.stop()
		self.cancelled_id = None
		self.held_line = ''
		if self.process:
			process, self.process = self.process, None
			process.finished.disconnect(self.on_finished)
			if process.state() != QProcess.ProcessState.NotRunning:
				kill_process_tree(int(process.processId()))
				process.kill()
				process.waitForFinished(2000)
			process.deleteLater()
		if self.running_id is not None:
			self.running_id = None
			self.done.emit(None)

	def on_output(self) -> None:
		# stop lets go of the process before waiting for it, its last output can still arrive
		if not self.process:
			return
		self.buffer += self.decoder.decode(bytes(self.process.readAllStandardOutput().data()))
		while True:
			# a result can follow a progress bar on the same line
			index = self.buffer.find(WORKER_RESULT_PREFIX)
			end = self.buffer.find('\n', index) if index >= 0 else -1
			if end < 0:
				break
			self.pass_output(self.buffer[:index])
			result, self.buffer = self.buffer[index + len(WORKER_RESULT_PREFIX):end], self.buffer[end + 1:]
			self.on_result(result)
		# the rest goes on now, except an end that could be the start of a result line
		held = self.buffer.find(WORKER_RESULT_PREFIX)
		if held < 0:
			held = next((len(self.buffer) - size for size in range(min(len(WORKER_RESULT_PREFIX), len(self.buffer)), 0, -1) if WORKER_RESULT_PREFIX.startswith(self.buffer[-size:])), len(self.buffer))
		self.pass_output(self.buffer[:held])
		self.buffer = self.buffer[held:]

	def pass_output(self, text : str) -> None:
		# what the worker says between runs, such as that it is ready, is nobody's run log, and a stopped preview
		# the worker is still finishing is not the log of the one that started after it
		if text and self.running_id is not None and self.cancelled_id is None:
			self.output.emit(text)

	def on_result(self, text : str) -> None:
		try:
			result : Any = json.loads(text)
		except ValueError:
			return
		if result.get('id') == self.cancelled_id:
			self.cancelled_id = None
			if self.running_id is None and self.idle_minutes > 0:
				self.idle_timer.start()
			if self.held_line:
				line, self.held_line = self.held_line, ''
				self.process.write((line + '\n').encode('utf-8'))
			if self.running_id is not None:
				self.began.emit()
			return
		if result.get('id') != self.running_id:
			return
		self.running_id = None
		exit_code = result.get('code')
		if exit_code is None:
			self.count_failure()
		else:
			self.failures = 0
		if self.idle_minutes > 0:
			self.idle_timer.start()
		self.done.emit(exit_code)

	def on_error(self, error : QProcess.ProcessError) -> None:
		# a process that never started never finishes either
		if error == QProcess.ProcessError.FailedToStart and self.process:
			self.process.finished.disconnect(self.on_finished)
			self.on_finished()

	def on_finished(self, *_ : Any) -> None:
		self.process.deleteLater()
		self.process = None
		self.idle_timer.stop()
		self.cancelled_id = None
		self.held_line = ''
		if self.running_id is not None:
			self.running_id = None
			self.count_failure()
			self.done.emit(None)
