import os
import shutil
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import QAbstractButton, QApplication, QButtonGroup, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget
from qfluentwidgets import BodyLabel, CaptionLabel, CheckBox, ColorPickerButton, ComboBox, EditableComboBox, FluentIcon, HyperlinkButton, IconWidget, InfoBarIcon, LineEdit, MessageBox, PrimaryPushButton, ProgressBar, PushButton, SearchLineEdit, SimpleCardWidget, SingleDirectionScrollArea, StrongBodyLabel, SubtitleLabel, SwitchButton, ToolTipFilter, TransparentToolButton, isDarkTheme

from ffstudio import APP_REPOSITORY, APP_VERSION, APP_VERSION_TEXT, BETA_BRANCH, BETA_COMMIT, BETA_FILE, FACEFUSION_MANAGEMENT, TESTED_FACEFUSION_COMMIT, TESTED_FACEFUSION_DATE
from ffstudio.environment import PINNED_VERSIONS, PREREQUISITES, check_dependencies, compare_facefusion, compare_github_commits, create_process_environment, fetch_github_build, fetch_latest_beta, fetch_latest_release, release_is_newer_than_beta, find_conda, format_build, find_conda_base, find_facefusion_folders, find_missing_prerequisites, find_python_candidates, has_nvidia_gpu, is_facefusion_root, is_newer_version, probe_python_version, read_facefusion_build, read_ffmpeg_version, read_facefusion_version, switch_facefusion_commit, version_tuple, winget_install_args
from ffstudio.hardware import HardwareProbe
from ffstudio.main_window import DEFAULT_ACCENT, apply_theme
from ffstudio.option_panel import OptionPanel
from ffstudio.option_widgets import setting_locks
from ffstudio.platforms import GPU_ONNXRUNTIME, IS_WINDOWS, PYTHON_NAME, conda_env_python, package_install_hint, read_os_version, refresh_path, script_command, venv_python
from ffstudio.privacy import hide_private
from ffstudio.session import MINIMUM_PYTHON, Session
from ffstudio.updater import download_release, is_git_checkout, start_helper
from ffstudio.widgets import ChoiceButton, PreviewView, beta_tag

# minutes, 0 keeps them until the app closes
KEEP_LOADED_CHOICES = [ (5, '5 minutes'), (10, '10 minutes'), (30, '30 minutes'), (60, '1 hour'), (0, 'Until the app closes') ]
CLOSE_CHOICES = [ ('close', 'Quit the app'), ('minimize', 'Minimize the window'), ('tray', 'Minimize to the system tray') ]
# the pages that can be switched off: config key, label, what the switch does
PAGE_CHOICES = [ ('show_batch_page', 'Batch', 'Show the Batch page, to make many outputs in one run'), ('show_webcam_page', 'Webcam', 'Show the Webcam page, for a live face swap of your camera'), ('show_editor_page', 'Video Editor', 'Show the Video Editor page, to trim and convert videos') ]
# the theme buttons: key, text, icon and tooltip
THEME_CHOICES =[
	('auto', 'Auto', FluentIcon.CONSTRACT, 'Follow the Windows light or dark setting'),
	('light', 'Light', FluentIcon.BRIGHTNESS, 'Always light'),
	('dark', 'Dark', FluentIcon.QUIET_HOURS, 'Always dark')
]
SYSTEM_GROUPS = [ 'execution', 'memory', 'download', 'misc', 'paths' ]
REPOSITORY_URL = 'https://github.com/facefusion/facefusion.git'
DEFAULT_REPOSITORY = 'facefusion/facefusion'
# the branch StudioFF drives, the install clones it and the tested commit is on it
FACEFUSION_BRANCH = 'v4'
FACEFUSION_BRANCH_PAGE = 'https://github.com/facefusion/facefusion/tree/v4'
# FaceFusion's own easy installer
FACEFUSION_EASY_INSTALL_PAGE = 'https://buymeacoffee.com/facefusion/extras'
FACEFUSION_DISCORD_PAGE = 'https://discord.com/channels/1141812857462341693/1323967539188858911'
# the hardware rows under Operating System on the FaceFusion page, with their tooltips
HARDWARE_ROWS = [
	('CPU', 'The processor, how many threads it runs at once and its rated speed (not its boost speed)'),
	('System RAM', ''),
	('GPU', 'The graphics card and its own memory. Without NVIDIA, Windows lists every video card it has but can\'t tell their memory'),
	('GPU Driver', ''),
	('CUDA', 'The newest CUDA the NVIDIA driver supports'),
	('ONNX Runtime', 'The version in FaceFusion\'s Python and the providers it can run on')
]
# where each row's text is in what HardwareProbe sends
HARDWARE_KEYS = { 'CPU': 'System CPU', 'System RAM': 'Memory', 'GPU': 'System GPU' }
# the update card's labels are longer than the other cards'
UPDATE_LABEL_WIDTH = 170
CONDA_ENV_NAME = 'facefusion-v4'
GIT_CHECKOUT_TIP = 'This copy of the app is a git checkout, so it updates through git'
ONNXRUNTIME_CHOICES =\
[
	('cuda@12', 'CUDA 12 — NVIDIA GPU'),
	('cuda@13', 'CUDA 13 — NVIDIA GPU, newest drivers')
] + ([ GPU_ONNXRUNTIME ] if GPU_ONNXRUNTIME else []) +\
[
	('openvino', 'OpenVINO — Intel CPU / GPU'),
	('default', 'CPU only')
]


class StatusLine(QWidget):
	def __init__(self, parent : Optional[QWidget] = None) -> None:
		super().__init__(parent)
		layout = QHBoxLayout(self)
		layout.setContentsMargins(0, 0, 0, 0)
		layout.setSpacing(6)
		self.icon = IconWidget(InfoBarIcon.INFORMATION, self)
		self.icon.setFixedSize(14, 14)
		self.label = CaptionLabel('', self)
		self.label.setWordWrap(True)
		self.label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
		layout.addWidget(self.icon)
		layout.addWidget(self.label, 1)

	def set_status(self, level : str, text : str) -> None:
		self.icon.setIcon({ 'success': InfoBarIcon.SUCCESS, 'warning': InfoBarIcon.WARNING, 'error': InfoBarIcon.ERROR }.get(level, InfoBarIcon.INFORMATION))
		self.label.setText(text)


def form_row(label : str, widgets : List[QWidget], parent : QWidget, label_width : int = 130, under : Optional[QWidget] = None) -> QHBoxLayout:
	"""under is a small widget shown below the label, such as the space left on a drive"""
	row = QHBoxLayout()
	row.setSpacing(8)
	caption = BodyLabel(label, parent)
	if under:
		column = QVBoxLayout()
		column.setSpacing(0)
		column.addWidget(caption)
		column.addWidget(under)
		holder = QWidget(parent)
		holder.setFixedWidth(label_width)
		holder.setLayout(column)
		column.setContentsMargins(0, 0, 0, 0)
		row.addWidget(holder)
	else:
		caption.setFixedWidth(label_width)
		row.addWidget(caption)
	# a first widget with a maximum width would sit centred in the space it cannot fill, so pack the row to the left instead
	limited = bool(widgets) and widgets[0].maximumWidth() < 16777215
	for index, widget in enumerate(widgets):
		row.addWidget(widget, 1 if index == 0 and not limited else 0)
	if limited:
		row.addStretch(1)
	return row


def beta_facefusion_text(beta : Dict[str, str]) -> str:
	"""which facefusion a beta was tested with, and whether this PC has it"""
	tested, tested_date = beta.get('facefusion_commit', '')[:7], beta.get('facefusion_date', '')
	installed, installed_date = beta.get('installed_commit', '')[:7], beta.get('installed_date', '')[:10]
	if not tested:
		return 'StudioFF could not read which FaceFusion this beta was tested with, so some options may not work.'
	tested_text = 'FaceFusion v4 commit %s%s' % (tested, ' (%s)' % tested_date if tested_date else '')
	yours_text = 'commit %s%s' % (installed, ' (%s)' % installed_date if installed_date else '')
	match = beta.get('facefusion_match')
	if match == 'same':
		return 'This beta was tested with %s, the one you have.' % tested_text
	if not installed:
		return 'This beta was tested with %s. StudioFF could not read which commit your FaceFusion is on.' % tested_text
	if match == 'older':
		return 'This beta was tested with %s. Your FaceFusion is on %s, which is older: update FaceFusion to %s first, or some options may not work.' % (tested_text, yours_text, tested)
	if match == 'newer':
		return 'This beta was tested with %s. Your FaceFusion is on %s, which is newer and was not tested with this beta, so some options may not work.' % (tested_text, yours_text)
	return 'This beta was tested with %s. Your FaceFusion is on %s, a different commit, so some options may not work.' % (tested_text, yours_text)


def github_page(repository : str) -> str:
	"""web page of the checkout's own repository, so a fork links to the fork"""
	return 'https://github.com/' + (repository or DEFAULT_REPOSITORY)


def section_card(title : str, description : str, parent : QWidget) -> Tuple[QWidget, QVBoxLayout]:
	# a section inside a group card draws no card of its own, so the group reads as one
	card = QWidget(parent) if isinstance(parent, SimpleCardWidget) else SimpleCardWidget(parent)
	layout = QVBoxLayout(card)
	layout.setContentsMargins(20, 16, 20, 18)
	layout.setSpacing(10)
	if title:
		layout.addWidget(StrongBodyLabel(title, card))
	if description:
		caption = CaptionLabel(description, card)
		caption.setWordWrap(True)
		caption.setTextColor('#606060', '#a0a0a0')
		layout.addWidget(caption)
	return card, layout


def title_row(title : str, parent : QWidget) -> Tuple[QHBoxLayout, QWidget]:
	"""a page title whose row ends where the cards end, so controls added on the right line up with them"""
	row = QHBoxLayout()
	# the same right margin as the search box, it keeps clear of the scroll bar
	row.setContentsMargins(24, 16, 34, 8)
	row.addWidget(SubtitleLabel(title, parent))
	row.addStretch(1)
	box = QWidget(parent)
	box.setMaximumWidth(1280 + 10)
	box.setLayout(row)
	return row, box


def startup_switch(row : QHBoxLayout, text : str, tip : str, checked : bool, parent : QWidget) -> SwitchButton:
	"""a labeled switch at the right end of a title row"""
	label = BodyLabel(text, parent)
	label.setToolTip(tip)
	label.installEventFilter(ToolTipFilter(label))
	switch = SwitchButton(parent)
	switch.setChecked(checked)
	row.addWidget(label)
	row.addSpacing(12)
	row.addWidget(switch)
	return switch


