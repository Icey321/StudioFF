"""what the Video Editor page saves: the ffmpeg commands for a trimmed video, an animation, pictures or the sound, and the
process that runs them. a trim is a range of frames, start is the first one kept and end the one after the last"""
import json
import math
import os
import shutil
import subprocess
import time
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


def is_trimmed(job : Dict[str, Any]) -> bool:
	return job.get('start') > 0 or job.get('end') < job.get('frames')


def input_args(job : Dict[str, Any]) -> List[str]:
	"""the source and the part of it that is kept. it starts a quarter frame early, so rounding cannot drop the first frame"""
	start, end, fps = job.get('start'), job.get('end'), job.get('fps')
	args = []
	if start > 0:
		args += [ '-ss', '%.6f' % ((start - 0.25) / fps) ]
	if end < job.get('frames'):
		args += [ '-t', '%.6f' % ((end - start) / fps) ]
	return args + [ '-i', job.get('path') ]


def even(value : float) -> int:
	return max(2, int(round(value / 2)) * 2)


def scaled_size(width : int, height : int, short_side : Optional[int]) -> tuple:
	"""the size with its short side this long, so 720 is 720p for a wide video and for an upright one. both sides are even,
	most video codecs take nothing else"""
	scale = min(1.0, short_side / min(width, height)) if short_side else 1.0
	return even(width * scale), even(height * scale)


def color_filters(job : Dict[str, Any]) -> List[str]:
	return [ TONEMAP ] if job.get('hdr') else []


def image_count(job : Dict[str, Any], every : str) -> int:
	"""how many pictures a choice of frames makes: 'all', 'current', a step like '5' or a rate like '1s'"""
	total = max(1, job.get('end') - job.get('start'))
	if every == 'current':
		return 1
	if every.endswith('s'):
		return max(1, math.ceil(total / (job.get('fps') / float(every[:-1])) - 0.01))
	return math.ceil(total / (1 if every == 'all' else int(every)))


def output_extension(job : Dict[str, Any]) -> str:
	"""the extension the job's file gets, '' for a folder of pictures"""
	kind, options = job.get('kind'), job.get('options')
	if kind == 'video':
		return os.path.splitext(job.get('path'))[1].lower() if options.get('copy') else VIDEO_FORMATS[options.get('format')][0]
	if kind == 'images' and options.get('every') != 'current':
		return ''
	if kind == 'audio':
		return AUDIO_FORMATS[options.get('format')][0]
	return '.' + options.get('format')


def automatic_name(job : Dict[str, Any]) -> str:
	stem = os.path.splitext(os.path.basename(job.get('path')))[0]
	if job.get('kind') == 'images':
		return '%s frame %d' % (stem, job.get('current')) if job.get('options').get('every') == 'current' else stem + ' frames'
	return stem + ' trimmed' if is_trimmed(job) else stem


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
	sound = [ '-map', '0:a:0?' ] if options.get('sound') else [ '-an' ]
	if options.get('copy'):
		return [ input_args(job) + [ '-map', '0:v:0' ] + sound + [ '-c', 'copy', target ] ]
	_, codec, quality_flag, qualities, video_args, audio_args = VIDEO_FORMATS[options.get('format')]
	width, height = scaled_size(job.get('width'), job.get('height'), options.get('size'))
	# no setpts here: ffmpeg forgets the frame rate after it and falls back to 25
	filters = color_filters(job) + [ 'scale=%d:%d:%s' % (width, height, SCALE_FLAGS) ]
	if options.get('fps'):
		filters.append('fps=%s' % options.get('fps'))
	quality = [ quality_flag, str(qualities[QUALITIES.index(options.get('quality'))]) ]
	return [ input_args(job) + [ '-map', '0:v:0' ] + sound + [ '-vf', ','.join(filters), '-c:v', codec ] + quality + video_args + (audio_args if options.get('sound') else []) + [ target ] ]


def animation_commands(job : Dict[str, Any], target : str) -> List[List[str]]:
	options = job.get('options')
	filters = color_filters(job)
	if options.get('fps'):
		filters.append('fps=%s' % options.get('fps'))
	width = min(options.get('width') or job.get('width'), job.get('width'))
	filters.append('scale=%d:%d:%s' % (width, max(1, round(job.get('height') * width / job.get('width'))), SCALE_FLAGS))
	chain = ','.join(filters)
	once = options.get('loop') == 'once'
	if options.get('format') == 'webp':
		return [ input_args(job) + [ '-map', '0:v:0', '-an', '-vf', chain, '-c:v', 'libwebp_anim', '-quality', '80', '-loop', '1' if once else '0', target ] ]
	# the best 256 colors first, then the gif with them. in one run ffmpeg would hold every frame in memory in between
	palette = target + '.palette.png'
	return\
	[
		input_args(job) + [ '-map', '0:v:0', '-an', '-vf', chain + ',palettegen=stats_mode=diff', '-frames:v', '1', '-update', '1', palette ],
		input_args(job) + [ '-i', palette, '-an', '-filter_complex', '[0:v:0]%s[v];[v][1:v]paletteuse=dither=sierra2_4a:diff_mode=rectangle' % chain, '-loop', '-1' if once else '0', target ]
	]


def image_commands(job : Dict[str, Any], target : str) -> List[List[str]]:
	options = job.get('options')
	every = options.get('every')
	size = options.get('size')
	filters = []
	if every == 'current':
		# one frame from the playhead, wherever the trim is
		job = dict(job, start = job.get('current'), end = job.get('current') + 1)
	elif every.endswith('s'):
		filters.append("select='isnan(prev_selected_t)+gte(t-prev_selected_t,%.4f)'" % (1 / float(every[:-1]) - 0.002))
	elif every != 'all':
		filters.append("select='not(mod(n,%d))'" % int(every))
	filters += color_filters(job)
	if size:
		filters.append('scale=%d:%d:%s' % (scaled_size(job.get('width'), job.get('height'), size) + (SCALE_FLAGS,)))
	if options.get('format') == 'jpg':
		filters.append('format=yuvj420p')
	args = input_args(job) + [ '-map', '0:v:0', '-an' ] + ([ '-vf', ','.join(filters) ] if filters else []) + IMAGE_ARGS[options.get('format')]
	if every == 'current':
		return [ args + [ '-frames:v', '1', '-update', '1', target ] ]
	stem = os.path.splitext(os.path.basename(job.get('path')))[0]
	# a percent sign in a name would read as another number
	return [ args + [ '-fps_mode', 'passthrough', os.path.join(target, stem + '_').replace('%', '%%') + '%05d.' + options.get('format') ] ]


def audio_commands(job : Dict[str, Any], target : str) -> List[List[str]]:
	options = job.get('options')
	rate = [] if options.get('format') in LOSSLESS_AUDIO else [ '-b:a', AUDIO_RATES[options.get('quality')] ]
	return [ input_args(job) + [ '-map', '0:a:0', '-vn' ] + AUDIO_FORMATS[options.get('format')][1] + rate + [ target ] ]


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
				whole = image_count(self.job, self.job.get('options').get('every')) if pictures else (self.job.get('end') - self.job.get('start')) / self.job.get('fps') * 1000000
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
