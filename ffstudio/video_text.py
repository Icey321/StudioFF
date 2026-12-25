"""what the Video Editor puts on the picture: text, logos and subtitles. the page and the saved video are drawn with the same code,
places and sizes are shares of the picture, so both look alike whatever their size"""
import html
import os
import re
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QImageReader, QPainter

from ffstudio.platforms import CREATE_NO_WINDOW, UI_FONT

LOGO_EXTENSIONS = [ '.png', '.jpg', '.jpeg', '.webp', '.bmp', '.svg' ]
SUBTITLE_FORMATS = { '.srt': 'srt', '.vtt': 'webvtt', '.ass': 'ass', '.ssa': 'ass' }
COLORS = { 'white': '#ffffff', 'black': '#000000', 'yellow': '#ffd83d', 'red': '#ff4b4b', 'blue': '#4aa8ff' }
# the height of the letters as a share of the picture's short side
SUBTITLE_SIZES = { 'small': 0.042, 'medium': 0.055, 'large': 0.075 }
SUBTITLE_MARGIN = 0.05
# the room around the letters in their dark box, as a share of their height
SUBTITLE_PAD = 0.2
# how much of a text's height its letters take
TEXT_SHARE = 0.7
BOX_COLOR = QColor(0, 0, 0, 150)
FONT_PIXELS = 100
SMALLEST, LARGEST = 0.03, 1.0


class Item:
	"""a text or a logo on the picture. x and y are its middle and size its height, as shares of the picture"""

	def __init__(self, kind : str, text : str = '', path : str = '') -> None:
		self.kind = kind
		self.text = text
		self.path = path
		self.image : Optional[QImage] = load_logo(path) if path else None
		self.x, self.y, self.size = 0.5, 0.15, 0.13
		self.color = 'white'
		self.back = 'shadow'
		# 'whole', 'clip', 'first' or 'last', with the clip it belongs to
		self.shows = 'whole'
		self.clip : Any = None

	def name(self) -> str:
		return os.path.basename(self.path) if self.kind == 'logo' else self.text or 'Empty text'

	def job(self, clips : List[Any]) -> Dict[str, Any]:
		"""what a save needs. a clip that was taken out leaves its item on the whole video"""
		shows = 'whole' if self.shows == 'clip' and self.clip not in clips else self.shows
		return { 'kind': self.kind, 'text': self.text, 'path': self.path, 'image': self.image, 'x': self.x, 'y': self.y, 'size': self.size, 'color': self.color, 'back': self.back, 'shows': shows, 'clip': clips.index(self.clip) if shows == 'clip' else 0 }


def load_logo(path : str) -> Optional[QImage]:
	reader = QImageReader(path)
	reader.setAutoTransform(True)
	if path.lower().endswith('.svg'):
		size = reader.size()
		if size.isValid():
			# drawn large, so it stays sharp
			reader.setScaledSize(size.scaled(1600, 1600, Qt.AspectRatioMode.KeepAspectRatio))
	image = reader.read()
	return None if image.isNull() else image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)


def text_font(bold : bool) -> QFont:
	"""always this large, what is painted with it is scaled. a font's own size is a whole number, which shows in long lines"""
	font = QFont(UI_FONT)
	font.setPixelSize(FONT_PIXELS)
	font.setBold(bold)
	# hinting would make the letters a little wider or narrower at every size
	font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
	return font


def item_shape(item : Dict[str, Any]) -> float:
	"""its width for a height of 1"""
	if item.get('kind') == 'logo':
		image = item.get('image')
		return image.width() / image.height() if image else 1.0
	return QFontMetricsF(text_font(True)).horizontalAdvance(item.get('text') or ' ') * TEXT_SHARE / FONT_PIXELS + 0.3


def item_rect(item : Dict[str, Any], area : QRectF) -> QRectF:
	"""where it lies on a picture that fills the area. it never gets wider than the picture"""
	height = item.get('size') * area.height()
	width = height * item_shape(item)
	if width > area.width():
		height, width = height * area.width() / width, area.width()
	return QRectF(area.left() + item.get('x') * area.width() - width / 2, area.top() + item.get('y') * area.height() - height / 2, width, height)


