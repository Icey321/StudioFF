import hashlib
import os
import re
import tempfile
import time
from typing import Any, Dict, List, Optional

from PySide6.QtCore import QStandardPaths, QTimer, Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication, QFileDialog, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import BodyLabel, CaptionLabel, CheckBox, ComboBox, FlowLayout, FluentIcon, MessageBox, PrimaryPushButton, ProgressBar, PushButton, SingleDirectionScrollArea, StrongBodyLabel, SubtitleLabel

from ffstudio.benchmark_report import RESOLUTIONS, best_earlier, format_processors, make_font, render_report
from ffstudio.benchmark_results import OLD_SETTINGS_NOTE, RunHistory, RunTiles, format_when
from ffstudio.benchmark_widgets import FrameGrabber, FrameView, ResolutionTile, SpeedDial, read_still, video_frame_total
from ffstudio.hardware import HardwareProbe
from ffstudio.media import format_length
from ffstudio.pages.setup import form_row, section_card
from ffstudio.schema import Schema
from ffstudio.session import Session, load_values
from ffstudio.widgets import NumberBox, guard_wheel

MODES = { 'warm': 'Warm — models are loaded before timing starts', 'cold': 'Cold — caches are cleared before every cycle' }
DEFAULTS : Dict[str, Any] = { 'processors': [ 'face_swapper' ], 'resolutions': [ '240p', '540p', '1080p' ], 'mode': 'warm', 'cycles': 3, 'provider': None, 'threads': None, 'swapper_model': None }
# processors that say little about speed, or need settings of their own to do anything
LEFT_OUT_PROCESSORS = [ 'age_modifier', 'face_debugger', 'face_editor', 'frame_colorizer', 'lip_syncer' ]
# facefusion prints its result table as │ target_path │ cycle_count │ average_run │ fastest_run │ slowest_run │ relative_fps │
ROW_PATTERN = re.compile(r'│\s*(?P<target>\S*target-(?P<resolution>\d+p)\.\w+)\s*│\s*(?P<cycles>\d+)\s*│\s*(?P<average>[\d.]+)\s*│\s*(?P<fastest>[\d.]+)\s*│\s*(?P<slowest>[\d.]+)\s*│\s*(?P<fps>[\d.]+)\s*│')
RATE_PATTERN = re.compile(r'([\d.]+)\s*frame/s')
# where each stage of one run sits within that run on the overall progress bar
STAGE_SPAN = { 'Checking content': (0.0, 0.03), 'Extracting frames': (0.03, 0.06), 'Processing frames': (0.06, 0.92), 'Merging video': (0.92, 0.97), 'Adding audio': (0.97, 1.0) }
HISTORY_LIMIT = 200
SWAPPED_COLOR = '#2fa86b'
ORIGINAL_COLOR = '#5f6670'


def output_path(resolution : str) -> str:
	"""where facefusion's benchmark writes the video of one resolution, it leaves it there"""
	target_path = '.assets/examples/target-%s.mp4' % resolution
	return os.path.join(tempfile.gettempdir(), hashlib.sha1(target_path.encode()).hexdigest() + '.mp4')


def benchmark_values(schema : Schema, settings : Dict[str, Any]) -> Dict[str, Any]:
	"""facefusion's own defaults with the Test card's choices on top, Studio's options never count, so results stay comparable"""
	values = load_values(schema, {})
	values['processors'] = list(settings.get('processors') or [])
	if 'face_swapper' in values.get('processors') and settings.get('swapper_model'):
		values['face_swapper_model'] = settings.get('swapper_model')
		# options whose choices follow the model (pixel boost) take the picked model's default
		for dest in schema.dependencies:
			resolved = schema.resolve(dest, values)
			choices = resolved.get('choices')
			if choices and values.get(dest) not in choices:
				values[dest] = resolved.get('default') if resolved.get('default') in choices else choices[0]
	if settings.get('provider'):
		values['execution_providers'] = [ settings.get('provider') ]
	if 'execution_thread_count' in schema.options and settings.get('threads'):
		values['execution_thread_count'] = settings.get('threads')
	# the progress steps are read from facefusion's info messages
	if values.get('log_level') in ('error', 'warn'):
		values['log_level'] = 'info'
	return values


