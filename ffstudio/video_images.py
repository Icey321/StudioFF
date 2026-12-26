"""images as clips of the Video Editor: a still image that shows for a while, or numbered frames that make up one video"""
import hashlib
import os
import re
import shutil
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy

from ffstudio.media import CONVERTED_EXTENSIONS, IMAGE_EXTENSIONS, extension, is_animated_webp, read_image, usable_path

# what counts as an image here, also the kinds ffmpeg or cv2 only read from a copy
STILL_EXTENSIONS = IMAGE_EXTENSIONS | { ext for ext, copy in CONVERTED_EXTENSIONS.items() if copy in [ '.png', '.jpg' ] }
# a larger photo is made this long on its long side, no video needs more
LONGEST_SIDE = 3840
# numbered images are taken for the frames of a video from this many on, fewer are more likely photos in a row
RUN_LENGTH = 25


def is_image(path : str) -> bool:
	return extension(path) in STILL_EXTENSIONS and not is_animated_webp(path)


def image_folder() -> str:
	from ffstudio.config import DATA_DIR

	return os.path.join(DATA_DIR, 'editor_images')


def clear_images() -> None:
	"""the copies belong to what was on the page"""
	shutil.rmtree(image_folder(), ignore_errors = True)


def prepare_image(path : str) -> Optional[Tuple[str, int, int]]:
	"""a png ffmpeg reads the same way the page does: turned upright, not too large, white where it was see-through and with a
	name that means nothing to ffmpeg. its path, width and height, None for a file that is no image"""
	try:
		name = hashlib.sha1(('%s|%f' % (os.path.abspath(path), os.path.getmtime(path))).encode()).hexdigest()[:20]
	except OSError:
		return None
	readable = usable_path(path)
	frame = read_image(readable)
	if frame is None:
		return None
	if extension(readable) in [ '.png', '.webp' ]:
		whole = cv2.imdecode(numpy.fromfile(readable, dtype = numpy.uint8), cv2.IMREAD_UNCHANGED)
		if whole is not None and whole.ndim == 3 and whole.shape[2] == 4 and whole.dtype == numpy.uint8 and whole.shape[:2] == frame.shape[:2]:
			alpha = whole[:, :, 3:].astype(numpy.float32) / 255
			frame = (whole[:, :, :3] * alpha + 255 * (1 - alpha)).round().astype(numpy.uint8)
	height, width = frame.shape[:2]
	scale = LONGEST_SIDE / max(width, height)
	if scale < 1:
		frame = cv2.resize(frame, (max(2, round(width * scale)), max(2, round(height * scale))), interpolation = cv2.INTER_AREA)
	copy_path = os.path.join(image_folder(), name + '.png')
	os.makedirs(image_folder(), exist_ok = True)
	success, data = cv2.imencode('.png', frame, [ cv2.IMWRITE_PNG_COMPRESSION, 1 ])
	if not success:
		return None
	data.tofile(copy_path)
	return copy_path, frame.shape[1], frame.shape[0]


def natural_key(path : str) -> List[Any]:
	"""2.jpg comes before 10.jpg"""
	return [ (0, int(part), '') if part.isdigit() else (1, 0, part) for part in re.split(r'(\d+)', os.path.basename(path).lower()) if part ]


def split_number(path : str) -> Optional[Tuple[str, str, str]]:
	"""what is before the last number of the file's name, the number, and the extension"""
	match = re.match(r'^(.*?)(\d+)(\.\w+)$', os.path.basename(path))
	return (os.path.join(os.path.dirname(path), match.group(1)), match.group(2), match.group(3)) if match else None


def numbered_run(paths : List[str]) -> List[str]:
	"""the images in order when their numbers follow each other without a gap, so ffmpeg can read them as one video, else nothing"""
	parts = [ split_number(path) for path in paths ]
	if len(paths) < 2 or not all(parts) or len({ (before, ext) for before, _, ext in parts }) > 1 or extension(paths[0]) not in IMAGE_EXTENSIONS:
		return []
	order = sorted(range(len(paths)), key = lambda index: int(parts[index][1]))
	texts = [ parts[index][1] for index in order ]
	if [ int(text) for text in texts ] != list(range(int(texts[0]), int(texts[0]) + len(texts))):
		return []
	# all as wide with zeros in front, or none has any
	if len({ len(text) for text in texts }) > 1 and any(text != str(int(text)) for text in texts):
		return []
	return [ paths[index] for index in order ]


def find_runs(paths : List[str]) -> List[List[str]]:
	"""the images in groups: those that are numbered in a row together, each other one alone, in the order they came"""
	groups : Dict[Any, List[str]] = {}
	for path in paths:
		parts = split_number(path)
		groups.setdefault((parts[0], parts[2]) if parts else path, []).append(path)
	found = []
	for group in groups.values():
		run = numbered_run(group)
		found += [ run ] if run and is_even_run(run) else [ [ path ] for path in group ]
	return found


def is_even_run(run : List[str]) -> bool:
	"""frames of a video are all the same size, and unlike photos of a phone never stored on their side"""
	try:
		from PIL import Image

		sizes = set()
		for path in [ run[0], run[len(run) // 2], run[-1] ]:
			with Image.open(path) as image:
				sizes.add(image.size)
				if image.getexif().get(274, 1) not in [ 0, 1 ]:
					return False
		return len(sizes) == 1
	except (ImportError, OSError, ValueError):
		return False


def run_ends(run : List[str]) -> List[str]:
	"""the first and last of a run, list_run() finds the ones in between"""
	return [ run[0], run[-1] ]


def list_run(ends : List[str]) -> List[str]:
	"""the run between its first and last image, nothing when one of them is gone"""
	before, first, ext = split_number(ends[0])
	last = split_number(ends[1])[1]
	run = [ before + (str(number).zfill(len(first)) if len(first) == len(last) else str(number)) + ext for number in range(int(first), int(last) + 1) ]
	try:
		there = { name.lower() for name in os.listdir(os.path.dirname(ends[0])) }
	except OSError:
		return []
	return run if all(os.path.basename(path).lower() in there for path in run) else []


def run_pattern(run : List[str]) -> Tuple[str, int]:
	"""the name ffmpeg finds a run's files with, and the first number"""
	before, number, ext = split_number(run[0])
	same = len(split_number(run[-1])[1]) == len(number)
	return before.replace('%', '%%') + ('%%0%dd' % len(number) if same else '%d') + ext.replace('%', '%%'), int(number)


@lru_cache(maxsize = 2)
def read_still(path : str) -> Optional[numpy.ndarray]:
	return read_image(path)


class StillReader:
	"""one image as a video of the same frame over and over, for what a VideoReader is used for on the page"""

	def __init__(self, path : str) -> None:
		self.path = path

	def read(self, frame_index : int) -> Optional[numpy.ndarray]:
		return read_still(self.path)

	def release(self) -> None:
		pass


class RunReader:
	"""numbered images as the frames of a video"""

	def __init__(self, run : List[str]) -> None:
		self.run = run
		self.frame_count = len(run)
		self.last_index = -1
		self.last_frame = None

	def read(self, frame_index : int) -> Optional[numpy.ndarray]:
		if frame_index != self.last_index:
			self.last_index = frame_index
			self.last_frame = read_image(self.run[min(max(0, frame_index), len(self.run) - 1)])
		return self.last_frame

	def release(self) -> None:
		self.last_index, self.last_frame = -1, None
