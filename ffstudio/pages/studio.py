import hashlib
import json
import math
import os
import re
import shutil
import time
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple

import cv2
import numpy
from PySide6.QtCore import QEvent, QPoint, QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QFileDialog, QGridLayout, QHBoxLayout, QSizePolicy, QVBoxLayout, QWidget
from qfluentwidgets import Action, BodyLabel, CaptionLabel, FlowLayout, FluentIcon, Flyout, FlyoutAnimationType, FlyoutViewBase, IconWidget, IndeterminateProgressBar, InfoBarIcon, LineEdit, MessageBox, PrimaryPushButton, ProgressBar, PushButton, RoundMenu, ScrollArea, SearchLineEdit, SegmentedWidget, SimpleCardWidget, SingleDirectionScrollArea, Slider, StrongBodyLabel, SubtitleLabel, TogglePushButton, ToolTipFilter, TransparentPushButton, TransparentToolButton, getFont, themeColor

from ffstudio.config import APP_DIR, DATA_DIR, PREVIEW_DIR, PREVIEW_IMAGE_QUALITY
from ffstudio.face_mapping import FACE_PROCESSORS, FRAME_PROCESSORS, GROUP_PREFIX, LEAVE, PEOPLE_FILE, SELECTED, FaceMappingCard, box_overlap, group_images, group_value, is_kept, is_mapped, merge_people, people_dir, person_color, person_face_maps, person_name, plan_passes, source_face_maps
from ffstudio.faces import FACE_CHECK_SAMPLES, FACE_GROUPS, MASK_GROUPS, PROBE_STOP_DELAY, FaceProbe, alike_faces, describe_faces, describe_landmarks, describe_mask, face_landmarks, face_tag, faces_text_color, no_face, read_mask
from ffstudio.media import VideoReader, animation_extension, browse_dir, is_animated_webp, is_animation, format_length, format_seconds, format_timecode, media_kind, needs_conversion, read_frame, read_image, split_faces, thumbnail, to_pixmap, usable_path, write_image
from ffstudio.nsfw import BLOCKED_STATUS, NsfwDialog, describe_result, link_label, nsfw_link, show_blocked_bar
from ffstudio.option_panel import FavoritesPanel, OptionPanel
from ffstudio.option_widgets import FILTER_OPTIONS, KEEP_VALUE, setting_locks, unused_locks
from ffstudio.output_name import AUTOMATIC_TEMPLATE, NAME_EXAMPLES, NAME_TAGS, build_output, build_output_path, is_untouched, output_stamp, replaced_original, same_file, unknown_tags, without_output
from ffstudio.platforms import drive_is_off, show_in_folder
from ffstudio.presets import PresetBar
from ffstudio.session import CONTENT_RESULT_PREFIX, Session, folder_is_writable
from ffstudio.widgets import DisabledToolTipFilter, DriveLabel, FacePicker, GroupChip, PreviewView, ProcessorArea, ProcessorButton, Splitter, StageBar, StatusLabel, Thumbnail, MAIN_BAR_HEIGHT, is_streamed, overall_ratio, stage_name, add_edit_button, attach_landmarks_cycle, collect_drop_paths, guard_wheel, landmarks_mode, with_drive_bar

STUDIO_GROUPS = [ 'face_selector', 'face_masker', 'face_detector', 'face_aligner', 'face_tracker', 'output_creation', 'frame_extraction', 'frame_distribution', 'voice_extractor', 'workflow' ]
# options whose value grays out other rows, besides the models (refresh_locks)
LOCK_DRIVERS = [ 'face_selector_mode', 'processors', 'execution_providers', 'output_video_encoder' ]
# settings that cannot change how a single preview frame looks
LIVE_IGNORED_GROUPS = [ 'paths', 'output_creation', 'frame_extraction', 'frame_distribution', 'voice_extractor', 'workflow', 'execution', 'download', 'memory', 'misc' ]
# bigger frames are previewed on a copy this many pixels high (or wide, when upright), which is a little quicker
PREVIEW_MAX_SIDE = 1080
PREVIEW_FRAME = os.path.join(PREVIEW_DIR, 'frame.jpg')
# a face mapping preview's reference faces are the faces of the previewed frame itself, each is about 0.003 from its own
# face after facefusion copies the frame, while two different people are rarely closer than 0.15
PREVIEW_MAP_DISTANCE = 0.05
# the outputs of the passes of a face mapping run before the last one
PASSES_DIR = os.path.join(PREVIEW_DIR, 'passes')
# copies of the previews made, by the settings they were made with, so going back to those settings shows one again.
# kept when the app closes, unlike the preview folder
KNOWN_DIR = os.path.join(DATA_DIR, 'previews')
KNOWN_PREVIEWS = 60
# the outputs Start made, by the settings they were made with, the newest kept
STUDIO_FINISHED = 500
# the options that change no file, as Setup's SYSTEM_GROUPS (setup.py imports this page)
STUDIO_SYSTEM_GROUPS = [ 'execution', 'memory', 'download', 'misc', 'paths' ]


def settings_tag(data : dict) -> str:
	"""a short tag of a run's inputs and settings, the same for the same run"""
	def plain(value):
		if isinstance(value, numpy.ndarray):
			return hashlib.sha1(value.tobytes()).hexdigest()
		return str(value)
	return hashlib.sha1(json.dumps(data, sort_keys = True, default = plain).encode('utf-8')).hexdigest()[:20]


def file_stamp(path : str) -> list:
	try:
		return [ os.path.normcase(path), os.path.getmtime(path) ]
	except OSError:
		return [ os.path.normcase(path), None ]
SOURCE_FILTERS = [ 'Images and audio (*.jpg *.jpeg *.jfif *.png *.webp *.avif *.heic *.heif *.bmp *.tif *.tiff *.mp3 *.wav *.flac *.m4a *.aac *.ogg *.opus)', 'All files (*)' ]


def elastic(label : CaptionLabel) -> CaptionLabel:
	# long status text must not set the minimum width of the window, it gets clipped instead
	label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
	label.setMinimumWidth(0)
	return label


# a face circle in Many or One mode: the click makes it Reference mode with that face (Nik)
SWITCH_TIP = 'Click to change only this face (switches the mode to Reference)'


def selector_hint(mode : str, order : Optional[str], count : int, changed : int, name : str) -> str:
	"""the line after the face circles in Many and One mode: which faces the ring marks and which setting decides it"""
	if not count:
		return 'No faces in this frame'
	if not changed:
		return 'No face is changed · Gender, Race or Age leaves none'
	if count == 1:
		return 'The only face in %s is changed' % name
	if mode == 'one':
		return 'One mode: the first face by Order (%s) is changed · click a face to change it instead' % (order or 'large-small')
	if changed == count:
		return 'Many mode changes all (%d) faces · click one to change only it' % count
	return 'Many mode changes (%d) of (%d) faces · Gender, Race or Age skips the others' % (changed, count)


def face_crops(frame, result : dict, faces : List[Tuple[int, dict]]) -> List[Tuple[int, QPixmap]]:
	"""(key, picture) of each (key, face) of a face scan, the face with some room around it, cut from the scanned frame"""
	crops = []
	if frame is None or not result.get('width'):
		return crops
	scale = frame.shape[1] / result.get('width')
	height, width = frame.shape[:2]
	for key, face in faces:
		x1, y1, x2, y2 = [ value * scale for value in face.get('box') ]
		margin = 0.25 * max(x2 - x1, y2 - y1)
		crop = frame[int(max(0, y1 - margin)):int(min(height, y2 + margin)), int(max(0, x1 - margin)):int(min(width, x2 + margin))]
		if crop.size:
			crops.append((key, to_pixmap(crop.copy())))
	return crops


def tool_button(icon : FluentIcon, tip : str, parent : QWidget) -> TransparentToolButton:
	button = TransparentToolButton(icon, parent)
	button.setToolTip(tip)
	button.installEventFilter(ToolTipFilter(button))
	return button


def estimated_progress(elapsed : float, expected : float, floor : float) -> float:
	"""how far a preview probably is, facefusion reports no progress for a single frame. reaches 95% at the expected time, then creeps towards 99%"""
	return max(floor, min(0.99, 1 - math.exp(-3 * elapsed / expected)))


def preview_step_floor(line : str, floor : float) -> float:
	"""the last log lines of a preview move its bar forward"""
	lowered = line.lower()
	if 'processing to image succeeded' in lowered:
		return 1.0
	if 'finalizing image' in lowered:
		return max(floor, 0.95)
	return floor


def card_header(title : str, parent : QWidget) -> QHBoxLayout:
	layout = QHBoxLayout()
	layout.setSpacing(4)
	layout.addWidget(StrongBodyLabel(title, parent))
	layout.addStretch(1)
	return layout


class StripScroll(SingleDirectionScrollArea):
	"""vertical scroll area that prefers its maximum height, so all rows show when there is room"""

	def __init__(self, parent : QWidget) -> None:
		super().__init__(parent, Qt.Orientation.Vertical)
		self.setWidgetResizable(True)
		self.enableTransparentBackground()
		self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

	def sizeHint(self) -> QSize:
		return QSize(super().sizeHint().width(), self.maximumHeight())

	def fit(self) -> None:
		"""asks for the height of every row, but can shrink to one row and scroll the rest"""
		if not self.widget():
			return
		row = Thumbnail.IMAGE_SIZE + Thumbnail.NAME_HEIGHT
		needed = max(row, self.widget().layout().heightForWidth(max(1, self.viewport().width())))
		self.setMinimumHeight(row)
		if needed != self.maximumHeight():
			self.setMaximumHeight(needed)
			self.updateGeometry()

	def resizeEvent(self, event) -> None:
		super().resizeEvent(event)
		QTimer.singleShot(0, self.fit)


class ShrinkingColumn(QVBoxLayout):
	"""a column in a scroll area that only scrolls once its cards are at their smallest

	a scroll area gives a column with wrapped text the height that text prefers, this one gets the height of the scroll area
	"""

	def hasHeightForWidth(self) -> bool:
		return False


class WrappedFlowLayout(FlowLayout):
	"""a flow of chips whose height fit_wrapped looks after, see keep_wrapped"""

	def hasHeightForWidth(self) -> bool:
		return False


def keep_wrapped(widget : QWidget) -> None:
	"""a line that wraps no longer asks its column for the height its rows need at the column's width.
	the column would give a card with such a line its preferred height while it counts only the smallest, and the cards
	below would slide over it. fit_wrapped makes the height of the rows the line's minimum instead"""
	if isinstance(widget.layout(), FlowLayout):
		assert isinstance(widget.layout(), WrappedFlowLayout), 'a kept flow needs a WrappedFlowLayout'
		return
	policy = widget.sizePolicy()
	policy.setHeightForWidth(False)
	widget.setSizePolicy(policy)


def fit_wrapped(widget : QWidget) -> bool:
	"""gives a line that wraps (word wrapped text, a flow of chips) the height of all its rows at its width as its minimum.
	a card's smallest height counts one row of them, so a column of cards at their smallest would overlap them. True when it changed"""
	needed = 0
	if widget.isVisible() and widget.width() > 0:
		layout = widget.layout()
		needed = layout.heightForWidth(widget.width()) if layout is not None else widget.heightForWidth(widget.width())
		# one row or less is what the card counts anyway
		if needed <= widget.minimumSizeHint().height():
			needed = 0
	if widget.minimumHeight() == needed:
		return False
	widget.setMinimumHeight(needed)
	return True


def run_tag_values(session : Session) -> Dict[str, str]:
	"""the file name tags that come from the settings and the clock rather than from the files"""
	processors = session.processors()
	model = next((str(session.values.get(processor + '_model')) for processor in processors if session.values.get(processor + '_model')), '')
	now = datetime.now()
	return\
	{
		'processors': '-'.join(processor.split('_')[-1] if '_' in processor else processor for processor in processors[:3]) or 'out',
		'model': model,
		'date': now.strftime('%Y-%m-%d'),
		'time': now.strftime('%H-%M-%S')
	}


def put_back_in_place(shown : list, away : List[tuple]) -> list:
	"""a list with the (index, item) pairs that were left out of it back at their places, the lowest index first"""
	merged = list(shown)
	for index, item in away:
		merged.insert(min(index, len(merged)), item)
	return merged


class SourceSelection:
	"""the sources behind a SourceCard: which there are, which are used and what they are called

	the page sets session and source_card, and gets on_sources_changed('list' | 'names' | 'selection' | 'groups') after each change
	"""
	SOURCE_KEYS = ('source_paths', 'unused_source_paths', 'source_names', 'source_groups', 'removed_sources')
	# at most this many removed sources are kept for the Restore button
	REMOVED_SOURCES_LIMIT = 200
	# the settings that change which faces FaceFusion finds in a photo, the selector's picks do not matter there
	SOURCE_FACE_GROUPS = [ 'face_detector', 'face_aligner', 'execution' ]
	# the folder set in Settings and the folder last picked from, for the source and target Add buttons
	START_FOLDER_KEYS = { 'source': ('source_folder', 'last_source_folder'), 'target': ('target_folder', 'last_target_folder') }

	def start_folder(self, kind : str) -> str:
		"""where an Add button's browse window opens: the folder set in Settings, else the one last picked from, else near the files in use"""
		for key in self.START_FOLDER_KEYS[kind]:
			folder = self.session.config.get(key) or ''
			if folder and os.path.isdir(folder):
				return folder
		return self.last_dir()

	def remember_folder(self, kind : str, paths : List[str]) -> None:
		if paths:
			self.session.config.set(self.START_FOLDER_KEYS[kind][1], os.path.dirname(os.path.normpath(paths[0])))
			self.session.config.save()

	def load_sources(self) -> None:
		paths_key, unused_key, names_key, groups_key, removed_key = self.SOURCE_KEYS
		config = self.session.config
		self.source_paths : List[str] = [ path for path in config.get(paths_key) or [] if os.path.exists(path) ]
		self.unused_sources : List[str] = [ path for path in config.get(unused_key) or [] if path in self.source_paths ]
		# names given to sources by clicking the name under a thumbnail, {source} in the file name uses them
		self.source_names : Dict[str, str] = { path: name for path, name in (config.get(names_key) or {}).items() if path in self.source_paths }
		# faces grouped with the Group button, {id, name, paths}, the id stays when the group is renamed so a face mapping keeps it
		self.source_groups : List[dict] = [ dict(group) for group in config.get(groups_key) or [] ]
		# sources the user took out, {path, index, name, used, groups, start}, the Restore button puts them back as they were,
		# also after one restart. on the start after that they are forgotten (one from before start was kept counts as last start's)
		last_start = self.session.start_number - 1
		removed = [ dict(entry, start = entry.get('start', last_start)) for entry in config.get(removed_key) or [] ]
		self.removed_sources : List[dict] = [ entry for entry in removed if entry.get('start') >= last_start and entry.get('path') not in self.source_paths and os.path.exists(entry.get('path') or '') ]
		self.keep_away_sources()
		self.prune_groups()
		self.source_anchor = ''

	def keep_away_sources(self) -> None:
		"""sources on a drive that is not connected now do not show, but store_sources writes them back with their place, name,
		use and groups, so they are there again at the first start with the drive"""
		paths_key, unused_key, names_key, groups_key, _ = self.SOURCE_KEYS
		config, known = self.session.config, {}
		self.away_sources : List[Tuple[int, str]] = [ (index, path) for index, path in enumerate(config.get(paths_key) or []) if path not in self.source_paths and drive_is_off(path, known) ]
		away = { path for _, path in self.away_sources }
		self.away_unused : List[str] = [ path for path in config.get(unused_key) or [] if path in away ]
		self.away_names : Dict[str, str] = { path: name for path, name in (config.get(names_key) or {}).items() if path in away }
		groups = [ dict(group, paths = [ path for path in group.get('paths') or [] if path in away ]) for group in config.get(groups_key) or [] ]
		self.away_groups : List[dict] = [ group for group in groups if group.get('paths') ]

	def with_away_groups(self) -> List[dict]:
		"""the groups with their faces on drives that are off"""
		away = { group.get('id'): group for group in self.away_groups }
		groups = [ dict(group, paths = list(dict.fromkeys((group.get('paths') or []) + away.pop(group.get('id'), {}).get('paths', [])))) for group in self.source_groups ]
		return groups + list(away.values())

	def copy_studio_sources(self) -> None:
		"""the Copy Faces from Studio button of Batch and Webcam: adds the Studio page's sources with their names and which are used"""
		config = self.session.config
		paths = [ path for path in config.get('source_paths') or [] if os.path.exists(path) ]
		added = [ path for path in paths if path not in self.source_paths ]
		if not added:
			self.session.notify.emit('info', 'Nothing to copy', 'The Studio page has no sources that are not here already.' if paths else 'The Studio page has no sources yet.')
			return
		unused = config.get('unused_source_paths') or []
		self.source_names.update({ path: name for path, name in (config.get('source_names') or {}).items() if path in added })
		self.unused_sources = self.unused_sources + [ path for path in added if path in unused ]
		self.set_sources(self.source_paths + added)
		self.session.notify.emit('success', 'Copied from Studio', '%d source%s added.' % (len(added), '' if len(added) == 1 else 's'))

	def store_sources(self) -> None:
		paths_key, unused_key, names_key, groups_key, removed_key = self.SOURCE_KEYS
		# one that was added again since, its drive is back, goes by what the page shows
		away = [ (index, path) for index, path in self.away_sources if path not in self.source_paths ]
		away_paths = [ path for _, path in away ]
		self.session.config.set(paths_key, put_back_in_place(self.source_paths, away))
		self.session.config.set(unused_key, self.unused_sources + [ path for path in self.away_unused if path in away_paths ])
		self.session.config.set(names_key, dict({ path: name for path, name in self.away_names.items() if path in away_paths }, **self.source_names))
		self.session.config.set(groups_key, self.with_away_groups())
		self.session.config.set(removed_key, self.removed_sources[:self.REMOVED_SOURCES_LIMIT])

	def prune_groups(self) -> None:
		"""a removed source leaves its groups, a group with no face left goes"""
		groups = [ dict(group, paths = [ path for path in group.get('paths') or [] if path in self.source_paths ]) for group in self.source_groups ]
		self.source_groups = [ group for group in groups if group.get('paths') ]

	def source_choices(self) -> List[Tuple[str, str]]:
		"""what a face mapping can give a person besides Leave unchanged and Selected sources: the groups, then each face"""
		choices = [ (group_value(group), '%s (%d faces)' % (group.get('name'), len(group_images(group, self.source_paths)))) for group in self.source_groups ]
		return choices + [ (path, self.source_name(path)) for path in self.source_paths if media_kind(path) == 'image' ]

	def source_pixmap(self, path : str) -> QPixmap:
		"""the picture of a source as its thumbnail in the Source card shows it, empty when there is none"""
		item = next((item for item in getattr(self.source_card, 'thumbnails', []) if item.path == path), None)
		return item.preview.pixmap if item and item.preview.pixmap else QPixmap()

	def used_images(self) -> List[str]:
		return [ path for path in self.active_sources() if media_kind(path) == 'image' ]

	def group_sources(self) -> None:
		"""puts the faces in use into a new group, named after the first free number"""
		paths = self.used_images()
		if len(paths) < 2:
			return
		known = self.with_away_groups()
		names = { group.get('name') for group in known }
		number = next(number for number in range(1, len(names) + 2) if 'Group %d' % number not in names)
		group_id = max([ int(group.get('id') or 0) for group in known ] + [ 0 ]) + 1
		self.source_groups.append({ 'id': group_id, 'name': 'Group %d' % number, 'paths': paths })
		self.store_sources()
		self.source_card.refresh_groups()
		self.on_sources_changed('groups')

	def rename_group(self, group_id : int, name : str) -> None:
		for group in self.source_groups:
			if group.get('id') == group_id and name:
				group['name'] = name
		self.store_sources()
		self.source_card.refresh_groups()
		self.on_sources_changed('groups')

	def remove_group(self, group_id : int) -> None:
		"""ungroups, the faces stay"""
		self.source_groups = [ group for group in self.source_groups if group.get('id') != group_id ]
		self.away_groups = [ group for group in self.away_groups if group.get('id') != group_id ]
		self.store_sources()
		self.source_card.refresh_groups()
		# a person mapped to the group is left unchanged now, which changes the run
		self.on_sources_changed('list')

	def select_group(self, group_id : int) -> None:
		"""uses the faces of a group and no other face, the audio picked stays"""
		group = next((group for group in self.source_groups if group.get('id') == group_id), None)
		if group:
			used = { path for path in self.active_sources() if media_kind(path) != 'image' } | set(group.get('paths'))
			self.set_unused_sources([ path for path in self.source_paths if path not in used ])

	def on_sources_changed(self, change : str) -> None:
		pass

	def add_sources(self, paths : List[str]) -> None:
		# an avif or heic is copied off the ui thread first
		self.session.convert_files(paths, self.add_usable_sources)

	def add_usable_sources(self, paths : List[str]) -> None:
		accepted = [ path for path in paths if media_kind(path) in [ 'image', 'audio' ] and path not in self.source_paths ]
		rejected = [ path for path in paths if media_kind(path) not in [ 'image', 'audio' ] ]
		if rejected:
			self.session.notify.emit('warning', 'Skipped files', 'Sources must be images or audio: ' + ', '.join(os.path.basename(path) for path in rejected[:3]))
		# what was just added becomes the selection for its kind
		added_kinds = { media_kind(path) for path in accepted }
		self.unused_sources = list(dict.fromkeys(self.unused_sources + [ path for path in self.source_paths if media_kind(path) in added_kinds ]))
		if accepted:
			self.source_anchor = accepted[0]
		self.set_sources(self.source_paths + accepted)
		self.find_source_faces([ path for path in accepted if media_kind(path) == 'image' ])

	def find_source_faces(self, paths : List[str]) -> None:
		"""looks for the faces in photos just added, one that shows several is split by on_source_faces"""
		if not paths or not self.session.is_configured():
			return
		args = self.session.option_args(groups = self.SOURCE_FACE_GROUPS)
		for path in paths:
			self.face_probe.find_source_faces(path, args)

	def on_source_faces(self, result : dict) -> None:
		path = result.get('tag')
		faces = result.get('faces') or []
		if result.get('error') or len(faces) < 2 or path not in self.source_paths:
			return
		# the pictures are cut off the ui thread
		self.session.background.run(lambda: split_faces(path, faces), lambda crops: self.replace_with_faces(path, crops), [])

	def replace_with_faces(self, path : str, crops : List[Tuple[str, int]]) -> None:
		"""a photo with several faces gives way to one source per face, left to right, in its place. of a photo that was in use
		only its largest face is, as FaceFusion would have taken it, the others wait to be picked"""
		if len(crops) < 2 or path not in self.source_paths:
			return
		faces = [ crop for crop, _ in crops ]
		added = [ (crop, position) for crop, position in crops if crop not in self.source_paths ]
		used = path not in self.unused_sources
		index = self.source_paths.index(path)
		paths = self.source_paths[:index] + [ crop for crop, _ in added ] + self.source_paths[index + 1:]
		self.unused_sources = [ source for source in self.unused_sources if source != path ] + [ crop for crop, position in added if not (used and position == 0) ]
		self.source_names.pop(path, None)
		self.source_groups = [ dict(group, paths = list(dict.fromkeys(item for source in group.get('paths') or [] for item in (faces if source == path else [ source ])))) for group in self.source_groups ]
		if self.source_anchor == path:
			self.source_anchor = next((crop for crop, _ in added if crop not in self.unused_sources), '')
		self.source_paths = paths
		self.prune_groups()
		self.store_sources()
		self.source_card.refresh(paths)
		self.on_sources_changed('list')
		self.session.notify.emit('info', 'Faces found', '%s shows (%d) faces, each is a source now.' % (os.path.basename(path), len(faces)))

	def remove_source(self, path : str) -> None:
		self.set_sources([ source for source in self.source_paths if source != path ])

	def set_sources(self, paths : List[str]) -> None:
		# what leaves the list is remembered with its place, name, use and groups, the newest first
		gone = [ dict(path = path, index = index, name = self.source_names.get(path, ''), used = path not in self.unused_sources, groups = [ dict(group) for group in self.source_groups if path in (group.get('paths') or []) ], start = self.session.start_number) for index, path in enumerate(self.source_paths) if path not in paths ]
		self.removed_sources = [ entry for entry in gone + self.removed_sources if entry.get('path') not in paths ][:self.REMOVED_SOURCES_LIMIT]
		self.source_paths = paths
		self.unused_sources = [ path for path in self.unused_sources if path in paths ]
		self.source_names = { path: name for path, name in self.source_names.items() if path in paths }
		self.prune_groups()
		self.store_sources()
		self.source_card.refresh(paths)
		self.on_sources_changed('list')

	def restore_removed_sources(self) -> None:
		"""puts the removed sources back where they were, with their names, use and groups"""
		entries = []
		for entry in self.removed_sources:
			if entry.get('path') not in self.source_paths and os.path.exists(entry.get('path') or '') and entry.get('path') not in [ known.get('path') for known in entries ]:
				entries.append(entry)
		paths = list(self.source_paths)
		# newest removal first, each goes back to the place it left, which undoes the removals in turn
		for entry in entries:
			path = entry.get('path')
			paths.insert(min(entry.get('index') or 0, len(paths)), path)
			if entry.get('name'):
				self.source_names[path] = entry.get('name')
			if not entry.get('used'):
				self.unused_sources.append(path)
			for snapshot in entry.get('groups') or []:
				group = next((group for group in self.source_groups if group.get('id') == snapshot.get('id')), None)
				if group is None:
					# a group that went with its last face comes back too
					group = dict(snapshot, paths = [])
					self.source_groups.append(group)
				if path not in group['paths']:
					group['paths'] = group['paths'] + [ path ]
		self.set_sources(paths)

	def source_name(self, path : str) -> str:
		return self.source_names.get(path) or os.path.splitext(os.path.basename(path))[0]

	def rename_source(self, path : str, name : str) -> None:
		if name:
			self.source_names[path] = name
		else:
			self.source_names.pop(path, None)
		self.store_sources()
		self.on_sources_changed('names')

	def active_sources(self) -> List[str]:
		return [ path for path in self.source_paths if path not in self.unused_sources ]

	def on_source_clicked(self, path : str, modifiers : Qt.KeyboardModifier) -> None:
		"""explorer style selection: click picks one, ctrl+click adds or removes, shift+click picks a range

		images and audio are picked separately, so one face and one audio file can be used together
		"""
		kind = media_kind(path)
		same_kind = [ source for source in self.source_paths if media_kind(source) == kind ]
		used = set(self.active_sources())
		ctrl = bool(modifiers & Qt.KeyboardModifier.ControlModifier)
		if modifiers & Qt.KeyboardModifier.ShiftModifier and self.source_anchor in same_kind:
			start, end = sorted([ same_kind.index(self.source_anchor), same_kind.index(path) ])
			if not ctrl:
				used -= set(same_kind)
			used |= set(same_kind[start:end + 1])
		elif ctrl:
			used ^= { path }
			self.source_anchor = path
		else:
			used = (used - set(same_kind)) | { path }
			self.source_anchor = path
		self.set_unused_sources([ source for source in self.source_paths if source not in used ])

	def set_unused_sources(self, unused : List[str]) -> None:
		self.unused_sources = unused
		self.store_sources()
		self.source_card.refresh_selection()
		self.on_sources_changed('selection')

	def toggle_all_sources(self) -> None:
		# with any source left out this selects all of them, otherwise it clears the selection
		self.set_unused_sources([] if self.unused_sources else list(self.source_paths))


