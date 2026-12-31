"""the benchmark page's results: a big fps tile per resolution and a history with one row per run"""
import time
from typing import Any, Dict, List, Optional, Tuple

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFontMetricsF, QKeyEvent, QLinearGradient, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget
from qfluentwidgets import isDarkTheme

from ffstudio.benchmark_report import CHART_COLORS, color, make_font, run_key, sort_by_resolution

MONTHS = [ 'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec' ]
PROVIDER_NAMES = { 'cuda': 'CUDA', 'cpu': 'CPU', 'tensorrt': 'TensorRT', 'directml': 'DirectML', 'coreml': 'CoreML', 'openvino': 'OpenVINO', 'rocm': 'ROCm', 'migraphx': 'MIGraphX' }
TILE_HEIGHT = 124
TILE_GAP = 14
TILES_PER_LINE = 4
PILL_HEIGHT = 26
PILL_GAP = 8
HEADER_HEIGHT = 26
ROW_HEIGHT = 62
ROW_GAP = 8
# the history row: where the pills start and how wide the column of one resolution is
PILLS_LEFT = 178
FPS_WIDTH = 78
OLD_SETTINGS_NOTE = 'used Studio settings'
# runs the history shows before it scrolls, and the room it then keeps for the scroll bar
HISTORY_ROWS = 6
SCROLL_ROOM = 14

LEFT = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
RIGHT = int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

Pill = Tuple[str, str]
PlacedPill = Tuple[QRectF, str, str]


def colors() -> Dict[str, Any]:
	return CHART_COLORS.get('dark' if isDarkTheme() else 'light')


def format_when(when : str) -> str:
	"""'2026-12-30 21:11' as 'Dec 30, 9:11 PM', with the year when it is not this one"""
	try:
		moment = time.strptime(when or '', '%Y-%m-%d %H:%M')
	except ValueError:
		return when or ''
	year = '' if moment.tm_year == time.localtime().tm_year else ' %d' % moment.tm_year
	return '%s %d%s, %d:%02d %s' % (MONTHS[moment.tm_mon - 1], moment.tm_mday, year, moment.tm_hour % 12 or 12, moment.tm_min, 'PM' if moment.tm_hour >= 12 else 'AM')


def format_how(entry : Dict[str, Any]) -> str:
	"""provider and threads, and the mode when it is not the usual warm one"""
	provider = entry.get('provider') or ''
	parts = [ PROVIDER_NAMES.get(provider, provider), '(%s) threads' % entry.get('threads') if entry.get('threads') else '', 'cold' if entry.get('mode') == 'cold' else '' ]
	return ' · '.join(part for part in parts if part)


def format_fps(fps : float) -> str:
	return '%.0f' % fps if fps >= 9.95 else '%.1f' % fps


def processor_pills(entry : Dict[str, Any]) -> List[Pill]:
	models = entry.get('models') or {}
	return [ (processor.replace('_', ' ').title(), str(models.get(processor) or '')) for processor in entry.get('processors') or [] ]


