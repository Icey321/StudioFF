"""the Video Editor page: trim a video and save it as a video, an animation, pictures or its sound, all with ffmpeg"""
import os
from typing import Any, Dict, List, Optional, Tuple

import cv2
from PySide6.QtCore import QPointF, QRectF, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QStackedWidget, QVBoxLayout, QWidget
from qfluentwidgets import BodyLabel, CaptionLabel, ComboBox, FluentIcon, IndeterminateProgressBar, LineEdit, PrimaryPushButton, ProgressBar, PushButton, SegmentedWidget, SimpleCardWidget, SwitchButton, ToolTipFilter, isDarkTheme, themeColor

from ffstudio.media import VideoReader, format_length, format_seconds, is_animated_webp, media_kind, to_pixmap
from ffstudio.pages.studio import StudioPage, card_header, elastic, tool_button
from ffstudio.platforms import show_in_folder
from ffstudio.session import Session
from ffstudio.video_export import LOSSLESS_AUDIO, Exporter, automatic_name, image_count, output_extension, output_path, probe_streams, scaled_size
from ffstudio.widgets import MAIN_BAR_HEIGHT, DisabledToolTipFilter, DriveLabel, PreviewView, StatusLabel, add_edit_button, guard_wheel, with_drive_bar

GRAY = ('#707070', '#9a9a9a')
KINDS = [ ('video', 'Video'), ('animation', 'Animation'), ('images', 'Images'), ('audio', 'Audio') ]
QUALITY_CHOICES = [ ('high', 'High'), ('medium', 'Medium'), ('small', 'Small File') ]
SIDE_WIDTH = 400
CONTROL_WIDTH = 200
# files the browse window offers, ffmpeg reads flash video as it is
VIDEO_FILTER = 'Videos and GIFs (*.mp4 *.mov *.mkv *.avi *.webm *.m4v *.wmv *.mpg *.mpeg *.mxf *.flv *.f4v *.gif *.webp);;All files (*)'
FLASH_EXTENSIONS = [ '.flv', '.f4v' ]