class SourceCard(SimpleCardWidget):
	def __init__(self, page : QWidget, title : str = 'Source', empty_text : str = 'Drop face images (or audio for lip sync) here\nor click to browse') -> None:
		super().__init__(page)
		self.page = page
		self.setAcceptDrops(True)
		layout = QVBoxLayout(self)
		layout.setContentsMargins(16, 12, 12, 14)
		layout.setSpacing(8)
		# the filter the file picker opens on, all files so nothing a source could be is hidden
		self.browse_filter = SOURCE_FILTERS[-1]
		self.header = header = card_header(title, self)
		self.count_label = elastic(CaptionLabel('', self))
		self.count_label.installEventFilter(ToolTipFilter(self.count_label))
		self.count_label.setTextColor('#707070', '#9a9a9a')
		header.insertWidget(1, self.count_label, 1)
		self.group_button = TransparentToolButton(FluentIcon.PEOPLE, self)
		self.group_button.setToolTip('Group the selected faces, a group can be picked again with one click' + (' and given to a person in Face Mapping' if hasattr(page, 'mapping_passes') else '') + '\nNeeds (2) or more faces in use')
		self.group_button.installEventFilter(DisabledToolTipFilter(self.group_button))
		self.group_button.clicked.connect(self.page.group_sources)
		header.addWidget(self.group_button)
		self.select_button = tool_button(FluentIcon.CHECKBOX, 'Select all sources / none', self)
		self.select_button.clicked.connect(self.page.toggle_all_sources)
		add_button = tool_button(FluentIcon.ADD, 'Add face images or audio', self)
		add_button.clicked.connect(self.browse)
		self.restore_button = tool_button(FluentIcon.RETURN, 'Restore removed sources', self)
		self.restore_button.clicked.connect(self.page.restore_removed_sources)
		clear_button = tool_button(FluentIcon.DELETE, 'Remove all sources', self)
		clear_button.clicked.connect(lambda: self.page.set_sources([]))
		header.addWidget(self.select_button)
		header.addWidget(add_button)
		header.addWidget(self.restore_button)
		header.addWidget(clear_button)
		layout.addLayout(header)

		self.empty = PreviewView(empty_text, self)
		self.empty.setMinimumHeight(96)
		self.empty.setMaximumHeight(96)
		self.empty.clicked.connect(self.browse)
		self.empty.files_dropped.connect(self.page.add_sources)
		layout.addWidget(self.empty)

		# the thumbnails wrap into rows, when the window is too short for all rows the strip scrolls
		self.strip_scroll = StripScroll(self)
		self.strip = QWidget()
		self.strip.setStyleSheet('background: transparent')
		self.flow = FlowLayout(self.strip, needAni = False)
		self.flow.setContentsMargins(0, 0, 0, 0)
		self.flow.setHorizontalSpacing(8)
		self.flow.setVerticalSpacing(8)
		self.strip_scroll.setWidget(self.strip)
		layout.addWidget(self.strip_scroll)

		# the groups made with the Group button, as pills under the thumbnails
		self.groups = QWidget(self)
		self.groups_flow = WrappedFlowLayout(self.groups, needAni = False)
		self.groups_flow.setContentsMargins(0, 0, 0, 0)
		self.groups_flow.setHorizontalSpacing(8)
		self.groups_flow.setVerticalSpacing(6)
		layout.addWidget(self.groups)
		self.chips : List[GroupChip] = []

	def browse(self) -> None:
		paths, _ = QFileDialog.getOpenFileNames(self, 'Choose source faces or audio', self.page.start_folder('source'), ';;'.join(SOURCE_FILTERS), self.browse_filter)
		if paths:
			self.page.remember_folder('source', paths)
			self.page.add_sources([ os.path.normpath(path) for path in paths ])

	def add_tool(self, button : QWidget) -> None:
		"""an extra button in the header, before the select all button"""
		self.header.insertWidget(self.header.indexOf(self.select_button), button)

	def refresh(self, paths : List[str]) -> None:
		# hidden at once, the delete only happens when the event loop gets to it
		for item in getattr(self, 'thumbnails', []):
			item.hide()
		self.flow.takeAllWidgets()
		self.thumbnails : List[Thumbnail] = []
		for path in paths:
			pixmap = thumbnail(path, 2 * Thumbnail.IMAGE_SIZE) if media_kind(path) == 'image' else None
			item = Thumbnail(path, pixmap if pixmap is not None else self.audio_pixmap(), path not in self.page.unused_sources, self.strip, self.page.source_names.get(path, ''))
			if pixmap is None:
				item.preview.hint = '♪\naudio'
			item.removed.connect(self.page.remove_source)
			item.renamed.connect(self.page.rename_source)
			item.clicked.connect(self.page.on_source_clicked)
			self.flow.addWidget(item)
			self.thumbnails.append(item)
		self.empty.setVisible(not paths)
		self.strip_scroll.setVisible(bool(paths))
		self.select_button.setVisible(len(paths) > 1)
		removed = len(self.page.removed_sources)
		self.restore_button.setVisible(bool(removed))
		self.restore_button.setToolTip('Restore removed sources (%d)' % removed)
		self.group_button.setVisible(len([ path for path in paths if media_kind(path) == 'image' ]) > 1)
		self.refresh_groups()
		self.strip_scroll.fit()

	def refresh_groups(self) -> None:
		for chip in self.chips:
			chip.hide()
		self.groups_flow.takeAllWidgets()
		self.chips = []
		pixmaps = { item.path: item.preview.pixmap for item in getattr(self, 'thumbnails', []) }
		for group in self.page.source_groups:
			chip = GroupChip(group.get('id'), group.get('name'), [ pixmaps.get(path, QPixmap()) for path in group.get('paths') ], self.groups)
			chip.clicked.connect(self.page.select_group)
			chip.renamed.connect(self.page.rename_group)
			chip.removed.connect(self.page.remove_group)
			self.groups_flow.addWidget(chip)
			self.chips.append(chip)
		self.groups.setVisible(bool(self.chips))
		self.refresh_selection()

	def refresh_selection(self) -> None:
		for item in self.thumbnails:
			item.set_selected(item.path not in self.page.unused_sources)
		used = set(self.page.used_images())
		for chip, group in zip(self.chips, self.page.source_groups):
			chip.set_current(set(group.get('paths')) == used)
		self.group_button.setEnabled(len(used) > 1)
		self.refresh_count()

	def refresh_count(self) -> None:
		paths = self.page.source_paths
		used = self.page.active_sources()
		parts = []
		for kind, singular, plural in [ ('image', 'face', 'faces'), ('audio', 'audio', 'audio') ]:
			total = len([ path for path in paths if media_kind(path) == kind ])
			chosen = len([ path for path in used if media_kind(path) == kind ])
			if total:
				parts.append(('%d %s' % (total, singular if total == 1 else plural)) if chosen == total else '%d of %d %s used' % (chosen, total, plural))
		hint = 'Ctrl+click for several' if len(paths) > 1 else ''
		self.count_label.setText(' · '.join(parts + ([ hint ] if hint else [])))
		self.count_label.setToolTip('Click a thumbnail to use only that source, Ctrl+click to add or remove one, Shift+click to pick a range. Images and audio are picked separately.' if hint else '')

	@staticmethod
	def audio_pixmap():
		return QPixmap()

	def dragEnterEvent(self, event) -> None:
		if event.mimeData().hasUrls():
			self.set_drag_active(True)
			event.acceptProposedAction()

	def dragLeaveEvent(self, event) -> None:
		self.set_drag_active(False)

	def dropEvent(self, event) -> None:
		self.set_drag_active(False)
		self.page.add_sources(collect_drop_paths(event))

	def set_drag_active(self, active : bool) -> None:
		"""files held over the card outline it in the accent color, like the Target view"""
		self.drag_active = active
		self.update()

	def paintEvent(self, event) -> None:
		super().paintEvent(event)
		if getattr(self, 'drag_active', False):
			painter = QPainter(self)
			painter.setRenderHint(QPainter.RenderHint.Antialiasing)
			painter.setPen(QPen(themeColor(), 2))
			painter.setBrush(Qt.BrushStyle.NoBrush)
			painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 8, 8)


class EdgeGrip(QWidget):
	"""the bottom edge of a card, dragging it asks for a new card height and a double click for the fitted one"""
	dragged = Signal(int)
	released = Signal()
	reset = Signal()
	HEIGHT = 10

	def __init__(self, card : QWidget) -> None:
		super().__init__(card)
		self.card = card
		self.hovered = False
		# the distance from the grab point to the bottom of the card while dragging
		self.drag_offset : Optional[float] = None
		self.setCursor(Qt.CursorShape.SizeVerCursor)
		self.setToolTip('Drag to make the target taller or shorter, double-click to fit it to the window again')
		self.installEventFilter(ToolTipFilter(self))

	def card_y(self, event) -> float:
		return self.card.mapFromGlobal(event.globalPosition()).y()

	def mousePressEvent(self, event) -> None:
		if event.button() == Qt.MouseButton.LeftButton:
			self.drag_offset = self.card.height() - self.card_y(event)
			self.update()

	def mouseMoveEvent(self, event) -> None:
		if self.drag_offset is not None:
			self.dragged.emit(round(self.card_y(event) + self.drag_offset))

	def mouseReleaseEvent(self, event) -> None:
		if self.drag_offset is not None and event.button() == Qt.MouseButton.LeftButton:
			self.drag_offset = None
			self.released.emit()
			self.update()

	def mouseDoubleClickEvent(self, event) -> None:
		self.reset.emit()

	def enterEvent(self, event) -> None:
		self.hovered = True
		self.update()

	def leaveEvent(self, event) -> None:
		self.hovered = False
		self.update()

	def paintEvent(self, event) -> None:
		# a short bar in the middle of the edge shows it can be dragged
		painter = QPainter(self)
		painter.setRenderHint(QPainter.RenderHint.Antialiasing)
		painter.setPen(Qt.PenStyle.NoPen)
		active = self.hovered or self.drag_offset is not None
		painter.setBrush(themeColor() if active else QColor(128, 128, 128, 110))
		width = 56 if active else 40
		painter.drawRoundedRect(QRectF((self.width() - width) / 2, self.height() - 6, width, 3), 1.5, 1.5)


