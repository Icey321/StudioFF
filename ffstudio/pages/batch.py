import glob
import hashlib
import json
import os
import re
import shutil
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

import cv2
from PySide6.QtCore import QEvent, QFileSystemWatcher, QItemSelectionModel, QPoint, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetrics, QKeySequence, QPainter, QPainterPath, QPen, QPixmap, QShortcut
from PySide6.QtWidgets import QAbstractItemView, QApplication, QFileDialog, QHBoxLayout, QListWidgetItem, QToolTip, QVBoxLayout, QWidget
from qfluentwidgets import Action, BodyLabel, CaptionLabel, ComboBox, FluentIcon, Flyout, FlyoutAnimationType, LineEdit, ListItemDelegate, ListWidget, MessageBox, PrimaryPushButton, ProgressBar, PushButton, RoundMenu, SegmentedWidget, SimpleCardWidget, Slider, StrongBodyLabel, SubtitleLabel, TogglePushButton, ToggleToolButton, ToolTipFilter, TransparentPushButton, getFont, isDarkTheme, themeColor

from ffstudio.config import APP_DIR, PREVIEW_DIR, PREVIEW_IMAGE_QUALITY
from ffstudio.face_mapping import source_face_maps
from ffstudio.faces import FACE_CHECK_SAMPLES, FACE_GROUPS, MASK_GROUPS, PROBE_STOP_DELAY, FaceProbe, alike_faces, describe_faces, describe_landmarks, describe_mask, face_landmarks, face_tag, faces_text_color, no_face, read_mask
from ffstudio.media import VideoReader, animation_extension, browse_dir, extension, is_animation, format_length, format_seconds, format_timecode, media_kind, needs_conversion, read_frame, thumbnail, to_pixmap, usable_path, video_length, write_image
from ffstudio.nsfw import BLOCKED_TITLE, NsfwDialog, link_label, nsfw_link, show_blocked_bar
from ffstudio.option_widgets import setting_locks, unused_locks
from ffstudio.output_name import AUTOMATIC_TEMPLATE, build_output, is_untouched, output_stamp, replaced_original, unknown_tags, without_output
from ffstudio.pages.models import format_size
from ffstudio.pages.setup import SYSTEM_GROUPS, form_row
from ffstudio.platforms import show_in_folder
from ffstudio.pages.studio import LOCK_DRIVERS, LIVE_IGNORED_GROUPS, PREVIEW_MAX_SIDE, NameTagsView, SettingsColumn, SourceCard, SourceSelection, StudioPage, SWITCH_TIP, elastic, face_crops, selector_hint, estimated_progress, preview_step_floor, run_tag_values, tool_button
from ffstudio.session import OptionStore, Session, describe_error, folder_is_writable
from ffstudio.widgets import CollapsibleCard, DriveLabel, FacePicker, IconCountButton, PreviewView, Splitter, StageBar, StatusLabel, SwapIcon, MAIN_BAR_HEIGHT, is_streamed, stage_name, add_edit_button, attach_landmarks_cycle, collect_drop_paths, guard_wheel, landmarks_mode, with_drive_bar

TARGET_FILTERS = [ ('*.*', 'All files'), ('*.mp4', 'MP4 videos'), ('*.jpg', 'JPG images'), ('*.png', 'PNG images'), ('*.mov', 'MOV videos'), ('*.webm', 'WebM videos'), ('*.gif', 'GIF animations') ]
DEFAULT_TEMPLATE = '{target}_{source}'
# the placeholders of the first batch file names, read as the tags that replaced them
OLD_PLACEHOLDERS = { '{target_name}': '{target}', '{source_name}': '{source}', '{target_extension}': '', '{index}': '{n}' }
LIST_LIMIT = 500
PREVIEW_RESULT = os.path.join(PREVIEW_DIR, 'batch_result.jpg')
# the frame FaceFusion refused to preview, kept so clicking the red line can check it
BLOCKED_FRAME = os.path.join(PREVIEW_DIR, 'batch_blocked_frame.jpg')
# wide enough for the drive text under "Output folder"
LABEL_WIDTH = 190
TARGET_FILES_FILTER = 'Images, videos and GIFs (*.jpg *.jpeg *.jfif *.png *.webp *.avif *.heic *.heif *.bmp *.tif *.tiff *.mp4 *.mov *.mkv *.avi *.webm *.m4v *.wmv *.mpg *.mpeg *.flv *.f4v *.gif);;All files (*)'
# a mark, the words before the names, and the mark's color in the light and dark theme (none follows the theme color)
STATUS_LOOK =\
{
	'done': ('✓', '', '#0f7b0f', '#6ccb5f'),
	'blocked': ('⛔', 'NSFW content detected  ·  ', '#c42b1c', '#ff99a4'),
	'skip': ('⛔', 'NSFW content detected, will be skipped  ·  ', '#9d5d00', '#fce100'),
	'failed': ('✗', 'Failed  ·  ', '#c42b1c', '#ff99a4'),
	'skipped': ('↷', 'Skipped  ·  ', '#9d5d00', '#fce100'),
	'noface': ('↷', 'No face detected, skipped  ·  ', '#9d5d00', '#fce100'),
	'noface_skip': ('↷', 'No face detected, will be skipped  ·  ', '#9d5d00', '#fce100'),
	'user_skip': ('↷', 'Skipped by you  ·  ', '#9d5d00', '#fce100'),
	'running': ('▶', '', None, None)
}
# a run that ended keeps its row until something the user changes plans the batch again
FINISHED = ('done', 'blocked', 'failed', 'skipped', 'noface')
# the outputs a hovered row offers to run again, and the ones it offers to run on their own
RETRY_STATUSES = ('skipped', 'noface', 'failed', 'user_skip')
PLAY_STATUSES = ('', 'done')
# how many made outputs are remembered for the ✓ after a restart, the oldest are let go first
FINISHED_REMEMBERED = 2000
# how the Errors column sorts the rows, the worst first
ERROR_RANK = { 'failed': 4, 'blocked': 3, 'skip': 2, 'skipped': 1, 'noface': 1, 'noface_skip': 1 }
# the tabs over the list, shown once it has more than one type of target
TYPE_TABS = [ ('all', 'All'), ('images', 'Images'), ('videos', 'Videos'), ('gifs', 'GIFs') ]
# the tabs after them, each shown while an output has its status
STATUS_TABS = [ ('errors', 'Errors'), ('nsfw', 'NSFW'), ('skipped', 'Skipped') ]
TABS = TYPE_TABS + STATUS_TABS
TAB_STATUSES = { 'failed': 'errors', 'blocked': 'nsfw', 'skip': 'nsfw', 'skipped': 'skipped', 'noface': 'skipped', 'noface_skip': 'skipped', 'user_skip': 'skipped' }
# what the start button says on a status tab, NSFW has nothing to run again so it is grayed out there
STATUS_TAB_RUNS = { 'errors': 'Retry Errors', 'skipped': 'Run Skipped' }
# the start button's tooltip, and the one on the NSFW tab
START_TIPS =\
{
	False: 'Make every output in the list, or on a tab every output on it. With two or more outputs selected it makes only those, Esc in the list lets go of the selection.',
	True: "FaceFusion's NSFW filter refuses the targets on this tab, so they cannot be run. Pick another tab to run the batch."
}
# facefusion's title for the step that makes the frames, the steps around it are quick or report nothing
PROCESSING_TITLE = 'processing'
CLOCK_TAGS = re.compile(r'\{(date|time)\}')
# the picked frame shows scaled down to this many pixels on its long side, so scrubbing stays quick. the preview runs
# on the frame at studio's preview size instead, a smaller one can change what facefusion's nsfw filter decides
PREVIEW_SIZE = 640
PREVIEW_WIDTH = 340
PREVIEW_MIN_WIDTH = 280
# at most this many removed runs and picked video frames are kept across restarts
REMOVED_LIMIT = 2000
FRAMES_LIMIT = 2000
# Batch starts in Many mode, every face of each target: one reference face picked for all targets fits few of them
BATCH_SELECTOR_MODE = 'many'


def short_name(path : str) -> str:
	"""a long file name as its first and last 10 letters plus the extension, so the preview line does not wrap"""
	stem, extension = os.path.splitext(os.path.basename(path))
	return (stem[:10] + '...' + stem[-10:] if len(stem) > 23 else stem) + extension


def upgrade_template(template : str) -> str:
	for old, new in OLD_PLACEHOLDERS.items():
		template = template.replace(old, new)
	return template


class OutputList(ListWidget):
	"""the planned outputs, image and video files dropped on it are added as targets

	the row under the mouse shows a retry or play button over its mark when it can run on its own, and a remove button at its right end
	"""
	files_dropped = Signal(list)
	run_clicked = Signal(int)
	remove_clicked = Signal(int)
	# a right click on a row, with where the menu opens
	menu_requested = Signal(int, QPoint)
	# the sort header follows the width of the rows
	resized = Signal()
	BUTTON_TIPS = { 'retry': 'Retry this output', 'play': 'Run only this output', 'remove': 'Remove this output from the list' }

	def __init__(self, parent : Optional[QWidget] = None) -> None:
		super().__init__(parent)
		self.drag_active = False
		self.viewport().setAcceptDrops(True)
		self.hover_row = -1
		# which button of the hovered row the mouse is on, it is drawn stronger
		self.hover_button = ''
		self.setMouseTracking(True)

	def button_at(self, pos) -> Tuple[int, str]:
		index = self.indexAt(pos)
		if not index.isValid():
			return -1, ''
		return index.row(), self.itemDelegate().button_at(self.visualRect(index), pos, index.row())

	def set_hover(self, row : int, button : str) -> None:
		if (row, button) != (self.hover_row, self.hover_button):
			self.hover_row, self.hover_button = row, button
			self.viewport().setCursor(Qt.CursorShape.PointingHandCursor if button else Qt.CursorShape.ArrowCursor)
			self.viewport().update()

	def refresh_hover(self) -> None:
		"""after the rows changed under a still mouse"""
		pos = self.viewport().mapFromGlobal(QCursor.pos())
		self.set_hover(*self.button_at(pos)) if self.viewport().rect().contains(pos) else self.set_hover(-1, '')

	def mouseMoveEvent(self, event) -> None:
		self.set_hover(*self.button_at(event.position().toPoint()))
		super().mouseMoveEvent(event)

	def leaveEvent(self, event) -> None:
		self.set_hover(-1, '')
		super().leaveEvent(event)

	def resizeEvent(self, event) -> None:
		super().resizeEvent(event)
		self.resized.emit()

	def mousePressEvent(self, event) -> None:
		row, button = self.button_at(event.position().toPoint())
		if button and event.button() == Qt.MouseButton.LeftButton:
			# a button press neither selects the row nor starts a drag
			event.accept()
			(self.remove_clicked if button == 'remove' else self.run_clicked).emit(row)
			self.refresh_hover()
			return
		super().mousePressEvent(event)

	def contextMenuEvent(self, event) -> None:
		index = self.indexAt(self.viewport().mapFrom(self, event.pos()))
		if index.isValid():
			self.menu_requested.emit(index.row(), event.globalPos())

	def mouseDoubleClickEvent(self, event) -> None:
		if self.button_at(event.position().toPoint())[1]:
			event.accept()
			return
		super().mouseDoubleClickEvent(event)

	def viewportEvent(self, event) -> bool:
		if event.type() == QEvent.Type.ToolTip:
			button = self.button_at(event.pos())[1]
			if button:
				QToolTip.showText(event.globalPos(), self.BUTTON_TIPS.get(button), self.viewport())
				return True
		return super().viewportEvent(event)

	def dragEnterEvent(self, event) -> None:
		if event.mimeData().hasUrls():
			event.acceptProposedAction()
			self.drag_active = True
			self.viewport().update()

	def dragMoveEvent(self, event) -> None:
		if event.mimeData().hasUrls():
			event.acceptProposedAction()

	def dragLeaveEvent(self, event) -> None:
		self.drag_active = False
		self.viewport().update()

	def dropEvent(self, event) -> None:
		self.drag_active = False
		self.viewport().update()
		paths = collect_drop_paths(event)
		if paths:
			event.acceptProposedAction()
			self.files_dropped.emit(paths)

	def paintEvent(self, event) -> None:
		super().paintEvent(event)
		if self.count() and not self.drag_active:
			return
		painter = QPainter(self.viewport())
		painter.setRenderHint(QPainter.RenderHint.Antialiasing)
		rect = QRectF(self.viewport().rect()).adjusted(4, 4, -4, -4)
		if self.drag_active:
			color = QColor(themeColor())
			painter.setPen(color)
			color.setAlpha(30)
			painter.setBrush(color)
			painter.drawRoundedRect(rect, 8, 8)
		if not self.count():
			painter.setPen(QColor('#9a9a9a') if isDarkTheme() else QColor('#707070'))
			painter.setFont(getFont(13))
			painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, 'Choose a target folder above,\nor drop image and video files here')


class ListTabs(SegmentedWidget):
	"""the tabs over the output list, a status tab is tinted by its status so the outputs on it stand out as needing a look"""
	# the light and dark theme tint of each status tab, see through so the picked tab still shows white under it
	TINTS =\
	{
		'errors': (QColor(234, 120, 0, 60), QColor(255, 150, 50, 70)),
		'nsfw': (QColor(196, 43, 28, 55), QColor(255, 99, 110, 70)),
		'skipped': (QColor(230, 190, 0, 70), QColor(255, 215, 0, 60))
	}

	def __init__(self, parent : Optional[QWidget] = None) -> None:
		super().__init__(parent)
		self.alert_keys : List[str] = []
		# the page sets how narrow the tabs may get, the layout would otherwise hold them as wide as their texts
		self.hBoxLayout.setSizeConstraint(QHBoxLayout.SizeConstraint.SetDefaultConstraint)

	def paintEvent(self, event) -> None:
		super().paintEvent(event)
		painter = QPainter(self)
		painter.setRenderHint(QPainter.RenderHint.Antialiasing)
		painter.setPen(Qt.PenStyle.NoPen)
		for key in self.alert_keys:
			item = self.items.get(key)
			if item and key in self.TINTS:
				painter.setBrush(self.TINTS.get(key)[1 if isDarkTheme() else 0])
				painter.drawRoundedRect(QRectF(item.geometry()).adjusted(1, 1, -1, -1), 5, 5)


