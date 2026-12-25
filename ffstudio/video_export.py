"""what the Video Editor page saves: the ffmpeg commands for a trimmed video, an animation, pictures or the sound, and the
process that runs them. a kept part is a range of frames, start is the first one and end the one after the last"""
import json
import math
import os
import shutil
import subprocess
import time
from fractions import Fraction
from typing import Any, Dict, List, Optional

from PySide6.QtCore import QObject, QProcess, Signal

from ffstudio.environment import CREATE_NO_WINDOW
from ffstudio.output_name import clean_name

# format: extension, video codec, quality flag with its high, medium and small value, more video arguments, audio arguments
VIDEO_FORMATS : Dict[str, tuple] =\
{
	'mp4': ('.mp4', 'libx264', '-crf', (18, 23, 28), [ '-preset', 'medium', '-pix_fmt', 'yuv420p', '-movflags', '+faststart' ], [ '-c:a', 'aac', '-b:a', '192k' ]),
	# hvc1 is the tag apple devices play
	'mp4_h265': ('.mp4', 'libx265', '-crf', (20, 25, 30), [ '-preset', 'medium', '-pix_fmt', 'yuv420p', '-tag:v', 'hvc1', '-x265-params', 'log-level=error', '-movflags', '+faststart' ], [ '-c:a', 'aac', '-b:a', '192k' ]),
	'mov': ('.mov', 'libx264', '-crf', (18, 23, 28), [ '-preset', 'medium', '-pix_fmt', 'yuv420p' ], [ '-c:a', 'aac', '-b:a', '192k' ]),
	'mkv': ('.mkv', 'libx264', '-crf', (18, 23, 28), [ '-preset', 'medium', '-pix_fmt', 'yuv420p' ], [ '-c:a', 'aac', '-b:a', '192k' ]),
	'webm': ('.webm', 'libvpx-vp9', '-crf', (24, 31, 37), [ '-b:v', '0', '-deadline', 'good', '-cpu-used', '4', '-row-mt', '1', '-pix_fmt', 'yuv420p' ], [ '-c:a', 'libopus', '-b:a', '128k' ]),
	'avi': ('.avi', 'mpeg4', '-q:v', (3, 5, 9), [ '-pix_fmt', 'yuv420p' ], [ '-c:a', 'libmp3lame', '-b:a', '192k' ])
}
AUDIO_FORMATS : Dict[str, tuple] =\
{
	'mp3': ('.mp3', [ '-c:a', 'libmp3lame' ]),
	'm4a': ('.m4a', [ '-c:a', 'aac' ]),
	'wav': ('.wav', [ '-c:a', 'pcm_s16le' ]),
	'flac': ('.flac', [ '-c:a', 'flac' ])
}
# the audio formats that keep the sound as it is, a quality changes nothing there
LOSSLESS_AUDIO = [ 'wav', 'flac' ]
QUALITIES = [ 'high', 'medium', 'small' ]
AUDIO_RATES = { 'high': '320k', 'medium': '192k', 'small': '128k' }
IMAGE_ARGS : Dict[str, List[str]] = { 'png': [], 'jpg': [ '-q:v', '2' ], 'webp': [ '-c:v', 'libwebp', '-quality', '90' ] }
SCALE_FLAGS = 'flags=lanczos+accurate_rnd+full_chroma_int'
# the transfer curves of hdr video, an iphone's is the second one
HDR_TRANSFERS = [ 'smpte2084', 'arib-std-b67' ]
# hdr turned into the usual colors, without it the picture comes out gray and flat
TONEMAP = 'zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p'


def probe_streams(path : str) -> Dict[str, Any]:
	"""whether the file has sound and hdr colors. a file that cannot be probed counts as having sound, ffmpeg then says so itself"""
	ffprobe = shutil.which('ffprobe')
	try:
		output = subprocess.run([ ffprobe or 'ffprobe', '-v', 'error', '-show_entries', 'stream=codec_type,color_transfer', '-of', 'json', path ], capture_output = True, timeout = 20, creationflags = CREATE_NO_WINDOW).stdout
		streams = json.loads(output).get('streams') or []
	except (OSError, ValueError, subprocess.SubprocessError):
		streams = []
	if not streams:
		return { 'audio': True, 'hdr': False }
	videos = [ stream for stream in streams if stream.get('codec_type') == 'video' ]
	return\
	{
		'audio': any(stream.get('codec_type') == 'audio' for stream in streams),
		'hdr': bool(videos) and videos[0].get('color_transfer') in HDR_TRANSFERS and has_zscale()
	}