def format_position(seconds : float) -> str:
	"""a place in the video to a hundredth of a second, 0:04.52"""
	hundredths = int(round(max(0.0, seconds) * 100))
	minutes, rest = divmod(hundredths, 6000)
	if minutes >= 60:
		return '%d:%02d:%05.2f' % (minutes // 60, minutes % 60, rest / 100)
	return '%d:%05.2f' % (minutes, rest / 100)


def format_file_size(size : int) -> str:
	if size >= 1024 ** 3:
		return '%.2f GB' % (size / 1024 ** 3)
	return '%.1f MB' % (size / 1024 ** 2) if size >= 1024 ** 2 else '%d KB' % max(1, round(size / 1024))


class VideoScan(QThread):
	"""looks a video over off the ui thread: what is in it, then the small pictures along the timeline"""
	streams_found = Signal(object)
	picture_found = Signal(int, object)
	PICTURES = 14
	HEIGHT = 120

	def __init__(self, path : str, parent : QWidget) -> None:
		super().__init__(parent)
		self.path = path
		self.cancelled = False

	def run(self) -> None:
		self.streams_found.emit(probe_streams(self.path))
		reader = VideoReader(self.path)
		for index in range(self.PICTURES):
			if self.cancelled:
				break
			frame = reader.read(int(reader.frame_count * (index + 0.5) / self.PICTURES))
			if frame is not None:
				height, width = frame.shape[:2]
				frame = cv2.resize(frame, (max(1, round(width * self.HEIGHT / height)), self.HEIGHT), interpolation = cv2.INTER_AREA)
				self.picture_found.emit(index, frame)
		reader.release()


class TrimTimeline(QWidget):
	"""the video as a strip of pictures with a handle at each end of the kept part and the playhead over it

	start is the first kept frame, end the one after the last"""
	seeked = Signal(int)
	trimmed = Signal()
	PICTURE_HEIGHT = 58
	MARGIN = 14
	GRIP = 12

	def __init__(self, parent : QWidget) -> None:
		super().__init__(parent)
		self.setFixedHeight(self.PICTURE_HEIGHT + 20)
		self.setMouseTracking(True)
		self.pictures : Dict[int, QPixmap] = {}
		self.frames = 0
		self.start = 0
		self.end = 0
		self.position = 0
		# 'start', 'end' or 'seek' while the mouse drags it
		self.dragging = ''
		self.hovered = ''

	def load(self, frames : int) -> None:
		self.pictures = {}
		self.frames = frames
		self.start, self.end, self.position = 0, frames, 0
		self.dragging = ''
		self.update()

	def set_picture(self, index : int, pixmap : QPixmap) -> None:
		self.pictures[index] = pixmap
		self.update()

	def set_position(self, position : int) -> None:
		if position != self.position:
			self.position = position
			self.update()

	def set_trim(self, start : Optional[int] = None, end : Optional[int] = None) -> None:
		"""moves one or both ends. a moved end stops one frame short of the other"""
		if start is not None and end is not None:
			self.start, self.end = start, end
		elif start is not None:
			self.start = min(max(0, start), self.end - 1)
		elif end is not None:
			self.end = max(min(self.frames, end), self.start + 1)
		self.update()
		self.trimmed.emit()

	def strip_rect(self) -> QRectF:
		return QRectF(self.MARGIN, 10, max(1, self.width() - 2 * self.MARGIN), self.PICTURE_HEIGHT)

	def x_of(self, frame : float) -> float:
		rect = self.strip_rect()
		return rect.left() + rect.width() * frame / max(1, self.frames)

	def frame_at(self, x : float) -> int:
		rect = self.strip_rect()
		return min(self.frames, max(0, round((x - rect.left()) / rect.width() * self.frames)))

	def part_at(self, x : float) -> str:
		# the grips sit just outside the kept part, so the playhead can still be caught beside them
		if not self.frames:
			return ''
		start, end = self.x_of(self.start), self.x_of(self.end)
		if start - self.GRIP - 2 <= x <= start + 2:
			return 'start'
		if end - 2 <= x <= end + self.GRIP + 2:
			return 'end'
		return 'seek'

	def drag_to(self, x : float) -> None:
		frame = self.frame_at(x)
		if self.dragging == 'start':
			self.set_trim(start = frame)
			self.seeked.emit(self.start)
		elif self.dragging == 'end':
			self.set_trim(end = frame)
			self.seeked.emit(self.end - 1)
		elif self.dragging == 'seek':
			self.seeked.emit(min(frame, self.frames - 1))

	def mousePressEvent(self, event) -> None:
		if event.button() == Qt.MouseButton.LeftButton and self.frames:
			self.dragging = self.part_at(event.position().x())
			if self.dragging == 'seek':
				self.drag_to(event.position().x())
			self.update()
		# the page takes the focus, so its keys work after a click here
		super().mousePressEvent(event)

	def mouseMoveEvent(self, event) -> None:
		if self.dragging:
			self.drag_to(event.position().x())
			return
		self.hovered = self.part_at(event.position().x())
		self.setCursor({ 'start': Qt.CursorShape.SizeHorCursor, 'end': Qt.CursorShape.SizeHorCursor, 'seek': Qt.CursorShape.PointingHandCursor }.get(self.hovered, Qt.CursorShape.ArrowCursor))
		self.update()

	def mouseReleaseEvent(self, event) -> None:
		self.dragging = ''
		self.update()

	def leaveEvent(self, event) -> None:
		self.hovered = ''
		self.update()

	def paintEvent(self, event) -> None:
		painter = QPainter(self)
		painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
		rect = self.strip_rect()
		dark = isDarkTheme()
		clip = QPainterPath()
		clip.addRoundedRect(rect, 5, 5)
		painter.fillPath(clip, QColor(255, 255, 255, 18) if dark else QColor(0, 0, 0, 18))
		if not self.frames:
			return
		painter.save()
		painter.setClipPath(clip)
		width = rect.width() / VideoScan.PICTURES
		for index, pixmap in self.pictures.items():
			# each picture fills its place, cut at the sides or at the top and bottom
			scale = max(width / pixmap.width(), rect.height() / pixmap.height())
			part = QRectF(0, 0, width / scale, rect.height() / scale)
			part.moveCenter(QPointF(pixmap.width() / 2, pixmap.height() / 2))
			painter.drawPixmap(QRectF(rect.left() + index * width, rect.top(), width + 1, rect.height()), pixmap, part)
		start, end = self.x_of(self.start), self.x_of(self.end)
		shade = QColor(0, 0, 0, 175) if dark else QColor(255, 255, 255, 185)
		painter.fillRect(QRectF(rect.left(), rect.top(), start - rect.left(), rect.height()), shade)
		painter.fillRect(QRectF(end, rect.top(), rect.right() - end, rect.height()), shade)
		painter.restore()

		color = themeColor()
		painter.setPen(QPen(color, 3))
		painter.drawLine(QPointF(start, rect.top()), QPointF(end, rect.top()))
		painter.drawLine(QPointF(start, rect.bottom()), QPointF(end, rect.bottom()))
		for name, left in [ ('start', start - self.GRIP), ('end', end) ]:
			grip = QRectF(left, rect.top() - 1.5, self.GRIP, rect.height() + 3)
			painter.setPen(Qt.PenStyle.NoPen)
			painter.setBrush(color.lighter(120) if name in (self.dragging, self.hovered) else color)
			painter.drawRoundedRect(grip, 4, 4)
			painter.setPen(QPen(QColor(255, 255, 255), 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
			painter.drawLine(grip.center() - QPointF(0, 8), grip.center() + QPointF(0, 8))

		x = self.x_of(self.position + 0.5)
		line = QColor(255, 255, 255) if dark else QColor(30, 30, 30)
		painter.setPen(QPen(line, 2))
		painter.drawLine(QPointF(x, 4), QPointF(x, rect.bottom() + 7))
		painter.setPen(Qt.PenStyle.NoPen)
		painter.setBrush(line)
		painter.drawEllipse(QPointF(x, 5), 5, 5)


class OptionLine(QWidget):
	"""one option of the Save As card: its name, a control and a line under the name for a hint or why it is grayed out"""
	changed = Signal()

	def __init__(self, name : str, parent : QWidget, choices : Optional[List[Tuple[Any, str]]] = None, hint : str = '') -> None:
		super().__init__(parent)
		self.hint = hint
		self.choices : List[Tuple[Any, str]] = []
		# what the user picked, also while this video does not offer it
		self.wanted : Any = None
		self.is_switch = choices is None
		layout = QHBoxLayout(self)
		layout.setContentsMargins(0, 0, 0, 0)
		names = QVBoxLayout()
		names.setSpacing(0)
		self.name_label = BodyLabel(name, self)
		self.hint_label = CaptionLabel(hint, self)
		self.hint_label.setWordWrap(True)
		names.addWidget(self.name_label)
		names.addWidget(self.hint_label)
		layout.addLayout(names, 1)
		if self.is_switch:
			self.control = SwitchButton(self)
			self.control.setOnText('')
			self.control.setOffText('')
			self.control.checkedChanged.connect(self.on_picked)
		else:
			self.control = ComboBox(self)
			self.control.setFixedWidth(CONTROL_WIDTH)
			guard_wheel(self.control)
			self.control.currentIndexChanged.connect(self.on_picked)
			self.fill(choices)
		layout.addWidget(self.control)
		self.lock('')

	def fill(self, choices : List[Tuple[Any, str]]) -> None:
		self.choices = choices
		self.control.blockSignals(True)
		self.control.clear()
		self.control.addItems([ text for _, text in choices ])
		self.control.setCurrentIndex(self.index_of(self.wanted))
		self.control.blockSignals(False)

	def index_of(self, value : Any) -> int:
		return next((index for index, choice in enumerate(self.choices) if choice[0] == value), 0)

	def set_value(self, value : Any) -> None:
		self.wanted = value
		self.control.blockSignals(True)
		if self.is_switch:
			self.control.setChecked(bool(value))
		else:
			self.control.setCurrentIndex(self.index_of(value))
		self.control.blockSignals(False)

	def value(self) -> Any:
		if self.is_switch:
			return self.control.isChecked()
		return self.choices[max(0, self.control.currentIndex())][0]

	def on_picked(self, *_) -> None:
		self.wanted = self.value()
		self.changed.emit()

	def lock(self, reason : str) -> None:
		"""grays the option out and says why, '' makes it usable again"""
		self.control.setEnabled(not reason)
		self.name_label.setEnabled(not reason)
		self.hint_label.setText(reason or self.hint)
		self.hint_label.setTextColor(*(('#b45309', '#f0a030') if reason else GRAY))
		self.hint_label.setVisible(bool(reason or self.hint))


class VideoCard(SimpleCardWidget):
	"""the picture, the timeline and the player buttons"""
	trim_changed = Signal()
	position_changed = Signal()

	def __init__(self, page : 'EditorPage') -> None:
		super().__init__(page)
		self.page = page
		self.reader : Optional[VideoReader] = None
		self.player = None
		self.audio_output = None
		self.sink = None
		self.playing = False
		# the newest picture of the player, shown when the window gets to it, so a slow pc skips pictures and stays on time
		self.waiting_frame = None
		self.muted = bool(page.session.config.get('editor_muted'))
		self.frame_timer = QTimer(self)
		self.frame_timer.setSingleShot(True)
		self.frame_timer.setInterval(30)
		self.frame_timer.timeout.connect(self.show_frame)

		layout = QVBoxLayout(self)
		layout.setContentsMargins(16, 12, 12, 14)
		layout.setSpacing(8)
		header = card_header('Video', self)
		self.info_label = elastic(CaptionLabel('', self))
		self.info_label.setTextColor(*GRAY)
		header.insertWidget(1, self.info_label, 1)
		browse_button = tool_button(FluentIcon.ADD, 'Choose a video', self)
		browse_button.clicked.connect(page.browse)
		self.clear_button = tool_button(FluentIcon.DELETE, 'Clear the video, the file itself stays', self)
		self.clear_button.clicked.connect(lambda: page.set_video(''))
		header.addWidget(browse_button)
		header.addWidget(self.clear_button)
		layout.addLayout(header)

		self.preview = PreviewView('Drop a video here\nor click to browse', self)
		self.preview.files_dropped.connect(lambda paths: page.set_video(paths[0]))
		self.preview.clicked.connect(self.on_preview_clicked)
		layout.addWidget(self.preview, 1)

		self.timeline = TrimTimeline(self)
		self.timeline.seeked.connect(self.seek)
		self.timeline.trimmed.connect(self.on_trimmed)
		layout.addWidget(self.timeline)

		row = QHBoxLayout()
		row.setSpacing(6)
		self.back_button = tool_button(FluentIcon.LEFT_ARROW, 'Previous frame (Left arrow)', self)
		self.back_button.clicked.connect(lambda: self.step(-1))
		self.play_button = tool_button(FluentIcon.PLAY_SOLID, 'Play the kept part (Space)', self)
		self.play_button.clicked.connect(self.toggle_play)
		self.next_button = tool_button(FluentIcon.RIGHT_ARROW, 'Next frame (Right arrow)', self)
		self.next_button.clicked.connect(lambda: self.step(1))
		self.mute_button = tool_button(FluentIcon.VOLUME, '', self)
		self.mute_button.clicked.connect(self.toggle_mute)
		self.time_label = CaptionLabel('', self)
		self.start_button = PushButton(FluentIcon.CUT, 'Set Start', self)
		self.start_button.setToolTip('Start the kept part at this frame (I)')
		self.start_button.clicked.connect(lambda: self.set_start())
		self.end_button = PushButton(FluentIcon.CUT, 'Set End', self)
		self.end_button.setToolTip('End the kept part with this frame (O)')
		self.end_button.clicked.connect(lambda: self.set_end())
		for button in [ self.start_button, self.end_button ]:
			button.installEventFilter(ToolTipFilter(button))
		self.reset_button = tool_button(FluentIcon.CANCEL, 'Keep the whole video again', self)
		self.reset_button.clicked.connect(lambda: self.timeline.set_trim(0, self.timeline.frames))
		for button in [ self.back_button, self.play_button, self.next_button, self.mute_button ]:
			row.addWidget(button)
		row.addWidget(self.time_label)
		row.addStretch(1)
		for button in [ self.start_button, self.end_button, self.reset_button ]:
			row.addWidget(button)
		layout.addLayout(row)
		self.keep_label = CaptionLabel('', self)
		self.keep_label.setTextColor(*GRAY)
		layout.addWidget(self.keep_label, 0, Qt.AlignmentFlag.AlignRight)
		self.refresh_mute()
		self.refresh_controls()

	def on_preview_clicked(self) -> None:
		if self.reader:
			self.toggle_play()
		else:
			self.page.browse()

	def load(self, path : str) -> bool:
		"""opens the video, false when it holds no readable picture"""
		self.stop_player()
		if self.reader:
			self.reader.release()
			self.reader = None
		frame = None
		if path:
			reader = VideoReader(path)
			frame = reader.read(0)
			if frame is None or reader.frame_count < 1 or reader.fps <= 0:
				reader.release()
			else:
				self.reader = reader
		self.preview.set_pixmap(to_pixmap(frame if self.reader else None))
		self.timeline.load(self.reader.frame_count if self.reader else 0)
		self.info_label.setText('')
		if self.reader:
			height, width = frame.shape[:2]
			self.info_label.setText('%s  ·  %d × %d  ·  %s fps  ·  %s' % (os.path.basename(path), width, height, format_fps(self.reader.fps), format_length(self.reader.frame_count / self.reader.fps)))
		self.info_label.setToolTip(path if self.reader else '')
		self.refresh_controls()
		return self.reader is not None

	def refresh_controls(self) -> None:
		for button in [ self.clear_button, self.back_button, self.play_button, self.next_button, self.mute_button, self.start_button, self.end_button ]:
			button.setEnabled(self.reader is not None)
		self.refresh_labels()

	def refresh_labels(self) -> None:
		timeline = self.timeline
		self.reset_button.setEnabled(self.reader is not None and (timeline.start > 0 or timeline.end < timeline.frames))
		if not self.reader:
			self.time_label.setText('')
			self.keep_label.setText('')
			return
		fps = self.reader.fps
		self.time_label.setText('%s  ·  #%d' % (format_position(timeline.position / fps), timeline.position))
		count = timeline.end - timeline.start
		self.keep_label.setText('Keeping %s to %s  ·  %.1f s, (%d) frames' % (format_position(timeline.start / fps), format_position(timeline.end / fps), count / fps, count))

	def on_trimmed(self) -> None:
		self.refresh_labels()
		self.trim_changed.emit()

	def set_start(self) -> None:
		if self.reader:
			# past the end it begins a new part that runs to the end of the video
			if self.timeline.position >= self.timeline.end:
				self.timeline.set_trim(self.timeline.position, self.timeline.frames)
			else:
				self.timeline.set_trim(start = self.timeline.position)

	def set_end(self) -> None:
		if self.reader:
			if self.timeline.position < self.timeline.start:
				self.timeline.set_trim(0, self.timeline.position + 1)
			else:
				self.timeline.set_trim(end = self.timeline.position + 1)

	def seek(self, frame : int) -> None:
		if not self.reader:
			return
		self.pause()
		self.timeline.set_position(min(max(0, frame), self.timeline.frames - 1))
		self.refresh_labels()
		self.position_changed.emit()
		if not self.frame_timer.isActive():
			self.frame_timer.start()

	def step(self, count : int) -> None:
		if self.reader:
			self.pause()
			self.seek(self.timeline.position + count)

	def show_frame(self) -> None:
		if self.reader and not self.playing:
			frame = self.reader.read(self.timeline.position)
			# a file's last frames can be missing, the picture before them stays
			if frame is not None:
				self.preview.set_pixmap(to_pixmap(frame))

	# playing, with Qt's own player that comes with StudioFF

	def make_player(self) -> None:
		# made on the first play, opening the sound device takes a moment
		from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoSink

		self.player = QMediaPlayer(self)
		self.audio_output = QAudioOutput(self)
		self.sink = QVideoSink(self)
		self.player.setAudioOutput(self.audio_output)
		self.player.setVideoSink(self.sink)
		self.audio_output.setMuted(self.muted)
		self.sink.videoFrameChanged.connect(self.on_video_frame)
		self.player.mediaStatusChanged.connect(self.on_media_status)
		self.player.errorOccurred.connect(self.on_player_error)

	def toggle_play(self) -> None:
		if self.playing:
			self.pause()
			self.show_frame()
		elif self.reader:
			self.play()

	def play(self) -> None:
		if not self.player:
			self.make_player()
		timeline = self.timeline
		# from the playhead when it is inside the kept part, else from its start
		if not timeline.start <= timeline.position < timeline.end - 1:
			timeline.set_position(timeline.start)
		self.playing = True
		source = QUrl.fromLocalFile(self.page.video_path)
		if self.player.source() != source:
			self.player.setSource(source)
		self.player.setPosition(self.play_time(timeline.position))
		self.player.play()
		self.play_button.setIcon(FluentIcon.PAUSE_BOLD)

	def play_time(self, frame : int) -> int:
		"""the middle of a frame in the player's milliseconds"""
		return int((frame + 0.5) / self.reader.fps * 1000)

	def pause(self) -> None:
		if self.playing:
			self.playing = False
			self.waiting_frame = None
			self.player.pause()
			self.play_button.setIcon(FluentIcon.PLAY_SOLID)
			self.position_changed.emit()

	def stop_player(self) -> None:
		self.pause()
		if self.player:
			# lets go of the file
			self.player.stop()
			self.player.setSource(QUrl())

	def on_video_frame(self, frame) -> None:
		if self.playing and frame.isValid():
			if self.waiting_frame is None:
				QTimer.singleShot(0, self.show_video_frame)
			self.waiting_frame = frame

	def show_video_frame(self) -> None:
		frame, self.waiting_frame = self.waiting_frame, None
		if frame is None or not self.playing or not self.reader:
			return
		timeline = self.timeline
		# the picture's own time in microseconds, the player's position when it has none
		seconds = frame.startTime() / 1000000 if frame.startTime() >= 0 else self.player.position() / 1000
		index = int(round(seconds * self.reader.fps))
		if index >= timeline.end:
			self.pause()
			timeline.set_position(timeline.end - 1)
			self.refresh_labels()
			self.show_frame()
			return
		# the player may still hand out a picture from before its jump to the start
		if index < timeline.start - 1:
			return
		image = frame.toImage()
		if not image.isNull():
			self.preview.set_pixmap(QPixmap.fromImage(self.fit_image(image)))
		timeline.set_position(min(max(timeline.start, index), timeline.end - 1))
		self.refresh_labels()

	def fit_image(self, image : QImage) -> QImage:
		"""a big picture made smaller the quick way, the preview's smooth scaling is too slow for 4K while playing"""
		target = self.preview.size() * self.devicePixelRatioF() * 1.5
		if image.width() > target.width() and image.height() > target.height():
			return image.scaled(target, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation)
		return image

	def on_media_status(self, status) -> None:
		from PySide6.QtMultimedia import QMediaPlayer

		if status == QMediaPlayer.MediaStatus.LoadedMedia and self.playing:
			# a jump asked for before the file was open is lost
			self.player.setPosition(self.play_time(self.timeline.position))
		elif status == QMediaPlayer.MediaStatus.EndOfMedia and self.playing:
			self.pause()
			self.timeline.set_position(self.timeline.end - 1)
			self.refresh_labels()
			self.show_frame()

	def on_player_error(self, error, text : str) -> None:
		if self.playing:
			self.pause()
			self.page.session.notify.emit('warning', 'This video cannot be played here', '%s. Trimming and saving still work.' % (text or 'The player gave no reason').rstrip('.'))

	def toggle_mute(self) -> None:
		self.muted = not self.muted
		self.page.session.config.set('editor_muted', self.muted)
		if self.audio_output:
			self.audio_output.setMuted(self.muted)
		self.refresh_mute()

	def refresh_mute(self) -> None:
		self.mute_button.setIcon(FluentIcon.MUTE if self.muted else FluentIcon.VOLUME)
		self.mute_button.setToolTip('Sound is off while playing here, saved files keep theirs' if self.muted else 'Mute while playing here, saved files keep their sound')


def format_fps(fps : float) -> str:
	return ('%.2f' % fps).rstrip('0').rstrip('.')


class SaveCard(SimpleCardWidget):
	"""what to save and where"""
	changed = Signal()
	DEFAULTS =\
	{
		'video': { 'format': 'mp4', 'quality': 'high', 'size': None, 'fps': None, 'sound': True, 'copy': False },
		'animation': { 'format': 'gif', 'width': 480, 'fps': 15, 'loop': 'forever' },
		'images': { 'format': 'png', 'every': 'all', 'size': None },
		'audio': { 'format': 'mp3', 'quality': 'high' }
	}

	def __init__(self, page : 'EditorPage') -> None:
		super().__init__(page)
		self.page = page
		self.setFixedWidth(SIDE_WIDTH)
		stored = page.session.config.get('editor') or {}
		self.kind = stored.get('kind') if stored.get('kind') in self.DEFAULTS else 'video'
		layout = QVBoxLayout(self)
		layout.setContentsMargins(16, 12, 16, 14)
		layout.setSpacing(12)
		layout.addLayout(card_header('Save As', self))
		self.tabs = SegmentedWidget(self)
		self.pages = QStackedWidget(self)
		self.lines : Dict[str, Dict[str, OptionLine]] = {}
		for kind, title in KINDS:
			self.tabs.addItem(kind, title, lambda kind = kind: self.set_kind(kind))
			panel = QWidget(self.pages)
			column = QVBoxLayout(panel)
			column.setContentsMargins(0, 0, 0, 0)
			column.setSpacing(12)
			self.lines[kind] = self.create_lines(kind, panel)
			for name, line in self.lines[kind].items():
				value = (stored.get(kind) or {}).get(name, self.DEFAULTS[kind][name])
				line.set_value(value)
				line.changed.connect(self.on_changed)
				column.addWidget(line)
			column.addStretch(1)
			self.pages.addWidget(panel)
		self.tabs.setCurrentItem(self.kind)
		self.pages.setCurrentIndex([ kind for kind, _ in KINDS ].index(self.kind))
		layout.addWidget(self.tabs)
		layout.addWidget(self.pages, 1)

	def create_lines(self, kind : str, parent : QWidget) -> Dict[str, OptionLine]:
		if kind == 'video':
			return\
			{
				'format': OptionLine('Format', parent, [ ('mp4', 'MP4 (H.264)'), ('mp4_h265', 'MP4 (H.265, smaller)'), ('mov', 'MOV'), ('mkv', 'MKV'), ('webm', 'WebM'), ('avi', 'AVI') ]),
				'quality': OptionLine('Quality', parent, QUALITY_CHOICES),
				'size': OptionLine('Size', parent, [ (None, 'Original') ]),
				'fps': OptionLine('Frame Rate', parent, [ (None, 'Original') ]),
				'sound': OptionLine('Sound', parent),
				'copy': OptionLine('Trim Only', parent, hint = 'Instant, no quality loss. The start may land a few seconds early.')
			}
		if kind == 'animation':
			return\
			{
				'format': OptionLine('Format', parent, [ ('gif', 'GIF'), ('webp', 'WebP (smaller)') ]),
				'width': OptionLine('Width', parent, [ (None, 'Original') ]),
				'fps': OptionLine('Frame Rate', parent, [ (None, 'Original') ]),
				'loop': OptionLine('Loop', parent, [ ('forever', 'Forever'), ('once', 'Play once') ])
			}
		if kind == 'images':
			return\
			{
				'format': OptionLine('Format', parent, [ ('png', 'PNG'), ('jpg', 'JPG'), ('webp', 'WebP') ]),
				'every': OptionLine('Which Frames', parent, [ ('all', 'Every frame'), ('2', 'Every 2nd frame'), ('5', 'Every 5th frame'), ('10', 'Every 10th frame'), ('2s', '2 per second'), ('1s', '1 per second'), ('current', 'Only this frame') ]),
				'size': OptionLine('Size', parent, [ (None, 'Original') ])
			}
		return\
		{
			'format': OptionLine('Format', parent, [ ('mp3', 'MP3'), ('m4a', 'M4A (AAC)'), ('wav', 'WAV'), ('flac', 'FLAC') ]),
			'quality': OptionLine('Quality', parent, QUALITY_CHOICES)
		}

	def set_kind(self, kind : str) -> None:
		if kind != self.kind:
			self.kind = kind
			self.pages.setCurrentIndex([ name for name, _ in KINDS ].index(kind))
			self.on_changed()

	def on_changed(self) -> None:
		stored : Dict[str, Any] = { 'kind': self.kind }
		for kind, lines in self.lines.items():
			stored[kind] = { name: line.wanted for name, line in lines.items() }
		self.page.session.config.set('editor', stored)
		self.refresh_locks()
		self.changed.emit()

	def options(self) -> Dict[str, Any]:
		return { name: line.value() for name, line in self.lines[self.kind].items() }

	def fit_video(self, width : int, height : int, fps : float) -> None:
		"""offers only the sizes and frame rates below the video's own, bigger ones add nothing"""
		original = 'Original (%d × %d)' % (width, height) if width else 'Original'
		sizes = [ (None, original) ] + [ (side, '%dp (%d × %d)' % ((side,) + scaled_size(width, height, side)) if width else '%dp' % side) for side in [ 2160, 1440, 1080, 720, 480, 360 ] if not width or side < min(width, height) ]
		for kind in [ 'video', 'images' ]:
			self.lines[kind]['size'].fill(sizes)
		self.lines['animation']['width'].fill([ (None, 'Original (%d px)' % width if width else 'Original') ] + [ (value, '%d px' % value) for value in [ 1280, 960, 800, 640, 480, 320, 240 ] if not width or value < width ])
		rate = 'Original (%s fps)' % format_fps(fps) if fps else 'Original'
		self.lines['video']['fps'].fill([ (None, rate) ] + [ (value, '%d fps' % value) for value in [ 60, 30, 25, 24, 15 ] if not fps or value < fps - 0.5 ])
		self.lines['animation']['fps'].fill([ (None, rate) ] + [ (value, '%d fps' % value) for value in [ 30, 25, 20, 15, 10, 5 ] if not fps or value < fps - 0.5 ])
		self.refresh_locks()

	def refresh_locks(self) -> None:
		video, audio = self.lines['video'], self.lines['audio']
		path = self.page.video_path
		silent = bool(path) and not self.page.streams.get('audio', True)
		picture_only = bool(path) and os.path.splitext(path)[1].lower() == '.gif'
		copying = video['copy'].value() and not picture_only
		video['copy'].lock('A GIF has to be converted' if picture_only else '')
		for name in [ 'format', 'quality', 'size', 'fps' ]:
			video[name].lock('Trim Only keeps the original' if copying else '')
		video['sound'].lock('This video has no sound' if silent else '')
		for name, line in audio.items():
			line.lock('This video has no sound' if silent else 'WAV and FLAC keep the full quality' if name == 'quality' and audio['format'].value() in LOSSLESS_AUDIO else '')


class EditorPage(QWidget):
	# a finished file for the Studio page
	send_to_studio = Signal(str)

	def __init__(self, session : Session, parent : Optional[QWidget] = None) -> None:
		super().__init__(parent)
		self.setObjectName('editorPage')
		self.session = session
		self.video_path = ''
		# what probe_streams found in the video, empty until it has looked
		self.streams : Dict[str, Any] = {}
		self.frame_size = (0, 0)
		self.scan : Optional[VideoScan] = None
		self.old_scans : List[VideoScan] = []
		# the picked file while its copy is being made
		self.converting = ''
		self.exporter = Exporter(self)
		self.exporter.progress.connect(self.on_progress)
		self.exporter.finished.connect(self.on_finished)
		# the last finished output and the settings it was made with
		self.last_output = ''
		self.last_job : Dict[str, Any] = {}
		self.studio_after = False
		# clicks on the page give it the keyboard, so Space and the arrows reach the player and not a text box
		self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)

		layout = QHBoxLayout(self)
		layout.setContentsMargins(16, 12, 16, 16)
		layout.setSpacing(12)
		self.video_card = VideoCard(self)
		self.save_card = SaveCard(self)
		layout.addWidget(self.video_card, 1)
		layout.addWidget(self.save_card)
		self.create_output(self.save_card)
		self.video_card.trim_changed.connect(self.refresh_output)
		self.video_card.position_changed.connect(self.refresh_output)
		self.save_card.changed.connect(self.refresh_output)
		self.save_card.fit_video(0, 0, 0)
		self.refresh_output()

	def create_output(self, card : SaveCard) -> None:
		layout = card.layout()
		column = QVBoxLayout()
		column.setSpacing(8)
		header = card_header('Output', card)
		self.drive_label = DriveLabel(self.output_dir, card)
		header.addWidget(self.drive_label)
		open_button = tool_button(FluentIcon.SHARE, 'Open output folder', card)
		open_button.clicked.connect(self.open_output_dir)
		header.addWidget(open_button)
		column.addLayout(header)
		self.output_dir_edit = LineEdit(card)
		self.output_dir_edit.setText(self.session.config.get('editor_output_dir') or os.path.join(self.session.config.get('output_dir') or os.path.expanduser('~'), 'edited'))
		self.output_dir_edit.setPlaceholderText('Output folder')
		self.output_dir_edit.editingFinished.connect(lambda: self.session.config.set('editor_output_dir', self.output_dir_edit.text().strip()))
		output_box, self.drive_bar = with_drive_bar(self.output_dir_edit, self.output_dir, card)
		self.output_dir_edit.textChanged.connect(lambda _: (self.drive_bar.refresh(), self.drive_label.refresh()))
		add_edit_button(self.output_dir_edit, FluentIcon.FOLDER, 'Choose output folder').clicked.connect(self.browse_output_dir)
		column.addWidget(output_box)
		self.name_edit = LineEdit(card)
		self.name_edit.setClearButtonEnabled(True)
		self.name_edit.textChanged.connect(lambda _: self.refresh_output())
		column.addWidget(self.name_edit)
		self.save_button = PrimaryPushButton(FluentIcon.SAVE, 'Save Video', card)
		self.save_button.setFixedHeight(38)
		self.save_button.clicked.connect(self.on_save_clicked)
		column.addWidget(self.save_button)
		self.studio_button = PushButton(FluentIcon.PHOTO, 'Send to Studio', card)
		self.studio_button.installEventFilter(DisabledToolTipFilter(self.studio_button))
		self.studio_button.clicked.connect(self.on_studio_clicked)
		column.addWidget(self.studio_button)

		# the bar keeps its room while hidden, so nothing moves when a save starts
		bars = QWidget(card)
		bars.setFixedHeight(MAIN_BAR_HEIGHT)
		bars_layout = QVBoxLayout(bars)
		bars_layout.setContentsMargins(0, 0, 0, 0)
		self.progress_bar = ProgressBar(bars)
		self.progress_bar.setRange(0, 1000)
		self.busy_bar = IndeterminateProgressBar(bars, start = False)
		for bar in [ self.progress_bar, self.busy_bar ]:
			bar.setFixedHeight(MAIN_BAR_HEIGHT)
			bar.hide()
			bars_layout.addWidget(bar)
		column.addWidget(bars)
		row = QHBoxLayout()
		row.setSpacing(6)
		self.status_label = StatusLabel('', card)
		elastic(self.status_label)
		self.status_label.installEventFilter(ToolTipFilter(self.status_label))
		row.addWidget(self.status_label.done_icon)
		row.addWidget(self.status_label, 1)
		self.time_label = CaptionLabel('', card)
		self.time_label.setTextColor(*GRAY)
		row.addWidget(self.time_label)
		self.play_output_button = tool_button(FluentIcon.VIEW, 'Open the saved file', card)
		self.play_output_button.clicked.connect(lambda: StudioPage.open_path(self.last_output))
		self.show_output_button = tool_button(FluentIcon.FOLDER, 'Show it in Explorer', card)
		self.show_output_button.clicked.connect(lambda: show_in_folder(self.last_output))
		row.addWidget(self.play_output_button)
		row.addWidget(self.show_output_button)
		column.addLayout(row)
		layout.addLayout(column)

	# the video

	def browse(self) -> None:
		config = self.session.config
		folders = [ config.get('last_editor_folder'), config.get('target_folder'), config.get('last_target_folder') ]
		folder = next((path for path in folders if path and os.path.isdir(path)), os.path.expanduser('~'))
		path, _ = QFileDialog.getOpenFileName(self, 'Choose a video', folder, VIDEO_FILTER)
		if path:
			self.set_video(os.path.normpath(path))

	def set_video(self, path : str) -> None:
		self.converting = ''
		if path and is_animated_webp(path):
			# ffmpeg cannot read an animated webp, its video copy can be edited
			self.converting = path
			self.session.convert_files([ path ], lambda paths: self.on_converted(path, paths[0]))
			return
		if path and media_kind(path) != 'video' and os.path.splitext(path)[1].lower() not in FLASH_EXTENSIONS:
			self.session.notify.emit('warning', 'Not a video', 'Choose a video or a GIF.')
			return
		self.use_video(path, path)

	def on_converted(self, path : str, usable : str) -> None:
		if self.converting != path:
			return
		self.converting = ''
		if media_kind(usable) == 'video':
			self.use_video(usable, path)
		else:
			self.session.notify.emit('error', 'Could not open the video', '%s could not be read.' % os.path.basename(path))

	def use_video(self, path : str, picked : str) -> None:
		if self.scan:
			self.scan.cancelled = True
			self.scan = None
		self.video_path = path
		self.streams = {}
		loaded = self.video_card.load(path)
		if path and not loaded:
			self.video_path = ''
			self.session.notify.emit('error', 'Could not open the video', '%s holds no picture that can be read.' % os.path.basename(path))
		reader = self.video_card.reader
		pixmap = self.video_card.preview.pixmap
		self.frame_size = (pixmap.width(), pixmap.height()) if reader else (0, 0)
		self.save_card.fit_video(self.frame_size[0], self.frame_size[1], reader.fps if reader else 0)
		# a typed name belongs to the old video
		self.name_edit.clear()
		if reader:
			self.session.config.set('last_editor_folder', os.path.dirname(picked))
			self.start_scan(path)
		self.refresh_output()

	def start_scan(self, path : str) -> None:
		scan = VideoScan(path, self)
		scan.streams_found.connect(lambda streams: self.on_streams_found(scan, streams))
		scan.picture_found.connect(lambda index, frame: self.video_card.timeline.set_picture(index, to_pixmap(frame)) if scan is self.scan else None)
		scan.finished.connect(lambda: self.old_scans.remove(scan))
		# kept until it ends, also when another video takes its place
		self.old_scans.append(scan)
		self.scan = scan
		scan.start()

	def on_streams_found(self, scan : VideoScan, streams : Dict[str, Any]) -> None:
		if scan is self.scan:
			self.streams = streams
			self.save_card.refresh_locks()
			self.refresh_output()

	# saving

	def output_dir(self) -> str:
		return self.output_dir_edit.text().strip()

	def open_output_dir(self) -> None:
		try:
			StudioPage.open_folder(self.output_dir())
		except OSError as error:
			self.session.notify.emit('error', 'Could not open the folder', error.strerror or str(error))

	def browse_output_dir(self) -> None:
		path = QFileDialog.getExistingDirectory(self, 'Choose output folder', self.output_dir())
		if path:
			self.output_dir_edit.setText(os.path.normpath(path))
			self.session.config.set('editor_output_dir', os.path.normpath(path))

	def current_job(self) -> Dict[str, Any]:
		card, timeline = self.video_card, self.video_card.timeline
		options = self.save_card.options()
		if self.save_card.kind == 'video':
			# a gif has to be converted, the switch is grayed out then
			options['copy'] = options.get('copy') and self.save_card.lines['video']['copy'].control.isEnabled()
		job = { 'path': self.video_path, 'kind': self.save_card.kind, 'options': options, 'start': timeline.start, 'end': timeline.end, 'frames': timeline.frames, 'fps': card.reader.fps, 'width': self.frame_size[0], 'height': self.frame_size[1], 'hdr': bool(self.streams.get('hdr')) }
		if job.get('kind') == 'images' and options.get('every') == 'current':
			job['current'] = timeline.position
		return job

	def refresh_output(self) -> None:
		running = self.exporter.is_running()
		kind = self.save_card.kind
		options = self.save_card.options()
		loaded = bool(self.video_path) and self.video_card.reader is not None
		silent = loaded and kind == 'audio' and not self.streams.get('audio', True)
		job = self.current_job() if loaded else {}
		text = { 'video': 'Save Video', 'animation': 'Save %s' % ('GIF' if options.get('format') == 'gif' else 'WebP'), 'audio': 'Save Audio' }.get(kind)
		if kind == 'images':
			count = image_count(job, options.get('every')) if loaded else 0
			text = 'Save (%d) Image%s' % (count, '' if count == 1 else 's') if loaded else 'Save Images'
		self.save_button.setText('Stop' if running else text)
		self.save_button.setIcon(FluentIcon.CLOSE if running else FluentIcon.SAVE)
		# the streams say whether the colors need converting, they are known a moment after the video opens
		ready = loaded and bool(self.streams) and not silent
		self.save_button.setEnabled(running or ready)
		one_file = kind in [ 'video', 'animation' ] or kind == 'images' and options.get('every') == 'current'
		self.studio_button.setEnabled(ready and one_file and not running)
		self.studio_button.setToolTip('Save this and open it as the target on the Studio page' if one_file else 'Studio takes one video, animation or picture as its target' if kind == 'images' else 'Studio takes a video or a picture as its target')
		self.name_edit.setPlaceholderText(automatic_name(job) + (output_extension(job) or os.sep) if loaded else 'File name (automatic)')
		made = bool(self.last_output) and os.path.exists(self.last_output)
		self.play_output_button.setEnabled(made)
		self.show_output_button.setEnabled(made)

	def on_save_clicked(self) -> None:
		if self.exporter.is_running():
			self.exporter.stop()
		else:
			self.save(False)

	def on_studio_clicked(self) -> None:
		# just saved with these settings: that file goes over, without making it again
		if self.last_job == self.current_job() and os.path.isfile(self.last_output) and not self.name_edit.text().strip():
			self.send_to_studio.emit(self.last_output)
		else:
			self.save(True)

	def save(self, studio_after : bool) -> None:
		folder = self.output_dir()
		if not folder:
			self.session.notify.emit('warning', 'No output folder', 'Choose where to save first.')
			return
		if not os.path.isfile(self.video_path):
			self.session.notify.emit('error', 'The video is gone', '%s was moved or deleted.' % os.path.basename(self.video_path))
			return
		self.video_card.pause()
		job = self.current_job()
		self.studio_after = studio_after
		output = output_path(job, os.path.abspath(folder), self.name_edit.text().strip())
		self.set_status('Saving %s…' % os.path.basename(output))
		self.time_label.setText('')
		self.exporter.start(job, output)
		self.refresh_output()

	def set_status(self, text : str, done : bool = False, tip : str = '') -> None:
		self.status_label.setText(text, done = done)
		self.status_label.setToolTip(tip or text)

	def on_progress(self, ratio : float) -> None:
		self.busy_bar.setVisible(ratio < 0)
		self.progress_bar.setVisible(ratio >= 0)
		if ratio < 0:
			self.busy_bar.start()
			return
		self.busy_bar.stop()
		self.progress_bar.setValue(int(ratio * 1000))
		self.time_label.setText('%d%%' % int(ratio * 100))

	def on_finished(self, output : str, error : str) -> None:
		self.busy_bar.stop()
		self.busy_bar.hide()
		self.progress_bar.hide()
		self.time_label.setText('')
		if output:
			self.last_output = output
			self.last_job = self.exporter.job
			if os.path.isdir(output):
				detail = '(%d) images' % len(os.listdir(output))
			else:
				detail = format_file_size(os.path.getsize(output))
			self.set_status('%s  ·  %s' % (detail, os.path.basename(output)), done = True, tip = output)
			self.time_label.setText('Total %s' % format_seconds(self.exporter.elapsed()))
		elif error:
			self.set_status('Not saved: %s' % error)
			self.session.notify.emit('error', 'Not saved', error)
		else:
			self.set_status('Stopped, nothing was saved')
		send, self.studio_after = self.studio_after and bool(output), False
		self.refresh_output()
		if send:
			self.send_to_studio.emit(output)

	# the window

	def keyPressEvent(self, event) -> None:
		card = self.video_card
		action = { Qt.Key.Key_Space: card.toggle_play, Qt.Key.Key_Left: lambda: card.step(-1), Qt.Key.Key_Right: lambda: card.step(1), Qt.Key.Key_I: card.set_start, Qt.Key.Key_O: card.set_end }.get(event.key())
		if action and card.reader and not event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier:
			action()
		else:
			super().keyPressEvent(event)

	def hideEvent(self, event) -> None:
		super().hideEvent(event)
		self.video_card.pause()

	def shutdown(self) -> None:
		self.exporter.stop(wait = True)
		self.video_card.stop_player()
		for scan in list(self.old_scans):
			scan.cancelled = True
			scan.wait(5000)
