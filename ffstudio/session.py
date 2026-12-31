import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
import uuid
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Tuple

from PySide6.QtCore import QObject, QTimer, Signal

from ffstudio import FACEFUSION_MANAGEMENT
from ffstudio.config import APP_DIR, DATA_DIR, PREVIEW_DIR, SCHEMA_FILE, AppConfig
from ffstudio.environment import create_process_environment, facefusion_stamp, is_facefusion_root, probe_python_version, read_facefusion_commit, version_tuple
from ffstudio.media import GIF_EXTENSIONS, extension, gif_as_video, gif_video_path, media_kind, needs_conversion, read_facefusion_frame, usable_path
from ffstudio.runner import RED_LINES, PreviewWorker, ProcessRunner
from ffstudio.schema import Schema, build_option_args, effective_option_values, schema_is_stale

MINIMUM_PYTHON = (3, 13)
# the installed facefusion commit is asked for per output in a list, it is read again after this long
COMMIT_SECONDS = 2
# changed settings are written this often, besides at every run and when StudioFF closes
AUTOSAVE_SECONDS = 30
# the frames read for previews that are kept, one for Studio and one for Batch
RUN_FRAMES = 2
# facefusion's video content check reports its running result as "rate = <percent>", above 10 the target is blocked
CONTENT_RATE_PATTERN = re.compile(r'rate = ([\d.]+)')
CONTENT_RATE_LIMIT = 10.0
# content_check.py prints one of these per target
CONTENT_RESULT_PREFIX = 'CONTENT_RESULT '
# what preview_worker.py prints once it has started
WORKER_READY_LINE = 'Preview worker ready'
CONTENT_CHECK_DIR = os.path.join(PREVIEW_DIR, 'nsfw_check')
# the video a gif target is previewed from, the same one gif_run.py makes for a whole run
GIF_VIDEO_DIR = os.path.join(PREVIEW_DIR, 'gif_video')
# the last line of a python traceback, an error facefusion logs itself, or a command line mistake
EXCEPTION_PATTERN = re.compile(r'^[\w.]*(Error|Exception)\b(:|$)')
FACEFUSION_ERROR_PATTERN = re.compile(r'^\[[\w.]+\] .*\b(failed|not found|not installed|not supported|could not be loaded|not implemented)\b')
USAGE_ERROR_PATTERN = re.compile(r'^\S+\.py: error: ')
# what a preview takes before there is a time of its own to go by, a warm one runs on models the worker already loaded
PREVIEW_SECONDS = { 'preview_seconds': 6.0, 'preview_seconds_warm': 2.0, 'batch_preview_seconds': 5.0, 'batch_preview_seconds_warm': 1.5 }


def is_error_line(line : str) -> bool:
	"""also any line facefusion printed in red, its error level, whatever it says"""
	return line in RED_LINES or bool(EXCEPTION_PATTERN.match(line) or FACEFUSION_ERROR_PATTERN.match(line) or USAGE_ERROR_PATTERN.match(line))


MISSING_MODULE_PATTERN = re.compile(r"No module named '([\w.]+)'")
MISSING_FILE_PATTERN = re.compile(r"No such file or directory: '([^']+)'")
# the names people know the python packages by
PACKAGE_NAMES = { 'cv2': 'OpenCV', 'onnxruntime': 'ONNX Runtime', 'numpy': 'NumPy', 'PySide6': 'PySide6', 'PIL': 'Pillow' }


