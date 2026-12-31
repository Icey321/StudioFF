"""the Video Editor page: cut, join, crop and turn videos and images and save them as a video, an animation, pictures or sound, all with ffmpeg"""
import math
import os
import re
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import cv2
import numpy
from PySide6.QtCore import QElapsedTimer, QEvent, QPointF, QRectF, QSize, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPen, QPixmap, QTransform
from PySide6.QtWidgets import QBoxLayout, QFileDialog, QGridLayout, QHBoxLayout, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget
from qfluentwidgets import Action, BodyLabel, CaptionLabel, ComboBox, FluentIcon, IconWidget, IndeterminateProgressBar, LineEdit, PrimaryPushButton, ProgressBar, PushButton, RoundMenu, SegmentedWidget, SimpleCardWidget, SingleDirectionScrollArea, Slider, SwitchButton, ToolTipFilter, isDarkTheme, themeColor

from ffstudio.media import AUDIO_EXTENSIONS, VIDEO_EXTENSIONS, VideoReader, format_length, format_seconds, is_animated_webp, media_kind, needs_conversion, to_pixmap, usable_path
from ffstudio.pages.studio import EdgeGrip, StudioPage, card_header, elastic, put_back_in_place, tool_button
from ffstudio.platforms import drive_is_off, show_in_folder
from ffstudio.session import Session
from ffstudio.video_clips import SHAPES, CutList, PictureEdit
from ffstudio.video_export import COLOR_MATRICES, EFFECTS, LOSSLESS_AUDIO, PICTURE, SIDE, SOUND, SUBTITLES, Exporter, automatic_name, can_copy, canvas_size, clip_seconds, color_values, framed_size, has_sound, image_count, is_drawn_on, is_edited, item_opacity, output_extension, output_path, output_time, probe_streams, scaled_size, total_seconds, zoom_at
from ffstudio.video_images import RUN_LENGTH, STILL_EXTENSIONS, RunReader, StillReader, clear_images, find_runs, is_image, list_run, natural_key, prepare_image, run_ends, run_pattern
from ffstudio.video_text import COLORS, LARGEST, LOGO_EXTENSIONS, SMALLEST, SUBTITLE_FORMATS, Item, item_rect, paint_item, paint_names, paint_subtitle, read_subtitles
from ffstudio.widgets import MAIN_BAR_HEIGHT, CollapsibleCard, DisabledToolTipFilter, DriveLabel, PreviewView, SkipIcon, StatusLabel, add_edit_button, guard_wheel, with_drive_bar

GRAY = ('#707070', '#9a9a9a')
KINDS = [ ('video', 'Video'), ('animation', 'Animation'), ('images', 'Images'), ('audio', 'Audio') ]
QUALITY_CHOICES = [ ('high', 'High'), ('medium', 'Medium'), ('small', 'Small File') ]
SIDE_WIDTH = 400
CONTROL_WIDTH = 200
# files the browse window offers, ffmpeg reads flash video as it is
VIDEO_FILTER = 'Videos, GIFs and images (*.mp4 *.mov *.mkv *.avi *.webm *.m4v *.wmv *.mpg *.mpeg *.mxf *.flv *.f4v *.gif %s);;All files (*)' % ' '.join('*' + ext for ext in sorted(STILL_EXTENSIONS))
FLASH_EXTENSIONS = [ '.flv', '.f4v' ]
# every kept part is one more file for ffmpeg to open, which takes memory, and a command on windows has a longest length
MAX_PARTS = 40
STILL_SECONDS = 3.0
# the frame rate of images when there is no video to go by, and of numbered frames until another is picked
STILL_RATE = 30.0
RUN_RATE = 25.0
RUN_RATES = [ 10.0, 12.0, 15.0, 24000 / 1001, 24.0, 25.0, 30000 / 1001, 30.0, 50.0, 60000 / 1001, 60.0 ]


class Original:
	"""the video shown beside a clip, such as the one a face was swapped in"""

	def __init__(self, path : str, reader : VideoReader, frame) -> None:
		self.path = path
		self.reader = reader
		self.height, self.width = frame.shape[:2]
		self.streams = probe_streams(path)
		# where in it the clip starts, in seconds, for a result made from the middle of a video
		self.start = 0.0

	def frame_at(self, seconds : float, playing : bool):
		"""its picture at the clip's moment, the last one when it is over"""
		index = min(max(0, round((seconds + self.start) * self.reader.fps)), self.reader.frame_count - 1)
		return self.reader.follow(index) if playing else self.reader.read(index)


class Clip:
	"""one video or image on the page: its file, what is kept of it and how its picture is changed"""

	def __init__(self, path : str, reader, frame, fps : float, frames : int) -> None:
		self.path = path
		# the file that was opened, path is a copy of it when it had to be converted
		self.source = path
		self.reader = reader
		self.fps = fps
		self.frames = frames
		self.height, self.width = frame.shape[:2]
		# an image shows for these seconds and may be slowly zoomed, file is the copy of it that is read. '' for a video
		self.file = ''
		self.seconds = STILL_SECONDS
		self.zoom = 'off'
		# the numbered images it is one of or, without a file, is made of, and the sound for those
		self.run : List[str] = []
		self.sound_path = ''
		# the original beside it, and how, which is the page's and the same for every clip
		self.side : Optional[Original] = None
		self.side_look : Dict[str, Any] = dict(SIDE)
		self.cuts = CutList(self.frames)
		self.edit = PictureEdit()
		# speed, steady, volume and the look of the picture, see EFFECTS
		self.effects = dict(EFFECTS)
		# its subtitle file and what is in it as (start, end, text) in seconds
		self.subtitles = ''
		self.cues : List[Tuple[float, float, str]] = []
		self.position = 0
		self.pictures : Dict[int, QPixmap] = {}
		# how many pictures there will be, spread evenly over the clip
		self.picture_count = 1
		# what probe_streams found, empty until it has looked
		self.streams : Dict[str, Any] = {}
		# its sound, subtitles and original from last time that are on a drive that is not connected, work() keeps them
		self.away : Dict[str, Any] = {}

	def is_still(self) -> bool:
		return bool(self.file)

	def is_run(self) -> bool:
		return bool(self.run) and not self.file

	def is_silent(self) -> bool:
		if self.side and self.side_look.get('sound') == 'original':
			return not self.side.streams.get('audio')
		return self.streams.get('audio') is False and not self.sound_path

	def set_length(self, seconds : float, fps : float) -> None:
		"""how long an image shows, in frames of the video it is put into"""
		frames = max(1, round(seconds * fps))
		if (fps, frames) != (self.fps, self.frames):
			self.position = min(frames - 1, round(self.position * frames / self.frames))
			self.seconds, self.fps, self.frames = seconds, fps, frames
			self.cuts = CutList(frames)

	def job(self) -> Dict[str, Any]:
		job = self.own_job()
		if self.is_still():
			job.update({ 'still': True, 'file': self.file, 'zoom': self.zoom })
		elif self.is_run():
			job['sequence'] = run_pattern(self.run)
			if self.sound_path:
				job.update({ 'sound_file': self.sound_path, 'audio': True })
		if self.side:
			side = self.side
			job['side'] = dict(self.side_look, path = side.path, fps = side.reader.fps, frames = side.reader.frame_count, width = side.width, height = side.height, hdr = bool(side.streams.get('hdr')), unmarked = bool(side.streams.get('unmarked')), start = side.start)
			if self.side_look.get('sound') == 'original':
				job.update({ 'sound_file': side.path, 'sound_start': side.start, 'audio': bool(side.streams.get('audio')) })
		return job

	def work(self) -> Dict[str, Any]:
		"""all that is needed to open it again the way it is, see restore()"""
		work =\
		{
			'kind': 'still' if self.is_still() else 'run' if self.is_run() else 'video',
			'path': self.source,
			'run': run_ends(self.run) if self.run else [],
			'frames': self.frames,
			'fps': self.fps,
			'seconds': self.seconds,
			'zoom': self.zoom,
			'sound_path': self.sound_path,
			'side': { 'path': self.side.path, 'start': self.side.start } if self.side else None,
			'marks': list(self.cuts.marks),
			'kept': list(self.cuts.kept),
			'closed': sorted(self.cuts.closed),
			'edit': { name: getattr(self.edit, name) for name in [ 'rotate', 'flip_h', 'flip_v', 'shape', 'box' ] },
			'effects': dict(self.effects),
			'subtitles': self.subtitles,
			'position': self.position
		}
		# another one chosen since comes first
		work.update({ name: value for name, value in self.away.items() if not work.get(name) })
		return work

	def restore(self, work : Dict[str, Any], away : Set[str]) -> List[str]:
		"""puts back what work() kept, and returns the files that are gone. away are the files whose drive is not connected"""
		gone = []
		self.away = { name: work.get(name) for name in [ 'sound_path', 'subtitles' ] if work.get(name) in away }
		if work.get('side') and work.get('side').get('path') in away:
			self.away['side'] = work.get('side')
		self.seconds, self.zoom = work.get('seconds'), work.get('zoom')
		if self.is_run():
			self.fps = work.get('fps')
		for name, value in work.get('edit').items():
			setattr(self.edit, name, tuple(value) if name == 'box' and value else value)
		self.effects.update({ name: value for name, value in work.get('effects').items() if name in EFFECTS })
		if work.get('sound_path'):
			if os.path.isfile(work.get('sound_path')):
				self.sound_path = work.get('sound_path')
			else:
				gone.append(work.get('sound_path'))
		if work.get('subtitles'):
			self.cues = read_subtitles(work.get('subtitles')) if os.path.isfile(work.get('subtitles')) else []
			if self.cues:
				self.subtitles = work.get('subtitles')
			else:
				gone.append(work.get('subtitles'))
		if work.get('side'):
			path = work.get('side').get('path')
			opened = open_video(path) if os.path.isfile(path) else None
			if opened:
				self.side = Original(path, *opened)
				self.side.start = work.get('side').get('start')
			else:
				gone.append(path)
		# a file that was made again with another length starts whole
		if not self.is_still() and work.get('frames') == self.frames:
			self.cuts.marks, self.cuts.kept = list(work.get('marks')), list(work.get('kept'))
			self.cuts.closed = set(work.get('closed') or [])
		return gone

	def own_job(self) -> Dict[str, Any]:
		return dict({ 'path': self.path, 'parts': self.cuts.ranges(), 'frames': self.frames, 'fps': self.fps, 'width': self.width, 'height': self.height, 'hdr': bool(self.streams.get('hdr')), 'unmarked': bool(self.streams.get('unmarked')), 'audio': self.streams.get('audio', True) }, **self.edit.job(self.width, self.height), **self.effects, cues = self.cues)


def open_video(path : str) -> Optional[tuple]:
	"""its reader and first frame"""
	reader = VideoReader(path)
	frame = reader.read(0)
	if frame is None or reader.frame_count < 1 or reader.fps <= 0:
		reader.release()
		return None
	return reader, frame


def open_clip(path : str) -> Optional[Clip]:
	opened = open_video(path)
	return Clip(path, *opened, opened[0].fps, opened[0].frame_count) if opened else None


def open_still(path : str, file : str, run : List[str]) -> Optional[Clip]:
	reader = StillReader(file)
	frame = reader.read(0)
	if frame is None:
		return None
	clip = Clip(path, reader, frame, STILL_RATE, round(STILL_SECONDS * STILL_RATE))
	clip.file, clip.run = file, run
	clip.streams = { 'audio': False, 'hdr': False }
	return clip


def open_run(run : List[str], fps : float) -> Optional[Clip]:
	reader = RunReader(run)
	frame = reader.read(0)
	if frame is None:
		return None
	clip = Clip(run[0], reader, frame, fps, len(run))
	clip.run = run
	clip.streams = { 'audio': False, 'hdr': False }
	return clip


def zoom_frame(frame, zoom : float):
	"""the frame larger around its middle, at the same size"""
	if zoom <= 1.0001:
		return frame
	height, width = frame.shape[:2]
	return cv2.warpAffine(frame, numpy.float32([ [ zoom, 0, (1 - zoom) * width / 2 ], [ 0, zoom, (1 - zoom) * height / 2 ] ]), (width, height), flags = cv2.INTER_LINEAR, borderMode = cv2.BORDER_REPLICATE)


def fit_frame(frame, width : int, height : int):
	"""the frame at this size, with black bars when it has another shape"""
	own_height, own_width = frame.shape[:2]
	scale = min(width / own_width, height / own_height)
	inner = (width, height) if abs(own_width / own_height - width / height) * height <= 3 else (max(1, round(own_width * scale)), max(1, round(own_height * scale)))
	if inner != (own_width, own_height):
		frame = cv2.resize(frame, inner, interpolation = cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR)
	left, top = (width - inner[0]) // 2, (height - inner[1]) // 2
	return cv2.copyMakeBorder(frame, top, height - inner[1] - top, left, width - inner[0] - left, cv2.BORDER_CONSTANT) if left or top else frame


def color_weights(name : str):
	"""how much blue, green and red count for the brightness"""
	red, blue = COLOR_MATRICES[name]
	return numpy.array([ blue, 1 - red - blue, red ])


def decode_matrix(name : str):
	"""turns brightness and the two color differences into blue, green and red"""
	blue, green, red = color_weights(name)
	return numpy.array([ [ 1, 2 * (1 - blue), 0 ], [ 1, -2 * blue * (1 - blue) / green, -2 * red * (1 - red) / green ], [ 1, 0, 2 * (1 - red) ] ])


def true_colors(frame, streams : Dict[str, Any]):
	"""a frame from cv2 in the video's own colors. cv2 reads every video as bt601, most hd ones are bt709"""
	name = streams.get('matrix', 'bt601')
	if name == 'bt601':
		return frame
	return cv2.transform(frame, (decode_matrix(name) @ numpy.linalg.inv(decode_matrix('bt601'))).astype(numpy.float32))


def color_frame(frame, clip : Clip):
	"""the frame with its colors changed the way ffmpeg's eq filter does it, which works on brightness and color apart"""
	brightness, contrast, saturation = color_values(clip.effects)
	if (brightness, contrast, saturation) == (0, 1, 1):
		return frame
	matrix = numpy.eye(3, dtype = numpy.float32) * saturation + (contrast - saturation) * color_weights(clip.streams.get('matrix', 'bt601')).astype(numpy.float32)
	# video keeps black at 16 and white at 235 of 255
	shift = (contrast * (16 / 255 - 0.5) + 0.5 + brightness - 16 / 255) * 255 * 255 / 219
	return cv2.transform(frame, numpy.hstack([ matrix, numpy.full((3, 1), shift, numpy.float32) ]))


def turn_frame(frame, edit : PictureEdit):
	"""the frame as the edit turns and flips it"""
	code = { 90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE }.get(edit.rotate)
	if code is not None:
		frame = cv2.rotate(frame, code)
	if edit.flip_h or edit.flip_v:
		frame = cv2.flip(frame, -1 if edit.flip_h and edit.flip_v else 1 if edit.flip_h else 0)
	return frame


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
	# a narrow video has room for more of them
	MOST_PICTURES = 36
	# enough for the tallest strip
	HEIGHT = 320

	def __init__(self, clip : Clip, parent : QWidget) -> None:
		super().__init__(parent)
		self.path = clip.path
		self.clip = clip
		self.cancelled = False
		self.count = min(self.MOST_PICTURES, max(self.PICTURES, math.ceil(1000 * clip.height / clip.width / TrimTimeline.PICTURE_HEIGHT)))
		clip.picture_count = self.count

	def run(self) -> None:
		streams = {}
		if self.clip.is_run():
			reader = RunReader(self.clip.run)
		else:
			streams = probe_streams(self.path)
			self.streams_found.emit(streams)
			reader = VideoReader(self.path)
		for index in range(self.count):
			if self.cancelled:
				break
			frame = reader.read(int(reader.frame_count * (index + 0.5) / self.count))
			if frame is not None:
				height, width = frame.shape[:2]
				if height > self.HEIGHT:
					frame = cv2.resize(frame, (max(1, round(width * self.HEIGHT / height)), self.HEIGHT), interpolation = cv2.INTER_AREA)
				self.picture_found.emit(index, true_colors(frame, streams))
		reader.release()