def paint_item(painter : QPainter, item : Dict[str, Any], rect : QRectF) -> None:
	painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform | QPainter.RenderHint.TextAntialiasing)
	if item.get('kind') == 'logo':
		if item.get('image'):
			image = item.get('image')
			# in one step a large logo made small gets jagged
			ratio = painter.device().devicePixelRatioF()
			small = image.scaled(max(1, round(rect.width() * ratio)), max(1, round(rect.height() * ratio)), Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
			painter.drawImage(rect, small)
		return
	if item.get('back') == 'box':
		painter.setPen(Qt.PenStyle.NoPen)
		painter.setBrush(BOX_COLOR)
		painter.drawRoundedRect(rect, rect.height() * 0.1, rect.height() * 0.1)
	painter.save()
	scale = rect.height() * TEXT_SHARE / FONT_PIXELS
	painter.translate(rect.topLeft())
	painter.scale(scale, scale)
	rect = QRectF(0, 0, rect.width() / scale, rect.height() / scale)
	flags = Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextDontClip
	painter.setFont(text_font(True))
	if item.get('back') == 'shadow':
		painter.setPen(QColor(0, 0, 0, 150) if item.get('color') != 'black' else QColor(255, 255, 255, 150))
		painter.drawText(rect.translated(3.5, 3.5), flags, item.get('text'))
	painter.setPen(QColor(COLORS.get(item.get('color'), '#ffffff')))
	painter.drawText(rect, flags, item.get('text'))
	painter.restore()


def item_image(item : Dict[str, Any], size : Tuple[int, int]) -> QImage:
	"""the item alone, as large as it is on a picture of this size"""
	rect = item_rect(item, QRectF(0, 0, size[0], size[1]))
	image = QImage(max(1, round(rect.width())), max(1, round(rect.height())), QImage.Format.Format_ARGB32_Premultiplied)
	image.fill(Qt.GlobalColor.transparent)
	painter = QPainter(image)
	paint_item(painter, item, QRectF(image.rect()))
	painter.end()
	return image


def paint_names(painter : QPainter, side : Dict[str, Any], area : QRectF) -> None:
	"""Original and Result in the corners of two pictures side by side, and the line between two halves of one"""
	painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
	layout = side.get('layout')
	one = QRectF(area.left(), area.top(), area.width() / (2 if layout == 'side' else 1), area.height() / (2 if layout == 'stack' else 1))
	short = min(one.width(), one.height())
	if layout == 'split':
		painter.fillRect(QRectF(area.center().x() - short * 0.0025, area.top(), short * 0.005, area.height()), QColor(255, 255, 255))
	if not side.get('names'):
		return
	height, room = short * 0.085, short * 0.03
	scale = height * 0.44 / FONT_PIXELS
	font = text_font(True)
	names = [ 'Original', 'Result' ] if side.get('first') != 'result' else [ 'Result', 'Original' ]
	for index, name in enumerate(names):
		width = (QFontMetricsF(font).horizontalAdvance(name) * scale) + height * 0.6
		left, top = area.left() + room, area.top() + room
		if index and layout == 'split':
			left = area.right() - room - width
		elif index:
			left, top = left + (one.width() if layout == 'side' else 0), top + (one.height() if layout == 'stack' else 0)
		painter.setPen(Qt.PenStyle.NoPen)
		painter.setBrush(BOX_COLOR)
		painter.drawRoundedRect(QRectF(left, top, width, height), height * 0.15, height * 0.15)
		painter.save()
		painter.translate(left, top)
		painter.scale(scale, scale)
		painter.setFont(font)
		painter.setPen(QColor(255, 255, 255))
		painter.drawText(QRectF(0, 0, width / scale, height / scale), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextDontClip, name)
		painter.restore()


def names_image(side : Dict[str, Any], size : Tuple[int, int]) -> QImage:
	image = QImage(size[0], size[1], QImage.Format.Format_ARGB32_Premultiplied)
	image.fill(Qt.GlobalColor.transparent)
	painter = QPainter(image)
	paint_names(painter, side, QRectF(image.rect()))
	painter.end()
	return image


# subtitles

def read_subtitles(path : str) -> List[Tuple[float, float, str]]:
	"""the lines of a subtitle file as (start, end, text) in seconds, empty when it holds none. ffmpeg reads the format"""
	kind = SUBTITLE_FORMATS.get(os.path.splitext(path)[1].lower(), 'srt')
	try:
		with open(path, 'rb') as file:
			data = file.read(20000000)
		text = decode_text(data)
		output = subprocess.run([ shutil.which('ffmpeg') or 'ffmpeg', '-hide_banner', '-loglevel', 'error', '-f', kind, '-i', 'pipe:0', '-f', 'srt', 'pipe:1' ], input = text.encode('utf-8'), capture_output = True, timeout = 30, creationflags = CREATE_NO_WINDOW).stdout
	except (OSError, subprocess.SubprocessError):
		return []
	return parse_srt(output.decode('utf-8', 'replace'))


def decode_text(data : bytes) -> str:
	"""older subtitle files are not always unicode"""
	if data[:2] in [ b'\xff\xfe', b'\xfe\xff' ]:
		return data.decode('utf-16', 'replace')
	try:
		return data.decode('utf-8-sig')
	except UnicodeDecodeError:
		return data.decode('cp1252', 'replace')


def parse_srt(text : str) -> List[Tuple[float, float, str]]:
	times = re.compile(r'(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)')
	cues = []
	for block in re.split(r'\n\s*\n', text.replace('\r\n', '\n')):
		found = times.search(block)
		if not found:
			continue
		numbers = found.groups()
		start, end = [ int(hours) * 3600 + int(minutes) * 60 + int(seconds) + float('0.' + rest) for hours, minutes, seconds, rest in [ numbers[:4], numbers[4:] ] ]
		# bold, colors and places the file asks for are left out, the page has its own
		line = html.unescape(re.sub(r'<[^>]*>|\{\\[^}]*\}', '', block[found.end():])).replace('\\h', ' ').strip()
		if line and end > start:
			cues.append((start, end, line))
	return cues


def subtitle_scale(width : float, height : float, size : str) -> float:
	return SUBTITLE_SIZES.get(size) * min(width, height) / FONT_PIXELS


def plain_braces(text : str) -> str:
	"""a brace would start a command when ffmpeg draws the subtitle"""
	return text.replace('{', '(').replace('}', ')')


def paint_subtitle(painter : QPainter, text : str, area : QRectF, size : str, place : str) -> None:
	"""a subtitle over a picture that fills the area, as write_ass has it drawn in the video"""
	painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
	text = plain_braces(text)
	painter.save()
	scale = subtitle_scale(area.width(), area.height(), size)
	painter.translate(area.topLeft())
	painter.scale(scale, scale)
	width, height = area.width() / scale, area.height() / scale
	painter.setFont(text_font(False))
	# before measuring, without a pen qt finds no size
	painter.setPen(QColor(255, 255, 255))
	pad = FONT_PIXELS * SUBTITLE_PAD
	flags = Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap
	bounds = painter.boundingRect(QRectF(0, 0, width * 0.9, height), flags, text)
	margin = height * SUBTITLE_MARGIN + pad
	top = margin if place == 'top' else height - margin - bounds.height()
	bounds.moveCenter(QPointF(width / 2, top + bounds.height() / 2))
	painter.fillRect(bounds.adjusted(-pad, -pad, pad, pad), BOX_COLOR)
	painter.drawText(bounds.adjusted(-1, 0, 1, 1), flags, text)
	painter.restore()


def ass_time(seconds : float) -> str:
	hundredths = max(0, round(seconds * 100))
	return '%d:%02d:%02d.%02d' % (hundredths // 360000, hundredths // 6000 % 60, hundredths // 100 % 60, hundredths % 100)


def srt_time(seconds : float) -> str:
	thousandths = max(0, round(seconds * 1000))
	return '%02d:%02d:%02d,%03d' % (thousandths // 3600000, thousandths // 60000 % 60, thousandths // 1000 % 60, thousandths % 1000)


def write_ass(path : str, cues : List[Tuple[float, float, str]], picture : Tuple[int, int], size : str, place : str) -> None:
	"""the subtitles with their look, for ffmpeg to draw on the picture"""
	width, height = picture
	scale = subtitle_scale(width, height, size)
	pad = FONT_PIXELS * SUBTITLE_PAD * scale
	# ass counts a font's whole line, and its colors run from see-through to solid the other way around
	line = QFontMetricsF(text_font(False)).height() * scale
	style = [ 'Default', UI_FONT, '%.2f' % line, '&H00FFFFFF', '&H00FFFFFF', '&H00000000', '&H%02X000000' % (255 - BOX_COLOR.alpha()), '0', '0', '0', '0', '100', '100', '0', '0', '4', '0', '%.2f' % pad, '8' if place == 'top' else '2', str(round(width * 0.05)), str(round(width * 0.05)), str(round(height * SUBTITLE_MARGIN + pad)), '1' ]
	lines =\
	[
		'[Script Info]', 'ScriptType: v4.00+', 'PlayResX: %d' % width, 'PlayResY: %d' % height, 'WrapStyle: 1', 'ScaledBorderAndShadow: yes', '',
		'[V4+ Styles]', 'Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding',
		'Style: ' + ','.join(style), '',
		'[Events]', 'Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text'
	]
	for start, end, text in cues:
		text = plain_braces(text.replace('\\', '/')).replace('\n', '\\N')
		lines.append('Dialogue: 0,%s,%s,Default,,0,0,0,,%s' % (ass_time(start), ass_time(end), text))
	with open(path, 'w', encoding = 'utf-8') as file:
		file.write('\n'.join(lines) + '\n')


def write_srt(path : str, cues : List[Tuple[float, float, str]]) -> None:
	with open(path, 'w', encoding = 'utf-8') as file:
		for number, (start, end, text) in enumerate(cues, 1):
			file.write('%d\n%s --> %s\n%s\n\n' % (number, srt_time(start), srt_time(end), text))