def describe_error(line : str) -> Optional[Tuple[str, str]]:
	"""why an error line happened and what fixes it, in plain words, for the errors people can fix themselves"""
	lowered = line.lower()
	missing_module = MISSING_MODULE_PATTERN.search(line)
	if missing_module:
		module = missing_module.group(1).split('.')[0]
		name = PACKAGE_NAMES.get(module)
		return 'The Python environment is missing the "%s" package%s, so the FaceFusion install did not finish.' % (module, ' (%s)' % name if name and name != module else ''), \
			('Install FaceFusion again: Install FaceFusion v4 on the FaceFusion page.' if FACEFUSION_MANAGEMENT else 'Install the missing package in FaceFusion\'s Python environment, or install FaceFusion again.')
	if line.startswith('PermissionError') or '[errno 13]' in lowered:
		return 'Saving there was not allowed.', 'Choose another output folder, such as Videos or Documents, or close the file if it is open in another app.'
	if '[errno 28]' in lowered or 'no space left' in lowered:
		return 'The drive is full.', 'Free some space or choose an output folder on another drive.'
	if 'out of memory' in lowered or 'failed to allocate' in lowered or 'bad allocation' in lowered or line.startswith('MemoryError'):
		return 'Ran out of memory.', 'Try fewer execution threads, a smaller video or closing other apps.'
	missing_file = MISSING_FILE_PATTERN.search(line)
	if line.startswith('FileNotFoundError') or missing_file:
		return 'A file it needs is missing%s.' % (': ' + missing_file.group(1) if missing_file else ''), 'Check that the file was not moved, renamed or deleted, then choose it again.'
	if 'error 126' in lowered or ('cudaexecutionprovider' in lowered and ('not available' in lowered or 'failed' in lowered)):
		return 'The graphics card could not be used through CUDA.', 'Update the NVIDIA driver, or pick another execution provider in the options.'
	if USAGE_ERROR_PATTERN.match(line):
		return 'FaceFusion did not accept one of the options.', 'Change or reset the option the line above names.'
	return None


def folder_is_writable(folder : str) -> bool:
	try:
		os.makedirs(folder, exist_ok = True)
		# one try, tempfile.mkstemp retries thousands of times on windows when access is denied
		path = os.path.join(folder, '.ffstudio-%s.tmp' % uuid.uuid4().hex)
		with open(path, 'xb'):
			pass
		os.remove(path)
		return True
	except OSError:
		return False


def is_number(value : Any) -> bool:
	try:
		float(value)
		return not isinstance(value, bool)
	except (TypeError, ValueError):
		return False


def checked_value(option : Dict[str, Any], value : Any) -> Any:
	"""a stored value as the option can take it: a list keeps the choices the installed facefusion still has. the default in
	place of a list with none of them left, or of a value of another kind"""
	default = option.get('default')
	default = list(default) if isinstance(default, list) else default
	numbers = option.get('type') in [ 'int', 'float' ]
	if not option.get('multiple'):
		return default if isinstance(value, (list, dict)) or numbers and value is not None and not is_number(value) else value
	if value is None or value == []:
		return value
	if not isinstance(value, list):
		return default
	if option.get('choices'):
		choices = [ str(choice) for choice in option.get('choices') ]
		return [ item for item in value if str(item) in choices ] or default
	if numbers and not all(is_number(item) for item in value):
		return default
	# a padding or a color has one number per side or channel
	if option.get('range') and isinstance(default, list) and len(value) != len(default):
		return default
	return value


def load_values(schema : Optional[Schema], stored : Dict[str, Any]) -> Dict[str, Any]:
	"""a value for every option, the stored one unless it no longer exists in the installed facefusion"""
	values : Dict[str, Any] = {}
	if schema:
		for dest, option in schema.options.items():
			# a run sets its own face maps, facefusion's '0:0 to 0' kept here would replace the reference position of every run
			if dest in [ 'face_selector_maps', 'face_swapper_maps' ]:
				continue
			values[dest] = stored.get(dest, option.get('default'))
			# nothing saved from when the option had no default, as Age once was, is the default it has now
			if values.get(dest) is None:
				values[dest] = option.get('default')
		# one processor is always on, a list saved empty before that rule starts again on facefusion's own, face swapper
		if 'processors' in values and not values.get('processors'):
			values['processors'] = list(schema.options.get('processors', {}).get('default') or [])
		for dest in list(values):
			resolved = schema.resolve(dest, values)
			value = values[dest] = checked_value(resolved, values.get(dest))
			if resolved.get('choices') and value is not None and not resolved.get('multiple'):
				if str(value) not in [ str(choice) for choice in resolved.get('choices') ]:
					values[dest] = resolved.get('default')
	return values


class BackgroundWork(QObject):
	"""runs slow file work, such as making a video copy, off the ui thread so the window does not stall, and hands the
	result back on the ui thread"""
	done = Signal(object, object)

	def __init__(self, parent : Optional[QObject] = None) -> None:
		super().__init__(parent)
		self.done.connect(self.on_done)

	def run(self, work : Callable[[], Any], then : Callable[[Any], None], fallback : Any = None) -> None:
		def target() -> None:
			try:
				result = work()
			except Exception:
				result = fallback
			self.done.emit(then, result)

		threading.Thread(target = target, daemon = True).start()

	def on_done(self, then : Callable[[Any], None], result : Any) -> None:
		then(result)


