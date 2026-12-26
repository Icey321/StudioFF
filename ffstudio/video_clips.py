"""the Video Editor's clips without the window: which parts of a clip are kept, and how its picture is turned and cropped"""
from typing import Any, Dict, List, Optional, Set, Tuple

Box = Tuple[float, float, float, float]

# the crop shapes as width by height, None is a box of any shape
SHAPES : Dict[str, Optional[Tuple[int, int]]] = { 'free': None, '16:9': (16, 9), '9:16': (9, 16), '1:1': (1, 1), '4:5': (4, 5), '4:3': (4, 3) }
# a crop box is at least this share of the picture wide and high
MIN_BOX = 0.05


class CutList:
	"""the pieces of a clip between its first and last kept frame, side by side and each kept or cut out

	marks are the frames where a piece starts, plus the end of the last one, so piece i is marks[i] up to marks[i + 1]. what is
	before the first mark and after the last is trimmed off. the first and last piece are always kept

	the gap a cut out piece leaves can be closed, which only changes how the timeline shows it. a closed gap is known by any of
	its frames, so it stays closed when its edges move"""

	def __init__(self, frames : int) -> None:
		self.frames = frames
		self.marks : List[int] = []
		self.kept : List[bool] = []
		self.closed : Set[int] = set()
		self.reset()

	def reset(self) -> None:
		self.marks = [ 0, self.frames ]
		self.kept = [ True ]
		self.closed = set()

	def is_whole(self) -> bool:
		return self.ranges() == [ (0, self.frames) ]

	def is_reset(self) -> bool:
		return self.marks == [ 0, self.frames ]

	def ranges(self) -> List[Tuple[int, int]]:
		"""the kept frames, start and the frame after the end. pieces that were only split count as one"""
		ranges : List[Tuple[int, int]] = []
		for index, kept in enumerate(self.kept):
			start, end = self.marks[index], self.marks[index + 1]
			if not kept or end <= start:
				continue
			if ranges and ranges[-1][1] == start:
				ranges[-1] = (ranges[-1][0], end)
			else:
				ranges.append((start, end))
		return ranges

	def count(self) -> int:
		return sum(end - start for start, end in self.ranges())

	def piece_at(self, frame : int) -> int:
		"""the piece a frame is in, -1 before the first and after the last"""
		for index in range(len(self.kept)):
			if self.marks[index] <= frame < self.marks[index + 1]:
				return index
		return -1

	def gaps(self) -> List[Tuple[int, int]]:
		"""the cut out pieces, start and the frame after the end"""
		return [ (self.marks[index], self.marks[index + 1]) for index, kept in enumerate(self.kept) if not kept and self.marks[index] < self.marks[index + 1] ]

	def closed_gaps(self) -> List[Tuple[int, int]]:
		return [ (start, end) for start, end in self.gaps() if any(start <= frame < end for frame in self.closed) ]

	def close_gap(self, gap : Tuple[int, int]) -> None:
		if gap in self.gaps():
			self.closed.add(gap[0])

	def open_gap(self, gap : Tuple[int, int]) -> None:
		self.closed = { frame for frame in self.closed if not gap[0] <= frame < gap[1] }

	def shown_frame(self, frame : int) -> int:
		"""the frame's number on the timeline: with a gap closed it counts from the first kept frame and leaves the closed ones out"""
		closed = self.closed_gaps()
		if not closed:
			return frame
		return max(0, frame - self.marks[0] - sum(min(frame, end) - start for start, end in closed if start < frame))

	def tidy(self) -> None:
		"""drops empty pieces, joins cut pieces side by side and trims cut ones off the ends"""
		pieces : List[list] = []
		for index, kept in enumerate(self.kept):
			start, end = self.marks[index], self.marks[index + 1]
			if end <= start:
				continue
			if pieces and not kept and not pieces[-1][2]:
				pieces[-1][1] = end
			else:
				pieces.append([ start, end, kept ])
		while pieces and not pieces[0][2]:
			pieces.pop(0)
		while pieces and not pieces[-1][2]:
			pieces.pop()
		if not pieces:
			self.reset()
			return
		self.marks = [ piece[0] for piece in pieces ] + [ pieces[-1][1] ]
		self.kept = [ piece[2] for piece in pieces ]
		self.closed = { start for start, end in self.closed_gaps() }

	def can_split(self, frame : int) -> bool:
		index = self.piece_at(frame)
		return index >= 0 and self.kept[index] and frame > self.marks[index]

	def split(self, frame : int) -> None:
		"""the frame becomes the first one of a new piece"""
		if self.can_split(frame):
			index = self.piece_at(frame)
			self.marks.insert(index + 1, frame)
			self.kept.insert(index, True)

	def is_split(self, frame : int) -> bool:
		"""whether a frame is the first one after a split, with both sides of it kept"""
		index = self.piece_at(frame)
		return index > 0 and self.marks[index] == frame and self.kept[index] and self.kept[index - 1]

	def remove_split(self, frame : int) -> None:
		"""makes the two pieces beside the split one again"""
		if self.is_split(frame):
			index = self.piece_at(frame)
			self.marks.pop(index)
			self.kept.pop(index)

	def can_cut(self, frame : int) -> bool:
		index = self.piece_at(frame)
		return index >= 0 and self.kept[index] and self.kept.count(True) > 1

	def cut(self, frame : int) -> None:
		if self.can_cut(frame):
			self.kept[self.piece_at(frame)] = False
			self.tidy()
			# what was cut out is seen first, also when it became one with a closed gap beside it
			index = self.piece_at(frame)
			if index >= 0:
				self.open_gap((self.marks[index], self.marks[index + 1]))

	def can_restore(self, frame : int) -> bool:
		index = self.piece_at(frame)
		return index < 0 or not self.kept[index]

	def restore(self, frame : int) -> None:
		"""puts back the cut piece a frame is in, or everything trimmed off on that side"""
		index = self.piece_at(frame)
		if index >= 0:
			self.open_gap((self.marks[index], self.marks[index + 1]))
			self.kept[index] = True
		elif frame < self.marks[0]:
			self.marks[0] = 0
		else:
			self.marks[-1] = self.frames

	def move_mark(self, index : int, frame : int) -> None:
		"""drags the edge between two pieces, a kept piece keeps a frame. tidy() comes when the drag ends"""
		low = self.marks[index - 1] + (1 if self.kept[index - 1] else 0) if index > 0 else 0
		high = self.marks[index + 1] - (1 if self.kept[index] else 0) if index < len(self.marks) - 1 else self.frames
		self.marks[index] = min(max(low, frame), high)

	def set_start(self, frame : int) -> None:
		"""the kept part around a frame starts there, what was before it in that part is cut out"""
		index = self.piece_at(frame)
		if index < 0 and frame < self.marks[0]:
			self.marks[0] = frame
		elif index < 0:
			if len(self.kept) == 1:
				# past the end of the only part a new one begins, up to the end of the clip
				self.marks = [ frame, self.frames ]
			else:
				self.marks += [ frame, self.frames ]
				self.kept += [ False, True ]
		elif not self.kept[index]:
			self.marks[index + 1] = frame
		elif index == 0:
			self.marks[0] = frame
		elif not self.kept[index - 1]:
			self.marks[index] = frame
		else:
			self.marks.insert(index + 1, frame)
			self.kept.insert(index, False)
		self.tidy()

	def set_end(self, frame : int) -> None:
		"""the kept part around a frame ends with that frame"""
		index = self.piece_at(frame)
		end = frame + 1
		if index < 0 and frame >= self.marks[-1]:
			self.marks[-1] = end
		elif index < 0:
			if len(self.kept) == 1:
				self.marks = [ 0, end ]
			else:
				self.marks = [ 0, end ] + self.marks
				self.kept = [ True, False ] + self.kept
		elif not self.kept[index]:
			self.marks[index] = end
		elif index == len(self.kept) - 1:
			self.marks[-1] = end
		elif not self.kept[index + 1]:
			self.marks[index + 1] = end
		else:
			self.marks.insert(index + 1, end)
			self.kept.insert(index + 1, False)
		self.tidy()