def has_zscale() -> bool:
	"""not every linux ffmpeg is built with the filter TONEMAP needs"""
	try:
		output = subprocess.run([ shutil.which('ffmpeg') or 'ffmpeg', '-hide_banner', '-filters' ], capture_output = True, timeout = 20, creationflags = CREATE_NO_WINDOW).stdout
	except (OSError, subprocess.SubprocessError):
		return False
	return b' zscale ' in output


# a job is what one save makes:
#   kind: video, animation, images or audio, options: that tab's choices
#   clips: per clip its path, size, fps, frames, audio, hdr, the kept parts as (start, end) frames, and rotate, flip_h, flip_v and
#     crop (x, y, width, height) from PictureEdit.job
#   join: style ('cut', 'fade' or 'black'), seconds and fit ('bars' or 'fill'), only used with several clips
#   current: (clip number, frame), for a single picture


def kept_frames(clip : Dict[str, Any]) -> int:
	return sum(end - start for start, end in clip.get('parts'))


def clip_seconds(clip : Dict[str, Any]) -> float:
	return kept_frames(clip) / clip.get('fps')


def fade_seconds(job : Dict[str, Any]) -> float:
	"""how long two clips overlap, whole frames and never more than half of the shortest clip. 0 for a straight cut"""
	clips, join = job.get('clips'), job.get('join') or {}
	if len(clips) < 2 or join.get('style', 'cut') == 'cut':
		return 0.0
	fps = clips[0].get('fps')
	return math.floor(min(join.get('seconds'), min(clip_seconds(clip) for clip in clips) / 2) * fps + 0.01) / fps


def total_seconds(job : Dict[str, Any]) -> float:
	return sum(clip_seconds(clip) for clip in job.get('clips')) - fade_seconds(job) * (len(job.get('clips')) - 1)


def is_single(job : Dict[str, Any]) -> bool:
	"""one part of one clip, which needs nothing put together"""
	return len(job.get('clips')) == 1 and len(job.get('clips')[0].get('parts')) == 1


def is_trimmed(clip : Dict[str, Any]) -> bool:
	return clip.get('parts') != [ (0, clip.get('frames')) ]


def is_edited(clip : Dict[str, Any]) -> bool:
	return bool(clip.get('rotate') or clip.get('flip_h') or clip.get('flip_v') or clip.get('crop'))


def can_copy(job : Dict[str, Any]) -> bool:
	"""whether Trim Only can make it: one part of a video that is not turned or cropped"""
	clip = job.get('clips')[0]
	return is_single(job) and not is_edited(clip) and os.path.splitext(clip.get('path'))[1].lower() != '.gif'


def input_args(clip : Dict[str, Any], part : tuple) -> List[str]:
	"""a clip's file and the part of it that is read. it starts a quarter frame early, so rounding cannot drop the first frame"""
	start, end = part
	fps = clip.get('fps')
	args = []
	if start > 0:
		args += [ '-ss', '%.6f' % ((start - 0.25) / fps) ]
	if end < clip.get('frames'):
		args += [ '-t', '%.6f' % ((end - start) / fps) ]
	return args + [ '-i', clip.get('path') ]