class Session(QObject):
	"""shared state between pages: config, option schema, option values and the process runner"""
	# where the order of the processor buttons is kept
	ORDER_KEY = 'processor_order'
	schema_changed = Signal()
	schema_loading = Signal(bool)
	value_changed = Signal(str, object)
	favorites_changed = Signal()
	# a preset was saved or deleted, every page's preset list shows it
	presets_changed = Signal()
	busy_changed = Signal(bool, str)
	notify = Signal(str, str, str)
	# owner, one result per target, exit code
	content_checked = Signal(str, list, int)
	# a batch keeps facefusion from its first check to its last output, other pages wait for it to end
	batch_running_changed = Signal(bool)
	# runner, exit code, seconds: a run ended, heard before any page's own finished slot, so Console writes how it ended
	# before a page starts the next command from its slot
	run_ended = Signal(object, int, float)
	# processors were hidden or shown again in Settings
	processors_shown_changed = Signal()

	def __init__(self) -> None:
		super().__init__()
		self.config = AppConfig()
		self.config.on_save_failed = lambda: self.notify.emit('warning', 'Settings not saved', 'Another program is using StudioFF\'s settings file, or the drive is full. Your changes are kept while StudioFF is open and saved as soon as that works again.')
		# counts the times StudioFF was started, removed sources can be restored in the start they left and the next one
		self.start_number = int(self.config.get('start_number') or 0) + 1
		self.config.set('start_number', self.start_number)
		self.schema : Optional[Schema] = Schema.load()
		self.values : Dict[str, Any] = {}
		self.runner = ProcessRunner(self)
		# keeps the models of the last preview loaded for the next one
		self.preview_worker = PreviewWorker(self)
		self.preview_worker.set_idle_minutes(int(self.config.get('preview_keep_loaded_minutes')))
		self.preview_warm = False
		self.task = ''
		# a preview shows its progress on its own page's preview card, not in Studio's run bar
		self.task_is_preview = False
		self.python_version : Optional[str] = None
		self.schema_runner = ProcessRunner(self)
		# connected first, slots run in the order they were connected
		for runner in [ self.runner, self.schema_runner ]:
			runner.finished.connect(lambda exit_code, elapsed, runner = runner: self.run_ended.emit(runner, exit_code, elapsed))
		self.schema_runner.finished.connect(self.on_schema_finished)
		self.schema_log : List[str] = []
		self.schema_runner.log.connect(self.schema_log.append)
		self.runner.finished.connect(self.on_runner_finished)
		self.runner.started.connect(self.on_runner_started)
		self.runner.progress.connect(self.on_runner_progress)
		self.runner.log.connect(self.on_runner_log)
		self.facefusion_running = False
		# the output file of the running facefusion, its temp folder is named after it
		self.facefusion_output = ''
		# what the current run said, used to explain a failure that facefusion does not explain itself
		self.content_rate = 0.0
		self.run_messages : List[str] = []
		# the page that started the running nsfw check, and what it found so far
		self.content_check_owner = ''
		self.content_results : List[Dict[str, Any]] = []
		self.batch_running = False
		self.background = BackgroundWork(self)
		# the gifs whose video is being made, with what waits for it, and the ones it could not be made of
		self.gif_waiting : Dict[str, List[Tuple[Callable[[], None], Optional[Callable[[], bool]]]]] = {}
		self.gif_failed : set = set()
		# the last frames read for previews by run_frame_key, and what waits for one that is being read
		self.run_frames : 'OrderedDict[tuple, Any]' = OrderedDict()
		self.frame_waiting : Dict[tuple, List[Tuple[Callable[[], None], Optional[Callable[[], bool]]]]] = {}
		self.autosave_timer = QTimer(self)
		self.autosave_timer.setInterval(AUTOSAVE_SECONDS * 1000)
		self.autosave_timer.timeout.connect(self.autosave)
		# the installed facefusion commit and when it was read
		self.commit = ''
		self.commit_read = float('-inf')
		self.init_values()

	# configuration

	@property
	def facefusion_root(self) -> str:
		return self.config.get('facefusion_root') or ''

	@property
	def python_path(self) -> str:
		return self.config.get('python_path') or ''

	def is_configured(self) -> bool:
		return is_facefusion_root(self.facefusion_root) and os.path.isfile(self.python_path)

	def facefusion_change(self) -> str:
		"""the facefusion commit for the tags results are remembered by, so another facefusion makes them anew. empty on the
		commit StudioFF first saw, which keeps the results remembered before their tags had one"""
		if time.monotonic() - self.commit_read > COMMIT_SECONDS:
			self.commit_read = time.monotonic()
			self.commit = read_facefusion_commit(self.facefusion_root) if self.facefusion_root else ''
		if self.commit and not self.config.get('first_facefusion_commit'):
			self.config.set('first_facefusion_commit', self.commit)
		return self.commit if self.commit != self.config.get('first_facefusion_commit') else ''

	def facefusion_video(self, path : str) -> str:
		"""the video facefusion runs on for a gif (made once and kept, see gif_run.py), the path itself for any other file,
		empty when the gif cannot be turned into one"""
		if extension(path) not in GIF_EXTENSIONS:
			return path
		if path in self.gif_failed:
			return ''
		ffmpeg = shutil.which('ffmpeg', path = create_process_environment(self.python_path).value('PATH'))
		return (gif_as_video(ffmpeg, path, GIF_VIDEO_DIR) or '') if ffmpeg else ''

	def facefusion_video_ready(self, path : str) -> bool:
		"""whether facefusion_video answers at once, rather than make a gif's video on the ui thread"""
		if extension(path) not in GIF_EXTENSIONS or path in self.gif_failed:
			return True
		video_path = gif_video_path(path, GIF_VIDEO_DIR)
		return not video_path or os.path.isfile(video_path)

	def prepare_facefusion_video(self, path : str, then : Callable[[], None], wanted : Optional[Callable[[], bool]] = None) -> None:
		"""calls then once facefusion_video answers at once: right away, or once the gif's video is made off the ui thread.
		then is called once however often it is asked for meanwhile, and not at all when wanted says no by then"""
		if self.facefusion_video_ready(path):
			then()
			return
		if path in self.gif_waiting:
			# its video is being made already
			if then not in [ waiting for waiting, _ in self.gif_waiting[path] ]:
				self.gif_waiting[path].append((then, wanted))
			return
		self.gif_waiting[path] = [ (then, wanted) ]
		self.notify.emit('info', 'Preparing the GIF', 'Turning %s into a video for FaceFusion…' % os.path.basename(path))
		self.background.run(lambda: self.facefusion_video(path), lambda video: self.on_gif_video(path, video), '')

	def on_gif_video(self, path : str, video : str) -> None:
		if not video:
			self.gif_failed.add(path)
		Session.call_waiting(self.gif_waiting.pop(path, []))

	@staticmethod
	def call_waiting(waiting : List[Tuple[Callable[[], None], Optional[Callable[[], bool]]]]) -> None:
		for then, wanted in waiting:
			try:
				if not wanted or wanted():
					then()
			except Exception:
				# one waiting page failing must not leave the others waiting for good
				traceback.print_exc()

	def convert_files(self, paths : List[str], then : Callable[[List[str]], None], quiet : bool = False) -> None:
		"""calls then with the usable_path of each file: right away when no copy has to be made, else once the copies
		are made off the ui thread"""
		if not needs_conversion(paths):
			then([ usable_path(path) for path in paths ])
			return
		if not quiet:
			converting = [ path for path in paths if needs_conversion([ path ]) ]
			name = os.path.basename(converting[0]) if len(converting) == 1 else '(%d) files' % len(converting)
			self.notify.emit('info', 'Converting', 'Making a copy of %s that FaceFusion can read…' % name)
		self.background.run(lambda: [ usable_path(path) for path in paths ], then, list(paths))

	def run_frame(self, path : str, frame_index : int, shown_frame : Optional[Any]) -> Optional[Any]:
		"""the frame a preview runs on: a video or gif frame as facefusion itself reads it in a whole run, so the preview's
		nsfw verdict matches the run's. the shown frame when that cannot be read, or when it comes out another shape,
		such as a turned phone video that facefusion's reader would scramble"""
		key = self.run_frame_key(path, frame_index)
		if not key:
			return shown_frame
		if key not in self.run_frames:
			self.keep_run_frame(key, self.read_run_frame(path, frame_index))
		frame = self.run_frames.get(key)
		if frame is None:
			return shown_frame
		if shown_frame is not None:
			# a gif's video is padded to even sizes
			if any(abs(size - shown_size) > 1 for size, shown_size in zip(frame.shape[:2], shown_frame.shape[:2])):
				return shown_frame
		return frame

	def run_frame_key(self, path : str, frame_index : int) -> Optional[tuple]:
		"""what run_frame keeps a frame under, None for a target it uses the shown frame of"""
		if media_kind(path) != 'video' or not os.path.isfile(self.python_path):
			return None
		try:
			return path, os.path.getmtime(path), frame_index
		except OSError:
			return None

	def read_run_frame(self, path : str, frame_index : int) -> Optional[Any]:
		return read_facefusion_frame(path, frame_index, create_process_environment(self.python_path).value('PATH'), GIF_VIDEO_DIR)

	def keep_run_frame(self, key : tuple, frame : Optional[Any]) -> None:
		self.run_frames[key] = frame
		self.run_frames.move_to_end(key)
		while len(self.run_frames) > RUN_FRAMES:
			self.run_frames.popitem(last = False)

	def run_frame_ready(self, path : str, frame_index : int) -> bool:
		"""whether run_frame answers at once, rather than run ffmpeg on the ui thread"""
		key = self.run_frame_key(path, frame_index)
		return not key or key in self.run_frames

	def prepare_run_frame(self, path : str, frame_index : int, then : Callable[[], None], wanted : Optional[Callable[[], bool]] = None) -> None:
		"""calls then once run_frame answers at once, like prepare_facefusion_video"""
		key = self.run_frame_key(path, frame_index)
		if not key or key in self.run_frames:
			then()
			return
		if key in self.frame_waiting:
			if then not in [ waiting for waiting, _ in self.frame_waiting[key] ]:
				self.frame_waiting[key].append((then, wanted))
			return
		self.frame_waiting[key] = [ (then, wanted) ]
		self.background.run(lambda: self.read_run_frame(path, frame_index), lambda frame: self.on_run_frame(key, frame))

	def on_run_frame(self, key : tuple, frame : Optional[Any]) -> None:
		self.keep_run_frame(key, frame)
		Session.call_waiting(self.frame_waiting.pop(key, []))

	def check_python(self) -> Optional[str]:
		# a gif that failed because ffmpeg was missing gets another try once the environment changes
		self.gif_failed.clear()
		self.run_frames.clear()
		self.python_version = probe_python_version(self.python_path) if os.path.isfile(self.python_path) else None
		return self.python_version

	def python_supported(self) -> bool:
		return version_tuple(self.python_version) >= MINIMUM_PYTHON

	def save(self, attempts : int = 5) -> None:
		self.store_options()
		self.config.save(attempts)

	def store_options(self) -> None:
		# without facefusion's options there are no values, storing that would lose the saved ones
		if self.schema:
			self.config.set('options', self.values)

	def autosave(self) -> None:
		self.store_options()
		self.config.save_if_changed()

	# option values

	def init_values(self) -> None:
		self.values = load_values(self.schema, self.config.get('options') or {})

	def set_value(self, dest : str, value : Any) -> None:
		self.values[dest] = value
		self.value_changed.emit(dest, value)

	def processors(self) -> List[str]:
		return list(self.values.get('processors') or [])

	def shown_processors(self) -> List[str]:
		"""the installed processors not hidden in Settings, at least one always shows"""
		installed = list(self.schema.processors) if self.schema else []
		hidden = self.config.get('hidden_processors') or []
		return [ name for name in installed if name not in hidden ] or installed[:1]

	def set_hidden_processors(self, hidden : List[str]) -> None:
		self.config.set('hidden_processors', list(hidden))
		self.config.save()
		self.processors_shown_changed.emit()

	# favorite options, shown again in their own box on the studio page

	def favorites(self) -> List[str]:
		return list(self.config.get('favorite_options') or [])

	def toggle_favorite(self, dest : str) -> None:
		favorites = self.favorites()
		if dest in favorites:
			favorites.remove(dest)
		else:
			favorites.append(dest)
		self.config.set('favorite_options', favorites)
		self.favorites_changed.emit()

	# schema

	def refresh_schema(self, force : bool = False) -> bool:
		if not self.is_configured():
			return False
		if not force and not schema_is_stale(self.schema, self.facefusion_root):
			return False
		if self.schema_runner.is_running():
			return True
		os.makedirs(DATA_DIR, exist_ok = True)
		self.schema_log.clear()
		script = os.path.join(APP_DIR, 'schema_dump.py')
		self.schema_loading.emit(True)
		self.schema_runner.start(self.python_path, [ script, self.facefusion_root, SCHEMA_FILE, 'facefusion.ini', facefusion_stamp(self.facefusion_root) ], self.facefusion_root, create_process_environment(self.python_path))
		return True

	def on_schema_finished(self, exit_code : int, _ : float) -> None:
		self.schema_loading.emit(False)
		if exit_code == 0:
			self.schema = Schema.load()
			self.init_values()
			self.schema_changed.emit()
			self.notify.emit('success', 'Options loaded', 'FaceFusion %s · %d options' % (self.schema.version, len(self.schema.options)))
		else:
			tail = '\n'.join(self.schema_log[-6:])
			self.notify.emit('error', 'Could not read FaceFusion options', tail or 'exit code %d' % exit_code)

	# running facefusion

	def set_batch_running(self, running : bool) -> None:
		if running != self.batch_running:
			self.batch_running = running
			self.batch_running_changed.emit(running)

	def set_task(self, task : str, preview : bool = False) -> None:
		self.task = task
		self.task_is_preview = preview and bool(task)
		self.busy_changed.emit(bool(task), task)

	def run_facefusion(self, task : str, command_args : List[str], script : str = 'facefusion.py', preview : bool = False, keep_loaded : bool = False) -> bool:
		"""a preview, or a run that keeps its models loaded for the next one such as a batch's, runs on the preview worker,
		everything else as a process of its own"""
		if self.runner.is_running():
			self.notify.emit('warning', 'Busy', 'FaceFusion is already running: ' + self.task)
			return False
		if not self.is_configured():
			self.notify.emit('error', 'FaceFusion not set up', 'Choose the FaceFusion folder and Python environment on the FaceFusion page.')
			return False
		self.save()
		# before set_task, the pages start their preview estimate when they hear that facefusion is busy
		self.preview_warm = preview and self.preview_worker.is_running()
		self.set_task(task, preview)
		self.facefusion_running = True
		# gif_run.py hands facefusion an output.mp4 of its own
		self.facefusion_output = 'output.mp4' if os.path.basename(script) == 'gif_run.py' else next((command_args[index + 1] for index in reversed(range(len(command_args) - 1)) if command_args[index] in [ '-o', '--output-path' ]), '')
		environment = create_process_environment(self.python_path)
		if (preview or keep_loaded) and os.path.basename(script) in [ 'facefusion.py', 'gif_run.py' ] and self.preview_worker.is_usable(self.python_path, self.facefusion_root):
			# Stop on a whole run quits the worker, it would go on making the run unseen
			return self.runner.start_on_worker(self.preview_worker, self.python_path, [ script ] + command_args, self.facefusion_root, environment, keeps_on_stop = preview)
		if not preview:
			# a whole run needs the memory the preview models take
			self.preview_worker.stop()
		return self.runner.start(self.python_path, [ script ] + command_args, self.facefusion_root, environment)

	def preview_key(self, name : str) -> str:
		"""the name the time of the preview that just started is kept under, previews on loaded models take far less"""
		return name + '_warm' if self.preview_warm else name

	def expected_preview_seconds(self, key : str) -> float:
		return float(self.config.get(key) or PREVIEW_SECONDS.get(key) or PREVIEW_SECONDS.get('preview_seconds'))

	def remember_preview_seconds(self, key : str, elapsed : float) -> None:
		# a running average, so one slow preview (a model download) does not throw the estimate off for good
		stored = self.config.get(key)
		self.config.set(key, round(elapsed if not stored else 0.6 * stored + 0.4 * elapsed, 2))

	def on_runner_started(self, _ : str) -> None:
		self.content_rate = 0.0
		self.run_messages = []

	def on_runner_progress(self, title : str, _ : float, status : str) -> None:
		match = CONTENT_RATE_PATTERN.search(status) if title == 'analysing' else None
		if match:
			# the last rate decides, the running one starts high when an early checked frame is flagged
			self.content_rate = float(match.group(1))

	def on_runner_log(self, line : str) -> None:
		if line.startswith(CONTENT_RESULT_PREFIX):
			try:
				self.content_results.append(json.loads(line[len(CONTENT_RESULT_PREFIX):]))
			except ValueError:
				pass
		# a preview that starts the worker gets its ready line too, it says nothing about the run
		elif not re.match(r'\[\w+\] processing step \d+ of \d+$', line) and line != WORKER_READY_LINE:
			self.run_messages.append(line)

	def run_error(self) -> Optional[str]:
		"""the line that best explains why the last run failed, a python exception wins over facefusion's own summary"""
		errors = [ line for line in self.run_messages if is_error_line(line) ]
		exceptions = [ line for line in errors if EXCEPTION_PATTERN.match(line) ]
		return (exceptions or errors or [ None ])[-1]

	def describe_run_error(self) -> Tuple[str, str]:
		"""a short status and a notification text for a failed run"""
		line = self.run_error()
		if not line:
			return 'Failed', 'See Console for the full log.'
		described = describe_error(line)
		short = line if len(line) <= 160 else line[:157] + '…'
		return 'Failed: ' + (described[0].rstrip('.') if described else short), (' '.join(described) + '\n' if described else '') + short + '\nSee Console for the full log.'

	def nsfw_block_message(self, image_target : bool) -> Optional[str]:
		"""explains a failed run that was stopped by facefusion's nsfw content check

		facefusion exits with code 1 and prints no error when its content check blocks a target.
		a video shows the check's rate in its progress line, which is proof enough,
		an image shows nothing at all, so a failure without any message only suggests a block
		and the caller confirms it with run_content_check
		"""
		if self.content_rate > CONTENT_RATE_LIMIT:
			return "FaceFusion's NSFW filter found explicit content in %.0f%% of the checked frames (the limit is 10%%) and refused to process this video." % min(self.content_rate, 100)
		if image_target and not self.run_messages:
			return "FaceFusion stopped without giving a reason, which usually means its NSFW filter refused the target image."
		return None

	def nsfw_block_is_certain(self) -> bool:
		return self.content_rate > CONTENT_RATE_LIMIT

	def run_content_check(self, owner : str, targets : List[str], trim_start : Optional[int] = None, trim_end : Optional[int] = None) -> bool:
		"""runs facefusion's own nsfw check on the targets without processing them, content_checked reports back to the owner"""
		if not self.is_configured():
			self.notify.emit('error', 'FaceFusion not set up', 'Choose the FaceFusion folder and Python environment on the FaceFusion page.')
			return False
		if self.runner.is_running():
			self.notify.emit('warning', 'Busy', 'Already running: ' + self.task)
			return False
		shutil.rmtree(CONTENT_CHECK_DIR, ignore_errors = True)
		self.content_check_owner = owner
		self.content_results = []
		providers = ','.join(self.values.get('execution_providers') or [])
		device_ids = ','.join(str(device_id) for device_id in self.values.get('execution_device_ids') or [])
		trim = [ str(trim_start if trim_start is not None else -1), str(trim_end if trim_end is not None else -1) ]
		args = [ os.path.join(APP_DIR, 'content_check.py'), CONTENT_CHECK_DIR, providers, device_ids ] + trim + [ '--' ] + targets
		task = 'NSFW check: ' + (os.path.basename(targets[0]) if len(targets) == 1 else '%d targets' % len(targets))
		return self.run_python(task, args, self.facefusion_root)

	def on_runner_finished(self, exit_code : int, _ : float) -> None:
		if self.facefusion_running and exit_code != 0:
			self.clear_facefusion_temp()
		self.facefusion_running = False
		self.set_task('')
		if self.content_check_owner:
			owner, self.content_check_owner = self.content_check_owner, ''
			self.content_checked.emit(owner, list(self.content_results), exit_code)

	def facefusion_temp_dir(self) -> str:
		# mirrors facefusion: <temp_path>/<sha1 of the machine id>/facefusion/<output name>/
		temp_path = self.values.get('temp_path') or tempfile.gettempdir()
		return os.path.join(temp_path, hashlib.sha1(str(uuid.getnode()).encode()).hexdigest(), 'facefusion')

	def clear_facefusion_temp(self) -> None:
		# facefusion removes its extracted frames itself, except when Stop kills it or it crashes
		# only the folder of this run, other facefusion instances share the parent folder
		name = os.path.splitext(os.path.basename(self.facefusion_output))[0]
		if name:
			shutil.rmtree(os.path.join(self.facefusion_temp_dir(), name), ignore_errors = True)

	def clear_preview_files(self) -> None:
		shutil.rmtree(PREVIEW_DIR, ignore_errors = True)

	def run_python(self, task : str, args : List[str], working_dir : str, python_path : Optional[str] = None, preview : bool = False) -> bool:
		if self.runner.is_running():
			self.notify.emit('warning', 'Busy', 'Already running: ' + self.task)
			return False
		python_path = python_path or self.python_path
		self.set_task(task, preview)
		return self.runner.start(python_path, args, working_dir, create_process_environment(python_path))

	def run_program(self, task : str, program : str, args : List[str], working_dir : str, environment = None) -> bool:
		if self.runner.is_running():
			self.notify.emit('warning', 'Busy', 'Already running: ' + self.task)
			return False
		self.set_task(task)
		return self.runner.start(program, args, working_dir, environment)

	def option_args(self, values : Optional[Dict[str, Any]] = None, groups : Optional[List[str]] = None) -> List[str]:
		if not self.schema:
			return []
		values = values if values is not None else self.values
		# no quiet stand-in, the run gets exactly the processors the buttons show
		args = [ '--processors' ] + list(values.get('processors') or [])
		return args + build_option_args(self.schema, values, groups)

	def option_values(self, values : Optional[Dict[str, Any]] = None, keep_defaults : bool = False) -> Dict[str, Any]:
		"""the values facefusion's api state gets, by dest, with the processors the buttons show"""
		if not self.schema:
			return {}
		values = values if values is not None else self.values
		return dict(effective_option_values(self.schema, values, keep_defaults = keep_defaults), processors = list(values.get('processors') or []))