class ScrollPage(QWidget):
	"""a page with a title and a scrolling column of cards, as wide as the Settings cards"""
	def __init__(self, title : str, object_name : str, parent : Optional[QWidget] = None) -> None:
		super().__init__(parent)
		self.setObjectName(object_name)
		root = QVBoxLayout(self)
		root.setContentsMargins(0, 0, 0, 0)
		root.setSpacing(0)
		self.header, header_box = title_row(title, self)
		root.addWidget(header_box)
		self.scroll = SingleDirectionScrollArea(self, Qt.Orientation.Vertical)
		self.scroll.setWidgetResizable(True)
		self.scroll.enableTransparentBackground()
		self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
		root.addWidget(self.scroll, 1)
		self.content = QWidget()
		self.content.setMaximumWidth(1280)
		self.content.setStyleSheet('background: transparent')
		# clicking empty space takes focus away from a control, so the wheel scrolls the page again
		self.content.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
		self.content_layout = QVBoxLayout(self.content)
		self.content_layout.setContentsMargins(24, 8, 24, 24)
		self.content_layout.setSpacing(12)
		self.scroll.setWidget(self.content)

	shown = Signal()

	def showEvent(self, event) -> None:
		super().showEvent(event)
		self.shown.emit()


class SetupPage(QWidget):
	# the github answer arrives from a worker thread
	update_checked = Signal(object)
	studio_update_checked = Signal(object, bool)
	# true while github has a newer StudioFF release than this one
	studio_update_found = Signal(bool)
	# true while github has newer FaceFusion commits or a newer release than the installed one
	facefusion_update_found = Signal(bool)
	# the newest beta on github, or an error, from a worker thread
	studio_beta_checked = Signal(object)
	studio_download_progress = Signal(int, int)
	# the folder of the downloaded files, or an error
	studio_download_finished = Signal(str, str)
	# probes that start python or git, they run on worker threads so the window keeps responding
	python_probed = Signal(str, object)
	pythons_detected = Signal(object, str)
	facefusion_folders_found = Signal(object)
	build_read = Signal(str, object)
	facefusion_switched = Signal(str, object)
	monitor_toggled = Signal(bool)
	# Restart Now on the Pages card, the window quits and opens again
	restart_requested = Signal()

	def __init__(self, session : Session, parent : Optional[QWidget] = None) -> None:
		super().__init__(parent)
		self.setObjectName('setup')
		self.session = session
		self.install_steps : List[Tuple[str, Callable[[], bool]]] = []
		self.install_index = 0

		root = QVBoxLayout(self)
		root.setContentsMargins(0, 0, 0, 0)
		root.setSpacing(0)
		header, header_box = title_row('Settings', self)
		root.addWidget(header_box)
		self.startup_check_switch = startup_switch(header, 'Check for StudioFF Updates at Startup', 'Look for a new StudioFF each time the app opens. When one is out, an orange dot shows on the Settings gear and an Update button beside the version at the top', self.session.config.get('check_updates_at_startup') is not False, self)
		self.startup_check_switch.checkedChanged.connect(self.on_startup_check_toggled)
		# the search box spans the settings below it, as wide as the cards
		self.search_edit = SearchLineEdit(self)
		self.search_edit.setPlaceholderText('Search settings')
		self.search_edit.setMaximumWidth(1280 - 48)
		self.search_edit.textChanged.connect(self.apply_filter)
		search_row = QHBoxLayout()
		search_row.setContentsMargins(24, 4, 34, 10)
		search_row.addWidget(self.search_edit, 1)
		# on a wide window the leftover space goes to the right of the box, so it stays lined up with the cards
		search_row.addStretch(0)
		root.addLayout(search_row)

		self.scroll = SingleDirectionScrollArea(self, Qt.Orientation.Vertical)
		self.scroll.setWidgetResizable(True)
		self.scroll.enableTransparentBackground()
		self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
		root.addWidget(self.scroll, 1)

		content = QWidget()
		content.setMaximumWidth(1280)
		content.setStyleSheet('background: transparent')
		# clicking empty space takes focus away from a control, so the wheel scrolls the page again
		content.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
		layout = QVBoxLayout(content)
		layout.setContentsMargins(24, 8, 24, 24)
		layout.setSpacing(12)
		# the FaceFusion sections, each its own card, on a page of their own just above Settings in the side bar
		# they stay built and run from here, the rest of the app reaches them through this page
		self.facefusion_page = ScrollPage('FaceFusion', 'facefusion', parent)
		# the hardware rows are read the first time the page shows, not at every start
		self.hardware_probe : Optional[HardwareProbe] = None
		self.facefusion_page.shown.connect(lambda: self.probe_hardware(again = False))
		# its own startup check, apart from the StudioFF one in Settings
		if FACEFUSION_MANAGEMENT:
			self.facefusion_startup_switch = startup_switch(self.facefusion_page.header, 'Check for FaceFusion Updates at Startup', 'Look for a new FaceFusion release each time the app opens. An orange dot on the FaceFusion icon means one is out', self.session.config.get('check_facefusion_updates_at_startup') is not False, self.facefusion_page)
			self.facefusion_startup_switch.checkedChanged.connect(self.on_facefusion_startup_check_toggled)
		page_content = self.facefusion_page.content
		self.facefusion_page.content_layout.addWidget(self.create_update_card(page_content))
		self.facefusion_page.content_layout.addWidget(self.create_system_card(page_content))
		# a visible division, the cards below are about installing FaceFusion rather than updating it
		self.facefusion_page.content_layout.addSpacing(12)
		divider = QFrame(page_content)
		divider.setFrameShape(QFrame.Shape.HLine)
		divider.setFixedHeight(4)
		divider.setStyleSheet('background: %s; border: none' % ('#4a4a4a' if isDarkTheme() else '#c8c8c8'))
		self.facefusion_page.content_layout.addWidget(divider)
		installation_row, installation_box = title_row('FaceFusion Connection', page_content)
		installation_row.setContentsMargins(0, 8, 0, 0)
		self.facefusion_page.content_layout.addWidget(installation_box)
		install_card = self.create_install_card(page_content)
		for card in [ self.create_location_card(page_content), install_card ]:
			self.facefusion_page.content_layout.addWidget(card)
		# built either way, the rest of the page fills in its widgets
		install_card.setVisible(FACEFUSION_MANAGEMENT)
		self.facefusion_page.content_layout.addStretch(1)
		self.section_cards = [ self.create_studio_update_card(content), self.create_pages_card(content), self.create_folders_card(content),self.create_processors_card(content), self.create_appearance_card(content) ]
		for card in self.section_cards:
			layout.addWidget(card)
		self.system_title = StrongBodyLabel('Performance & system', content)
		layout.addSpacing(6)
		layout.addWidget(self.system_title)
		self.system_panel = OptionPanel(session, SYSTEM_GROUPS, expanded = [ 'execution' ], parent = content, info_icons = True, expansion_key = 'setup_groups_expanded')
		layout.addWidget(self.system_panel)
		self.no_match_label = CaptionLabel('No settings match your search.', content)
		self.no_match_label.setTextColor('#707070', '#9a9a9a')
		self.no_match_label.hide()
		layout.addWidget(self.no_match_label)
		layout.addStretch(1)
		self.scroll.setWidget(content)

		session.schema_changed.connect(self.system_panel.rebuild)
		session.schema_changed.connect(self.refresh_locks)
		session.value_changed.connect(lambda dest, _: self.refresh_locks() if dest == 'execution_providers' else None)
		self.refresh_locks()
		session.schema_changed.connect(self.refresh_status)
		session.schema_changed.connect(self.refresh_processor_switches)
		session.runner.finished.connect(self.on_runner_finished)
		self.update_checked.connect(self.on_update_checked)
		self.studio_update_checked.connect(self.on_studio_update_checked)
		self.studio_beta_checked.connect(self.on_studio_beta_checked)
		self.studio_download_progress.connect(self.on_studio_download_progress)
		self.studio_download_finished.connect(self.on_studio_download_finished)
		self.python_probed.connect(self.on_python_probed)
		self.pythons_detected.connect(self.on_pythons_detected)
		self.facefusion_folders_found.connect(self.on_facefusion_folders_found)
		self.build_read.connect(self.show_installed_build)
		self.facefusion_switched.connect(self.on_facefusion_switched)
		self.refresh_status()

	def refresh_locks(self) -> None:
		# the system rows the other choices leave unused, such as the device ids with only cpu checked
		if self.session.schema:
			self.system_panel.set_locks(setting_locks(self.session.schema, self.session.values))

	# search

	@staticmethod
	def card_text(card : QWidget) -> str:
		texts = [ label.text() for label in card.findChildren(QLabel) ]
		texts += [ button.text() for button in card.findChildren(QAbstractButton) ]
		for combo in card.findChildren(ComboBox):
			texts += [ combo.itemText(index) for index in range(combo.count()) ]
		return ' '.join(texts).lower()

	def apply_filter(self, text : str) -> None:
		text = text.strip().lower()
		for card in self.section_cards:
			haystack = self.card_text(card)
			card.setVisible(all(word in haystack for word in text.split()))
		self.system_panel.set_filter(text)
		has_system = self.system_panel.has_visible_cards()
		self.system_title.setVisible(has_system)
		self.no_match_label.setVisible(bool(text) and not has_system and all(card.isHidden() for card in self.section_cards))
		self.scroll.verticalScrollBar().setValue(0)

	# location

	def create_location_card(self, parent : QWidget) -> QWidget:
		card, layout = section_card('FaceFusion Already Installed ?' if FACEFUSION_MANAGEMENT else 'FaceFusion Location','FaceFusion v4 has no built-in UI. This app drives its command line, so it needs the FaceFusion folder and a Python environment with Python 3.13 or newer and the FaceFusion requirements installed.', parent)
		self.root_edit = LineEdit(card)
		self.root_edit.setPlaceholderText('Folder that contains facefusion.py')
		self.root_edit.setText(self.session.facefusion_root)
		self.root_edit.editingFinished.connect(self.on_root_edited)
		root_browse = PushButton(FluentIcon.FOLDER, 'Browse', card)
		root_browse.clicked.connect(self.browse_root)
		layout.addLayout(form_row('FaceFusion folder', [ self.root_edit, root_browse ], card))
		self.root_status = StatusLine(card)
		layout.addLayout(form_row('', [ self.root_status ], card))

		self.python_combo = EditableComboBox(card)
		self.python_combo.setPlaceholderText(PYTHON_NAME + ' of the FaceFusion environment')
		self.python_combo.setText(self.session.python_path)
		python_browse = PushButton(FluentIcon.FOLDER, 'Browse', card)
		python_browse.clicked.connect(self.browse_python)
		detect_button = PushButton(FluentIcon.SEARCH, 'Detect', card)
		detect_button.clicked.connect(self.detect_pythons)
		layout.addLayout(form_row('Python', [ self.python_combo, python_browse, detect_button ], card))
		self.python_status = StatusLine(card)
		layout.addLayout(form_row('', [ self.python_status ], card))

		buttons = QHBoxLayout()
		buttons.addSpacing(138)
		self.apply_button = PrimaryPushButton(FluentIcon.ACCEPT, 'Save and load options', card)
		self.apply_button.clicked.connect(self.apply_location)
		self.schema_status = CaptionLabel('', card)
		self.schema_status.setTextColor('#606060', '#a0a0a0')
		self.schema_status.setWordWrap(True)
		self.schema_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
		buttons.addWidget(self.apply_button)
		buttons.addSpacing(8)
		buttons.addWidget(self.schema_status, 1)
		layout.addLayout(buttons)
		return card

	def browse_root(self) -> None:
		path = QFileDialog.getExistingDirectory(self, 'Choose the FaceFusion folder', self.root_edit.text() or os.path.expanduser('~'))
		if path:
			self.root_edit.setText(os.path.normpath(path))
			self.on_root_edited()

	def browse_python(self) -> None:
		path, _ = QFileDialog.getOpenFileName(self, 'Choose ' + PYTHON_NAME, os.path.dirname(self.python_combo.text()) or os.path.expanduser('~'), 'Python (%s);;All files (*)' % PYTHON_NAME)
		if path:
			self.python_combo.setText(os.path.normpath(path))
			self.refresh_python_status()

	def on_root_edited(self) -> None:
		self.refresh_root_status()
		if not self.python_combo.text().strip():
			self.detect_pythons()

	def detect_pythons(self) -> None:
		root, current = self.root_edit.text().strip(), self.python_combo.text()
		self.python_status.set_status('info', 'Looking for Python environments…')

		def probe() -> None:
			candidates = find_python_candidates(root)
			self.pythons_detected.emit([ (candidate, probe_python_version(candidate)) for candidate in candidates ], current)
		threading.Thread(target = probe, daemon = True).start()

	def on_pythons_detected(self, found : List[Tuple[str, Optional[str]]], current : str) -> None:
		self.python_combo.clear()
		best = ''
		for candidate, version in found:
			self.python_combo.addItem(candidate)
			if not best and version_tuple(version) >= MINIMUM_PYTHON:
				best = candidate
		self.python_combo.setText(best or current or (found[0][0] if found else ''))
		self.refresh_python_status()
		if not found:
			self.session.notify.emit('warning', 'No environments found', 'No conda or venv Python was found. Use "Install FaceFusion" below.' if FACEFUSION_MANAGEMENT else 'No conda or venv Python was found. Pick the Python of your FaceFusion environment with Browse.')

	def find_existing_facefusion(self) -> None:
		"""on a first start, fills in a FaceFusion folder already on this PC, the user still checks it and saves"""
		studio_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
		self.root_status.set_status('info', 'Looking for FaceFusion on this PC…')
		threading.Thread(target = lambda: self.facefusion_folders_found.emit(find_facefusion_folders(studio_root)), daemon = True).start()

	def on_facefusion_folders_found(self, found : List[str]) -> None:
		# the user may have typed or browsed meanwhile
		if self.root_edit.text().strip() or not found:
			self.refresh_root_status()
			return
		self.root_edit.setText(found[0])
		self.on_root_edited()
		version = read_facefusion_version(found[0]) or 'of unknown version'
		others = ' (%d) other FaceFusion folder%s %s found too, use Browse to pick another one.' % (len(found) - 1, '' if len(found) == 2 else 's', 'was' if len(found) == 2 else 'were') if len(found) > 1 else ''
		self.session.notify.emit('success', 'FaceFusion found', 'FaceFusion %s is in %s. Check the Python below, then press "Save and load options".%s' % (version, found[0], others))

	def refresh_root_status(self) -> None:
		root = self.root_edit.text().strip()
		if not root:
			self.root_status.set_status('info', 'Not set')
		elif not is_facefusion_root(root):
			self.root_status.set_status('error', 'facefusion.py was not found in this folder')
		else:
			version = read_facefusion_version(root) or 'unknown version'
			if version.startswith('v4') or version_tuple(version.lstrip('v')) >= (4, 0):
				self.root_status.set_status('success', 'FaceFusion %s' % version)
			else:
				self.root_status.set_status('warning', 'FaceFusion %s found. This app is built for v4, so options may not match.' % version)

	def refresh_python_status(self) -> None:
		path = self.python_combo.text().strip()
		if not path:
			self.python_status.set_status('info', 'Not set')
			return
		if not os.path.isfile(path):
			self.python_status.set_status('error', 'Not a working Python executable')
			return
		self.python_status.set_status('info', 'Checking Python…')
		threading.Thread(target = lambda: self.python_probed.emit(path, probe_python_version(path)), daemon = True).start()

	def on_python_probed(self, path : str, version : Optional[str]) -> None:
		if path == self.session.python_path:
			self.session.python_version = version
		# the box may have changed while python started
		if path != self.python_combo.text().strip():
			return
		if not version:
			self.python_status.set_status('error', 'Not a working Python executable')
		elif version_tuple(version) < MINIMUM_PYTHON:
			self.python_status.set_status('warning', 'Python %s. FaceFusion v4 needs Python %d.%d or newer.' % ((version,) + MINIMUM_PYTHON))
		else:
			self.python_status.set_status('success', 'Python %s' % version)

	def refresh_status(self) -> None:
		self.refresh_root_status()
		self.refresh_python_status()
		self.refresh_installed_build(wait = False)
		schema = self.session.schema
		if schema:
			self.schema_status.setText('Loaded %d options and %d processors from FaceFusion %s' % (len(schema.options), len(schema.processors), schema.version))
		else:
			self.schema_status.setText('No options loaded yet')

	def apply_location(self) -> None:
		self.session.config.set('facefusion_root', self.root_edit.text().strip())
		self.session.config.set('python_path', self.python_combo.text().strip())
		self.session.config.save()
		self.refresh_status()
		self.session.check_python()
		# the ONNX Runtime row comes from FaceFusion's Python, which may have just changed
		self.probe_hardware(again = True)
		if not self.session.is_configured():
			self.session.notify.emit('error', 'Incomplete setup', 'Both the FaceFusion folder and %s are required.' % PYTHON_NAME)
			return
		if not self.session.python_supported():
			self.session.notify.emit('warning', 'Python too old', 'FaceFusion v4 refuses to run on Python %s.' % self.session.python_version)
		self.session.refresh_schema(force = True)

	# installation

	def create_install_card(self, parent : QWidget) -> QWidget:
		card, layout = section_card('Install FaceFusion', 'Clones the v4 branch at the commit StudioFF was tested with, creates a Python 3.13 environment and installs the requirements with the onnxruntime build you pick. Anything missing that it needs (Git, uv, FFmpeg, curl) is listed first and only installed if you agree. It downloads a few GB and the progress shows in Console.', parent)
		self.conda_path = find_conda()
		self.uv_path = shutil.which('uv')
		default_folder = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))), 'facefusion-v4')
		self.install_folder_edit = LineEdit(card)
		self.install_folder_edit.setText(default_folder)
		install_browse = PushButton(FluentIcon.FOLDER, 'Browse', card)
		install_browse.clicked.connect(self.browse_install_folder)
		layout.addLayout(form_row('Install into', [ self.install_folder_edit, install_browse ], card))

		self.env_combo = ComboBox(card)
		if self.conda_path:
			self.env_combo.addItem('Conda environment "%s"' % CONDA_ENV_NAME, userData = 'conda')
		if self.uv_path:
			self.env_combo.addItem('uv virtual environment (.venv in the install folder)', userData = 'uv')
		if not self.conda_path and not self.uv_path:
			if shutil.which('winget'):
				self.env_combo.addItem('uv virtual environment (uv is installed first)', userData = 'uv')
			else:
				self.env_combo.addItem('Install Miniconda or uv first', userData = None)
		self.env_combo.currentIndexChanged.connect(self.refresh_cuda_option)
		layout.addLayout(form_row('Environment', [ self.env_combo ], card))

		self.onnx_combo = ComboBox(card)
		for key, label in ONNXRUNTIME_CHOICES:
			self.onnx_combo.addItem(label, userData = key)
		# without nvidia, directml on windows and cpu only elsewhere, migraphx needs rocm set up by hand
		self.onnx_combo.setCurrentIndex(0 if has_nvidia_gpu() else 2 if IS_WINDOWS else len(ONNXRUNTIME_CHOICES) - 1)
		self.onnx_combo.currentIndexChanged.connect(self.refresh_cuda_option)
		layout.addLayout(form_row('Acceleration', [ self.onnx_combo ], card))

		self.cuda_check = CheckBox('Also install the CUDA runtime and cuDNN into the conda environment (recommended for CUDA)', card)
		self.cuda_check.setChecked(True)
		layout.addLayout(form_row('', [ self.cuda_check ], card))

		self.dependency_status = StatusLine(card)
		layout.addLayout(form_row('', [ self.dependency_status ], card))
		buttons = QHBoxLayout()
		buttons.addSpacing(138)
		self.install_button = PrimaryPushButton(FluentIcon.DOWNLOAD, 'Install FaceFusion', card)
		self.install_button.clicked.connect(self.start_install)
		self.install_status = CaptionLabel('', card)
		self.install_status.setWordWrap(True)
		self.install_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
		self.install_github_link = HyperlinkButton(github_page(''), 'Open GitHub', card, FluentIcon.GITHUB)
		self.install_github_link.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
		buttons.addWidget(self.install_button)
		buttons.addSpacing(4)
		buttons.addWidget(self.install_github_link)
		buttons.addSpacing(8)
		buttons.addWidget(self.install_status, 1)
		layout.addLayout(buttons)
		self.refresh_cuda_option()
		self.refresh_dependency_status()
		return card

	def browse_install_folder(self) -> None:
		path = QFileDialog.getExistingDirectory(self, 'Choose a parent folder', os.path.dirname(self.install_folder_edit.text()))
		if path:
			self.install_folder_edit.setText(os.path.join(os.path.normpath(path), 'facefusion-v4'))

	def refresh_cuda_option(self) -> None:
		is_cuda = str(self.onnx_combo.currentData()).startswith('cuda')
		self.cuda_check.setVisible(is_cuda and self.env_combo.currentData() == 'conda')

	def refresh_dependency_status(self) -> None:
		missing = [ name for name, found in check_dependencies().items() if not found ]
		if missing:
			self.dependency_status.set_status('warning', 'Missing on PATH: %s. FaceFusion needs ffmpeg, ffprobe and curl, and installing needs git.' % ', '.join(missing))
		else:
			self.dependency_status.set_status('success', 'git, ffmpeg, ffprobe and curl were found')
		# the updates card's FFmpeg row follows too, the install may have just added ffmpeg
		self.refresh_ffmpeg_label()

	def refresh_ffmpeg_label(self) -> None:
		version = read_ffmpeg_version()
		pinned = PINNED_VERSIONS['ffmpeg']
		if version == pinned:
			self.ffmpeg_label.setText('%s  ·  the version FaceFusion recommends' % version)
		else:
			self.ffmpeg_label.setText('%s  ·  FaceFusion recommends %s' % (version or 'Not found', pinned))

	def env_python_path(self) -> str:
		if self.env_combo.currentData() == 'conda':
			return conda_env_python(os.path.join(find_conda_base() or '', 'envs', CONDA_ENV_NAME))
		return venv_python(os.path.join(self.install_folder_edit.text().strip(), '.venv'))

	def start_install(self) -> None:
		folder = self.install_folder_edit.text().strip()
		env_kind = self.env_combo.currentData()
		onnxruntime = self.onnx_combo.currentData()
		if not folder or not env_kind:
			self.session.notify.emit('error', 'Cannot install', 'Choose an install folder and environment type.')
			return
		if os.path.isfile(folder):
			self.session.notify.emit('error', 'Folder is a file', 'The install folder is a file. Choose an empty or new folder.')
			return
		if os.path.exists(folder) and os.listdir(folder) and not is_facefusion_root(folder):
			self.session.notify.emit('error', 'Folder not empty', 'Choose an empty or new folder.')
			return
		python_path = self.env_python_path()
		steps : List[Tuple[str, Callable[[], bool]]] = []

		missing = find_missing_prerequisites(env_kind == 'uv', not is_facefusion_root(folder))
		if missing:
			names = ', '.join(PREREQUISITES[key][1] for key in missing)
			if not IS_WINDOWS:
				# the app does not run sudo, the package manager is the user's own
				self.session.notify.emit('error', 'Missing programs', 'Install %s first with %s, then press Install again.' % (names, package_install_hint(missing)))
				return
			if not shutil.which('winget'):
				self.session.notify.emit('error', 'Missing programs', 'Install %s first (winget is not available here to do it for you), then press Install again.' % names)
				return
			lines = '\n'.join('•  %s: %s' % (PREREQUISITES[key][1], PREREQUISITES[key][2]) for key in missing)
			box = MessageBox('Install the missing programs?', 'FaceFusion needs these and they were not found on this PC:\n\n%s\n\nThey are installed with Windows Package Manager (winget). Windows may ask for your permission. Nothing else is installed.' % lines, self.window())
			box.yesButton.setText('Install')
			box.cancelButton.setText('Cancel')
			if not box.exec():
				return
			for key in missing:
				steps.append(('Installing ' + PREREQUISITES[key][1], lambda key = key: self.session.run_program('Installing ' + PREREQUISITES[key][1], 'winget', winget_install_args(key), os.path.expanduser('~'))))

		if not is_facefusion_root(folder):
			steps.append(('Cloning FaceFusion v4', lambda: self.session.run_program('Cloning FaceFusion v4', shutil.which('git') or 'git', [ 'clone', '--branch', FACEFUSION_BRANCH, '--depth', '1', REPOSITORY_URL, folder ], os.path.dirname(folder) or '.')))
			# only a new clone moves to the tested commit, a reinstall keeps a newer one picked with Update to Latest
			steps.append(('Getting the tested commit', lambda: self.session.run_program('Getting the tested commit %s' % TESTED_FACEFUSION_COMMIT[:7], shutil.which('git') or 'git', [ '-C', folder, 'fetch', '--depth', '1', 'origin', TESTED_FACEFUSION_COMMIT ], folder)))
			steps.append(('Switching to the tested commit', lambda: self.session.run_program('Switching to the tested commit %s' % TESTED_FACEFUSION_COMMIT[:7], shutil.which('git') or 'git', [ '-C', folder, 'checkout', '-B', FACEFUSION_BRANCH, TESTED_FACEFUSION_COMMIT ], folder)))
		if not os.path.isfile(python_path):
			if env_kind == 'conda':
				steps.append(('Creating conda environment', lambda: self.session.run_program('Creating conda environment', *script_command(self.conda_path, [ 'create', '-y', '-n', CONDA_ENV_NAME, 'python=3.13', 'pip' ]), folder)))
			else:
				steps.append(('Creating virtual environment', lambda: bool(self.uv_path) and self.session.run_program('Creating virtual environment', self.uv_path, [ 'venv', '--python', '3.13', '--seed', os.path.join(folder, '.venv') ], folder)))
		if env_kind == 'conda' and str(onnxruntime).startswith('cuda') and self.cuda_check.isChecked():
			cuda_major = onnxruntime.split('@')[1]
			steps.append(('Installing CUDA runtime and cuDNN', lambda: self.session.run_program('Installing CUDA runtime and cuDNN', *script_command(self.conda_path, [ 'install', '-y', '-n', CONDA_ENV_NAME, '-c', 'conda-forge', 'cuda-runtime=' + cuda_major, 'cudnn=9' ]), folder)))
		steps.append(('Installing requirements', lambda: self.session.run_program('Installing FaceFusion requirements', python_path, [ 'install.py', onnxruntime, '--skip-conda' ], folder, create_process_environment(python_path))))
		steps.append(('Finishing', lambda: self.finish_install(folder, python_path)))

		self.install_steps = steps
		self.install_index = 0
		self.install_button.setEnabled(False)
		self.run_install_step()

	def run_install_step(self) -> None:
		if self.install_index >= len(self.install_steps):
			return
		title, action = self.install_steps[self.install_index]
		# an earlier step may have installed git or uv
		refresh_path()
		self.uv_path = self.uv_path or shutil.which('uv')
		self.install_status.setText('Step %d of %d: %s…' % (self.install_index + 1, len(self.install_steps), title))
		if not action():
			self.install_failed('Could not start: ' + title)

	def on_runner_finished(self, exit_code : int, _ : float) -> None:
		if not self.install_steps or self.install_index >= len(self.install_steps):
			return
		if exit_code != 0:
			self.install_failed('%s failed (exit code %d). See Console.' % (self.install_steps[self.install_index][0], exit_code))
			return
		self.install_index += 1
		self.run_install_step()

	def install_failed(self, message : str) -> None:
		self.install_steps = []
		self.install_button.setEnabled(True)
		self.install_status.setText(message)
		self.refresh_dependency_status()
		self.session.notify.emit('error', 'Installation stopped', message)

	def finish_install(self, folder : str, python_path : str) -> bool:
		self.install_steps = []
		self.install_button.setEnabled(True)
		self.install_status.setText('Installed. Models download on first use, or ahead of time from the Models page.')
		self.refresh_dependency_status()
		self.root_edit.setText(folder)
		self.python_combo.setText(python_path)
		self.apply_location()
		return True

	# updates

	def create_update_card(self, parent : QWidget) -> QWidget:
		if FACEFUSION_MANAGEMENT:
			card, layout = section_card('FaceFusion updates', 'StudioFF uses the %s branch of FaceFusion on GitHub (%s). This checks your FaceFusion folder against that branch. An orange dot on the FaceFusion icon means a newer release is out.' % (FACEFUSION_BRANCH, DEFAULT_REPOSITORY), parent)
		else:
			card, layout = section_card('FaceFusion', 'StudioFF uses the %s branch of FaceFusion (%s). This shows the FaceFusion in your folder and the commit this StudioFF was tested with.' % (FACEFUSION_BRANCH, DEFAULT_REPOSITORY), parent)
		self.installed_label = BodyLabel('', card)
		self.installed_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
		layout.addLayout(form_row('FaceFusion Installed', [ self.installed_label ], card, UPDATE_LABEL_WIDTH))
		self.github_label = BodyLabel('Not checked yet', card)
		self.github_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
		if FACEFUSION_MANAGEMENT:
			layout.addLayout(form_row('FaceFusion on GitHub', [ self.github_label ], card, UPDATE_LABEL_WIDTH))
		else:
			self.github_label.hide()
		self.tested_label = BodyLabel(format_build(FACEFUSION_BRANCH, '', TESTED_FACEFUSION_COMMIT, TESTED_FACEFUSION_DATE), card)
		self.tested_label.setToolTip('StudioFF v%s was tested with this FaceFusion commit. FaceFusion v4 is still changing and a newer commit can break options' % APP_VERSION)
		self.tested_label.installEventFilter(ToolTipFilter(self.tested_label))
		self.tested_status = StatusLine(card)
		layout.addLayout(form_row('Tested with', [ self.tested_label ], card, UPDATE_LABEL_WIDTH))
		layout.addLayout(form_row('', [ self.tested_status ], card, UPDATE_LABEL_WIDTH))
		link_rows = [
			('Get FaceFusion', [
				(FACEFUSION_EASY_INSTALL_PAGE, 'Easy Installation', FluentIcon.LINK, 'FaceFusion\'s own installer page: ' + FACEFUSION_EASY_INSTALL_PAGE),
				(FACEFUSION_BRANCH_PAGE, 'FaceFusion v4 on GitHub', FluentIcon.GITHUB, FACEFUSION_BRANCH_PAGE)
			]),
			('Support', [
				(FACEFUSION_DISCORD_PAGE, 'FaceFusion Discord', FluentIcon.CHAT, 'FaceFusion\'s Discord, for help with FaceFusion itself')
			])
		]
		for caption, row_links in link_rows:
			links = QHBoxLayout()
			links.setSpacing(4)
			links_caption = BodyLabel(caption, card)
			links_caption.setFixedWidth(UPDATE_LABEL_WIDTH)
			links.addWidget(links_caption)
			links.addSpacing(4)
			for url, text, icon, tip in row_links:
				link = HyperlinkButton(url, text, card, icon)
				link.setToolTip(tip)
				link.installEventFilter(ToolTipFilter(link))
				link.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
				links.addWidget(link)
			links.addStretch(1)
			layout.addLayout(links)
		buttons = QHBoxLayout()
		buttons.addSpacing(UPDATE_LABEL_WIDTH + 8)
		self.update_button = PrimaryPushButton(FluentIcon.UPDATE, 'Check for FaceFusion Updates', card)
		self.update_button.clicked.connect(lambda: self.check_for_updates())
		self.github_link = HyperlinkButton(github_page(''), 'Open GitHub', card, FluentIcon.GITHUB)
		self.update_status = StatusLine(card)
		self.update_status.hide()
		buttons.addWidget(self.update_button)
		buttons.addSpacing(4)
		buttons.addWidget(self.github_link)
		# keep both at their own width, the hidden status line would otherwise leave the button to fill the row
		for button in [ self.update_button, self.github_link ]:
			button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
		buttons.addSpacing(8)
		buttons.addWidget(self.update_status, 1)
		buttons.addStretch(0)
		switch_buttons = QHBoxLayout()
		switch_buttons.addSpacing(UPDATE_LABEL_WIDTH + 8)
		self.tested_button = PushButton(FluentIcon.ACCEPT, 'Use Tested Version', card)
		self.tested_button.setToolTip('Moves FaceFusion to the commit StudioFF was tested with')
		self.tested_button.clicked.connect(lambda: self.switch_facefusion('tested'))
		self.latest_button = PushButton(FluentIcon.SYNC, 'Update to Latest', card)
		self.latest_button.setToolTip('Moves FaceFusion to the newest commit on GitHub, which StudioFF may not have been tested with')
		self.latest_button.clicked.connect(lambda: self.switch_facefusion('latest'))
		self.back_button = PushButton(FluentIcon.RETURN, 'Go Back to Previous Version', card)
		self.back_button.clicked.connect(lambda: self.switch_facefusion('back'))
		for button in [ self.tested_button, self.latest_button, self.back_button ]:
			button.installEventFilter(ToolTipFilter(button))
			button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
			switch_buttons.addWidget(button)
			switch_buttons.addSpacing(4)
		switch_buttons.addStretch(1)
		if FACEFUSION_MANAGEMENT:
			layout.addLayout(buttons)
			layout.addLayout(switch_buttons)
		else:
			# built so the update code still runs, but never shown
			for widget in [ self.update_button, self.github_link, self.tested_button, self.latest_button, self.back_button ]:
				widget.hide()
		self.installed_build : Dict[str, str] = {}
		# filled in by the update check: where the installed commit stands against the tested one
		self.tested_compare : Dict[str, Any] = {}
		return card

	def create_system_card(self, parent : QWidget) -> QWidget:
		card, layout = section_card('System Info', 'This computer, to check it suits FaceFusion or to paste into a request for help.', parent)
		self.windows_label = BodyLabel(read_os_version(), card)
		self.windows_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
		layout.addLayout(form_row('Operating System',[ self.windows_label ], card, UPDATE_LABEL_WIDTH))
		# filled by probe_hardware the first time the page shows
		self.hardware_labels : Dict[str, BodyLabel] = {}
		for name, tip in HARDWARE_ROWS:
			label = BodyLabel('…', card)
			label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
			if tip:
				label.setToolTip(tip)
				label.installEventFilter(ToolTipFilter(label))
			self.hardware_labels[name] = label
			layout.addLayout(form_row(name, [ label ], card, UPDATE_LABEL_WIDTH))
		# filled by refresh_ffmpeg_label once the install card checks what is on PATH
		self.ffmpeg_label = BodyLabel('', card)
		self.ffmpeg_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
		layout.addLayout(form_row('FFmpeg Installed', [ self.ffmpeg_label ], card, UPDATE_LABEL_WIDTH))
		copy_row = QHBoxLayout()
		copy_row.addSpacing(UPDATE_LABEL_WIDTH + 8)
		copy_button = PushButton(FluentIcon.COPY, 'Copy System Info', card)
		copy_button.setToolTip('Copies the StudioFF version, these rows and the FaceFusion ones as text, to paste into a request for help. Your user and computer names are left out')
		copy_button.installEventFilter(ToolTipFilter(copy_button))
		copy_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
		copy_button.clicked.connect(self.copy_system_info)
		copy_row.addWidget(copy_button)
		copy_row.addStretch(1)
		layout.addLayout(copy_row)
		return card

	def probe_hardware(self, again : bool) -> None:
		"""again: read it once more even if it was read before, only if it was"""
		if (self.hardware_probe is not None) != again or (self.hardware_probe and self.hardware_probe.isRunning()):
			return
		self.hardware_probe = HardwareProbe(self.session.python_path)
		self.hardware_probe.probed.connect(self.on_hardware_probed)
		self.hardware_probe.start()

	def on_hardware_probed(self, info : Dict[str, str]) -> None:
		for name, label in self.hardware_labels.items():
			label.setText(info.get(HARDWARE_KEYS.get(name, name)) or 'Unknown')

	def copy_system_info(self) -> None:
		lines = [ 'StudioFF %s' % APP_VERSION_TEXT, 'Operating System: %s' % self.windows_label.text() ]
		for name, label in self.hardware_labels.items():
			# a second graphics card goes on its own indented line
			lines.append('%s: %s' % (name, label.text().replace('\n', '\n    ')))
		for name, label in [ ('FFmpeg Installed', self.ffmpeg_label), ('FaceFusion Installed', self.installed_label), ('Tested with', self.tested_label) ]:
			lines.append('%s: %s' % (name, label.text()))
		# made to be shared, so always without the user and computer names
		QApplication.clipboard().setText(hide_private('\n'.join(lines)))
		self.session.notify.emit('success', 'Copied', 'The system info is on the clipboard, ready to paste. Your user and computer names are left out.')

	def show_tested_status(self) -> None:
		commit = self.installed_build.get('commit', '')
		previous = self.session.config.get('facefusion_previous_commit') or ''
		self.back_button.setVisible(FACEFUSION_MANAGEMENT and bool(previous) and bool(commit) and previous != commit)
		# a switch turns all three off while it runs
		self.back_button.setEnabled(bool(commit))
		self.back_button.setToolTip('Moves FaceFusion back to commit %s, where it was before the last switch' % previous[:7])
		self.tested_button.setEnabled(bool(commit) and commit != TESTED_FACEFUSION_COMMIT)
		self.latest_button.setEnabled(bool(commit))
		if not commit:
			self.tested_status.set_status('info', 'Not a git checkout, so it can not be compared or switched.' if self.installed_build else 'FaceFusion is not set up yet.')
			return
		if commit == TESTED_FACEFUSION_COMMIT:
			self.tested_status.set_status('success', 'You have the tested version.')
			return
		status = self.tested_compare.get('status')
		if status == 'ahead':
			count = self.tested_compare.get('ahead', 0)
			self.tested_status.set_status('info', 'Yours is newer than tested, by %d commit%s. Usually fine.' % (count, '' if count == 1 else 's'))
		elif status == 'behind':
			count = self.tested_compare.get('behind', 0)
			self.tested_status.set_status('warning', 'Yours is older than tested, by %d commit%s.' % (count, '' if count == 1 else 's'))
		elif status == 'diverged':
			self.tested_status.set_status('warning', 'Yours differs from the tested version.')
		elif status == 'unknown':
			self.tested_status.set_status('warning', 'Yours is not on GitHub (a local commit), so it can not be compared with the tested version.')
		elif FACEFUSION_MANAGEMENT:
			self.tested_status.set_status('warning', 'Not the tested version. Check for updates to see if yours is newer or older.')
		else:
			self.tested_status.set_status('warning', 'Not the tested version.')

	def switch_facefusion(self, where : str) -> None:
		build = self.installed_build
		if not build.get('commit'):
			return
		if self.session.runner.is_running():
			self.session.notify.emit('warning', 'Busy', 'Wait for "%s" to finish first.' % self.session.task)
			return
		commit = { 'tested': TESTED_FACEFUSION_COMMIT, 'latest': '', 'back': self.session.config.get('facefusion_previous_commit') or '' }[where]
		if where == 'latest':
			box = MessageBox('Update FaceFusion to the latest commit?', 'FaceFusion v4 is still being developed and any new commit can change or break options. StudioFF v%s was tested with commit %s.\n\nGo Back to Previous Version returns to your current commit if something stops working.' % (APP_VERSION, TESTED_FACEFUSION_COMMIT[:7]), self.window())
			box.yesButton.setText('Update')
			if not box.exec():
				return
		for button in [ self.tested_button, self.latest_button, self.back_button ]:
			button.setEnabled(False)
		self.tested_status.set_status('info', 'Switching FaceFusion…')
		root, branch = self.session.facefusion_root, build.get('branch', '')
		# the preview and face models run from the folder that is about to change
		self.session.preview_worker.stop()
		self.window().studio_page.face_probe.stop()
		threading.Thread(target = lambda: self.facefusion_switched.emit(root, switch_facefusion_commit(root, branch, commit)), daemon = True).start()

	def on_facefusion_switched(self, root : str, result : Dict[str, Any]) -> None:
		if result.get('error'):
			self.refresh_installed_build()
			self.tested_status.set_status('error', 'Could not switch: %s' % result['error'])
			return
		if result.get('previous') and result['previous'] != result.get('commit'):
			self.session.config.set('facefusion_previous_commit', result['previous'])
			self.session.config.save()
		self.tested_compare = {}
		self.github_label.setText('Not checked yet')
		self.update_status.hide()
		# the next check tells again whether github is ahead of the new commit
		self.facefusion_update_found.emit(False)
		self.refresh_installed_build()
		if result.get('requirements_changed'):
			self.tested_status.set_status('warning', 'Switched. FaceFusion needs other packages now: click Install FaceFusion above, it skips the download.')
			self.session.notify.emit('warning', 'FaceFusion switched', 'Its requirements changed. Click Install FaceFusion on the FaceFusion page to update its packages.')
		else:
			self.session.notify.emit('success', 'FaceFusion switched', 'Now on commit %s.' % result.get('commit', '')[:7])
		# options can differ between commits
		self.session.refresh_schema()

	def refresh_installed_build(self, wait : bool = True) -> None:
		root = self.session.facefusion_root
		if not is_facefusion_root(root):
			self.installed_build = {}
			self.installed_label.setText('Not installed or not set')
			self.show_tested_status()
			return
		if wait:
			self.show_installed_build(root, read_facefusion_build(root))
			return
		# four git calls, off the ui thread
		threading.Thread(target = lambda: self.build_read.emit(root, read_facefusion_build(root)), daemon = True).start()

	def show_installed_build(self, root : str, build : Dict[str, str]) -> None:
		if root != self.session.facefusion_root:
			return
		self.installed_build = build
		self.github_link.setUrl(github_page(build['repository']))
		self.install_github_link.setUrl(github_page(build['repository']))
		self.installed_label.setText(format_build(build['version'], build['branch'], build['commit'], build['date']))
		self.installed_label.setToolTip(build['commit'])
		self.show_tested_status()

	def check_for_updates(self, quiet : bool = False) -> None:
		"""quiet is the check at startup, it reads the build off the ui thread, only fills in the card and the dot and stays silent when something is missing"""
		if not self.update_button.isEnabled():
			return
		root = self.session.facefusion_root
		if not is_facefusion_root(root):
			if not quiet:
				self.refresh_installed_build()
				self.update_status.set_status('error', 'Set the FaceFusion folder first.')
				self.update_status.show()
			return
		self.update_button.setEnabled(False)
		if not quiet:
			self.update_status.set_status('info', 'Checking GitHub…')
			self.update_status.show()

		def read_and_fetch() -> None:
			build = read_facefusion_build(root)
			self.build_read.emit(root, build)
			# without a commit only a click can still look for a newer release
			if build.get('commit') or not quiet:
				self.fetch_update(dict(build, repository = build['repository'] or DEFAULT_REPOSITORY), quiet)
			else:
				self.update_checked.emit({ 'error': 'not a git checkout', 'quiet': True })
		threading.Thread(target = read_and_fetch, daemon = True).start()

	def fetch_update(self, build : Dict[str, str], quiet : bool = False) -> None:
		try:
			remote = fetch_github_build(build['repository'], build['branch'], build['commit'])
			if build['commit']:
				remote['tested'] = compare_github_commits(build['repository'], TESTED_FACEFUSION_COMMIT, build['commit'])
		except Exception as exception:
			remote = { 'error': str(exception) }
		remote['quiet'] = quiet
		self.update_checked.emit(remote)

	def on_update_checked(self, remote : Dict[str, Any]) -> None:
		self.update_button.setEnabled(True)
		if remote.get('error'):
			if not remote.get('quiet'):
				self.github_label.setText('Not checked yet')
				self.update_status.set_status('error', 'Could not reach GitHub: %s' % remote['error'])
			return
		build = self.installed_build
		self.tested_compare = remote.get('tested') or {}
		self.show_tested_status()
		text = format_build(remote['branch'], '', remote['commit'], remote['date']) if remote['commit'] else ''
		if remote['release']:
			text += ('  ·  ' if text else '') + 'latest release %s' % remote['release']
		self.github_label.setText(text or 'Nothing found')
		self.github_label.setToolTip(remote['commit'])
		status, behind = remote['status'], remote['behind']
		# like the StudioFF dot, only a newer release counts, new commits come out almost every day
		newer = bool(remote['release']) and bool(build.get('version')) and is_newer_version(remote['release'], build['version'])
		self.facefusion_update_found.emit(newer)
		# the startup check shows its line only when there is something new
		self.update_status.setVisible(not remote.get('quiet') or newer or self.update_status.isVisible())
		if status == 'identical':
			self.update_status.set_status('success', 'You have the most current version installed.')
		elif status == 'ahead':
			self.update_status.set_status('warning', 'Update available: %d new commit%s on the %s branch.' % (behind, '' if behind == 1 else 's', remote['branch']))
		elif status == 'diverged':
			self.update_status.set_status('warning', 'Your copy differs from GitHub, which has %d commit%s you do not.' % (behind, '' if behind == 1 else 's'))
		elif status == 'behind':
			self.update_status.set_status('success', 'Your copy is newer than the %s branch on GitHub.' % remote['branch'])
		elif status == 'unknown':
			self.update_status.set_status('warning', 'Your commit is not on GitHub (a local commit), so it can not be compared.')
		elif newer:
			self.update_status.set_status('warning', 'Update available: release %s.' % remote['release'])
		elif remote['release'] and not build.get('commit'):
			self.update_status.set_status('info', 'This FaceFusion folder is not a git checkout, so it cannot be compared commit by commit.')
		else:
			self.update_status.set_status('success', 'You have the most current version installed.')

	# studioff updates

	def create_studio_update_card(self, parent : QWidget) -> QWidget:
		card, layout = section_card('StudioFF updates', 'Checks GitHub for a newer release of this app. An orange dot on the Settings gear means one is out.', parent)
		self.studio_version_label = BodyLabel(APP_VERSION_TEXT, card)
		self.studio_version_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
		version_row = QWidget(card)
		version_layout = QHBoxLayout(version_row)
		version_layout.setContentsMargins(0, 0, 0, 0)
		version_layout.setSpacing(10)
		version_layout.addWidget(self.studio_version_label)
		if BETA_COMMIT:
			version_layout.addWidget(beta_tag(version_row), 0, Qt.AlignmentFlag.AlignVCenter)
		version_layout.addStretch(1)
		layout.addLayout(form_row('This app', [ version_row ], card))
		self.studio_release_label = BodyLabel('Not checked yet', card)
		self.studio_release_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
		layout.addLayout(form_row('Latest release', [ self.studio_release_label ], card))
		self.beta_switch = SwitchButton(card)
		self.beta_switch.setChecked(bool(self.session.config.get('show_beta_versions')) or bool(BETA_COMMIT))
		self.beta_switch.checkedChanged.connect(self.on_beta_toggled)
		layout.addLayout(form_row('Beta versions', [ BodyLabel('Show the Get Latest Beta button, for trying fixes before they are released', card), self.beta_switch ], card))
		buttons = QHBoxLayout()
		buttons.addSpacing(138)
		self.studio_install_button = PrimaryPushButton(FluentIcon.DOWNLOAD, 'Update StudioFF', card)
		self.studio_install_button.clicked.connect(self.install_studio_update)
		self.studio_install_button.hide()
		self.studio_release = {}
		# what is being downloaded: a release, or a beta with its commit
		self.studio_download : Dict[str, str] = {}
		buttons.addWidget(self.studio_install_button)
		buttons.addSpacing(4)
		self.studio_update_button = PushButton(FluentIcon.UPDATE, 'Check for StudioFF Updates', card)
		self.studio_update_button.clicked.connect(lambda: self.check_studio_update())
		# the newest code on github before it is a release, only while Beta Versions is on (or a beta is installed)
		self.studio_beta_button = PushButton(FluentIcon.DEVELOPER_TOOLS, 'Get Latest Beta', card)
		self.studio_beta_button.setToolTip('Install the newest StudioFF code on GitHub, before it becomes a release. It is not fully tested')
		self.studio_beta_button.installEventFilter(ToolTipFilter(self.studio_beta_button))
		self.studio_beta_button.clicked.connect(self.check_studio_beta)
		self.studio_release_link = HyperlinkButton('https://github.com/%s/releases' % APP_REPOSITORY, 'Open Releases', card, FluentIcon.GITHUB)
		self.studio_update_status = StatusLine(card)
		self.studio_update_status.hide()
		buttons.addWidget(self.studio_update_button)
		buttons.addSpacing(4)
		buttons.addWidget(self.studio_beta_button)
		buttons.addSpacing(4)
		buttons.addWidget(self.studio_release_link)
		for button in [ self.studio_install_button, self.studio_update_button, self.studio_beta_button, self.studio_release_link ]:
			button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
		buttons.addSpacing(8)
		buttons.addWidget(self.studio_update_status, 1)
		buttons.addStretch(0)
		layout.addLayout(buttons)
		self.studio_download_bar = ProgressBar(card)
		self.studio_download_bar.hide()
		download_row = QHBoxLayout()
		download_row.addSpacing(138)
		download_row.addWidget(self.studio_download_bar, 1)
		layout.addLayout(download_row)
		self.studio_beta_button.setVisible(self.beta_switch.isChecked())
		# a git checkout is updated with git, copying a download over it would mix the two
		self.studio_beta_button.setEnabled(not is_git_checkout())
		if is_git_checkout():
			self.studio_beta_button.setToolTip(GIT_CHECKOUT_TIP)
		return card

	def on_beta_toggled(self, checked : bool) -> None:
		self.session.config.set('show_beta_versions', checked)
		self.session.config.save()
		self.studio_beta_button.setVisible(checked)

	def on_startup_check_toggled(self, checked : bool) -> None:
		self.session.config.set('check_updates_at_startup', checked)
		self.session.config.save()

	def on_facefusion_startup_check_toggled(self, checked : bool) -> None:
		self.session.config.set('check_facefusion_updates_at_startup', checked)
		self.session.config.save()

	def check_studio_update(self, quiet : bool = False) -> None:
		"""quiet is the check at startup, it only fills in the card and the dot and stays silent when github cannot be reached"""
		if not self.studio_update_button.isEnabled():
			return
		self.studio_update_button.setEnabled(False)
		if not quiet:
			self.studio_update_status.set_status('info', 'Checking GitHub…')
			self.studio_update_status.show()
		threading.Thread(target = self.fetch_studio_update, args = (quiet,), daemon = True).start()

	def fetch_studio_update(self, quiet : bool) -> None:
		try:
			release = fetch_latest_release(APP_REPOSITORY)
			# on a beta a release is newer when it holds commits the beta lacks, the version number cannot tell
			if BETA_COMMIT and release['tag']:
				release['newer'] = release_is_newer_than_beta(APP_REPOSITORY, release['tag'], BETA_COMMIT, APP_VERSION)
		except Exception as exception:
			release = { 'error': str(exception) }
		self.studio_update_checked.emit(release, quiet)

	def on_studio_update_checked(self, release : Dict[str, str], quiet : bool) -> None:
		self.studio_update_button.setEnabled(self.studio_download_bar.isHidden())
		if release.get('error'):
			if not quiet:
				self.studio_update_status.set_status('error', 'Could not reach GitHub: %s' % release['error'])
			return
		tag = release['tag']
		self.studio_release_label.setText('  ·  '.join(part for part in [ tag, release['date'][:10] ] if part) or 'No releases yet')
		newer = release['newer'] if 'newer' in release else is_newer_version(tag, APP_VERSION)
		# on a beta the release is offered either way, an older one takes the app back to it
		go_back = bool(BETA_COMMIT) and bool(tag) and not newer
		self.studio_release = release if newer or go_back else {}
		self.studio_install_button.setText('Update to %s' % tag if newer else 'Go Back to %s' % tag if go_back else 'Update StudioFF')
		self.studio_install_button.setVisible((newer or go_back) and bool(release.get('zip')))
		# a git checkout is updated with git, copying a release over it would mix the two
		self.studio_install_button.setEnabled(not is_git_checkout() and self.studio_download_bar.isHidden())
		self.studio_install_button.setToolTip(GIT_CHECKOUT_TIP if is_git_checkout() else '')
		if newer:
			self.studio_release_link.setUrl(release['url'])
			self.studio_release_link.setText('Download %s' % tag)
			self.studio_update_status.set_status('warning', 'Update available: StudioFF %s.' % tag)
			self.studio_update_status.show()
		else:
			self.studio_release_link.setUrl('https://github.com/%s/releases' % APP_REPOSITORY)
			self.studio_release_link.setText('Open Releases')
			if go_back:
				self.studio_update_status.set_status('info', 'You are on a beta, newer than release %s.' % tag)
			else:
				self.studio_update_status.set_status('success', 'You have the most current version of StudioFF.')
			self.studio_update_status.setVisible(not quiet or self.studio_update_status.isVisible())
		self.studio_release_link.adjustSize()
		self.studio_update_found.emit(newer)

	def running_job_note(self) -> str:
		return '\n\nFaceFusion is still running "%s", the update stops it.' % self.session.task if self.session.runner.is_running() else ''

	def install_studio_update(self, confirm : bool = True) -> None:
		tag = self.studio_release.get('tag', '')
		if not tag:
			return
		going_back = bool(BETA_COMMIT) and not self.studio_release.get('newer', True)
		if going_back:
			title = 'Go back to StudioFF %s?' % tag
			text = 'StudioFF downloads release %s, closes, replaces the beta with it and opens again. Your settings, presets and FaceFusion stay as they are.' % tag
		else:
			title = 'Update StudioFF to %s?' % tag
			text = 'StudioFF downloads %s, closes, updates itself and opens again. Your settings, presets and FaceFusion stay as they are.' % tag
		if confirm and not MessageBox(title, text + self.running_job_note(), self.window()).exec():
			return
		self.start_studio_download({ 'tag': tag, 'zip': self.studio_release['zip'] })

	def check_studio_beta(self) -> None:
		self.studio_beta_button.setEnabled(False)
		self.studio_update_status.set_status('info', 'Checking GitHub for the latest beta…')
		self.studio_update_status.show()
		threading.Thread(target = self.fetch_studio_beta, daemon = True).start()

	def fetch_studio_beta(self) -> None:
		try:
			beta = fetch_latest_beta(APP_REPOSITORY, BETA_BRANCH)
			# the facefusion this PC has, against the one the beta was tested with
			root = self.session.facefusion_root
			installed = read_facefusion_build(root) if root else {}
			beta['installed_commit'] = installed.get('commit', '')
			beta['installed_date'] = installed.get('date', '')
			beta['facefusion_match'] = compare_facefusion(beta['installed_commit'], beta.get('facefusion_commit', ''))
		except Exception as exception:
			beta = { 'error': str(exception) }
		self.studio_beta_checked.emit(beta)

	def on_studio_beta_checked(self, beta : Dict[str, str]) -> None:
		self.studio_beta_button.setEnabled(self.studio_download_bar.isHidden())
		if beta.get('error') or not beta.get('commit'):
			self.studio_update_status.set_status('error', 'Could not reach GitHub: %s' % (beta.get('error') or 'no commit found'))
			return
		commit, date = beta['commit'], beta['date'][:10]
		facefusion = beta_facefusion_text(beta)
		if commit == BETA_COMMIT:
			self.studio_update_status.set_status('success' if beta.get('facefusion_match') == 'same' else 'warning', 'You have the latest beta (test %s, %s). %s' % (commit[:7], date, facefusion))
			return
		self.studio_update_status.hide()
		# the facefusion line starts with a green check when this PC has the tested one, else a caution sign
		mark = '✅' if beta.get('facefusion_match') == 'same' else '⚠️'
		paragraphs = [ 'A beta is the newest StudioFF code on GitHub (test %s, %s), before it becomes a release. It is not fully tested.' % (commit[:7], date),
			mark + '  ' + facefusion,
			'Your settings, presets and FaceFusion stay as they are. Once a release comes out, Update to it here. Go Back to the latest release here returns you to it at any time.' ]
		running = self.running_job_note().strip()
		if running:
			paragraphs.append(running)
		box = MessageBox('Install StudioFF beta %s?' % commit[:7], '\n\n'.join(paragraphs), self.window())
		box.yesButton.setText('Install Beta')
		if not box.exec():
			return
		self.start_studio_download({ 'tag': 'the beta (test %s)' % commit[:7], 'zip': beta['zip'], 'beta': commit, 'date': beta['date'] })

	def start_studio_download(self, download : Dict[str, str]) -> None:
		"""download is the tag to show, the zip, and for a beta its commit and date"""
		self.studio_download = download
		self.studio_install_button.setEnabled(False)
		self.studio_update_button.setEnabled(False)
		self.studio_beta_button.setEnabled(False)
		self.studio_download_bar.setRange(0, 0)
		self.studio_download_bar.show()
		self.studio_update_status.set_status('info', 'Downloading %s…' % download['tag'])
		self.studio_update_status.show()
		threading.Thread(target = self.download_studio_update, args = (download['zip'],), daemon = True).start()

	def download_studio_update(self, zip_url : str) -> None:
		try:
			source = download_release(zip_url, self.studio_download_progress.emit)
		except Exception as exception:
			self.studio_download_finished.emit('', str(exception))
			return
		self.studio_download_finished.emit(source, '')

	def on_studio_download_progress(self, done : int, total : int) -> None:
		if total:
			self.studio_download_bar.setRange(0, total)
			self.studio_download_bar.setValue(done)
		self.studio_update_status.set_status('info', 'Downloading %s…  %.1f MB' % (self.studio_download.get('tag', ''), done / 1048576))

	def on_studio_download_finished(self, source : str, error : str) -> None:
		self.studio_download_bar.hide()
		self.studio_update_button.setEnabled(True)
		self.studio_install_button.setEnabled(True)
		self.studio_beta_button.setEnabled(not is_git_checkout())
		if error:
			self.studio_update_status.set_status('error', 'The download failed: %s' % error)
			return
		if self.studio_download.get('beta'):
			# the beta's commit goes with its files, the title bar and the update check read it
			try:
				with open(os.path.join(source, 'ffstudio', os.path.basename(BETA_FILE)), 'w', encoding = 'utf-8') as beta_file:
					beta_file.write('%s\n%s\n' % (self.studio_download['beta'], self.studio_download.get('date', '')))
			except OSError as exception:
				self.studio_update_status.set_status('error', 'The beta could not be prepared: %s' % exception)
				return
		self.studio_update_status.set_status('info', 'Closing to install %s…' % self.studio_download['tag'])
		window = self.window()
		# the running job was already confirmed in the update question, a batch worker may still be ending when close asks
		if self.session.runner.is_running():
			self.session.runner.stop()
			self.session.clear_facefusion_temp()
		window.update_closing = True
		window.close()
		window.update_closing = False
		if window.isVisible():
			self.studio_update_status.set_status('warning', 'The update was not installed because the app stayed open.')
			return
		start_helper(source, self.studio_download['tag'])
		QApplication.quit()

	# appearance

	# pages

	def create_pages_card(self, parent : QWidget) -> QWidget:
		card, layout = section_card('Pages', 'Turn off the pages you do not use. A page that is off is not built when StudioFF starts, so it opens faster. Changes take effect after a restart.', parent)
		self.page_switches : Dict[str, SwitchButton] = {}
		# what each switch was at startup, the pages the window has now
		self.pages_at_start = { key: self.session.config.get(key) is not False for key, _, _ in PAGE_CHOICES }
		for key, label, text in PAGE_CHOICES:
			switch = SwitchButton(card)
			switch.setChecked(self.pages_at_start[key])
			switch.checkedChanged.connect(lambda checked, key = key: self.on_page_switched(key, checked))
			self.page_switches[key] = switch
			layout.addLayout(form_row(label, [ BodyLabel(text, card), switch ], card))
		restart_row = QHBoxLayout()
		restart_row.setSpacing(12)
		self.pages_note = CaptionLabel('Restart StudioFF to apply the change.', card)
		self.pages_note.setTextColor('#606060', '#a0a0a0')
		self.pages_restart_button = PushButton(FluentIcon.SYNC, 'Restart Now', card)
		self.pages_restart_button.clicked.connect(self.restart_requested.emit)
		restart_row.addWidget(self.pages_note, 1)
		restart_row.addWidget(self.pages_restart_button)
		layout.addLayout(restart_row)
		self.refresh_pages_note()
		return card

	def on_page_switched(self, key : str, checked : bool) -> None:
		self.session.config.set(key, checked)
		self.session.config.save()
		self.refresh_pages_note()

	def refresh_pages_note(self) -> None:
		changed = any(switch.isChecked() != self.pages_at_start[key] for key, switch in self.page_switches.items())
		self.pages_note.setVisible(changed)
		self.pages_restart_button.setVisible(changed)

	def create_folders_card(self, parent : QWidget) -> QWidget:
		card, layout = section_card('Starting Folders', 'Where the Add buttons for source faces and targets open, in Studio and Batch. Left empty, they open the folder you last added files from.', parent)
		self.folder_edits : Dict[str, LineEdit] = {}
		for key, label, title in [ ('source_folder', 'Source faces', 'Choose the folder for source faces'), ('target_folder', 'Targets', 'Choose the folder for targets') ]:
			edit = LineEdit(card)
			edit.setPlaceholderText('Last folder used')
			edit.setClearButtonEnabled(True)
			edit.setText(self.session.config.get(key) or '')
			edit.textChanged.connect(lambda text, key = key: self.on_start_folder_edited(key, text))
			browse = PushButton(FluentIcon.FOLDER, 'Browse', card)
			browse.clicked.connect(lambda _ = False, edit = edit, title = title: self.browse_start_folder(edit, title))
			self.folder_edits[key] = edit
			layout.addLayout(form_row(label, [ edit, browse ], card))
		return card

	def browse_start_folder(self, edit : LineEdit, title : str) -> None:
		path = QFileDialog.getExistingDirectory(self, title, edit.text() or os.path.expanduser('~'))
		if path:
			edit.setText(os.path.normpath(path))

	def on_start_folder_edited(self, key : str, text : str) -> None:
		# only a folder that is there is kept, a half typed path leaves the last good one
		folder = text.strip()
		if not folder or os.path.isdir(folder):
			self.session.config.set(key, os.path.normpath(folder) if folder else '')
			self.session.config.save()

	# processors

	def create_processors_card(self, parent : QWidget) -> QWidget:
		card, layout = section_card('Processors', 'Choose which processors show as buttons in Studio, Batch and Benchmark. A hidden processor stays installed in FaceFusion, and you can show it again here.', parent)
		self.processor_grid = QGridLayout()
		self.processor_grid.setHorizontalSpacing(28)
		self.processor_grid.setVerticalSpacing(8)
		layout.addLayout(self.processor_grid)
		self.processor_switches : Dict[str, SwitchButton] = {}
		bottom = QHBoxLayout()
		bottom.setSpacing(12)
		self.processor_note = CaptionLabel('', card)
		self.processor_note.setWordWrap(True)
		self.processor_note.setTextColor('#606060', '#a0a0a0')
		bottom.addWidget(self.processor_note, 1)
		self.processor_folder_button = PushButton(FluentIcon.FOLDER, 'Open Folder', card)
		self.processor_folder_button.installEventFilter(ToolTipFilter(self.processor_folder_button))
		self.processor_folder_button.clicked.connect(self.open_processor_folder)
		bottom.addWidget(self.processor_folder_button, 0, Qt.AlignmentFlag.AlignBottom)
		layout.addLayout(bottom)
		self.refresh_processor_switches()
		return card

	def processor_folder(self) -> str:
		"""FaceFusion keeps each processor as a folder in here, the processor list is made from them"""
		root = self.session.facefusion_root
		return os.path.join(root, 'facefusion', 'processors', 'modules') if root else ''

	def refresh_processor_switches(self) -> None:
		for switch in self.processor_switches.values():
			# held in a variable, without a parent the cell is deleted as soon as nothing refers to it
			cell = switch.parentWidget()
			cell.setParent(None)
			cell.deleteLater()
		self.processor_switches = {}
		schema = self.session.schema
		installed = list(schema.processors) if schema else []
		hidden = self.session.config.get('hidden_processors') or []
		columns = 3
		for index, name in enumerate(installed):
			cell = QWidget(self.processor_note.parentWidget())
			row = QHBoxLayout(cell)
			row.setContentsMargins(0, 0, 0, 0)
			row.setSpacing(10)
			switch = SwitchButton(cell)
			switch.setOnText('')
			switch.setOffText('')
			switch.setChecked(name not in hidden)
			switch.checkedChanged.connect(lambda checked, name = name: self.on_processor_switched(name, checked))
			row.addWidget(switch)
			row.addWidget(BodyLabel(name.replace('_', ' ').title(), cell))
			row.addStretch(1)
			self.processor_grid.addWidget(cell, index // columns, index % columns)
			self.processor_switches[name] = switch
		self.refresh_processor_note()
		folder = self.processor_folder()
		self.processor_folder_button.setEnabled(os.path.isdir(folder))
		self.processor_folder_button.setToolTip('Open the folder FaceFusion keeps its processors in:\n%s' % folder if folder else 'Choose the FaceFusion folder on the FaceFusion page first')

	def on_processor_switched(self, name : str, checked : bool) -> None:
		shown = [ other for other, switch in self.processor_switches.items() if switch.isChecked() ]
		if not shown:
			# the last one stays, Studio and Batch need a processor to run
			switch = self.processor_switches[name]
			switch.blockSignals(True)
			switch.setChecked(True)
			switch.blockSignals(False)
			self.session.notify.emit('info', 'One processor stays shown', 'Show another processor first, then this one can be hidden.')
			return
		hidden = [ other for other in self.processor_switches if other not in shown ]
		# processors FaceFusion no longer has are kept hidden, in case they come back
		hidden += [ other for other in (self.session.config.get('hidden_processors') or []) if other not in self.processor_switches ]
		self.session.set_hidden_processors(hidden)
		self.refresh_processor_note()

	def refresh_processor_note(self) -> None:
		total = len(self.processor_switches)
		shown = sum(1 for switch in self.processor_switches.values() if switch.isChecked())
		self.processor_note.setText('(%d) of (%d) shown. At least (1) always stays shown. Hiding a processor that is switched on in Studio or Batch switches it off there.' % (shown, total) if total else 'The processors show here once StudioFF has read FaceFusion\'s options.')

	def open_processor_folder(self) -> None:
		folder = self.processor_folder()
		if os.path.isdir(folder):
			QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

	def create_appearance_card(self, parent : QWidget) -> QWidget:
		card, layout = section_card('Appearance and behavior', '', parent)
		themes = QWidget(card)
		themes_layout = QHBoxLayout(themes)
		themes_layout.setContentsMargins(0, 0, 0, 0)
		themes_layout.setSpacing(6)
		self.theme_group = QButtonGroup(themes)
		current = self.session.config.get('theme') or 'auto'
		for key, text, icon, tip in THEME_CHOICES:
			button = ChoiceButton(text, None, icon, themes)
			button.setCheckable(True)
			button.setChecked(key == current)
			button.setToolTip(tip)
			button.installEventFilter(ToolTipFilter(button))
			button.setProperty('theme', key)
			self.theme_group.addButton(button)
			themes_layout.addWidget(button)
		themes_layout.addStretch(1)
		self.theme_group.buttonClicked.connect(lambda button: self.on_theme_changed(button.property('theme')))
		layout.addLayout(form_row('Theme', [ themes ], card))
		# one accent for each look, the one in use follows the theme
		accents = self.session.config.get('accent_colors') or {}
		self.accent_buttons : Dict[str, ColorPickerButton] = {}
		row = []
		for key, text in [ ('light', 'Light theme'), ('dark', 'Dark theme') ]:
			button = ColorPickerButton(QColor(accents.get(key) or DEFAULT_ACCENT), '%s accent color' % text.lower(), card)
			button.setFixedSize(56, 28)
			button.setToolTip('Click to choose the accent color of the %s' % text.lower())
			button.installEventFilter(ToolTipFilter(button))
			button.colorChanged.connect(lambda color, key = key: self.set_accent(key, color.name()))
			self.accent_buttons[key] = button
			row += [ BodyLabel(text.split()[0], card), button ]
		reset = TransparentToolButton(FluentIcon.HISTORY, card)
		reset.setToolTip('Back to the standard purple for both themes')
		reset.installEventFilter(ToolTipFilter(reset))
		reset.clicked.connect(self.reset_accents)
		accent_row = QWidget(card)
		accent_layout = QHBoxLayout(accent_row)
		accent_layout.setContentsMargins(0, 0, 0, 0)
		accent_layout.setSpacing(8)
		for index, widget in enumerate(row):
			accent_layout.addWidget(widget)
			if index == 1:
				accent_layout.addSpacing(10)
		accent_layout.addWidget(reset)
		accent_layout.addStretch(1)
		layout.addLayout(form_row('Accent color', [ accent_row ], card))
		self.open_switch = SwitchButton(card)
		self.open_switch.setChecked(bool(self.session.config.get('open_output_when_done')))
		self.open_switch.checkedChanged.connect(lambda checked: self.session.config.set('open_output_when_done', checked))
		layout.addLayout(form_row('Open result', [ BodyLabel('Open the output file when processing finishes', card), self.open_switch ], card))
		self.monitor_switch = SwitchButton(card)
		self.monitor_switch.setChecked(bool(self.session.config.get('show_system_monitor')))
		self.monitor_switch.checkedChanged.connect(self.on_monitor_toggled)
		layout.addLayout(form_row('System monitor', [ BodyLabel('Show graphics card, processor and memory use in the title bar', card), self.monitor_switch ], card))
		self.drives_switch = SwitchButton(card)
		self.drives_switch.setChecked(bool(self.session.config.get('show_drives_in_title_bar')))
		self.drives_switch.checkedChanged.connect(self.on_drives_toggled)
		layout.addLayout(form_row('Hard drives', [ BodyLabel('Show the free space of the drives the output folders are on in the title bar (needs the system monitor)', card), self.drives_switch ], card))
		self.divider_switch = SwitchButton(card)
		self.divider_switch.setChecked(PreviewView.show_divider)
		self.divider_switch.checkedChanged.connect(self.on_divider_toggled)
		layout.addLayout(form_row('Compare slider', [ BodyLabel('Show the before / after slider over the preview in Studio and Batch (off shows only the result)', card), self.divider_switch ], card))
		self.close_combo = ComboBox(card)
		for key, text in CLOSE_CHOICES:
			self.close_combo.addItem(text, userData = key)
			if key == (self.session.config.get('close_action') or 'close'):
				self.close_combo.setCurrentIndex(self.close_combo.count() - 1)
		self.close_combo.setToolTip('Quit stops FaceFusion first when a job is running and asks before it does. Minimize and the tray keep the app and its job running')
		self.close_combo.installEventFilter(ToolTipFilter(self.close_combo))
		self.close_combo.currentIndexChanged.connect(self.on_close_action_changed)
		layout.addLayout(form_row('Close button', [ BodyLabel('The X in the title bar will', card), self.close_combo ], card))
		self.keep_loaded_combo = ComboBox(card)
		current = int(self.session.config.get('preview_keep_loaded_minutes'))
		for minutes, text in KEEP_LOADED_CHOICES:
			self.keep_loaded_combo.addItem(text, userData = minutes)
			if minutes == current:
				self.keep_loaded_combo.setCurrentIndex(self.keep_loaded_combo.count() - 1)
		self.keep_loaded_combo.setToolTip('After the first preview FaceFusion keeps its models loaded, so the next previews take about 2 s instead of 6 or more. They use graphics card memory while loaded. Batch keeps them loaded from one output to the next, Start and Benchmark free them first')
		self.keep_loaded_combo.installEventFilter(ToolTipFilter(self.keep_loaded_combo))
		self.keep_loaded_combo.currentIndexChanged.connect(self.on_keep_loaded_changed)
		layout.addLayout(form_row('Preview models', [ BodyLabel('Keep loaded after the last preview for', card), self.keep_loaded_combo ], card))
		keep_loaded_tip = CaptionLabel('Tip: keeping the models loaded makes the preview window refresh much faster after each change.', card)
		keep_loaded_tip.setWordWrap(True)
		keep_loaded_tip.setTextColor('#606060', '#a0a0a0')
		layout.addLayout(form_row('', [ keep_loaded_tip ], card))
		return card

	def on_monitor_toggled(self, checked : bool) -> None:
		self.session.config.set('show_system_monitor', checked)
		self.session.config.save()
		self.monitor_toggled.emit(checked)

	def on_divider_toggled(self, checked : bool) -> None:
		self.session.config.set('preview_compare_divider', checked)
		self.session.config.save()
		PreviewView.set_show_divider(checked)

	def on_drives_toggled(self, checked : bool) -> None:
		self.session.config.set('show_drives_in_title_bar', checked)
		self.session.config.save()

	def on_close_action_changed(self, _ : int) -> None:
		self.session.config.set('close_action', self.close_combo.currentData())
		self.session.config.save()

	def on_keep_loaded_changed(self, _ : int) -> None:
		minutes = int(self.keep_loaded_combo.currentData())
		self.session.config.set('preview_keep_loaded_minutes', minutes)
		self.session.config.save()
		self.session.preview_worker.set_idle_minutes(minutes)

	def on_theme_changed(self, theme : str) -> None:
		self.session.config.set('theme', theme)
		self.session.config.save()
		apply_theme(theme, self.session.config.get('accent_colors'))

	def set_accent(self, key : str, color : str) -> None:
		accents = dict(self.session.config.get('accent_colors') or {})
		accents[key] = color
		self.session.config.set('accent_colors', accents)
		self.session.config.save()
		apply_theme(self.session.config.get('theme') or 'auto', accents)

	def reset_accents(self) -> None:
		for button in self.accent_buttons.values():
			button.setColor(QColor(DEFAULT_ACCENT))
		self.session.config.set('accent_colors', {})
		self.session.config.save()
		apply_theme(self.session.config.get('theme') or 'auto')