class TargetCard(SimpleCardWidget):
	def __init__(self, page : 'StudioPage') -> None:
		super().__init__(page)
		self.page = page
		self.reader : Optional[VideoReader] = None
		self.frame_timer = QTimer(self)
		self.frame_timer.setSingleShot(True)
		self.frame_timer.setInterval(40)
		self.frame_timer.timeout.connect(self.show_frame)

		layout = QVBoxLayout(self)
		layout.setContentsMargins(16, 12, 12, 14)
		layout.setSpacing(8)
		header = card_header('Target Preview', self)
		self.info_label = elastic(CaptionLabel('', self))
		self.info_label.setTextColor('#707070', '#9a9a9a')
		header.insertWidget(1, self.info_label, 1)
		self.faces_button = TogglePushButton(FluentIcon.PEOPLE, 'Faces', self)
		self.faces_button.setToolTip('Show the faces FaceFusion detects in this frame with the current face settings.\nOutlined faces will be processed, dashed ones are skipped by the face selector.')
		self.faces_button.installEventFilter(ToolTipFilter(self.faces_button))
		self.faces_button.setChecked(bool(self.page.session.config.get('show_faces')))
		self.faces_button.toggled.connect(self.page.on_faces_toggled)
		header.addWidget(self.faces_button)
		self.mask_button = TogglePushButton(FluentIcon.PALETTE, 'Mask', self)
		self.mask_button.setToolTip('Shade the face mask FaceFusion would blend the new face through, with the current Face masker settings.\nIt follows the mask types, padding, blur, areas and regions as you change them.')
		self.mask_button.installEventFilter(ToolTipFilter(self.mask_button))
		self.mask_button.setChecked(bool(self.page.session.config.get('show_mask')))
		self.mask_button.toggled.connect(self.page.on_mask_toggled)
		header.addWidget(self.mask_button)
		self.landmarks_button = TogglePushButton(FluentIcon.FINGERPRINT, 'Landmarks', self)
		self.landmarks_button.setToolTip('Dot the facial landmarks FaceFusion finds, like the Face Debugger does, without turning it on.\nEach click steps through the 5 key points, all 68 points and Off.\nGreen dots are the 68 points of the face aligner, orange when it was unsure and only estimated them,\nblue dots are the 5 points the face is aligned by.')
		self.landmarks_button.installEventFilter(ToolTipFilter(self.landmarks_button))
		attach_landmarks_cycle(self.landmarks_button, landmarks_mode(self.page.session.config.get('show_landmarks')), self.page.on_landmarks_changed, 'Landmarks')
		header.addWidget(self.landmarks_button)
		header.addSpacing(6)
		self.view_switch = SegmentedWidget(self)
		self.view_switch.addItem('target', 'Target', lambda: self.pick_view('target'))
		self.view_switch.addItem('result', 'Result', lambda: self.pick_view('result'))
		self.view_switch.setCurrentItem('target')
		self.view_switch.setFixedWidth(170)
		header.addWidget(self.view_switch)
		header.addSpacing(6)
		browse_button = tool_button(FluentIcon.ADD, 'Choose target image or video', self)
		browse_button.clicked.connect(self.browse)
		clear_button = tool_button(FluentIcon.DELETE, 'Clear target', self)
		clear_button.clicked.connect(lambda: self.page.set_target(''))
		header.addWidget(browse_button)
		header.addWidget(clear_button)
		layout.addLayout(header)

		self.preview = PreviewView('Drop a target image or video here\nor click to browse', self)
		self.preview.setMinimumHeight(160)
		self.preview.files_dropped.connect(lambda paths: self.page.set_target(paths[0]))
		self.preview.clicked.connect(self.on_preview_clicked)
		self.preview.face_menu_requested.connect(self.page.show_face_menu)
		self.preview.face_clicked.connect(self.page.on_preview_face_clicked)
		layout.addWidget(self.preview, 1)
		# the faces of the shown frame as circles, the ringed one gets changed. only in Reference mode with Face Mapping off
		self.face_picker = FacePicker('Reference Face', self)
		self.face_picker.picked.connect(self.page.on_face_picked)
		self.face_picker.hide()
		layout.addWidget(self.face_picker)
		# what face detection found, and which setting to change when it found nothing usable, checked with the overlays off too
		self.faces_label = CaptionLabel('', self)
		self.faces_label.setWordWrap(True)
		layout.addWidget(self.faces_label)

		self.timeline = QWidget(self)
		timeline_layout = QHBoxLayout(self.timeline)
		timeline_layout.setContentsMargins(0, 0, 0, 0)
		timeline_layout.setSpacing(8)
		self.slider = Slider(Qt.Orientation.Horizontal, self.timeline)
		self.slider.setMinimumWidth(120)
		self.slider.valueChanged.connect(lambda _: self.frame_timer.start())
		self.slider.valueChanged.connect(lambda _: self.page.schedule_live_preview())
		self.slider.valueChanged.connect(lambda _: self.page.refresh_name_preview() if '{frame}' in self.page.output_name_edit.text() else None)
		guard_wheel(self.slider)
		self.time_label = CaptionLabel('00:00:00.00', self.timeline)
		self.time_label.setFixedWidth(150)
		self.time_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
		timeline_layout.addWidget(self.slider, 1)
		timeline_layout.addWidget(self.time_label)
		layout.addWidget(self.timeline)

		self.frame_tools = QWidget(self)
		tools_layout = QHBoxLayout(self.frame_tools)
		tools_layout.setContentsMargins(0, 0, 0, 0)
		tools_layout.setSpacing(6)
		self.reference_button = PushButton(FluentIcon.PEOPLE, 'Use as reference frame', self.frame_tools)
		self.reference_button.clicked.connect(self.use_reference_frame)
		self.trim_start_button = PushButton(FluentIcon.CUT, 'Trim start', self.frame_tools)
		self.trim_start_button.clicked.connect(lambda: self.set_trim('media_start'))
		self.trim_end_button = PushButton(FluentIcon.CUT, 'Trim end', self.frame_tools)
		self.trim_end_button.clicked.connect(lambda: self.set_trim('media_end'))
		self.trim_clear_button = tool_button(FluentIcon.CANCEL, 'Clear trim', self.frame_tools)
		self.trim_clear_button.clicked.connect(self.clear_trim)
		self.marker_label = CaptionLabel('', self.frame_tools)
		self.marker_label.setTextColor('#707070', '#9a9a9a')
		elastic(self.marker_label)
		for widget in [ self.reference_button, self.trim_start_button, self.trim_end_button, self.trim_clear_button ]:
			tools_layout.addWidget(widget)
		tools_layout.addSpacing(6)
		tools_layout.addWidget(self.marker_label, 1)
		layout.addWidget(self.frame_tools)

		# bottom row: preview progress while a preview runs, otherwise the last result, plus the result buttons
		result_row = QHBoxLayout()
		result_row.setContentsMargins(0, 2, 0, 0)
		result_row.setSpacing(8)
		# an indeterminate bar while facefusion starts up, the real bar once it reports progress
		self.busy_bar = IndeterminateProgressBar(self, start = False)
		self.progress_bar = ProgressBar(self)
		self.progress_bar.setRange(0, 1000)
		self.result_text = 'No result yet'
		self.result_label = elastic(CaptionLabel(self.result_text, self))
		self.result_label.setTextColor('#707070', '#9a9a9a')
		self.result_label.installEventFilter(ToolTipFilter(self.result_label))
		# a refused target's line is a link to the detector scores
		link_label(self.result_label, lambda: self.page.show_blocked_scores())
		# green like Batch's check: the result on show was made with the settings shown now
		self.made_check = CaptionLabel('✓', self)
		self.made_check.setTextColor('#0f7b0f', '#6ccb5f')
		self.made_check.setFont(getFont(16, QFont.Weight.Bold))
		self.made_check.setToolTip('Made with the current settings, sources, target and frame. It goes away when anything changes')
		self.made_check.installEventFilter(ToolTipFilter(self.made_check))
		self.made_check.hide()
		result_row.addWidget(self.made_check, 0, Qt.AlignmentFlag.AlignVCenter)
		# an output Start made with the settings shown now, the round check of the status line's Already made
		self.made_icon = IconWidget(InfoBarIcon.SUCCESS, self)
		self.made_icon.setFixedSize(16, 16)
		self.made_icon.setToolTip('Already made with the current settings, sources and target. It goes away when anything changes')
		self.made_icon.installEventFilter(ToolTipFilter(self.made_icon))
		self.made_icon.hide()
		result_row.addWidget(self.made_icon, 0, Qt.AlignmentFlag.AlignVCenter)
		for widget in [ self.busy_bar, self.progress_bar, self.result_label ]:
			result_row.addWidget(widget, 1, Qt.AlignmentFlag.AlignVCenter)
		self.progress_label = CaptionLabel('', self)
		self.progress_label.setTextColor('#707070', '#9a9a9a')
		self.progress_label.installEventFilter(ToolTipFilter(self.progress_label))
		result_row.addWidget(self.progress_label)
		# red like Batch's preview Stop, so it reads as a cancel
		self.preview_stop_button = tool_button(FluentIcon.CLOSE.colored(QColor('#d13438'), QColor('#ff6b6b')), 'Stop making this preview', self)
		self.preview_stop_button.clicked.connect(self.page.stop)
		result_row.addWidget(self.preview_stop_button)
		# Auto previews the frame by itself whenever something changes, the refresh button previews it now
		self.live_button = TogglePushButton(FluentIcon.SYNC, 'Auto', self)
		self.live_button.setToolTip('Make the preview again by itself whenever a setting, source, processor or the frame changes')
		self.live_button.installEventFilter(ToolTipFilter(self.live_button))
		self.live_button.setChecked(bool(self.page.session.config.get('live_preview')))
		self.live_button.toggled.connect(self.page.on_live_toggled)
		result_row.addWidget(self.live_button)
		self.preview_button = tool_button(FluentIcon.SYNC, 'Preview this frame now', self)
		self.preview_button.clicked.connect(self.page.preview_frame)
		result_row.addWidget(self.preview_button)
		self.open_result_button = tool_button(FluentIcon.VIEW, 'Open Preview', self)
		self.open_result_button.clicked.connect(lambda: self.page.open_path(self.page.last_output))
		self.open_result_button.setEnabled(False)
		self.show_result_button = tool_button(FluentIcon.SHARE, 'Open Preview in Explorer', self)
		self.show_result_button.clicked.connect(self.page.reveal_output)
		self.show_result_button.setEnabled(False)
		result_row.addWidget(self.open_result_button)
		result_row.addWidget(self.show_result_button)
		layout.addLayout(result_row)
		self.set_preview_progress(None)
		# the bottom edge drags the card taller or shorter
		self.grip = EdgeGrip(self)
		self.grip.dragged.connect(self.page.set_target_height)
		self.grip.released.connect(self.page.save_target_height)
		self.grip.reset.connect(lambda: (self.page.set_target_height(None), self.page.save_target_height()))

	def resizeEvent(self, event) -> None:
		super().resizeEvent(event)
		self.grip.setGeometry(0, self.height() - EdgeGrip.HEIGHT, self.width(), EdgeGrip.HEIGHT)
		self.grip.raise_()

	def set_preview_progress(self, ratio : Optional[float], text : str = '', tip : str = '') -> None:
		"""None hides the bar, a negative ratio shows the indeterminate bar, 0 to 1 shows progress"""
		busy = ratio is not None and ratio < 0
		self.busy_bar.setVisible(busy)
		if busy:
			self.busy_bar.start()
		else:
			self.busy_bar.stop()
		self.progress_bar.setVisible(ratio is not None and ratio >= 0)
		if ratio is not None and ratio >= 0:
			self.progress_bar.setValue(int(ratio * 1000))
		self.progress_label.setVisible(ratio is not None)
		self.progress_label.setText(text or ('Previewing…' if busy else '%d%%' % round(ratio * 100) if ratio is not None else ''))
		self.progress_label.setToolTip(tip)
		# not on the full bar a finished preview shows for a moment
		self.preview_stop_button.setVisible(ratio is not None and ratio < 1)
		self.result_label.setVisible(ratio is None)
		if ratio is not None:
			# a preview being made, the check comes back with a result of the settings shown
			self.made_check.hide()
			self.made_icon.hide()

	def set_result(self, path : str, detail : str = '', name : str = '') -> None:
		# a kept preview's name ends in the tag of its settings, it reads without it
		name = name or re.sub(r' [0-9a-f]{20}(\.jpg)$', r'\1', os.path.basename(path or ''))
		self.result_text = ('Result: %s' % name + ('  ·  ' + detail if detail else '')) if path else 'No result yet'
		self.result_label.setText(self.result_text)
		self.result_label.setToolTip(path)
		self.open_result_button.setEnabled(bool(path))
		self.show_result_button.setEnabled(bool(path))
		if path:
			# a new result shows whole: the compare divider goes back to the far left
			self.preview.split = 0.0
			self.preview.update()

	def set_blocked(self, text : str) -> None:
		# a refused target replaces the result line until the target changes or a check finds nothing
		self.result_label.setText(nsfw_link(text) if text else self.result_text)

	def browse(self) -> None:
		path, _ = QFileDialog.getOpenFileName(self, 'Choose target image or video', self.page.start_folder('target'), 'Images, videos and GIFs (*.jpg *.jpeg *.jfif *.png *.webp *.avif *.heic *.heif *.bmp *.tif *.tiff *.mp4 *.mov *.mkv *.avi *.webm *.m4v *.wmv *.mpg *.mpeg *.flv *.f4v *.gif);;All files (*)')
		if path:
			self.page.remember_folder('target', [ path ])
			self.page.set_target(os.path.normpath(path))

	def on_preview_clicked(self) -> None:
		if not self.page.target_path:
			self.browse()

	def pick_view(self, view : str) -> None:
		"""clicking the view that is already shown flips to the other one, so target and result can be compared without moving the mouse

		Result always shows the whole result: with the compare divider dragged right, it first moves the divider back"""
		if self.page.view == view:
			if view == 'result' and self.preview.reset_split():
				self.view_switch.setCurrentItem('result')
				return
			view = 'result' if view == 'target' else 'target'
		self.page.show_view(view)
		if view == 'result':
			self.preview.reset_split()

	def load(self, path : str) -> None:
		if self.reader:
			self.reader.release()
			self.reader = None
		kind = media_kind(path) if path else None
		self.timeline.setVisible(kind == 'video')
		self.frame_tools.setVisible(kind == 'video')
		self.info_label.setText('')
		if kind == 'video':
			self.reader = VideoReader(path)
			self.slider.blockSignals(True)
			self.slider.setRange(0, max(0, self.reader.frame_count - 1))
			self.slider.setValue(int(self.page.session.values.get('reference_frame_index') or 0) if self.reader.frame_count else 0)
			self.slider.blockSignals(False)
			self.show_frame()
		elif kind == 'image':
			frame = read_image(path)
			self.preview.set_pixmap(to_pixmap(frame))
			self.preview.set_faces([])
			if frame is not None:
				self.info_label.setText('%d × %d · image' % (frame.shape[1], frame.shape[0]))
		else:
			self.preview.set_pixmap(to_pixmap(None))
			self.preview.set_faces([])
		self.refresh_markers()

	def current_frame_index(self) -> int:
		return self.slider.value() if self.reader else 0

	def current_frame(self):
		if self.reader:
			return self.reader.read(self.current_frame_index())
		if self.page.target_path:
			return read_image(self.page.target_path)
		return None

	def show_frame(self) -> None:
		if not self.reader:
			return
		index = self.slider.value()
		frame = self.reader.read(index)
		if self.page.view == 'target':
			self.preview.set_pixmap(to_pixmap(frame))
			self.preview.set_faces([])
		else:
			self.page.on_result_scrubbed()
		self.time_label.setText('%s · #%d' % (format_timecode(index, self.reader.fps), index))
		if frame is not None:
			self.info_label.setText('%d × %d · %.2f fps · %d frames' % (frame.shape[1], frame.shape[0], self.reader.fps, self.reader.frame_count))

	def use_reference_frame(self) -> None:
		self.page.session.set_value('reference_frame_index', self.current_frame_index())
		self.page.session.notify.emit('success', 'Reference frame set', 'Faces will be matched against frame #%d.' % self.current_frame_index())

	def set_trim(self, dest : str) -> None:
		self.page.session.set_value(dest, self.current_frame_index())

	def clear_trim(self) -> None:
		self.page.session.set_value('media_start', None)
		self.page.session.set_value('media_end', None)

	def refresh_markers(self) -> None:
		values = self.page.session.values
		parts = [ 'Reference #%s' % (values.get('reference_frame_index') or 0) ]
		start, end = values.get('media_start'), values.get('media_end')
		if start is not None or end is not None:
			parts.append('Trim %s → %s' % ('start' if start is None else '#%d' % start, 'end' if end is None else '#%d' % end))
		self.marker_label.setText('   ·   '.join(parts))
		self.marker_label.setToolTip(' · '.join(parts))


class NameTagsView(FlyoutViewBase):
	"""explains the file name tags with what each one stands for right now, a click on a tag or an example uses it"""

	def __init__(self, page : 'StudioPage') -> None:
		super().__init__()
		self.page = page
		self.setFixedWidth(580)
		layout = QVBoxLayout(self)
		layout.setContentsMargins(20, 16, 20, 18)
		layout.setSpacing(8)
		layout.addWidget(StrongBodyLabel('File name tags', self))
		intro = CaptionLabel('Type tags in curly braces in the File name box, each one is replaced when the run starts. The extension comes from the target unless you type one. Leave the box empty for the automatic name, %s.' % AUTOMATIC_TEMPLATE, self)
		intro.setWordWrap(True)
		layout.addWidget(intro)

		values = page.name_tag_values()
		# without a target or source the examples would lose those parts, so placeholders stand in
		for tag in [ 'target', 'source' ]:
			values[tag] = values.get(tag) or tag
		grid = QGridLayout()
		grid.setHorizontalSpacing(12)
		grid.setVerticalSpacing(4)
		grid.setColumnStretch(1, 1)
		for row, (tag, description) in enumerate(NAME_TAGS):
			button = PushButton('{%s}' % tag, self)
			button.setToolTip('Insert {%s} at the cursor' % tag)
			button.installEventFilter(ToolTipFilter(button))
			button.clicked.connect(lambda _ = False, text = '{%s}' % tag: self.insert(text))
			label = CaptionLabel(getattr(page, 'TAG_DESCRIPTIONS', {}).get(tag, description), self)
			label.setWordWrap(True)
			value = CaptionLabel('1, 2, 3 …' if tag == 'n' else values.get(tag) or '(empty)', self)
			value.setTextColor('#707070', '#9a9a9a')
			value.setMaximumWidth(150)
			grid.addWidget(button, row, 0)
			grid.addWidget(label, row, 1)
			grid.addWidget(value, row, 2, Qt.AlignmentFlag.AlignRight)
		layout.addLayout(grid)

		layout.addSpacing(4)
		layout.addWidget(StrongBodyLabel('Examples', self))
		hint = CaptionLabel('Click one to use it. Shown with your current target, sources and settings.', self)
		hint.setTextColor('#707070', '#9a9a9a')
		layout.addWidget(hint)
		for example in NAME_EXAMPLES:
			result = os.path.basename(build_output_path(example, values, page.output_dir(), page.output_extension())[0])
			button = TransparentPushButton('%s   →   %s' % (example, result), self)
			button.clicked.connect(lambda _ = False, text = example: self.use(text))
			layout.addWidget(button, 0, Qt.AlignmentFlag.AlignLeft)

	def insert(self, text : str) -> None:
		edit = self.page.output_name_edit
		edit.insert(text)
		edit.setFocus()

	def use(self, text : str) -> None:
		self.page.output_name_edit.setText(text)
		self.page.output_name_edit.setFocus()


class SettingsColumn(QWidget):
	"""search, processors and option groups for one set of option values, the session's or a page's OptionStore"""

	def __init__(self, store, parent : Optional[QWidget] = None, header_widgets : Tuple[QWidget, ...] = (), expansion_key : str = '', preset_key : str = '', order_key : str = '') -> None:
		super().__init__(parent)
		self.store = store
		column = QVBoxLayout(self)
		column.setContentsMargins(0, 0, 0, 0)
		column.setSpacing(10)
		self.search_edit = SearchLineEdit(self)
		self.search_edit.setPlaceholderText('Search options')
		self.search_edit.textChanged.connect(self.apply_filter)
		search_row = QHBoxLayout()
		search_row.setContentsMargins(0, 0, 10, 0)
		search_row.addWidget(self.search_edit, 1)
		for widget in header_widgets:
			search_row.addWidget(widget)
		column.addLayout(search_row)
		self.preset_bar = PresetBar(self, preset_key, self)
		self.preset_bar.setContentsMargins(0, 0, 10, 0)
		column.addWidget(self.preset_bar)
		self.scroll = SingleDirectionScrollArea(self, Qt.Orientation.Vertical)
		self.scroll.setWidgetResizable(True)
		self.scroll.enableTransparentBackground()
		self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
		content = QWidget()
		content.setStyleSheet('background: transparent')
		# clicking empty space takes focus away from a control, so the wheel scrolls the page again
		content.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
		layout = QVBoxLayout(content)
		layout.setContentsMargins(0, 0, 10, 0)
		layout.setSpacing(10)
		self.processor_card = self.create_processor_card(content)
		layout.addWidget(self.processor_card)
		self.favorites_panel = FavoritesPanel(store, content)
		layout.addWidget(self.favorites_panel)
		# the processors' groups and the others in one list, dragged into any order by their titles
		self.option_panel = OptionPanel(store, STUDIO_GROUPS, expanded = [ 'face_selector' ], parent = content, favorites = True, info_icons = True, short_labels = True, expansion_key = expansion_key, order_key = order_key)
		layout.addWidget(self.option_panel)
		self.no_match_label = CaptionLabel('No settings match your search. Options of processors that are switched off, and groups the target does not use, are hidden.', content)
		self.no_match_label.setWordWrap(True)
		self.no_match_label.setTextColor('#707070', '#9a9a9a')
		self.no_match_label.hide()
		layout.addWidget(self.no_match_label)
		layout.addStretch(1)
		self.scroll.setWidget(content)
		column.addWidget(self.scroll, 1)
		store.value_changed.connect(self.on_value_changed)
		store.schema_changed.connect(self.rebuild)
		# hiding a processor in Settings rebuilds this column when it next shows, so the switches there stay quick
		self.needs_rebuild = False
		self.session().processors_shown_changed.connect(self.on_processors_shown_changed)
		self.rebuild()

	def on_processors_shown_changed(self) -> None:
		if self.isVisible():
			self.rebuild()
		else:
			# the values change at once, only the slow redraw of buttons and groups waits for the next show
			self.prune_processors()
			self.needs_rebuild = True

	def showEvent(self, event) -> None:
		super().showEvent(event)
		if self.needs_rebuild:
			self.rebuild()

	def create_processor_card(self, parent : QWidget) -> QWidget:
		card = SimpleCardWidget(parent)
		layout = QVBoxLayout(card)
		layout.setContentsMargins(16, 12, 12, 14)
		layout.setSpacing(10)
		header = card_header('Processors', card)
		self.processor_hint = elastic(CaptionLabel('', card))
		self.processor_hint.setTextColor('#707070', '#9a9a9a')
		header.insertWidget(1, self.processor_hint, 1)
		layout.addLayout(header)
		order_hint = CaptionLabel('Each frame goes through the processors that are on, left to right. Drag a button to change the order.', card)
		order_hint.setWordWrap(True)
		order_hint.setTextColor('#707070', '#9a9a9a')
		layout.addWidget(order_hint)
		self.processor_area = ProcessorArea(card)
		self.processor_area.reordered.connect(self.reorder_processors)
		layout.addWidget(self.processor_area)
		self.processor_buttons = {}
		return card

	def apply_filter(self, text : str) -> None:
		self.option_panel.set_filter(text)
		searching = bool(text.strip())
		# while searching the matches show in their own groups, the copies in favorites would only repeat them
		self.favorites_panel.setVisible(not searching)
		self.processor_card.setVisible(not searching)
		self.no_match_label.setVisible(searching and not self.option_panel.has_visible_cards())
		self.scroll.verticalScrollBar().setValue(0)

	def set_locks(self, locks : dict) -> None:
		"""grays out the rows something else decides, in their groups and in favorites"""
		for panel in (self.favorites_panel, self.option_panel):
			panel.set_locks(locks)

	def rebuild(self) -> None:
		self.needs_rebuild = False
		self.rebuild_processors()
		# without a dragged order the processors' groups lead, in the order of their buttons
		self.option_panel.groups = self.processor_order() + STUDIO_GROUPS
		self.option_panel.expanded = self.store.processors() + [ 'face_selector' ]
		self.option_panel.rebuild()
		self.favorites_panel.rebuild()

	def processor_order(self) -> List[str]:
		"""every installed processor in the order shown, the ones switched on run in this order"""
		schema = self.store.schema
		if not schema:
			return []
		# without a stored order the current run order leads, so nothing changes for existing setups
		stored = self.store.config.get(self.store.ORDER_KEY) or self.store.processors()
		# the ones hidden in Settings get no button, their place in the stored order is kept for when they show again
		shown = self.session().shown_processors()
		order = [ name for name in stored if name in shown ]
		return order + [ name for name in shown if name not in order ]

	def session(self):
		# the Studio column's store is the session itself, Batch's is an OptionStore that holds it
		return getattr(self.store, 'session', self.store)

	def prune_processors(self) -> None:
		"""keeps the run order in line with the shown processors: a processor hidden in Settings is switched off.
		quick, so it runs at once even while the column is hidden (a running batch reads these values)"""
		order = self.processor_order()
		if not order:
			return
		processors = [ name for name in order if name in self.store.processors() ]
		if not processors and self.store.processors():
			# hiding the last processor that was on switches on another, a run needs one
			processors = [ 'face_swapper' if 'face_swapper' in order else order[0] ]
		if processors != self.store.processors():
			self.store.set_value('processors', processors)

	def rebuild_processors(self) -> None:
		self.prune_processors()
		self.processor_area.clear()
		self.processor_buttons = {}
		order = self.processor_order()
		for processor in order:
			button = ProcessorButton(processor, processor.replace('_', ' ').title(), self.processor_area)
			button.setChecked(processor in self.store.processors())
			button.toggled.connect(self.apply_processor_buttons)
			self.processor_buttons[processor] = button
		self.processor_area.set_buttons([ self.processor_buttons[name] for name in order ])
		self.refresh_processor_hint()

	def reorder_processors(self, order : List[str]) -> None:
		self.store.config.set(self.store.ORDER_KEY, order)
		self.processor_area.set_buttons([ self.processor_buttons[name] for name in order ])
		self.apply_processor_buttons()

	def apply_processor_buttons(self) -> None:
		processors = [ button.name for button in self.processor_area.buttons if button.isChecked() ]
		# the last processor that is on stays on, a run without one would only copy the target
		if not processors and isinstance(self.sender(), ProcessorButton):
			button = self.sender()
			button.blockSignals(True)
			button.setChecked(True)
			button.blockSignals(False)
			getattr(self.store, 'session', self.store).notify.emit('info', 'One processor stays on', 'Switch on another processor first, then this one can be switched off.')
			return
		self.store.config.set(self.store.ORDER_KEY, [ button.name for button in self.processor_area.buttons ])
		if processors != self.store.processors():
			self.store.set_value('processors', processors)

	def refresh_processor_hint(self) -> None:
		processors = self.store.processors()
		for button in self.processor_buttons.values():
			button.set_position(processors.index(button.name) + 1 if button.name in processors else 0)
		self.processor_hint.setText(' → '.join(name.replace('_', ' ') for name in processors) if processors else 'Switch on at least one processor')
		self.processor_hint.setToolTip(self.processor_hint.text())

	def on_value_changed(self, dest : str, _ : object) -> None:
		if dest == 'processors':
			for name, button in self.processor_buttons.items():
				button.blockSignals(True)
				button.setChecked(name in self.store.processors())
				button.blockSignals(False)
			self.refresh_processor_hint()