class TrimTimeline(QWidget):
	"""the clip as a strip of pictures under a ruler with its times, its kept parts framed, the cut out ones striped, and the
	playhead over it

	the part the playhead is in is the one the buttons work on, a click on a part moves the playhead there. once something is cut
	out, a part can be dragged against its neighbor to close the gap between them"""
	seeked = Signal(int)
	trimmed = Signal()
	# the first frame after the split
	split_removed = Signal(int)
	# the strip's own height and how tall it can be dragged
	PICTURE_HEIGHT = 58
	TALLEST = 320
	MARGIN = 14
	GRIP = 12
	RULER_HEIGHT = 26
	# seconds between two times on the ruler and how many small marks are between them, the first that leaves enough room is used
	STEPS = [ (0.1, 2), (0.2, 4), (0.5, 5), (1, 5), (2, 4), (5, 5), (10, 5), (15, 3), (30, 3), (60, 6), (120, 4), (300, 5), (600, 5), (900, 3), (1800, 6), (3600, 6), (7200, 4) ]
	LABEL_ROOM = 70

	def __init__(self, parent : QWidget) -> None:
		super().__init__(parent)
		# a tall strip gives way when the window gets too low for it
		self.setMinimumHeight(self.RULER_HEIGHT + self.PICTURE_HEIGHT + 8)
		self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
		self.picture_height = self.PICTURE_HEIGHT
		self.set_picture_height(self.PICTURE_HEIGHT)
		# the pictures at the strip's size, and what they were made for
		self.strip = QPixmap()
		self.strip_key : Any = None
		self.setMouseTracking(True)
		self.clip : Optional[Clip] = None
		# the number of the mark the mouse drags or is over, 'seek' for the playhead, 'piece' for a part, None for nothing
		self.dragging : Any = None
		self.hovered : Any = None
		# where a part was pressed, then the gap it is dragged over, how many of its frames that hides, and how many
		# frames everything moved to the right
		self.pressed_x = 0.0
		self.gap : Optional[Tuple[int, int]] = None
		self.gap_hidden = 0.0
		self.gap_shift = 0.0

	def load(self, clip : Optional[Clip]) -> None:
		self.clip = clip
		self.dragging = self.hovered = self.gap = None
		self.gap_shift = 0.0
		self.update()

	def set_picture_height(self, height : int) -> None:
		self.picture_height = min(self.TALLEST, max(self.PICTURE_HEIGHT, height))
		self.setMaximumHeight(self.sizeHint().height())
		self.updateGeometry()

	def sizeHint(self) -> QSize:
		return QSize(200, self.RULER_HEIGHT + self.picture_height + 8)

	def strip_rect(self) -> QRectF:
		return QRectF(self.MARGIN, self.RULER_HEIGHT, max(1, self.width() - 2 * self.MARGIN), max(1, self.height() - self.RULER_HEIGHT - 8))

	def strip_pixmap(self, rect : QRectF) -> QPixmap:
		"""the pictures beside each other in their full height, as many as fit. a taller strip has fewer and larger ones"""
		pictures, count = self.clip.pictures, self.clip.picture_count
		ratio = self.devicePixelRatioF()
		width, height = max(1, round(rect.width() * ratio)), max(1, round(rect.height() * ratio))
		key = (self.clip, len(pictures), width, height)
		if key != self.strip_key:
			self.strip_key = key
			self.strip = QPixmap(width, height)
			self.strip.fill(Qt.GlobalColor.transparent)
			first = pictures[min(pictures)]
			# rounded up, so a little is cut at the sides and never at the top or bottom
			cells = math.ceil(width / (height * first.width() / first.height()))
			scaled : Dict[int, QPixmap] = {}
			painter = QPainter(self.strip)
			for cell in range(cells):
				wanted = int((cell + 0.5) * count / cells)
				index = min(pictures, key = lambda number: abs(number - wanted))
				if index not in scaled:
					scaled[index] = pictures[index].scaledToHeight(height, Qt.TransformationMode.SmoothTransformation)
				left, right = round(cell * width / cells), round((cell + 1) * width / cells)
				picture = scaled[index]
				painter.drawPixmap(left, 0, picture, max(0, (picture.width() - (right - left)) // 2), 0, right - left, height)
			painter.end()
			self.strip.setDevicePixelRatio(ratio)
		return self.strip

	def frame_width(self) -> float:
		return self.strip_rect().width() / max(1, self.clip.frames)

	def hidden(self) -> List[Tuple[float, float]]:
		"""the frames that take no room: those of closed gaps, and of the gap a part is dragged over as many as it covers"""
		hidden : List[Tuple[float, float]] = [ gap for gap in self.clip.cuts.closed_gaps() if gap != self.gap ]
		if self.gap:
			hidden.append((self.gap[1] - self.gap_hidden, self.gap[1]))
		return sorted(hidden)

	def x_of(self, frame : float) -> float:
		shown = frame - sum(min(frame, end) - start for start, end in self.hidden() if start < frame)
		return self.strip_rect().left() + self.frame_width() * (shown + self.gap_shift)

	def frame_at(self, x : float) -> int:
		frame = (x - self.strip_rect().left()) / self.frame_width()
		for start, end in self.hidden():
			if frame >= start:
				frame += end - start
		return min(self.clip.frames, max(0, round(frame)))

	def gap_beside(self, frame : int, before : bool, closed : bool) -> Optional[Tuple[int, int]]:
		"""the nearest open or closed gap on one side of a frame"""
		cuts = self.clip.cuts
		gaps = [ gap for gap in cuts.gaps() if (gap in cuts.closed_gaps()) == closed and (gap[1] <= frame if before else gap[0] > frame) ]
		return (gaps[-1] if before else gaps[0]) if gaps else None

	def seam_at(self, x : float, y : float) -> Optional[Tuple[int, int]]:
		"""the closed gap whose line is there"""
		if not self.clip or y < self.RULER_HEIGHT - 2:
			return None
		return next((gap for gap in self.clip.cuts.closed_gaps() if abs(self.x_of(gap[0]) - x) <= 6), None)

	def shown_marks(self) -> List[int]:
		"""the numbers of the marks that can be dragged, a closed gap has none"""
		cuts = self.clip.cuts
		hidden = { mark for gap in cuts.closed_gaps() for mark in gap }
		return [ index for index, mark in enumerate(cuts.marks) if mark not in hidden ]

	def grip_rect(self, index : int) -> QRectF:
		"""where a mark is caught: beside the kept part it belongs to, or a thin line between two kept parts"""
		rect = self.strip_rect()
		x = self.x_of(self.clip.cuts.marks[index])
		kept = self.clip.cuts.kept
		before, after = index > 0 and kept[index - 1], index < len(kept) and kept[index]
		if before and after:
			return QRectF(x - 2.5, rect.top() - 1.5, 5, rect.height() + 3)
		return QRectF(x - self.GRIP if after else x, rect.top() - 1.5, self.GRIP, rect.height() + 3)

	def ruler_marks(self) -> List[Tuple[float, str]]:
		"""where the ruler's marks are, and the time of the large ones"""
		cuts = self.clip.cuts
		# with a gap closed the times are those of the finished video, from its first frame to its last
		joined = bool(cuts.closed_gaps())
		first = cuts.marks[0] if joined else 0
		seconds = (cuts.shown_frame(cuts.marks[-1]) if joined else self.clip.frames) / self.clip.fps
		width = self.frame_width() * seconds * self.clip.fps
		step, parts = next((choice for choice in self.STEPS if width * choice[0] / seconds >= self.LABEL_ROOM), self.STEPS[-1])
		marks = []
		for number in range(int(seconds * parts / step + 0.001) + 1):
			moment = number * step / parts
			text = '' if number % parts else format_length(moment) if step >= 1 else format_position(moment)[:-1]
			marks.append((self.strip_rect().left() + self.frame_width() * (first + moment * self.clip.fps), text))
		return marks

	def part_at(self, x : float, y : float) -> Any:
		if not self.clip:
			return None
		# the ruler only moves the playhead, and an image has no part to cut
		if y < self.RULER_HEIGHT - 2 or self.clip.is_still():
			return 'seek'
		grips = [ (abs(self.grip_rect(index).center().x() - x), index) for index in self.shown_marks() if self.grip_rect(index).adjusted(-2, 0, 2, 0).left() <= x <= self.grip_rect(index).adjusted(-2, 0, 2, 0).right() ]
		if grips:
			return min(grips)[1]
		cuts = self.clip.cuts
		index = cuts.piece_at(self.frame_at(x))
		return 'piece' if index >= 0 and cuts.kept[index] and cuts.gaps() else 'seek'

	def drag_piece(self, x : float) -> None:
		"""moves a part over the gap on that side, or away from the one closed before it"""
		moved = x - self.pressed_x
		if self.gap is None and abs(moved) <= 8:
			return
		self.gap, self.gap_hidden, self.gap_shift = None, 0.0, 0.0
		frame, frames = self.frame_at(self.pressed_x), abs(moved) / self.frame_width()
		gap = self.gap_beside(frame, moved < 0, False)
		if gap:
			self.gap_hidden = min(frames, gap[1] - gap[0])
			self.gap_shift = self.gap_hidden if moved > 0 else 0.0
		elif moved > 0:
			gap = self.gap_beside(frame, True, True)
			if gap:
				self.gap_hidden = max(0.0, gap[1] - gap[0] - frames)
		self.gap = gap
		self.setCursor(Qt.CursorShape.ClosedHandCursor)
		self.update()

	def drop_piece(self, x : float) -> None:
		gap, hidden = self.gap, self.gap_hidden
		self.gap, self.gap_shift = None, 0.0
		if not gap:
			# a click, or a part with no gap on that side
			if abs(x - self.pressed_x) <= 8:
				self.seeked.emit(min(self.frame_at(x), self.clip.frames - 1))
			return
		cuts = self.clip.cuts
		# a third of the gap is enough, or a hand's width of a long one
		enough = min((gap[1] - gap[0]) / 3, 40 / self.frame_width())
		if gap not in cuts.closed_gaps():
			if hidden >= enough:
				self.close_gap(gap)
		elif gap[1] - gap[0] - hidden >= enough:
			self.open_gap(gap)

	def close_gap(self, gap : Tuple[int, int]) -> None:
		self.clip.cuts.close_gap(gap)
		if gap[0] <= self.clip.position < gap[1]:
			self.seeked.emit(gap[1])
		self.trimmed.emit()

	def open_gap(self, gap : Tuple[int, int]) -> None:
		self.clip.cuts.open_gap(gap)
		self.trimmed.emit()

	def drag_to(self, x : float) -> None:
		cuts = self.clip.cuts
		if self.dragging == 'piece':
			self.drag_piece(x)
			return
		if self.dragging == 'seek':
			self.seeked.emit(min(self.frame_at(x), self.clip.frames - 1))
			return
		index = self.dragging
		cuts.move_mark(index, self.frame_at(x))
		# the picture shows the first kept frame at a start and the last kept one at an end
		starts = index < len(cuts.kept) and cuts.kept[index]
		self.update()
		self.seeked.emit(cuts.marks[index] if starts else cuts.marks[index] - 1)
		self.trimmed.emit()

	def mousePressEvent(self, event) -> None:
		if event.button() == Qt.MouseButton.LeftButton and self.clip:
			self.dragging = self.part_at(event.position().x(), event.position().y())
			self.pressed_x = event.position().x()
			if self.dragging == 'seek':
				self.drag_to(event.position().x())
			self.update()
		# the page takes the focus, so its keys work after a click here
		super().mousePressEvent(event)

	def mouseMoveEvent(self, event) -> None:
		if self.dragging is not None:
			self.drag_to(event.position().x())
			return
		self.hovered = self.part_at(event.position().x(), event.position().y())
		self.setCursor(Qt.CursorShape.ArrowCursor if self.hovered is None else Qt.CursorShape.PointingHandCursor if self.hovered == 'seek' else Qt.CursorShape.OpenHandCursor if self.hovered == 'piece' else Qt.CursorShape.SizeHorCursor)
		self.update()

	def mouseReleaseEvent(self, event) -> None:
		if self.dragging == 'piece':
			if event.button() != Qt.MouseButton.LeftButton:
				return
			self.drop_piece(event.position().x())
			self.setCursor(Qt.CursorShape.OpenHandCursor)
		elif self.dragging not in [ None, 'seek' ]:
			self.clip.cuts.tidy()
			self.trimmed.emit()
		self.dragging = self.hovered = None
		self.update()

	def leaveEvent(self, event) -> None:
		self.hovered = None
		self.update()

	def contextMenuEvent(self, event) -> None:
		"""a split can be removed right where it is, and a closed gap opened again"""
		if self.dragging is not None:
			return
		gap = self.seam_at(event.pos().x(), event.pos().y())
		if gap:
			menu = RoundMenu(parent = self)
			menu.addAction(Action(FluentIcon.VIEW, 'Show Cut Out Part', triggered = lambda: self.open_gap(gap)))
			menu.exec(event.globalPos())
			return
		part = self.part_at(event.pos().x(), event.pos().y())
		if part in [ None, 'seek', 'piece' ] or not self.clip.cuts.is_split(self.clip.cuts.marks[part]):
			return
		frame = self.clip.cuts.marks[part]
		menu = RoundMenu(parent = self)
		menu.addAction(Action(FluentIcon.REMOVE, 'Remove Split', triggered = lambda: self.split_removed.emit(frame)))
		menu.exec(event.globalPos())

	def paintEvent(self, event) -> None:
		painter = QPainter(self)
		painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
		rect = self.strip_rect()
		dark = isDarkTheme()
		outline = QPainterPath()
		if self.clip:
			# shorter with a gap closed
			left, right = self.x_of(0), self.x_of(self.clip.frames)
			outline.addRoundedRect(QRectF(left, rect.top(), right - left, rect.height()), 5, 5)
		else:
			outline.addRoundedRect(rect, 5, 5)
		painter.fillPath(outline, QColor(255, 255, 255, 18) if dark else QColor(0, 0, 0, 18))
		if not self.clip:
			return
		painter.setFont(small_font(self))
		gray = QColor(154, 154, 154) if dark else QColor(112, 112, 112)
		for x, text in self.ruler_marks():
			painter.setPen(QPen(gray, 1))
			painter.drawLine(QPointF(x, rect.top() - (9 if text else 6)), QPointF(x, rect.top() - 3))
			if text:
				# the first and last time stay inside
				room = painter.fontMetrics().horizontalAdvance(text) / 2
				painter.drawText(QRectF(min(max(x, room + 1), self.width() - room - 1) - room - 2, 0, 2 * room + 4, 15), Qt.AlignmentFlag.AlignCenter, text)
		cuts = self.clip.cuts
		painter.save()
		painter.setClipPath(outline)
		if self.clip.pictures:
			self.paint_pictures(painter, rect)
		shade = QColor(0, 0, 0, 175) if dark else QColor(255, 255, 255, 185)
		first, last = self.x_of(cuts.marks[0]), self.x_of(cuts.marks[-1])
		painter.fillRect(QRectF(left, rect.top(), first - left, rect.height()), shade)
		painter.fillRect(QRectF(last, rect.top(), right - last, rect.height()), shade)
		for index, kept in enumerate(cuts.kept):
			start, end = self.x_of(cuts.marks[index]), self.x_of(cuts.marks[index + 1])
			if not kept and end - start > 0.5:
				self.paint_cut(painter, QRectF(start, rect.top(), end - start, rect.height()), shade, dark)
		painter.restore()

		current = cuts.piece_at(self.clip.position)
		accent = themeColor()
		quiet = QColor(150, 150, 160) if dark else QColor(120, 120, 130)
		single = len(cuts.kept) == 1
		for index, kept in enumerate(cuts.kept):
			if kept:
				start, end = self.x_of(cuts.marks[index]), self.x_of(cuts.marks[index + 1])
				painter.setPen(QPen(accent if single or index == current else quiet, 3))
				painter.drawLine(QPointF(start, rect.top()), QPointF(end, rect.top()))
				painter.drawLine(QPointF(start, rect.bottom()), QPointF(end, rect.bottom()))
		for start, end in cuts.closed_gaps():
			if (start, end) != self.gap:
				painter.setPen(QPen(QColor(255, 255, 255) if dark else QColor(30, 30, 30), 2, Qt.PenStyle.DashLine))
				painter.drawLine(QPointF(self.x_of(start), rect.top()), QPointF(self.x_of(start), rect.bottom()))
		for index in [] if self.clip.is_still() else self.shown_marks():
			grip = self.grip_rect(index)
			active = single or current >= 0 and cuts.kept[current] and index in [ current, current + 1 ]
			color = accent if active else quiet
			painter.setPen(Qt.PenStyle.NoPen)
			painter.setBrush(color.lighter(120) if index in [ self.dragging, self.hovered ] else color)
			painter.drawRoundedRect(grip, min(4, grip.width() / 2), 4)
			if grip.width() >= self.GRIP:
				painter.setPen(QPen(QColor(255, 255, 255), 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
				painter.drawLine(grip.center() - QPointF(0, 8), grip.center() + QPointF(0, 8))

		x = self.x_of(self.clip.position + 0.5)
		line = QColor(255, 255, 255) if dark else QColor(30, 30, 30)
		painter.setPen(QPen(line, 2))
		painter.drawLine(QPointF(x, rect.top() - 5), QPointF(x, rect.bottom() + 7))
		painter.setPen(Qt.PenStyle.NoPen)
		painter.setBrush(line)
		painter.drawEllipse(QPointF(x, rect.top() - 5), 5, 5)

	def paint_pictures(self, painter : QPainter, rect : QRectF) -> None:
		"""the strip of pictures without the frames that are hidden"""
		strip = self.strip_pixmap(rect)
		scale = strip.width() / max(1, self.clip.frames)
		edges = sorted({ 0.0, float(self.clip.frames), *(float(edge) for part in self.hidden() for edge in part), *([ float(self.gap[0]) ] if self.gap else []) })
		for start, end in zip(edges, edges[1:]):
			if not any(first <= start and end <= last for first, last in self.hidden()):
				# the part after a gap starts where the gap ends
				left = self.x_of(end) - self.frame_width() * (end - start)
				painter.drawPixmap(QRectF(left, rect.top(), self.frame_width() * (end - start), rect.height()), strip, QRectF(start * scale, 0, (end - start) * scale, strip.height()))

	def paint_cut(self, painter : QPainter, area : QRectF, shade : QColor, dark : bool) -> None:
		painter.save()
		painter.setClipRect(area, Qt.ClipOperation.IntersectClip)
		painter.fillRect(area, shade)
		painter.setPen(QPen(QColor(255, 255, 255, 45) if dark else QColor(0, 0, 0, 45), 2))
		x = area.left() - area.height()
		while x < area.right():
			painter.drawLine(QPointF(x, area.bottom()), QPointF(x + area.height(), area.top()))
			x += 12
		painter.setPen(QColor(230, 230, 230) if dark else QColor(60, 60, 60))
		painter.setFont(small_font(self))
		if painter.fontMetrics().horizontalAdvance('Cut out') + 2 * self.GRIP + 8 < area.width():
			painter.drawText(area, Qt.AlignmentFlag.AlignCenter, 'Cut out')
		painter.restore()


def small_font(widget : QWidget) -> QFont:
	font = QFont(widget.font())
	font.setPointSizeF(8.5)
	return font


def paint_cover(painter : QPainter, area : QRectF, pixmap : QPixmap) -> None:
	"""the picture over the whole area, cut at the sides or at the top and bottom"""
	scale = max(area.width() / pixmap.width(), area.height() / pixmap.height())
	part = QRectF(0, 0, area.width() / scale, area.height() / scale)
	part.moveCenter(QPointF(pixmap.width() / 2, pixmap.height() / 2))
	painter.drawPixmap(area, pixmap, part)


class StripGrip(EdgeGrip):
	"""the bar between the picture and what is below it, dragging it up makes the strip of pictures taller"""

	def __init__(self, card : 'VideoCard') -> None:
		super().__init__(card)
		self.setFixedHeight(self.HEIGHT)
		self.setToolTip('Drag up to make the film strip taller, double-click for its normal height')

	def mousePressEvent(self, event) -> None:
		if event.button() == Qt.MouseButton.LeftButton:
			self.drag_offset = event.globalPosition().y() + self.card.timeline.strip_rect().height()
			self.update()

	def mouseMoveEvent(self, event) -> None:
		if self.drag_offset is not None:
			self.dragged.emit(round(self.drag_offset - event.globalPosition().y()))


class ClipRow(QWidget):
	"""the clips in the order they are joined: click one to work on it, drag it to another place, X takes it out"""
	picked = Signal(int)
	moved = Signal(int, int)
	removed = Signal(int)
	add_clicked = Signal()
	CLIP_WIDTH = 184
	CLIP_HEIGHT = 60
	GAP = 30
	ADD_WIDTH = 100

	def __init__(self, parent : QWidget) -> None:
		super().__init__(parent)
		self.setFixedHeight(self.CLIP_HEIGHT + 6)
		self.setMouseTracking(True)
		self.clips : List[Clip] = []
		self.current = 0
		self.fades = False
		self.hovered = -1
		self.over_close = False
		# the clip the mouse holds, how far in it was caught and where the mouse is
		self.pressed = -1
		self.grab = 0.0
		self.pointer = 0.0
		self.dragging = False
		self.setToolTip('Click a clip to edit it, drag it to change the order')
		self.installEventFilter(ToolTipFilter(self))

	def load(self, clips : List[Clip], current : int, fades : bool) -> None:
		self.clips, self.current, self.fades = clips, current, fades
		self.setFixedWidth(int(self.x_of(len(clips)) + self.ADD_WIDTH + 14))
		self.update()

	def x_of(self, index : int) -> float:
		return 14 + index * (self.CLIP_WIDTH + self.GAP)

	def rect_of(self, index : int) -> QRectF:
		x = self.x_of(index)
		if self.dragging and index == self.pressed:
			x = min(max(14, self.pointer - self.grab), self.x_of(len(self.clips) - 1))
		return QRectF(x, 3, self.CLIP_WIDTH, self.CLIP_HEIGHT)

	def add_rect(self) -> QRectF:
		return QRectF(self.x_of(len(self.clips)) - self.GAP + 14, 3, self.ADD_WIDTH, self.CLIP_HEIGHT)

	def close_rect(self, index : int) -> QRectF:
		rect = self.rect_of(index)
		return QRectF(rect.right() - 20, rect.top() + 3, 17, 17)

	def clip_at(self, position : QPointF) -> int:
		return next((index for index in range(len(self.clips)) if self.rect_of(index).contains(position)), -1)

	def mousePressEvent(self, event) -> None:
		super().mousePressEvent(event)
		if event.button() != Qt.MouseButton.LeftButton:
			return
		position = event.position()
		index = self.clip_at(position)
		if index >= 0 and self.close_rect(index).contains(position):
			self.removed.emit(index)
		elif index >= 0:
			self.pressed = index
			self.grab = position.x() - self.rect_of(index).left()
			self.picked.emit(index)
		elif self.add_rect().contains(position):
			self.add_clicked.emit()

	def mouseMoveEvent(self, event) -> None:
		position = event.position()
		self.pointer = position.x()
		if self.pressed >= 0:
			if not self.dragging and abs(self.pointer - self.grab - self.x_of(self.pressed)) > 8:
				self.dragging = True
			if self.dragging:
				# it takes the place its middle is over, the others move aside
				middle = self.rect_of(self.pressed).center().x()
				place = min(max(0, int((middle - 14 + self.GAP / 2) // (self.CLIP_WIDTH + self.GAP))), len(self.clips) - 1)
				if place != self.pressed:
					held, self.pressed = self.pressed, place
					self.moved.emit(held, place)
		self.hovered = self.clip_at(position)
		self.over_close = self.hovered >= 0 and self.close_rect(self.hovered).contains(position)
		self.setCursor(Qt.CursorShape.PointingHandCursor if self.hovered >= 0 or self.add_rect().contains(position) else Qt.CursorShape.ArrowCursor)
		self.update()

	def mouseReleaseEvent(self, event) -> None:
		self.pressed = -1
		self.dragging = False
		self.update()

	def leaveEvent(self, event) -> None:
		self.hovered = -1
		self.update()

	def paintEvent(self, event) -> None:
		painter = QPainter(self)
		painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
		painter.setFont(small_font(self))
		dark = isDarkTheme()
		text, gray = (QColor(255, 255, 255), QColor(154, 154, 154)) if dark else (QColor(20, 20, 20), QColor(112, 112, 112))
		tone = 255 if dark else 0
		for index in range(len(self.clips) - 1):
			# a straight arrow for a straight cut, a wave for a fade
			middle = QPointF(self.x_of(index) + self.CLIP_WIDTH + self.GAP / 2, 3 + self.CLIP_HEIGHT / 2)
			painter.setPen(QPen(themeColor(), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
			painter.setBrush(Qt.BrushStyle.NoBrush)
			path = QPainterPath(middle - QPointF(8, 0))
			if self.fades:
				path.cubicTo(middle + QPointF(-3, -8), middle + QPointF(1, 8), middle + QPointF(7, 0))
			else:
				path.lineTo(middle + QPointF(7, 0))
			painter.drawPath(path)
			painter.drawLine(middle + QPointF(8, 0), middle + QPointF(4, -4))
			painter.drawLine(middle + QPointF(8, 0), middle + QPointF(4, 4))
		# the held clip last, over the others
		for index in sorted(range(len(self.clips)), key = lambda index: self.dragging and index == self.pressed):
			clip, rect = self.clips[index], self.rect_of(index)
			outline = QPainterPath()
			outline.addRoundedRect(rect, 6, 6)
			if self.dragging and index == self.pressed:
				painter.fillPath(outline, QColor(60, 60, 60) if dark else QColor(235, 235, 235))
			else:
				painter.fillPath(outline, QColor(tone, tone, tone, 26 if index in [ self.current, self.hovered ] else 12))
			painter.setPen(QPen(themeColor(), 2) if index == self.current else QPen(QColor(tone, tone, tone, 40), 1))
			painter.setBrush(Qt.BrushStyle.NoBrush)
			painter.drawRoundedRect(rect, 6, 6)
			if clip.pictures:
				picture = QRectF(rect.left() + 6, rect.top() + 6, 72, rect.height() - 12)
				corner = QPainterPath()
				corner.addRoundedRect(picture, 4, 4)
				painter.save()
				painter.setClipPath(corner)
				paint_cover(painter, picture, clip.pictures[min(clip.pictures)])
				painter.restore()
				if clip.effects.get('speed') != 1:
					speed = format_speed(clip.effects.get('speed'))
					badge = QRectF(picture.left() + 3, picture.bottom() - 20, painter.fontMetrics().horizontalAdvance(speed) + 10, 17)
					painter.setPen(Qt.PenStyle.NoPen)
					painter.setBrush(QColor(0, 0, 0, 185))
					painter.drawRoundedRect(badge, 4, 4)
					painter.setPen(QColor(255, 255, 255))
					painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, speed)
			close = index == self.hovered and not self.dragging
			area = QRectF(rect.left() + 86, rect.top() + 11, rect.width() - (110 if close else 92), 18)
			painter.setPen(text)
			painter.drawText(area, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, painter.fontMetrics().elidedText('%d. %s' % (index + 1, os.path.basename(clip.path)), Qt.TextElideMode.ElideMiddle, int(area.width())))
			painter.setPen(gray)
			painter.drawText(area.translated(0, 19), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, format_length(clip.cuts.count() / clip.fps))
			if close:
				box = self.close_rect(index)
				if self.over_close:
					painter.setPen(Qt.PenStyle.NoPen)
					painter.setBrush(QColor(tone, tone, tone, 40))
					painter.drawRoundedRect(box, 4, 4)
				painter.setPen(QPen(text, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
				for side in [ -1, 1 ]:
					painter.drawLine(box.center() + QPointF(-3.5, -3.5 * side), box.center() + QPointF(3.5, 3.5 * side))
		painter.setPen(QPen(QColor(tone, tone, tone, 80), 1.5, Qt.PenStyle.DashLine))
		painter.setBrush(Qt.BrushStyle.NoBrush)
		painter.drawRoundedRect(self.add_rect(), 6, 6)
		painter.setPen(text)
		painter.drawText(self.add_rect(), Qt.AlignmentFlag.AlignCenter, '+  Add Clip')


class CropOverlay(QWidget):
	"""the crop box over the picture, shown while Crop & Rotate is open. outside the box the mouse goes to the picture below"""
	changed = Signal()
	CATCH = 12

	def __init__(self, preview : PreviewView) -> None:
		super().__init__(preview)
		self.preview = preview
		self.clip : Optional[Clip] = None
		# 'move' or the sides the mouse drags
		self.handle = ''
		self.grab = QPointF()
		self.setMouseTracking(True)
		self.hide()

	def box_rect(self) -> QRectF:
		image = self.preview.image_rect()
		x, y, width, height = self.clip.edit.box
		return QRectF(image.left() + x * image.width(), image.top() + y * image.height(), width * image.width(), height * image.height())

	def handle_at(self, position : QPointF) -> str:
		if not self.clip or not self.clip.edit.box:
			return ''
		box = self.box_rect()
		if not box.adjusted(-self.CATCH, -self.CATCH, self.CATCH, self.CATCH).contains(position):
			return ''
		# a small box keeps room in its middle to move it
		catch_x, catch_y = min(self.CATCH, box.width() / 4), min(self.CATCH, box.height() / 4)
		sides = ('l' if position.x() < box.left() + catch_x else 'r' if position.x() > box.right() - catch_x else '') + ('t' if position.y() < box.top() + catch_y else 'b' if position.y() > box.bottom() - catch_y else '')
		# a fixed shape is sized by its corners
		if SHAPES.get(self.clip.edit.shape) and len(sides) == 1:
			sides = ''
		return sides or ('move' if box.contains(position) else '')

	def share_at(self, position : QPointF) -> QPointF:
		image = self.preview.image_rect()
		return QPointF((position.x() - image.left()) / image.width(), (position.y() - image.top()) / image.height())

	def mousePressEvent(self, event) -> None:
		self.handle = self.handle_at(event.position()) if event.button() == Qt.MouseButton.LeftButton else ''
		if not self.handle:
			event.ignore()
			return
		x, y, _, _ = self.clip.edit.box
		self.grab = self.share_at(event.position()) - QPointF(x, y)

	def mouseMoveEvent(self, event) -> None:
		if not self.handle:
			handle = self.handle_at(event.position())
			self.setCursor({ 'move': Qt.CursorShape.SizeAllCursor, 'l': Qt.CursorShape.SizeHorCursor, 'r': Qt.CursorShape.SizeHorCursor, 't': Qt.CursorShape.SizeVerCursor, 'b': Qt.CursorShape.SizeVerCursor, 'lt': Qt.CursorShape.SizeFDiagCursor, 'rb': Qt.CursorShape.SizeFDiagCursor, 'rt': Qt.CursorShape.SizeBDiagCursor, 'lb': Qt.CursorShape.SizeBDiagCursor }.get(handle, Qt.CursorShape.PointingHandCursor))
			return
		point = self.share_at(event.position())
		if self.handle == 'move':
			self.clip.edit.move_box(point.x() - self.grab.x(), point.y() - self.grab.y())
		else:
			self.clip.edit.resize_box(self.handle, point.x(), point.y(), self.clip.width, self.clip.height)
		self.update()
		self.changed.emit()

	def mouseReleaseEvent(self, event) -> None:
		if not self.handle:
			event.ignore()
		self.handle = ''

	def paintEvent(self, event) -> None:
		if not self.clip or not self.clip.edit.box:
			return
		painter = QPainter(self)
		painter.setRenderHint(QPainter.RenderHint.Antialiasing)
		box = self.box_rect()
		outside, inside = QPainterPath(), QPainterPath()
		outside.addRect(self.preview.image_rect())
		inside.addRect(box)
		painter.fillPath(outside.subtracted(inside), QColor(0, 0, 0, 150))
		painter.setPen(QPen(QColor(255, 255, 255, 90), 1))
		for third in [ 1 / 3, 2 / 3 ]:
			painter.drawLine(QPointF(box.left() + box.width() * third, box.top()), QPointF(box.left() + box.width() * third, box.bottom()))
			painter.drawLine(QPointF(box.left(), box.top() + box.height() * third), QPointF(box.right(), box.top() + box.height() * third))
		painter.setPen(QPen(themeColor(), 2))
		painter.setBrush(Qt.BrushStyle.NoBrush)
		painter.drawRect(box)
		painter.setBrush(QColor(255, 255, 255))
		for corner in [ box.topLeft(), box.topRight(), box.bottomLeft(), box.bottomRight() ]:
			painter.drawEllipse(corner, 6, 6)
		painter.setFont(small_font(self))
		text = '%d × %d' % self.clip.edit.size(self.clip.width, self.clip.height)
		width = painter.fontMetrics().horizontalAdvance(text) + 16
		if box.height() > 60 and box.width() > width + 16:
			label = QRectF(box.center().x() - width / 2, box.bottom() - 32, width, 22)
			painter.setPen(Qt.PenStyle.NoPen)
			painter.setBrush(QColor(0, 0, 0, 160))
			painter.drawRoundedRect(label, 4, 4)
			painter.setPen(QColor(255, 255, 255))
			painter.drawText(label, Qt.AlignmentFlag.AlignCenter, text)


class DrawOverlay(QWidget):
	"""the texts, logos and subtitles over the picture. while Text & Logo is open they can be picked, dragged and sized,
	the mouse goes to the picture below everywhere else"""
	CATCH = 11

	def __init__(self, page : 'EditorPage', preview : PreviewView) -> None:
		super().__init__(preview)
		self.page = page
		self.preview = preview
		# 'move', or the corner the mouse drags as (side, side) with -1 for left and top, 1 for right and bottom
		self.handle : Any = None
		self.grab = QPointF()
		self.setMouseTracking(True)
		self.hide()

	def is_editing(self) -> bool:
		return self.page.is_placing() and not self.page.video_card.playing

	def corner_at(self, position : QPointF) -> Any:
		item = self.page.item
		if not item or not self.is_editing():
			return None
		rect = item_rect(item.job(self.page.clips), self.preview.image_rect())
		for side_x in [ -1, 1 ]:
			for side_y in [ -1, 1 ]:
				corner = QPointF(rect.left() if side_x < 0 else rect.right(), rect.top() if side_y < 0 else rect.bottom())
				if abs(corner.x() - position.x()) <= self.CATCH and abs(corner.y() - position.y()) <= self.CATCH:
					return side_x, side_y
		return None

	def item_at(self, position : QPointF) -> Optional[Item]:
		"""the topmost one that shows here, the picked one first"""
		if not self.is_editing():
			return None
		job, seconds = self.page.output_moment()
		items = [ item for item in [ self.page.item ] + self.page.items[::-1] if item ]
		return next((item for item in items if (item is self.page.item or item_opacity(job, item.job(self.page.clips), seconds) > 0) and item_rect(item.job(self.page.clips), self.preview.image_rect()).contains(position)), None)

	def mousePressEvent(self, event) -> None:
		self.handle = None
		if event.button() == Qt.MouseButton.LeftButton:
			position = event.position()
			corner = self.corner_at(position)
			item = self.page.item if corner else self.item_at(position)
			if item:
				self.page.pick_item(item)
				self.handle = corner or 'move'
				self.grab = item_rect(item.job(self.page.clips), self.preview.image_rect()).center() - position
				self.page.setFocus()
		if not self.handle:
			event.ignore()

	def mouseMoveEvent(self, event) -> None:
		position = event.position()
		if not self.handle:
			corner = self.corner_at(position)
			self.setCursor(Qt.CursorShape.PointingHandCursor if not corner and not self.item_at(position) else Qt.CursorShape.SizeAllCursor if not corner else Qt.CursorShape.SizeFDiagCursor if corner[0] == corner[1] else Qt.CursorShape.SizeBDiagCursor)
			return
		item, area = self.page.item, self.preview.image_rect()
		if self.handle == 'move':
			middle = position + self.grab
			item.x = min(1.0, max(0.0, (middle.x() - area.left()) / area.width()))
			item.y = min(1.0, max(0.0, (middle.y() - area.top()) / area.height()))
		else:
			# the opposite corner stays where it is
			side_x, side_y = self.handle
			rect = item_rect(item.job(self.page.clips), area)
			fixed = QPointF(rect.right() if side_x < 0 else rect.left(), rect.bottom() if side_y < 0 else rect.top())
			scale = max((position.x() - fixed.x()) * side_x / rect.width(), (position.y() - fixed.y()) * side_y / rect.height())
			height = min(LARGEST * area.height(), max(SMALLEST * area.height(), rect.height() * scale), area.width() * rect.height() / rect.width())
			width = height * rect.width() / rect.height()
			item.size = height / area.height()
			item.x = min(1.0, max(0.0, (fixed.x() + side_x * width / 2 - area.left()) / area.width()))
			item.y = min(1.0, max(0.0, (fixed.y() + side_y * height / 2 - area.top()) / area.height()))
		self.update()

	def mouseReleaseEvent(self, event) -> None:
		if self.handle:
			self.page.refresh_output()
		else:
			event.ignore()
		self.handle = None

	def paintEvent(self, event) -> None:
		area = self.preview.image_rect()
		if not self.page.clips or area.isEmpty():
			return
		painter = QPainter(self)
		painter.setClipRect(area)
		job, seconds = self.page.output_moment()
		editing = self.is_editing()
		for item in self.page.items:
			data = item.job(self.page.clips)
			opacity = item_opacity(job, data, seconds)
			if editing and item is self.page.item:
				# faint when it does not show at this moment, so it can still be worked on
				opacity = max(0.35, opacity)
			if opacity > 0:
				painter.setOpacity(opacity)
				paint_item(painter, data, item_rect(data, area))
		painter.setOpacity(1)
		card = self.page.video_card
		moment = card.clip.position / card.clip.fps
		text = '\n'.join(text for start, end, text in card.clip.cues if start <= moment + 0.0005 < end)
		if text:
			look = self.page.edit_panel.subtitle_look()
			paint_subtitle(painter, text, area, look.get('size'), look.get('place') if look.get('how') == 'picture' else 'bottom')
		if editing and self.page.item:
			painter.setClipping(False)
			painter.setRenderHint(QPainter.RenderHint.Antialiasing)
			rect = item_rect(self.page.item.job(self.page.clips), area)
			painter.setPen(QPen(themeColor(), 2))
			painter.setBrush(Qt.BrushStyle.NoBrush)
			painter.drawRect(rect)
			painter.setBrush(QColor(255, 255, 255))
			for corner in [ rect.topLeft(), rect.topRight(), rect.bottomLeft(), rect.bottomRight() ]:
				painter.drawEllipse(corner, 6, 6)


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


class SliderLine(QWidget):
	"""a name, a slider from -50 to 50 and its number"""
	changed = Signal()

	def __init__(self, name : str, parent : QWidget) -> None:
		super().__init__(parent)
		layout = QHBoxLayout(self)
		layout.setContentsMargins(0, 0, 0, 0)
		layout.addWidget(BodyLabel(name, self), 1)
		self.slider = Slider(Qt.Orientation.Horizontal, self)
		self.slider.setRange(-50, 50)
		self.slider.setFixedWidth(130)
		guard_wheel(self.slider)
		self.slider.valueChanged.connect(self.on_moved)
		layout.addWidget(self.slider)
		self.number = CaptionLabel('0', self)
		self.number.setFixedWidth(34)
		self.number.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
		layout.addWidget(self.number)

	def value(self) -> int:
		return self.slider.value()

	def set_value(self, value : int) -> None:
		self.slider.blockSignals(True)
		self.slider.setValue(value)
		self.slider.blockSignals(False)
		self.number.setText('%+d' % value if value else '0')

	def on_moved(self, value : int) -> None:
		self.number.setText('%+d' % value if value else '0')
		self.changed.emit()


class DetailsLabel(CaptionLabel):
	"""a file's name among its details. in a narrow window the name gets shorter in its middle, so the details stay whole"""
	# the name never gets shorter than this
	LEAST = 48

	def __init__(self, parent : QWidget) -> None:
		super().__init__(parent)
		self.parts = ('', '', '')
		elastic(self)

	def set_parts(self, before : str, name : str, after : str) -> None:
		self.parts = (before, name, after)
		self.fit()

	def fit(self) -> None:
		before, name, after = self.parts
		metrics = self.fontMetrics()
		room = self.width() - metrics.horizontalAdvance(before + after) - 2
		self.setText(before + metrics.elidedText(name, Qt.TextElideMode.ElideMiddle, max(self.LEAST, room)) + after)

	def resizeEvent(self, event) -> None:
		super().resizeEvent(event)
		self.fit()


class KeepLabel(CaptionLabel):
	"""what is kept, beside the cut buttons. a long text takes a second line, which the row has room for, so the row never gets taller"""
	def __init__(self, parent : QWidget) -> None:
		super().__init__(parent)
		self.full_text = ''
		elastic(self)
		self.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
		self.setFixedHeight(self.fontMetrics().lineSpacing() * 2 + 2)
		self.installEventFilter(ToolTipFilter(self))

	def set_full_text(self, text : str) -> None:
		self.full_text = text
		self.fit()

	def fit(self) -> None:
		# breaks the line itself: with qt's word wrap the window no longer gets as small as it may
		metrics, room = self.fontMetrics(), max(1, self.width() - 2)
		words, count = self.full_text.split(' '), 0
		while count < len(words) and metrics.horizontalAdvance(' '.join(words[:count + 1])) <= room:
			count += 1
		line, rest = ' '.join(words[:count]).strip(), ' '.join(words[count:]).strip()
		second = metrics.elidedText(rest, Qt.TextElideMode.ElideRight, room)
		self.setText('\n'.join(part for part in (line, second) if part))
		self.setToolTip(self.full_text if second != rest else '')

	def resizeEvent(self, event) -> None:
		super().resizeEvent(event)
		self.fit()


class VideoCard(SimpleCardWidget):
	"""the picture, the clips, the timeline and the player buttons"""
	trim_changed = Signal()
	position_changed = Signal()
	# playing went on into another clip
	clip_played = Signal(int)
	# from this width on the text of what is kept fits beside the cut buttons
	WIDE = 740

	def __init__(self, page : 'EditorPage') -> None:
		super().__init__(page)
		self.page = page
		self.clip : Optional[Clip] = None
		self.player = None
		self.audio_output = None
		self.sink = None
		self.playing = False
		# the kept part that plays, and the frame the player was sent to until its pictures come from there
		self.part = (0, 0)
		self.jump : Optional[int] = None
		self.jump_timer = QTimer(self)
		self.jump_timer.setSingleShot(True)
		self.jump_timer.setInterval(1500)
		self.jump_timer.timeout.connect(self.end_jump)
		# the newest picture of the player, shown when the window gets to it, so a slow pc skips pictures and stays on time
		self.waiting_frame = None
		self.cropping = False
		self.muted = bool(page.session.config.get('editor_muted'))
		# images have no player, they go by this clock from the frame they started at
		self.clock = QElapsedTimer()
		self.clock_start = 0
		self.clock_timer = QTimer(self)
		self.clock_timer.setTimerType(Qt.TimerType.PreciseTimer)
		self.clock_timer.setInterval(15)
		self.clock_timer.timeout.connect(self.on_clock)
		self.frame_timer = QTimer(self)
		self.frame_timer.setSingleShot(True)
		self.frame_timer.setInterval(30)
		self.frame_timer.timeout.connect(self.show_frame)

		layout = QVBoxLayout(self)
		layout.setContentsMargins(16, 12, 12, 14)
		layout.setSpacing(8)
		header = card_header('Video', self)
		# the details get all of the header's room
		header.removeItem(header.itemAt(1))
		self.info_label = DetailsLabel(self)
		self.info_label.setTextColor(*GRAY)
		self.info_label.installEventFilter(ToolTipFilter(self.info_label))
		header.insertWidget(1, self.info_label, 1)
		self.add_button = tool_button(FluentIcon.ADD, 'Choose a video or images', self)
		self.add_button.clicked.connect(page.browse)
		self.clear_button = tool_button(FluentIcon.DELETE, 'Clear the page, the files themselves stay', self)
		self.clear_button.clicked.connect(page.clear)
		header.addWidget(self.add_button)
		header.addWidget(self.clear_button)
		layout.addLayout(header)

		self.preview = PreviewView('Drop a video or images here, several are joined\nor click to browse', self)
		self.preview.files_dropped.connect(page.add_videos)
		self.preview.clicked.connect(self.on_preview_clicked)
		self.preview.installEventFilter(self)
		self.crop_overlay = CropOverlay(self.preview)
		self.draw_overlay = DrawOverlay(page, self.preview)
		self.grip = StripGrip(self)
		self.grip.dragged.connect(self.resize_strip)
		self.grip.released.connect(self.keep_strip_height)
		self.grip.reset.connect(self.reset_strip)
		column = QVBoxLayout()
		column.setSpacing(0)
		column.addWidget(self.preview, 1)
		column.addWidget(self.grip)
		layout.addLayout(column, 1)

		# in the middle under the picture
		self.first_button = tool_button(SkipIcon(False), 'Skip to the beginning (Home)', self)
		self.first_button.clicked.connect(self.skip_to_start)
		self.back_button = tool_button(FluentIcon.LEFT_ARROW, 'Previous frame (Left arrow)', self)
		self.back_button.clicked.connect(lambda: self.step(-1))
		self.play_button = tool_button(FluentIcon.PLAY_SOLID, 'Play what is kept (Space). Fades between clips, music, steadying, sharpening, cleaned up sound and the sound of an original are only in the saved video', self)
		self.play_button.clicked.connect(self.toggle_play)
		self.next_button = tool_button(FluentIcon.RIGHT_ARROW, 'Next frame (Right arrow)', self)
		self.next_button.clicked.connect(lambda: self.step(1))
		self.last_button = tool_button(SkipIcon(True), 'Skip to the end (End)', self)
		self.last_button.clicked.connect(self.skip_to_end)
		self.mute_button = tool_button(FluentIcon.VOLUME, '', self)
		self.mute_button.clicked.connect(self.toggle_mute)
		self.frame_button = PushButton(FluentIcon.CAMERA, 'Save Frame', self)
		self.frame_button.clicked.connect(page.save_frame)
		self.time_label = CaptionLabel('', self)
		self.time_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
		player = QHBoxLayout()
		player.setSpacing(6)
		for button in [ self.first_button, self.back_button, self.play_button, self.next_button, self.last_button ]:
			player.addWidget(button)
		sound = QHBoxLayout()
		sound.setSpacing(6)
		sound.addStretch(1)
		for widget in [ self.mute_button, self.time_label, self.frame_button ]:
			sound.addWidget(widget)
		# the empty column on the left is as wide as the one on the right while there is room, so Play stays in the middle
		grid = QGridLayout()
		grid.setHorizontalSpacing(6)
		grid.setColumnStretch(0, 1)
		grid.addLayout(player, 0, 1)
		grid.addLayout(sound, 0, 2)
		grid.setColumnStretch(2, 1)
		layout.addLayout(grid)

		self.clip_row = ClipRow(self)
		self.clip_scroll = SingleDirectionScrollArea(self, Qt.Orientation.Horizontal)
		self.clip_scroll.setWidget(self.clip_row)
		self.clip_scroll.enableTransparentBackground()
		self.clip_scroll.setFixedHeight(self.clip_row.height() + 8)
		self.clip_scroll.hide()
		layout.addWidget(self.clip_scroll)

		self.timeline = TrimTimeline(self)
		self.timeline.seeked.connect(self.seek)
		self.timeline.trimmed.connect(self.on_trimmed)
		self.timeline.split_removed.connect(self.remove_split)
		self.timeline.set_picture_height(int(page.session.config.get('editor_strip_height') or TrimTimeline.PICTURE_HEIGHT))
		layout.addWidget(self.timeline)

		# the cut buttons on the left and what is kept on the right, beside each other or in a narrow window one below the other
		self.button_rows = QBoxLayout(QBoxLayout.Direction.LeftToRight)
		self.button_rows.setSpacing(6)
		row = QHBoxLayout()
		row.setSpacing(6)
		self.split_button = PushButton(FluentIcon.REMOVE, 'Remove Split', self)
		# wide enough for both of its names, so the buttons beside it stay put
		self.split_button.setFixedWidth(self.split_button.sizeHint().width())
		self.split_button.clicked.connect(self.split_or_join)
		self.cut_button = PushButton(FluentIcon.DELETE, 'Cut Out Part', self)
		self.cut_button.setFixedWidth(self.cut_button.sizeHint().width())
		self.cut_button.clicked.connect(self.cut_or_restore)
		self.start_button = PushButton('Set Start', self)
		self.start_button.setToolTip('Start the kept part at this frame (I)')
		self.start_button.clicked.connect(self.set_start)
		self.end_button = PushButton('Set End', self)
		self.end_button.setToolTip('End the kept part with this frame (O)')
		self.end_button.clicked.connect(self.set_end)
		for button in [ self.frame_button, self.split_button, self.cut_button, self.start_button, self.end_button ]:
			button.installEventFilter(DisabledToolTipFilter(button))
		self.reset_button = tool_button(FluentIcon.CANCEL, 'Keep the whole clip again', self)
		self.reset_button.clicked.connect(self.reset_cuts)
		row.addWidget(self.split_button)
		row.addWidget(self.cut_button)
		row.addSpacing(8)
		for button in [ self.start_button, self.end_button, self.reset_button ]:
			row.addWidget(button)
		row.addStretch(1)
		self.button_rows.addLayout(row)
		self.keep_label = KeepLabel(self)
		self.keep_label.setTextColor(*GRAY)
		self.button_rows.addWidget(self.keep_label, 1)
		layout.addLayout(self.button_rows)
		self.refresh_mute()
		self.show_clip(None)

	def eventFilter(self, watched, event) -> bool:
		# the card's own base class filters events too, before the preview is made
		if event.type() == QEvent.Type.Resize and watched is getattr(self, 'preview', None):
			self.crop_overlay.resize(self.preview.size())
			self.draw_overlay.resize(self.preview.size())
		return super().eventFilter(watched, event)

	def resizeEvent(self, event) -> None:
		super().resizeEvent(event)
		self.button_rows.setDirection(QBoxLayout.Direction.LeftToRight if self.width() >= self.WIDE else QBoxLayout.Direction.TopToBottom)

	def resize_strip(self, height : int) -> None:
		# the picture above keeps its least height
		room = int(self.timeline.strip_rect().height()) + self.preview.height() - self.preview.minimumHeight()
		self.timeline.set_picture_height(min(height, room))

	def keep_strip_height(self) -> None:
		self.page.session.config.set('editor_strip_height', self.timeline.picture_height)

	def reset_strip(self) -> None:
		self.timeline.set_picture_height(TrimTimeline.PICTURE_HEIGHT)
		self.keep_strip_height()

	def on_preview_clicked(self) -> None:
		if self.clip:
			self.toggle_play()
		else:
			self.page.browse()

	def show_clip(self, clip : Optional[Clip]) -> None:
		"""puts a clip on the timeline, None empties the card"""
		if clip is not self.clip or clip is None:
			self.pause()
		self.clip = clip
		self.crop_overlay.clip = clip
		self.timeline.load(clip)
		if not clip:
			self.stop_player()
			self.preview.set_pixmap(QPixmap())
		self.refresh_crop()
		self.refresh_labels()

	# the buttons that change what is kept

	def on_trimmed(self) -> None:
		self.timeline.update()
		self.refresh_labels()
		self.trim_changed.emit()

	def can_be_cut(self) -> bool:
		return bool(self.clip) and not self.clip.is_still()

	def set_start(self) -> None:
		if self.can_be_cut():
			self.pause()
			self.clip.cuts.set_start(self.clip.position)
			self.on_trimmed()

	def set_end(self) -> None:
		if self.can_be_cut():
			self.pause()
			self.clip.cuts.set_end(self.clip.position)
			self.on_trimmed()

	def split_or_join(self) -> None:
		if self.can_be_cut():
			self.pause()
			cuts, position = self.clip.cuts, self.clip.position
			if cuts.is_split(position):
				cuts.remove_split(position)
			else:
				cuts.split(position)
			self.on_trimmed()

	def remove_split(self, frame : int) -> None:
		if self.can_be_cut():
			self.clip.cuts.remove_split(frame)
			self.on_trimmed()

	def cut_or_restore(self) -> None:
		if self.can_be_cut():
			self.pause()
			cuts, position = self.clip.cuts, self.clip.position
			if cuts.can_restore(position):
				cuts.restore(position)
			else:
				cuts.cut(position)
			self.on_trimmed()

	def reset_cuts(self) -> None:
		if self.clip:
			self.pause()
			self.clip.cuts.reset()
			self.on_trimmed()

	def refresh_labels(self) -> None:
		clip = self.clip
		for button in [ self.clear_button, self.first_button, self.back_button, self.play_button, self.next_button, self.last_button, self.mute_button ]:
			button.setEnabled(clip is not None)
		cuttable = self.can_be_cut()
		self.start_button.setEnabled(cuttable)
		self.end_button.setEnabled(cuttable)
		cuts, position = (clip.cuts, clip.position) if clip else (None, 0)
		joinable = cuttable and cuts.is_split(position)
		self.split_button.setText('Remove Split' if joinable else 'Split Here')
		self.split_button.setIcon(FluentIcon.REMOVE if joinable else FluentIcon.CUT)
		self.split_button.setToolTip('Make the parts on both sides of this split one again (S)' if joinable else 'Split the part at this frame, so one side can be cut out (S)')
		self.split_button.setEnabled(joinable or cuttable and cuts.can_split(position))
		restore = cuttable and cuts.can_restore(position)
		self.cut_button.setText('Put Back' if restore else 'Cut Out Part')
		self.cut_button.setIcon(FluentIcon.RETURN if restore else FluentIcon.DELETE)
		self.cut_button.setEnabled(restore or cuttable and cuts.can_cut(position))
		self.cut_button.setToolTip('Keep this part again (Delete)' if restore else 'Leave out the part the playhead is in (Delete). Split the video first, at both ends of what should go')
		self.reset_button.setEnabled(bool(clip) and not cuts.is_reset())
		clips = self.page.clips
		self.add_button.setToolTip('Add another video or images, to join them' if clips else 'Choose a video or images')
		if not clip:
			self.info_label.set_parts('', '', '')
			self.info_label.setToolTip('')
			self.show_time(0, 0, 0, 1)
			self.time_label.setText('')
			self.keep_label.set_full_text('')
			return
		size = '%d × %d' % (clip.width, clip.height)
		if clip.side:
			size = 'side by side %d × %d' % framed_size(clip.job())
		if clip.is_still():
			details = [ 'image, ' + size, 'shows for %s s' % format_fps(clip.seconds) ]
		else:
			details = [ '(%s) images' % format(len(clip.run), ',') ] if clip.is_run() else []
			details += [ size, '%s fps' % format_fps(clip.fps), format_length(clip.frames / clip.fps) ]
		dot = '  ·  '
		before = '(%d) clips' % len(clips) + dot if len(clips) > 1 else ''
		self.info_label.set_parts(before, os.path.basename(clip.path), dot + dot.join(details))
		self.info_label.setToolTip('%s\n%s' % (clip.path, dot.join(details)))
		self.show_time(cuts.shown_frame(position), position, clip.frames, clip.fps)
		ranges, count = cuts.ranges(), cuts.count()
		if clip.is_still():
			text = '%.1f s, (%d) frames' % (count / clip.fps, count)
		elif len(ranges) == 1:
			text = 'Keeping %s to %s  ·  %.1f s, (%d) frames' % (format_position(ranges[0][0] / clip.fps), format_position(ranges[0][1] / clip.fps), count / clip.fps, count)
		else:
			text = 'This clip keeps (%d) parts  ·  %.1f s, (%d) frames' % (len(ranges), count / clip.fps, count)
		if clip.effects.get('speed') != 1:
			text += ', plays %.1f s at %s' % (clip_seconds(clip.job()), format_speed(clip.effects.get('speed')))
		if len(clips) > 1:
			text += '  ·  all (%d) clips together %s' % (len(clips), format_position(total_seconds({ 'clips': [ clip.job() for clip in clips ], 'join': self.page.edit_panel.join() })))
		self.keep_label.set_full_text(text)

	def show_time(self, shown : int, position : int, frames : int, fps : float) -> None:
		"""the time on the timeline, and the clip's own number of the frame, which Save Frame names its file after"""
		text = '%s  ·  #%d'
		# as wide as the clip's last frame needs, so the buttons beside it stay put while it plays
		longest = text % (format_position(frames / fps), max(frames, 10000))
		self.time_label.setFixedWidth(self.time_label.fontMetrics().horizontalAdvance(re.sub('[0-9]', '0', longest)) + 4)
		self.time_label.setText(text % (format_position(shown / fps), position))

	# the picture

	def refresh_crop(self) -> None:
		"""shows the crop box while Crop & Rotate is open, else the cropped picture"""
		self.cropping = bool(self.clip) and self.page.is_cropping() and bool(self.clip.edit.box)
		self.crop_overlay.resize(self.preview.size())
		self.crop_overlay.setVisible(self.cropping)
		self.crop_overlay.update()
		self.show_frame()
		self.refresh_drawn()

	def refresh_drawn(self) -> None:
		"""the texts, logos and subtitles, which have no place while the whole picture is shown to crop it"""
		self.draw_overlay.resize(self.preview.size())
		self.draw_overlay.setVisible(bool(self.clip) and not self.cropping and bool(self.page.items or self.clip.cues))
		self.draw_overlay.update()

	def seek(self, frame : int) -> None:
		if not self.clip:
			return
		self.pause()
		frame = min(max(0, frame), self.clip.frames - 1)
		for start, end in self.clip.cuts.closed_gaps():
			# a closed gap is stepped over
			if start <= frame < end:
				frame = start - 1 if frame < self.clip.position else end
		self.clip.position = frame
		self.timeline.update()
		self.refresh_labels()
		self.position_changed.emit()
		if not self.frame_timer.isActive():
			self.frame_timer.start()

	def step(self, count : int) -> None:
		if self.clip:
			self.pause()
			self.seek(self.clip.position + count)

	def skip_to_start(self) -> None:
		self.seek(0)

	def skip_to_end(self) -> None:
		if self.clip:
			self.seek(self.clip.frames - 1)

	def show_frame(self) -> None:
		if self.clip and not self.playing:
			self.show_own_frame()

	def show_own_frame(self) -> None:
		"""the picture at the playhead, read without the player"""
		clip = self.clip
		frame = clip.reader.read(clip.position)
		# a file's last frames can be missing, the picture before them stays
		if frame is None:
			return
		if self.playing:
			# no larger than it is shown, or a big photo would not move smoothly
			shrink = self.shown_size() / min(clip.width, clip.height)
			if shrink < 1:
				frame = cv2.resize(frame, None, fx = shrink, fy = shrink, interpolation = cv2.INTER_AREA)
		frame = turn_frame(frame, clip.edit)
		if clip.edit.crop_pixels(clip.width, clip.height) and not self.cropping:
			frame = self.crop_frame(frame, clip)
		if clip.is_still():
			frame = zoom_frame(frame, zoom_at(clip.job(), clip.position / max(1, clip.frames - 1)))
		self.show_picture(to_pixmap(color_frame(true_colors(frame, clip.streams), clip)), clip.position)
		self.crop_overlay.update()
		self.draw_overlay.update()

	def shown_size(self) -> float:
		return max(self.preview.width(), self.preview.height()) * self.devicePixelRatioF() * 1.5

	def crop_frame(self, frame, clip : Clip):
		"""the crop of a turned frame, which may be smaller than the clip"""
		x, y, width, height = clip.edit.crop_pixels(clip.width, clip.height)
		turned_width, turned_height = clip.edit.turned_size(clip.width, clip.height)
		across, down = frame.shape[1] / turned_width, frame.shape[0] / turned_height
		left, top = round(x * across), round(y * down)
		return frame[top:max(top + 1, round((y + height) * down)), left:max(left + 1, round((x + width) * across))].copy()

	def show_picture(self, pixmap : QPixmap, index : int) -> None:
		self.preview.set_pixmap(self.on_canvas(self.beside_original(pixmap, index)))

	def beside_original(self, pixmap : QPixmap, index : int) -> QPixmap:
		"""the clip's picture put together with its original's from the same moment"""
		clip = self.clip
		if not clip.side or self.cropping or pixmap.isNull():
			return pixmap
		width, height = pixmap.width(), pixmap.height()
		look = clip.side_look
		frame = clip.side.frame_at(index / clip.fps, self.playing)
		other = QPixmap(width, height)
		other.fill(QColor(0, 0, 0))
		if frame is not None:
			# as large as the clip's own picture is here before it was turned and cropped
			own_width, own_height = clip.edit.size(clip.width, clip.height)
			scale = max(width / own_width, height / own_height)
			frame = turn_frame(fit_frame(frame, max(1, round(clip.width * scale)), max(1, round(clip.height * scale))), clip.edit)
			if clip.edit.crop_pixels(clip.width, clip.height):
				frame = self.crop_frame(frame, clip)
			other = to_pixmap(true_colors(frame, clip.side.streams))
		pictures = [ other, pixmap ] if look.get('first') != 'result' else [ pixmap, other ]
		layout = look.get('layout')
		whole = QPixmap(width * (2 if layout == 'side' else 1), height * (2 if layout == 'stack' else 1))
		painter = QPainter(whole)
		painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
		area = QRectF(0, 0, width, height)
		painter.drawPixmap(area, pictures[0], QRectF(pictures[0].rect()))
		if layout == 'split':
			painter.setClipRect(QRectF(width / 2, 0, width, height))
			painter.drawPixmap(area, pictures[1], QRectF(pictures[1].rect()))
			painter.setClipping(False)
		else:
			painter.drawPixmap(area.translated(width if layout == 'side' else 0, height if layout == 'stack' else 0), pictures[1], QRectF(pictures[1].rect()))
		paint_names(painter, look, QRectF(whole.rect()))
		painter.end()
		return whole

	def on_canvas(self, pixmap : QPixmap) -> QPixmap:
		"""with something drawn on the video a clip of another shape is shown as it is saved, with its bars or its edges cut"""
		job = self.page.job_clips()
		if self.cropping or len(self.page.clips) < 2 or not is_drawn_on(job):
			return pixmap
		width, height = canvas_size(job)
		shape = width / height
		if abs(pixmap.width() / pixmap.height() - shape) < 0.01:
			return pixmap
		wider = pixmap.width() / pixmap.height() > shape
		if job.get('join').get('fit') == 'fill':
			part = QRectF(0, 0, pixmap.height() * shape if wider else pixmap.width(), pixmap.height() if wider else pixmap.width() / shape)
			part.moveCenter(QPointF(pixmap.width() / 2, pixmap.height() / 2))
			return pixmap.copy(part.toRect())
		canvas = QPixmap(pixmap.width() if wider else round(pixmap.height() * shape), round(pixmap.width() / shape) if wider else pixmap.height())
		canvas.fill(QColor(0, 0, 0))
		painter = QPainter(canvas)
		painter.drawPixmap((canvas.width() - pixmap.width()) // 2, (canvas.height() - pixmap.height()) // 2, pixmap)
		painter.end()
		return canvas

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
		elif self.clip:
			self.play()

	def play(self) -> None:
		"""from the playhead when that is kept, else from the next kept part, or from the start again at the end"""
		if not self.player:
			self.make_player()
		ranges, position = self.clip.cuts.ranges(), self.clip.position
		part = next((part for part in ranges if position < part[1] - 1), None) or ranges[0]
		self.playing = True
		self.play_button.setIcon(FluentIcon.PAUSE_BOLD)
		self.play_part(part, position if part[0] <= position < part[1] - 1 else part[0])

	def play_part(self, part : Tuple[int, int], frame : int) -> None:
		self.part = part
		clip = self.clip
		by_clock = clip.is_still() or clip.is_run()
		self.jump = None if by_clock else frame
		self.jump_timer.start()
		self.set_position(frame)
		self.clock_timer.stop()
		self.waiting_frame = None
		if by_clock:
			self.clock_start = frame
			self.clock.start()
			self.clock_timer.start()
			self.show_own_frame()
			if not clip.sound_path:
				self.player.pause()
				return
		source = QUrl.fromLocalFile(clip.sound_path or clip.path)
		if self.player.source() != source:
			self.player.setSource(source)
		self.follow_effects()
		self.player.setPosition(self.play_time(frame))
		self.player.play()

	def on_clock(self) -> None:
		if not self.playing or not self.clip:
			self.clock_timer.stop()
			return
		index = self.clock_start + int(self.clock.elapsed() / 1000 * self.clip.fps * self.clip.effects.get('speed'))
		if index >= self.part[1]:
			self.clock_timer.stop()
			self.play_next()
		elif index != self.clip.position:
			self.set_position(index)
			self.show_own_frame()

	def follow_effects(self) -> None:
		"""plays at the clip's speed and volume, the player cannot go over full volume"""
		if self.player and self.clip:
			self.player.setPlaybackRate(self.clip.effects.get('speed'))
			self.audio_output.setVolume(min(1.0, self.clip.effects.get('volume')))

	def play_next(self) -> None:
		"""a kept part is over: on to the next one, then to the next clip, and at the very end it stops"""
		ranges = self.clip.cuts.ranges()
		later = [ part for part in ranges if part[0] >= self.part[1] ]
		clips = self.page.clips
		if later:
			self.play_part(later[0], later[0][0])
			return
		number = clips.index(self.clip) + 1
		if number < len(clips):
			self.set_position(self.part[1] - 1)
			self.clip = clips[number]
			self.crop_overlay.clip = self.clip
			self.timeline.load(self.clip)
			first = self.clip.cuts.ranges()[0]
			self.clip_played.emit(number)
			self.play_part(first, first[0])
			return
		self.pause()
		self.set_position(self.part[1] - 1)
		self.show_frame()

	def end_jump(self) -> None:
		self.jump = None

	def set_position(self, frame : int) -> None:
		self.clip.position = frame
		self.timeline.update()
		self.draw_overlay.update()
		self.refresh_labels()

	def play_time(self, frame : int) -> int:
		"""the middle of a frame in the player's milliseconds"""
		return int((frame + 0.5) / self.clip.fps * 1000)

	def pause(self) -> None:
		if self.playing:
			self.playing = False
			self.clock_timer.stop()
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
		if self.playing and frame.isValid() and not self.clock_timer.isActive():
			if self.waiting_frame is None:
				QTimer.singleShot(0, self.show_video_frame)
			self.waiting_frame = frame

	def show_video_frame(self) -> None:
		frame, self.waiting_frame = self.waiting_frame, None
		if frame is None or not self.playing or not self.clip:
			return
		# the picture's own time in microseconds, the player's position when it has none
		seconds = frame.startTime() / 1000000 if frame.startTime() >= 0 else self.player.position() / 1000
		index = int(round(seconds * self.clip.fps))
		if self.jump is not None:
			# the player may still hand out pictures from before its jump
			if not self.jump - 1 <= index <= self.jump + self.clip.fps:
				return
			self.jump = None
		if index >= self.part[1]:
			self.play_next()
			return
		image = frame.toImage()
		if not image.isNull():
			self.show_picture(self.edit_image(image), index)
		self.set_position(min(max(self.part[0], index), self.part[1] - 1))

	def edit_image(self, image : QImage) -> QPixmap:
		"""the player's picture made smaller the quick way, the preview's smooth scaling is too slow for 4K, then turned, cropped and colored"""
		edit = self.clip.edit
		size = self.shown_size()
		if min(image.width(), image.height()) > size:
			image = image.scaled(int(image.width() * size / min(image.width(), image.height())), int(size), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation)
		if edit.rotate:
			image = image.transformed(QTransform().rotate(edit.rotate))
		if edit.flip_h or edit.flip_v:
			image = image.mirrored(edit.flip_h, edit.flip_v)
		if edit.box and not self.cropping:
			x, y, width, height = edit.box
			image = image.copy(round(x * image.width()), round(y * image.height()), max(1, round(width * image.width())), max(1, round(height * image.height())))
		if color_values(self.clip.effects) != (0, 1, 1):
			image = image.convertToFormat(QImage.Format.Format_BGR888)
			frame = numpy.frombuffer(image.constBits(), numpy.uint8).reshape(image.height(), image.bytesPerLine())[:, :image.width() * 3].reshape(image.height(), image.width(), 3)
			return to_pixmap(color_frame(frame, self.clip))
		return QPixmap.fromImage(image)

	def on_media_status(self, status) -> None:
		from PySide6.QtMultimedia import QMediaPlayer

		if status == QMediaPlayer.MediaStatus.LoadedMedia and self.playing:
			# a jump asked for before the file was open is lost
			self.player.setPosition(self.play_time(self.clip.position))
		elif status == QMediaPlayer.MediaStatus.EndOfMedia and self.playing and not self.clock_timer.isActive():
			# not from inside the player's own signal, the next clip changes its file
			QTimer.singleShot(0, lambda: self.play_next() if self.playing else None)

	def on_player_error(self, error, text : str) -> None:
		if self.playing and not self.clock_timer.isActive():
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


def format_speed(speed : float) -> str:
	return '%g×' % speed


class ButtonLine(QWidget):
	"""a name and a few buttons beside it"""

	def __init__(self, name : str, buttons : List[Tuple[str, str, Callable[[], None]]], parent : QWidget) -> None:
		super().__init__(parent)
		layout = QHBoxLayout(self)
		layout.setContentsMargins(0, 0, 0, 0)
		layout.setSpacing(6)
		layout.addWidget(BodyLabel(name, self), 1)
		for text, tip, action in buttons:
			button = PushButton(text, self)
			button.setToolTip(tip)
			button.installEventFilter(ToolTipFilter(button))
			button.clicked.connect(action)
			layout.addWidget(button)


class FileLine(QWidget):
	"""a file with a button to choose it and one to take it out. accept looks at a chosen file and says whether it can be used"""
	changed = Signal()

	def __init__(self, page : 'EditorPage', parent : QWidget, name : str, tips : Tuple[str, str], title : str, extensions : List[str], folder_key : str, accept : Callable[[str], bool]) -> None:
		super().__init__(parent)
		self.page = page
		self.path = ''
		self.title, self.extensions, self.folder_key, self.accept = title, extensions, folder_key, accept
		layout = QHBoxLayout(self)
		layout.setContentsMargins(0, 0, 0, 0)
		layout.setSpacing(6)
		layout.addWidget(BodyLabel(name, self))
		self.file_label = CaptionLabel('', self)
		self.file_label.setTextColor(*GRAY)
		self.file_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
		self.file_label.setMinimumWidth(1)
		self.file_label.installEventFilter(ToolTipFilter(self.file_label))
		layout.addWidget(self.file_label, 1)
		self.remove_button = tool_button(FluentIcon.CLOSE, tips[1], self)
		self.remove_button.clicked.connect(lambda: self.set_path(''))
		layout.addWidget(self.remove_button)
		self.choose_button = PushButton('Choose', self)
		self.choose_button.setToolTip(tips[0])
		self.choose_button.installEventFilter(ToolTipFilter(self.choose_button))
		self.choose_button.clicked.connect(self.browse)
		layout.addWidget(self.choose_button)
		self.show_name()

	def browse(self) -> None:
		path = choose_file(self.page, self.title, self.extensions, self.folder_key)
		if path:
			self.use(path)

	def use(self, path : str) -> None:
		if self.accept(path):
			self.page.session.config.set(self.folder_key, os.path.dirname(path))
			self.set_path(path)

	def set_path(self, path : str) -> None:
		if path != self.path:
			self.path = path
			self.show_name()
			self.changed.emit()

	def show_path(self, path : str) -> None:
		"""another clip's file, which is no change"""
		self.path = path
		self.show_name()

	def show_name(self) -> None:
		name = os.path.basename(self.path)
		self.file_label.setText(self.file_label.fontMetrics().elidedText(name, Qt.TextElideMode.ElideMiddle, 110))
		self.file_label.setToolTip(self.path)
		self.remove_button.setEnabled(bool(self.path))


def choose_file(page : 'EditorPage', title : str, extensions : List[str], folder_key : str) -> str:
	folder = page.session.config.get(folder_key) or page.session.config.get('last_editor_folder') or os.path.expanduser('~')
	path, _ = QFileDialog.getOpenFileName(page, title, folder, '%s (%s);;All files (*)' % (title.replace('Choose ', '').capitalize(), ' '.join('*' + ext for ext in extensions)))
	return os.path.normpath(path) if path else ''


class ItemRow(QWidget):
	"""a text or a logo in the list: click it to work on it, X takes it out"""

	def __init__(self, page : 'EditorPage', item : Item, parent : QWidget) -> None:
		super().__init__(parent)
		self.page = page
		self.item = item
		self.setFixedHeight(36)
		self.setCursor(Qt.CursorShape.PointingHandCursor)
		layout = QHBoxLayout(self)
		layout.setContentsMargins(10, 0, 2, 0)
		icon = IconWidget(FluentIcon.FONT if item.kind == 'text' else FluentIcon.PHOTO, self)
		icon.setFixedSize(15, 15)
		layout.addWidget(icon)
		self.label = elastic(BodyLabel(item.name(), self))
		layout.addWidget(self.label, 1)
		self.remove_button = tool_button(FluentIcon.CLOSE, 'Take it off the video', self)
		self.remove_button.clicked.connect(lambda: page.remove_item(item))
		layout.addWidget(self.remove_button)

	def mousePressEvent(self, event) -> None:
		if event.button() == Qt.MouseButton.LeftButton:
			self.page.pick_item(self.item)

	def paintEvent(self, event) -> None:
		painter = QPainter(self)
		painter.setRenderHint(QPainter.RenderHint.Antialiasing)
		tone = 255 if isDarkTheme() else 0
		chosen = self.item is self.page.item
		painter.setPen(QPen(themeColor(), 1.6) if chosen else QPen(QColor(tone, tone, tone, 30), 1))
		painter.setBrush(QColor(tone, tone, tone, 22 if chosen else 8))
		painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 5, 5)


class EditPanel(QWidget):
	"""what is done to the clips: how they are joined, the current clip's crop, speed and steadying, and the sound"""
	# the join changed, or a picture did
	join_changed = Signal()
	picture_changed = Signal()
	DEFAULTS = { 'style': 'fade', 'seconds': 0.5, 'fit': 'bars' }

	def __init__(self, page : 'EditorPage') -> None:
		super().__init__(page)
		self.page = page
		stored = page.session.config.get('editor_edit') or {}
		layout = QVBoxLayout(self)
		# room for the scroll bar beside the groups
		layout.setContentsMargins(0, 0, 12, 0)
		layout.setSpacing(10)
		self.all_line = OptionLine('Apply to All Clips', self, hint = 'Crop, speed, steady, picture and clip volume')
		self.all_line.changed.connect(lambda: self.change(lambda clip: None))
		layout.addWidget(self.all_line)
		self.create_image_card(stored.get('images_open') is not False)
		layout.addWidget(self.image_card)
		self.join_card = CollapsibleCard('Join', '', FluentIcon.LINK, stored.get('join_open') is not False, self)
		self.lines =\
		{
			'style': OptionLine('Between Clips', self.join_card, [ ('cut', 'Straight cut'), ('fade', 'Fade'), ('black', 'Fade through black') ]),
			'seconds': OptionLine('Fade Length', self.join_card, [ (0.25, '0.25 s'), (0.5, '0.5 s'), (1.0, '1 s'), (1.5, '1.5 s'), (2.0, '2 s') ]),
			'fit': OptionLine('Different Sizes', self.join_card, [ ('bars', 'Fit, black bars'), ('fill', 'Fill, cut the edges') ])
		}
		self.join_card.body_layout.setSpacing(10)
		for name, line in self.lines.items():
			line.control.setFixedWidth(170)
			line.set_value(stored.get(name, self.DEFAULTS[name]))
			line.changed.connect(self.on_join_changed)
			self.join_card.add_widget(line)
		layout.addWidget(self.join_card)
		self.create_side_card(bool(stored.get('side_open')), stored)
		layout.addWidget(self.side_card)

		self.crop_card = CollapsibleCard('Crop & Rotate', '', FluentIcon.ROTATE, stored.get('crop_open') is not False, self)
		self.crop_card.body_layout.setSpacing(10)
		self.shape_line = OptionLine('Shape', self.crop_card, [ ('', 'Original'), ('free', 'Free'), ('16:9', '16:9 (Wide)'), ('9:16', '9:16 (Phone)'), ('1:1', '1:1 (Square)'), ('4:5', '4:5'), ('4:3', '4:3') ])
		self.shape_line.control.setFixedWidth(170)
		self.shape_line.changed.connect(lambda: self.change(lambda clip: clip.edit.set_shape(self.shape_line.value(), clip.width, clip.height)))
		self.rotate_line = ButtonLine('Rotate', [ ('Left', 'A quarter turn to the left', lambda: self.turn(False)), ('Right', 'A quarter turn to the right', lambda: self.turn(True)) ], self.crop_card)
		self.flip_line = ButtonLine('Flip', [ ('Sideways', 'Swap left and right, like a mirror', lambda: self.flip(True)), ('Upside Down', 'Swap top and bottom', lambda: self.flip(False)) ], self.crop_card)
		self.reset_button = PushButton(FluentIcon.CANCEL, 'Reset', self.crop_card)
		self.reset_button.clicked.connect(self.reset)
		for widget in [ self.shape_line, self.rotate_line, self.flip_line, self.reset_button ]:
			self.crop_card.add_widget(widget)
		layout.addWidget(self.crop_card)

		self.speed_card = CollapsibleCard('Speed', '', FluentIcon.SPEED_HIGH, bool(stored.get('speed_open')), self)
		self.steady_card = CollapsibleCard('Steady', '', FluentIcon.MOVE, bool(stored.get('steady_open')), self)
		self.picture_card = CollapsibleCard('Picture', '', FluentIcon.BRIGHTNESS, bool(stored.get('picture_open')), self)
		self.sound_card = CollapsibleCard('Sound', '', FluentIcon.VOLUME, bool(stored.get('sound_open')), self)
		# what belongs to one clip, by its name in EFFECTS
		self.effect_lines =\
		{
			'speed': OptionLine('Speed', self.speed_card, [ (speed, '%s%s' % (format_speed(speed), note)) for speed, note in [ (0.25, ' (Slow)'), (0.5, ' (Slow)'), (0.75, ' (Slow)'), (1.0, ' (Normal)'), (1.25, ' (Fast)'), (1.5, ' (Fast)'), (2.0, ' (Fast)'), (4.0, ' (Fast)') ] ]),
			'smooth': OptionLine('Smooth Slow Motion', self.speed_card, hint = 'Makes the frames in between. Slow to save.'),
			'pitch': OptionLine('Keep Voice Pitch', self.speed_card),
			'steady': OptionLine('Steady a Shaky Video', self.steady_card, [ ('off', 'Off'), ('light', 'Light'), ('medium', 'Medium'), ('strong', 'Strong') ], 'Shows in the saved video'),
			'edges': OptionLine('Edges', self.steady_card, [ ('zoom', 'Zoom in a little'), ('black', 'Black edges') ]),
			'brightness': SliderLine('Brightness', self.picture_card),
			'contrast': SliderLine('Contrast', self.picture_card),
			'color': SliderLine('Color', self.picture_card),
			'sharpen': OptionLine('Sharpen', self.picture_card, [ ('off', 'Off'), ('light', 'Light'), ('strong', 'Strong') ], 'Shows in the saved video'),
			'grain': OptionLine('Reduce Grain', self.picture_card, [ ('off', 'Off'), ('light', 'Light'), ('strong', 'Strong') ], 'For dark, speckled video'),
			'stripes': OptionLine('Remove Stripes', self.picture_card, hint = 'For old camcorder and TV video'),
			'volume': OptionLine('Clip Volume', self.sound_card, [ (0.0, 'Mute'), (0.25, '25%'), (0.5, '50%'), (0.75, '75%'), (1.0, '100%'), (1.5, '150%'), (2.0, '200%') ])
		}
		# what belongs to the sound of the whole video, by its name in SOUND. not kept for the next video, which would sound different unasked
		self.sound_lines =\
		{
			'noise': OptionLine('Reduce Noise', self.sound_card, [ ('off', 'Off'), ('light', 'Light'), ('strong', 'Strong') ], 'Hiss, hum and wind'),
			'even': OptionLine('Even Out Volume', self.sound_card, hint = 'Quiet and loud clips sound alike'),
			'fade': OptionLine('Fade In & Out', self.sound_card, [ (0.0, 'Off'), (0.5, '0.5 s'), (1.0, '1 s'), (2.0, '2 s') ]),
			'keep': OptionLine('Video Sound', self.sound_card, [ (True, 'Keep, music under it'), (False, 'Replace with music') ]),
			'music_volume': OptionLine('Music Volume', self.sound_card, [ (0.1, '10%'), (0.25, '25%'), (0.5, '50%'), (0.75, '75%'), (1.0, '100%') ])
		}
		self.music_line = FileLine(page, self.sound_card, 'Music', ('Choose a music file. It starts over until the video ends', 'No music, the file itself stays'), 'Choose music', sorted(AUDIO_EXTENSIONS), 'last_music_folder', self.accept_music)
		self.music_line.changed.connect(self.on_sound_changed)
		for name, line in self.effect_lines.items():
			line.set_value(EFFECTS[name])
			line.changed.connect(lambda name = name: self.change(lambda clip: clip.effects.update({ name: self.effect_lines[name].value() })))
		for name, line in self.sound_lines.items():
			line.set_value(SOUND[name])
			line.changed.connect(self.on_sound_changed)
		effects, sounds = self.effect_lines, self.sound_lines
		self.look_button = PushButton(FluentIcon.CANCEL, 'Reset', self.picture_card)
		self.look_button.clicked.connect(lambda: self.change(lambda clip: clip.effects.update({ name: EFFECTS[name] for name in PICTURE })))
		for card, lines in [ (self.speed_card, [ effects['speed'], effects['smooth'], effects['pitch'] ]), (self.steady_card, [ effects['steady'], effects['edges'] ]), (self.picture_card, [ effects[name] for name in PICTURE ] + [ self.look_button ]), (self.sound_card, [ effects['volume'], sounds['noise'], sounds['even'], sounds['fade'], self.music_line, sounds['keep'], sounds['music_volume'] ]) ]:
			card.body_layout.setSpacing(10)
			for line in lines:
				if isinstance(line, OptionLine) and not line.is_switch:
					line.control.setFixedWidth(170)
				card.add_widget(line)
			layout.addWidget(card)
		self.create_text_card(bool(stored.get('text_open')))
		self.create_subtitle_card(bool(stored.get('subtitles_open')), stored)
		layout.addWidget(self.text_card)
		layout.addWidget(self.subtitle_card)
		layout.addStretch(1)
		self.cards = { 'images_open': self.image_card, 'side_open': self.side_card, 'join_open': self.join_card, 'crop_open': self.crop_card, 'speed_open': self.speed_card, 'steady_open': self.steady_card, 'picture_open': self.picture_card, 'sound_open': self.sound_card, 'text_open': self.text_card, 'subtitles_open': self.subtitle_card }
		for card in self.cards.values():
			card.toggled.connect(self.store)
		self.text_card.toggled.connect(lambda _: self.page.video_card.refresh_drawn())
		self.crop_card.toggled.connect(lambda _: self.page.video_card.refresh_crop())

	def create_image_card(self, opened : bool) -> None:
		self.image_card = CollapsibleCard('Images', '', FluentIcon.PHOTO, opened, self)
		self.image_card.body_layout.setSpacing(10)
		self.image_lines =\
		{
			'use': OptionLine('Use As', self.image_card, [ ('video', 'One video'), ('slides', 'A slideshow') ], 'These images are numbered'),
			'seconds': OptionLine('Show For', self.image_card, [ (seconds, '%s s' % format_fps(seconds)) for seconds in [ 0.5, 1.0, 2.0, 3.0, 4.0, 5.0, 7.0, 10.0, 15.0, 30.0 ] ]),
			'zoom': OptionLine('Slow Zoom', self.image_card, [ ('off', 'Off'), ('in', 'In'), ('out', 'Out'), ('both', 'In, then out') ], 'So a still image moves a little'),
			'all': OptionLine('Same for All Images', self.image_card),
			'fps': OptionLine('Frame Rate', self.image_card, [ (rate, '%s fps' % format_fps(rate)) for rate in RUN_RATES ])
		}
		self.run_sound_line = FileLine(self.page, self.image_card, 'Sound', ('Choose the video these frames are from, or a sound file', 'No sound, the file itself stays'), 'Choose sound', sorted(VIDEO_EXTENSIONS - { '.gif' }) + sorted(AUDIO_EXTENSIONS), 'last_music_folder', self.accept_sound)
		for name, line in self.image_lines.items():
			if not line.is_switch:
				line.control.setFixedWidth(170)
			line.changed.connect(lambda name = name: self.on_image_changed(name))
			self.image_card.add_widget(line)
		self.image_lines['all'].set_value(True)
		self.run_sound_line.changed.connect(self.on_run_sound_changed)
		self.image_card.add_widget(self.run_sound_line)

	def on_image_changed(self, name : str) -> None:
		clip, value = self.page.video_card.clip, self.image_lines[name].value()
		if not clip:
			return
		if name == 'use':
			self.page.use_images(clip, value)
			return
		if name == 'fps':
			clip.fps = value
			self.page.session.config.set('editor_run_fps', value)
		elif name == 'seconds':
			clip.seconds = value
		elif name == 'zoom':
			clip.zoom = value
		self.share_images(clip)
		self.page.fit_lengths()
		self.picture_changed.emit()

	def share_images(self, clip : Clip) -> None:
		if clip.is_still() and self.image_lines['all'].value():
			for other in self.page.clips:
				if other.is_still() and other is not clip:
					other.seconds, other.zoom = clip.seconds, clip.zoom

	def on_run_sound_changed(self) -> None:
		clip = self.page.video_card.clip
		if clip and clip.is_run():
			clip.sound_path = self.run_sound_line.path
			opened = open_video(clip.sound_path) if media_kind(clip.sound_path) == 'video' else None
			if opened:
				# the frames of this very video play at its own rate again
				reader = opened[0]
				rate = min(RUN_RATES, key = lambda one: abs(one - reader.fps))
				if abs(rate - reader.fps) < 0.01 and abs(reader.frame_count - clip.frames) <= 2:
					clip.fps = rate
				reader.release()
			self.picture_changed.emit()

	def create_side_card(self, opened : bool, stored : Dict[str, Any]) -> None:
		self.side_card = CollapsibleCard('Side by Side', '', FluentIcon.LAYOUT, opened, self)
		self.side_card.body_layout.setSpacing(10)
		self.found_original : Optional[Original] = None
		self.side_line = FileLine(self.page, self.side_card, 'Original', ('Choose the video this clip was made from, or any other to compare it with', 'No original beside it, the file itself stays'), 'Choose the original', sorted(VIDEO_EXTENSIONS), 'last_original_folder', self.accept_original)
		self.side_line.changed.connect(self.on_original_chosen)
		self.side_card.add_widget(self.side_line)
		self.studio_result_button = PushButton(FluentIcon.PHOTO, 'Use Last Studio Result', self.side_card)
		self.studio_result_button.installEventFilter(DisabledToolTipFilter(self.studio_result_button))
		self.studio_result_button.clicked.connect(self.page.use_studio_result)
		self.side_card.add_widget(self.studio_result_button)
		self.side_lines =\
		{
			'layout': OptionLine('Layout', self.side_card, [ ('side', 'Side by side'), ('stack', 'One above the other'), ('split', 'Split down the middle') ]),
			'first': OptionLine('First', self.side_card, [ ('original', 'Original'), ('result', 'Result') ], 'On the left, or on top'),
			'names': OptionLine('Names on the Picture', self.side_card),
			'sound': OptionLine('Sound From', self.side_card, [ ('result', 'Result'), ('original', 'Original') ])
		}
		for name, line in self.side_lines.items():
			if not line.is_switch:
				line.control.setFixedWidth(170)
			line.set_value(stored.get('side_' + name, SIDE[name]))
			line.changed.connect(self.on_side_look)
			self.side_card.add_widget(line)

	def accept_original(self, path : str) -> bool:
		opened = open_video(path)
		self.found_original = Original(path, *opened) if opened else None
		if not opened:
			self.page.session.notify.emit('error', 'Could not open the original', '%s holds no video that can be read.' % os.path.basename(path))
		return bool(opened)

	def on_original_chosen(self) -> None:
		clip = self.page.video_card.clip
		if clip:
			if clip.side:
				clip.side.reader.release()
			clip.side = self.found_original if self.side_line.path else None
			self.found_original = None
			if clip.side:
				clip.side.start = self.page.studio_start(clip.path, clip.side)
			self.refresh()
			self.picture_changed.emit()

	def side_look(self) -> Dict[str, Any]:
		return { name: line.value() for name, line in self.side_lines.items() }

	def on_side_look(self) -> None:
		self.store()
		self.picture_changed.emit()

	def create_text_card(self, opened : bool) -> None:
		self.text_card = CollapsibleCard('Text & Logo', '', FluentIcon.FONT, opened, self)
		self.text_card.body_layout.setSpacing(10)
		self.item_list = QWidget(self.text_card)
		self.item_layout = QVBoxLayout(self.item_list)
		self.item_layout.setContentsMargins(0, 0, 0, 0)
		self.item_layout.setSpacing(8)
		self.item_rows : List[ItemRow] = []
		self.text_card.add_widget(self.item_list)
		row = QWidget(self.text_card)
		row_layout = QHBoxLayout(row)
		row_layout.setContentsMargins(0, 0, 0, 0)
		row_layout.setSpacing(8)
		self.add_text_button = PushButton(FluentIcon.ADD, 'Add Text', row)
		self.add_text_button.clicked.connect(lambda: self.page.add_item(Item('text', 'Your text')))
		self.add_logo_button = PushButton(FluentIcon.ADD, 'Add Logo', row)
		self.add_logo_button.clicked.connect(self.browse_logo)
		for button in [ self.add_text_button, self.add_logo_button ]:
			row_layout.addWidget(button, 1)
		self.text_card.add_widget(row)
		# what belongs to the picked one, hidden while there is none
		self.item_options = QWidget(self.text_card)
		options = QVBoxLayout(self.item_options)
		options.setContentsMargins(0, 0, 0, 0)
		options.setSpacing(10)
		self.text_edit = LineEdit(self.item_options)
		self.text_edit.setPlaceholderText('Type the text')
		self.text_edit.textEdited.connect(lambda text: self.change_item(text = text))
		options.addWidget(self.text_edit)
		self.item_lines =\
		{
			'color': OptionLine('Color', self.item_options, [ (name, name.capitalize()) for name in COLORS ]),
			'back': OptionLine('Behind It', self.item_options, [ ('shadow', 'Shadow'), ('box', 'Dark box'), ('none', 'Nothing') ]),
			'shows': OptionLine('Shows', self.item_options, [ ('whole', 'Whole video'), ('clip', 'This clip'), ('first', 'First 5 s'), ('last', 'Last 5 s') ])
		}
		for name, line in self.item_lines.items():
			line.control.setFixedWidth(170)
			line.changed.connect(lambda name = name: self.change_item(**{ name: self.item_lines[name].value() }))
			options.addWidget(line)
		self.text_card.add_widget(self.item_options)

	def create_subtitle_card(self, opened : bool, stored : Dict[str, Any]) -> None:
		self.subtitle_card = CollapsibleCard('Subtitles', '', FluentIcon.CHAT, opened, self)
		self.subtitle_card.body_layout.setSpacing(10)
		self.found_cues : List[Tuple[float, float, str]] = []
		self.subtitle_line = FileLine(self.page, self.subtitle_card, 'File for This Clip', ('Choose a subtitle file made for this clip, its times follow your cuts', 'No subtitles, the file itself stays'), 'Choose subtitles', list(SUBTITLE_FORMATS), 'last_subtitle_folder', self.accept_subtitles)
		self.subtitle_line.changed.connect(self.on_subtitles_chosen)
		self.subtitle_card.add_widget(self.subtitle_line)
		self.subtitle_lines =\
		{
			'how': OptionLine('How', self.subtitle_card, [ ('picture', 'Part of the picture'), ('track', 'Can be turned off') ], 'Follows your cuts'),
			'size': OptionLine('Size', self.subtitle_card, [ ('small', 'Small'), ('medium', 'Medium'), ('large', 'Large') ]),
			'place': OptionLine('Place', self.subtitle_card, [ ('bottom', 'Bottom'), ('top', 'Top') ])
		}
		for name, line in self.subtitle_lines.items():
			line.control.setFixedWidth(170)
			line.set_value(stored.get('subtitle_' + name, SUBTITLES[name]))
			line.changed.connect(self.on_subtitle_look)
			self.subtitle_card.add_widget(line)

	def accept_music(self, path : str) -> bool:
		return self.accept_sound(path, 'as music')

	def accept_sound(self, path : str, use : str = 'for the sound') -> bool:
		if probe_streams(path).get('audio'):
			return True
		self.page.session.notify.emit('error', 'No sound in this file', '%s cannot be used %s.' % (os.path.basename(path), use))
		return False

	def accept_subtitles(self, path : str) -> bool:
		self.found_cues = read_subtitles(path)
		if not self.found_cues:
			self.page.session.notify.emit('error', 'No subtitles in this file', '%s holds no lines that can be read.' % os.path.basename(path))
		return bool(self.found_cues)

	def on_subtitles_chosen(self) -> None:
		clip = self.page.video_card.clip
		if clip:
			clip.subtitles = self.subtitle_line.path
			clip.cues = self.found_cues if clip.subtitles else []
			self.refresh()
			self.picture_changed.emit()

	def subtitle_look(self) -> Dict[str, Any]:
		return { name: line.value() for name, line in self.subtitle_lines.items() }

	def on_subtitle_look(self) -> None:
		self.store()
		self.refresh()
		self.picture_changed.emit()

	def browse_logo(self) -> None:
		path = choose_file(self.page, 'Choose a logo', LOGO_EXTENSIONS, 'last_logo_folder')
		if path:
			self.add_logo(path)

	def add_logo(self, path : str) -> None:
		item = Item('logo', path = path)
		if not item.image:
			self.page.session.notify.emit('error', 'Not a picture', '%s cannot be used as a logo.' % os.path.basename(path))
			return
		self.page.session.config.set('last_logo_folder', os.path.dirname(path))
		self.page.add_item(item)

	def change_item(self, **changes) -> None:
		item = self.page.item
		if item:
			for name, value in changes.items():
				setattr(item, name, value)
			if 'shows' in changes:
				item.clip = self.page.video_card.clip
			self.refresh_items()
			self.page.video_card.refresh_drawn()
			self.page.refresh_output()

	def refresh_items(self) -> None:
		"""the list, and what can be set for the picked one"""
		items, item = self.page.items, self.page.item
		if [ row.item for row in self.item_rows ] != items:
			for row in self.item_rows:
				self.item_layout.removeWidget(row)
				row.hide()
				row.deleteLater()
			self.item_rows = [ ItemRow(self.page, one, self.item_list) for one in items ]
			for row in self.item_rows:
				self.item_layout.addWidget(row)
		for row in self.item_rows:
			row.label.setText(row.item.name())
			row.update()
		self.item_list.setVisible(bool(items))
		self.item_options.setVisible(item is not None)
		self.text_card.set_subtitle('(%d) %s' % (len(items), 'item' if len(items) == 1 else 'items') if items else '')
		if not item:
			return
		is_text = item.kind == 'text'
		self.text_edit.setEnabled(is_text)
		if self.text_edit.text() != (item.text if is_text else item.name()):
			self.text_edit.setText(item.text if is_text else item.name())
		for name, line in self.item_lines.items():
			line.set_value(getattr(item, name))
		for name in [ 'color', 'back' ]:
			self.item_lines[name].lock('' if is_text else 'Only for text')
		clips = self.page.clips
		clip_name = 'This clip' if len(clips) < 2 or item.shows != 'clip' or item.clip not in clips or item.clip is self.page.video_card.clip else 'Clip (%d)' % (clips.index(item.clip) + 1)
		self.item_lines['shows'].fill([ ('whole', 'Whole video'), ('clip', clip_name), ('first', 'First 5 s'), ('last', 'Last 5 s') ])

	def store(self, *_) -> None:
		stored = { name: line.wanted for name, line in self.lines.items() }
		stored.update({ 'subtitle_' + name: line.wanted for name, line in self.subtitle_lines.items() })
		stored.update({ 'side_' + name: line.wanted for name, line in self.side_lines.items() })
		stored.update({ name: not card.body.isHidden() for name, card in self.cards.items() })
		self.page.session.config.set('editor_edit', stored)

	def is_crop_open(self) -> bool:
		return not self.crop_card.body.isHidden()

	def join(self) -> Dict[str, Any]:
		return { name: line.value() for name, line in self.lines.items() }

	def mix(self) -> Dict[str, Any]:
		"""the sound of the whole video, see SOUND"""
		return dict({ name: line.value() for name, line in self.sound_lines.items() }, music = self.music_line.path)

	def on_sound_changed(self) -> None:
		self.refresh()
		self.join_changed.emit()

	def start_over(self) -> None:
		"""the sound choices, texts and logos belong to the videos that were on the page"""
		for name, line in self.sound_lines.items():
			line.set_value(SOUND[name])
		self.music_line.set_path('')
		self.page.items, self.page.item = [], None

	def on_join_changed(self) -> None:
		self.store()
		self.refresh()
		self.join_changed.emit()

	def change(self, action : Callable[[Clip], None]) -> None:
		"""does something to the current clip's picture, and with Apply to All Clips on, gives every clip the same. speed, steadying and volume go the same way"""
		clip = self.page.video_card.clip
		if clip:
			action(clip)
			self.share(clip)
			self.refresh()
			self.picture_changed.emit()

	def share(self, clip : Clip) -> None:
		if self.applies_to_all():
			for other in self.page.clips:
				if other is not clip:
					other.edit.copy_from(clip.edit, other.width, other.height)
					if clip.is_still() or other.is_still():
						# an image has no speed or sound to give or to take
						other.effects.update({ name: clip.effects.get(name) for name in PICTURE if name != 'stripes' })
					else:
						other.effects = dict(clip.effects)

	def applies_to_all(self) -> bool:
		return len(self.page.clips) > 1 and self.all_line.value()

	def turn(self, clockwise : bool) -> None:
		self.change(lambda clip: clip.edit.turn(clockwise, clip.width, clip.height))

	def flip(self, sideways : bool) -> None:
		self.change(lambda clip: clip.edit.flip(sideways))

	def reset(self) -> None:
		def start_over(clip : Clip) -> None:
			clip.edit = PictureEdit()
		self.change(start_over)

	def on_box_dragged(self) -> None:
		self.change(lambda clip: None)

	def refresh_images(self, clip : Optional[Clip]) -> None:
		"""what can be set for the current image, or for the numbered ones that make up the current clip"""
		still, run = bool(clip) and clip.is_still(), bool(clip) and clip.is_run()
		self.image_card.setVisible(still or run)
		if not still and not run:
			return
		lines = self.image_lines
		count = len(clip.run) if run else len([ one for one in self.page.clips if one.is_still() ])
		self.image_card.set_subtitle('(%s) %simage%s' % (format(count, ','), 'numbered ' if run else '', '' if count == 1 else 's'))
		lines['use'].setVisible(bool(clip.run))
		lines['use'].set_value('video' if run else 'slides')
		lines['use'].lock('A slideshow holds up to (%d) images' % MAX_PARTS if run and len(clip.run) > MAX_PARTS else '')
		for name in [ 'seconds', 'zoom' ]:
			lines[name].setVisible(still)
			lines[name].set_value(getattr(clip, name))
		lines['all'].setVisible(still and count > 1)
		lines['fps'].setVisible(run)
		self.run_sound_line.setVisible(run)
		if run:
			lines['fps'].set_value(clip.fps)
			lines['fps'].hint = '(%s) images make %s' % (format(count, ','), format_seconds(count / clip.fps))
			lines['fps'].lock('')
			self.run_sound_line.show_path(clip.sound_path)

	def refresh_side(self, clip : Optional[Clip]) -> None:
		self.side_card.setVisible(not clip or not clip.is_still())
		side = clip.side if clip else None
		self.side_line.show_path(side.path if side else '')
		self.side_line.choose_button.setEnabled(clip is not None)
		self.side_card.set_subtitle(self.side_line.file_label.text())
		found = self.page.studio_result
		self.studio_result_button.setEnabled(bool(found))
		self.studio_result_button.setToolTip('Opens %s with its original beside it' % os.path.basename(found[0]) if found else 'For a video that Studio makes from now on')
		without = '' if any(one.side for one in self.page.clips) else 'Choose the original first'
		for line in self.side_lines.values():
			line.lock(without)

	def refresh(self) -> None:
		clips, clip = self.page.clips, self.page.video_card.clip
		self.refresh_images(clip)
		self.refresh_side(clip)
		# with one clip there is nothing to join
		self.join_card.setVisible(len(clips) > 1)
		self.join_card.set_subtitle('(%d) clips' % len(clips))
		self.lines['seconds'].lock('' if self.lines['style'].value() != 'cut' else 'Only for a fade')
		sizes = [ framed_size(one.job()) for one in clips ]
		same = len({ round(width / height, 2) for width, height in sizes }) <= 1
		self.lines['fit'].lock('All clips have the same shape' if same else '')
		self.all_line.setVisible(len(clips) > 1)
		self.crop_card.setEnabled(clip is not None)
		edit = clip.edit if clip else PictureEdit()
		self.shape_line.set_value(edit.shape)
		self.reset_button.setEnabled(not edit.is_plain())
		notes = [ 'Free' if edit.shape == 'free' else edit.shape ] if edit.shape else []
		notes += [ 'turned' ] if edit.rotate else []
		notes += [ 'flipped' ] if edit.flip_h or edit.flip_v else []
		self.crop_card.set_subtitle('  ·  '.join(notes))

		effects, lines = clip.effects if clip else EFFECTS, self.effect_lines
		for card in [ self.speed_card, self.steady_card, self.picture_card, self.sound_card, self.text_card, self.subtitle_card ]:
			card.setEnabled(clip is not None)
		for name, line in lines.items():
			line.set_value(effects.get(name))
		silent = bool(clip) and clip.is_silent()
		all_silent = bool(clips) and all(other.is_silent() for other in clips)
		still = bool(clip) and clip.is_still()
		self.speed_card.setVisible(not still)
		self.steady_card.setVisible(not still)
		lines['stripes'].lock('Only for a video' if still else '')
		music = self.music_line.path
		replaced = 'The music replaces it' if music and not self.sound_lines['keep'].value() and not all_silent else ''
		lines['smooth'].lock('' if effects.get('speed') < 1 else 'Only for slow motion')
		lines['pitch'].lock('This clip has no sound' if silent else replaced or ('' if effects.get('speed') != 1 else 'Only when the speed changes'))
		lines['edges'].lock('' if effects.get('steady') != 'off' else 'Only when steadying')
		lines['volume'].lock('This clip has no sound' if silent else replaced)
		no_sound = 'No clip has sound' if all_silent else replaced
		self.sound_lines['noise'].lock(no_sound)
		self.sound_lines['even'].lock(no_sound)
		self.sound_lines['fade'].lock('No clip has sound' if all_silent and not music else '')
		self.sound_lines['keep'].lock('Choose music first' if not music else 'No clip has sound' if all_silent else '')
		self.sound_lines['music_volume'].lock('' if music else 'Choose music first')
		self.speed_card.set_subtitle(format_speed(effects.get('speed')) if effects.get('speed') != 1 else '')
		self.steady_card.set_subtitle(effects.get('steady').capitalize() if effects.get('steady') != 'off' else '')
		notes = [ 'music' ] if music else []
		notes += [ 'less noise' ] if self.sound_lines['noise'].value() != 'off' and not no_sound else []
		notes += [ 'evened out' ] if self.sound_lines['even'].value() and not no_sound else []
		self.sound_card.set_subtitle('  ·  '.join(notes))
		self.page.video_card.follow_effects()

		self.look_button.setEnabled(any(effects.get(name) != EFFECTS[name] for name in PICTURE))
		notes = [ 'brighter' if effects.get('brightness') > 0 else 'darker' ] if effects.get('brightness') else []
		notes += [ 'contrast' ] if effects.get('contrast') else []
		notes += [ 'color' ] if effects.get('color') else []
		notes += [ 'sharper' ] if effects.get('sharpen') != 'off' else []
		notes += [ 'less grain' ] if effects.get('grain') != 'off' else []
		notes += [ 'no stripes' ] if effects.get('stripes') else []
		self.picture_card.set_subtitle('  ·  '.join(notes) if len(notes) < 3 else '(%d) changes' % len(notes))
		self.refresh_items()
		self.subtitle_line.show_path(clip.subtitles if clip else '')
		self.subtitle_card.set_subtitle(self.subtitle_line.file_label.text())
		without = '' if any(other.cues for other in clips) else 'Choose a file first'
		self.subtitle_lines['how'].lock(without)
		track = 'The video player decides' if self.subtitle_lines['how'].value() == 'track' else ''
		self.subtitle_lines['size'].lock(without or track)
		self.subtitle_lines['place'].lock(without or track)


class SavePanel(QWidget):
	"""what to save"""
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
		stored = page.session.config.get('editor') or {}
		self.kind = stored.get('kind') if stored.get('kind') in self.DEFAULTS else 'video'
		layout = QVBoxLayout(self)
		layout.setContentsMargins(0, 0, 0, 0)
		layout.setSpacing(12)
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
		job = self.page.job_clips()
		silent = bool(job.get('clips')) and not has_sound(job)
		reason = ''
		if job.get('clips') and not can_copy(job):
			reason = 'Only for one clip' if len(job.get('clips')) > 1 else 'Images have to be made into a video' if job.get('clips')[0].get('still') or job.get('clips')[0].get('sequence') else 'Not side by side' if job.get('clips')[0].get('side') else 'Only for one part, nothing cut out' if len(job.get('clips')[0].get('parts')) > 1 else 'A GIF has to be converted' if job.get('clips')[0].get('path').lower().endswith('.gif') else 'Not with a crop or a turn' if is_edited(job.get('clips')[0]) else 'Not with a change to picture, speed or sound'
		video['copy'].lock(reason)
		copying = video['copy'].value() and not reason
		for name in [ 'format', 'quality', 'size', 'fps' ]:
			video[name].lock('Trim Only keeps the original' if copying else '')
		no_sound = 'These clips have no sound' if len(job.get('clips')) > 1 else 'Images have no sound' if job.get('clips') and job.get('clips')[0].get('still') else 'This video has no sound'
		video['sound'].lock(no_sound if silent else '')
		for name, line in audio.items():
			line.lock(no_sound if silent else 'WAV and FLAC keep the full quality' if name == 'quality' and audio['format'].value() in LOSSLESS_AUDIO else '')


class EditorPage(QWidget):
	# a finished file for the Studio page
	send_to_studio = Signal(str)

	def __init__(self, session : Session, parent : Optional[QWidget] = None) -> None:
		super().__init__(parent)
		self.setObjectName('editorPage')
		self.session = session
		self.clips : List[Clip] = []
		self.scans : List[VideoScan] = []
		# the video Studio made last and its target, as far as both are still there
		self.studio_result : Optional[Tuple[str, str]] = None
		clear_images()
		# the texts and logos on the video, and the one that is worked on
		self.items : List[Item] = []
		self.item : Optional[Item] = None
		# the size and frame rate the Save As choices were last filled for
		self.offered : tuple = ()
		self.exporter = Exporter(self)
		self.exporter.progress.connect(self.on_progress)
		self.exporter.finished.connect(self.on_finished)
		# the last finished output and the settings it was made with
		self.last_output = ''
		self.last_job : Dict[str, Any] = {}
		self.studio_after = False
		# what is worked on is kept a moment after each change, and opened again when the page is first shown
		self.work_state = 'waiting'
		self.kept_work : Dict[str, Any] = {}
		self.forget_away()
		self.work_timer = QTimer(self)
		self.work_timer.setSingleShot(True)
		self.work_timer.setInterval(1000)
		self.work_timer.timeout.connect(self.keep_work)
		# clicks on the page give it the keyboard, so Space and the arrows reach the player and not a text box
		self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)

		layout = QHBoxLayout(self)
		layout.setContentsMargins(16, 12, 16, 16)
		layout.setSpacing(12)
		self.side = SimpleCardWidget(self)
		self.side.setFixedWidth(SIDE_WIDTH)
		side_layout = QVBoxLayout(self.side)
		side_layout.setContentsMargins(16, 12, 16, 14)
		side_layout.setSpacing(12)
		self.tabs = SegmentedWidget(self.side)
		self.tabs.addItem('edit', 'Edit', lambda: self.show_tab('edit'))
		self.tabs.addItem('save', 'Save As', lambda: self.show_tab('save'))
		side_layout.addWidget(self.tabs)
		self.side_pages = QStackedWidget(self.side)
		side_layout.addWidget(self.side_pages, 1)
		self.tab = 'save' if session.config.get('editor_tab') == 'save' else 'edit'
		self.edit_panel = EditPanel(self)
		edit_scroll = SingleDirectionScrollArea(self.side, Qt.Orientation.Vertical)
		edit_scroll.setWidgetResizable(True)
		edit_scroll.setWidget(self.edit_panel)
		edit_scroll.enableTransparentBackground()
		self.side_pages.addWidget(edit_scroll)
		self.save_page = QWidget(self.side_pages)
		save_layout = QVBoxLayout(self.save_page)
		save_layout.setContentsMargins(0, 0, 0, 0)
		save_layout.setSpacing(12)
		self.save_panel = SavePanel(self)
		save_layout.addWidget(self.save_panel, 1)
		self.side_pages.addWidget(self.save_page)
		self.video_card = VideoCard(self)
		layout.addWidget(self.video_card, 1)
		layout.addWidget(self.side)
		self.create_output()
		self.video_card.trim_changed.connect(self.refresh_all)
		self.video_card.position_changed.connect(self.refresh_output)
		self.video_card.clip_played.connect(self.on_clip_played)
		self.video_card.crop_overlay.changed.connect(self.edit_panel.on_box_dragged)
		self.video_card.clip_row.picked.connect(self.pick_clip)
		self.video_card.clip_row.moved.connect(self.move_clip)
		self.video_card.clip_row.removed.connect(self.remove_clip)
		self.video_card.clip_row.add_clicked.connect(self.browse)
		self.edit_panel.join_changed.connect(self.refresh_all)
		self.edit_panel.picture_changed.connect(self.on_picture_changed)
		self.save_panel.changed.connect(self.refresh_output)
		self.tabs.setCurrentItem(self.tab)
		self.show_tab(self.tab)
		self.refresh_all()

	def show_tab(self, tab : str) -> None:
		self.tab = tab
		self.session.config.set('editor_tab', tab)
		self.side_pages.setCurrentIndex([ 'edit', 'save' ].index(tab))
		self.video_card.refresh_crop()

	def is_placing(self) -> bool:
		return self.tab == 'edit' and not self.edit_panel.text_card.body.isHidden()

	def output_moment(self) -> Tuple[Dict[str, Any], float]:
		"""the clips and joins, and where the playhead is in the whole video, in seconds"""
		job = { 'clips': [ clip.job() for clip in self.clips ], 'join': self.edit_panel.join() if len(self.clips) > 1 else {} }
		clip = self.video_card.clip
		return job, output_time(job, self.clips.index(clip), clip.position) if clip in self.clips else 0.0

	def add_item(self, item : Item) -> None:
		if not self.clips:
			return
		area = QRectF(0, 0, *canvas_size(self.job_clips()))
		if item.kind == 'logo':
			# the lower right corner, with the same room on both sides
			rect = item_rect(item.job(self.clips), area)
			room = min(area.width(), area.height()) * 0.03
			item.x, item.y = 1 - (rect.width() / 2 + room) / area.width(), 1 - (rect.height() / 2 + room) / area.height()
		else:
			# below the texts that are there
			item.y = min(0.85, 0.15 + 0.15 * len([ other for other in self.items if other.kind == 'text' ]))
		item.clip = self.video_card.clip
		self.items.append(item)
		self.pick_item(item)
		self.on_picture_changed()
		if item.kind == 'text':
			self.edit_panel.text_edit.setFocus()
			self.edit_panel.text_edit.selectAll()

	def pick_item(self, item : Optional[Item]) -> None:
		self.item = item
		self.edit_panel.refresh_items()
		self.video_card.refresh_drawn()

	def remove_item(self, item : Item) -> None:
		self.items.remove(item)
		if item is self.item:
			self.item = self.items[-1] if self.items else None
		self.on_picture_changed()

	def is_cropping(self) -> bool:
		return self.tab == 'edit' and self.edit_panel.is_crop_open()

	def create_output(self) -> None:
		"""where it is saved, on the Save As tab, and under both tabs the Save buttons with their progress"""
		card = self.save_page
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
		card.layout().addLayout(column)
		card = self.side
		column = QVBoxLayout()
		column.setSpacing(8)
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
		self.side.layout().addLayout(column)

	# the clips

	def browse(self) -> None:
		config = self.session.config
		folders = [ config.get('last_editor_folder'), config.get('target_folder'), config.get('last_target_folder') ]
		folder = next((path for path in folders if path and os.path.isdir(path)), os.path.expanduser('~'))
		paths, _ = QFileDialog.getOpenFileNames(self, 'Add videos or images' if self.clips else 'Choose a video or images', folder, VIDEO_FILTER)
		if paths:
			self.add_videos([ os.path.normpath(path) for path in paths ])

	def add_videos(self, paths : List[str]) -> None:
		"""adds videos and images after the ones on the page, the first of them is shown"""
		images = [ path for path in paths if is_image(path) ]
		refused = [ path for path in paths if path not in images and not is_animated_webp(path) and media_kind(path) != 'video' and os.path.splitext(path)[1].lower() not in FLASH_EXTENSIONS ]
		if refused:
			self.session.notify.emit('warning', 'Not a video or an image', 'Choose a video, a GIF or an image.' if len(refused) == 1 else '(%d) files are neither a video nor an image.' % len(refused))
		if images and len(images) == len(paths):
			# windows starts with the file that was dragged, by name is what a slideshow should go by
			images = paths = sorted(images, key = natural_key)
		# (kind, path, its run of numbered images)
		wanted : List[Tuple[str, str, List[str]]] = []
		groups = { path: run for run in find_runs(images) for path in run }
		for path in paths:
			run = groups.get(path) or []
			if path in refused:
				continue
			if len(run) >= RUN_LENGTH:
				if path == run[0]:
					wanted.append(('run', path, run))
			else:
				wanted.append(('still' if path in images else 'video', path, run if len(run) > 1 else []))
		self.open_wanted(wanted, self.add_clips)

	def open_wanted(self, wanted : List[Tuple[str, str, List[str]]], then : Callable[[List[Clip]], None]) -> None:
		"""opens the files, off the ui thread where a copy has to be made first"""
		def prepare() -> List[str]:
			copies = []
			for kind, path, _ in wanted:
				image = prepare_image(path) if kind == 'still' else None
				# ffmpeg cannot read an animated webp, its video copy can be edited
				copies.append((image[0] if image else '') if kind == 'still' else usable_path(path) if is_animated_webp(path) else path)
			return copies

		def open_all(copies : List[str]) -> None:
			added = []
			for (kind, path, run), copy in zip(wanted, copies):
				clip = open_still(path, copy, run) if kind == 'still' else open_run(run, self.session.config.get('editor_run_fps') or RUN_RATE) if kind == 'run' else open_clip(copy) if media_kind(copy) != 'image' else None
				if clip:
					clip.source = path
					added.append(clip)
					self.session.config.set('last_editor_folder', os.path.dirname(path))
				else:
					self.session.notify.emit('error', 'Could not open the %s' % ('video' if kind == 'video' else 'image'), '%s holds no %s that can be read.' % (os.path.basename(path), 'video' if kind == 'video' else 'image'))
			then(added)

		if not wanted:
			return
		webps = [ path for kind, path, _ in wanted if kind == 'video' and is_animated_webp(path) and needs_conversion([ path ]) ]
		if webps:
			self.session.notify.emit('info', 'Converting', 'Making a copy of %s that can be edited…' % (os.path.basename(webps[0]) if len(webps) == 1 else '(%d) files' % len(webps)))
		if webps or any(kind == 'still' for kind, _, _ in wanted):
			self.session.background.run(prepare, open_all, [ '' if kind == 'still' else path for kind, path, _ in wanted ])
		else:
			open_all(prepare())

	def add_clips(self, added : List[Clip]) -> None:
		if not added:
			return
		if not self.clips:
			# a typed name belongs to the videos before
			self.name_edit.clear()
		first = len(self.clips)
		shown = next((clip for clip in self.clips if clip.is_still()), None)
		self.clips += added
		if first and self.edit_panel.applies_to_all():
			self.edit_panel.share(self.video_card.clip)
		if shown:
			self.edit_panel.share_images(shown)
		self.fit_lengths()
		for clip in added:
			self.start_scan(clip)
		self.pick_clip(first)

	def fit_lengths(self) -> None:
		"""images last a whole number of the frames of the first video they are joined with"""
		rate = next((clip.fps for clip in self.clips if not clip.is_still()), STILL_RATE)
		for clip in self.clips:
			if clip.is_still():
				clip.set_length(clip.seconds, rate)

	def use_images(self, clip : Clip, use : str) -> None:
		"""numbered images as the frames of one video, or each as an image of its own"""
		run = clip.run

		def replace(added : List[Clip]) -> None:
			old = [ one for one in self.clips if one.run is run ]
			if not old or not added:
				return
			place = self.clips.index(old[0])
			self.clips = [ one for one in self.clips if one not in old ]
			self.clips[place:place] = added
			self.fit_lengths()
			for one in added:
				self.start_scan(one)
			self.show_clip(added[0])
			for one in old:
				self.close_clip(one)

		self.open_wanted([ ('run', run[0], run) ] if use == 'video' else [ ('still', path, run) for path in run ], replace)

	# what was worked on when StudioFF closed

	def forget_away(self) -> None:
		# what was on the page last time and is on a drive that is not connected: its clips as (index, kept clip), its logos
		# and what was on those clips as (index, kept item, the clip or kept clip it is on), and its music
		self.away_clips : List[Tuple[int, Dict[str, Any]]] = []
		self.away_items : List[Tuple[int, Dict[str, Any], Any]] = []
		self.away_music = ''

	def current_work(self) -> Dict[str, Any]:
		panel = self.edit_panel
		# clips on a drive that is not connected are kept with the others, so they open again once it is
		clips = put_back_in_place(self.clips, self.away_clips)
		if not clips:
			return {}
		places = { id(clip): index for index, clip in enumerate(clips) }
		items = put_back_in_place(self.items, [ (index, (kept, clip)) for index, kept, clip in self.away_items if clip is None or id(clip) in places ])
		kept_items = []
		for item in items:
			if isinstance(item, tuple):
				kept, clip = item
			else:
				kept, clip = { name: getattr(item, name) for name in [ 'kind', 'text', 'path', 'x', 'y', 'size', 'color', 'back', 'shows' ] }, item.clip
			kept_items.append(dict(kept, clip = places.get(id(clip), -1)))
		mix = panel.mix()
		return\
		{
			'clips': [ clip if isinstance(clip, dict) else clip.work() for clip in clips ],
			'shown': places.get(id(self.video_card.clip), 0),
			'items': kept_items,
			'item': next((index for index, item in enumerate(items) if item is self.item), -1),
			'mix': dict(mix, music = mix.get('music') or self.away_music),
			'all_clips': panel.all_line.value(),
			'all_images': panel.image_lines['all'].value(),
			'name': self.name_edit.text()
		}

	def keep_work(self) -> None:
		# work whose files were all gone stays until something else is opened, its drive may only be off
		if self.work_state not in [ 'ready', 'gone' ] or self.work_state == 'gone' and not self.clips:
			return
		self.work_state = 'ready'
		work = self.current_work()
		if work == self.kept_work:
			return
		without_playhead = lambda one: dict(one, shown = 0, clips = [ dict(clip, position = 0) for clip in one.get('clips') or [] ])
		changed = without_playhead(work) != without_playhead(self.kept_work)
		self.kept_work = work
		self.session.config.set('editor_work', work)
		if changed:
			# written now too, so it is not lost when the pc or the app goes down
			try:
				self.session.config.save()
			except OSError:
				pass

	def restore_work(self) -> None:
		work = self.session.config.get('editor_work') or {}
		stored = work.get('clips') or []
		if not stored:
			self.work_state = 'ready'
			return
		self.work_state = 'opening'

		def look() -> tuple:
			# the numbered images of each clip, None for one whose file is gone. a drive that is off takes a while to say so
			found : List[Optional[List[str]]] = []
			for one in stored:
				run = list_run(one.get('run')) if one.get('run') else []
				found.append(None if not os.path.isfile(one.get('path')) or one.get('kind') == 'run' and not run else run)
			paths = [ path for one in stored for path in [ one.get('path'), one.get('sound_path'), one.get('subtitles'), (one.get('side') or {}).get('path') ] ]
			paths += [ kept.get('path') for kept in work.get('items') or [] ] + [ (work.get('mix') or {}).get('music') ]
			known : Dict[str, bool] = {}
			return found, { path for path in paths if drive_is_off(path, known) }

		def open_found(looked : tuple) -> None:
			found, away = looked
			there = [ (index, one, run) for index, (one, run) in enumerate(zip(stored, found)) if run is not None ]
			# the images of one row share their list, by that Use As knows them
			runs : Dict[Any, List[str]] = {}
			wanted = [ (one.get('kind'), one.get('path'), runs.setdefault(tuple(one.get('run')), run) if run else []) for _, one, run in there ]
			if wanted:
				self.open_wanted(wanted, lambda added: self.put_back(work, there, added, away))
			else:
				self.put_back(work, there, [], away)

		self.session.background.run(look, open_found, ([ None ] * len(stored), set()))

	def put_back(self, work : Dict[str, Any], there : List[tuple], added : List[Clip], away : Set[str]) -> None:
		stored, panel = work.get('clips'), self.edit_panel
		# which clip each stored one became, those that could not be opened are left out
		clips : Dict[int, Clip] = {}
		left = list(added)
		for index, one, _ in there:
			if left and left[0].source == one.get('path'):
				clips[index] = left.pop(0)
		gone = [ one.get('path') for index, one in enumerate(stored) if index not in clips ]
		if not clips:
			self.work_state = 'gone'
			self.session.notify.emit('warning', 'The files from last time are gone', '%s and your edits come back when the files do. Open something else to start fresh.' % os.path.basename(gone[0]))
			return
		for index, clip in clips.items():
			gone += clip.restore(stored[index], away)
		self.away_clips = [ (index, one) for index, one in enumerate(stored) if index not in clips and one.get('path') in away ]
		owners : Dict[int, Any] = dict(self.away_clips)
		owners.update(clips)
		first = not self.clips
		self.clips = list(clips.values()) + self.clips
		self.fit_lengths()
		for index, clip in clips.items():
			clip.position = min(max(0, int(stored[index].get('position') or 0)), clip.frames - 1)
		if first:
			mix = dict(SOUND, **work.get('mix'))
			for name, line in panel.sound_lines.items():
				line.set_value(mix.get(name))
			if mix.get('music') and os.path.isfile(mix.get('music')):
				panel.music_line.show_path(mix.get('music'))
			elif mix.get('music'):
				gone.append(mix.get('music'))
				self.away_music = mix.get('music') if mix.get('music') in away else ''
			panel.all_line.set_value(work.get('all_clips'))
			panel.image_lines['all'].set_value(work.get('all_images'))
			self.name_edit.setText(work.get('name') or '')
		for index, kept in enumerate(work.get('items')):
			owner = owners.get(kept.get('clip'))
			if isinstance(owner, dict):
				# it is on a clip that is out of reach, and comes back with it
				self.away_items.append((index, kept, owner))
				continue
			item = Item(kept.get('kind'), kept.get('text'), kept.get('path'))
			if item.kind == 'logo' and not item.image:
				gone.append(item.path)
				if item.path in away:
					self.away_items.append((index, kept, owner))
				continue
			for name in [ 'x', 'y', 'size', 'color', 'back', 'shows' ]:
				setattr(item, name, kept.get(name))
			item.clip = clips.get(kept.get('clip'))
			self.items.append(item)
			if index == work.get('item'):
				self.item = item
		for clip in clips.values():
			self.start_scan(clip)
		self.work_state = 'ready'
		shown = clips.get(work.get('shown')) or next(iter(clips.values()))
		if first:
			self.show_clip(shown)
			self.pick_clip(self.clips.index(shown))
		else:
			self.refresh_all()
		if gone:
			names = os.path.basename(gone[0]) if len(gone) == 1 else '(%d) files' % len(gone)
			later = ' What is on a drive that is not connected comes back when StudioFF opens with that drive on.' if any(path in away for path in gone) else ''
			self.session.notify.emit('warning', 'Not everything came back', '%s from last time cannot be found.%s' % (names, later))

	# what Studio made

	def find_studio_result(self) -> Optional[Tuple[str, str]]:
		"""the newest video Studio made whose target is still there"""
		for entry in reversed(list((self.session.config.get('studio_finished') or {}).values())):
			output, target = entry.get('output') or '', entry.get('target') or ''
			if media_kind(output) == 'video' and media_kind(target) == 'video' and os.path.isfile(output) and os.path.isfile(target):
				return os.path.normpath(output), os.path.normpath(target)
		return None

	def studio_start(self, path : str, original : Original) -> float:
		"""where in its original a result of Studio begins, in seconds, for one that was made from a trimmed target"""
		same = lambda one, other: os.path.normcase(os.path.abspath(one)) == os.path.normcase(os.path.abspath(other))
		for entry in reversed(list((self.session.config.get('studio_finished') or {}).values())):
			if entry.get('output') and entry.get('target') and same(entry.get('output'), path) and same(entry.get('target'), original.path):
				return (entry.get('trim_start') or 0) / original.reader.fps
		return 0.0

	def use_studio_result(self) -> None:
		self.studio_result = self.find_studio_result()
		if not self.studio_result:
			self.edit_panel.refresh()
			return
		output, target = self.studio_result
		number = next((index for index, clip in enumerate(self.clips) if os.path.normcase(clip.path) == os.path.normcase(output)), None)
		if number is None:
			number = len(self.clips)
			self.add_videos([ output ])
		if number < len(self.clips):
			self.pick_clip(number)
			self.edit_panel.side_line.use(target)

	def showEvent(self, event) -> None:
		super().showEvent(event)
		self.studio_result = self.find_studio_result()
		self.edit_panel.refresh_side(self.video_card.clip)
		if self.work_state == 'waiting':
			self.restore_work()

	def clear(self) -> None:
		clips, self.clips = self.clips, []
		self.forget_away()
		self.name_edit.clear()
		self.edit_panel.start_over()
		self.show_clip(None)
		for clip in clips:
			self.close_clip(clip)

	def close_clip(self, clip : Clip) -> None:
		for scan in self.scans:
			if scan.path == clip.path and scan.clip is clip:
				scan.cancelled = True
		clip.reader.release()
		if clip.side:
			clip.side.reader.release()

	def show_clip(self, clip : Optional[Clip]) -> None:
		self.video_card.show_clip(clip)
		self.refresh_all()

	def pick_clip(self, index : int) -> None:
		if self.clips[index] is not self.video_card.clip:
			self.show_clip(self.clips[index])
		scroll, row = self.video_card.clip_scroll, self.video_card.clip_row
		QTimer.singleShot(0, lambda: scroll.ensureVisible(int(row.x_of(index) + row.CLIP_WIDTH / 2), 10, row.CLIP_WIDTH // 2 + 20, 0))

	def on_clip_played(self, index : int) -> None:
		self.refresh_all()
		self.video_card.refresh_crop()

	def move_clip(self, index : int, place : int) -> None:
		self.clips.insert(place, self.clips.pop(index))
		self.refresh_all()

	def remove_clip(self, index : int) -> None:
		clip = self.clips.pop(index)
		if not self.clips:
			self.name_edit.clear()
			self.edit_panel.start_over()
		if clip is self.video_card.clip:
			self.show_clip(self.clips[min(index, len(self.clips) - 1)] if self.clips else None)
		else:
			self.refresh_all()
		self.close_clip(clip)

	def on_picture_changed(self) -> None:
		look = self.edit_panel.side_look()
		for clip in self.clips:
			clip.side_look = look
		self.video_card.refresh_crop()
		self.refresh_all()

	def job_clips(self) -> Dict[str, Any]:
		return { 'clips': [ clip.job() for clip in self.clips ], 'join': self.edit_panel.join() if len(self.clips) > 1 else {}, 'mix': self.edit_panel.mix(), 'items': [ item.job(self.clips) for item in self.items if item.kind == 'logo' or item.text.strip() ], 'subtitles': self.edit_panel.subtitle_look() }

	def refresh_all(self) -> None:
		"""everything that follows from the clips, their cuts and their pictures"""
		card, clips = self.video_card, self.clips
		self.fit_lengths()
		look = self.edit_panel.side_look()
		for clip in clips:
			clip.side_look = look
		self.edit_panel.refresh()
		card.clip_scroll.setVisible(len(clips) > 1)
		card.clip_row.load(clips, clips.index(card.clip) if card.clip in clips else 0, self.edit_panel.join().get('style') != 'cut')
		offered = framed_size(clips[0].job()) + (clips[0].fps,) if clips else (0, 0, 0)
		if offered != self.offered:
			self.offered = offered
			self.save_panel.fit_video(*offered)
		self.save_panel.refresh_locks()
		card.refresh_labels()
		self.refresh_output()

	def start_scan(self, clip : Clip) -> None:
		if clip.is_still():
			frame = clip.reader.read(0)
			small = to_pixmap(fit_frame(frame, max(1, round(clip.width * VideoScan.HEIGHT / clip.height)), VideoScan.HEIGHT))
			clip.pictures = { 0: small }
			return
		scan = VideoScan(clip, self)
		scan.streams_found.connect(lambda streams: self.on_streams_found(clip, streams))
		scan.picture_found.connect(lambda index, frame: self.on_picture_found(clip, index, frame))
		# kept until it ends, also when its clip is gone
		scan.finished.connect(lambda: self.scans.remove(scan))
		self.scans.append(scan)
		scan.start()

	def on_streams_found(self, clip : Clip, streams : Dict[str, Any]) -> None:
		clip.streams = streams
		self.refresh_all()
		# now with its right colors
		self.video_card.show_frame()

	def on_picture_found(self, clip : Clip, index : int, frame) -> None:
		clip.pictures[index] = to_pixmap(frame)
		self.video_card.timeline.update()
		self.video_card.clip_row.update()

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
		options = self.save_panel.options()
		job = dict(self.job_clips(), kind = self.save_panel.kind, options = options)
		if job.get('kind') == 'video':
			# grayed out while it cannot be done
			options['copy'] = options.get('copy') and can_copy(job)
		if job.get('kind') == 'images' and options.get('every') == 'current':
			clip = self.video_card.clip
			job['current'] = (self.clips.index(clip), clip.position)
		return job

	def frame_job(self) -> Dict[str, Any]:
		clip = self.video_card.clip
		options = { 'format': 'png', 'every': 'current', 'size': None }
		return dict(self.job_clips(), kind = 'images', options = options, current = (self.clips.index(clip), clip.position))

	def refresh_output(self) -> None:
		# every change ends up here
		if not self.work_timer.isActive():
			self.work_timer.start()
		running = self.exporter.is_running()
		kind = self.save_panel.kind
		options = self.save_panel.options()
		loaded = bool(self.clips)
		job = self.current_job() if loaded else {}
		silent = loaded and kind == 'audio' and not has_sound(job)
		text = { 'video': 'Save Video', 'animation': 'Save %s' % ('GIF' if options.get('format') == 'gif' else 'WebP'), 'audio': 'Save Audio' }.get(kind)
		if kind == 'images':
			count = image_count(job, options.get('every')) if loaded else 0
			text = 'Save (%d) Image%s' % (count, '' if count == 1 else 's') if loaded else 'Save Images'
		self.save_button.setText('Stop' if running else text)
		self.save_button.setIcon(FluentIcon.CLOSE if running else FluentIcon.SAVE)
		# the streams say whether the colors need converting, they are known a moment after the video opens
		ready = loaded and all(clip.streams for clip in self.clips) and not silent
		self.save_button.setEnabled(running or ready)
		frame_button = self.video_card.frame_button
		frame_button.setEnabled(loaded and bool(self.video_card.clip) and bool(self.video_card.clip.streams) and not running)
		frame_button.setToolTip('Wait until the save that is running is done' if running else 'Save the frame shown here as a PNG in full size, with your edits, in the output folder (F)')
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
		music = self.edit_panel.music_line.path
		if music and not os.path.isfile(music):
			self.session.notify.emit('error', 'The music is gone', '%s was moved or deleted.' % os.path.basename(music))
			return
		if sum(len(clip.cuts.ranges()) * (2 if clip.side else 1) for clip in self.clips) > MAX_PARTS:
			self.session.notify.emit('warning', 'Too many parts', 'One save can put together (%d) parts or images, and half as many side by side. Save the first half, then join it with the rest.' % MAX_PARTS)
			return
		self.video_card.pause()
		self.start_save(self.clips, self.current_job(), self.name_edit.text().strip(), studio_after)

	def save_frame(self) -> None:
		if self.video_card.frame_button.isEnabled():
			self.video_card.pause()
			# the typed name is for the video, a frame is named after its clip and number
			self.start_save([ self.video_card.clip ], self.frame_job(), '')

	def start_save(self, clips : List[Clip], job : Dict[str, Any], name : str, studio_after : bool = False) -> None:
		folder = self.output_dir()
		if not folder:
			self.session.notify.emit('warning', 'No output folder', 'Choose where to save first.')
			return
		needed = [ path for clip in clips for path in (clip.run if clip.is_run() else [ clip.path ]) + ([ clip.sound_path ] if clip.sound_path else []) + ([ clip.side.path ] if clip.side else []) ]
		gone = next((path for path in needed if not os.path.isfile(path)), '')
		if gone:
			self.session.notify.emit('error', 'A file is gone', '%s was moved or deleted.' % os.path.basename(gone))
			return
		self.studio_after = studio_after
		output = output_path(job, os.path.abspath(folder), name)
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
		action = { Qt.Key.Key_Space: card.toggle_play, Qt.Key.Key_Left: lambda: card.step(-1), Qt.Key.Key_Right: lambda: card.step(1), Qt.Key.Key_Home: card.skip_to_start, Qt.Key.Key_End: card.skip_to_end, Qt.Key.Key_I: card.set_start, Qt.Key.Key_O: card.set_end, Qt.Key.Key_S: card.split_or_join, Qt.Key.Key_F: self.save_frame, Qt.Key.Key_Delete: card.cut_or_restore }.get(event.key())
		if action and card.clip and not event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier:
			action()
		else:
			super().keyPressEvent(event)

	def hideEvent(self, event) -> None:
		super().hideEvent(event)
		self.video_card.pause()

	def shutdown(self) -> None:
		self.work_timer.stop()
		self.keep_work()
		self.exporter.stop(wait = True)
		self.video_card.stop_player()
		for scan in list(self.scans):
			scan.cancelled = True
			scan.wait(5000)
		clear_images()