class OptionStore(QObject):
	"""a page's own set of option values, shown and edited like the session's but kept apart from them

	option panels take it in place of the session, favorites and the schema stay shared
	"""
	value_changed = Signal(str, object)
	# the values were loaded again, panels rebuild their rows
	schema_changed = Signal()

	def __init__(self, session : Session, values_key : str, order_key : str, defaults : Optional[Dict[str, Any]] = None) -> None:
		super().__init__(session)
		self.session = session
		self.config = session.config
		self.values_key = values_key
		self.ORDER_KEY = order_key
		# the page's own defaults in place of facefusion's, Batch starts in Many mode
		self.defaults : Dict[str, Any] = dict(defaults or {})
		self.favorites_changed = session.favorites_changed
		self.values : Dict[str, Any] = {}
		self.init_values()
		session.schema_changed.connect(self.on_schema_changed)

	@property
	def schema(self) -> Optional[Schema]:
		return self.session.schema

	def init_values(self) -> None:
		# the first time they start as a copy of the session's values, with the page's own defaults
		stored = self.config.get(self.values_key)
		self.load(stored or dict(self.session.values, **self.defaults))

	def load(self, values : Dict[str, Any]) -> None:
		# rows keep a reference to this dict, so it is filled again rather than replaced
		self.values.clear()
		self.values.update(load_values(self.schema, values))
		# before facefusion's options are read there are no values, storing that would lose the page's own defaults
		if self.schema:
			self.config.set(self.values_key, dict(self.values))

	def on_schema_changed(self) -> None:
		self.init_values()
		self.schema_changed.emit()

	def copy_from(self, values : Dict[str, Any], order : List[str]) -> None:
		# the options with a page default of their own stay as they are, Studio's Reference mode would not suit a batch
		self.load(dict(values, **{ dest: self.values.get(dest) for dest in self.defaults if dest in self.values }))
		self.config.set(self.ORDER_KEY, list(order))
		self.schema_changed.emit()

	def set_value(self, dest : str, value : Any) -> None:
		self.values[dest] = value
		self.config.set(self.values_key, dict(self.values))
		self.value_changed.emit(dest, value)

	def processors(self) -> List[str]:
		return list(self.values.get('processors') or [])

	def favorites(self) -> List[str]:
		return self.session.favorites()

	def toggle_favorite(self, dest : str) -> None:
		self.session.toggle_favorite(dest)


def app_python() -> str:
	return sys.executable