class BenchmarkPage(QWidget):
	def __init__(self, session : Session, parent : Optional[QWidget] = None) -> None:
		super().__init__(parent)
		self.setObjectName('benchmark')
		self.session = session
		self.running = False
		self.rows : List[Dict[str, Any]] = []
		self.run_settings : Dict[str, Any] = {}
		self.probe : Optional[HardwareProbe] = None
		self.probed = False
		self.hardware : Dict[str, str] = {}
		# progress of the current benchmark, facefusion runs every resolution (warm up +) cycles times
		self.run_total = 0
		self.runs_done = 0
		self.stage = ''
		self.stage_ratio = 0.0
		self.stage_status = ''
		self.started_at = 0.0
		self.elapsed_timer = QTimer(self)
		self.elapsed_timer.setInterval(1000)
		self.elapsed_timer.timeout.connect(self.refresh_status)
		# the live panel: when the current run started, the timed run lengths per resolution, the swapped frames shown
		self.run_started : Optional[float] = None
		self.timed_runs : Dict[str, List[float]] = {}
		self.tiles : Dict[str, ResolutionTile] = {}
		self.grabbers : List[FrameGrabber] = []
		self.grab_seconds : List[float] = []
		self.frames : List[Any] = []
		self.original_frames : List[Any] = []
		self.frame_index = 0
		self.frame_resolution = ''
		self.frame_total = 0
		self.original_shown = False
		self.slideshow = QTimer(self)
		self.slideshow.setInterval(1000)
		self.slideshow.timeout.connect(self.next_frame)
		stored = dict(DEFAULTS)
		stored.update(session.config.get('benchmark') or {})

		root = QVBoxLayout(self)
		root.setContentsMargins(24, 16, 24, 16)
		root.setSpacing(12)
		root.addWidget(SubtitleLabel('Benchmark', self))
		scroll = SingleDirectionScrollArea(self, Qt.Orientation.Vertical)
		scroll.setWidgetResizable(True)
		scroll.enableTransparentBackground()
		content = QWidget()
		content.setStyleSheet('background: transparent')
		layout = QVBoxLayout(content)
		layout.setContentsMargins(0, 0, 10, 0)
		layout.setSpacing(12)
		scroll.setWidget(content)
		root.addWidget(scroll, 1)

		# system info
		hardware_card, hardware_layout = section_card('System Info', '', content)
		self.hardware_layout = QVBoxLayout()
		self.hardware_layout.setSpacing(6)
		hardware_layout.addLayout(self.hardware_layout)
		self.hardware_labels : Dict[str, BodyLabel] = {}
		for name in [ 'Operating System', 'GPU', 'CPU', 'Memory', 'Python', 'ONNX Runtime', 'FFmpeg', 'FaceFusion' ]:
			value = BodyLabel('…', hardware_card)
			value.setWordWrap(True)
			value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
			self.hardware_labels[name] = value
			self.hardware_layout.addLayout(form_row(name, [ value ], hardware_card))
		layout.addWidget(hardware_card)

		# settings
		card, form = section_card('Test', 'Runs FaceFusion\'s own benchmark on its example videos and times the whole run, including reading frames, the processors and writing the video. Everything not listed here uses FaceFusion\'s default settings, never Studio\'s, so results stay comparable over time. The first run downloads all example videos (240p to 2160p) into the FaceFusion folder.', content)
		self.processor_widget = QWidget(card)
		self.processor_flow = FlowLayout(self.processor_widget, needAni = False)
		self.processor_flow.setContentsMargins(0, 0, 0, 0)
		self.processor_flow.setHorizontalSpacing(16)
		self.processor_flow.setVerticalSpacing(6)
		self.processor_boxes : Dict[str, CheckBox] = {}
		self.selected_processors = [ name for name in stored.get('processors') or [] if name not in LEFT_OUT_PROCESSORS ] or list(DEFAULTS.get('processors'))
		form.addLayout(form_row('Processors', [ self.processor_widget ], card))

		self.model_row = QWidget(card)
		self.model_combo = ComboBox(self.model_row)
		self.model_combo.setFixedWidth(260)
		self.model_combo.currentIndexChanged.connect(self.save_settings)
		self.model_hint = self.hint('', self.model_row)
		model_layout = form_row('Face swapper model', [ self.model_combo, self.model_hint ], self.model_row)
		model_layout.setContentsMargins(0, 0, 0, 0)
		self.model_row.setLayout(model_layout)
		self.stored_model = stored.get('swapper_model')
		form.addWidget(self.model_row)

		resolution_widget = QWidget(card)
		resolution_flow = FlowLayout(resolution_widget, needAni = False)
		resolution_flow.setContentsMargins(0, 0, 0, 0)
		resolution_flow.setHorizontalSpacing(16)
		resolution_flow.setVerticalSpacing(6)
		self.resolution_boxes : Dict[str, CheckBox] = {}
		for resolution in RESOLUTIONS:
			box = CheckBox(resolution, resolution_widget)
			box.setChecked(resolution in stored.get('resolutions'))
			box.stateChanged.connect(self.save_settings)
			resolution_flow.addWidget(box)
			self.resolution_boxes[resolution] = box
		form.addLayout(form_row('Resolutions', [ resolution_widget ], card))

		self.mode_combo = ComboBox(card)
		self.mode_combo.setFixedWidth(420)
		for mode, text in MODES.items():
			self.mode_combo.addItem(text, userData = mode)
		self.mode_combo.setCurrentIndex(max(0, list(MODES).index(stored.get('mode')) if stored.get('mode') in MODES else 0))
		self.mode_combo.currentIndexChanged.connect(self.save_settings)
		form.addLayout(form_row('Mode', [ self.mode_combo ], card))

		self.cycle_spin = NumberBox(card)
		self.cycle_spin.setRange(1, 10)
		self.cycle_spin.setValue(int(stored.get('cycles') or 3))
		self.cycle_spin.setFixedWidth(96)
		self.cycle_spin.valueChanged.connect(self.save_settings)
		guard_wheel(self.cycle_spin)
		form.addLayout(form_row('Cycles', [ self.cycle_spin, self.hint('timed runs per resolution, the results show their average', card) ], card))

		self.thread_spin = NumberBox(card)
		self.thread_spin.setRange(1, 32)
		self.thread_spin.setFixedWidth(96)
		self.stored_threads = stored.get('threads')
		self.thread_spin.valueChanged.connect(self.save_settings)
		guard_wheel(self.thread_spin)
		self.thread_hint = self.hint('', card)
		form.addLayout(form_row('Threads', [ self.thread_spin, self.thread_hint ], card))

		self.provider_combo = ComboBox(card)
		self.provider_combo.setFixedWidth(420)
		self.provider_combo.currentIndexChanged.connect(self.save_settings)
		self.stored_provider = stored.get('provider')
		form.addLayout(form_row('Execution provider', [ self.provider_combo ], card))

		buttons = QHBoxLayout()
		buttons.addSpacing(138)
		self.start_button = PrimaryPushButton(FluentIcon.SPEED_HIGH, 'Run Benchmark', card)
		self.start_button.clicked.connect(self.start)
		self.stop_button = PushButton(FluentIcon.CLOSE, 'Stop', card)
		self.stop_button.setEnabled(False)
		self.stop_button.clicked.connect(session.runner.stop)
		buttons.addWidget(self.start_button)
		buttons.addWidget(self.stop_button)
		buttons.addStretch(1)
		form.addLayout(buttons)
		progress_row = QHBoxLayout()
		progress_row.addSpacing(138)
		status = QVBoxLayout()
		status.setSpacing(4)
		self.status_label = StrongBodyLabel('', card)
		self.status_label.setWordWrap(True)
		self.detail_label = CaptionLabel('', card)
		self.detail_label.setWordWrap(True)
		self.progress = ProgressBar(card)
		self.progress.setRange(0, 1000)
		status.addWidget(self.status_label)
		status.addWidget(self.detail_label)
		status.addWidget(self.progress)
		progress_row.addLayout(status, 1)
		form.addLayout(progress_row)
		layout.addWidget(card)

		# live: the test face, the original and the swapped frames, the speed and a tile per resolution
		self.live_card, live_layout = section_card('Live', 'The result appears when a resolution finishes, beside the same frame of the test video. The dial shows the speed of the frame processing alone, so it reads higher than the results, which time the whole run.', content)
		media = QHBoxLayout()
		media.setSpacing(14)
		face_column = QVBoxLayout()
		face_column.setSpacing(6)
		self.face_view = FrameView(self.live_card, square = True)
		face_column.addWidget(self.face_view)
		face_caption = CaptionLabel('Test face', self.live_card)
		face_caption.setTextColor('#707070', '#9a9a9a')
		face_column.addWidget(face_caption, 0, Qt.AlignmentFlag.AlignHCenter)
		face_column.addStretch(1)
		media.addLayout(face_column)
		arrow = SubtitleLabel('➜', self.live_card)
		arrow.setTextColor('#0067c0', '#4cc2ff')
		media.addWidget(arrow)
		self.frame_view = FrameView(self.live_card)
		media.addWidget(self.frame_view)
		self.equals_label = SubtitleLabel('=', self.live_card)
		self.equals_label.setTextColor('#0067c0', '#4cc2ff')
		self.result_view = FrameView(self.live_card)
		for widget in [ self.equals_label, self.result_view ]:
			# keeps its room while hidden, so nothing moves when the first result comes in
			policy = widget.sizePolicy()
			policy.setRetainSizeWhenHidden(True)
			widget.setSizePolicy(policy)
			media.addWidget(widget)
		self.show_result(False)
		self.dial = SpeedDial(self.live_card)
		media.addStretch(1)
		media.addWidget(self.dial, 0, Qt.AlignmentFlag.AlignVCenter)
		media.addStretch(1)
		live_layout.addLayout(media)
		self.tile_row = QHBoxLayout()
		self.tile_row.setSpacing(10)
		live_layout.addLayout(self.tile_row)
		self.live_card.hide()
		layout.addWidget(self.live_card)

		# results
		results_card, results_layout = section_card('', '', content)
		header = QHBoxLayout()
		header.setSpacing(8)
		header.addWidget(StrongBodyLabel('Results', results_card))
		header.addStretch(1)
		self.export_button = PushButton(FluentIcon.SHARE, 'Export Results', results_card)
		self.export_button.setToolTip('Save the selected runs as a JPG image for posting')
		self.export_button.clicked.connect(self.export_results)
		header.addWidget(self.export_button)
		self.delete_button = PushButton(FluentIcon.REMOVE, 'Delete Selected', results_card)
		self.delete_button.setToolTip('Delete the selected runs, after asking (the Delete key does the same)')
		self.delete_button.clicked.connect(self.delete_selected)
		header.addWidget(self.delete_button)
		self.clear_button = PushButton(FluentIcon.DELETE, 'Clear Results', results_card)
		self.clear_button.clicked.connect(self.clear_history)
		header.addWidget(self.clear_button)
		results_layout.addLayout(header)
		self.run_caption = self.hint('', results_card)
		self.run_caption.setFont(make_font(8.5, True))
		results_layout.addWidget(self.run_caption)
		self.run_tiles = RunTiles(results_card)
		results_layout.addWidget(self.run_tiles)
		self.run_note = self.hint('', results_card)
		self.run_note.setWordWrap(True)
		results_layout.addWidget(self.run_note)
		results_layout.addSpacing(10)
		self.history_scroll = SingleDirectionScrollArea(results_card, Qt.Orientation.Vertical)
		self.history_scroll.setWidgetResizable(True)
		self.history_scroll.enableTransparentBackground()
		self.run_history = RunHistory()
		self.run_history.selection_changed.connect(self.refresh_run)
		self.run_history.delete_pressed.connect(self.delete_selected)
		self.history_scroll.setWidget(self.run_history)
		results_layout.addWidget(self.history_scroll)
		self.history_hint = self.hint('Click a run to show it at the top. Hold Ctrl and click a second run to compare the two.', results_card)
		results_layout.addWidget(self.history_hint)
		layout.addWidget(results_card)
		layout.addStretch(1)

		session.schema_changed.connect(self.refresh_choices)
		session.processors_shown_changed.connect(self.refresh_choices)
		session.busy_changed.connect(lambda busy, _: self.start_button.setEnabled(not busy))
		session.runner.progress.connect(self.on_progress)
		session.runner.log.connect(self.on_log)
		session.runner.finished.connect(self.on_finished)
		self.refresh_choices()
		self.refresh_history()

	def hint(self, text : str, parent : QWidget) -> CaptionLabel:
		label = CaptionLabel(text, parent)
		label.setTextColor('#707070', '#9a9a9a')
		return label

	def showEvent(self, event) -> None:
		super().showEvent(event)
		if not self.probed:
			self.probed = True
			self.probe = HardwareProbe(self.session.python_path, self.session.facefusion_root)
			self.probe.probed.connect(self.on_probed)
			self.probe.start()

	def on_probed(self, info : Dict[str, str]) -> None:
		self.hardware = { name: info.get(name) or 'Unknown' for name in self.hardware_labels }
		for name, label in self.hardware_labels.items():
			label.setText(self.hardware.get(name))

	def default_value(self, dest : str) -> Any:
		"""facefusion's own default of an option, the first one of a list"""
		option = (self.session.schema.options.get(dest) if self.session.schema else None) or {}
		value = option.get('default')
		return (value or [ None ])[0] if isinstance(value, list) else value

	def refresh_model_hint(self) -> None:
		box = self.processor_boxes.get('face_swapper')
		used = bool(box and box.isChecked())
		self.model_combo.setEnabled(used)
		self.model_hint.setText(('FaceFusion\'s default is %s' % self.default_value('face_swapper_model')) if used else 'only used when face swapper is checked')

	def refresh_choices(self) -> None:
		schema = self.session.schema
		self.processor_flow.takeAllWidgets()
		self.processor_boxes = {}
		for processor in self.session.shown_processors():
			if processor in LEFT_OUT_PROCESSORS:
				continue
			box = CheckBox(processor.replace('_', ' '), self.processor_widget)
			box.setChecked(processor in self.selected_processors)
			box.stateChanged.connect(self.save_settings)
			self.processor_flow.addWidget(box)
			self.processor_boxes[processor] = box

		# the face swapper model, picked here so models can be compared
		model_choices = list(((schema.options.get('face_swapper_model') if schema else None) or {}).get('choices') or [])
		self.model_combo.blockSignals(True)
		self.model_combo.clear()
		for model in model_choices:
			self.model_combo.addItem(model, userData = model)
		current = self.stored_model if self.stored_model in model_choices else self.default_value('face_swapper_model')
		self.model_combo.setCurrentIndex(model_choices.index(current) if current in model_choices else 0)
		self.model_combo.blockSignals(False)
		self.model_row.setVisible(bool(model_choices) and 'face_swapper' in self.processor_boxes)
		self.refresh_model_hint()

		self.provider_combo.blockSignals(True)
		self.provider_combo.clear()
		providers = list((schema.options.get('execution_providers', {}).get('choices') if schema else None) or [ 'cpu' ])
		for provider in providers:
			self.provider_combo.addItem(provider, userData = provider)
		current = self.stored_provider or self.default_value('execution_providers')
		self.provider_combo.setCurrentIndex(providers.index(current) if current in providers else 0)
		self.provider_combo.blockSignals(False)

		thread_range = ((schema.options.get('execution_thread_count') if schema else None) or {}).get('range') or {}
		self.thread_spin.blockSignals(True)
		self.thread_spin.setRange(int(thread_range.get('min') or 1), int(thread_range.get('max') or 32))
		default_threads = int(self.default_value('execution_thread_count') or 8)
		self.thread_spin.setValue(int(self.stored_threads or default_threads))
		self.thread_spin.blockSignals(False)
		self.thread_hint.setText('frames processed in parallel, FaceFusion\'s default is %d' % default_threads)

	def settings(self) -> Dict[str, Any]:
		return\
		{
			'processors': [ name for name, box in self.processor_boxes.items() if box.isChecked() ],
			'resolutions': [ name for name, box in self.resolution_boxes.items() if box.isChecked() ],
			'mode': self.mode_combo.currentData() or 'warm',
			'cycles': self.cycle_spin.value(),
			'threads': self.thread_spin.value(),
			'provider': self.provider_combo.currentData(),
			'swapper_model': self.model_combo.currentData()
		}

	def save_settings(self, *_ : Any) -> None:
		settings = self.settings()
		if self.processor_boxes:
			self.selected_processors = settings.get('processors')
		self.stored_provider = settings.get('provider')
		self.stored_threads = settings.get('threads')
		if settings.get('swapper_model'):
			self.stored_model = settings.get('swapper_model')
		self.session.config.set('benchmark', settings)
		self.refresh_model_hint()

	def start(self) -> None:
		schema = self.session.schema
		settings = self.settings()
		if not schema:
			self.session.notify.emit('error', 'FaceFusion not set up', 'Open Settings and point the app at your FaceFusion v4 folder.')
			return
		if not settings.get('processors') or not settings.get('resolutions'):
			self.session.notify.emit('warning', 'Nothing to test', 'Pick at least one processor and one resolution.')
			return
		values = benchmark_values(schema, settings)
		args = [ 'benchmark', '--benchmark-mode', settings.get('mode'), '--benchmark-resolutions' ] + settings.get('resolutions') + [ '--benchmark-cycle-count', str(settings.get('cycles')) ]
		args += self.session.option_args(values, [ group for group in schema.group_names() if group != 'paths' ])
		self.run_settings = dict(settings)
		self.run_settings['models'] = { processor: values.get(processor + '_model') for processor in settings.get('processors') if values.get(processor + '_model') }
		self.rows = []
		self.running = self.session.run_facefusion('Benchmark', args)
		if self.running:
			self.run_total = len(settings.get('resolutions')) * (settings.get('cycles') + (1 if settings.get('mode') == 'warm' else 0))
			self.runs_done = 0
			self.stage = 'Starting FaceFusion'
			self.stage_ratio = 0.0
			self.stage_status = ''
			self.started_at = time.monotonic()
			self.elapsed_timer.start()
			self.stop_button.setEnabled(True)
			self.progress.setValue(0)
			self.progress.resume()
			self.start_live(settings.get('resolutions'))
			self.refresh_status()

	# live panel

	def examples_path(self, name : str) -> str:
		return os.path.join(self.session.facefusion_root, '.assets', 'examples', name)

	def start_live(self, resolutions : List[str]) -> None:
		self.run_started = None
		self.timed_runs = { resolution: [] for resolution in resolutions }
		self.grab_seconds = []
		self.frames = []
		self.original_frames = []
		self.frame_index = 0
		self.frame_resolution = ''
		self.original_shown = False
		self.slideshow.stop()
		self.dial.reset()
		while self.tile_row.count():
			widget = self.tile_row.takeAt(0).widget()
			if widget:
				widget.deleteLater()
		self.tiles = {}
		for resolution in resolutions:
			tile = ResolutionTile(resolution, self.live_card)
			self.tile_row.addWidget(tile)
			self.tiles[resolution] = tile
		self.face_view.set_frame(read_still(self.examples_path('source.jpg')))
		self.frame_view.set_frame(QPixmap())
		self.show_result(False)
		self.show_original()
		self.live_card.show()

	def show_result(self, shown : bool) -> None:
		self.equals_label.setVisible(shown)
		self.result_view.setVisible(shown)

	def show_original(self) -> None:
		"""the untouched test video until the first swapped frames are ready, read again once the download put it there"""
		if self.original_shown or self.frames:
			return
		resolutions = self.run_settings.get('resolutions') or []
		pixmap = read_still(self.examples_path('target-%s.mp4' % resolutions[0])) if resolutions else QPixmap()
		if pixmap.isNull():
			return
		self.original_shown = True
		self.frame_view.set_frame(pixmap, 'ORIGINAL', 'Test video  ·  result shows after %s' % resolutions[0], ORIGINAL_COLOR)

	def run_position(self, run_index : int) -> Dict[str, Any]:
		resolutions = self.run_settings.get('resolutions') or []
		cycles = int(self.run_settings.get('cycles') or 1)
		warm = self.run_settings.get('mode') == 'warm'
		per_resolution = cycles + (1 if warm else 0)
		resolution_index = min(run_index // per_resolution, max(0, len(resolutions) - 1))
		within = run_index % per_resolution
		return\
		{
			'resolution': resolutions[resolution_index] if resolutions else '',
			'within': within,
			'per_resolution': per_resolution,
			'warm_up': warm and within == 0,
			'cycle': within - (1 if warm else 0) + 1,
			'cycles': cycles,
			'last': within == per_resolution - 1
		}

	def refresh_tile(self) -> None:
		if self.runs_done >= self.run_total or self.stage not in STAGE_SPAN:
			return
		position = self.run_position(self.runs_done)
		tile = self.tiles.get(position.get('resolution'))
		if not tile:
			return
		start, end = STAGE_SPAN.get(self.stage)
		within = start + (end - start) * self.stage_ratio
		detail = 'warm-up (not timed)' if position.get('warm_up') else 'timed cycle %d of %d' % (position.get('cycle'), position.get('cycles'))
		tile.set_state('running', detail, ratio = (position.get('within') + within) / position.get('per_resolution'))

	def finish_run(self) -> None:
		"""a run ended: its length counts if it was timed, and a resolution's last run estimates its fps and shows its frames"""
		now = time.monotonic()
		position = self.run_position(self.runs_done)
		resolution = position.get('resolution')
		if self.run_started is not None and not position.get('warm_up'):
			self.timed_runs.setdefault(resolution, []).append(now - self.run_started)
		# facefusion starts the next run straight away
		self.run_started = now
		if not position.get('last'):
			return
		tile = self.tiles.get(resolution)
		times = self.timed_runs.get(resolution) or []
		frame_total = video_frame_total(self.examples_path('target-%s.mp4' % resolution))
		if tile:
			if times and frame_total:
				tile.set_state('estimate', 'estimate, exact at the end', fps = frame_total * len(times) / sum(times))
			else:
				tile.set_state('estimate', 'done')
		grabber = FrameGrabber(output_path(resolution), self.examples_path('target-%s.mp4' % resolution), resolution, parent = self)
		grabber.grabbed.connect(self.on_grabbed)
		grabber.finished.connect(lambda grabber = grabber: self.grabbers.remove(grabber) if grabber in self.grabbers else None)
		self.grabbers.append(grabber)
		grabber.start()

	def on_grabbed(self, resolution : str, images : List[Any], originals : List[Any], total : int) -> None:
		grabber = self.sender()
		if isinstance(grabber, FrameGrabber):
			self.grab_seconds.append(grabber.seconds)
		if not self.running:
			self.remove_outputs()
		if not images:
			return
		self.frames = [ QPixmap.fromImage(image) for image in images ]
		self.original_frames = [ QPixmap.fromImage(image) for image in originals ]
		self.frame_resolution = resolution
		self.frame_total = total
		self.frame_index = -1
		self.next_frame()
		self.show_result(True)
		self.slideshow.start()

	def next_frame(self) -> None:
		if not self.frames:
			return
		self.frame_index = (self.frame_index + 1) % len(self.frames)
		step = max(1, self.frame_total // len(self.frames)) if self.frame_total else 1
		number = self.frame_index * step + step // 2 + 1
		caption = '%s  ·  frame %d of %d' % (self.frame_resolution, number, self.frame_total) if self.frame_total else self.frame_resolution
		self.result_view.set_frame(self.frames[self.frame_index], '● SWAPPED', caption, SWAPPED_COLOR)
		if self.frame_index < len(self.original_frames):
			self.frame_view.set_frame(self.original_frames[self.frame_index], 'ORIGINAL', caption, ORIGINAL_COLOR)

	def describe_run(self) -> str:
		"""which resolution and cycle the current run belongs to, warm mode adds an untimed warm up run per resolution"""
		resolutions = self.run_settings.get('resolutions') or []
		current = min(self.runs_done, self.run_total - 1)
		position = self.run_position(current)
		resolution_index = resolutions.index(position.get('resolution')) if position.get('resolution') in resolutions else 0
		cycle = 'warm-up run (not timed)' if position.get('warm_up') else 'timed cycle %d of %d' % (position.get('cycle'), position.get('cycles'))
		return 'Run %d of %d  ·  %s (resolution %d of %d)  ·  %s' % (current + 1, self.run_total, position.get('resolution'), resolution_index + 1, len(resolutions), cycle)

	def refresh_status(self) -> None:
		if not self.running:
			return
		elapsed = 'elapsed %s' % format_length(time.monotonic() - self.started_at)
		if self.stage == 'Downloading':
			self.status_label.setText('Downloading example videos and models (first run only)')
			self.detail_label.setText('  ·  '.join(part for part in [ '%d%%' % round(self.stage_ratio * 100), self.stage_status, elapsed ] if part))
			return
		self.show_original()
		if self.stage in STAGE_SPAN:
			self.status_label.setText(self.describe_run())
			start, end = STAGE_SPAN.get(self.stage)
			within = start + (end - start) * self.stage_ratio
			self.progress.setValue(int(1000 * min(1.0, (self.runs_done + within) / max(1, self.run_total))))
			stage = self.stage + ('  %d%%' % round(self.stage_ratio * 100) if self.stage in ('Processing frames', 'Checking content') else '')
			self.detail_label.setText('  ·  '.join(part for part in [ stage, self.stage_status, elapsed ] if part))
			self.refresh_tile()
			return
		self.status_label.setText(self.stage)
		self.detail_label.setText(elapsed)

	def set_stage(self, stage : str, ratio : float = 0.0, status : str = '') -> None:
		self.stage = stage
		self.stage_ratio = ratio
		self.stage_status = status
		# the first run starts with its first step, later ones when the run before them ended
		if stage in STAGE_SPAN and self.run_started is None:
			self.run_started = time.monotonic()
		self.refresh_status()

	def on_progress(self, title : str, ratio : float, status : str) -> None:
		if not self.running:
			return
		title = title.lower()
		if title.startswith('download'):
			self.progress.setValue(int(ratio * 1000))
			self.set_stage('Downloading', ratio, status)
		elif title.startswith('analys'):
			self.set_stage('Checking content', ratio, 'FaceFusion\'s NSFW check')
		elif title.startswith('processing'):
			self.set_stage('Processing frames', ratio, status)
			rate = RATE_PATTERN.search(status)
			if rate and ratio > 0.05:
				self.dial.set_value(float(rate.group(1)))

	def on_log(self, line : str) -> None:
		if not self.running:
			return
		match = ROW_PATTERN.search(line)
		if match:
			self.rows.append(match.groupdict())
			return
		message = line.lower()
		if 'extracting frames' in message:
			self.set_stage('Extracting frames')
		elif 'merging video' in message:
			self.set_stage('Merging video')
		elif 'audio' in message and ('restoring' in message or 'skipping' in message or 'replacing' in message):
			self.set_stage('Adding audio')
		elif 'processing to video succeeded' in message:
			self.finish_run()
			self.runs_done += 1
			if self.runs_done >= self.run_total:
				self.set_stage('Writing the results')
			else:
				self.set_stage('Starting the next run')

	def on_finished(self, exit_code : int, elapsed : float) -> None:
		if not self.running:
			return
		self.running = False
		self.elapsed_timer.stop()
		self.stop_button.setEnabled(False)
		self.dial.finish()
		self.remove_outputs()
		if exit_code == 0 and self.rows:
			self.progress.setValue(1000)
			self.status_label.setText('Finished: %d runs in %s' % (self.run_total, format_length(elapsed)))
			self.detail_label.setText('The results are below.')
			for row in self.rows:
				tile = self.tiles.get(row.get('resolution'))
				if tile:
					tile.set_state('final', 'FaceFusion\'s result', fps = float(row.get('fps')))
			self.add_history(self.rows)
			return
		for tile in self.tiles.values():
			if tile.state == 'running':
				tile.set_state('waiting', 'stopped' if exit_code == -1 else 'failed')
		if exit_code == -1:
			self.progress.pause()
			self.status_label.setText('Stopped')
			self.detail_label.setText('after %d of %d runs, %s' % (self.runs_done, self.run_total, format_length(elapsed)))
		else:
			self.progress.error()
			self.status_label.setText('Benchmark failed (exit code %d)' % exit_code)
			self.detail_label.setText('See Console for FaceFusion\'s log.')

	def remove_outputs(self) -> None:
		# facefusion writes each benchmark video to the system temp folder and leaves it there, one being read for frames
		# stays until its frames are in
		busy = { grabber.path for grabber in self.grabbers if grabber.isRunning() }
		for resolution in RESOLUTIONS:
			path = output_path(resolution)
			if os.path.isfile(path) and path not in busy:
				try:
					os.remove(path)
				except OSError:
					pass

	# results

	def add_history(self, rows : List[Dict[str, str]]) -> None:
		history = list(self.session.config.get('benchmark_history') or [])
		when = time.strftime('%Y-%m-%d %H:%M')
		run_id = int(time.time())
		entries = []
		for row in rows:
			entries.append(
			{
				'when': when,
				'run_id': run_id,
				'resolution': row.get('resolution'),
				'fps': float(row.get('fps')),
				'average': float(row.get('average')),
				'fastest': float(row.get('fastest')),
				'slowest': float(row.get('slowest')),
				'processors': self.run_settings.get('processors'),
				'models': self.run_settings.get('models'),
				'settings': 'default',
				'provider': self.run_settings.get('provider') or '',
				'threads': self.run_settings.get('threads'),
				'mode': self.run_settings.get('mode'),
				'cycles': int(row.get('cycles'))
			})
		self.session.config.set('benchmark_history', (entries + history)[:HISTORY_LIMIT])
		self.session.save()
		self.refresh_history()

	def delete_selected(self) -> None:
		"""removes the selected runs after asking"""
		runs = self.run_history.selected_runs()
		if not runs:
			return
		listing = '\n'.join('%s  ·  %s' % (format_when(rows[0].get('when')), format_processors(rows[0])) for rows in runs[:8])
		if len(runs) > 8:
			listing += '\n… and (%d) more' % (len(runs) - 8)
		box = MessageBox('Delete (%d) Run%s?' % (len(runs), '' if len(runs) == 1 else 's'), listing + '\n\nThis cannot be undone.', self.window())
		box.yesButton.setText('Delete')
		box.cancelButton.setText('Cancel')
		if not box.exec():
			return
		removed = [ entry for rows in runs for entry in rows ]
		self.session.config.set('benchmark_history', [ entry for entry in self.session.config.get('benchmark_history') or [] if entry not in removed ])
		self.session.save()
		self.refresh_history()

	def clear_history(self) -> None:
		"""removes every result after asking"""
		count = len(self.session.config.get('benchmark_history') or [])
		if not count:
			return
		box = MessageBox('Clear All Results?', 'This deletes (%d) benchmark result%s.\n\nThis cannot be undone.' % (count, '' if count == 1 else 's'), self.window())
		box.yesButton.setText('Clear Results')
		box.cancelButton.setText('Cancel')
		if not box.exec():
			return
		self.session.config.set('benchmark_history', [])
		self.session.save()
		self.refresh_history()

	def resizeEvent(self, event) -> None:
		super().resizeEvent(event)
		# rows get taller in a narrow window, after the layout has given the list its width
		QTimer.singleShot(0, self.fit_history)

	def fit_history(self) -> None:
		"""room for HISTORY_ROWS runs before the history scrolls"""
		self.history_scroll.setFixedHeight(self.run_history.shown_height())

	def refresh_history(self) -> None:
		history = self.session.config.get('benchmark_history') or []
		self.run_history.set_history(history)
		self.history_scroll.verticalScrollBar().setValue(0)
		self.fit_history()
		for widget in [ self.export_button, self.delete_button, self.clear_button ]:
			widget.setEnabled(bool(history))
		for widget in [ self.run_tiles, self.run_note, self.history_scroll, self.history_hint ]:
			widget.setVisible(bool(history))
		self.refresh_run()

	def refresh_run(self) -> None:
		"""the tiles show the newest selected run, next to the other one when (2) are selected, else to the best earlier one"""
		runs = self.run_history.selected_runs()
		if not runs:
			self.run_tiles.set_run([], {})
			self.run_caption.setText('No results yet. Press Run Benchmark to add the first.')
			return
		rows = runs[0]
		if len(runs) == 2:
			other = runs[1][0]
			earlier = { entry.get('resolution'): float(entry.get('fps') or 0) for entry in runs[1] }
			caption = 'COMPARED RUNS'
			note = '▲ ▼ compared with the run of %s: %s' % (format_when(other.get('when')), format_processors(other))
			if (rows[0].get('settings') == 'default') != (other.get('settings') == 'default'):
				note += '. One of the two %s, so they were not the same test.' % OLD_SETTINGS_NOTE
		else:
			earlier = best_earlier(rows, self.session.config.get('benchmark_history') or [])
			caption = 'LATEST RUN' if rows is self.run_history.runs[0] else 'SELECTED RUN'
			note = '▲ ▼ compared with the best earlier run of the same processors and models' if earlier else 'No earlier run of the same processors and models to compare with'
		self.run_caption.setText(caption)
		self.run_note.setText(note)
		self.run_tiles.set_run(rows, earlier)

	def export_results(self) -> None:
		entries = [ entry for rows in self.run_history.selected_runs() for entry in rows ]
		if not entries:
			return
		folder = self.session.config.get('benchmark_export_dir') or QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation)
		name = 'facefusion-benchmark-%s.jpg' % time.strftime('%Y%m%d-%H%M')
		path, _ = QFileDialog.getSaveFileName(self, 'Export results', os.path.join(folder, name), 'JPEG image (*.jpg)')
		if not path:
			return
		if not path.lower().endswith(('.jpg', '.jpeg')):
			path += '.jpg'
		hardware = self.hardware or { name: label.text() for name, label in self.hardware_labels.items() }
		image = render_report(hardware, entries)
		if not image.save(path, 'JPG', 95):
			self.session.notify.emit('error', 'Export failed', 'Could not write ' + path)
			return
		self.session.config.set('benchmark_export_dir', os.path.dirname(path))
		# discord takes a pasted image, so the clipboard saves a trip through the file picker
		QApplication.clipboard().setImage(image)
		self.session.notify.emit('success', 'Results exported', '%s — also copied to the clipboard, so you can paste it straight into Discord.' % os.path.basename(path))