class PictureEdit:
	"""how a clip's picture is turned, flipped and cropped, in that order. the box is a share of the turned picture"""

	def __init__(self) -> None:
		self.rotate = 0
		self.flip_h = False
		self.flip_v = False
		self.shape = ''
		self.box : Optional[Box] = None

	def is_plain(self) -> bool:
		return not (self.rotate or self.flip_h or self.flip_v or self.shape)

	def turned_size(self, width : int, height : int) -> Tuple[int, int]:
		return (height, width) if self.rotate in [ 90, 270 ] else (width, height)

	def turn(self, clockwise : bool, width : int, height : int) -> None:
		"""a quarter turn of the picture as it is shown now. width and height are the clip's own"""
		# seen through one flip, the turn underneath goes the other way
		mirrored = self.flip_h != self.flip_v
		self.rotate = (self.rotate + (90 if clockwise != mirrored else 270)) % 360
		if self.box:
			x, y, box_width, box_height = self.box
			self.box = (1 - y - box_height, x, box_height, box_width) if clockwise else (y, 1 - x - box_width, box_height, box_width)
			if SHAPES.get(self.shape):
				self.fit_shape(width, height)

	def flip(self, sideways : bool) -> None:
		if sideways:
			self.flip_h = not self.flip_h
		else:
			self.flip_v = not self.flip_v
		if self.box:
			x, y, width, height = self.box
			self.box = (1 - x - width, y, width, height) if sideways else (x, 1 - y - height, width, height)

	def set_shape(self, shape : str, width : int, height : int) -> None:
		"""'' takes the crop away"""
		self.shape = shape
		if not shape:
			self.box = None
		elif SHAPES.get(shape):
			self.fit_shape(width, height)
		elif not self.box:
			self.box = (0.1, 0.1, 0.8, 0.8)

	def share_ratio(self, width : int, height : int) -> Optional[float]:
		"""the shape's width by height in shares of the picture, None for a free box"""
		shape = SHAPES.get(self.shape)
		if not shape:
			return None
		turned_width, turned_height = self.turned_size(width, height)
		return shape[0] / shape[1] * turned_height / turned_width

	def fit_shape(self, width : int, height : int) -> None:
		"""the biggest box of the shape, around the middle of the one before"""
		ratio = self.share_ratio(width, height)
		if not ratio:
			return
		x, y, box_width, box_height = self.box or (0.0, 0.0, 1.0, 1.0)
		center_x, center_y = x + box_width / 2, y + box_height / 2
		box_width, box_height = min(1.0, ratio), min(1.0, 1 / ratio)
		self.box = (min(max(0.0, center_x - box_width / 2), 1 - box_width), min(max(0.0, center_y - box_height / 2), 1 - box_height), box_width, box_height)

	def move_box(self, x : float, y : float) -> None:
		_, _, width, height = self.box
		self.box = (min(max(0.0, x), 1 - width), min(max(0.0, y), 1 - height), width, height)

	def resize_box(self, handle : str, x : float, y : float, width : int, height : int) -> None:
		"""drags an edge or corner of the box, named by the letters of its sides (l, r, t, b), to a point"""
		left, top, box_width, box_height = self.box
		right, bottom = left + box_width, top + box_height
		x, y = min(max(0.0, x), 1.0), min(max(0.0, y), 1.0)
		if 'l' in handle:
			left = min(x, right - MIN_BOX)
		if 'r' in handle:
			right = max(x, left + MIN_BOX)
		if 't' in handle:
			top = min(y, bottom - MIN_BOX)
		if 'b' in handle:
			bottom = max(y, top + MIN_BOX)
		ratio = self.share_ratio(width, height)
		if ratio:
			# the opposite corner stays, the box grows as far as the picture goes
			room_x = right if 'l' in handle else 1 - left
			room_y = bottom if 't' in handle else 1 - top
			box_width = min(max(right - left, (bottom - top) * ratio), room_x, room_y * ratio)
			box_height = box_width / ratio
			left = right - box_width if 'l' in handle else left
			top = bottom - box_height if 't' in handle else top
			right, bottom = left + box_width, top + box_height
		self.box = (left, top, right - left, bottom - top)

	def crop_pixels(self, width : int, height : int) -> Optional[Tuple[int, int, int, int]]:
		"""x, y, width and height in pixels of the turned picture, all even as video needs. None for the whole picture"""
		if not self.box:
			return None
		turned_width, turned_height = self.turned_size(width, height)
		x, y, box_width, box_height = self.box
		crop_width = min(turned_width // 2 * 2, max(2, round(box_width * turned_width / 2) * 2))
		crop_height = min(turned_height // 2 * 2, max(2, round(box_height * turned_height / 2) * 2))
		if crop_width >= turned_width // 2 * 2 and crop_height >= turned_height // 2 * 2:
			return None
		crop_x = min(turned_width - crop_width, round(x * turned_width / 2) * 2)
		crop_y = min(turned_height - crop_height, round(y * turned_height / 2) * 2)
		return max(0, crop_x), max(0, crop_y), crop_width, crop_height

	def size(self, width : int, height : int) -> Tuple[int, int]:
		"""the size of the finished picture"""
		crop = self.crop_pixels(width, height)
		return crop[2:] if crop else self.turned_size(width, height)

	def copy_from(self, other : 'PictureEdit', width : int, height : int) -> None:
		"""takes over another clip's edit, a fixed shape is fitted to this clip's own size"""
		self.rotate, self.flip_h, self.flip_v, self.shape, self.box = other.rotate, other.flip_h, other.flip_v, other.shape, other.box
		if SHAPES.get(self.shape):
			ratio = self.share_ratio(width, height)
			if abs(self.box[2] / self.box[3] - ratio) > 0.01:
				self.fit_shape(width, height)

	def job(self, width : int, height : int) -> Dict[str, Any]:
		"""what video_export needs to know"""
		return { 'rotate': self.rotate, 'flip_h': self.flip_h, 'flip_v': self.flip_v, 'crop': self.crop_pixels(width, height) }