class StudioPage(SourceSelection, QWidget):
	def __init__(self, session : Session, parent : Optional[QWidget] = None) -> None:
		super().__init__(parent)
		self.setObjectName('studio')
		self.session = session
		self.load_sources()
		self.target_path : str = session.config.get('target_path') or ''
		if self.target_path and not os.path.exists(self.target_path):
			self.target_path = ''
		self.view = 'target'
		# the picked target and the shown result while their copies are made (see set_target and prepare_result)
		self.converting_target = ''
		self.converting_result = ''
		self.last_output = ''
		self.pending_output = ''
		self.preview_mode = False
		# what the shown result was made from, so the compare slider pairs it with the right target frame
		self.result_info : dict = {}
		self.pending_info : dict = {}
		self.result_reader : Optional[VideoReader] = None
		self.blocked_target = ''
		# what the last nsfw check of the whole target said when it flagged it, a preview frame that goes through shows this again
		self.target_blocked_status = ''
		# the last nsfw check result for the target, the check only runs after facefusion refused a run or preview
		self.content_result : Optional[dict] = None
		self.check_target_is_frame = False
		self.check_path = ''
		# a refused preview shows the red bar, a refused run opens the window with what was flagged
		self.check_quiet = False
		self.live_after_check = False
		# live preview: changes restart a short timer, a change during a running preview queues one more
		self.live_timer = QTimer(self)
		self.live_timer.setSingleShot(True)
		self.live_timer.setInterval(600)
		self.live_timer.timeout.connect(self.run_live_preview)
		self.live_pending = False
		# with live preview off a change still looks for a preview or output made with the same settings to show
		self.known_timer = QTimer(self)
		self.known_timer.setSingleShot(True)
		self.known_timer.setInterval(300)
		self.known_timer.timeout.connect(self.show_known_result)
		# the tag of the earlier preview or output on show, so it is put on show only once
		self.known_shown : Optional[str] = None
		# facefusion prints no progress for a single image, so a preview's bar follows how long previews took before
		self.preview_clock = QTimer(self)
		self.preview_clock.setInterval(100)
		self.preview_clock.timeout.connect(self.tick_preview_progress)
		self.preview_started = 0.0
		self.preview_floor = 0.0
		self.preview_estimate = 'preview_seconds'
		# a face mapping preview runs several steps on one clock, timed apart from single previews
		self.preview_single_estimate = 'preview_seconds'
		self.preview_steps = 1
		# the time a Start run began, the clock counts up from it while it runs and leaves out the time it was paused
		self.run_started = 0.0
		self.run_clock = QTimer(self)
		self.run_clock.setInterval(1000)
		self.run_clock.timeout.connect(self.show_run_time)
		# Pause freezes a Start run in place, Free Memory ends it so Resume makes it again from the start
		self.paused = False
		self.paused_at = 0.0
		self.freeing = False
		self.freed = False
		# the Start run without face mapping as it was started, for Resume after Free Memory
		self.whole_run : Optional[dict] = None
		self.run_ratio = 0.0
		# the run bar shows a run of another page (a Batch), it is cleared when that ends
		self.foreign_status = False
		# face detection on the shown frame, rerun shortly after the frame or a face setting changes
		self.face_probe = FaceProbe(session, self)
		self.face_probe.scanned.connect(self.on_faces_scanned)
		self.face_probe.source_faces_found.connect(self.on_source_faces)
		self.face_probe.loading.connect(self.on_faces_loading)
		# the last scan of the shown frame, a face mapping preview of that frame finds its people in it
		self.frame_scan = None
		self.faces_timer = QTimer(self)
		self.faces_timer.setSingleShot(True)
		self.faces_timer.setInterval(250)
		self.faces_timer.timeout.connect(self.scan_faces)
		# the probe stops a while after the page is left, not at once: going back and forth between pages would kill it
		# while it starts ffmpeg, and Windows then shows an error box for that ffmpeg
		self.probe_stop_timer = QTimer(self)
		self.probe_stop_timer.setSingleShot(True)
		self.probe_stop_timer.setInterval(PROBE_STOP_DELAY)
		self.probe_stop_timer.timeout.connect(self.stop_hidden_probe)
		self.face_probe.people_found.connect(self.on_people_found)
		self.session.runner.began.connect(self.on_run_began)
		self.face_probe.people_progress.connect(lambda done, total: self.mapping_card.set_finding(done, total))
		# the faces of the last frame scan, a right click on a box names the face it belongs to
		self.shown_faces : List[dict] = []
		# a face mapping run: one facefusion run per mapped person, each on the original target, composed into one at the end
		self.chain : Optional[dict] = None
		self.chain_id = 0

		root = QVBoxLayout(self)
		root.setContentsMargins(24, 16, 24, 16)
		root.setSpacing(12)

		title_row = QHBoxLayout()
		title_row.addWidget(SubtitleLabel('Studio', self))
		self.version_label = CaptionLabel('', self)
		self.version_label.setTextColor('#707070', '#9a9a9a')
		title_row.addWidget(self.version_label)
		title_row.addStretch(1)
		root.addLayout(title_row)

		self.splitter = Splitter(Qt.Orientation.Horizontal, self)
		root.addWidget(self.splitter, 1)

		# left column: media, it scrolls when the window is too short for every card at its smallest
		left_scroll = ScrollArea(self.splitter)
		left_scroll.setWidgetResizable(True)
		left_scroll.enableTransparentBackground()
		left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
		left_scroll.setMinimumWidth(480)
		left_widget = QWidget()
		left_widget.setObjectName('studioMedia')
		left_widget.setStyleSheet('#studioMedia { background: transparent }')
		left_scroll.setWidget(left_widget)
		left = ShrinkingColumn(left_widget)
		# room on the right for the scroll bar, so it never sits on a card
		left.setContentsMargins(0, 0, 14, 0)
		left.setSpacing(12)
		self.source_card = SourceCard(self)
		self.target_card = TargetCard(self)
		self.target_card.preview.set_badge('Target')
		self.mapping_card = FaceMappingCard(self, self.find_people)
		self.mapping_card.changed.connect(self.on_mapping_changed)
		self.mapping_card.renamed.connect(self.save_mapping)
		self.output_card = self.create_output_card()
		left.addWidget(self.source_card)
		left.addWidget(self.mapping_card)
		left.addWidget(self.target_card)
		left.addWidget(self.output_card)
		left.addStretch(1)
		self.splitter.addWidget(left_scroll)
		# the target keeps its height when the face mapping opens, the cards below move down and the column scrolls
		# no saved height fits it to the window as if the face mapping were folded up
		self.left_scroll = left_scroll
		self.left_column = left
		self.target_height : Optional[int] = session.config.get('studio_target_height') or None
		self.target_fit_timer = QTimer(self)
		self.target_fit_timer.setSingleShot(True)
		self.target_fit_timer.setInterval(0)
		self.target_fit_timer.timeout.connect(self.fit_target)
		left_scroll.viewport().installEventFilter(self)
		# the lines in the column that wrap, each keeps the height of its rows (fit_wrapped)
		self.wrapped_lines = [ self.source_card.groups, self.mapping_card.footer_label, self.target_card.faces_label ]
		for widget in self.wrapped_lines:
			keep_wrapped(widget)
		for widget in [ self.source_card, self.mapping_card, self.mapping_card.body, self.target_card ] + self.wrapped_lines:
			widget.installEventFilter(self)

		# right column: search, processors + options
		self.settings_column = SettingsColumn(session, self.splitter, expansion_key = 'studio_groups_expanded', preset_key = 'studio_preset', order_key = 'studio_group_order')
		self.settings_column.setMinimumWidth(340)
		self.refresh_locks()
		self.splitter.addWidget(self.settings_column)
		self.splitter.setStretchFactor(0, 11)
		self.splitter.setStretchFactor(1, 9)
		self.splitter.setSizes(session.config.get('studio_split') or [ 1100, 900 ])
		self.splitter.splitterMoved.connect(lambda *_: self.session.config.set('studio_split', self.splitter.sizes()))
		# a double click on the grip splits the page in half again
		self.splitter.default_sizes = lambda total: [ total // 2, total - total // 2 ]
		self.splitter.reset.connect(lambda: self.session.config.set('studio_split', self.splitter.sizes()))

		root.addWidget(self.create_run_bar())

		session.value_changed.connect(self.on_value_changed)
		session.schema_changed.connect(self.on_schema_changed)
		session.busy_changed.connect(self.on_busy_changed)
		session.runner.progress.connect(self.on_progress)
		session.runner.log.connect(self.on_log)
		session.runner.finished.connect(self.on_finished)
		session.content_checked.connect(self.on_content_checked)
		session.batch_running_changed.connect(self.on_batch_running_changed)

		self.source_card.refresh(self.source_paths)
		self.target_card.load(self.target_path)
		self.load_mapping()
		self.on_schema_changed()
		self.refresh_name_preview()
		self.schedule_face_scan()
		# a preview or output made before with the settings the app starts with shows at once
		self.known_timer.start()

	# layout pieces

	def eventFilter(self, watched, event) -> bool:
		if event.type() in (QEvent.Type.Resize, QEvent.Type.LayoutRequest):
			self.target_fit_timer.start()
		return super().eventFilter(watched, event)

	def fitted_target_height(self) -> int:
		"""the room left for the target in the window with the face mapping folded up"""
		mapping = self.mapping_card
		folded = mapping.sizeHint().height()
		if mapping.body.isVisible():
			folded -= mapping.body.sizeHint().height() + mapping.layout().spacing()
		others = self.source_card.sizeHint().height() + folded + self.output_card.sizeHint().height() + 3 * self.left_column.spacing()
		return self.left_scroll.viewport().height() - others

	def fit_target(self) -> None:
		for widget in self.wrapped_lines:
			fit_wrapped(widget)
		card = self.target_card
		# a dragged height is never taller than the column shows
		dragged = min(self.target_height, self.left_scroll.viewport().height()) if self.target_height else None
		height = max(card.minimumSizeHint().height(), dragged or self.fitted_target_height())
		if card.height() != height or card.maximumHeight() != height:
			card.setFixedHeight(height)

	def set_target_height(self, height : Optional[int]) -> None:
		"""None fits the target to the window again"""
		# the edge drags down at most until the card is as tall as the column shows
		self.target_height = None if height is None else max(self.target_card.minimumSizeHint().height(), min(height, self.left_scroll.viewport().height()))
		self.fit_target()
		# the edge stays in view while it is dragged below the bottom of the column
		card = self.target_card
		if height is not None:
			self.left_scroll.ensureVisible(0, card.y() + card.height(), 0, 24)

	def save_target_height(self) -> None:
		self.session.config.set('studio_target_height', self.target_height)

	def create_output_card(self) -> QWidget:
		card = SimpleCardWidget(self)
		column = QVBoxLayout(card)
		column.setContentsMargins(16, 10, 12, 10)
		column.setSpacing(4)
		layout = QHBoxLayout()
		layout.setSpacing(8)
		column.addLayout(layout)
		# the space left where the results go sits under the word Output, so a long video does not fill the drive halfway
		self.drive_label = DriveLabel(self.output_dir, card)
		label_column = QVBoxLayout()
		label_column.setSpacing(0)
		label_column.addWidget(StrongBodyLabel('Output Folder', card))
		label_column.addWidget(self.drive_label)
		layout.addLayout(label_column)
		layout.addSpacing(8)
		self.output_dir_edit = LineEdit(card)
		self.output_dir_edit.setText(self.session.config.get('output_dir') or '')
		self.output_dir_edit.setPlaceholderText('Output folder')
		self.output_dir_edit.editingFinished.connect(lambda: self.session.config.set('output_dir', self.output_dir_edit.text().strip()))
		self.output_dir_edit.textChanged.connect(lambda _: self.refresh_name_preview())
		output_box, self.drive_bar = with_drive_bar(self.output_dir_edit, self.output_dir, card)
		self.output_dir_edit.textChanged.connect(lambda _: self.drive_bar.refresh())
		layout.addWidget(output_box, 3)
		browse_button = add_edit_button(self.output_dir_edit, FluentIcon.FOLDER, 'Choose output folder')
		browse_button.clicked.connect(self.browse_output_dir)
		self.output_name_edit = LineEdit(card)
		self.output_name_edit.setPlaceholderText('File name (automatic)')
		self.output_name_edit.setClearButtonEnabled(True)
		self.output_name_edit.setText(self.session.config.get('output_name') or '')
		self.output_name_edit.textChanged.connect(self.on_output_name_changed)
		layout.addWidget(self.output_name_edit, 2)
		self.tags_button = add_edit_button(self.output_name_edit, FluentIcon.TAG, 'File name tags and examples')
		self.tags_button.clicked.connect(self.show_name_tags)
		self.subfolders_button = TogglePushButton('Sub-Folders', card)
		self.subfolders_button.setToolTip('Save into <output folder>\\<source name>\\Images, Videos or Animated GIFs, created as needed')
		self.subfolders_button.installEventFilter(ToolTipFilter(self.subfolders_button))
		self.subfolders_button.setChecked(bool(self.session.config.get('output_subfolders')))
		self.subfolders_button.toggled.connect(self.on_subfolders_toggled)
		layout.addWidget(self.subfolders_button)
		open_button = tool_button(FluentIcon.SHARE, 'Open output folder', card)
		open_button.clicked.connect(self.open_output_folder)
		layout.addWidget(open_button)
		# what the file will be called, so tags can be checked before a run
		self.name_preview_label = elastic(CaptionLabel('', card))
		self.name_preview_label.setTextColor('#707070', '#9a9a9a')
		self.name_preview_label.installEventFilter(ToolTipFilter(self.name_preview_label))
		names_row = QHBoxLayout()
		names_row.setSpacing(12)
		names_row.addWidget(self.name_preview_label, 1)
		self.output_dir_edit.textChanged.connect(lambda _: self.drive_label.refresh())
		column.addLayout(names_row)
		return card

	def create_run_bar(self) -> QWidget:
		card = SimpleCardWidget(self)
		layout = QHBoxLayout(card)
		layout.setContentsMargins(16, 12, 16, 12)
		layout.setSpacing(10)
		self.start_button = PrimaryPushButton(FluentIcon.PLAY, 'Start', card)
		self.start_button.setFixedWidth(130)
		self.start_button.installEventFilter(ToolTipFilter(self.start_button))
		# while a Start run goes the same button pauses and resumes it
		self.start_button.clicked.connect(lambda: self.toggle_pause() if self.run_active() else self.start())
		self.stop_button = PushButton(FluentIcon.CLOSE, 'Stop', card)
		self.stop_button.clicked.connect(self.stop)
		self.stop_button.setEnabled(False)
		self.free_button = tool_button(FluentIcon.BROOM, 'Free Memory: end the paused run so its memory is free for other programs. Resume makes the result again from the start, a face mapping run only the step it was on.', card)
		self.free_button.setEnabled(False)
		self.free_button.clicked.connect(self.free_memory)
		self.check_button = PushButton(FluentIcon.CERTIFICATE, 'Check Faces', card)
		self.check_button.setToolTip("Look for faces in the target (only the trimmed part of a video) without processing it, to find out before a long run whether it will be left unchanged")
		self.check_button.installEventFilter(ToolTipFilter(self.check_button))
		self.check_button.clicked.connect(lambda: self.check_target_faces())
		layout.addWidget(self.start_button)
		layout.addWidget(self.stop_button)
		layout.addWidget(self.free_button)
		layout.addWidget(self.check_button)
		layout.addSpacing(10)

		status_layout = QVBoxLayout()
		status_layout.setSpacing(6)
		labels = QHBoxLayout()
		self.status_label = elastic(StatusLabel('Ready', card))
		labels.addWidget(self.status_label.done_icon)
		self.detail_label = elastic(CaptionLabel('', card))
		self.detail_label.setTextColor('#707070', '#9a9a9a')
		self.detail_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
		labels.addWidget(self.status_label, 1)
		labels.addWidget(self.detail_label, 1)
		status_layout.addLayout(labels)
		self.progress_bar = ProgressBar(card)
		self.progress_bar.setRange(0, 1000)
		self.progress_bar.setFixedHeight(MAIN_BAR_HEIGHT)
		self.progress_bar.setValue(0)
		status_layout.addWidget(self.progress_bar)
		# the stages of the run, under the bar of the whole run
		self.stage_bar = StageBar(card)
		# hidden when it would only repeat the bar above, its room stays so the card keeps its height
		policy = self.stage_bar.sizePolicy()
		policy.setRetainSizeWhenHidden(True)
		self.stage_bar.setSizePolicy(policy)
		status_layout.addWidget(self.stage_bar)
		self.refresh_stage_bar()
		layout.addLayout(status_layout, 1)
		layout.addSpacing(10)
		self.time_label = BodyLabel('', card)
		# wide enough for Total 1:23:45, so the button beside it stays put
		self.time_label.setMinimumWidth(90)
		self.time_label.setToolTip('How long the run has been going, and how long the last one took')
		self.time_label.installEventFilter(ToolTipFilter(self.time_label))
		layout.addWidget(self.time_label)
		layout.addSpacing(10)
		self.open_output_button = PushButton(FluentIcon.SHARE, 'Open Output Folder', card)
		self.open_output_button.setToolTip('Open the folder the results are saved to in File Explorer')
		self.open_output_button.installEventFilter(ToolTipFilter(self.open_output_button))
		self.open_output_button.clicked.connect(self.open_output_folder)
		layout.addWidget(self.open_output_button)
		return card

	# state

	def last_dir(self) -> str:
		for path in [ self.target_path ] + self.source_paths:
			folder = browse_dir(path) if path else None
			if folder:
				return folder
		return os.path.expanduser('~')

	def on_sources_changed(self, change : str) -> None:
		# a new selection too, Selected sources in the dropdowns shows the faces in use
		self.mapping_card.refresh_sources()
		self.refresh_name_preview()
		# an audio source turns an image target into a video
		self.refresh_locks()
		# a new or renamed group changes no run
		if change not in [ 'names', 'groups' ]:
			self.schedule_live_preview()

	def set_target(self, path : str) -> None:
		# a flash video or animated webp is copied off the ui thread first, the target changes once the copy is there
		self.converting_target = path
		if path:
			self.session.convert_files([ path ], lambda paths: self.on_target_converted(path, paths[0]))
		else:
			self.use_target(path)

	def on_target_converted(self, path : str, usable : str) -> None:
		# another target was picked meanwhile
		if self.converting_target == path:
			self.converting_target = ''
			self.use_target(usable)

	def use_target(self, path : str) -> None:
		if path and media_kind(path) not in [ 'image', 'video' ]:
			self.session.notify.emit('warning', 'Unsupported target', 'Choose an image or a video.')
			return
		if path != self.target_path:
			self.session.set_value('reference_frame_index', 0)
			self.session.set_value('media_start', None)
			self.session.set_value('media_end', None)
			self.target_blocked_status = ''
		self.target_path = path
		self.content_result = None
		self.target_card.set_blocked('')
		self.session.config.set('target_path', path)
		# a typed name belongs to the old target, a name made of tags works for any target
		if '{' not in self.output_name_edit.text():
			self.output_name_edit.clear()
		self.refresh_name_preview()
		self.show_view('target')
		self.target_card.load(path)
		self.load_mapping()
		self.refresh_locks()
		self.schedule_live_preview()

	def show_view(self, view : str) -> None:
		self.view = view
		self.target_card.view_switch.setCurrentItem(view)
		if view == 'result':
			self.target_card.preview.set_faces([])
			self.target_card.preview.set_warning(False)
			self.refresh_result()
		else:
			self.release_result_reader()
			self.target_card.preview.hint = 'Drop a target image or video here\nor click to browse'
			self.target_card.preview.set_badge('Target')
			self.schedule_face_scan()
			if self.target_card.reader:
				self.target_card.show_frame()
			else:
				self.target_card.load(self.target_path)

	def refresh_result(self) -> None:
		preview = self.target_card.preview
		info = self.result_info
		before = after = None
		hint = 'No result yet — press Start, or the refresh button for a preview'
		if self.last_output and os.path.exists(self.last_output):
			same_target = info.get('target') == self.target_path
			if info.get('preview'):
				before = info.get('frame')
				after = read_image(self.last_output)
			elif media_kind(self.last_output) == 'video' or is_animated_webp(self.last_output):
				if needs_conversion([ self.last_output ]):
					# an animated webp is read from its video copy, made off the ui thread, the result shows once it is there
					self.prepare_result(self.last_output)
					hint = 'Preparing the result…'
				else:
					# opencv only decodes the first frame of a webp
					read_path = usable_path(self.last_output)
					if not self.result_reader or self.result_reader.path != read_path:
						self.release_result_reader()
						self.result_reader = VideoReader(read_path)
					frame_index = self.target_card.current_frame_index() - info.get('trim_start', 0)
					after = self.result_reader.read(frame_index) if frame_index >= 0 else None
					before = self.target_card.current_frame() if same_target else None
					hint = 'This frame is outside the trimmed range of the result'
			else:
				after = read_image(self.last_output)
				before = read_image(self.target_path) if same_target else None
		if after is not None and before is not None:
			preview.set_compare(to_pixmap(before), to_pixmap(after))
			preview.set_badge('')
		else:
			preview.set_pixmap(to_pixmap(after))
			preview.set_badge('Result' if after is not None else '', right = True)
			preview.hint = hint

	def prepare_result(self, path : str) -> None:
		if self.converting_result != path:
			self.converting_result = path
			self.session.convert_files([ path ], lambda _: self.on_result_converted(path), quiet = True)

	def on_result_converted(self, path : str) -> None:
		self.converting_result = ''
		if self.view == 'result' and self.last_output == path:
			self.refresh_result()

	def on_result_scrubbed(self) -> None:
		# a preview shows one frame only, scrubbing away from it goes back to the target
		if self.result_info.get('preview'):
			self.show_view('target')
		else:
			self.refresh_result()

	def release_result_reader(self) -> None:
		# an open reader keeps the output file locked on windows
		if self.result_reader:
			self.result_reader.release()
			self.result_reader = None

	def on_schema_changed(self) -> None:
		schema = self.session.schema
		self.version_label.setText(('powered by FaceFusion %s' % schema.version) if schema else 'FaceFusion is not set up yet — open Settings')
		self.refresh_locks()
		if schema:
			self.known_timer.start()

	def on_value_changed(self, dest : str, _ : object) -> None:
		if dest == 'workflow_strategy' and not self.run_active():
			self.refresh_stage_bar()
		if self.session.schema and self.session.schema.options.get(dest, {}).get('group') not in LIVE_IGNORED_GROUPS and dest not in [ 'reference_frame_index', 'media_start', 'media_end' ]:
			self.schedule_live_preview()
		if dest == 'processors' or dest.endswith('_model'):
			self.refresh_name_preview()
		if dest in [ 'reference_frame_index', 'media_start', 'media_end' ]:
			self.target_card.refresh_markers()
		if dest == 'reference_frame_index' or self.session.schema and self.session.schema.options.get(dest, {}).get('group') in FACE_GROUPS + MASK_GROUPS:
			self.schedule_face_scan()
		if dest in LOCK_DRIVERS or dest.endswith('_model'):
			self.refresh_locks()

	def refresh_locks(self) -> None:
		"""grays out the rows a run will not read. the face selector rows: the ones Face Mapping decides while it maps
		someone, otherwise the ones the chosen mode leaves unused, the mode buttons show the mode Face Mapping runs in.
		then the rows the processors, models and the target leave unused (setting_locks)"""
		if not hasattr(self, 'settings_column'):
			return
		passes = self.mapping_passes()
		if not passes:
			locks = unused_locks(self.session.values.get('face_selector_mode') or 'reference')
		else:
			# everyone with the same sources is one run in many mode, otherwise reference runs (see launch_step)
			mode = 'many' if passes[0].get('many') else 'reference'
			unused = [ 'face_selector_order' ] + FILTER_OPTIONS + ([ 'reference_match_distance' ] if mode == 'many' else [])
			locks = { dest: (KEEP_VALUE, 'Not used by Face Mapping') for dest in unused }
			locks.update({ dest: (KEEP_VALUE, 'Face Mapping picks each face') for dest in [ 'reference_face_position', 'reference_frame_index' ] })
			locks['face_selector_mode'] = (mode, 'Set by Face Mapping')
		if self.session.schema:
			locks.update(setting_locks(self.session.schema, self.session.values, self.output_kind()))
		self.settings_column.set_locks(locks)

	def output_kind(self) -> str:
		"""'image' or 'video', what the run makes of the target. an image with an audio source makes a video and both
		kinds of output options count, it and no target give ''"""
		kind = media_kind(self.target_path) if self.target_path else None
		if kind == 'image':
			if is_animated_webp(self.target_path):
				return 'video'
			return '' if any(media_kind(path) == 'audio' for path in self.active_sources()) else 'image'
		return kind or ''

	# running

	def output_dir(self) -> str:
		return self.output_dir_edit.text().strip() or self.session.config.get('output_dir') or os.path.expanduser('~')

	def name_tag_values(self) -> Dict[str, str]:
		"""what each file name tag stands for right now"""
		sources = self.active_sources()
		ordered = [ path for path in sources if media_kind(path) == 'image' ] + [ path for path in sources if media_kind(path) != 'image' ]
		values = run_tag_values(self.session)
		values.update(
		{
			'target': os.path.splitext(os.path.basename(self.target_path))[0],
			'source': '+'.join(self.source_name(path) for path in ordered),
			'frame': str(self.target_card.current_frame_index())
		})
		return values

	def output_extension(self) -> str:
		if media_kind(self.target_path) == 'image' and any(media_kind(path) == 'audio' for path in self.active_sources()):
			return '.mp4'
		return animation_extension(self.target_path) or '.mp4'

	def build_output(self) -> Tuple[str, bool]:
		"""the output path and whether it replaces a file, inside <source name>\\Images, Videos or Animated GIFs when Sub-Folders is on"""
		return build_output(self.output_name_edit.text(), self.name_tag_values(), self.output_dir(), self.output_extension(), self.subfolders_button.isChecked(), animated = is_animation(self.target_path))

	def suggest_output_path(self) -> str:
		return self.build_output()[0]

	def on_output_name_changed(self, text : str) -> None:
		self.session.config.set('output_name', text.strip())
		self.refresh_name_preview()

	def on_subfolders_toggled(self, checked : bool) -> None:
		self.session.config.set('output_subfolders', checked)
		self.refresh_name_preview()

	def open_output_folder(self) -> None:
		# with Sub-Folders on, the folder the next result goes to once a run has made it
		folder = os.path.dirname(self.suggest_output_path()) if self.target_path else ''
		self.open_folder(folder if os.path.isdir(folder) else self.output_dir())

	def refresh_name_preview(self) -> None:
		if not hasattr(self, 'name_preview_label'):
			return
		template = self.output_name_edit.text()
		if not self.target_path:
			self.name_preview_label.setText('Choose a target to see the file name')
			self.name_preview_label.setToolTip('')
			return
		path, replaces = self.build_output()
		notes = [ 'automatic name, click the tag button to build your own' ] if not template.strip() else []
		if replaces and replaced_original(path, [ self.target_path ] + self.active_sources()):
			notes.append('this is one of the files you are using, choose another name or folder')
		elif replaces:
			notes.append('replaces the existing file, add {n} to keep both')
		unknown = unknown_tags(template)
		if unknown:
			notes.append('unknown tag %s is kept as typed' % ', '.join(unknown))
		name = os.path.relpath(path, self.output_dir()) if self.subfolders_button.isChecked() else os.path.basename(path)
		self.name_preview_label.setText('Saves As:  %s%s' % (name, ('   ·   ' + '   ·   '.join(notes)) if notes else ''))
		self.name_preview_label.setToolTip(path)

	def show_name_tags(self) -> None:
		Flyout.make(NameTagsView(self), self.tags_button, self.window(), FlyoutAnimationType.PULL_UP)

	def find_problem(self) -> Optional[tuple]:
		if not self.session.schema:
			return 'error', 'FaceFusion not set up', 'Open Settings and point the app at your FaceFusion v4 folder.'
		if not self.target_path:
			return 'warning', 'No target', 'Choose a target image or video first.'
		if not self.session.processors():
			return 'warning', 'No processor', 'Switch on at least one processor.'
		processors = self.run_processors()
		needs_source = any(processor in processors for processor in [ 'face_swapper', 'deep_swapper', 'lip_syncer' ])
		if needs_source and not self.active_sources() and 'deep_swapper' not in processors and not self.mapping_passes():
			if self.source_paths:
				return 'warning', 'No source selected', 'Click a source thumbnail to use it.'
			return 'warning', 'No source', 'Add at least one source face image.'
		return None

	def validate(self) -> bool:
		problem = self.find_problem()
		if problem:
			self.session.notify.emit(*problem)
		return problem is None

	# live preview

	def on_live_toggled(self, checked : bool) -> None:
		self.session.config.set('live_preview', checked)
		self.live_pending = False
		if checked:
			problem = self.find_problem()
			if problem:
				self.session.notify.emit('info', 'Live preview is on', 'It starts once this is fixed: ' + problem[2])
			self.schedule_live_preview()
		else:
			self.live_timer.stop()

	def schedule_live_preview(self) -> None:
		# whatever can change a preview can change which faces are found
		self.schedule_face_scan()
		self.refresh_made_check()
		if self.session.config.get('live_preview'):
			self.live_timer.start()
		else:
			self.known_timer.start()

	def run_live_preview(self) -> None:
		if self.freed:
			# a run paused with its memory freed waits for Resume, a preview would take its place
			return
		if self.show_known_result():
			# made before with these settings, it shows without a run
			self.live_pending = False
			return
		if self.session.batch_running:
			# a batch keeps facefusion between its runs, the preview follows when it ends
			self.live_pending = True
			return
		if self.chain:
			# between two passes nothing runs, the preview follows the last one
			self.live_pending = True
			return
		if self.session.runner.is_running() and self.preview_mode and self.pending_output and not self.chain and self.session.runner.worker is not None:
			# a change made while a preview is being made ends it at once, the worker finishes it unseen and makes the new one next
			self.session.runner.stop()
		if self.session.runner.is_running():
			# let the running preview finish and show, then run once more with the latest settings
			self.live_pending = self.preview_mode and self.session.facefusion_running
			# the check after a refused run or preview ends first, the preview follows unless it flags the target
			self.live_after_check = self.live_after_check or self.session.content_check_owner == 'studio'
			return
		if self.find_problem() is None:
			self.preview_frame()

	def stop(self) -> None:
		self.live_pending = False
		self.live_timer.stop()
		# with its memory freed, or between two face mapping steps, nothing of the run is running, what runs may be someone else's
		if self.freed or self.chain and not self.session.runner.is_running():
			self.freed = False
			self.whole_run = None
			if self.chain:
				self.end_chain()
			self.end_clock()
			self.status_label.setText('Stopped')
			self.detail_label.setText('')
			self.progress_bar.pause()
			self.stage_bar.pause()
			self.refresh_run_buttons()
			return
		self.end_pause()
		self.session.runner.stop()

	def prepare_target(self, then : Callable[[], None]) -> None:
		"""makes the target gif's video, then goes on, unless another target was chosen meanwhile"""
		target = self.target_path
		self.session.prepare_facefusion_video(target, then, lambda: self.target_path == target)

	def start(self) -> None:
		if not self.validate():
			return
		if self.session.batch_running:
			self.session.notify.emit('warning', 'Busy', 'A Batch is running. Start once it is done.')
			return
		if self.leaves_everyone() and not self.run_processors():
			self.session.notify.emit('warning', 'Nothing to change', 'Every face in Face Mapping is set to Leave unchanged, so the result would be the same as the target. Pick a source for a face, or turn Face Mapping off for a normal run.')
			return
		if self.mapping_passes() and not self.session.facefusion_video_ready(self.target_path):
			# a gif's passes run on its video, made off the ui thread first
			self.prepare_target(self.start)
			return
		self.live_timer.stop()
		self.live_pending = False
		output_path = self.suggest_output_path()
		# facefusion only finds out at the very end, after processing the whole target
		if not folder_is_writable(os.path.dirname(output_path)):
			self.session.notify.emit('error', 'Cannot save to this folder', 'StudioFF cannot save to %s. Choose another output folder, such as Videos or Documents.' % os.path.dirname(output_path))
			return
		original = replaced_original(output_path, [ self.target_path ] + self.active_sources())
		if original:
			self.session.notify.emit('error', 'This would replace your original', 'The result would be saved over %s, which this run uses. Choose another file name or output folder.' % os.path.basename(original))
			return
		info = { 'target': self.target_path, 'trim_start': int(self.session.values.get('media_start') or 0), 'tag': self.run_tag(False) }
		made = self.known_output(info.get('tag'))
		replaces = os.path.isfile(output_path)
		if made:
			remade = replaces and same_file(made.get('output'), output_path)
			box = MessageBox('Already Made', '%s was made with these settings already. Make it again?%s' % (os.path.basename(made.get('output')), ' The new one replaces it.' if remade else ''), self.window())
			box.yesButton.setText('Make Again')
			box.cancelButton.setText('Cancel')
			if not box.exec():
				return
			replaces = replaces and not remade
		if replaces and not self.confirm_replace(output_path):
			return
		passes = self.mapping_passes()
		if passes:
			# a gif's passes run on the video facefusion gets of it, the last step turns the result back into a gif
			target = self.session.facefusion_video(self.target_path)
			if not target:
				self.session.notify.emit('error', 'Face Mapping', 'Could not turn %s into a video. Check that ffmpeg is installed.' % os.path.basename(self.target_path))
				return
			self.start_clock()
			self.start_chain(passes, target, output_path, info, preview = False)
			if not self.chain:
				self.end_clock(False)
			return
		args = [ 'run' ]
		if self.active_sources():
			args += [ '-s' ] + self.active_sources()
		task = 'Processing ' + os.path.basename(self.target_path)
		# Face Mapping leaving everyone unchanged keeps the face processors out of the run
		values = dict(self.session.values, processors = self.run_processors(), face_swapper_maps = source_face_maps(self.active_sources()))
		if is_animation(self.target_path, output_path):
			# facefusion has no gif or animated webp support, the helper converts to video and back around the run
			work_dir = os.path.join(PREVIEW_DIR, 'gif')
			args = [ self.target_path, output_path, work_dir, '--' ] + args + self.session.option_args(values)
			script = os.path.join(APP_DIR, 'gif_run.py')
		else:
			args += [ '-t', self.target_path, '-o', output_path ] + self.session.option_args(values)
			script = 'facefusion.py'
		self.whole_run = { 'task': task, 'args': args, 'script': script, 'output': output_path, 'info': info }
		self.start_clock()
		if not self.launch_whole_run():
			self.whole_run = None
			self.end_clock(False)

	def confirm_replace(self, output_path : str) -> bool:
		"""asks before the result replaces a file that is already there"""
		box = MessageBox('Replace the existing file?', '%s is already in the output folder and this run would replace it.\n\nAdd {n} to the file name to keep both.' % os.path.basename(output_path), self.window())
		box.yesButton.setText('Replace')
		box.cancelButton.setText('Cancel')
		return bool(box.exec())

	def launch_whole_run(self) -> bool:
		run = self.whole_run
		self.pending_output = run.get('output')
		self.pending_info = run.get('info')
		self.preview_mode = False
		# a run that never started has no finish, the next one must not be taken for it
		if not self.session.run_facefusion(run.get('task'), run.get('args'), script = run.get('script')):
			self.pending_output = ''
			return False
		return True

	# pause

	def run_active(self) -> bool:
		"""whether a Start run is going, paused or with its memory freed too, previews are not"""
		return self.freed or bool(self.chain and not self.chain.get('preview')) or bool(self.pending_output and not self.preview_mode)

	def refresh_start_button(self) -> None:
		busy = self.session.runner.is_running() or self.session.batch_running
		# Free Memory needs a frozen run, between two face mapping steps nothing holds memory
		self.free_button.setEnabled(self.paused and not self.freed and busy and bool(self.pending_output) and not self.preview_mode)
		if self.run_active():
			self.start_button.setEnabled(True)
			self.start_button.setIcon(FluentIcon.PLAY if self.paused else FluentIcon.PAUSE)
			self.start_button.setText('Resume' if self.paused else 'Pause')
			self.start_button.setToolTip('Go on with the run where it was paused' if self.paused else 'Pause the run right where it is, it goes on from the same frame on Resume')
			return
		self.start_button.setIcon(FluentIcon.PLAY)
		self.start_button.setText('Start')
		self.start_button.setToolTip('')
		self.start_button.setEnabled(not busy and not self.chain)

	def refresh_run_buttons(self) -> None:
		busy = self.session.runner.is_running() or self.session.batch_running
		self.refresh_start_button()
		# a run paused with its memory freed comes first, nothing else starts until it is resumed or stopped
		self.check_button.setEnabled(not busy and not self.freed)
		self.target_card.preview_button.setEnabled(not busy and not self.freed)
		# only what Studio started can be stopped here: its run or preview, or its content check. a Batch run or preview
		# shows its progress on its own page
		own_task = bool(self.pending_output) or self.session.content_check_owner == 'studio'
		self.stop_button.setEnabled(busy and own_task or self.paused and self.run_active())

	def toggle_pause(self) -> None:
		if self.paused:
			self.resume_run()
		else:
			self.pause_run()

	def pause_run(self) -> None:
		self.paused = True
		self.paused_at = time.monotonic()
		self.run_clock.stop()
		self.progress_bar.pause()
		self.stage_bar.pause()
		# frozen, facefusion and its ffmpeg use no cpu or gpu, windows moves their memory to disk when other programs need it
		if self.pending_output and self.session.runner.is_running() and not self.session.runner.freeze(True):
			if not self.chain:
				self.end_pause()
				self.run_clock.start()
				self.progress_bar.resume()
				self.stage_bar.resume()
				self.session.notify.emit('warning', 'Could not pause', 'FaceFusion could not be paused. Stop ends the run.')
				self.refresh_run_buttons()
				return
			self.status_label.setText('Pausing after this step  ·  ' + self.session.task)
		else:
			self.show_paused()
		self.refresh_run_buttons()

	def show_paused(self) -> None:
		self.detail_label.setText('')
		if self.freed:
			name = os.path.basename(self.pending_info.get('target') or '')
			self.status_label.setText('Paused  ·  memory freed, Resume starts %s again' % ('this step of ' + name if self.chain else name))
		elif self.pending_output and self.session.runner.is_running():
			self.status_label.setText('Paused  ·  ' + self.session.task + (' at %d%%' % int(self.run_ratio * 100) if self.run_ratio else ''))
		else:
			self.status_label.setText('Paused  ·  Resume starts the next step')

	def end_pause(self) -> None:
		"""the clock leaves out the time the run was paused"""
		if self.paused:
			self.paused = False
			self.run_started += time.monotonic() - self.paused_at

	def resume_run(self) -> None:
		if self.freed and self.session.runner.is_running():
			self.session.notify.emit('warning', 'Busy', 'FaceFusion is running "%s". Resume once it is done.' % self.session.task)
			return
		self.end_pause()
		self.run_clock.start()
		self.show_run_time()
		self.progress_bar.resume()
		self.stage_bar.resume()
		if self.freed:
			self.freed = False
			if self.chain:
				self.run_chain_step()
			elif not self.launch_whole_run():
				self.whole_run = None
				self.end_clock()
				self.status_label.setText('Stopped')
		elif self.pending_output and self.session.runner.is_running():
			self.session.runner.freeze(False)
			self.status_label.setText(self.session.task)
		elif self.chain:
			# paused between two face mapping steps, the next one starts now
			self.run_chain_step()
		self.refresh_run_buttons()

	def free_memory(self) -> None:
		"""ends the frozen run and lets go of its memory, Resume makes it again from the start"""
		if not self.paused or self.freed or not self.pending_output or not self.session.runner.is_running():
			return
		self.freeing = True
		self.session.runner.stop()

	def start_clock(self) -> None:
		self.run_started = time.monotonic()
		self.run_clock.start()
		self.show_run_time()

	def run_seconds(self) -> float:
		return (self.paused_at if self.paused else time.monotonic()) - self.run_started

	def show_run_time(self) -> None:
		self.time_label.setText('⏱ ' + format_length(self.run_seconds()))

	def end_clock(self, show_total : bool = True) -> None:
		"""stops the clock of a Start run, it then says how long the run took"""
		if not self.run_started:
			return
		self.end_pause()
		self.run_clock.stop()
		self.time_label.setText('Total ' + format_length(self.run_seconds()) if show_total else '')
		self.run_started = 0.0

	def preview_frame(self) -> None:
		if not self.validate():
			return
		if self.session.batch_running:
			self.session.notify.emit('warning', 'Busy', 'A Batch is running. Preview once it is done.')
			return
		if self.freed:
			self.session.notify.emit('warning', 'Paused', 'Resume or stop the paused run first.')
			return
		if not self.session.facefusion_video_ready(self.target_path):
			# a gif's frame is read from its video, made off the ui thread first
			self.prepare_target(self.preview_frame)
			return
		if not self.prepare_frame(self.on_frame_prepared):
			return
		frame = self.preview_source_frame()
		if frame is None:
			self.session.notify.emit('error', 'Preview', 'Could not read the current frame.')
			return
		os.makedirs(PREVIEW_DIR, exist_ok = True)
		frame_path = PREVIEW_FRAME
		output_path = os.path.join(PREVIEW_DIR, 'result.jpg')
		for path in [ frame_path, output_path ]:
			try:
				os.remove(path)
			except OSError:
				pass
		write_image(frame_path, frame)
		info = { 'preview': True, 'target': self.target_path, 'frame': frame, 'frame_index': self.target_card.current_frame_index(), 'tag': self.run_tag(True) }
		passes = self.mapping_passes()
		if passes:
			self.start_chain(passes, frame_path, output_path, info, preview = True)
			return
		values = dict(self.session.values)
		values.update({ 'reference_frame_index': 0, 'media_start': None, 'media_end': None, 'workflow_mode': 'auto', 'output_image_quality': PREVIEW_IMAGE_QUALITY })
		# a single frame has no sound to sync lips to
		processors = self.run_processors()
		values['processors'] = [ processor for processor in processors if processor != 'lip_syncer' ]
		if not processors:
			# Face Mapping leaves every face unchanged and no whole frame processor is on
			self.show_unchanged_preview(output_path, frame_path, info, 'every face left unchanged')
			return
		if not values.get('processors'):
			self.session.notify.emit('warning', 'Preview', 'Lip sync needs the whole video, a single frame has nothing to preview. Click Start instead.')
			return
		args = [ 'run' ]
		image_sources = [ path for path in self.active_sources() if media_kind(path) == 'image' ]
		if image_sources:
			args += [ '-s' ] + image_sources
			values['face_swapper_maps'] = source_face_maps(image_sources)
		args += [ '-t', frame_path, '-o', output_path ] + self.session.option_args(values)
		self.pending_output = output_path
		self.pending_info = info
		self.preview_mode = True
		if not self.session.run_facefusion('Previewing frame #%d' % self.target_card.current_frame_index(), args, preview = True):
			self.pending_output = ''

	def prepare_frame(self, then : Callable[[], None]) -> bool:
		"""whether the shown frame of a video is read the way facefusion reads it. if not, that is done off the ui thread and
		then is called after it, unless another target was chosen meanwhile"""
		target, index = self.target_path, self.target_card.current_frame_index()
		if self.session.run_frame_ready(target, index):
			return True
		self.session.prepare_run_frame(target, index, then, lambda: self.target_path == target)
		return False

	def on_frame_prepared(self) -> None:
		if self.freed or self.chain or self.run_active() or self.session.batch_running or self.session.runner.is_running():
			# something else started while the frame was read, a live preview follows it
			if self.session.config.get('live_preview'):
				self.run_live_preview()
			return
		self.preview_frame()

	def preview_source_frame(self) -> Optional[numpy.ndarray]:
		"""the shown target frame a preview runs on, at most PREVIEW_MAX_SIDE on its short side"""
		frame = self.session.run_frame(self.target_path, self.target_card.current_frame_index(), self.target_card.current_frame())
		if frame is None:
			return None
		height, width = frame.shape[:2]
		scale = PREVIEW_MAX_SIDE / min(height, width)
		if scale < 1:
			frame = cv2.resize(frame, (max(1, round(width * scale)), max(1, round(height * scale))), interpolation = cv2.INTER_AREA)
		return frame

	# results made before with the same settings

	def run_tag(self, preview : bool) -> Optional[str]:
		"""the tag of what a preview of the shown frame, or Start, would make now: target, sources, face mapping and the
		settings that change the result. None while facefusion's options are not read yet"""
		schema = self.session.schema
		if not schema or not self.target_path:
			return None
		ignored = LIVE_IGNORED_GROUPS if preview else STUDIO_SYSTEM_GROUPS
		values = { dest: value for dest, value in self.session.values.items() if schema.options.get(dest, {}).get('group') not in ignored }
		if preview:
			# a preview runs on its one frame, untrimmed
			for dest in [ 'reference_frame_index', 'media_start', 'media_end' ]:
				values.pop(dest, None)
		data = { 'preview': preview, 'target': file_stamp(self.target_path), 'sources': [ file_stamp(path) for path in self.active_sources() ], 'values': values, 'passes': self.mapping_passes() }
		if preview:
			data['frame'] = self.target_card.current_frame_index()
		if self.leaves_everyone():
			# no passes either way, but this run keeps the face processors out
			data['leave_everyone'] = True
		if self.session.facefusion_change():
			data['facefusion'] = self.session.facefusion_change()
		return settings_tag(data)

	@staticmethod
	def known_preview(tag : Optional[str]) -> str:
		"""the kept preview made with these settings, its name ends in their tag"""
		if not tag or not os.path.isdir(KNOWN_DIR):
			return ''
		for name in os.listdir(KNOWN_DIR):
			if name.endswith(' ' + tag + '.jpg'):
				return os.path.join(KNOWN_DIR, name)
		return ''

	def remember_preview(self, tag : Optional[str], path : str, info : dict) -> str:
		"""keeps a copy of a preview by its settings, the newest KNOWN_PREVIEWS of them, and gives its path"""
		if not tag:
			return ''
		target = os.path.splitext(os.path.basename(info.get('target') or ''))[0]
		copy = os.path.join(KNOWN_DIR, '%s frame %d %s.jpg' % (target, info.get('frame_index', 0), tag))
		try:
			os.makedirs(KNOWN_DIR, exist_ok = True)
			old = self.known_preview(tag)
			if old:
				os.remove(old)
			shutil.copyfile(path, copy)
			kept = sorted((os.path.join(KNOWN_DIR, name) for name in os.listdir(KNOWN_DIR)), key = os.path.getmtime, reverse = True)
			for old in kept[KNOWN_PREVIEWS:]:
				os.remove(old)
		except OSError:
			return ''
		return copy

	def known_output(self, tag : Optional[str]) -> Optional[dict]:
		"""the output Start made with these settings, while its file is still there and nothing was written over it"""
		remembered = self.session.config.get('studio_finished') or {}
		entry = remembered.get(tag) if tag else None
		if not isinstance(entry, dict) or not is_untouched(entry):
			return None
		if not entry.get('stamp'):
			# remembered before stamps were kept: of several at one path only the last one made is what the file holds
			last = next((key for key, other in reversed(list(remembered.items())) if isinstance(other, dict) and other.get('output') == entry.get('output')), tag)
			return entry if last == tag else None
		return entry

	def remember_output(self, tag : Optional[str], path : str, info : dict) -> None:
		if not tag:
			return
		remembered = without_output(self.session.config.get('studio_finished') or {}, path)
		remembered.pop(tag, None)
		remembered[tag] = { 'output': path, 'stamp': output_stamp(path), 'trim_start': info.get('trim_start', 0), 'target': info.get('target') or '' }
		while len(remembered) > STUDIO_FINISHED:
			remembered.pop(next(iter(remembered)))
		self.session.config.set('studio_finished', remembered)

	def show_known_result(self) -> bool:
		"""shows the output Start made, or else the preview of the shown frame made, with the settings shown now, without
		a run. True when there is one. It is put on show once, not again on every change that keeps it"""
		if not self.target_path or self.run_active() or self.chain or self.find_problem() is not None:
			return False
		tag = self.run_tag(False)
		entry = self.known_output(tag)
		if entry:
			if self.known_shown != tag:
				self.known_shown = tag
				output = entry.get('output')
				self.release_result_reader()
				self.last_output = output
				self.result_info = { 'target': self.target_path, 'trim_start': entry.get('trim_start', 0), 'tag': tag }
				self.target_card.set_result(output, 'made before with these settings')
				self.refresh_made_check()
				self.status_label.setText('Already made — ' + os.path.basename(output), done = True)
				self.detail_label.setText('')
				self.show_view('result')
			return True
		if self.status_label.text().startswith('Already made'):
			self.status_label.setText('Ready')
		if not self.session.facefusion_video_ready(self.target_path):
			return False
		tag = self.run_tag(True)
		path = self.known_preview(tag)
		if not path:
			self.known_shown = None
			return False
		if self.known_shown != tag:
			if not self.prepare_frame(self.show_known_result):
				# it shows once its frame is read
				return True
			frame = self.preview_source_frame()
			if frame is None:
				return False
			self.known_shown = tag
			try:
				# the newest previews are the ones kept
				os.utime(path, None)
			except OSError:
				pass
			self.release_result_reader()
			self.last_output = path
			self.result_info = { 'preview': True, 'target': self.target_path, 'frame': frame, 'frame_index': self.target_card.current_frame_index(), 'tag': tag }
			# the copy's name is its settings tag, it reads as the preview it is
			self.target_card.set_result(path, 'preview of frame #%d, made before with these settings' % self.target_card.current_frame_index())
			self.show_view('result')
		self.refresh_made_check()
		return True

	def refresh_made_check(self) -> None:
		"""the green check under the preview: the result on show was made with the settings, sources, target and frame
		shown now. Any change takes it away until a result of those shows"""
		info = self.result_info or {}
		tag = info.get('tag')
		made = bool(tag) and bool(self.last_output) and os.path.isfile(self.last_output) and tag == self.run_tag(bool(info.get('preview')))
		self.target_card.made_check.setVisible(made and bool(info.get('preview')))
		self.target_card.made_icon.setVisible(made and not info.get('preview'))

	def preview_folder_file(self) -> str:
		"""the kept preview of the frame on show with the settings shown now, or else the newest kept one"""
		path = self.known_preview(self.run_tag(True))
		if path:
			return path
		if self.result_info.get('preview') and self.last_output and os.path.dirname(os.path.normcase(self.last_output)) == os.path.normcase(KNOWN_DIR):
			return self.last_output
		return 

	def on_busy_changed(self, busy : bool, task : str) -> None:
		self.refresh_run_buttons()
		run_bar = not self.session.task_is_preview
		if busy and run_bar:
			self.foreign_status = not self.pending_output and self.session.content_check_owner != 'studio'
			self.status_label.setText(task)
			self.detail_label.setText('Starting…')
			self.run_ratio = 0.0
			self.progress_bar.setValue(0)
			self.progress_bar.resume()
			self.stage_bar.clear()
			if self.own_run():
				target = (self.pending_info or {}).get('target') or ''
				self.stage_bar.set_picture(media_kind(target) == 'image' and not is_animation(target, self.pending_output))
			self.refresh_stage_bar()
		if busy and self.preview_mode and self.pending_output:
			# the later steps of a face mapping preview go on with the clock of its first step
			if not (self.chain and self.chain.get('index') > 0):
				self.preview_started = time.monotonic()
				self.preview_floor = 0.0
				self.preview_single_estimate = self.session.preview_key('preview_seconds')
				self.preview_steps = len(self.chain.get('steps')) if self.chain else 1
				self.preview_estimate = self.preview_single_estimate + ('_mapped%d' % self.preview_steps if self.preview_steps > 1 else '')
			self.preview_clock.start()
			self.tick_preview_progress()
		elif self.preview_clock.isActive() and self.chain and self.preview_mode:
			# between the steps of a face mapping preview the bar waits where it is
			self.preview_clock.stop()
		elif self.preview_clock.isActive():
			self.end_preview_progress()
		else:
			self.target_card.set_preview_progress(None)
		self.clear_foreign_status()

	def clear_foreign_status(self) -> None:
		"""the run bar goes back to Ready once a run of another page is over"""
		if self.foreign_status and not self.session.runner.is_running() and not self.session.batch_running:
			self.foreign_status = False
			self.status_label.setText('Ready')
			self.detail_label.setText('')
			self.progress_bar.setValue(0)

	def on_run_began(self) -> None:
		"""a preview made to wait for a stopped one counts its time from here"""
		if self.preview_mode and self.preview_clock.isActive():
			self.preview_started = time.monotonic()
			self.preview_floor = 0.0

	def end_preview_progress(self) -> None:
		# show the bar full for a moment so a finished preview does not look cut off
		self.preview_clock.stop()
		self.target_card.set_preview_progress(1.0)
		QTimer.singleShot(400, lambda: None if self.preview_clock.isActive() else self.target_card.set_preview_progress(None))

	def expected_preview_seconds(self) -> float:
		"""until a face mapping preview of this many steps was timed, each step counts as a single preview"""
		if self.preview_steps > 1 and not self.session.config.get(self.preview_estimate):
			return self.preview_steps * self.session.expected_preview_seconds(self.preview_single_estimate)
		return self.session.expected_preview_seconds(self.preview_estimate)

	def tick_preview_progress(self) -> None:
		"""moves the preview bar along the time previews usually take, slowing down near the end instead of stopping"""
		elapsed = time.monotonic() - self.preview_started
		expected = self.expected_preview_seconds()
		ratio = estimated_progress(elapsed, expected, self.preview_floor)
		left = expected - elapsed
		text = '%d%%' % (ratio * 100) + ('  ·  about %d s left' % round(left) if left >= 1 and self.preview_floor < 0.9 else '')
		self.target_card.set_preview_progress(ratio, text, 'Estimated from how long your previews took before (about %.1f s), FaceFusion does not report progress for a single frame' % expected)

	def on_progress(self, title : str, ratio : float, status : str) -> None:
		if not self.session.task or self.session.task_is_preview:
			return
		# the stage facefusion is on, Extracting, Processing, Merging
		self.status_label.setText('%s · %s' % (self.session.task, stage_name(title)) if title else self.session.task)
		self.detail_label.setText('%d%%  %s' % (round(ratio * 100), status))
		# Studio's own run: the stage bar shows each stage, the bar above it the run as a whole
		whole = overall_ratio(title, ratio, self.stage_bar.streamed) if self.own_run() and self.stage_bar.show_stage(title, ratio) else None
		self.refresh_stage_bar(False)
		self.run_ratio = ratio if whole is None else whole
		if not self.preview_clock.isActive():
			self.progress_bar.setValue(int(self.run_ratio * 1000))

	def refresh_stage_bar(self, read_strategy : bool = True) -> None:
		"""the stage bar shows only when it says more than the bar above: a video run, not a picture (Processing alone)"""
		if read_strategy:
			self.stage_bar.set_streamed(is_streamed(self.session.values))
		self.stage_bar.setVisible(not self.stage_bar.only_processing())

	def own_run(self) -> bool:
		"""whether what runs now is Studio's own Start run or a step of it, not a preview or another page's run"""
		return bool(self.pending_output) and not self.preview_mode

	def on_log(self, line : str) -> None:
		# the nsfw check's result lines are data for the session, not something to read
		if self.session.task and not self.session.task_is_preview and not line.startswith(('Traceback', CONTENT_RESULT_PREFIX)):
			self.detail_label.setText(line[-110:])
		# the last steps of a preview move its bar forward, of a face mapping preview only those of its last step
		last_step = not self.chain or self.chain.get('index') == len(self.chain.get('steps')) - 1
		if self.preview_clock.isActive() and last_step:
			self.preview_floor = preview_step_floor(line, self.preview_floor)
			self.tick_preview_progress()

	def on_finished(self, exit_code : int, elapsed : float) -> None:
		if self.freeing:
			# Free Memory: the run is gone, Resume makes it, or the step it was on, again
			self.freeing = False
			self.pending_output = ''
			self.freed = True
			self.run_ratio = 0.0
			self.progress_bar.setValue(0)
			self.stage_bar.clear()
			self.show_paused()
			self.refresh_run_buttons()
			return
		if not self.pending_output:
			return
		output_path, self.pending_output = self.pending_output, ''
		if self.live_pending:
			self.live_pending = False
			self.schedule_live_preview()
		if self.chain:
			chain = self.chain
			if exit_code == 0 and os.path.exists(output_path) and chain.get('index') < len(chain.get('steps')) - 1:
				chain['index'] += 1
				QTimer.singleShot(0, self.run_chain_step)
				return
			kind = chain.get('steps')[chain.get('index')].get('kind')
			# the whole face mapping run took this long, not only its last step, a Start run without the time it was paused
			elapsed = time.monotonic() - chain.get('started') if self.preview_mode else self.run_seconds()
			self.end_chain()
			if self.preview_mode and self.target_card.progress_bar.isVisible():
				self.end_preview_progress()
			if kind == 'compose' and exit_code not in [ 0, -1 ]:
				if not self.preview_mode:
					self.progress_bar.error()
					self.stage_bar.error()
				status, message = self.session.describe_run_error()
				self.status_label.setText(status if self.session.run_error() else 'Could not combine the passes (exit code %d)' % exit_code)
				self.session.notify.emit('error', 'Could not combine the passes', message)
				return
		elif not self.preview_mode:
			elapsed = self.run_seconds() if self.run_started else elapsed
			self.whole_run = None
			self.end_clock()
			self.refresh_run_buttons()
		if exit_code == 0 and os.path.exists(output_path):
			if self.preview_mode:
				# timed like the bar, a face mapping preview from its first step rather than from finding the people
				self.session.remember_preview_seconds(self.preview_estimate, time.monotonic() - self.preview_started)
			self.release_result_reader()
			if self.preview_mode:
				# the preview folder is emptied when the app closes, the kept copy is the one shown and opened
				output_path = self.remember_preview(self.pending_info.get('tag'), output_path, self.pending_info) or output_path
			else:
				self.remember_output(self.pending_info.get('tag'), output_path, self.pending_info)
			self.known_shown = self.pending_info.get('tag')
			self.last_output = output_path
			self.result_info = self.pending_info
			if not self.preview_mode:
				self.progress_bar.setValue(1000)
				self.stage_bar.finish()
				self.status_label.setText('Done — ' + os.path.basename(output_path), done = True)
				# the clock beside the bar says how long it took
				self.detail_label.setText('')
			elif self.status_label.text() == BLOCKED_STATUS:
				# an earlier frame was refused, this one went through. what is left is the whole target's own check
				self.status_label.setText(self.target_blocked_status or 'Ready')
				self.detail_label.setText('')
				self.target_card.set_blocked(self.target_blocked_status)
				if not self.target_blocked_status:
					self.blocked_target = ''
					self.progress_bar.setValue(0)
					self.progress_bar.resume()
			self.target_card.set_result(output_path, ('preview of frame #%d' % self.pending_info.get('frame_index', 0) if self.preview_mode else 'done') + ' in ' + format_seconds(elapsed))
			self.show_view('result')
			self.refresh_made_check()
			if self.preview_mode and self.pending_info.get('tag') != self.run_tag(True):
				# the settings changed while it was made, to ones made before: that one shows
				self.show_known_result()
			if not self.preview_mode:
				self.session.notify.emit('success', 'Finished', 'Saved %s in %s' % (os.path.basename(output_path), format_seconds(elapsed)))
				if self.session.config.get('open_output_when_done'):
					self.open_path(output_path)
		elif exit_code == -1:
			if not self.preview_mode:
				self.status_label.setText('Stopped')
				self.detail_label.setText('')
				self.progress_bar.pause()
				self.stage_bar.pause()
			else:
				self.target_card.result_label.setText('Preview stopped')
		else:
			if not self.preview_mode:
				self.progress_bar.error()
				self.stage_bar.error()
			image_target = self.preview_mode or media_kind(self.pending_info.get('target') or '') == 'image'
			blocked = self.session.nsfw_block_message(image_target)
			if blocked:
				self.status_label.setText(BLOCKED_STATUS)
				self.detail_label.setText('')
				self.target_card.set_blocked(BLOCKED_STATUS)
				# live preview would repeat the same warning on every change
				if self.preview_mode and self.blocked_target == self.target_path:
					return
				self.blocked_target = self.target_path
				if self.session.nsfw_block_is_certain():
					show_blocked_bar(self.window(), blocked, 'Show flagged frames', lambda: self.check_content())
				else:
					# an image gives no reason when it is refused, the check confirms it and finds what was flagged
					self.detail_label.setText('Confirming with the NSFW check…')
					# after every listener saw this run end, else Console takes the check for the failed run and loses its reason
					checked, quiet = (PREVIEW_FRAME, True) if self.preview_mode else ('', False)
					QTimer.singleShot(0, lambda: self.check_content(checked, quiet))
			else:
				status, message = self.session.describe_run_error()
				self.status_label.setText(status if self.session.run_error() else 'Failed (exit code %d)' % exit_code)
				self.detail_label.setText('')
				self.session.notify.emit('error', 'FaceFusion failed', message)

	# face detection

	def on_faces_toggled(self, checked : bool) -> None:
		self.session.config.set('show_faces', checked)
		self.on_overlay_toggled()

	def on_mask_toggled(self, checked : bool) -> None:
		self.session.config.set('show_mask', checked)
		self.on_overlay_toggled()

	def on_landmarks_changed(self, mode : str) -> None:
		self.session.config.set('show_landmarks', mode)
		self.on_overlay_toggled()

	def on_overlay_toggled(self) -> None:
		self.target_card.preview.set_faces([])
		self.shown_faces = []
		self.schedule_face_scan()

	def schedule_face_scan(self) -> None:
		# the faces are looked for with the overlays off too, so a frame without a face is always pointed out
		if self.isVisible():
			self.faces_timer.start()

	def showEvent(self, event) -> None:
		super().showEvent(event)
		self.probe_stop_timer.stop()
		self.schedule_face_scan()

	def hideEvent(self, event) -> None:
		super().hideEvent(event)
		self.probe_stop_timer.start()

	def stop_hidden_probe(self) -> None:
		if not self.isVisible() and not self.chain and not self.face_probe.is_finding_people():
			# the probe holds its models in memory, let them go while nobody looks
			self.faces_timer.stop()
			self.face_probe.stop()

	def scan_faces(self) -> None:
		card = self.target_card
		if not self.isVisible() or self.view != 'target' or self.chain:
			return
		if not self.target_path:
			card.preview.set_faces([])
			card.preview.set_warning(False)
			card.face_picker.hide()
			card.faces_label.setText('Choose a target to see the faces FaceFusion finds in it.')
			return
		if not self.session.is_configured() or not self.session.schema:
			card.faces_label.setText('Set up FaceFusion first, face detection runs in its environment.')
			return
		frame = card.current_frame()
		if frame is None:
			return
		frame_index = card.current_frame_index()
		reference = None
		reference_index = int(self.session.values.get('reference_frame_index') or 0)
		if card.reader and self.session.values.get('face_selector_mode') == 'reference' and reference_index != frame_index:
			reference = card.reader.read(reference_index)
		sources = [ path for path in self.active_sources() if media_kind(path) == 'image' ]
		mask = card.mask_button.isChecked()
		args = self.session.option_args(groups = FACE_GROUPS + (MASK_GROUPS if mask else []))
		self.face_probe.scan(frame, reference, sources, args, tag = (self.target_path, frame_index), mask = mask, people_file = self.people_file())

	def on_faces_loading(self, loading : bool) -> None:
		if loading:
			self.target_card.faces_label.setText('Loading the face models…')
			self.target_card.faces_label.setTextColor('#707070', '#9a9a9a')

	def on_faces_scanned(self, result : dict) -> None:
		tag = result.get('tag')
		if isinstance(tag, tuple) and tag[0] == 'pass':
			self.on_pass_located(tag, result)
			return
		card = self.target_card
		if tag != (self.target_path, card.current_frame_index()) or self.view != 'target':
			return
		self.frame_scan = None if result.get('error') else result
		faces = (result.get('faces') or []) if card.faces_button.isChecked() else []
		mask = read_mask(result.get('mask')) if card.mask_button.isChecked() else None
		people = self.mapping_card.active_people()
		mapped = is_mapped(people)
		boxes = []
		for index, face in enumerate(faces):
			person = face.get('person')
			if is_kept(people, person):
				# with a mapping a face is processed when its person has a source, the face selector is set per pass
				# the detection info stays above the box, the person's name goes under it
				name = '%s → %s' % (person_name(people, person), self.source_label(people[person].get('source'))) if people[person].get('source') else person_name(people, person)
				boxes.append((face.get('box'), face_tag(index, face), bool(people[person].get('source')) if mapped else bool(face.get('selected')), person_color(person), name))
			else:
				boxes.append((face.get('box'), face_tag(index, face), bool(face.get('selected')) and not mapped))
		self.shown_faces = faces
		card.preview.set_faces(boxes, (result.get('width') or 0, result.get('height') or 0), mask, face_landmarks(result, card.landmarks_button.landmarks_mode) if card.landmarks_button.isChecked() else None)
		lines = []
		problem = bool(result.get('error'))
		if mapped and not problem and result.get('faces'):
			faces = result.get('faces')
			found = '1 face detected' if len(faces) == 1 else '%d faces detected' % len(faces)
			named = [ face for face in faces if is_kept(people, face.get('person')) ]
			swapped = [ face for face in named if people[face.get('person')].get('source') ]
			how = 'Everyone is swapped in one run.' if all(person.get('source') for person in people) else 'Face mapping runs one pass per mapped person, the face selector is set for each pass.'
			lines.append('%s, %d of them mapped. %s' % (found, len(swapped), how) + ('' if len(named) == len(faces) else ' Faces without a name are left as they are, look for people again with the refresh button if someone is missing.'))
		else:
			reference_index = int(self.session.values.get('reference_frame_index') or 0) if card.reader else None
			lines.append(describe_faces(result, reference_index))
			count, fix = alike_faces(result, self.session.schema)
			if count:
				lines.append('(%d) faces look alike. %s.' % (count, fix))
			problem = problem or not any(face.get('selected') for face in result.get('faces') or [])
		if card.mask_button.isChecked() and not result.get('error'):
			schema = self.session.schema
			values = { dest: self.session.values.get(dest, schema.options.get(dest, {}).get('default')) for dest in [ 'face_mask_padding', 'face_mask_blur', 'face_mask_areas', 'face_mask_regions' ] } if schema else {}
			lines.append(describe_mask(result, values))
			problem = problem or not result.get('masked')
		if card.landmarks_button.isChecked() and not result.get('error'):
			lines.append(describe_landmarks(result, card.landmarks_button.landmarks_mode))
		card.faces_label.setText('\n'.join(line for line in lines if line))
		card.faces_label.setTextColor(*faces_text_color(result, problem))
		card.preview.set_warning(no_face(result))
		self.refresh_face_picker(result)

	def refresh_face_picker(self, result : dict) -> None:
		"""round crops of the faces in the shown frame, the ringed ones are those a run changes (FaceFusion's own
		face selector marks them in the scan). In Reference mode a click makes another face the reference;
		Many and One read no picked face, there the circles only show the ring. Face Mapping picks its own, the row hides there"""
		card = self.target_card
		picker = card.face_picker
		# Face Mapping picks each face itself, a second row of faces there only confuses (Nik)
		if result.get('error') or self.mapping_card.active_people():
			picker.hide()
			return
		mode = self.session.values.get('face_selector_mode') or 'reference'
		frame = card.current_frame()
		name = os.path.basename(self.target_path)
		faces = sorted((face for face in result.get('faces') or [] if face.get('position', -1) >= 0), key = lambda face: face.get('position'))
		crops = face_crops(frame, result, [ (face.get('position'), face) for face in faces ])
		chosen = [ face.get('position') for face in faces if face.get('selected') ]
		if mode != 'reference':
			self.pending_pick = None
			picker.set_title('Changed Faces')
			picker.set_click_tip(SWITCH_TIP)
			picker.set_faces(crops, chosen)
			picker.set_hint(selector_hint(mode, self.session.values.get('face_selector_order'), len(crops), len(chosen), name))
			picker.show()
			return
		picker.set_title('Reference Face')
		picker.set_click_tip('Click to change this face')
		pending = getattr(self, 'pending_pick', None)
		if pending and pending[:2] == (self.target_path, card.current_frame_index()) and int(self.session.values.get('reference_face_position') or 0) == pending[2]:
			if pending[2] not in chosen and pending[2] in [ face.get('position') for face in faces ]:
				# scanned before the click, keep the clicked face until a scan with it comes back
				return
		self.pending_pick = None
		reference_index = int(self.session.values.get('reference_frame_index') or 0)
		elsewhere = bool(card.reader) and reference_index != card.current_frame_index()
		count, fix = alike_faces(result, self.session.schema)
		if count:
			# every face within the Distance of the reference is changed, two lines, one would clip the fix
			hint = '(%d) faces look alike\n%s' % (count, fix)
		elif not crops:
			hint = 'No faces in this frame to pick from'
		elif elsewhere and chosen:
			hint = 'Picked on frame #%d, the ringed face looks most like it · click a face to pick it here instead' % reference_index
		elif elsewhere:
			hint = 'Picked on frame #%d, no face here looks like it, none is changed · click a face to pick it here instead' % reference_index
		elif len(crops) == 1 and chosen:
			hint = 'The only face in %s is changed' % name
		elif chosen:
			hint = 'The ringed face is changed in %s (Position %d) · click another person to change them instead' % (name, chosen[0])
		else:
			hint = 'No face is changed · click one to pick it'
		picker.set_faces(crops, chosen)
		picker.set_hint(hint)
		picker.show()

	def on_face_picked(self, key : int) -> None:
		"""a face circle: the face at that position becomes the reference, on the frame shown.
		in Many or One mode the click switches to Reference first (Nik)"""
		card = self.target_card
		if (self.session.values.get('face_selector_mode') or 'reference') != 'reference':
			self.session.set_value('face_selector_mode', 'reference')
			card.face_picker.set_title('Reference Face')
			card.face_picker.set_click_tip('Click to change this face')
		if card.reader and int(self.session.values.get('reference_frame_index') or 0) != card.current_frame_index():
			self.session.set_value('reference_frame_index', card.current_frame_index())
		self.session.set_value('reference_face_position', key)
		# the ring moves at once: the face scan that confirms it waits while Result shows or a preview is made,
		# and a scan started before the click must not put the ring back (refresh_face_picker)
		self.pending_pick = (self.target_path, card.current_frame_index(), key)
		card.face_picker.set_chosen(key)
		card.face_picker.set_hint('The ringed face is changed in %s (Position %d) · click another person to change them instead' % (os.path.basename(self.target_path), key))

	def on_preview_face_clicked(self, index : int) -> None:
		"""a face box in the picture works like its circle under it"""
		if not self.target_card.face_picker.isVisible() or not 0 <= index < len(self.shown_faces):
			return
		face = self.shown_faces[index]
		if face.get('position', -1) >= 0:
			self.on_face_picked(face.get('position'))

	def show_face_menu(self, index : int, position : QPoint) -> None:
		if not 0 <= index < len(self.shown_faces):
			return
		person = self.shown_faces[index].get('person')
		people = self.mapping_card.active_people()
		menu = RoundMenu(parent = self)
		if person is not None and person < len(people) and people[person].get('removed'):
			menu.addAction(Action(FluentIcon.ADD, 'Add %s back to Face Mapping' % person_name(people, person), triggered = lambda: self.mapping_card.restore_person(person)))
			menu.exec(position)
			return
		if not is_kept(people, person):
			menu.addAction(Action(FluentIcon.PEOPLE, 'Turn face mapping on to name this face', triggered = self.turn_mapping_on))
			menu.exec(position)
			return
		row = self.mapping_card.row(person)
		menu.addAction(Action(FluentIcon.EDIT, 'Rename %s' % person_name(people, person), triggered = lambda: (row.name_edit.setFocus(), row.name_edit.selectAll())))
		sources = RoundMenu('Use source', self)
		sources.setIcon(FluentIcon.PEOPLE)
		choices = [ (SELECTED, 'Selected sources') ] + self.source_choices()
		for value, label in choices:
			action = Action(label, triggered = lambda _ = False, value = value: row.set_source(value))
			action.setCheckable(True)
			action.setChecked(people[person].get('source') == value)
			sources.addAction(action)
		menu.addMenu(sources)
		menu.addAction(Action(FluentIcon.CANCEL, 'Leave unchanged', triggered = lambda: row.set_source(LEAVE)))
		menu.addSeparator()
		menu.addAction(Action(FluentIcon.DELETE, 'Remove %s from Face Mapping' % person_name(people, person), triggered = lambda: self.mapping_card.remove_person(person)))
		menu.exec(position)

	# face mapping

	def load_mapping(self) -> None:
		stored = (self.session.config.get('face_maps') or {}).get(self.target_path) if self.target_path else None
		self.mapping_card.set_people([ dict(person) for person in (stored or {}).get('people') or [] ], int((stored or {}).get('samples') or 0), (stored or {}).get('enabled', True))

	def on_mapping_changed(self) -> None:
		self.save_mapping()
		self.schedule_live_preview()

	def save_mapping(self) -> None:
		maps = dict(self.session.config.get('face_maps') or {})
		if self.mapping_card.people:
			maps[self.target_path] = { 'people': self.mapping_card.people, 'samples': self.mapping_card.samples, 'enabled': self.mapping_card.enabled }
		else:
			maps.pop(self.target_path, None)
			shutil.rmtree(people_dir(self.target_path), ignore_errors = True)
		# a target that is gone takes its mapping along, one on a drive that is not connected keeps it
		known : Dict[str, bool] = {}
		maps = { path: value for path, value in maps.items() if drive_is_off(path, known) or os.path.exists(path) }
		self.session.config.set('face_maps', maps)
		# redraws the face boxes, they carry the names
		self.schedule_face_scan()

	def people_file(self) -> Optional[str]:
		path = os.path.join(people_dir(self.target_path), PEOPLE_FILE) if self.target_path and self.mapping_card.active_people() else ''
		return path if path and os.path.isfile(path) else None

	def source_label(self, choice : str) -> str:
		if choice == SELECTED:
			return 'selected sources'
		if choice.startswith(GROUP_PREFIX):
			return next((group.get('name') for group in self.source_groups if group_value(group) == choice), 'missing group')
		return self.source_name(choice) if choice in self.source_paths else 'missing source'

	def find_people(self) -> None:
		if not self.target_path:
			self.session.notify.emit('warning', 'No target', 'Choose a target image or video first.')
			return
		if not self.session.is_configured() or not self.session.schema:
			self.session.notify.emit('error', 'FaceFusion not set up', 'Open Settings first, face detection runs in its environment.')
			return
		if not self.session.facefusion_video_ready(self.target_path):
			self.prepare_target(self.find_people)
			return
		start = end = None
		if media_kind(self.target_path) == 'video':
			# a later pass works on the trimmed output, so the reference frames have to be inside the trim
			start = self.session.values.get('media_start')
			end = self.session.values.get('media_end')
		# a gif is searched in the video its runs work on, so the reference frames are the ones the runs see
		path = self.session.facefusion_video(self.target_path)
		if not path:
			self.session.notify.emit('error', 'Find people', 'Could not turn %s into a video. Check that ffmpeg is installed.' % os.path.basename(self.target_path))
			return
		crops = people_dir(self.target_path)
		shutil.rmtree(crops, ignore_errors = True)
		self.mapping_card.set_finding(0, 0)
		self.face_probe.find_people(path, start, end, self.session.option_args(groups = FACE_GROUPS), crops, tag = self.target_path)

	def turn_mapping_on(self) -> None:
		if not self.mapping_card.active():
			self.mapping_card.on_find_clicked()

	def on_people_found(self, result : dict) -> None:
		if isinstance(result.get('tag'), tuple) and result.get('tag')[0] == 'check faces':
			self.on_target_faces_checked(result)
			return
		if result.get('tag') != self.target_path:
			return
		if result.get('error'):
			self.mapping_card.refresh_text()
			self.session.notify.emit('error', 'Find people', result.get('error'))
			return
		passes = self.mapping_passes()
		people = merge_people(self.mapping_card.people, result.get('people') or [])
		self.mapping_card.set_people(people, int(result.get('samples') or 0), bool(people))
		self.mapping_card.set_expanded(True)
		# finding the same people again leaves the runs as they were, so the preview is not made again, like after a rename
		if self.mapping_passes() == passes:
			self.save_mapping()
		else:
			self.on_mapping_changed()
		if not people:
			self.session.notify.emit('info', 'Find people', 'No face was found in the target. Try a lower Face detector Score or another Model.')

	def leaves_everyone(self) -> bool:
		"""Face Mapping is on and every person in it is set to Leave unchanged, so the face processors change nobody"""
		return bool(self.mapping_card.active_people()) and any(processor in FACE_PROCESSORS for processor in self.session.processors()) and not self.mapping_passes()

	def run_processors(self) -> List[str]:
		"""the processors a run without passes gets: no face processors while Face Mapping leaves everyone unchanged"""
		processors = self.session.processors()
		if self.leaves_everyone():
			processors = [ processor for processor in processors if processor not in FACE_PROCESSORS ]
		return processors

	def show_unchanged_preview(self, output_path : str, target : str, info : dict, text : str) -> None:
		"""a preview with no face to change shows the frame as it is"""
		write_image(output_path, read_image(target))
		self.release_result_reader()
		self.last_output = output_path
		self.result_info = info
		self.target_card.set_result(output_path, 'preview of frame #%d, %s' % (info.get('frame_index', 0), text))
		self.show_view('result')

	def mapping_passes(self) -> List[dict]:
		"""the runs a face mapping needs, none when there is no mapping or no processor follows the face selector"""
		people = self.mapping_card.active_people()
		if not people or not any(processor in FACE_PROCESSORS for processor in self.session.processors()):
			return []
		images = [ path for path in self.active_sources() if media_kind(path) == 'image' ]
		return plan_passes(people, images, self.source_paths, float(self.session.values.get('reference_match_distance') or 0.3), self.source_groups)

	def start_chain(self, passes : List[dict], target : str, output_path : str, info : dict, preview : bool) -> None:
		"""finds each mapped person in the target first, then runs the steps that swap them"""
		video = not preview and media_kind(target) == 'video'
		trim_start = int(self.session.values.get('media_start') or 0) if video else 0
		trim_end = self.session.values.get('media_end')
		for item in passes:
			if not item.get('many') and video and (item.get('frame') < trim_start or trim_end is not None and item.get('frame') >= trim_end):
				self.session.notify.emit('warning', 'Face Mapping', "%s's reference frame #%d is outside the trimmed part. Look for people again with the refresh button." % (item.get('label'), item.get('frame')))
				return
		shutil.rmtree(PASSES_DIR, ignore_errors = True)
		os.makedirs(PASSES_DIR, exist_ok = True)
		self.chain_id += 1
		# a gif or animated webp result: the gif or the webp's video copy, whose size the result is cropped to
		animation = self.target_path if not preview and is_animation(self.target_path, output_path) else ''
		# facefusion's face selector map swaps everyone in one run, only when nobody is left unchanged: a run that
		# matches faces to the closest person has no way to keep a look-alike of a mapped person as they are
		together = not passes[0].get('many') and len(passes) == len(self.mapping_card.active_people())
		self.chain = { 'id': self.chain_id, 'passes': passes, 'located': [], 'steps': [], 'index': 0, 'target': target, 'output': output_path, 'info': info, 'preview': preview, 'video': video, 'animation': animation, 'trim': self.session.option_args({ dest: self.session.values.get(dest) for dest in [ 'media_start', 'media_end' ] }), 'together': together, 'scans': self.reused_scans(info) if preview else {}, 'started': time.monotonic() }
		self.pending_info = info
		self.refresh_run_buttons()
		self.locate_next()

	def reused_scans(self, info : dict) -> dict:
		"""the target view's scan of the previewed frame, when it saw exactly the picture the preview runs on with the
		same face settings and people. a frame shrunk for the preview is scanned again: a small face can be found at one
		size and missed at the other, and the positions facefusion counts would no longer match"""
		scan = self.frame_scan
		request = (scan or {}).get('request') or {}
		frame, scanned = info.get('frame'), request.get('frame')
		if not scan or scan.get('tag') != (info.get('target'), info.get('frame_index')) or frame is None or scanned is None:
			return {}
		if frame.shape != scanned.shape or not (frame is scanned or numpy.array_equal(frame, scanned)):
			return {}
		if request.get('args') != self.session.option_args(groups = FACE_GROUPS + (MASK_GROUPS if request.get('mask') else [])):
			return {}
		people_file = self.people_file()
		if request.get('people_file') != people_file or people_file and os.path.isfile(people_file) and os.path.getmtime(people_file) >= request.get('sent', 0):
			return {}
		return { 0: scan }

	def end_chain(self) -> None:
		preview = self.chain.get('preview')
		self.chain = None
		shutil.rmtree(PASSES_DIR, ignore_errors = True)
		# a change made while the chain was looking for people still gets its preview
		if self.live_pending:
			self.live_pending = False
			self.schedule_live_preview()
		if not preview:
			self.freed = False
			self.end_clock()
		self.refresh_run_buttons()

	def fail_chain(self, message : str) -> None:
		preview = self.chain.get('preview')
		self.end_chain()
		# a preview leaves the run bar as it was
		if not preview:
			self.status_label.setText('Face mapping stopped')
			self.detail_label.setText('')
			self.progress_bar.error()
		self.session.notify.emit('error', 'Face Mapping', message)

	def locate_next(self) -> None:
		"""asks the probe where the next person is in their reference frame, the position depends on the sources"""
		chain = self.chain
		done = len(chain.get('located'))
		if done == len(chain.get('passes')):
			self.build_steps()
			return
		item = chain.get('passes')[done]
		if item.get('many'):
			chain['located'].append(item)
			self.locate_next()
			return
		# a preview leaves the run bar as it was, like a preview without face mapping
		if not chain.get('preview'):
			self.status_label.setText('Face mapping · finding %s' % item.get('label'))
			self.detail_label.setText('')
		# the faces found in a frame do not depend on whose sources they are for, people in the same frame share one scan
		scanned = chain.get('scans').get(item.get('frame') if chain.get('video') else 0)
		if scanned:
			self.on_pass_located(('pass', chain.get('id'), done), scanned)
			return
		frame = read_frame(chain.get('target'), item.get('frame') if chain.get('video') else 0)
		if frame is None:
			self.fail_chain('Could not read the reference frame of %s.' % item.get('label'))
			return
		self.face_probe.scan(frame, None, item.get('sources'), self.session.option_args(groups = FACE_GROUPS), tag = ('pass', chain.get('id'), done), people_file = self.people_file())

	def on_pass_located(self, tag : tuple, result : dict) -> None:
		chain = self.chain
		if not chain or tag != ('pass', chain.get('id'), len(chain.get('located'))):
			return
		item = chain.get('passes')[len(chain.get('located'))]
		if result.get('error'):
			self.fail_chain(result.get('error'))
			return
		chain['scans'][item.get('frame') if chain.get('video') else 0] = result
		faces = result.get('faces') or []
		# the face of this person, where several look like them the one at the place it was found
		candidates = [ face for face in faces if face.get('person') == item.get('person') ]
		if not chain.get('preview'):
			candidates = candidates or [ face for face in faces if box_overlap(face.get('box'), item.get('box')) > 0.3 ]
			candidates.sort(key = lambda face: -box_overlap(face.get('box'), item.get('box')))
		if not candidates and chain.get('preview'):
			# this person is not in the previewed frame, there is nothing to do for them
			chain['passes'].pop(len(chain.get('located')))
			self.locate_next()
			return
		if not candidates:
			self.fail_chain('Could not find %s in frame #%d any more. Look for people again with the refresh button.' % (item.get('label'), item.get('frame')))
			return
		position = candidates[0].get('position', -1)
		if position < 0:
			self.fail_chain("Could not find %s's face among the faces of frame #%d. Look for people again with the refresh button." % (item.get('label'), item.get('frame')))
			return
		chain['located'].append(dict(item, position = position))
		self.locate_next()

	def build_steps(self) -> None:
		"""one pass runs straight to the output, several run on the target side by side and are put together

		each pass works on the original target, so a face swapped in one pass can never be picked up by the
		reference face of another (swapping two people with each other works). a base run that changes no
		face gives the frames as facefusion writes them, the changes of every pass are added onto it
		"""
		chain = self.chain
		passes = chain.get('located')
		output_path = chain.get('output')
		if not passes:
			# nobody mapped is in the previewed frame: show it as it is
			target, info = chain.get('target'), chain.get('info')
			self.end_chain()
			self.show_unchanged_preview(output_path, target, info, 'no mapped face in it')
			return
		if chain.get('animation'):
			# the steps make a video, the last one turns it into the gif or animated webp
			output_path = os.path.join(PASSES_DIR, 'animation.mp4')
		if len(passes) == 1:
			chain['steps'] = [ { 'kind': 'pass', 'item': passes[0], 'output': output_path, 'all': True } ]
		elif chain.get('together') or chain.get('preview'):
			# a preview matches each person only to their own face in the frame (PREVIEW_MAP_DISTANCE), so the people
			# left as they are stay unchanged in one run too
			chain['steps'] = [ { 'kind': 'pass', 'items': passes, 'output': output_path, 'all': True } ]
		else:
			image_target = not chain.get('video')
			# lossless in between: png, or h264 at quality 100 in mkv
			middle = '.png' if image_target else '.mkv'
			frame_processors = [ processor for processor in self.session.processors() if processor in FRAME_PROCESSORS ]
			steps = [ { 'kind': 'base', 'item': passes[0], 'output': os.path.join(PASSES_DIR, 'base' + middle) } ]
			steps += [ { 'kind': 'pass', 'item': item, 'output': os.path.join(PASSES_DIR, 'pass_%d%s' % (index + 1, middle)) } for index, item in enumerate(passes) ]
			if frame_processors:
				steps.append({ 'kind': 'compose', 'output': os.path.join(PASSES_DIR, 'combined' + middle), 'lossless': True })
				steps.append({ 'kind': 'finish', 'output': output_path, 'processors': frame_processors })
			else:
				steps.append({ 'kind': 'compose', 'output': output_path })
			chain['steps'] = steps
		if chain.get('animation'):
			chain['steps'].append({ 'kind': 'animate', 'output': chain.get('output') })
		self.run_chain_step()

	def chain_task(self, step : dict) -> str:
		chain = self.chain
		kind = step.get('kind')
		item = step.get('item') or {}
		count = len(chain.get('located'))
		if kind == 'pass' and step.get('items'):
			what = 'swapping %d people · %s' % (count, ', '.join(item.get('label') for item in step.get('items')))
		elif kind == 'pass':
			names = ', '.join(self.source_name(path) for path in item.get('sources'))
			number = chain.get('located').index(item) + 1
			what = ('pass %d of %d · ' % (number, count) if count > 1 else '') + '%s → %s' % (names, item.get('label'))
		elif kind == 'base':
			what = 'reading the frames'
		elif kind == 'compose':
			what = 'combining %d passes' % count
		elif kind == 'animate':
			what = 'converting to ' + ('animated WebP' if step.get('output').lower().endswith('.webp') else 'GIF')
		else:
			what = ' → '.join(name.replace('_', ' ') for name in step.get('processors'))
		if chain.get('preview'):
			return 'Previewing frame #%d · %s' % (chain.get('info').get('frame_index', 0), what)
		return 'Processing %s · %s' % (os.path.basename(self.target_path), what[0].upper() + what[1:])

	def run_chain_step(self) -> None:
		chain = self.chain
		if not chain:
			return
		if self.paused:
			# paused between two steps, Resume starts the next one
			self.show_paused()
			self.refresh_run_buttons()
			return
		step = chain.get('steps')[chain.get('index')]
		self.pending_output = step.get('output')
		self.pending_info = chain.get('info')
		self.preview_mode = chain.get('preview')
		if step.get('kind') == 'compose':
			outputs = [ other.get('output') for other in chain.get('steps') if other.get('kind') == 'pass' ]
			base = chain.get('steps')[0].get('output')
			values = self.session.values
			settings = { 'image_quality': values.get('output_image_quality'), 'video_encoder': values.get('output_video_encoder'), 'video_quality': values.get('output_video_quality'), 'video_preset': values.get('output_video_preset'), 'audio_encoder': values.get('output_audio_encoder'), 'audio_quality': values.get('output_audio_quality'), 'audio_volume': values.get('output_audio_volume') }
			if step.get('lossless'):
				settings.update({ 'image_quality': 100, 'video_encoder': 'libx264', 'video_quality': 100, 'audio_encoder': 'flac', 'audio_volume': 100 })
			args = [ os.path.join(APP_DIR, 'compose_passes.py'), base, step.get('output'), json.dumps(settings), '--' ] + outputs
			started = self.session.run_python(self.chain_task(step), args, self.session.facefusion_root, preview = chain.get('preview'))
		elif step.get('kind') == 'animate':
			video = chain.get('steps')[chain.get('index') - 1].get('output')
			args = [ os.path.join(APP_DIR, 'gif_run.py'), '--finish', video, step.get('output'), chain.get('animation') ] + chain.get('trim')
			started = self.session.run_python(self.chain_task(step), args, self.session.facefusion_root)
		else:
			started = self.launch_step(step)
		# nothing will finish this step, so the chain must not wait for it
		if not started:
			self.pending_output = ''
			self.end_chain()

	def launch_step(self, step : dict) -> bool:
		chain = self.chain
		kind = step.get('kind')
		item = step.get('item') or {}
		preview = chain.get('preview')
		values = dict(self.session.values)
		if preview:
			values.update({ 'reference_frame_index': 0, 'media_start': None, 'media_end': None, 'workflow_mode': 'auto', 'output_image_quality': PREVIEW_IMAGE_QUALITY })
		processors = list(values.get('processors') or [])
		sources = list(item.get('sources') or [])
		target = chain.get('target')
		# lip sync needs a video target, a preview or an image has none
		audio = [ path for path in self.active_sources() if media_kind(path) == 'audio' ] if chain.get('video') else []
		if not chain.get('video'):
			processors = [ processor for processor in processors if processor != 'lip_syncer' ]
		values['face_swapper_maps'] = source_face_maps(sources)
		if kind == 'finish':
			# the combined passes get the whole frame processors, already trimmed and scaled
			target = chain.get('steps')[chain.get('index') - 1].get('output')
			processors = step.get('processors')
			values.update({ 'media_start': None, 'media_end': None, 'output_video_scale': 1.0, 'output_image_scale': 1.0 })
			sources = []
			audio = []
		else:
			if not step.get('all'):
				# whole frame processors run once at the end, and nothing is lost in between
				processors = [ processor for processor in processors if processor not in FRAME_PROCESSORS ]
				# the audio too, it is encoded and its volume set once, in the last step
				values.update({ 'output_video_encoder': 'libx264', 'output_video_quality': 100, 'output_image_quality': 100, 'output_audio_encoder': 'flac', 'output_audio_volume': 100 })
			if step.get('items'):
				# one source list for everyone, each person's map takes the largest face of their own sources
				sources = list(dict.fromkeys(path for other in step.get('items') for path in other.get('sources')))
				values.update(person_face_maps(step.get('items'), sources, chain.get('video')), face_selector_mode = 'reference')
				if preview:
					values['reference_match_distance'] = PREVIEW_MAP_DISTANCE
			elif item.get('many'):
				# everyone mapped, nobody filtered out, like the reference runs that never filter
				values.update({ 'face_selector_mode': 'many', 'face_selector_genders': None, 'face_selector_races': None, 'face_selector_age_start': None, 'face_selector_age_end': None })
			else:
				values.update({ 'face_selector_mode': 'reference', 'reference_frame_index': item.get('frame') if chain.get('video') else 0, 'reference_face_position': item.get('position'), 'reference_match_distance': item.get('distance') })
			if kind == 'base':
				# a distance of 0 matches no face, the frames go through unchanged
				values['reference_match_distance'] = 0.0
		values['processors'] = processors
		args = [ 'run' ] + ([ '-s' ] + sources + audio if sources or audio else []) + [ '-t', target, '-o', step.get('output') ] + self.session.option_args(values)
		return self.session.run_facefusion(self.chain_task(step), args, preview = preview)

	# nsfw check

	def on_batch_running_changed(self, running : bool) -> None:
		# the gaps between a batch's runs belong to it, Studio starts nothing then
		self.refresh_run_buttons()
		self.clear_foreign_status()
		if not running and self.live_pending:
			self.live_pending = False
			self.schedule_live_preview()

	def check_content(self, target : str = '', quiet : bool = False) -> None:
		"""finds what facefusion's nsfw filter flagged in a refused target, or in the given file (a preview frame).
		quiet shows the red bar in place of the window"""
		target = target or self.target_path
		if not target:
			self.session.notify.emit('warning', 'No target', 'Choose a target image or video first.')
			return
		self.check_quiet = quiet
		self.check_path = self.target_path
		self.check_target_is_frame = target != self.target_path
		trim_start = trim_end = None
		if media_kind(target) == 'video':
			trim_start = self.session.values.get('media_start')
			trim_end = self.session.values.get('media_end')
		self.session.run_content_check('studio', [ target ], trim_start, trim_end)

	def on_content_checked(self, owner : str, results : list, exit_code : int) -> None:
		if owner != 'studio':
			return
		result = results[0] if results else None
		live_after_check, self.live_after_check = self.live_after_check, False
		if self.check_path != self.target_path:
			# the target changed while it was checked
			self.status_label.setText('Ready')
			self.detail_label.setText('')
			if live_after_check:
				self.schedule_live_preview()
			return
		if exit_code == -1:
			self.status_label.setText('NSFW check stopped')
			self.progress_bar.pause()
			return
		if exit_code != 0 or not result:
			self.progress_bar.error()
			self.status_label.setText('NSFW check failed (exit code %d)' % exit_code)
			self.session.notify.emit('error', 'NSFW check failed', 'See Console for the full log.')
			if live_after_check:
				self.schedule_live_preview()
			return
		if self.check_target_is_frame:
			# a preview checks the extracted frame, the dialog should name the frame on the target
			result = dict(result, path = self.target_path, kind = 'image')
			if media_kind(self.target_path) == 'video':
				result['frame_label'] = self.pending_info.get('frame_index')
		self.content_result = result
		title, message = describe_result(result)
		if not self.check_target_is_frame:
			self.target_blocked_status = '⛔ ' + title if result.get('blocked') else ''
		if result.get('blocked'):
			self.progress_bar.error()
			self.status_label.setText(BLOCKED_STATUS)
			self.detail_label.setText('')
			self.target_card.set_blocked(BLOCKED_STATUS)
			# a live preview of this target would only be refused, its warning would repeat this one
			self.blocked_target = self.target_path
			if self.check_quiet:
				# loading a target makes a preview, which should not open a dialog, the bar leads to it
				show_blocked_bar(self.window(), message, 'Show flagged frames', self.show_content_result)
			else:
				self.show_content_result()
			return
		self.target_card.set_blocked('')
		if live_after_check:
			self.schedule_live_preview()
		# the run failed for some other reason
		self.status_label.setText('Failed: FaceFusion stopped without a reason')
		self.detail_label.setText('The NSFW check found nothing')
		self.session.notify.emit('error', 'FaceFusion failed', "It stopped without giving a reason, and its NSFW filter found nothing in the target. See Console for the full log.")

	# face check

	def check_target_faces(self) -> None:
		"""Check Faces: looks for faces in the target (the trimmed part of a video) with the face settings"""
		if not self.target_path:
			self.session.notify.emit('warning', 'No target', 'Choose a target image or video first.')
			return
		if not self.session.is_configured() or not self.session.schema:
			self.session.notify.emit('warning', 'FaceFusion not ready', 'Its options are not loaded yet. Try again in a moment, or see the FaceFusion page.')
			return
		if not self.session.facefusion_video_ready(self.target_path):
			self.prepare_target(self.check_target_faces)
			return
		start = end = None
		if media_kind(self.target_path) == 'video':
			start = self.session.values.get('media_start')
			end = self.session.values.get('media_end')
		path = self.session.facefusion_video(self.target_path)
		if not path:
			self.status_label.setText('Face check failed')
			self.session.notify.emit('error', 'Check Faces', 'Could not turn %s into a video. Check that ffmpeg is installed.' % os.path.basename(self.target_path))
			return
		self.progress_bar.resume()
		self.progress_bar.setValue(500)
		self.status_label.setText('Looking for faces in the target…')
		self.detail_label.setText('')
		self.face_probe.find_people(path, start, end, self.session.option_args(groups = FACE_GROUPS), '', tag = ('check faces', self.target_path), samples = FACE_CHECK_SAMPLES)

	def on_target_faces_checked(self, result : dict) -> None:
		if result.get('tag')[1] != self.target_path:
			return
		self.progress_bar.setValue(1000)
		if result.get('error'):
			self.progress_bar.error()
			self.status_label.setText('Face check failed')
			self.session.notify.emit('error', 'Check Faces', result.get('error'))
			return
		people = len(result.get('people') or [])
		if not people:
			self.progress_bar.error()
			self.status_label.setText('⚠ No face detected in the target')
			self.session.notify.emit('warning', 'No face detected', "FaceFusion found no face in the target with these face settings, so a run would leave it unchanged. Try a lower Face detector Score or another Model.")
			return
		found = '(%d) %s found' % (people, 'person' if people == 1 else 'people')
		self.status_label.setText('✓ ' + found)
		self.session.notify.emit('success', 'Face check passed', '%s in the target.' % found)

	def show_content_result(self) -> None:
		if self.content_result:
			NsfwDialog(self.content_result, self.window(), self.jump_to_frame).exec()

	def show_blocked_scores(self) -> None:
		"""the red refused line was clicked: the check's result when there is one, else the check runs and opens it"""
		if self.content_result and self.content_result.get('blocked'):
			self.show_content_result()
		else:
			self.check_content(PREVIEW_FRAME if self.preview_mode else '')

	def jump_to_frame(self, frame_index : int) -> None:
		self.show_view('target')
		self.target_card.slider.setValue(frame_index)

	def browse_output_dir(self) -> None:
		path = QFileDialog.getExistingDirectory(self, 'Choose output folder', self.output_dir())
		if path:
			self.output_dir_edit.setText(os.path.normpath(path))
			self.session.config.set('output_dir', os.path.normpath(path))

	def reveal_output(self) -> None:
		"""Open Preview in Explorer: the kept previews folder, with the preview of this frame and settings picked when
		there is one. The output folder has its own button"""
		path = self.preview_folder_file()
		if path:
			show_in_folder(path)
		else:
			os.makedirs(KNOWN_DIR, exist_ok = True)
			self.open_folder(KNOWN_DIR)

	@staticmethod
	def open_path(path : str) -> None:
		if path:
			QDesktopServices.openUrl(QUrl.fromLocalFile(path))

	@staticmethod
	def open_folder(path : str) -> None:
		# made first, a folder the first run has not made yet still opens
		if path:
			os.makedirs(path, exist_ok = True)
			QDesktopServices.openUrl(QUrl.fromLocalFile(path))