def group_runs(history : List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
	"""the results by run, in the order of the history, each sorted by resolution"""
	runs : Dict[Any, List[Dict[str, Any]]] = {}
	for entry in history:
		runs.setdefault(run_key(entry), []).append(entry)
	return [ sort_by_resolution(rows) for rows in runs.values() ]


def text_width(text : str, size : float, bold : bool = False) -> float:
	return QFontMetricsF(make_font(size, bold)).horizontalAdvance(text)


def place_pills(pills : List[Pill], width : float) -> Tuple[List[PlacedPill], float]:
	"""the pills from left to right, on more lines when they do not fit, and the height they take"""
	placed : List[PlacedPill] = []
	x = y = 0.0
	for name, model in pills:
		room = width - 22 - text_width(name, 10, True) - 8
		if model:
			model = QFontMetricsF(make_font(10)).elidedText(model, Qt.TextElideMode.ElideRight, max(20.0, room))
		pill_width = 22 + text_width(name, 10, True) + (8 + text_width(model, 10) if model else 0)
		if x and x + pill_width > width:
			x = 0.0
			y += PILL_HEIGHT + PILL_GAP
		placed.append((QRectF(x, y, pill_width, PILL_HEIGHT), name, model))
		x += pill_width + PILL_GAP
	return placed, y + PILL_HEIGHT


def draw_text(painter : QPainter, rect : QRectF, text : str, size : float, text_color : str, bold : bool = False, flags : int = LEFT) -> None:
	painter.setFont(make_font(size, bold))
	painter.setPen(color(text_color))
	painter.drawText(rect, flags, text)


def draw_box(painter : QPainter, rect : QRectF, fill : Any, radius : float, line : Optional[str] = None) -> None:
	painter.setPen(QPen(color(line), 1.5) if line else Qt.PenStyle.NoPen)
	painter.setBrush(fill if isinstance(fill, QLinearGradient) else color(fill))
	painter.drawRoundedRect(rect, radius, radius)


def draw_pills(painter : QPainter, placed : List[PlacedPill], left : float, top : float, palette : Dict[str, Any]) -> None:
	for rect, name, model in placed:
		rect = rect.translated(left, top)
		draw_box(painter, rect, palette.get('pill'), PILL_HEIGHT / 2)
		draw_text(painter, rect.adjusted(11, 0, 0, 0), name, 10, palette.get('pill_text'), True)
		if model:
			draw_text(painter, rect.adjusted(19 + text_width(name, 10, True), 0, 0, 0), model, 10, palette.get('pill_model'))


class RunTiles(QWidget):
	"""the shown run: its processors, when and how it ran, and one big fps number per resolution"""

	def __init__(self, parent : Optional[QWidget] = None) -> None:
		super().__init__(parent)
		self.rows : List[Dict[str, Any]] = []
		self.earlier : Dict[str, float] = {}
		self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
		self.setMinimumWidth(360)
		self.setFixedHeight(0)

	def set_run(self, rows : List[Dict[str, Any]], earlier : Dict[str, float]) -> None:
		self.rows = rows
		self.earlier = earlier
		self.fit_height()
		self.update()

	def info(self) -> str:
		return '   ·   '.join(part for part in [ format_when(self.rows[0].get('when')), format_how(self.rows[0]).replace(' · ', '   ·   ') ] if part)

	def pills(self) -> Tuple[List[PlacedPill], float]:
		return place_pills(processor_pills(self.rows[0]), max(160.0, self.width() - text_width(self.info(), 10) - 16))

	def fit_height(self) -> None:
		if not self.rows:
			self.setFixedHeight(0)
			return
		lines = (len(self.rows) + TILES_PER_LINE - 1) // TILES_PER_LINE
		self.setFixedHeight(int(self.pills()[1] + TILE_GAP + lines * (TILE_HEIGHT + TILE_GAP) - TILE_GAP))

	def resizeEvent(self, event) -> None:
		super().resizeEvent(event)
		self.fit_height()

	def change(self, row : Dict[str, Any]) -> Optional[float]:
		"""percent faster (+) or slower (-) than the result it is compared with"""
		earlier = self.earlier.get(row.get('resolution'))
		return (float(row.get('fps') or 0) - earlier) / earlier * 100 if earlier else None

	def paintEvent(self, event) -> None:
		if not self.rows:
			return
		palette = colors()
		painter = QPainter(self)
		painter.setRenderHint(QPainter.RenderHint.Antialiasing)
		placed, pills_height = self.pills()
		draw_pills(painter, placed, 0, 0, palette)
		draw_text(painter, QRectF(0, 0, self.width(), PILL_HEIGHT), self.info(), 10, palette.get('muted'), flags = RIGHT)
		best = max(float(row.get('fps') or 0) for row in self.rows) or 1.0
		columns = min(TILES_PER_LINE, len(self.rows))
		width = (self.width() - TILE_GAP * (columns - 1)) / columns
		for index, row in enumerate(self.rows):
			left = index % TILES_PER_LINE * (width + TILE_GAP)
			top = pills_height + TILE_GAP + index // TILES_PER_LINE * (TILE_HEIGHT + TILE_GAP)
			self.draw_tile(painter, QRectF(left, top, width, TILE_HEIGHT), row, best, palette)

	def draw_tile(self, painter : QPainter, tile : QRectF, row : Dict[str, Any], best : float, palette : Dict[str, Any]) -> None:
		fps = float(row.get('fps') or 0)
		draw_box(painter, tile, palette.get('card'), 10)
		inner = tile.adjusted(18, 0, -18, 0)
		draw_text(painter, QRectF(inner.x(), tile.y() + 12, inner.width(), 20), row.get('resolution') or '', 10.5, palette.get('muted'), True)
		change = self.change(row)
		if change is not None:
			text = '▲ %.0f%%' % change if change >= 1 else '▼ %.0f%%' % -change if change <= -1 else '± 0%'
			change_color = palette.get('up') if change >= 1 else palette.get('down') if change <= -1 else palette.get('muted')
			draw_text(painter, QRectF(inner.x(), tile.y() + 12, inner.width(), 20), text, 10, change_color, True, RIGHT)
		number = format_fps(fps)
		draw_text(painter, QRectF(inner.x(), tile.y() + 36, inner.width(), 50), number, 31.5, palette.get('text'), True)
		draw_text(painter, QRectF(inner.x() + text_width(number, 31.5, True) + 6, tile.y() + 52, 60, 30), 'fps', 11, palette.get('muted'))
		track = QRectF(inner.x(), tile.y() + 98, inner.width(), 8)
		draw_box(painter, track, palette.get('track'), 4)
		gradient = QLinearGradient(track.topLeft(), track.topRight())
		gradient.setColorAt(0, QColor(palette.get('bar')[0]))
		gradient.setColorAt(1, QColor(palette.get('bar')[1]))
		draw_box(painter, QRectF(track.x(), track.y(), max(8.0, track.width() * fps / best), 8), gradient, 4)


class RunHistory(QWidget):
	"""one row per run, a click picks a run, Ctrl adds or drops one, Shift picks all runs up to it"""
	selection_changed = Signal()
	delete_pressed = Signal()

	def __init__(self, parent : Optional[QWidget] = None) -> None:
		super().__init__(parent)
		self.runs : List[List[Dict[str, Any]]] = []
		self.resolutions : List[str] = []
		self.selected : List[Any] = []
		self.anchor = 0
		self.hovered = -1
		self.setMouseTracking(True)
		self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
		self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
		self.setMinimumWidth(360)

	def set_history(self, history : List[Dict[str, Any]]) -> None:
		"""shows these results and picks the newest run"""
		self.runs = group_runs(history)
		self.resolutions = [ row.get('resolution') for row in sort_by_resolution([ { 'resolution': name } for name in { entry.get('resolution') or '' for entry in history } ]) ]
		self.selected = [ run_key(self.runs[0][0]) ] if self.runs else []
		self.anchor = 0
		self.hovered = -1
		self.fit_height()
		self.update()

	def selected_runs(self) -> List[List[Dict[str, Any]]]:
		"""the picked runs, newest first"""
		return [ rows for rows in self.runs if run_key(rows[0]) in self.selected ]

	# layout

	def row_width(self) -> float:
		return self.width() - (SCROLL_ROOM if len(self.runs) > HISTORY_ROWS else 0)

	def pills_width(self) -> float:
		return max(120.0, self.row_width() - PILLS_LEFT - 18 - FPS_WIDTH * len(self.resolutions))

	def place_row(self, rows : List[Dict[str, Any]]) -> Tuple[List[PlacedPill], float, Optional[QRectF]]:
		"""the pills of a run, the height of its row and where the note about old settings goes"""
		width = self.pills_width()
		placed, height = place_pills(processor_pills(rows[0]), width)
		note = None
		if rows[0].get('settings') != 'default':
			note_width = text_width(OLD_SETTINGS_NOTE, 9) + 4
			last = placed[-1][0] if placed else QRectF(0, 0, -PILL_GAP, PILL_HEIGHT)
			if last.right() + 12 + note_width <= width:
				note = QRectF(last.right() + 12, last.y(), note_width, PILL_HEIGHT)
			else:
				note = QRectF(0, height + 2, note_width, 18)
				height += 20
		return placed, max(float(ROW_HEIGHT), height + 20), note

	def row_rects(self) -> List[QRectF]:
		rects = []
		top = float(HEADER_HEIGHT)
		for rows in self.runs:
			height = self.place_row(rows)[1]
			rects.append(QRectF(1, top, self.row_width() - 2, height))
			top += height + ROW_GAP
		return rects

	def fit_height(self) -> None:
		rects = self.row_rects()
		self.setFixedHeight(int(rects[-1].bottom()) + 2 if rects else 0)

	def shown_height(self) -> int:
		"""how tall the first HISTORY_ROWS runs are together, the room the page gives the list"""
		rects = self.row_rects()[:HISTORY_ROWS]
		return int(rects[-1].bottom()) + 2 if rects else 0

	def resizeEvent(self, event) -> None:
		super().resizeEvent(event)
		self.fit_height()

	# picking

	def run_at(self, y : float) -> int:
		return next((index for index, rect in enumerate(self.row_rects()) if rect.top() <= y <= rect.bottom()), -1)

	def pick(self, index : int, add : bool = False, extend : bool = False) -> None:
		key = run_key(self.runs[index][0])
		if extend:
			first, last = sorted((min(self.anchor, len(self.runs) - 1), index))
			self.selected = [ run_key(rows[0]) for rows in self.runs[first:last + 1] ]
		elif add and key in self.selected:
			# one run is always picked, it is the one the tiles show
			if len(self.selected) > 1:
				self.selected.remove(key)
			self.anchor = index
		else:
			self.selected = self.selected + [ key ] if add else [ key ]
			self.anchor = index
		self.update()
		self.selection_changed.emit()

	def mousePressEvent(self, event : QMouseEvent) -> None:
		index = self.run_at(event.position().y())
		if index >= 0 and event.button() == Qt.MouseButton.LeftButton:
			self.pick(index, bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier), bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier))

	def mouseMoveEvent(self, event : QMouseEvent) -> None:
		self.set_hovered(self.run_at(event.position().y()))

	def leaveEvent(self, event) -> None:
		self.set_hovered(-1)

	def set_hovered(self, index : int) -> None:
		if index != self.hovered:
			self.hovered = index
			self.setCursor(Qt.CursorShape.PointingHandCursor if index >= 0 else Qt.CursorShape.ArrowCursor)
			self.update()

	def keyPressEvent(self, event : QKeyEvent) -> None:
		if event.key() == Qt.Key.Key_Delete and self.selected:
			self.delete_pressed.emit()
		elif event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down) and self.runs:
			step = 1 if event.key() == Qt.Key.Key_Down else -1
			self.pick(max(0, min(len(self.runs) - 1, self.anchor + step)))
		else:
			super().keyPressEvent(event)

	# painting

	def paintEvent(self, event) -> None:
		if not self.runs:
			return
		palette = colors()
		painter = QPainter(self)
		painter.setRenderHint(QPainter.RenderHint.Antialiasing)
		draw_text(painter, QRectF(0, 0, 200, 20), 'HISTORY', 8.5, palette.get('muted'), True)
		fps_left = self.row_width() - 18 - FPS_WIDTH * len(self.resolutions)
		for column, resolution in enumerate(self.resolutions):
			draw_text(painter, QRectF(fps_left + column * FPS_WIDTH, 0, FPS_WIDTH, 20), resolution, 9, palette.get('muted'), True, RIGHT)
		for index, (rows, rect) in enumerate(zip(self.runs, self.row_rects())):
			if not rect.intersects(QRectF(event.rect())):
				continue
			picked = run_key(rows[0]) in self.selected
			draw_box(painter, rect, palette.get('picked') if picked else palette.get('hover') if index == self.hovered else palette.get('card'), 8, palette.get('picked_line') if picked else None)
			placed, _, note = self.place_row(rows)
			middle = rect.center().y()
			draw_text(painter, QRectF(18, middle - 21, PILLS_LEFT - 24, 20), format_when(rows[0].get('when')), 10.5, palette.get('text'), True)
			draw_text(painter, QRectF(18, middle + 1, PILLS_LEFT - 24, 18), format_how(rows[0]), 9, palette.get('muted'))
			pills_bottom = max([ pill.bottom() for pill, _, _ in placed ] + [ note.bottom() if note else 0 ])
			pills_top = middle - pills_bottom / 2
			draw_pills(painter, placed, PILLS_LEFT, pills_top, palette)
			if note:
				draw_text(painter, note.translated(PILLS_LEFT, pills_top), OLD_SETTINGS_NOTE, 9, palette.get('real_time'))
			speeds = { row.get('resolution'): float(row.get('fps') or 0) for row in rows }
			for column, resolution in enumerate(self.resolutions):
				speed = speeds.get(resolution)
				draw_text(painter, QRectF(fps_left + column * FPS_WIDTH, rect.y(), FPS_WIDTH, rect.height()), format_fps(speed) if speed is not None else '–', 14, palette.get('muted') if note or speed is None else palette.get('text'), True, RIGHT)