def job_inputs(job : Dict[str, Any]) -> List[str]:
	inputs = [ input_args(clip, part) for clip in job.get('clips') for part in clip.get('parts') ]
	# every input decodes on its own and keeps a few frames per thread, with all threads for each (60) parts of a 4K video took 39 GB
	threads = [ '-threads', str(max(2, 24 // len(inputs))) ] if len(inputs) > 1 else []
	return [ arg for args in inputs for arg in threads + args ]


def rate_text(fps : float) -> str:
	"""the exact rate, 30000/1001 and not 29.97"""
	rate = Fraction(fps).limit_denominator(1001)
	return '%d/%d' % (rate.numerator, rate.denominator)


def even(value : float) -> int:
	return max(2, int(round(value / 2)) * 2)


def scaled_size(width : int, height : int, short_side : Optional[int]) -> tuple:
	"""the size with its short side this long, so 720 is 720p for a wide video and for an upright one. both sides are even,
	most video codecs take nothing else"""
	scale = min(1.0, short_side / min(width, height)) if short_side else 1.0
	return even(width * scale), even(height * scale)


def edited_size(clip : Dict[str, Any]) -> tuple:
	"""the size of a clip's picture once it is turned and cropped"""
	if clip.get('crop'):
		return tuple(clip.get('crop')[2:])
	width, height = clip.get('width'), clip.get('height')
	return (height, width) if clip.get('rotate') in [ 90, 270 ] else (width, height)


def picture_filters(clip : Dict[str, Any]) -> List[str]:
	"""the colors, then turned, flipped and cropped"""
	filters = [ TONEMAP ] if clip.get('hdr') else []
	filters += { 90: [ 'transpose=clock' ], 180: [ 'hflip', 'vflip' ], 270: [ 'transpose=cclock' ] }.get(clip.get('rotate'), [])
	filters += [ 'hflip' ] if clip.get('flip_h') else []
	filters += [ 'vflip' ] if clip.get('flip_v') else []
	if clip.get('crop'):
		x, y, width, height = clip.get('crop')
		filters.append('crop=%d:%d:%d:%d' % (width, height, x, y))
	return filters


def fit_filters(clip : Dict[str, Any], size : tuple, fit : str) -> List[str]:
	"""the clip's picture brought to the size of the output"""
	width, height = edited_size(clip)
	if (width, height) == size:
		return []
	plain = 'scale=%d:%d:%s' % (size + (SCALE_FLAGS,))
	# the same shape but for the rounding to even sides
	if abs(width / height - size[0] / size[1]) * size[1] <= 3:
		return [ plain ]
	if fit == 'fill':
		return [ plain + ':force_original_aspect_ratio=increase', 'crop=%d:%d' % size ]
	return [ plain + ':force_original_aspect_ratio=decrease', 'pad=%d:%d:(ow-iw)/2:(oh-ih)/2' % size ]


def build_graph(job : Dict[str, Any], size : tuple, fps : Optional[float], sound : bool, pictures : bool = True) -> str:
	"""the filters that turn the inputs of job_inputs into one picture [v] and, with sound, one sound [a].
	parts of a clip follow each other with a straight cut, clips with the join's style

	no setpts anywhere: ffmpeg forgets the frame rate after it and falls back to 25"""
	clips, join = job.get('clips'), job.get('join') or {}
	if is_single(job):
		filters = ([ 'fps=%s' % rate_text(fps) ] if fps else []) + picture_filters(clips[0]) + fit_filters(clips[0], size, '')
		return ';'.join(([ '[0:v:0]%s[v]' % ','.join(filters or [ 'null' ]) ] if pictures else []) + ([ '[0:a:0]anull[a]' ] if sound else []))
	# what is put together needs one steady frame rate
	rate = rate_text(fps or clips[0].get('fps'))
	graph = []
	groups : List[List[str]] = []
	index = 0
	for clip in clips:
		names = []
		for start, end in clip.get('parts'):
			if pictures:
				graph.append('[%d:v:0]%s[v%d]' % (index, ','.join([ 'fps=%s' % rate ] + picture_filters(clip) + fit_filters(clip, size, join.get('fit') or 'bars') + [ 'setsar=1' ]), index))
				names.append('[v%d]' % index)
			# as long as its picture to the sample. the sound is what gives a part its length, ffmpeg gives a single frame none,
			# so it is there for a video without sound too
			seconds = (end - start) / clip.get('fps')
			if sound and clip.get('audio'):
				graph.append('[%d:a:0]aresample=48000:async=1:first_pts=0,aformat=sample_fmts=fltp:channel_layouts=stereo,apad,atrim=duration=%.6f[a%d]' % (index, seconds, index))
			else:
				graph.append('anullsrc=r=48000:cl=stereo,aformat=sample_fmts=fltp,atrim=duration=%.6f[a%d]' % (seconds, index))
			names.append('[a%d]' % index)
			index += 1
		groups.append(names)
	fade = fade_seconds(job)
	if not fade:
		groups = [ [ name for names in groups for name in names ] ]
	joined, joined_sounds = [], []
	for number, names in enumerate(groups):
		streams = 2 if pictures else 1
		graph.append('%sconcat=n=%d:v=%d:a=1%s[s%d]' % (''.join(names), len(names) // streams, streams - 1, '[j%d]' % number if pictures else '', number))
		if pictures:
			graph.append('[j%d]fps=%s,settb=AVTB[c%d]' % (number, rate, number))
		joined.append('[c%d]' % number)
		joined_sounds.append('[s%d]' % number)
	last, last_sound = joined[0], joined_sounds[0]
	length = clip_seconds(clips[0])
	for number in range(1, len(joined)):
		if pictures:
			graph.append('%s%sxfade=transition=%s:duration=%.6f:offset=%.6f[x%d]' % (last, joined[number], 'fadeblack' if join.get('style') == 'black' else 'fade', fade, length - fade, number))
			last = '[x%d]' % number
		graph.append('%s%sacrossfade=d=%.6f[y%d]' % (last_sound, joined_sounds[number], fade, number))
		last_sound = '[y%d]' % number
		length += clip_seconds(clips[number]) - fade
	if pictures:
		graph.append('%sfps=%s[v]' % (last, rate))
	graph.append('%s%s' % (last_sound, 'anull[a]' if sound else 'anullsink'))
	return ';'.join(graph)


def has_sound(job : Dict[str, Any]) -> bool:
	return any(clip.get('audio') for clip in job.get('clips'))


def image_count(job : Dict[str, Any], every : str) -> int:
	"""how many pictures a choice of frames makes: 'all', 'current', a step like '5' or a rate like '1s'"""
	if every == 'current':
		return 1
	fps = job.get('clips')[0].get('fps')
	total = max(1, round(total_seconds(job) * fps))
	if every.endswith('s'):
		return max(1, math.ceil(total / (fps / float(every[:-1])) - 0.01))
	return math.ceil(total / (1 if every == 'all' else int(every)))


def output_extension(job : Dict[str, Any]) -> str:
	"""the extension the job's file gets, '' for a folder of pictures"""
	kind, options = job.get('kind'), job.get('options')
	if kind == 'video':
		return os.path.splitext(job.get('clips')[0].get('path'))[1].lower() if options.get('copy') else VIDEO_FORMATS[options.get('format')][0]
	if kind == 'images' and options.get('every') != 'current':
		return ''
	if kind == 'audio':
		return AUDIO_FORMATS[options.get('format')][0]
	return '.' + options.get('format')


def path_stem(clip : Dict[str, Any]) -> str:
	return os.path.splitext(os.path.basename(clip.get('path')))[0]


def automatic_name(job : Dict[str, Any]) -> str:
	clips = job.get('clips')
	if job.get('kind') == 'images' and job.get('options').get('every') == 'current':
		number, frame = job.get('current')
		return '%s frame %d' % (path_stem(clips[number]), frame)
	stem = path_stem(clips[0]) + (' joined' if len(clips) > 1 else '')
	if job.get('kind') == 'images':
		return stem + ' frames'
	if len(clips) > 1:
		return stem
	return stem + (' trimmed' if is_trimmed(clips[0]) else ' cropped' if clips[0].get('crop') else ' turned' if is_edited(clips[0]) else '')


def output_path(job : Dict[str, Any], folder : str, name : str) -> str:
	"""where the job saves. a name that is taken gets a number, so nothing is ever written over, the source least of all"""
	ext = output_extension(job)
	name = clean_name(name)
	if ext and name.lower().endswith(ext):
		name = name[:-len(ext)]
	return free_path(os.path.join(folder, (name or automatic_name(job)) + ext), bool(ext))


def free_path(path : str, is_file : bool = True) -> str:
	stem, ext = os.path.splitext(path) if is_file else (path, '')
	candidate, counter = path, 2
	while os.path.exists(candidate):
		candidate = '%s (%d)%s' % (stem, counter, ext)
		counter += 1
	return candidate


def part_path(path : str, is_file : bool = True) -> str:
	"""where the output is written until it is whole, ffmpeg goes by the extension so that stays last"""
	stem, ext = os.path.splitext(path) if is_file else (path, '')
	return stem + '.part' + ext


def build_commands(job : Dict[str, Any], target : str) -> List[List[str]]:
	"""the ffmpeg arguments, one list per run, that write the job to target. for a series of pictures target is their folder"""
	return { 'video': video_commands, 'animation': animation_commands, 'images': image_commands, 'audio': audio_commands }[job.get('kind')](job, target)


def video_commands(job : Dict[str, Any], target : str) -> List[List[str]]:
	options = job.get('options')
	sound = bool(options.get('sound')) and has_sound(job)
	if options.get('copy'):
		return [ job_inputs(job) + [ '-map', '0:v:0' ] + ([ '-map', '0:a:0' ] if sound else [ '-an' ]) + [ '-c', 'copy', target ] ]
	_, codec, quality_flag, qualities, video_args, audio_args = VIDEO_FORMATS[options.get('format')]
	size = scaled_size(*edited_size(job.get('clips')[0]), options.get('size'))
	quality = [ quality_flag, str(qualities[QUALITIES.index(options.get('quality'))]) ]
	return [ job_inputs(job) + [ '-filter_complex', build_graph(job, size, options.get('fps'), sound), '-map', '[v]' ] + ([ '-map', '[a]' ] if sound else []) + [ '-c:v', codec ] + quality + video_args + (audio_args if sound else []) + [ target ] ]


def animation_commands(job : Dict[str, Any], target : str) -> List[List[str]]:
	options = job.get('options')
	full_width, full_height = edited_size(job.get('clips')[0])
	width = min(options.get('width') or full_width, full_width)
	graph = build_graph(job, (width, max(1, round(full_height * width / full_width))), options.get('fps'), False)
	inputs = job_inputs(job)
	once = options.get('loop') == 'once'
	if options.get('format') == 'webp':
		return [ inputs + [ '-filter_complex', graph, '-map', '[v]', '-c:v', 'libwebp_anim', '-quality', '80', '-loop', '1' if once else '0', target ] ]
	# the best 256 colors first, then the gif with them. in one run ffmpeg would hold every frame in memory in between
	palette = target + '.palette.png'
	return\
	[
		inputs + [ '-filter_complex', graph + ';[v]palettegen=stats_mode=diff[p]', '-map', '[p]', '-frames:v', '1', '-update', '1', palette ],
		inputs + [ '-i', palette, '-filter_complex', graph + ';[v][%d:v]paletteuse=dither=sierra2_4a:diff_mode=rectangle[g]' % inputs.count('-i'), '-map', '[g]', '-loop', '-1' if once else '0', target ]
	]


def image_commands(job : Dict[str, Any], target : str) -> List[List[str]]:
	options = job.get('options')
	every = options.get('every')
	if every == 'current':
		# one frame from the playhead, wherever the cuts are
		number, frame = job.get('current')
		job = dict(job, clips = [ dict(job.get('clips')[number], parts = [ (frame, frame + 1) ]) ])
	size = edited_size(job.get('clips')[0])
	graph = build_graph(job, scaled_size(*size, options.get('size')) if options.get('size') else size, None, False)
	filters = []
	if every.endswith('s'):
		filters.append("select='isnan(prev_selected_t)+gte(t-prev_selected_t,%.4f)'" % (1 / float(every[:-1]) - 0.002))
	elif every not in [ 'all', 'current' ]:
		filters.append("select='not(mod(n,%d))'" % int(every))
	if options.get('format') == 'jpg':
		filters.append('format=yuvj420p')
	args = job_inputs(job) + [ '-filter_complex', graph + ';[v]%s[i]' % ','.join(filters or [ 'null' ]), '-map', '[i]' ] + IMAGE_ARGS[options.get('format')]
	if every == 'current':
		return [ args + [ '-frames:v', '1', '-update', '1', target ] ]
	# a percent sign in a name would read as another number
	return [ args + [ '-fps_mode', 'passthrough', os.path.join(target, path_stem(job.get('clips')[0]) + '_').replace('%', '%%') + '%05d.' + options.get('format') ] ]


def audio_commands(job : Dict[str, Any], target : str) -> List[List[str]]:
	options = job.get('options')
	rate = [] if options.get('format') in LOSSLESS_AUDIO else [ '-b:a', AUDIO_RATES[options.get('quality')] ]
	return [ job_inputs(job) + [ '-filter_complex', build_graph(job, edited_size(job.get('clips')[0]), None, True, False), '-map', '[a]', '-vn' ] + AUDIO_FORMATS[options.get('format')][1] + rate + [ target ] ]


class Exporter(QObject):
	"""runs a job's commands one after the other, next to whatever FaceFusion is doing"""
	# 0 to 1, or -1 while it cannot be told
	progress = Signal(float)
	# the finished file or folder and '', or '' and what went wrong ('' for a stop)
	finished = Signal(str, str)

	def __init__(self, parent : Optional[QObject] = None) -> None:
		super().__init__(parent)
		self.process : Optional[QProcess] = None
		self.job : Dict[str, Any] = {}
		self.commands : List[List[str]] = []
		self.step = 0
		self.output = ''
		self.part = ''
		self.errors = b''
		self.buffer = b''
		self.stopped = False
		self.started_at = 0.0

	def is_running(self) -> bool:
		return self.process is not None

	def elapsed(self) -> float:
		return time.monotonic() - self.started_at

	def start(self, job : Dict[str, Any], output : str) -> None:
		is_file = bool(output_extension(job))
		self.job = job
		self.output = output
		self.part = free_path(part_path(output, is_file), is_file)
		self.commands = build_commands(job, self.part)
		self.step = 0
		self.errors = b''
		self.stopped = False
		self.started_at = time.monotonic()
		try:
			os.makedirs(os.path.dirname(output) if is_file else self.part, exist_ok = True)
		except OSError as error:
			self.finished.emit('', 'The output folder could not be made: %s' % (error.strerror or error))
			return
		self.run_step()

	def run_step(self) -> None:
		self.buffer = b''
		self.process = QProcess(self)
		self.process.readyReadStandardOutput.connect(self.read_progress)
		self.process.readyReadStandardError.connect(self.read_errors)
		self.process.finished.connect(self.on_finished)
		self.process.errorOccurred.connect(self.on_error)
		self.progress.emit(-1.0 if len(self.commands) > self.step + 1 else 0.0)
		self.process.start(shutil.which('ffmpeg') or 'ffmpeg', [ '-hide_banner', '-loglevel', 'error', '-nostdin', '-y', '-progress', 'pipe:1', '-nostats' ] + self.commands[self.step])

	def read_progress(self) -> None:
		self.buffer += self.process.readAllStandardOutput().data()
		lines = self.buffer.split(b'\n')
		self.buffer = lines.pop()
		if len(self.commands) > self.step + 1:
			return
		ratio = None
		pictures = self.job.get('kind') == 'images'
		for line in lines:
			name, _, value = line.decode('ascii', 'ignore').strip().partition('=')
			# a series of pictures has no running time, it goes by how many are written
			if name == ('frame' if pictures else 'out_time_us') and value.lstrip('-').isdigit():
				whole = image_count(self.job, self.job.get('options').get('every')) if pictures else total_seconds(self.job) * 1000000
				ratio = int(value) / whole
		if ratio is not None:
			self.progress.emit(min(1.0, max(0.0, ratio)))

	def read_errors(self) -> None:
		# the end of it is enough to say what went wrong
		self.errors = (self.errors + self.process.readAllStandardError().data())[-8000:]

	def on_error(self, error) -> None:
		# every other error is followed by finished
		if error == QProcess.ProcessError.FailedToStart:
			self.drop_process()
			self.clean_up()
			self.finished.emit('', 'ffmpeg could not be started, check that it is installed.')

	def drop_process(self) -> None:
		process, self.process = self.process, None
		if process:
			process.deleteLater()

	def on_finished(self, code : int, status) -> None:
		self.read_errors()
		self.drop_process()
		if self.stopped:
			self.clean_up()
			self.finished.emit('', '')
			return
		failed = code != 0 or status != QProcess.ExitStatus.NormalExit
		if not failed and self.step + 1 < len(self.commands):
			self.step += 1
			self.run_step()
			return
		is_file = bool(output_extension(self.job))
		if not failed and not (os.path.getsize(self.part) if is_file and os.path.isfile(self.part) else not is_file and os.listdir(self.part)):
			failed = True
		if failed:
			lines = [ line.strip() for line in self.errors.decode('utf-8', 'replace').splitlines() if line.strip() ]
			self.clean_up()
			self.finished.emit('', lines[-1] if lines else 'ffmpeg saved nothing.')
			return
		try:
			# another program may have taken the name since the start
			self.output = free_path(self.output, is_file)
			os.rename(self.part, self.output)
		except OSError as error:
			self.finished.emit('', 'The file is saved as %s but could not be renamed: %s' % (os.path.basename(self.part), error.strerror or error))
			return
		self.clean_up()
		self.finished.emit(self.output, '')

	def clean_up(self) -> None:
		"""takes away the unfinished output, only ever the part file or folder this run made itself"""
		for path in [ self.part, self.part + '.palette.png' ]:
			try:
				if os.path.isfile(path):
					os.remove(path)
			except OSError:
				pass
		if os.path.isdir(self.part):
			shutil.rmtree(self.part, ignore_errors = True)

	def stop(self, wait : bool = False) -> None:
		if self.process:
			self.stopped = True
			process = self.process
			process.kill()
			if wait:
				process.waitForFinished(3000)