class SortHeader(QWidget):
	"""the column names over the output list, a click sorts by that column, the next one turns it around and a third goes back to the planned order"""
	sort_changed = Signal(str, bool)
	# the column, its name, whether its first click sorts the largest first, and its tooltip
	COLUMNS =\
	[
		('errors', 'Errors', True, 'Sort by status, failed and NSFW outputs first'),
		('name', 'Name', False, 'Sort by output name'),
		('type', 'Type', False, 'Sort by the file type of the target'),
		('length', 'Length', False, 'Sort by how long the target video or GIF plays, images count as no length'),
		('frames', 'Frames', False, 'Sort by how many frames the target video or GIF has, images count as none'),
		('size', 'Size', False, 'Sort by the file size of the target')
	]

	def __init__(self, column : str, descending : bool, parent : Optional[QWidget] = None) -> None:
		super().__init__(parent)
		self.column = column
		self.descending = descending
		self.labels : Dict[str, CaptionLabel] = {}
		# the labels have no layout, the page puts each over its column of the rows with place
		for key, text, _, tip in self.COLUMNS:
			label = CaptionLabel(text, self)
			label.setCursor(Qt.CursorShape.PointingHandCursor)
			label.setToolTip(tip + '. Click again to reverse, a third time for the planned order.')
			label.installEventFilter(ToolTipFilter(label))
			label.installEventFilter(self)
			self.labels[key] = label
		self.refresh()
		self.setFixedHeight(max(label.sizeHint().height() for label in self.labels.values()) + 2)

	def label_width(self, key : str, arrow : bool = True) -> int:
		"""how wide the label is, with the sort arrow it shows once sorted by it"""
		text = dict((column, name) for column, name, *_ in self.COLUMNS).get(key)
		return self.labels.get(key).fontMetrics().horizontalAdvance(text + (' ▼' if arrow else ''))

	def place(self, spots : Dict[str, Tuple[float, float, bool]]) -> None:
		"""puts each label at its column, a column by its left and right edge and whether it is right aligned, one left out is hidden"""
		for key, label in self.labels.items():
			spot = spots.get(key)
			label.setVisible(bool(spot))
			if spot:
				left, right, align_right = spot
				label.adjustSize()
				# a right aligned name keeps its word at the column's edge, the sort arrow reaches past it into the gap like on the left aligned ones
				x = right - self.label_width(key, False) if align_right else left
				label.move(int(round(x)), (self.height() - label.height()) // 2)

	def set_sort(self, column : str, descending : bool) -> None:
		self.column, self.descending = column, descending
		self.refresh()

	def eventFilter(self, watched, event) -> bool:
		if event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
			for key, _, largest_first, _ in self.COLUMNS:
				if self.labels.get(key) is watched:
					self.click(key, largest_first)
					return True
		return super().eventFilter(watched, event)

	def click(self, key : str, largest_first : bool) -> None:
		if key != self.column:
			self.column, self.descending = key, largest_first
		elif self.descending == largest_first:
			self.descending = not largest_first
		else:
			self.column, self.descending = '', False
		self.refresh()
		self.sort_changed.emit(self.column, self.descending)

	def refresh(self) -> None:
		for key, text, _, _ in self.COLUMNS:
			label = self.labels.get(key)
			if key == self.column:
				label.setText('%s %s' % (text, '▼' if self.descending else '▲'))
				label.setTextColor(themeColor(), themeColor())
			else:
				label.setText(text)
				label.setTextColor('#707070', '#9a9a9a')
			label.adjustSize()


class OutputDelegate(ListItemDelegate):
	"""a planned output: its status mark, thumbnails of the target (of the result once it is made) and the sources, then the names"""
	ROW_HEIGHT = 52
	THUMB_HEIGHT = 40
	# the running output's ring, a little wider than the marks, it reaches into the gap before the thumbnails
	RING_SIZE = 24
	THUMB_MAX_WIDTH = 72
	# the names get at least this much of a row before thumbnails are left out
	MIN_TEXT_WIDTH = 200
	# the right end of every row is kept for the remove button, so the columns stay put when it shows
	REMOVE_ROOM = 34
	# wide enough for the sort arrow of the column before
	COLUMN_GAP = 22
	# enough for every row of a long list, the oldest go first
	CACHE_LIMIT = 500

	def __init__(self, page : 'BatchPage') -> None:
		super().__init__(page.match_list)
		self.page = page
		self.pixmaps : 'OrderedDict[Tuple[str, float, int, int], QPixmap]' = OrderedDict()
		# when a file was last looked at and its change time, so painting does not ask the drive on every redraw
		self.stamps : Dict[str, Tuple[float, Optional[float]]] = {}

	def modified(self, path : str) -> Optional[float]:
		"""the change time of a file, None when it is gone. looked up at most every 2 seconds, forget_files asks again"""
		now = time.monotonic()
		known = self.stamps.get(path)
		if known is None or now - known[0] > 2:
			try:
				modified = os.path.getmtime(path)
			except OSError:
				modified = None
			known = self.stamps[path] = (now, modified)
		return known[1]

	def forget_files(self) -> None:
		"""after outputs were made or the rows changed, the next paint looks at the files again"""
		self.stamps.clear()

	def sizeHint(self, option, index) -> QSize:
		return QSize(option.rect.width(), self.ROW_HEIGHT)

	@classmethod
	def content_rect(cls, row_rect) -> QRectF:
		"""the row inside its margins, without the room of the remove button"""
		return QRectF(row_rect).adjusted(12, 0, -8 - cls.REMOVE_ROOM, 0)

	def thumbnails_shown(self, item : Dict[str, Any], rect : QRectF) -> Tuple[bool, bool]:
		"""whether the target and the source thumbnails fit, a narrow list leaves out the sources, then the target, so the names keep room to show"""
		room = rect.width() - 28 - 8
		show_sources = room - (self.THUMB_MAX_WIDTH + 6) - len(item.get('sources')) * (self.THUMB_HEIGHT + 6) >= self.MIN_TEXT_WIDTH
		show_target = room - (self.THUMB_MAX_WIDTH + 6) >= self.MIN_TEXT_WIDTH
		return show_target, show_sources

	def text_x(self, item : Dict[str, Any], rect : QRectF) -> float:
		"""where the names start, after the mark and the thumbnails"""
		show_target, show_sources = self.thumbnails_shown(item, rect)
		x = rect.x() + 28
		if show_target:
			x += self.THUMB_MAX_WIDTH + 6
		if show_sources:
			x += len(item.get('sources')) * (self.THUMB_HEIGHT + 6)
		return x + 8

	def column_spots(self, rect : QRectF, text_x : float) -> Dict[str, Tuple[float, float]]:
		"""the left and right edge of the type, length, frames and size columns at the end of the name line, a narrow row leaves out type, then length, then frames, then size so the names keep room"""
		spots = {}
		right = rect.right()
		for key in [ 'size', 'frames', 'length', 'type' ]:
			width = self.page.column_widths.get(key, 0)
			if not width:
				continue
			if right - width - 12 - text_x < self.MIN_TEXT_WIDTH / 2:
				break
			spots[key] = (right - width, right)
			right -= width + self.COLUMN_GAP
		return spots

	@staticmethod
	def mark_rect(row_rect) -> QRectF:
		rect = QRectF(row_rect).adjusted(12, 0, -8, 0)
		return QRectF(rect.x() - 4, rect.y() + rect.height() / 2 - 14, 28, 28)

	@staticmethod
	def remove_rect(row_rect) -> QRectF:
		rect = QRectF(row_rect).adjusted(12, 0, -8, 0)
		return QRectF(rect.right() - 28, rect.y() + rect.height() / 2 - 14, 28, 28)

	def buttons(self, row : int) -> List[str]:
		"""the buttons the row shows while the mouse is over it"""
		if row >= len(self.page.items):
			return []
		item = self.page.items[row]
		status = self.page.item_status(item)
		buttons = []
		if status in RETRY_STATUSES:
			buttons.append('retry')
		elif status in PLAY_STATUSES and self.page.can_run_alone(item):
			buttons.append('play')
		if status != 'running':
			buttons.append('remove')
		return buttons

	def button_at(self, row_rect, pos, row : int) -> str:
		for button in self.buttons(row):
			rect = self.remove_rect(row_rect) if button == 'remove' else self.mark_rect(row_rect)
			if rect.contains(pos.x(), pos.y()):
				return button
		return ''

	@staticmethod
	def draw_button_back(painter : QPainter, rect : QRectF, color : QColor) -> None:
		back = QColor(color)
		back.setAlpha(40)
		painter.setPen(Qt.PenStyle.NoPen)
		painter.setBrush(back)
		painter.drawRoundedRect(rect, 6, 6)

	def pixmap(self, path : str, size : QSize) -> QPixmap:
		"""the thumbnail already scaled to fill the box, so painting a row only draws it"""
		# keyed by the change time too, so a result made again shows its new look
		modified = self.modified(path)
		if modified is None:
			return QPixmap()
		key = (path, modified, size.width(), size.height())
		if key in self.pixmaps:
			self.pixmaps.move_to_end(key)
			return self.pixmaps.get(key)
		pixmap = thumbnail(path, 2 * self.THUMB_MAX_WIDTH) if media_kind(path) in [ 'image', 'video' ] else QPixmap()
		if not pixmap.isNull():
			pixmap = pixmap.scaled(size, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
		self.pixmaps[key] = pixmap
		while len(self.pixmaps) > self.CACHE_LIMIT:
			self.pixmaps.popitem(last = False)
		return pixmap

	def draw_thumbnail(self, painter : QPainter, path : str, x : float, y : float, width : float) -> float:
		height = self.THUMB_HEIGHT
		box = QRectF(x, y, width, height)
		pixmap = self.pixmap(path, box.size().toSize())
		clip = QPainterPath()
		clip.addRoundedRect(box, 4, 4)
		painter.save()
		painter.setClipPath(clip)
		if pixmap.isNull():
			shade = 255 if isDarkTheme() else 0
			painter.fillRect(box, QColor(shade, shade, shade, 20))
			painter.setPen(QColor('#9a9a9a' if isDarkTheme() else '#707070'))
			painter.drawText(box, Qt.AlignmentFlag.AlignCenter, '♪' if media_kind(path) == 'audio' else '')
		else:
			# fills the box and crops what is left over
			painter.drawPixmap(int(x + (width - pixmap.width()) / 2), int(y + (height - pixmap.height()) / 2), pixmap)
		painter.restore()
		return width

	def draw_ring(self, painter : QPainter, x : float, middle : float, ratio : float) -> None:
		pen_width = 2.5
		size = self.RING_SIZE - pen_width
		box = QRectF(x - 2 + pen_width / 2, middle - size / 2, size, size)
		shade = 255 if isDarkTheme() else 0
		painter.setBrush(Qt.BrushStyle.NoBrush)
		painter.setPen(QPen(QColor(shade, shade, shade, 40), pen_width))
		painter.drawEllipse(box)
		if ratio > 0:
			pen = QPen(themeColor(), pen_width)
			pen.setCapStyle(Qt.PenCapStyle.RoundCap)
			painter.setPen(pen)
			# clockwise from the top, qt counts sixteenths of a degree
			painter.drawArc(box, 90 * 16, -int(min(ratio, 1.0) * 360 * 16))

	def paint(self, painter : QPainter, option, index) -> None:
		# the background, hover and selection, the row itself has no text
		super().paint(painter, option, index)
		row = index.row()
		if row >= len(self.page.items):
			return
		item = self.page.items[row]
		painter.save()
		painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
		rect = self.content_rect(option.rect)
		status = self.page.item_status(item)
		mark, _, light, dark = STATUS_LOOK.get(status, ('', '', None, None))
		words = self.page.status_words(item)
		buttons = self.buttons(row) if self.page.match_list.hover_row == row else []
		run_button = 'retry' if 'retry' in buttons else 'play' if 'play' in buttons else ''
		if run_button:
			# the mark turns into the retry or play button
			button_rect = self.mark_rect(option.rect)
			if self.page.match_list.hover_button == run_button:
				self.draw_button_back(painter, button_rect, themeColor())
			icon = FluentIcon.SYNC if run_button == 'retry' else FluentIcon.PLAY_SOLID
			icon.render(painter, button_rect.adjusted(6, 6, -6, -6).toRect(), fill = themeColor().name())
		elif status == 'running':
			self.draw_ring(painter, rect.x(), rect.y() + rect.height() / 2, item.get('progress', 0.0))
			words = self.page.progress_words(item)
		elif status in [ 'skipped', 'noface', 'noface_skip', 'user_skip' ]:
			FluentIcon.SYNC.render(painter, self.mark_rect(option.rect).adjusted(6, 6, -6, -6).toRect(), fill = dark if isDarkTheme() else light)
		elif mark:
			painter.setPen(QColor(dark if isDarkTheme() else light) if light else themeColor())
			painter.setFont(getFont(16, QFont.Weight.DemiBold))
			painter.drawText(QRectF(rect.x(), rect.y(), 20, rect.height()), Qt.AlignmentFlag.AlignCenter, mark)
		x = rect.x() + 28
		y = rect.y() + (rect.height() - self.THUMB_HEIGHT) / 2
		made = item.get('status') == 'done' and self.modified(item.get('output')) is not None
		sources = item.get('sources')
		show_target, show_sources = self.thumbnails_shown(item, rect)
		if 'remove' in buttons:
			# a red cross in the room kept for it at the right end
			red = QColor('#ff99a4' if isDarkTheme() else '#c42b1c')
			button_rect = self.remove_rect(option.rect)
			if self.page.match_list.hover_button == 'remove':
				self.draw_button_back(painter, button_rect, red)
			painter.setPen(QPen(red, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
			cross = button_rect.adjusted(9, 9, -9, -9)
			painter.drawLine(cross.topLeft(), cross.bottomRight())
			painter.drawLine(cross.topRight(), cross.bottomLeft())
		# the target gets a wide box and each source a square one, so the names line up from row to row
		if show_target:
			x += self.draw_thumbnail(painter, item.get('output') if made else item.get('target'), x, y, self.THUMB_MAX_WIDTH) + 6
		for path in sources if show_sources else []:
			x += self.draw_thumbnail(painter, path, x, y, self.THUMB_HEIGHT) + 6
		x += 8
		# the output name on its own line, so a narrow list still shows most of it, what it is made from below
		name, detail = self.page.item_lines(item)
		width = int(rect.right() - x)
		middle = rect.y() + rect.height() / 2
		# the target's type, length and size in columns at the end of the name line, quiet, under the names of the sort header
		name_width = width
		spots = self.column_spots(rect, x)
		if spots:
			texts = self.page.column_texts(item)
			painter.setFont(getFont(12))
			painter.setPen(QColor('#9a9a9a' if isDarkTheme() else '#707070'))
			for key, (left, right) in spots.items():
				align = Qt.AlignmentFlag.AlignLeft if key == 'type' else Qt.AlignmentFlag.AlignRight
				painter.drawText(QRectF(left, middle - 21, right - left, 21), Qt.AlignmentFlag.AlignBottom | align, texts.get(key))
			name_width = int(min(left for left, _ in spots.values()) - 12 - x)
		font = getFont(13)
		painter.setFont(font)
		painter.setPen(QColor(255, 255, 255) if isDarkTheme() else QColor(0, 0, 0))
		painter.drawText(QRectF(x, middle - 21, name_width, 21), Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignLeft, QFontMetrics(font).elidedText(name, Qt.TextElideMode.ElideMiddle, name_width))
		font = getFont(12)
		painter.setFont(font)
		metrics = QFontMetrics(font)
		if status == 'running' and words:
			# how far the output is in the theme color, what it is made from after it as usual
			painter.setPen(themeColor())
			painter.drawText(QRectF(x, middle + 1, width, 20), Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft, metrics.elidedText(words, Qt.TextElideMode.ElideRight, width))
			x += metrics.horizontalAdvance(words)
			width = int(rect.right() - x)
			words = ''
		painter.setPen(QColor(dark if isDarkTheme() else light) if words and light else QColor('#9a9a9a' if isDarkTheme() else '#707070'))
		if width > 0:
			painter.drawText(QRectF(x, middle + 1, width, 20), Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft, metrics.elidedText(words + detail, Qt.TextElideMode.ElideRight, width))
		painter.restore()


class BatchPage(SourceSelection, QWidget):
	SOURCE_KEYS = ('batch_source_paths', 'batch_unused_source_paths', 'batch_source_names', 'batch_source_groups', 'batch_removed_sources')
	# Batch makes whole files, there is no timeline frame to name them after
	TAG_DESCRIPTIONS = { 'frame': 'Always 0 here, Batch makes whole videos rather than one frame' }

	def __init__(self, session : Session, parent : Optional[QWidget] = None) -> None:
		super().__init__(parent)
		self.setObjectName('batch')
		self.session = session
		self.batch_running = False
		# one entry per output: sources, target, output path, status
		self.items : List[Dict[str, Any]] = []
		# nsfw check results by target, from the ones facefusion refused in a batch
		self.check_results : Dict[str, Dict[str, Any]] = {}
		# what the status said before the flagged frames of a refused video were looked up
		self.frames_status = ''
		# the target folder's files being copied into a form facefusion reads (see folder_targets), and those that could not be
		self.converting_files = False
		self.conversion_failed : set = set()
		self.current = -1
		# the running output's line in the status, the percent follows it
		self.run_task = ''
		self.started_count = 0
		self.confirming = False
		# Run Batch looks for faces in the targets, whether one has any by target and face settings (see face_key)
		self.face_checking = False
		self.face_queue : List[str] = []
		# bumped by every face check, the answer of a scan left over from a stopped check is let go
		self.face_serial = 0
		self.face_total = 0
		self.face_word = ''
		self.face_results : Dict[Tuple, bool] = {}
		# the face check of Check Faces ends with its message, the one before a batch starts the batch
		self.face_then_run = True
		self.face_targets : List[str] = []
		# the targets the last face check found no face in, by their face_key, the rows show they will be skipped
		self.faceless : Dict[str, Tuple] = {}
		# the outputs the user marked with Skip, by their run_key, no batch makes them until they are unmarked
		self.user_skips : set = set()
		self.stopped = False
		# the time the batch started, the clock counts up from it while it runs
		self.run_started = 0.0
		self.run_clock = QTimer(self)
		self.run_clock.setInterval(1000)
		self.run_clock.timeout.connect(self.show_run_time)
		# Skip ends the output that is running and the batch goes on with the next one
		self.skipping = False
		# Pause freezes the running output in place, Free Memory ends it so Resume makes it again from the start
		self.paused = False
		self.paused_at = 0.0
		self.freeing = False
		# the outputs Run Selected, Retry and Play run on their own, empty when the whole batch runs
		self.run_only : set = set()
		# the selected outputs Run Selected runs once the nsfw check before it is done
		self.selected_only : set = set()
		# a retry that waits for the batch preview to stop
		self.retry_waiting = False
		# the outputs a run would make right now, items is the same list with the runs that already ended kept in it
		self.plan_items : List[Dict[str, Any]] = []
		# the preview of the selected output: the run it shows, and whether one is running or waits for facefusion to be free
		self.preview_run : Optional[Dict[str, Any]] = None
		self.preview_running = False
		self.preview_waiting = False
		self.preview_frame = None
		# the frame the running preview was made from, the result is compared with it even if another frame shows by then
		self.preview_run_frame = None
		# the last finished preview, shown as target or result by the switch above the preview
		self.preview_result = QPixmap()
		self.preview_target = QPixmap()
		self.shown_view = 'target'
		# a row with ✓ shows its finished file instead of a preview, until refresh or, with Auto on, a setting change
		# asks for a new preview of it: finished_shown says the view holds that file, fresh_for is the row asked to preview
		self.finished_shown = False
		self.fresh_for : Optional[Tuple] = None
		self.finished_frames : 'OrderedDict[Tuple, QPixmap]' = OrderedDict()
		self.removed_count = 0
		self.load_sources()
		# the batch has its own processors and options, the system settings from Setup are shared
		self.store = OptionStore(session, 'batch_options', 'batch_processor_order', { 'face_selector_mode': BATCH_SELECTOR_MODE })
		if not session.config.get('batch_mode_unlocked'):
			# Batch ran in Many mode whatever was stored before the mode could be chosen, it keeps doing that
			session.config.set('batch_mode_unlocked', True)
			self.store.set_value('face_selector_mode', BATCH_SELECTOR_MODE)
		stored = session.config.get('batch') or {}
		# runs the user took out of the list, Restore puts them back in the start they left and the next one. on the start
		# after that they stay out but are forgotten, like removed sources (one stored before starts were kept counts as last start's)
		last_start = session.start_number - 1
		removed = [ ((tuple(entry[0]), entry[1]), entry[2] if len(entry) > 2 else last_start) for entry in stored.get('removed') or [] ]
		# the start each run was removed in, a run removed in this start has no entry
		self.removed_starts : Dict[Tuple, int] = { key: start for key, start in removed if start >= last_start }
		self.removed : set = set(self.removed_starts)
		# the runs that stay out for good, only adding the file again or reading the target folder again brings them back
		self.forgotten : Dict[Tuple, int] = { key: start for key, start in removed if start < last_start }
		# targets dropped on the list or added with Add Files, planned with the files of the target folder
		self.target_files : List[str] = [ path for path in stored.get('target_files') or [] if isinstance(path, str) ]
		# the frame of each video target the preview shows, picked on the timeline under the preview, also after a restart
		self.preview_frames : Dict[str, int] = { target: index for target, index in (stored.get('preview_frames') or {}).items() if isinstance(index, int) and index > 0 }
		# the reference face picked for each target in Reference mode, [frame, position], also after a restart
		self.reference_picks : Dict[str, List[int]] = { target: [ int(pick[0]), int(pick[1]) ] for target, pick in (stored.get('reference_picks') or {}).items() if isinstance(pick, list) and len(pick) == 2 }
		# on another frame of a video than the picked one: the position of the face closest to the picked person there
		self.reference_matches : Dict[Tuple[str, int], Optional[int]] = {}
		# a preview held back until the face scan knows which face of its frame is the picked person
		self.preview_waits_for_match = False
		# the frame the last face scan looked at, (tag, frame), and the picked frame of a target, (target, index, frame),
		# kept so a scan result and the next scan do not read them from the file again
		self.scanned_frame : Optional[Tuple[Tuple, Any]] = None
		self.reference_frame : Optional[Tuple[str, int, Any]] = None
		# the faces the last face scan found, the boxes on the preview are in this order
		self.scanned_faces : List[Dict[str, Any]] = []
		self.timeline_target = ''
		self.timeline_reader : Optional[VideoReader] = None
		self.preview_frame_key : Optional[Tuple[str, int]] = None
		# the output whose target or preview the preview shows
		self.shown_key : Optional[Tuple] = None
		# the column each type tab is sorted by and whether it is turned around, a tab left out keeps the planned order, also after a restart
		stored_sorts = session.config.get('batch_sort') or {}
		if isinstance(stored_sorts, list):
			# from before the tabs had their own sort
			stored_sorts = { 'all': stored_sorts }
		columns = [ key for key, *_ in SortHeader.COLUMNS ]
		self.tab_sorts : Dict[str, Tuple[str, bool]] = { tab: (sort[0], bool(sort[1])) for tab, sort in stored_sorts.items() if tab in dict(TABS) and isinstance(sort, list) and len(sort) == 2 and sort[0] in columns }
		# the type tab the list shows, all of them unless one was picked
		self.type_tab = session.config.get('batch_tab') if session.config.get('batch_tab') in dict(TABS) else 'all'
		self.sort_column, self.sort_descending = self.tab_sort(self.type_tab)
		# how wide the type, length and size columns of the rows are, 0 leaves one out
		self.column_widths : Dict[str, int] = {}
		self.tab_keys : List[str] = []
		# the counts the tabs show, a run that changes them shows the tabs again
		self.shown_counts : Dict[str, int] = {}
		# the size and length of each target by its path, for the Size and Length columns and the total under the list
		self.target_sizes : Dict[str, int] = {}
		self.target_lengths : Dict[str, Tuple[float, int]] = {}
		# the change time and size of each target when those were read, to know when to read them again
		self.target_stamps : Dict[str, Optional[Tuple[float, int]]] = {}
		# typing and setting changes replan the outputs once they settle
		self.refresh_timer = QTimer(self)
		self.refresh_timer.setSingleShot(True)
		self.refresh_timer.setInterval(200)
		self.refresh_timer.timeout.connect(self.refresh_matches)
		# names with {date} or {time} follow the clock, and files appearing in the output folder move {n} and _2 on
		self.clock = QTimer(self)
		self.clock.setInterval(1000)
		self.clock.timeout.connect(self.on_clock)
		self.watch_timer = QTimer(self)
		self.watch_timer.setSingleShot(True)
		self.watch_timer.setInterval(300)
		self.watch_timer.timeout.connect(lambda: self.refresh_matches(True))
		self.watcher = QFileSystemWatcher(self)
		self.watcher.directoryChanged.connect(self.watch_timer.start)
		self.preview_timer = QTimer(self)
		self.preview_timer.setSingleShot(True)
		self.preview_timer.setInterval(700)
		self.preview_timer.timeout.connect(self.run_preview)
		# facefusion reports no progress for a single frame, so the preview bar follows how long Batch previews took before
		self.preview_clock = QTimer(self)
		self.preview_clock.setInterval(100)
		self.preview_clock.timeout.connect(self.tick_preview_progress)
		self.preview_started = 0.0
		self.preview_floor = 0.0
		self.preview_estimate = 'batch_preview_seconds'
		# the faces and the mask facefusion sees in the previewed frame, drawn over the preview
		self.face_probe = FaceProbe(session, self)
		self.face_probe.scanned.connect(self.on_faces_scanned)
		self.face_probe.source_faces_found.connect(self.on_source_faces)
		self.face_probe.loading.connect(self.on_faces_loading)
		self.face_probe.people_found.connect(self.on_face_check_result)
		self.session.runner.began.connect(self.on_run_began)
		self.faces_timer = QTimer(self)
		self.faces_timer.setSingleShot(True)
		self.faces_timer.setInterval(250)
		self.faces_timer.timeout.connect(self.scan_faces)
		# stops the probe a while after the page is left, see StudioPage
		self.probe_stop_timer = QTimer(self)
		self.probe_stop_timer.setSingleShot(True)
		self.probe_stop_timer.setInterval(PROBE_STOP_DELAY)
		self.probe_stop_timer.timeout.connect(self.stop_hidden_probe)

		layout = QVBoxLayout(self)
		layout.setContentsMargins(24, 16, 24, 16)
		layout.setSpacing(12)
		title = QHBoxLayout()
		title.addWidget(SubtitleLabel('Batch', self))
		hint = CaptionLabel('Runs every selected face against every target, one output at a time, with the processors and options in the Options panel. Selected audio goes into every run.', self)
		hint.setTextColor('#707070', '#9a9a9a')
		title.addWidget(elastic(hint), 1)
		# always in the accent color, its words say what a click does
		self.settings_button = PrimaryPushButton(FluentIcon.SETTING, 'Show Options', self)
		self.settings_button.setToolTip('Show or hide the processors and options of the batch on the right')
		self.settings_button.installEventFilter(ToolTipFilter(self.settings_button))
		# as wide as its longer label, so the words changing never moves it
		self.settings_button.setFixedWidth(max(self.settings_button.sizeHint().width(), self.settings_button.fontMetrics().horizontalAdvance('Hide Options') + 56))
		title.addWidget(self.settings_button)
		layout.addLayout(title)

		# the batch on the left, its settings on the right, like the Studio page
		self.splitter = Splitter(Qt.Orientation.Horizontal, self)
		layout.addWidget(self.splitter, 1)
		batch_tab = QWidget(self.splitter)
		batch_layout = QVBoxLayout(batch_tab)
		batch_layout.setContentsMargins(0, 0, 0, 0)
		batch_layout.setSpacing(12)
		self.splitter.addWidget(batch_tab)
		self.splitter.addWidget(self.create_settings_column())
		self.splitter.setStretchFactor(0, 11)
		self.splitter.setStretchFactor(1, 9)
		self.splitter.setSizes(session.config.get('batch_split') or [ 1100, 900 ])
		self.splitter.splitterMoved.connect(lambda *_: self.session.config.set('batch_split', self.splitter.sizes()))
		# a double click on the grip splits the page in half again
		self.splitter.default_sizes = lambda total: [ total // 2, total - total // 2 ]
		self.splitter.reset.connect(lambda: self.session.config.set('batch_split', self.splitter.sizes()))
		self.show_settings(session.config.get('batch_settings_open') is not False)
		self.settings_button.clicked.connect(lambda: self.toggle_settings(not self.settings_column.isVisibleTo(self)))

		self.source_card = SourceCard(self, 'Source faces', 'Drop face images (or audio for lip sync) here or click to browse\nLeave empty for processors that need no source')
		copy_sources = TransparentPushButton(FluentIcon.COPY, 'Copy Faces from Studio', self.source_card)
		copy_sources.setToolTip('Add the sources from the Studio page, with their names and which ones are used')
		copy_sources.installEventFilter(ToolTipFilter(copy_sources))
		copy_sources.clicked.connect(self.copy_studio_sources)
		self.source_card.add_tool(copy_sources)
		batch_layout.addWidget(self.source_card)

		# folds away to give the list more room, folded its header still says which folders the batch uses
		card = self.targets_card = CollapsibleCard('Targets and Output', '', FluentIcon.FOLDER, expanded = session.config.get('batch_targets_expanded') is not False, parent = batch_tab)
		card.layout().setContentsMargins(20, 12, 14, 14)
		header_layout = card.header.layout()
		# the folders shorten rather than widen the page
		elastic(card.subtitle_label)
		header_layout.setStretch(header_layout.indexOf(card.subtitle_label), 1)
		header_layout.setStretch(header_layout.indexOf(card.subtitle_label) + 1, 0)
		card.subtitle_label.installEventFilter(ToolTipFilter(card.subtitle_label))
		body = QWidget(card)
		form = QVBoxLayout(body)
		form.setContentsMargins(0, 4, 0, 0)
		form.setSpacing(10)
		card.add_widget(body)
		self.target_dir = LineEdit(card)
		self.target_dir.setText(stored.get('target_dir', ''))
		self.target_dir.setPlaceholderText('Folder with the target images or videos')
		self.target_dir.setClearButtonEnabled(True)
		# files added to or deleted from the folder since show up in the list
		target_reload = add_edit_button(self.target_dir, FluentIcon.SYNC, 'Read the target folder again, so the list shows the files in it now, also the ones removed from the list')
		target_reload.clicked.connect(self.reload_target_folder)
		self.target_filter = ComboBox(card)
		patterns = [ pattern for pattern, _ in TARGET_FILTERS ]
		for pattern, name in TARGET_FILTERS:
			self.target_filter.addItem('%s  (%s)' % (name, pattern), userData = pattern)
		# stored under a new key, so everyone starts on All files once
		self.target_filter.setCurrentIndex(patterns.index(stored.get('target_pattern')) if stored.get('target_pattern') in patterns else 0)
		self.target_filter.setFixedWidth(210)
		self.target_filter.currentIndexChanged.connect(lambda _: self.refresh_matches())
		target_browse = PushButton(FluentIcon.FOLDER, 'Browse', card)
		target_browse.clicked.connect(lambda: self.browse(self.target_dir))
		form.addLayout(form_row('Target Folder', [ self.target_dir, self.target_filter, target_browse ], card, LABEL_WIDTH))
		self.output_dir_edit = LineEdit(card)
		self.output_dir_edit.setText(stored.get('output_dir', os.path.join(session.config.get('output_dir') or '', 'batch')))
		output_browse = PushButton(FluentIcon.FOLDER, 'Browse', card)
		output_browse.clicked.connect(lambda: self.browse(self.output_dir_edit))
		output_open = PushButton(FluentIcon.SHARE, 'Open Folder', card)
		output_open.setToolTip('Open the output folder in File Explorer')
		output_open.installEventFilter(ToolTipFilter(output_open))
		output_open.clicked.connect(self.open_output_folder)
		output_box, self.drive_bar = with_drive_bar(self.output_dir_edit, self.output_dir, card)
		self.output_dir_edit.textChanged.connect(lambda _: self.drive_bar.refresh())
		# the space left where the results go, under the label, so a long batch does not fill the drive halfway
		self.drive_label = DriveLabel(self.output_dir, card)
		self.output_dir_edit.textChanged.connect(lambda _: self.drive_label.refresh())
		form.addLayout(form_row('Output Folder', [ output_box, output_browse, output_open ], card, LABEL_WIDTH, self.drive_label))
		self.output_name_edit = LineEdit(card)
		self.output_name_edit.setPlaceholderText('File name (automatic)')
		self.output_name_edit.setClearButtonEnabled(True)
		self.output_name_edit.setText(upgrade_template(stored.get('template', DEFAULT_TEMPLATE)))
		self.tags_button = add_edit_button(self.output_name_edit, FluentIcon.TAG, 'File name tags and examples')
		self.tags_button.clicked.connect(self.show_name_tags)
		self.subfolders_button = TogglePushButton('Sub-Folders', card)
		self.subfolders_button.setToolTip('Save into <output folder>\\<source name>\\Images, Videos or Animated GIFs, created as needed')
		self.subfolders_button.installEventFilter(ToolTipFilter(self.subfolders_button))
		self.subfolders_button.setChecked(bool(stored.get('subfolders')))
		self.subfolders_button.toggled.connect(lambda _: self.refresh_matches())
		form.addLayout(form_row('File name', [ self.output_name_edit, self.subfolders_button ], card, LABEL_WIDTH))
		# what the first file will be called, so tags can be checked before a run
		self.name_preview_label = elastic(CaptionLabel('', card))
		self.name_preview_label.setTextColor('#707070', '#9a9a9a')
		self.name_preview_label.installEventFilter(ToolTipFilter(self.name_preview_label))
		form.addLayout(form_row('', [ self.name_preview_label ], card, LABEL_WIDTH))
		batch_layout.addWidget(card)

		for edit in [ self.target_dir, self.output_dir_edit, self.output_name_edit ]:
			edit.textChanged.connect(self.refresh_timer.start)
		for edit in [ self.target_dir, self.output_dir_edit ]:
			edit.textChanged.connect(lambda _: self.refresh_targets_summary())
		card.toggled.connect(self.on_targets_toggled)
		self.refresh_targets_summary()

		matches_card = SimpleCardWidget(batch_tab)
		matches_layout = QVBoxLayout(matches_card)
		matches_layout.setContentsMargins(20, 14, 20, 16)
		self.header_row = header = QHBoxLayout()
		self.list_title = StrongBodyLabel('Planned Outputs', matches_card)
		# the buttons give up their text before the title is cut
		self.list_title.setMinimumWidth(self.list_title.sizeHint().width())
		header.addWidget(self.list_title)
		# shortens rather than keep the list from narrowing for a wider preview
		self.summary = elastic(CaptionLabel('', matches_card))
		self.summary.setTextColor('#707070', '#9a9a9a')
		header.addWidget(self.summary)
		header.addStretch(1)
		add_files = TransparentPushButton(FluentIcon.ADD, 'Add Files', matches_card)
		add_files.setToolTip('Add single image or video files as targets, next to the target folder. You can also drop files on the list.')
		add_files.installEventFilter(ToolTipFilter(add_files))
		add_files.clicked.connect(self.browse_target_files)
		header.addWidget(add_files)
		self.restore_button = TransparentPushButton(FluentIcon.RETURN, 'Restore removed', matches_card)
		self.restore_button.setToolTip('Put the outputs you removed back into the list')
		self.restore_button.installEventFilter(ToolTipFilter(self.restore_button))
		self.restore_button.clicked.connect(self.restore_removed)
		header.addWidget(self.restore_button)
		self.remove_button = TransparentPushButton(FluentIcon.DELETE, 'Remove', matches_card)
		self.remove_button.setToolTip('Take the selected outputs out of this batch (Delete key). Files already made are kept.')
		self.remove_button.installEventFilter(ToolTipFilter(self.remove_button))
		self.remove_button.clicked.connect(self.remove_selected)
		header.addWidget(self.remove_button)
		# each button has an icon only twin, shown instead when the names do not fit beside the title
		self.header_buttons = []
		for button, icon, handler in [ (add_files, FluentIcon.ADD, self.browse_target_files), (self.restore_button, FluentIcon.RETURN, self.restore_removed), (self.remove_button, FluentIcon.DELETE, self.remove_selected) ]:
			# the names never hold the list wide, their twin takes over before they would be squeezed
			button.setMinimumWidth(1)
			twin = tool_button(icon, button.toolTip(), matches_card)
			twin.clicked.connect(handler)
			twin.hide()
			header.addWidget(twin)
			self.header_buttons.append((button, twin))
		matches_layout.addLayout(header)
		tabs_row = QHBoxLayout()
		tabs_row.setContentsMargins(0, 4, 0, 2)
		self.type_tabs = ListTabs(matches_card)
		self.type_tabs.currentItemChanged.connect(self.on_type_tab_changed)
		self.type_tabs.hide()
		tabs_row.addWidget(self.type_tabs)
		tabs_row.addStretch(1)
		matches_layout.addLayout(tabs_row)
		self.sort_header = SortHeader(self.sort_column, self.sort_descending, matches_card)
		self.sort_header.sort_changed.connect(self.on_sort_changed)
		matches_layout.addWidget(self.sort_header)
		self.match_list = OutputList(matches_card)
		self.match_list.resized.connect(self.place_sort_header)
		self.match_list.resized.connect(self.fit_tab_texts)
		self.match_list.resized.connect(self.fit_header_buttons)
		self.match_list.files_dropped.connect(self.add_target_files)
		self.match_list.setUniformItemSizes(True)
		# the rows shorten their text to fit, a sideways scroll bar would only hide the end of the names
		self.match_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
		self.match_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
		self.match_list.setItemDelegate(OutputDelegate(self))
		self.match_list.itemDoubleClicked.connect(self.show_item_result)
		self.match_list.run_clicked.connect(self.run_item)
		self.match_list.remove_clicked.connect(self.remove_item)
		self.match_list.menu_requested.connect(self.show_item_menu)
		self.match_list.itemSelectionChanged.connect(self.on_selection_changed)
		delete_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Delete), self.match_list)
		delete_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
		delete_shortcut.activated.connect(self.remove_selected)
		# Esc lets go of the selection, so Run Selected runs the whole list again
		clear_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self.match_list)
		clear_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
		clear_shortcut.activated.connect(self.match_list.clearSelection)
		matches_layout.addWidget(self.match_list, 1)
		# how many outputs the list has and how they went
		self.list_status = elastic(CaptionLabel('', matches_card))
		self.list_status.setTextColor('#707070', '#9a9a9a')
		matches_layout.addWidget(self.list_status)
		# dragging the grip between the list and the preview widens the preview
		self.outputs_splitter = Splitter(Qt.Orientation.Horizontal, batch_tab)
		self.outputs_splitter.setHandleWidth(12)
		self.outputs_splitter.addWidget(matches_card)
		self.outputs_splitter.addWidget(self.create_preview_card(self.outputs_splitter))
		self.outputs_splitter.setStretchFactor(0, 1)
		self.outputs_splitter.setStretchFactor(1, 0)
		self.outputs_splitter.setSizes(session.config.get('batch_preview_split') or [ 700, PREVIEW_WIDTH ])
		self.outputs_splitter.splitterMoved.connect(lambda *_: self.session.config.set('batch_preview_split', self.outputs_splitter.sizes()))
		# and here gives the preview its first width back
		self.outputs_splitter.default_sizes = lambda total: [ total - PREVIEW_WIDTH, PREVIEW_WIDTH ]
		self.outputs_splitter.reset.connect(lambda: self.session.config.set('batch_preview_split', self.outputs_splitter.sizes()))
		batch_layout.addWidget(self.outputs_splitter, 1)

		run_card = SimpleCardWidget(self)
		run_layout = QHBoxLayout(run_card)
		run_layout.setContentsMargins(16, 12, 16, 12)
		self.start_button = PrimaryPushButton(FluentIcon.PLAY, 'Run Batch', run_card)
		self.start_button.setToolTip(START_TIPS.get(False))
		self.start_button.installEventFilter(ToolTipFilter(self.start_button))
		# while a batch runs the same button pauses and resumes it
		self.start_button.clicked.connect(lambda: self.toggle_pause() if self.running else self.start())
		self.stop_button = PushButton(FluentIcon.CLOSE, 'Stop', run_card)
		self.stop_button.setEnabled(False)
		self.stop_button.clicked.connect(self.stop)
		self.skip_button = PushButton(FluentIcon.PAGE_RIGHT, 'Unskip', run_card)
		# as wide as its longer label, so the buttons after it stay put
		self.skip_button.setMinimumWidth(self.skip_button.sizeHint().width())
		self.skip_button.setText('Skip')
		self.skip_button.setToolTip('With outputs selected in the list: mark them so the batch skips them, press again to unmark them. With none selected while the batch runs: stop the output that is being made and go on with the next one')
		self.skip_button.installEventFilter(ToolTipFilter(self.skip_button))
		self.skip_button.setEnabled(False)
		self.skip_button.clicked.connect(self.skip)
		self.free_button = tool_button(FluentIcon.BROOM, 'Free Memory: end the paused output so its memory is free for other programs. Resume makes that output again from the start, the finished outputs stay as they are.', run_card)
		self.free_button.setEnabled(False)
		self.free_button.clicked.connect(self.free_memory)
		self.check_button = PushButton(FluentIcon.CERTIFICATE, 'Check Faces', run_card)
		self.check_button.setToolTip('Look for faces in every target in the list without processing them, on a type tab only the targets of that type. Run Batch skips the ones with no face.')
		self.check_button.installEventFilter(ToolTipFilter(self.check_button))
		self.check_button.clicked.connect(self.check_targets)
		run_layout.addWidget(self.start_button)
		run_layout.addWidget(self.stop_button)
		run_layout.addWidget(self.skip_button)
		run_layout.addWidget(self.free_button)
		run_layout.addWidget(self.check_button)
		run_layout.addSpacing(10)
		status = QVBoxLayout()
		self.status_label = StatusLabel('Ready', run_card)
		self.progress = ProgressBar(run_card)
		self.progress.setRange(0, 1000)
		self.progress.setFixedHeight(MAIN_BAR_HEIGHT)
		status_line = QHBoxLayout()
		status_line.addWidget(self.status_label.done_icon)
		status_line.addWidget(self.status_label, 1)
		status.addLayout(status_line)
		status.addWidget(self.progress)
		# the stages of the output being made, under the bar of the whole batch
		self.stage_bar = StageBar(run_card)
		status.addWidget(self.stage_bar)
		run_layout.addLayout(status, 1)
		run_layout.addSpacing(10)
		self.time_label = BodyLabel('', run_card)
		self.time_label.setToolTip('How long the batch has been running, and how long the last one took')
		self.time_label.installEventFilter(ToolTipFilter(self.time_label))
		run_layout.addWidget(self.time_label)
		run_layout.addSpacing(10)
		self.open_output_button = PushButton(FluentIcon.SHARE, 'Open Output Folder', run_card)
		self.open_output_button.setToolTip('Open the batch output folder in File Explorer')
		self.open_output_button.installEventFilter(ToolTipFilter(self.open_output_button))
		self.open_output_button.clicked.connect(self.open_output_folder)
		run_layout.addWidget(self.open_output_button)
		layout.addWidget(run_card)

		session.busy_changed.connect(self.on_busy_changed)
		self.refresh_stage_bar()
		session.runner.progress.connect(self.on_progress)
		session.runner.log.connect(self.on_log)
		session.runner.finished.connect(self.on_finished)
		session.content_checked.connect(self.on_content_checked)
		session.content_checked.connect(self.on_blocked_checked)
		session.content_checked.connect(self.on_frames_checked)
		self.store.value_changed.connect(self.on_value_changed)
		self.store.schema_changed.connect(self.refresh_timer.start)
		self.store.schema_changed.connect(self.preview_settings_changed)
		# copied options or a preset change many values at once
		self.store.schema_changed.connect(self.refresh_locks)
		self.source_card.refresh(self.source_paths)
		self.refresh_matches()
		# only once the page is built, the splash lets timers fire while it builds
		self.clock.start()

	@property
	def running(self) -> bool:
		return self.batch_running

	@running.setter
	def running(self, running : bool) -> None:
		# the session holds facefusion for the batch, studio's own nsfw check would take it between two runs
		self.batch_running = running
		self.session.set_batch_running(running)

	def create_settings_column(self) -> QWidget:
		copy_button = PushButton(FluentIcon.COPY, 'Copy Options from Studio', self)
		copy_button.setToolTip('Make the processors and options here the same as on the Studio page. Later changes on either page stay on that page.')
		copy_button.installEventFilter(ToolTipFilter(copy_button))
		copy_button.clicked.connect(self.copy_studio_settings)
		self.settings_column = SettingsColumn(self.store, self.splitter, (copy_button,), expansion_key = 'batch_groups_expanded', preset_key = 'batch_preset', order_key = 'batch_group_order')
		self.refresh_locks()
		return self.settings_column

	def refresh_locks(self) -> None:
		"""the rows the chosen face selector mode does not read are grayed out, so are the rows the processors and models
		leave unused, and the video or image rows when every output in the list is the other kind"""
		locks = unused_locks(self.store.values.get('face_selector_mode') or BATCH_SELECTOR_MODE)
		if self.store.schema:
			locks.update(setting_locks(self.store.schema, self.store.values, self.output_kind()))
		self.settings_column.set_locks(locks)

	def output_kind(self) -> str:
		"""'image' or 'video' when every output in the list is that kind. a mix, an image with audio (it makes a video and
		reads both kinds of options) or an empty list give ''"""
		kinds = set()
		for item in getattr(self, 'items', []):
			kind = media_kind(item.get('target'))
			if kind == 'image' and any(media_kind(path) == 'audio' for path in item.get('sources')):
				kind = ''
			kinds.add(kind)
		return kinds.pop() if len(kinds) == 1 else ''

	def show_settings(self, shown : bool) -> None:
		self.settings_column.setVisible(shown)
		self.settings_button.setText('Hide Options' if shown else 'Show Options')

	def toggle_settings(self, shown : bool) -> None:
		self.show_settings(shown)
		self.session.config.set('batch_settings_open', shown)

	def create_preview_card(self, parent : QWidget) -> QWidget:
		card = SimpleCardWidget(parent)
		card.setMinimumWidth(PREVIEW_MIN_WIDTH)
		column = QVBoxLayout(card)
		column.setContentsMargins(16, 14, 16, 16)
		header = QHBoxLayout()
		header.addWidget(StrongBodyLabel('Preview', card))
		header.addStretch(1)
		self.faces_button = ToggleToolButton(FluentIcon.PEOPLE, card)
		self.faces_button.setToolTip('Faces: show the faces FaceFusion detects in this frame with the current face settings.\nOutlined faces will be processed, dashed ones are skipped by the face selector.')
		self.mask_button = ToggleToolButton(FluentIcon.PALETTE, card)
		self.mask_button.setToolTip('Mask: shade the face mask FaceFusion would blend the new face through, with the current Face masker settings.')
		self.landmarks_button = IconCountButton(FluentIcon.FINGERPRINT, '', card)
		self.landmarks_button.icon_width = self.faces_button.sizeHint().width()
		self.landmarks_button.setToolTip('Landmarks: dot the facial landmarks FaceFusion finds, like the Face Debugger does, without turning it on.\nEach click steps through the 5 key points, all 68 points and Off.\nGreen dots are the 68 points of the face aligner, orange when it only estimated them, blue the 5 points the face is aligned by.')
		for button, key in [ (self.faces_button, 'batch_show_faces'), (self.mask_button, 'batch_show_mask') ]:
			button.installEventFilter(ToolTipFilter(button))
			button.setChecked(bool(self.session.config.get(key)))
			button.toggled.connect(lambda checked, key = key: self.on_overlay_toggled(key, checked))
			header.addWidget(button)
		self.landmarks_button.installEventFilter(ToolTipFilter(self.landmarks_button))
		attach_landmarks_cycle(self.landmarks_button, landmarks_mode(self.session.config.get('batch_show_landmarks')), lambda mode: self.on_overlay_toggled('batch_show_landmarks', mode))
		header.addWidget(self.landmarks_button)
		header.addSpacing(4)
		self.live_button = TogglePushButton(FluentIcon.SYNC, 'Auto', card)
		self.live_button.setToolTip('Make the preview again by itself when a setting, a source or the selected output changes')
		self.live_button.installEventFilter(ToolTipFilter(self.live_button))
		self.live_button.setChecked(self.session.config.get('batch_live_preview') is not False)
		self.live_button.toggled.connect(self.on_live_toggled)
		header.addWidget(self.live_button)
		# while a preview runs it is its Stop button, the bar runs along the bottom of the picture
		self.refresh_button = tool_button(FluentIcon.SYNC, 'Make the preview now', card)
		self.refresh_button.clicked.connect(self.on_refresh_clicked)
		header.addWidget(self.refresh_button)
		self.swap_button = tool_button(SwapIcon(), 'Swap between the target and the result of the last preview. Clicking again flips back', card)
		self.swap_button.clicked.connect(self.swap_view)
		self.swap_button.setEnabled(False)
		header.addWidget(self.swap_button)
		column.addLayout(header)
		self.preview_view = PreviewView('Select an output to preview it', card)
		self.preview_view.setAcceptDrops(False)
		self.preview_view.setMinimumHeight(180)
		# a single picture here is always the target, the result only shows in the compare view
		self.preview_view.set_badge('Target')
		column.addWidget(self.preview_view, 1)
		self.preview_view.face_clicked.connect(self.on_preview_face_clicked)
		# in Reference mode: the faces of the shown frame, a click picks the person to change in this target
		self.face_picker = FacePicker('Reference Face', card)
		self.face_picker.picked.connect(self.pick_reference)
		self.face_picker.hide()
		column.addWidget(self.face_picker)
		# steps the preview through the outputs the tab shows, past the last one comes the first again
		step_row = QHBoxLayout()
		step_row.addStretch(1)
		self.previous_button = tool_button(FluentIcon.PAGE_LEFT, 'Previous output', card)
		self.previous_button.clicked.connect(lambda: self.step_preview(-1))
		step_row.addWidget(self.previous_button)
		self.step_label = CaptionLabel('', card)
		self.step_label.setTextColor('#707070', '#9a9a9a')
		step_row.addWidget(self.step_label)
		self.next_button = tool_button(FluentIcon.PAGE_RIGHT, 'Next output', card)
		self.next_button.clicked.connect(lambda: self.step_preview(1))
		step_row.addWidget(self.next_button)
		step_row.addStretch(1)
		# a video target is previewed on the frame picked here, the batch itself still makes the whole video
		self.timeline = QWidget(card)
		timeline_row = QHBoxLayout(self.timeline)
		timeline_row.setContentsMargins(0, 0, 0, 0)
		timeline_row.setSpacing(8)
		self.preview_slider = Slider(Qt.Orientation.Horizontal, self.timeline)
		self.preview_slider.setMinimumWidth(80)
		self.preview_slider.setToolTip('The frame of this video the preview shows')
		self.preview_slider.installEventFilter(ToolTipFilter(self.preview_slider))
		self.preview_slider.valueChanged.connect(self.on_preview_frame_moved)
		guard_wheel(self.preview_slider)
		self.preview_time_label = CaptionLabel('', self.timeline)
		self.preview_time_label.setTextColor('#707070', '#9a9a9a')
		timeline_row.addWidget(self.preview_slider, 1)
		timeline_row.addWidget(self.preview_time_label)
		self.timeline.hide()
		column.addWidget(self.timeline)
		self.scrub_timer = QTimer(self)
		self.scrub_timer.setSingleShot(True)
		self.scrub_timer.setInterval(40)
		self.scrub_timer.timeout.connect(self.show_scrubbed_frame)
		self.preview_label = elastic(CaptionLabel('', card))
		self.preview_label.setTextColor('#707070', '#9a9a9a')
		self.preview_label.setWordWrap(True)
		# a refused preview's line is a link to the detector scores
		link_label(self.preview_label, self.show_blocked_scores)
		self.blocked_preview : Optional[Dict[str, Any]] = None
		column.addWidget(self.preview_label)
		# what face detection found, and which setting to change when it found nothing usable, checked with the overlays off too
		self.faces_label = CaptionLabel('', card)
		self.faces_label.setWordWrap(True)
		column.addWidget(self.faces_label)
		# last, so the texts above wrapping onto more lines do not move the arrows
		column.addLayout(step_row)
		return card

	def copy_studio_settings(self) -> None:
		order = self.session.config.get(Session.ORDER_KEY) or self.session.processors()
		schema = self.session.schema
		# the system settings are shared already, only the batch's own options would change
		# the face selector mode stays Batch's own, copying keeps it
		changed = [ dest for dest, value in self.session.values.items() if (not schema or schema.options.get(dest, {}).get('group') not in SYSTEM_GROUPS) and dest not in self.store.defaults and self.store.values.get(dest) != value ]
		if not changed and list(order) == list(self.session.config.get(self.store.ORDER_KEY) or order):
			self.session.notify.emit('info', 'Already the same', 'Batch already uses the same processors and options as Studio.')
			return
		difference = ('Batch has %d option%s set differently from Studio.' % (len(changed), '' if len(changed) == 1 else 's')) if changed else 'Batch runs the processors in another order than Studio.'
		box = MessageBox('Replace the Batch options?', difference + ' Copying makes Batch use the processors and options of the Studio page, and the Batch options you have now are lost.', self.window())
		box.yesButton.setText('Copy Options')
		box.cancelButton.setText('Cancel')
		if not box.exec():
			return
		self.store.copy_from(self.session.values, order)
		self.session.notify.emit('success', 'Options copied from Studio', 'Batch now uses the same processors and options as Studio. Later changes on either page stay on that page.')

	def run_values(self) -> Dict[str, Any]:
		"""the options of a batch run: its own, with the system settings from Setup"""
		schema = self.session.schema
		values = dict(self.session.values)
		values.update({ dest: value for dest, value in self.store.values.items() if not schema or schema.options.get(dest, {}).get('group') not in SYSTEM_GROUPS })
		return values

	def on_sources_changed(self, change : str) -> None:
		self.refresh_matches()
		self.preview_settings_changed()

	def refresh_stage_bar(self) -> None:
		"""with Workflow Strategy Memory a video has only Processing, with Disk Extracting and Merging around it"""
		self.stage_bar.set_streamed(is_streamed(self.run_values()))

	def on_value_changed(self, dest : str, _ : object) -> None:
		if dest == 'workflow_strategy' and not self.running:
			self.refresh_stage_bar()
		self.refresh_timer.start()
		schema = self.store.schema
		group = schema.options.get(dest, {}).get('group') if schema else None
		if not schema or group not in LIVE_IGNORED_GROUPS:
			self.preview_settings_changed()
		if not schema or group in FACE_GROUPS + MASK_GROUPS or dest == 'processors':
			# the face closest to a pick can change with the detector or the distance, the next scan finds it again
			self.reference_matches.clear()
			self.schedule_face_scan()
		if dest in LOCK_DRIVERS or dest.endswith('_model'):
			self.refresh_locks()

	def open_output_folder(self) -> None:
		StudioPage.open_folder(self.output_dir())

	# the outputs in the list

	def selected_rows(self) -> List[int]:
		# a shift+click range also selects the rows another tab hides
		return sorted(row for row in { self.match_list.row(list_item) for list_item in self.match_list.selectedItems() if not list_item.isHidden() } if row < len(self.items))

	def run_selection(self) -> List[int]:
		"""the rows Run Selected makes, one selected row is only the one previewed so the whole list runs"""
		rows = self.selected_rows()
		return rows if len(rows) > 1 else []

	@staticmethod
	def item_type(item : Dict[str, Any]) -> str:
		target = item.get('target')
		if is_animation(target):
			return 'gifs'
		return 'videos' if media_kind(target) == 'video' else 'images'

	def status_tab(self, item : Dict[str, Any]) -> str:
		"""the status tab an output is on, one run again stays on the tab it came from until it has ended"""
		status = self.item_status(item)
		if status in [ '', 'running' ]:
			return item.get('retried', '')
		return TAB_STATUSES.get(status, '')

	def in_tab(self, item : Dict[str, Any], tab : str) -> bool:
		return tab == 'all' or tab == self.item_type(item) or tab == self.status_tab(item)

	def shown_items(self) -> List[Dict[str, Any]]:
		"""the outputs of the tab, all of them on All"""
		return [ item for item in self.items if self.in_tab(item, self.type_tab) ]

	def run_keys(self) -> set:
		"""what the start button makes: the selected outputs, else those of the tab, empty for the whole list"""
		rows = self.run_selection()
		if rows:
			return { self.run_key(self.items[row]) for row in rows }
		if self.type_tab != 'all':
			return { self.run_key(item) for item in self.shown_items() }
		return set()

	def can_start(self, busy : bool) -> bool:
		"""whether the start button works, the outputs on the NSFW tab would only be refused again"""
		return not busy and not self.running and self.type_tab != 'nsfw'

	def refresh_start_button(self) -> None:
		busy = self.session.runner.is_running()
		# the face check before a batch and the nsfw check after it cannot pause, Free Memory needs a frozen output
		self.free_button.setEnabled(self.running and self.paused and self.current >= 0 and busy)
		if self.running:
			self.start_button.setEnabled(not self.confirming and not self.face_checking)
			self.start_button.setIcon(FluentIcon.PLAY if self.paused else FluentIcon.PAUSE)
			self.start_button.setText('Resume' if self.paused else 'Pause')
			self.start_button.setToolTip('Go on with the batch where it was paused' if self.paused else 'Pause the batch right where it is, the output being made goes on from the same frame on Resume')
			return
		self.start_button.setIcon(FluentIcon.PLAY)
		self.start_button.setEnabled(self.can_start(busy))
		self.start_button.setToolTip(START_TIPS.get(self.type_tab == 'nsfw'))
		count = len(self.run_selection())
		if count:
			self.start_button.setText('Run Selected (%d)' % count)
		elif self.type_tab in STATUS_TAB_RUNS:
			self.start_button.setText(STATUS_TAB_RUNS.get(self.type_tab))
		elif self.type_tab in dict(TYPE_TABS) and self.type_tab != 'all':
			self.start_button.setText('Run %s Batch' % dict(TYPE_TABS).get(self.type_tab))
		else:
			self.start_button.setText('Run Batch')

	def tab_counts(self) -> Dict[str, int]:
		counts = { key: 0 for key, _ in TABS }
		for item in self.items:
			counts[self.item_type(item)] += 1
			status_tab = self.status_tab(item)
			if status_tab:
				counts[status_tab] += 1
		counts['all'] = len(self.items)
		return counts

	@staticmethod
	def tabs_of(counts : Dict[str, int]) -> List[str]:
		"""the tabs shown for these counts: the types once the list has more than one, and each status an output has"""
		types = [ key for key, _ in TYPE_TABS if key != 'all' and counts.get(key) ]
		keys = [ 'all' ] + (types if len(types) >= 2 else []) + [ key for key, _ in STATUS_TABS if counts.get(key) ]
		return keys if len(keys) >= 2 else []

	def refresh_type_tabs(self) -> None:
		"""shows a tab per type of target once the list has more than one, and one per status the outputs have, each with how many outputs it has"""
		counts = self.tab_counts()
		self.shown_counts = counts
		keys = self.tabs_of(counts)
		if self.type_tab not in keys:
			self.type_tab = 'all'
		self.type_tabs.blockSignals(True)
		if keys != self.tab_keys:
			# the old tabs are only deleted later, hidden now so the new ones do not draw over them
			for widget in self.type_tabs.items.values():
				widget.hide()
			self.type_tabs.clear()
			for key in keys:
				self.type_tabs.addItem(key, '')
			self.tab_keys = keys
		self.type_tabs.alert_keys = [ key for key in keys if key in dict(STATUS_TABS) ]
		self.type_tabs.update()
		self.fit_tab_texts()
		if keys:
			self.type_tabs.setCurrentItem(self.type_tab)
		self.type_tabs.blockSignals(False)
		self.type_tabs.setVisible(bool(keys))

	def fit_tab_texts(self) -> None:
		"""names each tab with how many outputs it has, or with only its name when the counts make the tabs wider than the list"""
		keys = self.tab_keys
		if not keys:
			return
		names = { key : dict(TABS).get(key) for key in keys }
		texts = { key : '%s (%d)' % (names.get(key), self.shown_counts.get(key)) for key in keys }
		# the tabs hold the list only as wide as the names need, so the counts never widen it
		self.set_tab_texts(names)
		self.type_tabs.setMinimumWidth(self.type_tabs.sizeHint().width())
		self.set_tab_texts(texts)
		if self.type_tabs.sizeHint().width() > self.match_list.width():
			self.set_tab_texts(names)
		# the highlight goes under the tab once the new texts are laid out
		QTimer.singleShot(0, self.type_tabs._adjustIndicatorPos)

	def fit_header_buttons(self) -> None:
		"""the buttons over the list keep only their icons when their names do not fit beside the title"""
		shown = [ pair for pair in self.header_buttons if pair[0] is not self.restore_button or self.removed_count ]
		needed = self.list_title.sizeHint().width() + sum(self.header_row.spacing() + button.sizeHint().width() for button, _ in shown)
		compact = needed > self.match_list.width()
		for button, twin in self.header_buttons:
			wanted = (button, twin) in shown
			button.setVisible(wanted and not compact)
			twin.setVisible(wanted and compact)
			twin.setEnabled(button.isEnabled())

	def set_tab_texts(self, texts : Dict[str, str]) -> None:
		for key, text in texts.items():
			self.type_tabs.setItemText(key, text)
			self.type_tabs.widget(key).adjustSize()

	def on_type_tab_changed(self, key : str) -> None:
		self.type_tab = key
		self.session.config.set('batch_tab', key)
		self.use_tab_sort()
		self.on_selection_changed()

	def tab_sort(self, tab : str) -> Tuple[str, bool]:
		column, descending = self.tab_sorts.get(tab, ('', False))
		# images have no length or frames to sort by
		if tab == 'images' and column in [ 'length', 'frames' ]:
			return '', False
		return column, descending

	def use_tab_sort(self) -> None:
		"""sorts the list the way its type tab was sorted last"""
		self.sort_column, self.sort_descending = self.tab_sort(self.type_tab)
		self.sort_header.set_sort(self.sort_column, self.sort_descending)
		self.reorder()

	def apply_type_tab(self) -> None:
		"""hides the rows not on the tab, a hidden row lets go of its selection"""
		self.match_list.blockSignals(True)
		for row in range(self.match_list.count()):
			hidden = not self.in_tab(self.items[row], self.type_tab)
			list_item = self.match_list.item(row)
			list_item.setHidden(hidden)
			if hidden and list_item.isSelected():
				list_item.setSelected(False)
		self.match_list.blockSignals(False)

	def first_shown_row(self) -> int:
		return next((row for row in range(self.match_list.count()) if not self.match_list.item(row).isHidden()), 0)

	def on_selection_changed(self) -> None:
		item = self.preview_item()
		# a new preview asked for one row, another row selected shows its finished file again
		if not item or self.run_key(item) != self.fresh_for:
			self.fresh_for = None
		self.refresh_start_button()
		self.refresh_skip_button()
		self.refresh_list_status()
		self.sync_timeline()
		self.follow_selection()
		self.refresh_step_buttons()
		if item and self.live_button.isChecked() and self.finished_output(item):
			# no facefusion needed, it shows at once
			self.preview_timer.stop()
			if not self.finished_shown or self.run_key(item) != self.shown_key:
				self.show_finished(item)
			return
		if item and (not self.preview_run or self.run_key(item) != self.run_key(self.preview_run)):
			self.schedule_preview()

	def remove_selected(self) -> None:
		if self.running:
			return
		rows = self.selected_rows()
		if not rows:
			self.session.notify.emit('info', 'Nothing selected', 'Click an output in the list first, Ctrl+click or Shift+click for several.')
			return
		self.removed.update(self.run_key(self.items[row]) for row in rows if row < len(self.items))
		self.match_list.clearSelection()
		self.refresh_matches(True)
		self.match_list.setCurrentRow(min(rows[0], self.match_list.count() - 1), QItemSelectionModel.SelectionFlag.ClearAndSelect)

	def remove_item(self, row : int) -> None:
		"""the remove button of a row, while the batch runs it works for every output but the running one"""
		if row >= len(self.items) or self.items[row].get('status') == 'running':
			return
		key = self.run_key(self.items[row])
		self.removed.add(key)
		if not self.running:
			self.refresh_matches(True)
			return
		# the batch goes on with the list it has, the plan after it leaves the output out
		self.items.pop(row)
		self.run_only.discard(key)
		if row < self.current:
			self.current -= 1
		self.refresh_list()

	def can_run_alone(self, item : Dict[str, Any]) -> bool:
		"""whether the play button of a row has something to do, an output the running batch makes anyway has none"""
		if self.face_checking:
			return False
		return not (self.running and not item.get('status') and (not self.run_only or self.run_key(item) in self.run_only))

	def run_item(self, row : int) -> None:
		"""the retry or play button of an output, it joins a running batch or runs on its own"""
		if row >= len(self.items):
			return
		item = self.items[row]
		status = self.item_status(item)
		if status not in RETRY_STATUSES and (status not in PLAY_STATUSES or not self.can_run_alone(item)):
			return
		folder = os.path.dirname(item.get('output'))
		busy = not self.running and not self.retry_waiting and self.session.runner.is_running()
		if busy and not self.preview_running:
			self.session.notify.emit('warning', 'Busy', 'FaceFusion is already running: %s. Try again once it has finished.' % self.session.task)
			return
		if not self.running and not folder_is_writable(folder):
			self.session.notify.emit('error', 'Cannot save to this folder', 'StudioFF cannot save to %s. Choose another output folder, such as Videos or Documents.' % folder)
			return
		if self.replaces_original([ item ]):
			return
		if os.path.isfile(item.get('output')) and not self.confirm_replace([ item ]):
			return
		item.pop('reason', None)
		item.pop('confirm', None)
		item['retried'] = self.status_tab(item)
		item['status'] = ''
		self.user_skips.discard(self.run_key(item))
		# a target run again although it had no face would still show it will be skipped
		self.faceless.pop(item.get('target'), None)
		if self.running or self.retry_waiting:
			if self.run_only:
				self.run_only.add(self.run_key(item))
			self.refresh_item(row)
			return
		# only this output runs, the other rows keep what they show
		self.run_only = { self.run_key(item) }
		if busy:
			# the preview of the selected output gives way, the retry starts once it has ended
			self.retry_waiting = True
			self.refresh_item(row)
			self.stop_preview()
			return
		self.begin_run()

	def add_target_files(self, paths : List[str]) -> None:
		if self.running:
			self.session.notify.emit('info', 'Batch is running', 'Add files once the batch has finished or is stopped.')
			return
		folders = [ path for path in paths if os.path.isdir(path) ]
		# a flash video or animated webp is copied off the ui thread first
		self.session.convert_files([ path for path in paths if path not in folders ], lambda files: self.add_usable_target_files(folders + files))

	def add_usable_target_files(self, paths : List[str]) -> None:
		if self.running:
			self.session.notify.emit('info', 'Batch is running', 'Add files once the batch has finished or is stopped.')
			return
		folders = [ path for path in paths if os.path.isdir(path) ]
		files = [ path for path in paths if os.path.isfile(path) and media_kind(path) in [ 'image', 'video' ] ]
		rejected = [ path for path in paths if path not in folders and path not in files ]
		if rejected:
			self.session.notify.emit('warning', 'Skipped files', 'Targets must be images or videos: ' + ', '.join(os.path.basename(path) for path in rejected[:3]))
		# a dropped folder becomes the target folder
		if folders:
			self.target_dir.setText(folders[0])
		known = { os.path.normcase(path) for path in self.target_files }
		for path in files:
			if os.path.normcase(path) not in known:
				self.target_files.append(path)
				known.add(os.path.normcase(path))
		# a file added again comes back with all its outputs
		added = { os.path.normcase(path) for path in files }
		self.removed = { key for key in self.removed if os.path.normcase(key[1] or '') not in added }
		self.forgotten = { key: start for key, start in self.forgotten.items() if os.path.normcase(key[1] or '') not in added }
		if files:
			self.refresh_matches(True)

	def on_targets_toggled(self, expanded : bool) -> None:
		self.session.config.set('batch_targets_expanded', expanded)
		self.refresh_targets_summary()

	def refresh_targets_summary(self) -> None:
		"""folded, the card's header says which folder the targets come from and where the outputs go"""
		card = self.targets_card
		target = self.target_dir.text().strip() or 'no target folder'
		output = self.output_dir_edit.text().strip() or 'no output folder'
		text = '%s  →  %s' % (target, output)
		card.set_subtitle('' if card.body.isVisibleTo(card) else text)
		card.subtitle_label.setToolTip('Targets: %s\nOutput: %s' % (target, output))

	def browse_target_files(self) -> None:
		paths, _ = QFileDialog.getOpenFileNames(self, 'Choose target images or videos', self.start_folder('target'), TARGET_FILES_FILTER)
		self.remember_folder('target', paths)
		self.add_target_files([ os.path.normpath(path) for path in paths ])

	def restore_removed(self) -> None:
		self.removed.clear()
		self.refresh_matches(True)

	def reload_target_folder(self) -> None:
		"""the files of the target folder as they are now, the ones removed from the list come back too, added files stay removed"""
		folder = set(self.folder_targets())
		self.removed = { key for key in self.removed if key[1] not in folder }
		self.forgotten = { key: start for key, start in self.forgotten.items() if key[1] not in folder }
		self.refresh_matches(True)

	# preview of the selected output, made on a smaller copy of its target with the settings of the batch

	def on_live_toggled(self, checked : bool) -> None:
		self.session.config.set('batch_live_preview', checked)
		if checked:
			self.schedule_preview()
		elif not self.preview_running:
			self.show_target()

	def swap_view(self) -> None:
		"""flips between the target and the result, so they can be compared without moving the mouse"""
		if self.preview_result.isNull():
			return
		# with the compare divider dragged right, the result first shows whole again
		if self.shown_view == 'result' and self.preview_view.reset_split():
			return
		self.show_view('result' if self.shown_view == 'target' else 'target')
		if self.shown_view == 'result':
			self.preview_view.reset_split()

	def show_view(self, view : str) -> None:
		self.shown_view = view
		self.swap_button.setEnabled(not self.preview_result.isNull())
		if view == 'result':
			self.preview_view.set_compare(self.preview_target, self.preview_result, ('Target', 'Output' if self.finished_shown else 'Result'))
		else:
			self.preview_view.set_pixmap(self.preview_target)

	def forget_result(self) -> None:
		"""another target or frame shows, the result of the last preview no longer belongs to it"""
		self.preview_result = QPixmap()
		self.shown_view = 'target'
		self.finished_shown = False
		self.swap_button.setEnabled(False)

	def on_refresh_clicked(self) -> None:
		"""stops the running preview, else makes a new one with the current settings, also of a row with ✓"""
		if self.preview_running:
			self.stop_preview()
			return
		item = self.preview_item()
		self.fresh_for = self.run_key(item) if item else None
		self.schedule_preview(True)

	def preview_settings_changed(self, *_) -> None:
		"""with Auto on a changed setting previews the selected row again, a row with ✓ too, its file shows the old settings"""
		if self.live_button.isChecked():
			item = self.preview_item()
			self.fresh_for = self.run_key(item) if item else None
		self.schedule_preview()

	def finished_output(self, item : Dict[str, Any]) -> Optional[str]:
		"""the file a row with ✓ made, None when it is gone, a new preview of the row was asked for or its frames cannot be lined up"""
		output = item.get('output') or ''
		if item.get('status') != 'done' or self.run_key(item) == self.fresh_for or not os.path.isfile(output):
			return None
		# a video turned into an animated webp reads as a picture, its frames do not line up with the video's
		if media_kind(output) != media_kind(item.get('target')):
			return None
		return output

	def finished_frame(self, item : Dict[str, Any], output : str, size : Tuple[int, int]) -> QPixmap:
		"""the output's frame at the time of the target's picked frame, at the size of the shown target frame. the batch
		makes the whole video, untrimmed, so the same time is the same frame even at another frame rate"""
		target = item.get('target')
		index = self.preview_frame_index(target)
		try:
			stamp = os.path.getmtime(output)
		except OSError:
			return QPixmap()
		key = (output, stamp, index, size)
		if key in self.finished_frames:
			self.finished_frames.move_to_end(key)
			return self.finished_frames[key]
		if media_kind(output) == 'video' and index > 0:
			target_fps = self.timeline_reader.fps if self.timeline_reader and target == self.timeline_target else 0.0
			reader = VideoReader(output)
			frame = None
			if reader.frame_count:
				out_index = round(index / target_fps * reader.fps) if target_fps > 0 and reader.fps > 0 else index
				frame = reader.read(min(out_index, reader.frame_count - 1))
			reader.release()
		else:
			frame = read_frame(output)
		if frame is None:
			return QPixmap()
		# the output can be bigger than the target (Output Resolution), it lines up with the target frame in the compare view
		frame = cv2.resize(frame, size, interpolation = cv2.INTER_AREA)
		pixmap = to_pixmap(frame)
		self.finished_frames[key] = pixmap
		while len(self.finished_frames) > 12:
			self.finished_frames.popitem(last = False)
		return pixmap

	def show_finished(self, item : Dict[str, Any]) -> bool:
		"""shows the file a row with ✓ made beside its target, like a preview. False when it could not be read"""
		output = self.finished_output(item)
		frame = self.scaled_frame(item) if output else None
		if frame is None:
			return False
		height, width = frame.shape[:2]
		result = self.finished_frame(item, output, (width, height))
		if result.isNull():
			return False
		self.preview_timer.stop()
		self.preview_waiting = False
		self.preview_view.set_faces([])
		self.preview_frame = frame
		self.preview_frame_key = (item.get('target'), self.preview_frame_index(item.get('target')))
		self.shown_key = self.run_key(item)
		self.preview_target = to_pixmap(frame)
		self.preview_result = result
		self.preview_view.split = 0.0
		self.finished_shown = True
		self.show_view('result')
		target = item.get('target')
		name = short_name(target) + (' #%d' % self.preview_frame_index(target) if media_kind(target) == 'video' else '')
		self.preview_label.setText('%s  ·  finished output, ⟳ makes a new preview with the current settings' % name)
		self.schedule_face_scan()
		return True

	def show_target(self) -> None:
		"""with Auto off the selected output shows its target, the preview button makes the preview of it. a row with ✓ shows
		its finished file"""
		item = self.preview_item()
		if not item:
			return
		if self.finished_output(item) and self.show_finished(item):
			return
		self.shown_key = self.run_key(item)
		frame = self.scaled_frame(item)
		if frame is None:
			self.preview_label.setText('Could not read %s' % short_name(item.get('target')))
			return
		self.forget_result()
		self.preview_view.set_pixmap(to_pixmap(frame))
		self.preview_view.set_faces([])
		self.preview_frame = frame
		self.preview_frame_key = (item.get('target'), self.preview_frame_index(item.get('target')))
		self.preview_label.setText('%s  ·  target, Auto is off' % short_name(item.get('target')))
		self.schedule_face_scan()

	def follow_selection(self) -> None:
		"""with Auto off another selected output swaps the preview for its target"""
		item = self.preview_item()
		if item and not self.live_button.isChecked() and not self.preview_running and self.run_key(item) != self.shown_key:
			self.show_target()

	def schedule_preview(self, now : bool = False) -> None:
		if now:
			self.preview_timer.stop()
			self.run_preview()
		elif self.live_button.isChecked():
			self.preview_timer.start()

	def preview_item(self) -> Optional[Dict[str, Any]]:
		row = self.match_list.currentRow() if self.selected_rows() else self.first_shown_row()
		return self.items[row] if 0 <= row < len(self.items) else None

	def shown_rows(self) -> List[int]:
		return [ row for row in range(min(self.match_list.count(), len(self.items))) if not self.match_list.item(row).isHidden() ]

	def step_preview(self, step : int) -> None:
		"""selects the output before or after the previewed one, so the preview shows it"""
		rows = self.shown_rows()
		if not rows:
			return
		current = self.match_list.currentRow() if self.selected_rows() else self.first_shown_row()
		position = rows.index(current) + step if current in rows else 0
		row = rows[position % len(rows)]
		self.match_list.setCurrentRow(row)
		self.match_list.scrollToItem(self.match_list.item(row))

	def refresh_step_buttons(self) -> None:
		"""the buttons work once the tab shows two outputs, between them which one of how many the preview shows, such as 2 of 5"""
		rows = self.shown_rows()
		self.previous_button.setEnabled(len(rows) > 1)
		self.next_button.setEnabled(len(rows) > 1)
		current = self.match_list.currentRow() if self.selected_rows() else self.first_shown_row()
		self.step_label.setText('%d of %d' % (rows.index(current) + 1, len(rows)) if current in rows else '')

	def showEvent(self, event) -> None:
		super().showEvent(event)
		self.probe_stop_timer.stop()
		# a preview asked for while the page was hidden is made once it shows
		if self.preview_waiting or (self.preview_run is None and self.live_button.isChecked()):
			self.schedule_preview()
		self.schedule_face_scan()

	def hideEvent(self, event) -> None:
		super().hideEvent(event)
		self.probe_stop_timer.start()

	def stop_hidden_probe(self) -> None:
		# the probe holds its models in memory, let them go while nobody looks
		if not self.isVisible():
			self.faces_timer.stop()
			self.face_probe.stop()

	def sync_timeline(self) -> None:
		"""shows the timeline for a video target, on the frame last picked for it"""
		item = self.preview_item()
		target = item.get('target') if item else ''
		if target == self.timeline_target:
			return
		self.timeline_target = target
		if self.timeline_reader:
			self.timeline_reader.release()
			self.timeline_reader = None
		if target and media_kind(target) == 'video':
			self.timeline_reader = VideoReader(target)
		count = self.timeline_reader.frame_count if self.timeline_reader else 0
		self.timeline.setVisible(count > 1)
		self.preview_slider.blockSignals(True)
		self.preview_slider.setRange(0, max(0, count - 1))
		self.preview_slider.setValue(min(self.preview_frames.get(target, 0), max(0, count - 1)))
		self.preview_slider.blockSignals(False)
		self.refresh_time_label()

	def refresh_time_label(self) -> None:
		index = self.preview_slider.value()
		fps = self.timeline_reader.fps if self.timeline_reader else 0.0
		self.preview_time_label.setText('%s · #%d' % (format_timecode(index, fps), index))

	def preview_frame_index(self, target : str) -> int:
		return self.preview_frames.get(target, 0) if media_kind(target) == 'video' else 0

	def on_preview_frame_moved(self, index : int) -> None:
		if self.timeline_target:
			# set again at the end, so the newest picks are the ones kept
			self.preview_frames.pop(self.timeline_target, None)
			self.preview_frames[self.timeline_target] = index
		self.refresh_time_label()
		self.scrub_timer.start()

	def show_scrubbed_frame(self) -> None:
		"""the picked frame shows at once, its preview follows when Auto is on"""
		item = self.preview_item()
		if not item or item.get('target') != self.timeline_target:
			return
		if self.finished_output(item) and self.show_finished(item):
			self.save()
			return
		frame = self.scaled_frame(item)
		if frame is None:
			return
		self.forget_result()
		self.preview_view.set_pixmap(to_pixmap(frame))
		self.preview_view.set_faces([])
		self.preview_frame = frame
		self.preview_frame_key = (item.get('target'), self.preview_frame_index(item.get('target')))
		self.save()
		self.schedule_preview()
		self.schedule_face_scan()

	def scaled_frame(self, item : Dict[str, Any], index : Optional[int] = None) -> Optional[Any]:
		"""the picked frame of the item's target (the first one until a frame is picked), or the given one, scaled down to the preview size"""
		target = item.get('target')
		index = self.preview_frame_index(target) if index is None else index
		frame = self.timeline_reader.read(index) if self.timeline_reader and target == self.timeline_target else read_frame(target, index)
		if frame is None:
			return None
		height, width = frame.shape[:2]
		scale = PREVIEW_SIZE / max(height, width)
		if scale < 1:
			frame = cv2.resize(frame, (max(1, int(width * scale)), max(1, int(height * scale))), interpolation = cv2.INTER_AREA)
		return frame

	def run_frame(self, item : Dict[str, Any]) -> Optional[Any]:
		"""the frame the preview runs on, as facefusion reads it in a whole run and at studio's preview size"""
		target = item.get('target')
		index = self.preview_frame_index(target)
		shown = self.timeline_reader.read(index) if self.timeline_reader and target == self.timeline_target else read_frame(target, index)
		frame = self.session.run_frame(target, index, shown)
		if frame is None:
			return None
		height, width = frame.shape[:2]
		scale = PREVIEW_MAX_SIDE / min(height, width)
		if scale < 1:
			frame = cv2.resize(frame, (max(1, round(width * scale)), max(1, round(height * scale))), interpolation = cv2.INTER_AREA)
		return frame

	def display_preview_frame(self, item : Dict[str, Any], frame : Any) -> None:
		"""another target or frame shows right away, so the faces drawn over it line up while the preview runs"""
		frame_key = (item.get('target'), self.preview_frame_index(item.get('target')))
		if frame_key != self.preview_frame_key:
			self.forget_result()
			self.preview_view.set_pixmap(to_pixmap(frame))
			self.preview_view.set_faces([])
			self.preview_frame_key = frame_key
		self.shown_key = self.run_key(item)
		self.preview_frame = frame

	def run_preview(self) -> None:
		item = self.preview_item()
		if not item:
			self.preview_run = None
			self.forget_result()
			self.preview_view.set_pixmap(QPixmap())
			self.preview_label.setText('')
			return
		# a row with ✓ shows the file it made, that needs no facefusion
		if self.finished_output(item) and self.show_finished(item):
			return
		# a batch, another page or the last preview is still running, this one follows once facefusion is free
		if self.running or not self.isVisible() or self.session.runner.is_running():
			self.preview_waiting = True
			if self.preview_running or self.session.runner.is_running():
				self.preview_label.setText('Waiting for FaceFusion to finish…')
			return
		self.preview_waiting = False
		if not self.session.facefusion_video_ready(item.get('target')):
			# a gif's frame is read from its video, made off the ui thread first
			self.preview_label.setText('Preparing %s…' % short_name(item.get('target')))
			self.session.prepare_facefusion_video(item.get('target'), self.run_preview)
			return
		frame = self.scaled_frame(item)
		if frame is None:
			self.preview_label.setText('Could not read %s' % short_name(item.get('target')))
			return
		if self.needs_match(item):
			# the frame shows and is scanned first, on_faces_scanned starts the preview again once the match is known
			self.display_preview_frame(item, frame)
			self.preview_waits_for_match = True
			self.preview_label.setText('Finding the picked face in this frame…')
			self.schedule_face_scan()
			return
		index = self.preview_frame_index(item.get('target'))
		if not self.session.run_frame_ready(item.get('target'), index):
			# read off the ui thread first, for the output that is still picked by then
			key = self.run_key(item)
			self.session.prepare_run_frame(item.get('target'), index, self.run_preview, lambda: bool(self.preview_item()) and self.run_key(self.preview_item()) == key)
			return
		run_frame = self.run_frame(item)
		if run_frame is None:
			self.preview_label.setText('Could not read %s' % short_name(item.get('target')))
			return
		os.makedirs(PREVIEW_DIR, exist_ok = True)
		frame_path = os.path.join(PREVIEW_DIR, 'batch_frame.jpg')
		output_path = PREVIEW_RESULT
		for path in [ frame_path, output_path ]:
			try:
				os.remove(path)
			except OSError:
				pass
		write_image(frame_path, run_frame)
		values = self.run_values()
		values.update({ 'reference_frame_index': 0, 'media_start': None, 'media_end': None, 'workflow_mode': 'auto', 'output_image_quality': PREVIEW_IMAGE_QUALITY })
		values.update(self.reference_values(item, True))
		# a single frame has no sound to sync lips to
		processors = list(values.get('processors') or [])
		values['processors'] = [ processor for processor in processors if processor != 'lip_syncer' ]
		if processors and not values.get('processors'):
			self.preview_label.setText('Lip sync needs the whole video, a single frame has nothing to preview.')
			return
		args = [ 'run' ]
		image_sources = [ path for path in item.get('sources') if media_kind(path) == 'image' ]
		if image_sources:
			args += [ '-s' ] + image_sources
			values['face_swapper_maps'] = source_face_maps(image_sources)
		args += [ '-t', frame_path, '-o', output_path ] + self.session.option_args(values)
		self.display_preview_frame(item, frame)
		self.preview_run = item
		self.preview_run_frame = frame
		# a new preview of a row with ✓ replaces its finished file once it is made
		self.finished_shown = False
		self.preview_running = True
		self.schedule_face_scan()
		if not self.session.run_facefusion('Batch preview of ' + os.path.basename(item.get('target')), args, preview = True):
			self.preview_running = False
			self.preview_label.setText('')
			return
		self.preview_started = time.monotonic()
		self.preview_floor = 0.0
		self.preview_estimate = self.session.preview_key('batch_preview_seconds')
		self.preview_view.set_progress(0.0)
		# red like Face Mapping's remove button, so it reads as a cancel
		self.refresh_button.setIcon(FluentIcon.CLOSE.colored(QColor('#d13438'), QColor('#ff6b6b')))
		self.refresh_button.setToolTip('Stop making this preview')
		self.preview_clock.start()
		self.tick_preview_progress()

	def on_run_began(self) -> None:
		"""a preview made to wait for a stopped one counts its time from here"""
		if self.preview_running:
			self.preview_started = time.monotonic()
			self.preview_floor = 0.0

	def tick_preview_progress(self) -> None:
		"""moves the preview bar along the time Batch previews usually take, like Studio's"""
		elapsed = time.monotonic() - self.preview_started
		expected = self.session.expected_preview_seconds(self.preview_estimate)
		ratio = estimated_progress(elapsed, expected, self.preview_floor)
		left = expected - elapsed
		name = self.preview_name()
		self.preview_view.set_progress(ratio)
		self.preview_label.setText('Making the preview of %s…  %d%%' % (name, ratio * 100) + ('  ·  about %d s left' % round(left) if left >= 1 and self.preview_floor < 0.9 else ''))

	def preview_name(self) -> str:
		"""the previewed target, with the frame when it is a video"""
		if not self.preview_run:
			return ''
		target = self.preview_run.get('target')
		return short_name(target) + (' #%d' % self.preview_frame_index(target) if media_kind(target) == 'video' else '')

	def stop_preview(self) -> None:
		if not self.preview_running:
			return
		# no new preview right after, the next change or the refresh button makes one
		self.preview_timer.stop()
		self.preview_waiting = False
		self.session.runner.stop()

	def on_preview_finished(self, exit_code : int, elapsed : float) -> None:
		self.preview_running = False
		self.preview_clock.stop()
		self.preview_view.set_progress(None)
		self.refresh_button.setIcon(FluentIcon.SYNC)
		self.refresh_button.setToolTip('Make the preview now')
		output_path = PREVIEW_RESULT
		name = self.preview_name() if self.preview_run else ''
		if self.preview_run is None:
			# the list was emptied while it ran, the preview stays empty
			self.preview_label.setText('')
		elif self.finished_shown:
			# a row with ✓ was selected while this ran, its finished file stays
			if exit_code == 0:
				self.session.remember_preview_seconds(self.preview_estimate, elapsed)
		elif exit_code == 0 and os.path.exists(output_path):
			self.session.remember_preview_seconds(self.preview_estimate, elapsed)
			self.preview_target = to_pixmap(self.preview_run_frame)
			self.preview_result = to_pixmap(read_frame(output_path))
			# a new preview shows whole: the compare divider goes back to the far left
			self.preview_view.split = 0.0
			self.show_view('result')
			result = self.check_results.get(self.preview_run.get('target'))
			if result and result.get('blocked'):
				# one clean frame says nothing about the rest, Run Batch checks the whole video
				flagged = self.flagged_words(self.preview_run.get('target'))
				self.preview_label.setText('%s  ·  %s  ·  This frame is OK, but Run Batch skips this %s: %s' % (name, format_seconds(elapsed),'video' if result.get('kind') == 'video' else 'target', flagged or BLOCKED_TITLE))
			else:
				self.preview_label.setText('%s  ·  %s' % (name, format_seconds(elapsed)))
		elif exit_code == -1:
			self.preview_label.setText('Preview stopped')
		elif self.session.nsfw_block_message(True):
			self.forget_result()
			self.preview_view.set_pixmap(to_pixmap(self.preview_run_frame))
			target = self.preview_run.get('target')
			self.blocked_preview = { 'target': target, 'frame_index': self.preview_frame_index(target) if media_kind(target) == 'video' else None }
			try:
				shutil.copyfile(os.path.join(PREVIEW_DIR, 'batch_frame.jpg'), BLOCKED_FRAME)
			except OSError:
				self.blocked_preview = None
			text = '%s in %s, FaceFusion refused to process it' % (BLOCKED_TITLE, name)
			self.preview_label.setText('⛔ ' + (nsfw_link(text) if self.blocked_preview else text))
		else:
			status, _ = self.session.describe_run_error()
			self.preview_label.setText(status if self.session.run_error() else 'Preview failed (exit code %d), see Console' % exit_code)
		if self.retry_waiting:
			self.retry_waiting = False
			QTimer.singleShot(0, self.begin_run)
		elif self.preview_waiting:
			QTimer.singleShot(0, self.run_preview)

	# faces and mask over the preview, scanned on the same smaller frame the preview runs on

	def on_overlay_toggled(self, key : str, checked) -> None:
		self.session.config.set(key, checked)
		self.preview_view.set_faces([])
		self.schedule_face_scan()

	def schedule_face_scan(self) -> None:
		# the faces are looked for with the overlays off too, so a frame without a face is always pointed out
		if self.isVisible():
			self.faces_timer.start()

	def scan_faces(self) -> None:
		if not self.isVisible():
			return
		item = self.shown_item()
		if not item:
			self.preview_view.set_warning(False)
			self.face_picker.hide()
			self.faces_label.setText('Select an output first, the faces and the mask are drawn over its frame.')
			return
		if not self.session.is_configured() or not self.session.schema:
			self.faces_label.setText('Set up FaceFusion first, face detection runs in its environment.')
			return
		frame = self.preview_frame if self.preview_frame is not None else self.scaled_frame(item)
		if frame is None:
			return
		mask = self.mask_button.isChecked()
		sources = [ path for path in item.get('sources') if media_kind(path) == 'image' ]
		values = self.run_values()
		reference = None
		pick = self.reference_pick(item.get('target'))
		if self.reference_mode() and pick:
			# the picked face, looked for in the shown frame. picked on another frame, that frame is the reference
			values.update({ 'reference_frame_index': 0, 'reference_face_position': pick[1] })
			if pick[0] != self.preview_frame_index(item.get('target')):
				reference = self.picked_frame(item, pick[0])
		args = self.session.option_args(values, FACE_GROUPS + (MASK_GROUPS if mask else []))
		self.scanned_frame = (self.faces_tag(item), frame)
		self.face_probe.scan(frame, reference, sources, args, tag = self.faces_tag(item), mask = mask)

	def picked_frame(self, item : Dict[str, Any], index : int) -> Optional[Any]:
		"""the scaled frame a face was picked on, read once for all the scans of other frames"""
		target = item.get('target')
		if not self.reference_frame or self.reference_frame[:2] != (target, index):
			frame = self.scaled_frame(item, index)
			if frame is None:
				return None
			self.reference_frame = (target, index, frame)
		return self.reference_frame[2]

	def reference_mode(self) -> bool:
		return self.store.values.get('face_selector_mode') == 'reference'

	def reference_pick(self, target : str) -> Optional[List[int]]:
		return self.reference_picks.get(target)

	def reference_values(self, item : Dict[str, Any], preview : bool = False) -> Dict[str, Any]:
		"""the reference frame and position of the target's picked face, nothing when the mode is not Reference. without a pick
		the run takes the face at Position in the shown frame, like the face picker rings.
		a preview runs on its one frame: the picked face there, or the one closest to it when it was picked on another frame,
		nobody when no face there looks like it"""
		if not self.reference_mode():
			return {}
		target = item.get('target')
		pick = self.reference_pick(target)
		index = self.preview_frame_index(target)
		if not pick:
			return {} if preview else { 'reference_frame_index': index }
		if not preview:
			return { 'reference_frame_index': pick[0], 'reference_face_position': pick[1] }
		if pick[0] == index:
			return { 'reference_frame_index': 0, 'reference_face_position': pick[1] }
		match = self.reference_matches.get((target, index))
		if match is None:
			# no face is within the distance, a distance of 0 takes none
			return { 'reference_frame_index': 0, 'reference_face_position': 0, 'reference_match_distance': 0.0 }
		return { 'reference_frame_index': 0, 'reference_face_position': match }

	def needs_match(self, item : Dict[str, Any]) -> bool:
		"""a preview of a frame other than the picked one waits for the face scan to find the face closest to the pick"""
		target = item.get('target')
		pick = self.reference_pick(target)
		index = self.preview_frame_index(target)
		return self.reference_mode() and bool(pick) and pick[0] != index and (target, index) not in self.reference_matches

	def pick_reference(self, position : int) -> None:
		"""the face at position in the shown frame becomes the target's reference face, picking it again unpicks it"""
		item = self.shown_item()
		if not item:
			return
		target = item.get('target')
		pick = [ self.preview_frame_index(target), position ]
		switched = not self.reference_mode()
		if switched:
			# a click in Many or One mode: Reference mode with that face, an old pick of it must not unpick
			self.store.set_value('face_selector_mode', 'reference')
			self.face_picker.set_title('Reference Face')
			self.face_picker.set_click_tip('Click to change this face')
		# set again at the end, so the newest picks are the ones kept
		if self.reference_picks.pop(target, None) != pick or switched:
			self.reference_picks[target] = pick
		self.reference_matches = { key: value for key, value in self.reference_matches.items() if key[0] != target }
		self.save()
		self.face_picker.set_chosen(position if self.reference_picks.get(target) == pick else self.default_position())
		self.schedule_face_scan()
		self.preview_settings_changed()
		# a made output of this target was made with the other face, ✓ follows the pick
		self.refresh_timer.start()

	def default_position(self) -> int:
		"""the face a target without a pick gets changed, the Position option counting largest first"""
		return int(self.store.values.get('reference_face_position') or 0)

	def on_preview_face_clicked(self, index : int) -> None:
		if self.face_picker.isVisible() and 0 <= index < len(self.scanned_faces) and self.scanned_faces[index].get('position', -1) >= 0:
			self.pick_reference(self.scanned_faces[index].get('position'))

	def refresh_face_picker(self, item : Dict[str, Any], result : dict) -> None:
		"""round crops of the faces in the shown frame, largest first, the one that gets changed ringed: the picked one,
		the closest to it when it was picked on another frame, or the one at Position before anything is picked"""
		target = item.get('target')
		index = self.preview_frame_index(target)
		pick = self.reference_pick(target)
		faces = sorted((face for face in result.get('faces') or [] if face.get('position', -1) >= 0), key = lambda face: face.get('position'))
		if self.reference_mode() and pick and pick[0] != index:
			# the face that looks most like the picked person, a preview of this frame changes that one, None for nobody
			matches = [ face for face in faces if face.get('selected') ] if not result.get('error') else []
			self.reference_matches[(target, index)] = min(matches, key = lambda face: face.get('distance', 1.0)).get('position') if matches else None
		if self.preview_waits_for_match:
			self.preview_waits_for_match = False
			self.schedule_preview()
		if result.get('error'):
			self.face_picker.hide()
			return
		scanned = self.scanned_frame if self.scanned_frame and self.scanned_frame[0] == result.get('tag') else None
		frame = scanned[1] if scanned else self.scaled_frame(item)
		crops = face_crops(frame, result, [ (face.get('position'), face) for face in faces ])
		name = os.path.basename(target)
		if not self.reference_mode():
			# Many and One: the ring shows the faces FaceFusion's selector changes, a click switches to Reference (Nik)
			changed = [ face.get('position') for face in faces if face.get('selected') ]
			self.face_picker.set_title('Changed Faces')
			self.face_picker.set_click_tip(SWITCH_TIP)
			self.face_picker.set_faces(crops, changed)
			self.face_picker.set_hint(selector_hint(self.store.values.get('face_selector_mode'), self.store.values.get('face_selector_order'), len(crops), len(changed), name))
			self.face_picker.show()
			return
		self.face_picker.set_title('Reference Face')
		self.face_picker.set_click_tip('Click to change this face')
		if pick and pick[0] == index:
			ringed = pick[1]
		elif pick:
			match = self.reference_matches.get((target, index))
			ringed = -1 if match is None else match
		else:
			ringed = self.default_position()
		# every face within the Distance of the reference is changed, not just the closest one
		count, fix = alike_faces(result, self.session.schema)
		if count:
			ringed = [ face.get('position') for face in faces if face.get('selected') ]
			# two lines, one would clip the fix
			hint = '(%d) faces look alike\n%s' % (count, fix)
		elif not crops:
			hint = 'No faces in this frame to pick from'
		elif pick and pick[0] == index:
			hint = 'The ringed face is changed in %s · click it again to unpick' % name
		elif pick and ringed < 0:
			hint = 'Picked on frame %d, no face here looks like it, none is changed · click a face to pick it here instead' % pick[0]
		elif pick:
			hint = 'Picked on frame %d, the ringed face looks most like it · click a face to pick it here instead' % pick[0]
		elif len(crops) == 1:
			hint = 'The only face in %s is changed' % name
		else:
			hint = 'The ringed face is changed in %s (Position %d) · click another person to change them instead' % (name, ringed)
		self.face_picker.set_faces(crops, ringed)
		self.face_picker.set_hint(hint)
		self.face_picker.show()

	def shown_item(self) -> Optional[Dict[str, Any]]:
		"""the output whose target or preview the preview shows, with Auto off that is its target before any preview is made"""
		if self.shown_key is None:
			return None
		if self.preview_run and self.run_key(self.preview_run) == self.shown_key:
			return self.preview_run
		return next((item for item in self.items if self.run_key(item) == self.shown_key), None)

	def faces_tag(self, item : Dict[str, Any]) -> Tuple:
		return 'batch', self.run_key(item), self.preview_frame_index(item.get('target'))

	def on_faces_loading(self, loading : bool) -> None:
		if loading:
			self.faces_label.setText('Loading the face models…')
			self.faces_label.setTextColor('#707070', '#9a9a9a')

	def on_faces_scanned(self, result : dict) -> None:
		item = self.shown_item()
		if not item or result.get('tag') != self.faces_tag(item):
			return
		faces = (result.get('faces') or []) if self.faces_button.isChecked() else []
		self.scanned_faces = faces
		self.refresh_face_picker(item, result)
		mask = read_mask(result.get('mask')) if self.mask_button.isChecked() else None
		boxes = [ (face.get('box'), face_tag(index, face), bool(face.get('selected'))) for index, face in enumerate(faces) ]
		self.preview_view.set_faces(boxes, (result.get('width') or 0, result.get('height') or 0), mask, face_landmarks(result, self.landmarks_button.landmarks_mode) if self.landmarks_button.isChecked() else None)
		lines = [ describe_faces(result, 0) ]
		problem = bool(result.get('error')) or not any(face.get('selected') for face in result.get('faces') or [])
		if self.mask_button.isChecked() and not result.get('error'):
			values = self.run_values()
			schema = self.session.schema
			lines.append(describe_mask(result, { dest: values.get(dest, schema.options.get(dest, {}).get('default')) for dest in [ 'face_mask_padding', 'face_mask_blur', 'face_mask_areas', 'face_mask_regions' ] } if schema else {}))
			problem = problem or not result.get('masked')
		if self.landmarks_button.isChecked() and not result.get('error'):
			lines.append(describe_landmarks(result, self.landmarks_button.landmarks_mode))
		self.faces_label.setText('\n'.join(line for line in lines if line))
		self.faces_label.setTextColor(*faces_text_color(result, problem))
		self.preview_view.set_warning(no_face(result))

	def on_clock(self) -> None:
		template = self.output_name_edit.text() or AUTOMATIC_TEMPLATE
		if not self.running and self.isVisible() and CLOCK_TAGS.search(template) and len(self.plan_items) <= LIST_LIMIT:
			self.refresh_matches(True)

	def watch_output_folders(self) -> None:
		"""the output folder and the folders below it the outputs go to, so new files there replan the names"""
		output_dir = os.path.normpath(self.output_dir()) if self.output_dir() else ''
		folders = { output_dir } if output_dir else set()
		for item in self.plan_items:
			folder = os.path.dirname(item.get('output'))
			while output_dir and folder not in folders and len(folder) > len(output_dir) and os.path.normcase(folder).startswith(os.path.normcase(output_dir)):
				folders.add(folder)
				folder = os.path.dirname(folder)
		wanted = sorted(folder for folder in folders if os.path.isdir(folder))
		watched = sorted(self.watcher.directories())
		if wanted != watched:
			if watched:
				self.watcher.removePaths(watched)
			if wanted:
				self.watcher.addPaths(wanted)

	def last_dir(self) -> str:
		folder = self.target_dir.text().strip()
		if os.path.isdir(folder):
			return folder
		for path in self.target_files[::-1] + self.source_paths:
			folder = browse_dir(path)
			if folder:
				return folder
		return os.path.expanduser('~')

	def browse(self, edit : LineEdit) -> None:
		path = QFileDialog.getExistingDirectory(self, 'Choose folder', edit.text() or os.path.expanduser('~'))
		if path:
			edit.setText(os.path.normpath(path))

	def output_dir(self) -> str:
		return self.output_dir_edit.text().strip()

	def target_pattern(self) -> str:
		folder = self.target_dir.text().strip()
		# escaped, a folder with [ ] in its name would otherwise match no files
		return os.path.join(glob.escape(folder), self.target_filter.currentData()) if folder else ''

	def folder_targets(self) -> List[str]:
		pattern = self.target_pattern()
		if not pattern:
			return []
		paths = sorted(glob.glob(pattern))
		# an avif counts as its png copy, copies not made yet are made off the ui thread and join the list once they are
		pending = [ path for path in paths if path not in self.conversion_failed and needs_conversion([ path ]) ]
		if pending:
			self.convert_folder_files(pending)
		# All files also matches text files and the like, only images and videos can be targets
		return [ path for path in map(usable_path, (path for path in paths if path not in pending)) if media_kind(path) in [ 'image', 'video' ] ]

	def convert_folder_files(self, paths : List[str]) -> None:
		if self.converting_files:
			return
		self.converting_files = True
		self.session.convert_files(paths, lambda copies: self.on_folder_files_converted(paths, copies))

	def on_folder_files_converted(self, paths : List[str], copies : List[str]) -> None:
		self.converting_files = False
		# a copy that could not be made is not tried again on every refresh
		self.conversion_failed.update(path for path, copy in zip(paths, copies) if path == copy)
		self.refresh_matches(True)

	def targets(self) -> List[str]:
		"""the files of the target folder, then the added files that still exist and are not in it"""
		targets = self.folder_targets()
		known = { os.path.normcase(os.path.normpath(path)) for path in targets }
		return targets + [ path for path in self.target_files if os.path.normcase(path) not in known and os.path.isfile(path) ]

	def runs(self) -> List[Dict[str, Any]]:
		"""one run per selected face and target, the selected audio goes into each of them"""
		targets = self.targets()
		sources = self.active_sources()
		images = [ path for path in sources if media_kind(path) == 'image' ]
		audio = [ path for path in sources if media_kind(path) == 'audio' ]
		return [ { 'source': image, 'sources': ([ image ] if image else []) + audio, 'target': target } for image in images or [ None ] for target in targets ]

	def name_tag_values(self, run : Optional[Dict[str, Any]] = None) -> Dict[str, str]:
		"""what each file name tag stands for in a run, the first planned one when none is given"""
		run = run or (self.plan_items[0] if self.plan_items else { 'sources': self.active_sources()[:1], 'target': '' })
		values = run_tag_values(self.store)
		values.update(
		{
			'target': os.path.splitext(os.path.basename(run.get('target') or ''))[0],
			'source': '+'.join(self.source_name(path) for path in run.get('sources')),
			'frame': '0'
		})
		return values

	def output_extension(self, run : Optional[Dict[str, Any]] = None) -> str:
		run = run or (self.plan_items[0] if self.plan_items else { 'sources': [], 'target': '' })
		target = run.get('target') or ''
		if media_kind(target) == 'image' and any(media_kind(path) == 'audio' for path in run.get('sources')):
			return '.mp4'
		return animation_extension(target) or '.mp4'

	@staticmethod
	def run_key(item : Dict[str, Any]) -> Tuple:
		return tuple(item.get('sources')), item.get('target')

	def plan(self) -> List[Dict[str, Any]]:
		template = self.output_name_edit.text()
		output_dir = self.output_dir()
		subfolders = self.subfolders_button.isChecked()
		# outputs planned earlier in the list count as taken, so {n} keeps counting across the batch
		taken : set = set()
		items = []
		runs = self.runs()
		# a restored run removed again counts from the start it is removed in then
		self.removed_starts = { key: start for key, start in self.removed_starts.items() if key in self.removed }
		# a removed output takes its target out of the list for every source face, also faces picked later
		removed_targets = { key[1] for key in self.removed }
		gone_targets = removed_targets | { key[1] for key in self.forgotten }
		self.removed_count = sum(1 for run in runs if run.get('target') in removed_targets)
		for run in [ run for run in runs if run.get('target') not in gone_targets ]:
			path, replaces = build_output(template, self.name_tag_values(run), output_dir, self.output_extension(run), subfolders, taken, animated = is_animation(run.get('target') or ''))
			key = os.path.normcase(path)
			name = os.path.relpath(path, output_dir) if subfolders and output_dir else os.path.basename(path)
			items.append(dict(run, output = path, name = name, replaces = replaces, repeated = key in taken, status = ''))
			taken.add(key)
		return items

	def made_with(self, item : Dict[str, Any]) -> Optional[str]:
		"""a short tag of the settings an output is made with: Batch's options that change the file and the target's picked
		face. None while facefusion's options are not read yet"""
		schema = self.store.schema
		if not schema:
			return None
		values = { dest: value for dest, value in self.store.values.items() if schema.options.get(dest, {}).get('group') not in SYSTEM_GROUPS }
		if self.reference_mode():
			values['reference_pick'] = self.reference_pick(item.get('target'))
		if self.session.facefusion_change():
			values['facefusion'] = self.session.facefusion_change()
		return hashlib.sha1(json.dumps(values, sort_keys = True, default = str).encode('utf-8')).hexdigest()[:16]

	def same_settings(self, item : Dict[str, Any], made_with : Optional[str]) -> bool:
		"""an output made with the settings shown now, one made before its settings were kept counts as made with them"""
		now = self.made_with(item)
		return not made_with or not now or made_with == now

	@staticmethod
	def finished_key(item : Dict[str, Any]) -> str:
		"""an output's face and target, as the key it is remembered by once made"""
		return os.path.normcase('|'.join([ item.get('target') or '' ] + list(item.get('sources') or [])))

	def remember_finished(self, item : Dict[str, Any]) -> None:
		"""an output made by a batch, so the list shows it with ✓ again after a restart, and with the settings it was made
		with, so ✓ goes while other settings are chosen and comes back with those"""
		try:
			target_modified = os.path.getmtime(item.get('target'))
		except OSError:
			return
		remembered = without_output(self.session.config.get('batch_finished') or {}, item.get('output'))
		key = self.finished_key(item)
		remembered.pop(key, None)
		remembered[key] = { 'output': item.get('output'), 'stamp': output_stamp(item.get('output')), 'target_modified': target_modified, 'made_with': item.get('made_with') or self.made_with(item) }
		# the newest are kept, the list does not grow without end
		while len(remembered) > FINISHED_REMEMBERED:
			remembered.pop(next(iter(remembered)))
		self.session.config.set('batch_finished', remembered)

	def made_before(self, item : Dict[str, Any]) -> Dict[str, Any]:
		"""an output a batch made before, also before a restart, shows with ✓ and the file it made, while that file is still
		in the output folder and its target unchanged. Run Batch skips it, Run Selected and its ▶ button make it again"""
		if item.get('status'):
			return item
		remembered = self.session.config.get('batch_finished') or {}
		entry = remembered.get(self.finished_key(item))
		output_dir = self.output_dir()
		if not output_dir:
			return item
		if not isinstance(entry, dict):
			# not remembered, from before outputs were: a file at the planned name is taken as made, the name has no {n}
			# (automatic names and {n} never land on a file that is there), and the file is newer than its target
			try:
				made = item.get('replaces') and not item.get('repeated') and os.path.getmtime(item.get('output')) >= os.path.getmtime(item.get('target'))
			except OSError:
				made = False
			# a file remembered as the output of another face or target is not this one's
			if not made or any(isinstance(other, dict) and other.get('output') == item.get('output') for other in remembered.values()):
				return item
			# its settings are not known, it counts as made with the ones shown now, other settings take ✓ away
			made = dict(item, status = 'done', guessed = True)
			if self.made_with(made):
				self.remember_finished(made)
			return made
		output = entry.get('output') or ''
		inside = os.path.normcase(os.path.normpath(output)).startswith(os.path.normcase(os.path.normpath(output_dir)) + os.sep)
		try:
			unchanged = os.path.getmtime(item.get('target')) == entry.get('target_modified')
		except OSError:
			unchanged = False
		if not inside or not unchanged or not is_untouched(entry):
			return item
		if not entry.get('made_with') and self.made_with(item):
			# remembered before settings were kept: it counts as made with the ones shown now
			self.remember_finished(dict(item, output = output))
		elif not self.same_settings(item, entry.get('made_with')):
			# made with other settings, Run Batch makes it with these
			return item
		return dict(item, made_with = entry.get('made_with') or self.made_with(item), output = output, name = os.path.relpath(output, output_dir), replaces = False, repeated = False, status = 'done')

	def refresh_matches(self, keep_results : bool = False, restore : bool = True) -> None:
		"""plans the outputs again, keep_results leaves the runs that ended in the list with what they made. restore shows
		the outputs made before with ✓, Run Batch plans them anew to make them again"""
		if self.running:
			return
		# a change the user made and that is still waiting starts the list over
		keep_results = keep_results and not self.refresh_timer.isActive()
		self.refresh_timer.stop()
		self.save()
		self.plan_items = self.plan()
		finished = { self.run_key(item): item for item in self.items if item.get('status') in FINISHED } if keep_results else {}
		# a made output whose settings were changed since plans anew, made_before shows it again with its own settings
		finished = { key: item for key, item in finished.items() if item.get('status') != 'done' or self.same_settings(item, item.get('made_with')) }
		self.items = [ finished.get(self.run_key(item), item) for item in self.plan_items ]
		if restore:
			self.items = [ self.made_before(item) for item in self.items ]
		for order, item in enumerate(self.items):
			item['order'] = order
		self.forget_changed_targets()
		self.sort_items()
		self.refresh_list()
		faces = len({ item.get('source') for item in self.items if item.get('source') })
		targets = len({ item.get('target') for item in self.items })
		summary = '%d faces × %d targets = %d outputs' % (faces, targets, len(self.items)) if faces else '%d targets' % targets
		self.summary.setText(summary + ('  ·  %d removed' % self.removed_count if self.removed_count else ''))
		self.remove_button.setEnabled(bool(self.items))
		self.refresh_locks()
		self.fit_header_buttons()
		self.refresh_name_preview()
		self.watch_output_folders()
		self.sync_timeline()
		self.follow_selection()
		if not self.items:
			self.clear_preview()

	def clear_preview(self) -> None:
		"""the list is empty, the preview shows its hint again instead of the last output"""
		self.preview_timer.stop()
		self.stop_preview()
		self.preview_run = None
		self.preview_waiting = False
		self.preview_waits_for_match = False
		self.shown_key = None
		self.preview_frame = None
		self.preview_frame_key = None
		self.forget_result()
		self.preview_target = QPixmap()
		self.preview_view.set_pixmap(QPixmap())
		self.preview_view.set_faces([])
		self.preview_label.setText('')
		self.schedule_face_scan()

	def refresh_name_preview(self) -> None:
		"""what the next run would call its files, which moves on once a run made the files before"""
		template = self.output_name_edit.text()
		plan = self.plan_items
		if not plan:
			self.name_preview_label.setText('Choose a target folder or drop files on the list to see the file names')
			self.name_preview_label.setToolTip('')
			return
		first = plan[0]
		notes = [ 'and %d more' % (len(plan) - 1) ] if len(plan) > 1 else []
		if not template.strip():
			notes.append('automatic name, click the tag button to build your own')
		repeated = sum(1 for item in plan if item.get('repeated'))
		if repeated:
			notes.append('%d %s the same name as another, add {source} or {n}' % (repeated, 'output has' if repeated == 1 else 'outputs have'))
		# a file taken as already made is skipped by Run Batch, it is not replaced
		made = { self.run_key(item) for item in self.items if item.get('status') == 'done' }
		replaces = sum(1 for item in plan if item.get('replaces') and not item.get('repeated') and self.run_key(item) not in made)
		if replaces:
			notes.append('%s, add {n} to keep both' % ('replaces an existing file' if replaces == 1 else '%d replace existing files' % replaces))
		unknown = unknown_tags(template)
		if unknown:
			notes.append('unknown tag %s is kept as typed' % ', '.join(unknown))
		self.name_preview_label.setText('Saves As:  %s%s' % (first.get('name'), ('   ·   ' + '   ·   '.join(notes)) if notes else ''))
		self.name_preview_label.setToolTip(first.get('output'))

	def show_name_tags(self) -> None:
		Flyout.make(NameTagsView(self), self.tags_button, self.window(), FlyoutAnimationType.DROP_DOWN)

	def item_status(self, item : Dict[str, Any]) -> str:
		if item.get('status'):
			return item.get('status')
		if self.run_key(item) in self.user_skips:
			return 'user_skip'
		result = self.check_results.get(item.get('target'))
		if result and result.get('blocked'):
			return 'skip'
		return 'noface_skip' if item.get('target') in self.faceless else ''

	def item_lines(self, item : Dict[str, Any]) -> Tuple[str, str]:
		"""the output name, and the target it is made from with why it failed"""
		reason = item.get('reason') if self.item_status(item) == 'failed' else ''
		return item.get('name'), os.path.basename(item.get('target')) + ('  ·  ' + reason if reason else '')

	def item_text(self, item : Dict[str, Any]) -> str:
		name, detail = self.item_lines(item)
		return '%s  %s' % (name, detail)

	@staticmethod
	def progress_words(item : Dict[str, Any]) -> str:
		"""how far the running output is, empty until facefusion reports its frames"""
		if 'progress' not in item:
			return ''
		speed = item.get('speed', '').replace('frame/s', ' frames/s')
		return 'Processing %d%%%s  ·  ' % (int(item.get('progress') * 100), '  ·  ' + speed if speed else '')

	def flagged_words(self, target : str) -> str:
		"""how much of a target facefusion flagged, empty when it gave no count"""
		result = self.check_results.get(target)
		if not result:
			return ''
		# an image is blocked when two of facefusion's three detectors flag it
		if result.get('kind') == 'image':
			return 'NSFW %.0f%%  ·  %d of 3 detectors' % (result.get('rate'), result.get('votes')) if 'votes' in result else ''
		if result.get('kind') != 'video':
			return ''
		if not result.get('checked'):
			# refused in a batch, facefusion only says the share
			return 'NSFW %.0f%%, limit 10%%' % min(result.get('rate') or 0, 100) if result.get('blocked') else ''
		# the percent first, a narrow list cuts off the end of the line
		return 'NSFW %.0f%%  ·  %d of %d checked frames, limit 10%%' % (min(result.get('rate') or 0, 100), len(result.get('flagged') or []), result.get('checked'))

	def status_words(self, item : Dict[str, Any]) -> str:
		"""the words before the names, a flagged video says how much of it was flagged"""
		status = self.item_status(item)
		flagged = self.flagged_words(item.get('target')) if status in [ 'blocked', 'skip' ] else ''
		if flagged:
			return flagged + (', will be skipped  ·  ' if status == 'skip' else '  ·  ')
		return STATUS_LOOK.get(status, ('', '', None, None))[1]

	def item_tooltip(self, item : Dict[str, Any]) -> str:
		return self.status_words(item) + self.item_text(item) + '\n' + item.get('output')

	def refresh_list(self) -> None:
		if self.faceless and not self.face_checking and self.session.schema:
			# other face settings or a changed file make a target's face check stale, its rows no longer say it will be skipped
			args = self.face_args()
			self.faceless = { target: key for target, key in self.faceless.items() if self.face_key(target, args) == key }
		if self.type_tab != 'all' and self.type_tab not in self.tabs_of(self.tab_counts()):
			# the last output of the tab's type or status is gone, All shows the list in its own order, the tab comes back once its type does
			self.type_tab = 'all'
			self.use_tab_sort()
			return
		# the rows are drawn from items, so only their number has to match
		self.match_list.itemDelegate().forget_files()
		shown = self.items[:LIST_LIMIT]
		while self.match_list.count() > len(shown):
			self.match_list.takeItem(self.match_list.count() - 1)
		while self.match_list.count() < len(shown):
			self.match_list.addItem(QListWidgetItem())
		for index, item in enumerate(shown):
			self.match_list.item(index).setToolTip(self.item_tooltip(item))
		self.refresh_type_tabs()
		self.apply_type_tab()
		self.refresh_columns()
		self.place_sort_header()
		self.refresh_start_button()
		self.refresh_step_buttons()
		self.match_list.viewport().update()
		self.refresh_list_status()

	def column_texts(self, item : Dict[str, Any]) -> Dict[str, str]:
		"""what the type, length, frames and size columns of a row show, such as MP4, 0:42, 1,260 and 18.5 MB"""
		target = item.get('target')
		seconds = self.target_length(target)
		frames = self.target_frames(target)
		size = self.target_size(target)
		return { 'type': extension(target).lstrip('.').upper(), 'length': format_length(seconds) if seconds > 0 else '', 'frames': '{:,}'.format(frames) if frames else '', 'size': format_size(size) if size else '' }

	def refresh_columns(self) -> None:
		"""fits the columns to the texts of the tab's rows and the names over them, Length and Frames only once the tab has a video or gif"""
		metrics = QFontMetrics(getFont(12))
		texts = [ self.column_texts(item) for item in self.shown_items()[:LIST_LIMIT] ]
		self.column_widths = {}
		for key in [ 'type', 'length', 'frames', 'size' ]:
			if key in [ 'length', 'frames' ] and not any(text.get(key) for text in texts):
				self.column_widths[key] = 0
			else:
				# the sort arrow reaches into the gap beside the column, so sorting moves nothing
				self.column_widths[key] = max([ self.sort_header.label_width(key, False) ] + [ metrics.horizontalAdvance(text.get(key)) for text in texts ])

	def place_sort_header(self) -> None:
		"""lines the column names up with the marks, the names and the columns of the rows"""
		delegate = self.match_list.itemDelegate()
		viewport = self.match_list.viewport()
		offset = self.sort_header.mapFromGlobal(viewport.mapToGlobal(QPoint(0, 0))).x()
		rect = delegate.content_rect(QRectF(offset, 0, viewport.width(), delegate.ROW_HEIGHT))
		# the names start where those of the top row do, rows with as many sources line up with it
		shown = self.shown_items()
		text_x = delegate.text_x(shown[0] if shown else { 'sources': [] }, rect)
		spots = { 'errors': (rect.x(), rect.x(), False), 'name': (text_x, text_x, False) }
		columns = delegate.column_spots(rect, text_x)
		for key, (left, right) in columns.items():
			spots[key] = (left, right, key != 'type')
		# the columns a narrow row leaves out keep their names to sort by, packed left of the shown ones while there is room after Name
		labels = self.sort_header.labels
		right = min([ right - self.sort_header.label_width(key, False) if key != 'type' else left for key, (left, right) in columns.items() ], default = rect.right() + delegate.COLUMN_GAP) - delegate.COLUMN_GAP
		name_right = text_x + labels.get('name').sizeHint().width()
		for key in [ 'size', 'frames', 'length', 'type' ]:
			width = self.sort_header.label_width(key, False)
			if self.column_widths.get(key) and key not in columns and right - width >= name_right + delegate.COLUMN_GAP:
				spots[key] = (right - width, right, True)
				right -= width + delegate.COLUMN_GAP
		self.sort_header.place(spots)

	def refresh_item(self, index : int) -> None:
		if self.tab_counts() != self.shown_counts:
			# the output moved to or off a status tab
			self.refresh_list()
			return
		if index < min(len(self.items), LIST_LIMIT):
			self.match_list.item(index).setToolTip(self.item_tooltip(self.items[index]))
			self.match_list.viewport().update()
		self.refresh_list_status()

	def forget_changed_targets(self) -> None:
		"""a target's size and length are read once, only a file that changed (or left the list) is read again"""
		targets = { item.get('target') for item in self.items }
		for target in [ target for target in self.target_stamps if target not in targets ]:
			for known in (self.target_stamps, self.target_sizes, self.target_lengths):
				known.pop(target, None)
		for target in targets:
			try:
				stat = os.stat(target)
				stamp = (stat.st_mtime, stat.st_size)
			except OSError:
				stamp = None
			if self.target_stamps.get(target, stamp) != stamp:
				self.target_sizes.pop(target, None)
				self.target_lengths.pop(target, None)
			self.target_stamps[target] = stamp

	def target_size(self, target : str) -> int:
		if target not in self.target_sizes:
			try:
				self.target_sizes[target] = os.path.getsize(target)
			except OSError:
				self.target_sizes[target] = 0
		return self.target_sizes.get(target)

	def target_length(self, target : str) -> float:
		"""how many seconds a video or gif target plays, opened once per target"""
		if target not in self.target_lengths:
			self.target_lengths[target] = video_length(target) if media_kind(target) == 'video' else (0.0, 0)
		return self.target_lengths.get(target)[0]

	def target_frames(self, target : str) -> int:
		self.target_length(target)
		return self.target_lengths.get(target)[1]

	def refresh_list_status(self) -> None:
		"""the line under the list: how many outputs, how many are selected, how they went and how big the targets are"""
		if not self.items:
			self.list_status.setText('')
			return
		# a type tab counts only its own outputs
		items = self.shown_items()
		statuses = [ self.item_status(item) for item in items ]
		parts = [ '%d output%s' % (len(items), '' if len(items) == 1 else 's') + (' of %d' % len(self.items) if len(items) != len(self.items) else '') ]
		selected = len(self.selected_rows())
		if selected:
			parts.append('%d selected' % selected)
		for status, words in [ ('running', 'running'), ('done', 'done'), ('failed', 'failed'), ('blocked', 'NSFW skipped'), ('skip', 'NSFW, will be skipped'), ('skipped', 'skipped'), ('noface', 'no face detected'), ('noface_skip', 'no face, will be skipped'), ('user_skip', 'skipped by you') ]:
			count = statuses.count(status)
			if count:
				parts.append('%d %s' % (count, words))
		waiting = statuses.count('')
		if waiting and waiting != len(items):
			parts.append('%d to run' % waiting)
		errors = sum(1 for status in statuses if status in ERROR_RANK)
		parts.append('%d error%s' % (errors, '' if errors == 1 else 's'))
		parts.append('targets %s' % format_size(sum(self.target_size(target) for target in { item.get('target') for item in items })))
		if len(self.items) > LIST_LIMIT:
			parts.append('the first %d are shown' % LIST_LIMIT)
		self.list_status.setText('  ·  '.join(parts))

	def sort_items(self) -> None:
		"""puts the outputs in the order of the sorted column, the batch runs them from the top down"""
		self.items.sort(key = lambda item: item.get('order', 0))
		column = self.sort_column
		if not column:
			return
		# the names keep a to z within the same type, size or status
		self.items.sort(key = lambda item: item.get('name').lower())
		keys =\
		{
			'name': lambda item: item.get('name').lower(),
			'type': lambda item: extension(item.get('target')),
			'length': lambda item: self.target_length(item.get('target')),
			'frames': lambda item: self.target_frames(item.get('target')),
			'size': lambda item: self.target_size(item.get('target')),
			'errors': lambda item: ERROR_RANK.get(self.item_status(item), 0)
		}
		self.items.sort(key = keys.get(column), reverse = self.sort_descending)

	def on_sort_changed(self, column : str, descending : bool) -> None:
		self.sort_column, self.sort_descending = column, descending
		self.tab_sorts[self.type_tab] = (column, descending)
		self.session.config.set('batch_sort', { tab: list(sort) for tab, sort in self.tab_sorts.items() })
		self.reorder()

	def reorder(self) -> None:
		"""sorts the list again, the selected and the running outputs stay so as their rows move"""
		selected = [ self.items[row] for row in self.selected_rows() ]
		current_row = self.match_list.currentRow()
		current = self.items[current_row] if 0 <= current_row < len(self.items) else None
		running = self.items[self.current] if self.current >= 0 else None
		self.sort_items()
		rows = { id(item): row for row, item in enumerate(self.items) }
		if running:
			self.current = rows.get(id(running))
		self.refresh_list()
		self.match_list.blockSignals(True)
		self.match_list.clearSelection()
		# a row another tab hides lets go of its selection
		for item in selected:
			if rows.get(id(item)) < LIST_LIMIT and not self.match_list.item(rows.get(id(item))).isHidden():
				self.match_list.item(rows.get(id(item))).setSelected(True)
		if current and rows.get(id(current)) < LIST_LIMIT and not self.match_list.item(rows.get(id(current))).isHidden():
			self.match_list.setCurrentRow(rows.get(id(current)), QItemSelectionModel.SelectionFlag.NoUpdate)
		self.match_list.blockSignals(False)
		self.match_list.refresh_hover()
		self.refresh_step_buttons()

	def show_item_menu(self, row : int, position : QPoint) -> None:
		if not 0 <= row < len(self.items):
			return
		target = os.path.normpath(self.items[row].get('target'))
		menu = RoundMenu(parent = self)
		menu.addAction(Action(FluentIcon.COPY, 'Copy target file name', triggered = lambda: QApplication.clipboard().setText(os.path.basename(target))))
		menu.addAction(Action(FluentIcon.FOLDER, 'Open Folder…', triggered = lambda: show_in_folder(target)))
		menu.exec(position)

	def show_item_result(self, list_item) -> None:
		index = self.match_list.row(list_item)
		item = self.items[index] if 0 <= index < len(self.items) else None
		result = self.check_results.get(item.get('target')) if item else None
		if not result:
			return
		target = item.get('target')
		if result.get('kind') == 'video' and not result.get('checked') and not self.running and not self.session.runner.is_running():
			# a video refused in a batch has no pictures of what was flagged yet, the check finds them the first time
			status = self.status_label.text()
			if self.session.run_content_check('batch-frames', [ target ]):
				self.frames_status = status
				self.status_label.setText('Finding the flagged frames…')
			return
		self.show_flagged(target, result)

	def on_frames_checked(self, owner : str, results : list, exit_code : int) -> None:
		if owner != 'batch-frames':
			return
		self.status_label.setText(self.frames_status)
		if exit_code == 0 and results and not results[0].get('error'):
			self.check_results[results[0].get('path')] = results[0]
			self.refresh_list()
			self.show_flagged(results[0].get('path'), results[0])
		elif exit_code != -1:
			self.status_label.setText('NSFW check failed. See Console.')

	def show_flagged(self, target : str, result : Dict[str, Any]) -> None:
		jump = (lambda frame_index: self.show_preview_frame(target, frame_index)) if media_kind(target) == 'video' else None
		# the preview moves to the first flagged frame behind the dialog, so closing it shows what was flagged
		if jump and result.get('flagged'):
			jump(result.get('flagged')[0])
		NsfwDialog(result, self.window(), jump).exec()

	def show_blocked_scores(self) -> None:
		"""the red refused-preview line was clicked: the nsfw check of that frame, run the first time"""
		blocked = self.blocked_preview
		if not blocked:
			return
		if blocked.get('result'):
			NsfwDialog(blocked.get('result'), self.window()).exec()
		else:
			status = self.status_label.text()
			if self.session.run_content_check('batch-scores', [ BLOCKED_FRAME ]):
				blocked['status'] = status
				self.status_label.setText('Checking the refused frame with the NSFW filter…')

	def on_blocked_checked(self, owner : str, results : list, exit_code : int) -> None:
		if owner != 'batch-scores':
			return
		blocked = self.blocked_preview
		# the status goes back to what it said before the check
		self.status_label.setText((blocked or {}).get('status') or 'Ready')
		if exit_code != 0 or not results or not blocked:
			if exit_code not in [ 0, -1 ]:
				self.status_label.setText('NSFW check failed (exit code %d). See Console.' % exit_code)
			return
		# the dialog names the target and its frame, not the copy that was checked
		result = dict(results[0], path = blocked.get('target'), kind = 'image')
		if blocked.get('frame_index') is not None:
			result['frame_label'] = blocked.get('frame_index')
		blocked['result'] = result
		NsfwDialog(result, self.window()).exec()

	def show_preview_frame(self, target : str, index : int) -> None:
		"""moves the timeline of the shown target to a frame, its preview follows like a picked one"""
		if target != self.timeline_target:
			return
		self.preview_slider.setValue(min(index, self.preview_slider.maximum()))

	def save(self) -> None:
		self.session.config.set('batch',
		{
			'target_dir': self.target_dir.text().strip(),
			'target_pattern': self.target_filter.currentData(),
			'target_files': self.target_files,
			'output_dir': self.output_dir(),
			'template': self.output_name_edit.text().strip(),
			'subfolders': self.subfolders_button.isChecked(),
			'removed': ([ [ list(sources), target, self.removed_starts.get((sources, target), self.session.start_number) ] for sources, target in self.removed ] + [ [ list(sources), target, start ] for (sources, target), start in self.forgotten.items() ])[:REMOVED_LIMIT],
			# the first frame needs no entry, the newest picks are kept
			'preview_frames': dict([ (target, index) for target, index in self.preview_frames.items() if index > 0 ][-FRAMES_LIMIT:]),
			'reference_picks': dict(list(self.reference_picks.items())[-FRAMES_LIMIT:])
		})

	# running, one facefusion run per output so a refused target only fails its own output

	def start(self) -> None:
		"""Run Batch makes every output, Run Selected and a type tab only theirs and keep what the other rows show"""
		selected = self.run_keys()
		if self.type_tab == 'skipped' and not self.run_selection():
			# Run Skipped makes the outputs marked with Skip too
			self.user_skips -= selected
		self.save()
		self.refresh_matches(bool(selected))
		items = [ item for item in self.items if not selected or self.run_key(item) in selected ]
		if not items:
			self.session.notify.emit('warning', 'Nothing to do', 'No target files match the folder and filter, and no files were added to the list.')
			return
		# Run Batch and a tab's run skip the outputs made before (✓), selected ones are made again on purpose
		made = [ item for item in items if item.get('status') == 'done' ]
		if made and not self.run_selection():
			items = [ item for item in items if item.get('status') != 'done' ]
			if not items:
				self.session.notify.emit('info', 'Already made', '%s already made (✓). To make one again, press ▶ on its row, or select rows and press Run Selected.' % ('All (%d) outputs are' % len(made) if len(made) > 1 else 'This output is'))
				self.status_label.setText('Nothing to run: %s already made (✓)' % ('all (%d) outputs are' % len(made) if len(made) > 1 else 'the output is'))
				return
			selected = { self.run_key(item) for item in items }
		if not self.output_dir():
			self.session.notify.emit('warning', 'No output folder', 'Choose where the results go.')
			return
		if any(item.get('repeated') for item in items):
			self.session.notify.emit('warning', 'Same file name', 'Some outputs would get the same name and replace each other. Add {source} or {n} to the file name.')
			return
		# with Sub-Folders on every source has its own folder, each is checked and created here
		for folder in sorted({ os.path.dirname(item.get('output')) for item in items }):
			if not folder_is_writable(folder):
				self.session.notify.emit('error', 'Cannot save to this folder', 'StudioFF cannot save to %s. Choose another output folder, such as Videos or Documents.' % folder)
				return
		replacing = [ item for item in items if os.path.isfile(item.get('output')) and self.item_status(item) not in [ 'skip', 'noface_skip', 'user_skip' ] ]
		if self.replaces_original(replacing):
			return
		if replacing and not self.confirm_replace(replacing):
			return
		self.selected_only = selected
		self.start_clock()
		self.run_batch()

	def replaces_original(self, items : List[Dict[str, Any]]) -> bool:
		"""refuses outputs that would be saved over their own target or face"""
		originals = [ original for original in (replaced_original(item.get('output'), [ item.get('target') ] + list(item.get('sources') or [])) for item in items) if original ]
		if originals:
			more = ' and (%d) more' % (len(originals) - 1) if len(originals) > 1 else ''
			self.session.notify.emit('error', 'This would replace your originals' if more else 'This would replace your original', 'The result would be saved over %s%s. Choose another file name or output folder.' % (os.path.basename(originals[0]), more))
		return bool(originals)

	def confirm_replace(self, replacing : List[Dict[str, Any]]) -> bool:
		"""asks before outputs replace files that are already in the output folder"""
		names = [ item.get('name') for item in replacing ]
		shown = '\n'.join('•  ' + name for name in names[:8]) + ('\n…and %d more' % (len(names) - 8) if len(names) > 8 else '')
		targets = { os.path.normcase(os.path.abspath(item.get('target'))) for item in self.items }
		used = sum(1 for item in replacing if os.path.normcase(os.path.abspath(item.get('output'))) in targets)
		warning = '\n\n(%d) of them %s also a target in this list.' % (used, 'is' if used == 1 else 'are') if used else ''
		count = 'This file is' if len(names) == 1 else 'These %d files are' % len(names)
		box = MessageBox('Replace existing files?', '%s already in the output folder and the batch would replace %s:\n\n%s%s\n\nAdd {n} to the file name to keep both.' % (count, 'it' if len(names) == 1 else 'them', shown, warning), self.window())
		box.yesButton.setText('Replace')
		box.cancelButton.setText('Cancel')
		return bool(box.exec())

	def run_batch(self) -> None:
		if self.check_faces():
			return
		args = self.face_args()
		for item in self.items:
			if self.selected_only and self.run_key(item) not in self.selected_only:
				continue
			item.pop('reason', None)
			item['retried'] = self.status_tab(item)
			# targets facefusion refused before would only be refused again, so they are not run, nor ones without a face
			if self.item_status(item) == 'skip':
				item['status'] = 'blocked'
			else:
				item['status'] = 'noface' if self.face_results.get(self.face_key(item.get('target'), args)) is False else ''
		self.run_only = set(self.selected_only)
		self.begin_run()

	# face check before the batch

	def face_args(self) -> Tuple:
		return tuple(self.session.option_args(self.run_values(), FACE_GROUPS))

	@staticmethod
	def face_key(target : str, args : Tuple) -> Tuple:
		try:
			modified = os.path.getmtime(target)
		except OSError:
			modified = 0.0
		return target, modified, args

	def check_faces(self) -> bool:
		"""looks for faces in the targets about to run that were not looked at with these face settings yet, True while it
		does, it calls run_batch again once done"""
		targets = sorted({ item.get('target') for item in self.items if (not self.selected_only or self.run_key(item) in self.selected_only) and self.item_status(item) not in [ 'skip', 'user_skip' ] })
		return self.start_face_check(targets, True)

	def start_face_check(self, targets : List[str], then_run : bool) -> bool:
		"""looks for faces in the targets not looked at with these face settings yet, True while it does"""
		if not self.session.is_configured() or not self.session.schema:
			return False
		args = self.face_args()
		self.face_queue = [ target for target in targets if self.face_key(target, args) not in self.face_results ]
		if not self.face_queue:
			return False
		self.face_then_run = then_run
		self.face_serial += 1
		self.face_checking = True
		self.face_total = len(self.face_queue)
		self.face_word = self.targets_word(self.face_queue)
		self.running = True
		self.stopped = False
		self.progress.setValue(0)
		self.progress.resume()
		self.on_busy_changed(self.session.runner.is_running(), self.session.task)
		self.check_next_face()
		return True

	def check_next_face(self) -> None:
		if not self.face_checking:
			# stopped while a gif's video was made
			return
		if not self.face_queue:
			self.face_checking = False
			if not self.face_then_run:
				self.running = False
				self.on_busy_changed(self.session.runner.is_running(), self.session.task)
				self.finish_face_check()
				return
			self.progress.setValue(0)
			# let the probe's listeners see the result before the first output starts
			QTimer.singleShot(0, self.run_batch)
			return
		target = self.face_queue[0]
		# a gif is searched in the video its run works on, as the preview and studio do
		if not self.session.facefusion_video_ready(target):
			self.session.prepare_facefusion_video(target, self.check_next_face)
			return
		path = self.session.facefusion_video(target)
		if not path:
			# facefusion says what is wrong when it runs
			self.face_results[self.face_key(target, self.face_args())] = True
			self.face_queue = self.face_queue[1:]
			self.check_next_face()
			return
		done = self.face_total - len(self.face_queue)
		self.progress.setValue(int(done / max(self.face_total, 1) * 1000))
		self.status_label.setText('Looking for faces in the %s%s  ·  %d of %d' % (self.face_word, ' before the batch' if self.face_then_run else '', done + 1, self.face_total))
		args = self.face_args()
		self.face_probe.find_people(path, None, None, list(args), '', tag = ('batch faces', self.face_key(target, args), self.face_serial), samples = FACE_CHECK_SAMPLES)

	def on_face_check_result(self, result : dict) -> None:
		tag = result.get('tag')
		if not self.face_checking or not isinstance(tag, tuple) or tag[0] != 'batch faces' or tag[2] != self.face_serial:
			return
		key = tag[1]
		# a check that failed leaves the target to run, facefusion says what is wrong then
		self.face_results[key] = bool(result.get('people')) or bool(result.get('error'))
		if self.face_results[key]:
			self.faceless.pop(key[0], None)
		else:
			self.faceless[key[0]] = key
		self.face_queue = [ target for target in self.face_queue if target != key[0] ]
		self.check_next_face()

	def stop_face_check(self) -> None:
		"""Stop while looking for faces, the probe's answer to the target it looks at is let go"""
		self.face_checking = False
		self.face_queue = []
		self.running = False
		self.stop_clock()
		self.progress.pause()
		self.status_label.setText('Face check stopped')
		self.on_busy_changed(self.session.runner.is_running(), self.session.task)

	def start_clock(self) -> None:
		self.run_started = time.monotonic()
		self.run_clock.start()
		self.show_run_time()

	def stop_clock(self) -> None:
		self.run_clock.stop()
		self.time_label.setText('')

	def run_time(self) -> str:
		return format_length(time.monotonic() - self.run_started)

	def show_run_time(self) -> None:
		self.time_label.setText('⏱ ' + self.run_time())

	def begin_run(self) -> None:
		if not self.run_clock.isActive():
			self.start_clock()
		self.refresh_list()
		self.running = True
		self.stopped = False
		self.confirming = False
		self.paused = False
		self.started_count = 0
		self.current = -1
		self.run_task = ''
		self.progress.setValue(0)
		self.progress.resume()
		self.stage_bar.clear()
		self.run_next()

	def stop(self) -> None:
		if self.face_checking:
			self.stop_face_check()
			return
		self.stopped = True
		# with its memory freed a paused batch runs nothing, what runs now may be someone else's
		freed = self.paused and self.current < 0
		self.end_pause()
		if freed:
			self.finish()
		else:
			self.session.runner.stop()

	def skip_rows(self) -> List[int]:
		"""the selected rows Skip marks or unmarks, never the running or a finished one"""
		return [ row for row in self.selected_rows() if self.item_status(self.items[row]) in [ '', 'user_skip' ] ]

	def skip(self) -> None:
		rows = self.skip_rows()
		if rows:
			keys = { self.run_key(self.items[row]) for row in rows }
			if keys <= self.user_skips:
				self.user_skips -= keys
			else:
				self.user_skips |= keys
			for row in rows:
				self.refresh_item(row)
			self.refresh_list_status()
			self.refresh_skip_button()
			return
		if self.running and self.current >= 0:
			self.skipping = True
			self.session.runner.stop()

	def refresh_skip_button(self) -> None:
		rows = self.skip_rows()
		if rows:
			marked = { self.run_key(self.items[row]) for row in rows } <= self.user_skips
			self.skip_button.setText('Unskip' if marked else 'Skip')
			self.skip_button.setEnabled(not self.confirming)
			return
		self.skip_button.setText('Skip')
		self.skip_button.setEnabled(self.session.runner.is_running() and self.running and self.current >= 0 and not self.confirming)

	def toggle_pause(self) -> None:
		if self.paused:
			self.resume_batch()
		elif not self.confirming and not self.face_checking:
			self.pause_batch()

	def pause_batch(self) -> None:
		self.paused = True
		self.paused_at = time.monotonic()
		self.run_clock.stop()
		self.progress.pause()
		self.stage_bar.pause()
		# frozen, facefusion and its ffmpeg use no cpu or gpu, windows moves their memory to disk when other programs need it
		if self.current >= 0 and not self.session.runner.freeze(True):
			self.status_label.setText('Pausing after this output  ·  ' + self.run_task)
		else:
			self.show_paused()
		self.on_busy_changed(self.session.runner.is_running(), self.session.task)

	def show_paused(self) -> None:
		if self.current < 0:
			name = next((self.items[index].get('name') for index in self.queued()[:1]), '')
			self.status_label.setText('Paused  ·  Resume starts ' + name if name else 'Paused')
			return
		ratio = self.items[self.current].get('progress')
		self.status_label.setText('Paused  ·  ' + self.run_task + (' at %d%%' % int(ratio * 100) if ratio else ''))

	def end_pause(self) -> None:
		"""the clock leaves out the time the batch was paused"""
		if self.paused:
			self.paused = False
			self.run_started += time.monotonic() - self.paused_at

	def resume_batch(self) -> None:
		if self.current < 0 and self.session.runner.is_running():
			self.session.notify.emit('warning', 'Busy', 'FaceFusion is running "%s". Resume the batch once it is done.' % self.session.task)
			return
		self.end_pause()
		self.run_clock.start()
		self.show_run_time()
		self.progress.resume()
		self.stage_bar.resume()
		if self.current >= 0:
			self.session.runner.freeze(False)
			self.status_label.setText(self.run_task)
			self.on_busy_changed(self.session.runner.is_running(), self.session.task)
		else:
			self.run_next()

	def free_memory(self) -> None:
		"""ends the frozen output and lets go of the models, Resume makes that output again from the start"""
		if not self.paused or self.current < 0:
			return
		self.items[self.current]['freed'] = True
		self.session.runner.stop()

	def queued(self) -> List[int]:
		return [ index for index, item in enumerate(self.items) if not item.get('status') and self.run_key(item) not in self.user_skips and (not self.run_only or self.run_key(item) in self.run_only) ]

	def run_next(self) -> None:
		queued = self.queued()
		if self.stopped or not queued:
			self.finish()
			return
		if self.paused:
			# an output ended while the batch was paused, the next one waits for Resume
			self.show_paused()
			self.on_busy_changed(self.session.runner.is_running(), self.session.task)
			return
		self.current = queued[0]
		self.skipping = False
		item = self.items[self.current]
		item['status'] = 'running'
		item['made_with'] = self.made_with(item)
		self.refresh_item(self.current)
		self.started_count += 1
		self.stage_bar.clear()
		self.stage_bar.set_picture(media_kind(item.get('target')) == 'image' and not is_animation(item.get('target'), item.get('output')))
		self.refresh_stage_bar()
		args = [ 'run' ]
		if item.get('sources'):
			args += [ '-s' ] + item.get('sources')
		values = self.run_values()
		values.update({ 'reference_frame_index': 0, 'media_start': None, 'media_end': None })
		values.update(self.reference_values(item))
		values['face_swapper_maps'] = source_face_maps(item.get('sources') or [])
		script = 'facefusion.py'
		if is_animation(item.get('target'), item.get('output')):
			# facefusion has no gif or animated webp support, the helper converts to video and back around the run
			args = [ item.get('target'), item.get('output'), os.path.join(PREVIEW_DIR, 'gif'), '--' ] + args + self.session.option_args(values)
			script = os.path.join(APP_DIR, 'gif_run.py')
		else:
			args += [ '-t', item.get('target'), '-o', item.get('output') ] + self.session.option_args(values)
		total = self.started_count + len(queued) - 1
		task = 'Batch %d of %d: %s' % (self.started_count, total, item.get('name'))
		self.run_task = task
		self.status_label.setText(task)
		# the models stay loaded from one output to the next
		if not self.session.run_facefusion(task, args, script = script, keep_loaded = True):
			# the message says why, the batch ends here as if stopped so the buttons and status come back
			item['status'] = ''
			self.refresh_item(self.current)
			self.current = -1
			self.stopped = True
			self.finish()

	def on_busy_changed(self, busy : bool, task : str) -> None:
		self.refresh_start_button()
		self.check_button.setEnabled(not busy and not self.running)
		# a batch paused with its memory freed runs nothing, Stop still ends it
		self.stop_button.setEnabled(self.running and (busy or self.paused or self.face_checking))
		self.refresh_skip_button()

	def on_progress(self, title : str, ratio : float, status : str) -> None:
		if self.running and self.current >= 0:
			self.stage_bar.show_stage(title, ratio)
		# the stages around the frames, Extracting, Merging, only name the stage: only the frames count toward the output
		if self.running and self.current >= 0 and title and title.lower() != PROCESSING_TITLE:
			self.status_label.setText('%s  ·  %s %d%%' % (self.run_task, stage_name(title), int(ratio * 100)))
			return
		if self.running and self.current >= 0 and title.lower() == PROCESSING_TITLE:
			item = self.items[self.current]
			item['progress'] = ratio
			item['speed'] = status.split('  ·  ')[0]
			self.refresh_item(self.current)
			self.status_label.setText('%s  ·  Processing %d%%' % (self.run_task, int(ratio * 100)))
			total = self.started_count + len(self.queued())
			self.progress.setValue(int((self.started_count - 1 + ratio) / max(total, 1) * 1000))

	def on_log(self, line : str) -> None:
		if self.preview_running and self.preview_clock.isActive():
			self.preview_floor = preview_step_floor(line, self.preview_floor)
			self.tick_preview_progress()

	def on_finished(self, exit_code : int, elapsed : float) -> None:
		if self.preview_running:
			self.on_preview_finished(exit_code, elapsed)
			return
		if self.preview_waiting and not self.running:
			# something else used facefusion, the preview that waited for it goes now
			QTimer.singleShot(0, self.run_preview)
		if not self.running or self.current < 0:
			return
		index, self.current = self.current, -1
		item = self.items[index]
		item.pop('progress', None)
		item.pop('speed', None)
		if item.pop('freed', False):
			# Free Memory: the output waits in the queue to be made again on Resume, and counts again then
			item['status'] = ''
			self.started_count -= 1
			self.session.preview_worker.stop()
			self.stage_bar.clear()
		elif exit_code == 0:
			item['status'] = 'done'
			self.stage_bar.finish()
			self.remember_finished(item)
			# the selected row just finished, its file shows in place of the target or an older preview
			if self.preview_item() is item and not self.preview_running:
				self.show_finished(item)
		elif exit_code == -1:
			item['status'] = 'skipped' if self.skipping and not self.stopped else ''
			self.stage_bar.pause()
		elif self.session.nsfw_block_is_certain():
			item['status'] = 'blocked'
			self.stage_bar.pause()
			self.check_results[item.get('target')] = { 'path': item.get('target'), 'kind': 'video', 'blocked': True, 'rate': self.session.content_rate, 'checked': 0, 'flagged': [], 'previews': [] }
			# the same video with another source would be scanned in full only to be refused again
			for other in self.queued():
				if self.items[other].get('target') == item.get('target'):
					self.items[other]['status'] = 'blocked'
					self.refresh_item(other)
		else:
			item['status'] = 'failed'
			self.stage_bar.error()
			error = self.session.run_error() or ''
			item['reason'] = ((describe_error(error) or [ error ])[0]).rstrip('.')[:120]
			# an image gives no reason when it is refused, the nsfw check confirms it once the batch is done
			item['confirm'] = bool(self.session.nsfw_block_message(media_kind(item.get('target')) == 'image'))
		# the output just made shows its own thumbnail
		self.match_list.itemDelegate().forget_files()
		self.refresh_item(index)
		# facefusion prints no progress for an image, so the bar moves on as each output ends
		total = self.started_count + len(self.queued())
		self.progress.setValue(int(self.started_count / max(total, 1) * 1000))
		# let every listener see this run end before the next one starts
		QTimer.singleShot(0, self.run_next)

	def finish(self) -> None:
		unconfirmed = sorted({ item.get('target') for item in self.items if item.pop('confirm', False) })
		if unconfirmed and not self.stopped:
			self.confirming = True
			self.status_label.setText('Checking %d refused image%s with the NSFW filter…' % (len(unconfirmed), '' if len(unconfirmed) == 1 else 's'))
			if self.session.run_content_check('batch', unconfirmed):
				return
			self.confirming = False
		self.running = False
		# a stopped run leaves its outputs to run again on All
		for item in self.items:
			item.pop('retried', None)
		self.run_clock.stop()
		took = self.run_time()
		self.time_label.setText('Total ' + took)
		self.on_busy_changed(self.session.runner.is_running(), self.session.task)
		if self.preview_waiting:
			QTimer.singleShot(0, self.run_preview)
		# a run of some outputs counts only those, the other rows keep what earlier runs made
		ran = [ item for item in self.items if not self.run_only or self.run_key(item) in self.run_only ]
		counts = { status: sum(1 for item in ran if item.get('status') == status) for status in [ 'done', 'skipped', 'noface', 'blocked', 'failed' ] }
		# the made files take their names, Saves As and the rows not run yet move on to the next free ones
		self.refresh_matches(True)
		parts = [ '%d done' % counts.get('done') ]
		if counts.get('skipped'):
			parts.append('%d skipped' % counts.get('skipped'))
		if counts.get('noface'):
			parts.append('%d skipped: No face detected' % counts.get('noface'))
		if counts.get('blocked'):
			parts.append('%d skipped: NSFW content detected' % counts.get('blocked'))
		if counts.get('failed'):
			parts.append('%d failed, see Console' % counts.get('failed'))
		summary = ', '.join(parts)
		if self.stopped:
			self.progress.pause()
			self.status_label.setText('Stopped after %s  ·  %s' % (took, summary))
			return
		self.progress.setValue(1000)
		if counts.get('failed'):
			self.progress.error()
		# a batch with failed outputs gets the red bar, not the check
		self.status_label.setText('Batch finished in %s  ·  ' % took + summary + ('. Double-click a ⛔ output to see what was flagged.' if counts.get('blocked') else ''), done = not counts.get('failed'))
		if counts.get('blocked'):
			show_blocked_bar(self.window(), "FaceFusion's NSFW filter flagged %d of the outputs in this batch, so they were skipped. The other outputs were made as normal." % counts.get('blocked'))
		else:
			self.session.notify.emit('warning' if counts.get('failed') else 'success', 'Batch finished in ' + took, '%s in %s' % (summary, self.output_dir()))

	# face and nsfw checks

	def targets_word(self, targets : List[str]) -> str:
		"""what to call these targets: images, videos or GIFs when they are all of one type, else targets, one of them without the s"""
		types = { self.item_type({ 'target': target }) for target in targets }
		word = { 'images': 'images', 'videos': 'videos', 'gifs': 'GIFs' }.get(types.pop()) if len(types) == 1 else 'targets'
		return word[:-1] if len(targets) == 1 else word

	def check_targets(self) -> None:
		self.refresh_matches()
		# a type tab checks only its own targets
		targets = sorted({ item.get('target') for item in self.shown_items() })
		if not targets:
			self.session.notify.emit('warning', 'Nothing to check', 'No target files match the folder and filter, and no files were added to the list.')
			return
		if not self.session.is_configured() or not self.session.schema:
			self.session.notify.emit('warning', 'FaceFusion not ready', 'Its options are not loaded yet. Try again in a moment, or see the FaceFusion page.')
			return
		self.face_targets = targets
		if not self.start_face_check(targets, False):
			# every target was looked at with these face settings before
			self.progress.resume()
			self.finish_face_check()

	def on_content_checked(self, owner : str, results : list, exit_code : int) -> None:
		"""the check after a batch: refused images it flags were nsfw, the rest failed for another reason"""
		if owner != 'batch' or not self.confirming:
			return
		for result in results:
			self.check_results[result.get('path')] = result
		self.confirming = False
		for index, item in enumerate(self.items):
			result = self.check_results.get(item.get('target'))
			if item.get('status') == 'failed' and result and result.get('blocked'):
				item['status'] = 'blocked'
				self.refresh_item(index)
		self.finish()

	def finish_face_check(self) -> None:
		"""says what Check Faces found: the targets with no face, which Run Batch skips"""
		targets = self.face_targets
		args = self.face_args() if self.session.schema else ()
		for target in targets:
			key = self.face_key(target, args)
			if self.face_results.get(key) is False:
				self.faceless[target] = key
			else:
				self.faceless.pop(target, None)
		self.progress.setValue(1000)
		self.refresh_list()
		faceless = [ target for target in targets if target in self.faceless ]
		# images, videos or GIFs when the check was of one type, such as on a type tab
		word = self.targets_word(targets)
		if not faceless:
			which = 'the ' + word if len(targets) == 1 else 'all (%d) %s' % (len(targets), word)
			self.status_label.setText('✓ Found a face in ' + which)
			self.session.notify.emit('success', 'Face check passed', 'FaceFusion found a face in %s.' % which)
			return
		skipped = sum(1 for item in self.items if self.item_status(item) == 'noface_skip')
		self.status_label.setText('⚠ No face in (%d) of (%d) %s. Run Batch skips %s (%d) output%s.' % (len(faceless), len(targets), word, 'that' if skipped == 1 else 'those', skipped, '' if skipped == 1 else 's'))
		them = 'it' if len(faceless) == 1 else 'them'
		self.session.notify.emit('warning', 'No face detected', "FaceFusion found no face in (%d) of the (%d) %s with these face settings. Run Batch will skip %s and make the rest." % (len(faceless), len(targets), word, them))
