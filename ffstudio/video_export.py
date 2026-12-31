"""what the Video Editor page saves: the ffmpeg commands for a trimmed video, an animation, pictures or the sound, and the
process that runs them. a kept part is a range of frames, start is the first one and end the one after the last"""
import json
import math
import os
import shutil
import subprocess
import tempfile
import time
from fractions import Fraction
from typing import Any, Dict, List, Optional

from PySide6.QtCore import QObject, QProcess, Signal

from ffstudio.environment import CREATE_NO_WINDOW
from ffstudio.output_name import clean_name
from ffstudio.platforms import IS_WINDOWS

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
# the longest command given to ffmpeg as it is, a longer one gets its filters from a file
COMMAND_LIMIT = 30000
SCALE_FLAGS = 'flags=lanczos+accurate_rnd+full_chroma_int'
# the transfer curves of hdr video, an iphone's is the second one
HDR_TRANSFERS = [ 'smpte2084', 'arib-std-b67' ]
# hdr turned into the usual colors, without it the picture comes out gray and flat
TONEMAP = 'zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p'


# how much red and blue count for the brightness in each way a video can store its colors
COLOR_MATRICES = { 'bt709': (0.2126, 0.0722), 'bt601': (0.299, 0.114), 'bt2020': (0.2627, 0.0593) }
MATRIX_NAMES = { 'bt709': 'bt709', 'bt2020nc': 'bt2020', 'bt2020c': 'bt2020' }


def color_matrix(stream : Dict[str, Any]) -> tuple:
	"""which of COLOR_MATRICES a video uses, and whether that is a guess. a file that does not say is taken the way players
	do it, by its height"""
	if not str(stream.get('pix_fmt')).startswith('yuv'):
		return 'bt601', False
	space = stream.get('color_space', 'unknown')
	if space in [ 'unknown', 'unspecified', 'reserved' ]:
		return 'bt709' if int(stream.get('height') or 0) > 576 else 'bt601', True
	return MATRIX_NAMES.get(space, 'bt601'), False


def probe_streams(path : str) -> Dict[str, Any]:
	"""whether the file has sound and hdr colors, and how its colors are stored. a file that cannot be probed counts as having sound, ffmpeg then says so itself"""
	ffprobe = shutil.which('ffprobe')
	try:
		output = subprocess.run([ ffprobe or 'ffprobe', '-v', 'error', '-show_entries', 'stream=codec_type,color_transfer,color_space,pix_fmt,height', '-of', 'json', path ], capture_output = True, timeout = 20, creationflags = CREATE_NO_WINDOW).stdout
		streams = json.loads(output).get('streams') or []
	except (OSError, ValueError, subprocess.SubprocessError):
		streams = []
	if not streams:
		return { 'audio': True, 'hdr': False }
	videos = [ stream for stream in streams if stream.get('codec_type') == 'video' ]
	matrix, guessed = color_matrix(videos[0]) if videos else ('bt601', False)
	return\
	{
		'audio': any(stream.get('codec_type') == 'audio' for stream in streams),
		'hdr': bool(videos) and videos[0].get('color_transfer') in HDR_TRANSFERS and has_zscale(),
		'matrix': matrix,
		# ffmpeg takes a file that does not say for bt601, so it has to be told
		'unmarked': guessed and matrix == 'bt709'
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
#     unmarked: an hd video that does not say how its colors are stored, see color_matrix
#     and what EFFECTS holds: speed, smooth (new frames in slow motion), pitch (kept or not), steady, edges, volume and the
#       changes to the picture. cues are its subtitles as (start, end, text) in seconds of the file
#   items: the texts and logos, see Item.job in video_text. subtitles: what SUBTITLES holds
#     still: an image that shows for as long as its frames last, file is its png and zoom how it moves (see zoom_at)
#     sequence: numbered images as (the pattern of their names, the first number)
#     side: the original shown beside it: path, fps, width, height, hdr, unmarked, start in seconds, and what SIDE holds
#     sound_file: where its sound comes from when that is another file, from sound_start seconds on
#   mix: what SOUND holds, for the sound of the whole video
#   join: style ('cut', 'fade' or 'black'), seconds and fit ('bars' or 'fill'), only used with several clips
#   current: (clip number, frame), for a single picture


# what a clip has when nothing is changed, a job may leave these out
EFFECTS = { 'speed': 1.0, 'smooth': False, 'pitch': True, 'steady': 'off', 'edges': 'zoom', 'volume': 1.0, 'brightness': 0, 'contrast': 0, 'color': 0, 'sharpen': 'off', 'grain': 'off', 'stripes': False }
# what of these changes the picture, colors go from -50 to 50
PICTURE = [ 'brightness', 'contrast', 'color', 'sharpen', 'grain', 'stripes' ]
SHARPEN = { 'light': 'unsharp=5:5:0.6:5:5:0', 'strong': 'unsharp=5:5:1.2:5:5:0' }
GRAIN = { 'light': 'hqdn3d=3', 'strong': 'hqdn3d=8' }
SOUND_FILE = 'sound.mka'
SUBTITLES = { 'how': 'picture', 'size': 'medium', 'place': 'bottom' }
# the subtitle track each kind of video file can hold, avi holds none
SUBTITLE_CODECS = { '.mp4': 'mov_text', '.mov': 'mov_text', '.mkv': 'srt', '.webm': 'webvtt' }
# how softly a text or a logo comes and goes, in seconds
ITEM_FADE = 0.3
ITEM_SECONDS = 5.0
SOUND = { 'noise': 'off', 'even': False, 'fade': 0.0, 'music': '', 'keep': True, 'music_volume': 0.25 }
# seconds of camera movement that are evened out
STEADY = { 'light': 0.3, 'medium': 0.6, 'strong': 1.5 }
NOISE = { 'light': 'highpass=f=60,afftdn=nr=12:nf=-40', 'strong': 'highpass=f=100,afftdn=nr=24:nf=-35' }
# how long music takes to fade away at the end of the video
MUSIC_FADE = 2.0


# the layouts are 'side', 'stack' and 'split'
SIDE = { 'layout': 'side', 'first': 'original', 'names': True, 'sound': 'result' }
# a slow zoom grows by this much a second, up to the second number
ZOOM_SPEED, ZOOM_MOST = 0.04, 0.25
# for a video that does not say how its colors are stored
MARK_COLORS = 'setparams=colorspace=bt709'
# an image's colors turned into those of a video, and marked as such. unmarked ones come out a little off in most players
IMAGE_COLORS = 'scale=out_color_matrix=bt709:out_range=tv,format=yuv444p'


def effect(clip : Dict[str, Any], name : str) -> Any:
	return clip.get(name, EFFECTS[name])


def mix(job : Dict[str, Any], name : str) -> Any:
	return (job.get('mix') or {}).get(name, SOUND[name])


def kept_frames(clip : Dict[str, Any]) -> int:
	return sum(end - start for start, end in clip.get('parts'))


def clip_seconds(clip : Dict[str, Any]) -> float:
	"""how long it plays at its speed, whole frames"""
	return max(1, round(kept_frames(clip) / effect(clip, 'speed'))) / clip.get('fps')


def fade_seconds(job : Dict[str, Any]) -> float:
	"""how long two clips overlap, whole frames and never more than half of the shortest clip. 0 for a straight cut"""
	clips, join = job.get('clips'), job.get('join') or {}
	if len(clips) < 2 or join.get('style', 'cut') == 'cut':
		return 0.0
	fps = clips[0].get('fps')
	return math.floor(min(join.get('seconds'), min(clip_seconds(clip) for clip in clips) / 2) * fps + 0.01) / fps


def total_seconds(job : Dict[str, Any]) -> float:
	return sum(clip_seconds(clip) for clip in job.get('clips')) - fade_seconds(job) * (len(job.get('clips')) - 1)


def clip_start(job : Dict[str, Any], number : int) -> float:
	"""where a clip begins in the whole video, a fade starts it before the one in front is over"""
	return sum(clip_seconds(clip) for clip in job.get('clips')[:number]) - fade_seconds(job) * number


def output_time(job : Dict[str, Any], number : int, frame : int) -> float:
	"""where a clip's frame is in the whole video. one that is cut out counts as the next kept one"""
	clip = job.get('clips')[number]
	before = sum(min(max(0, frame - start), end - start) for start, end in clip.get('parts'))
	return clip_start(job, number) + min(before / clip.get('fps') / effect(clip, 'speed'), clip_seconds(clip))


def item_span(job : Dict[str, Any], item : Dict[str, Any]) -> tuple:
	"""when a text or a logo shows, in seconds of the whole video"""
	total = total_seconds(job)
	if item.get('shows') == 'clip':
		start = clip_start(job, item.get('clip'))
		return start, min(total, start + clip_seconds(job.get('clips')[item.get('clip')]))
	return { 'first': (0.0, min(ITEM_SECONDS, total)), 'last': (max(0.0, total - ITEM_SECONDS), total) }.get(item.get('shows'), (0.0, total))


def item_opacity(job : Dict[str, Any], item : Dict[str, Any], seconds : float) -> float:
	"""how much of it shows at a moment. one that is there the whole time does not fade"""
	start, end = item_span(job, item)
	if start <= 0 and end >= total_seconds(job):
		return 1.0
	fade = min(ITEM_FADE, (end - start) / 2)
	return min(1.0, max(0.0, min(seconds - start, end - seconds) / fade))


def timeline_cues(job : Dict[str, Any]) -> List[tuple]:
	"""the subtitles of all clips where they are in the whole video, without what is cut out"""
	cues = []
	for number, clip in enumerate(job.get('clips')):
		place = clip_start(job, number)
		for start, end in clip.get('parts'):
			first, last = start / clip.get('fps'), end / clip.get('fps')
			speed = effect(clip, 'speed')
			for cue_start, cue_end, text in clip.get('cues') or []:
				if cue_start < last and cue_end > first:
					begin, finish = place + (max(cue_start, first) - first) / speed, place + (min(cue_end, last) - first) / speed
					# one that goes on over a cut stays one
					if cues and cues[-1][2] == text and abs(cues[-1][1] - begin) < 0.002:
						cues[-1] = (cues[-1][0], finish, text)
					else:
						cues.append((begin, finish, text))
			place += (last - first) / speed
	return cues


def has_cues(job : Dict[str, Any]) -> bool:
	return any(clip.get('cues') for clip in job.get('clips'))


def has_track(job : Dict[str, Any]) -> bool:
	"""whether the subtitles go into the file as a track to turn on and off. what cannot hold one gets them in the picture"""
	return (job.get('subtitles') or {}).get('how') == 'track' and job.get('kind') == 'video' and output_extension(job) in SUBTITLE_CODECS and bool(timeline_cues(job))


def is_drawn_on(job : Dict[str, Any]) -> bool:
	return bool(job.get('items')) or has_cues(job)


def is_single(job : Dict[str, Any]) -> bool:
	"""one part of one clip, which needs nothing put together"""
	return len(job.get('clips')) == 1 and len(job.get('clips')[0].get('parts')) == 1


def is_trimmed(clip : Dict[str, Any]) -> bool:
	return clip.get('parts') != [ (0, clip.get('frames')) ]


def is_edited(clip : Dict[str, Any]) -> bool:
	return bool(clip.get('rotate') or clip.get('flip_h') or clip.get('flip_v') or clip.get('crop'))


def changes_sound(job : Dict[str, Any]) -> bool:
	return any(effect(clip, 'volume') != 1 for clip in job.get('clips')) or bool(mix(job, 'noise') != 'off' or mix(job, 'even') or mix(job, 'fade') or mix(job, 'music'))


def is_image(clip : Dict[str, Any]) -> bool:
	return bool(clip.get('still') or clip.get('sequence'))


def has_names(clip : Dict[str, Any]) -> bool:
	"""whether something is drawn over the two pictures side by side: their names, or the line between two halves"""
	return bool(clip.get('side')) and (clip.get('side').get('names') or clip.get('side').get('layout') == 'split')


def zoom_at(clip : Dict[str, Any], progress : float) -> float:
	"""how large an image is shown at a moment from 0 to 1 of its time"""
	most = min(ZOOM_MOST, ZOOM_SPEED * clip.get('frames') / clip.get('fps'))
	return 1 + most * { 'in': progress, 'out': 1 - progress, 'both': 1 - abs(2 * progress - 1) }.get(clip.get('zoom'), 0)


def is_direct(job : Dict[str, Any], sound : bool) -> bool:
	"""one part at its own speed and with its own sound goes straight through, which also keeps an uneven frame rate"""
	clip = job.get('clips')[0]
	return is_single(job) and not (clip.get('still') or clip.get('side') or clip.get('sound_file')) and effect(clip, 'speed') == 1 and not (sound and changes_sound(job))


def can_copy(job : Dict[str, Any]) -> bool:
	"""whether Trim Only can make it: one part of a video where nothing else is changed"""
	clip = job.get('clips')[0]
	return is_direct(job, True) and not is_image(clip) and not is_edited(clip) and effect(clip, 'steady') == 'off' and not is_drawn_on(job) and all(effect(clip, name) == EFFECTS[name] for name in PICTURE) and os.path.splitext(clip.get('path'))[1].lower() != '.gif'


def input_args(clip : Dict[str, Any], part : tuple) -> List[str]:
	"""a clip's file and the part of it that is read. it starts a quarter frame early, so rounding cannot drop the first frame"""
	start, end = part
	fps = clip.get('fps')
	args = []
	if clip.get('still'):
		return [ '-framerate', rate_text(fps), '-i', clip.get('file') ]
	if clip.get('sequence'):
		pattern, first = clip.get('sequence')
		return [ '-framerate', rate_text(fps), '-start_number', str(first + start), '-t', '%.6f' % ((end - start) / fps), '-i', pattern ]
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


def music_input(job : Dict[str, Any]) -> List[str]:
	"""the music comes after the clips and starts over until the video ends"""
	return [ '-stream_loop', '-1', '-vn', '-i', mix(job, 'music') ] if mix(job, 'music') else []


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


def framed_size(clip : Dict[str, Any]) -> tuple:
	"""the size of a clip's picture with the original beside it"""
	width, height = edited_size(clip)
	layout = (clip.get('side') or {}).get('layout')
	return width * (2 if layout == 'side' else 1), height * (2 if layout == 'stack' else 1)


def canvas_size(job : Dict[str, Any]) -> tuple:
	"""the size of the whole picture before it is made smaller, the first clip's"""
	return job.get('canvas') or framed_size(job.get('clips')[0])


def output_size(job : Dict[str, Any]) -> tuple:
	"""the size of the picture in the saved file"""
	options, (width, height) = job.get('options'), canvas_size(job)
	if job.get('kind') == 'animation':
		wanted = min(options.get('width') or width, width)
		return wanted, max(1, round(height * wanted / width))
	return scaled_size(width, height, options.get('size')) if job.get('kind') == 'video' or options.get('size') else (width, height)


def color_values(clip : Dict[str, Any]) -> tuple:
	"""ffmpeg's brightness, contrast and saturation for the sliders"""
	return effect(clip, 'brightness') / 200, 1 + effect(clip, 'contrast') / 100, 1 + effect(clip, 'color') / 50


def picture_filters(clip : Dict[str, Any], index : int = 0) -> List[str]:
	"""hdr colors, stripes and grain, then steadied, turned, flipped and cropped, at last the look. index is the input's number"""
	filters = [ IMAGE_COLORS ] if is_image(clip) else [ TONEMAP ] if clip.get('hdr') else [ MARK_COLORS ] if clip.get('unmarked') else []
	filters += [ 'bwdif=mode=send_frame:deint=all' ] if effect(clip, 'stripes') else []
	filters += [ GRAIN[effect(clip, 'grain')] ] if effect(clip, 'grain') != 'off' else []
	filters += shape_filters(clip, index)
	if color_values(clip) != (0, 1, 1):
		filters.append('eq=brightness=%.4f:contrast=%.4f:saturation=%.4f' % color_values(clip))
	filters += [ SHARPEN[effect(clip, 'sharpen')] ] if effect(clip, 'sharpen') != 'off' else []
	return filters


def shape_filters(clip : Dict[str, Any], index : int) -> List[str]:
	"""steadied, turned, flipped and cropped, what the original beside a clip gets as well"""
	filters = []
	if effect(clip, 'steady') != 'off':
		smoothing = max(1, round(STEADY[effect(clip, 'steady')] * clip.get('fps')))
		filters.append('vidstabtransform=input=%s:smoothing=%d:interpol=bicubic:%s' % (steady_file(index), smoothing, 'crop=black:optzoom=0' if effect(clip, 'edges') == 'black' else 'optzoom=1'))
	filters += { 90: [ 'transpose=clock' ], 180: [ 'hflip', 'vflip' ], 270: [ 'transpose=cclock' ] }.get(clip.get('rotate'), [])
	filters += [ 'hflip' ] if clip.get('flip_h') else []
	filters += [ 'vflip' ] if clip.get('flip_v') else []
	if clip.get('crop'):
		x, y, width, height = clip.get('crop')
		filters.append('crop=%d:%d:%d:%d' % (width, height, x, y))
	return filters


def still_filters(clip : Dict[str, Any], part : tuple, rate : str, fitting : List[str]) -> List[str]:
	"""an image made to last, and slowly zoomed. it gets its size before that, so ffmpeg does it once and not for every frame"""
	steps = Fraction(rate) / Fraction(clip.get('fps')).limit_denominator(1001)
	count = max(1, round((part[1] - part[0]) * steps))
	filters = fitting[:1] + [ 'loop=loop=-1:size=1', 'setpts=N/(%s)/TB' % rate, 'fps=%s' % rate, 'trim=end_frame=%d' % count ]
	if clip.get('zoom', 'off') != 'off':
		# in counts from 1
		progress = '((in-1+%.4f)/%.4f)' % (part[0] * steps, max(1, clip.get('frames') * steps - 1))
		share = { 'in': progress, 'out': '(1-%s)' % progress, 'both': '(1-abs(2*%s-1))' % progress }[clip.get('zoom')]
		half = '/2/(1+%.6f*%s)' % (min(ZOOM_MOST, ZOOM_SPEED * clip.get('frames') / clip.get('fps')), share)
		corners = [ "%s%d='%s/2%s%s%s'" % (axis, corner, side, sign, side, half) for corner, signs in enumerate([ '--', '+-', '-+', '++' ]) for axis, side, sign in zip('xy', 'WH', signs) ]
		filters.append('perspective=%s:interpolation=cubic:eval=frame' % ':'.join(corners))
	return filters + fitting[1:]


def original_is_over(clip : Dict[str, Any], part : tuple) -> bool:
	"""whether the original beside a clip has ended before the part starts"""
	side = clip.get('side')
	return bool(side.get('frames')) and part[0] / clip.get('fps') + side.get('start', 0) > (side.get('frames') - 1.25) / side.get('fps')


def original_input(clip : Dict[str, Any], part : tuple) -> List[str]:
	"""the same stretch of time from the original beside a clip, its last moment when it is over by then"""
	side, fps = clip.get('side'), clip.get('fps')
	if original_is_over(clip, part):
		start = max(0.0, side.get('frames') / side.get('fps') - 0.5)
		return ([ '-ss', '%.6f' % start ] if start > 0 else []) + [ '-i', side.get('path') ]
	start = part[0] / fps + side.get('start', 0)
	return ([ '-ss', '%.6f' % (start - 0.25 / fps) ] if start > 0 else []) + [ '-t', '%.6f' % ((part[1] - part[0]) / fps + 1), '-i', side.get('path') ]


def side_graph(clip : Dict[str, Any], index : int, original : int, names : int, rate : str, part : tuple, filters : List[str], fitting : List[str]) -> List[str]:
	"""a part of a clip and of its original put together as [v index]. original and names are the numbers of their inputs"""
	side = clip.get('side')
	size = (clip.get('width'), clip.get('height'))
	count = max(1, round((part[1] - part[0]) / clip.get('fps') * Fraction(rate)))
	# its last picture over and over
	last = [ 'reverse', 'loop=loop=-1:size=1', 'setpts=N/(%s)/TB' % rate, 'trim=end_frame=%d' % (count + 2) ] if original_is_over(clip, part) else []
	other = last + [ 'fps=%s' % rate ] + ([ TONEMAP ] if side.get('hdr') else [ MARK_COLORS ] if side.get('unmarked') else []) + fit_filters({ 'width': side.get('width'), 'height': side.get('height') }, size, 'bars') + shape_filters(clip, index)
	# both go on with their last picture and the two together are cut to length, after a steady rate: ffmpeg gives what it puts
	# side by side no length, which would lose the last frame. an original that is over sooner stays that way too
	# not without an end: with no picture at all to go on with, ffmpeg would never finish
	endless = [ 'setsar=1', 'tpad=stop_mode=clone:stop=%d' % (count + 2) ]
	pictures = [ (original, other + endless, 'o'), (index, filters + endless, 'r') ]
	if side.get('first') == 'result':
		pictures.reverse()
	width, height = edited_size(clip)
	if side.get('layout') == 'split':
		half = width // 4 * 2
		pictures[0][1].append('crop=%d:%d:0:0' % (half, height))
		pictures[1][1].append('crop=%d:%d:%d:0' % (width - half, height, half))
	graph = [ '[%d:v:0]%s[%s%d]' % (number, ','.join(chain), name, index) for number, chain, name in pictures ]
	stacked = '%s%s=inputs=2' % (''.join('[%s%d]' % (name, index) for _, _, name in pictures), 'vstack' if side.get('layout') == 'stack' else 'hstack')
	if has_names(clip):
		graph.append('%s[h%d]' % (stacked, index))
		stacked = '[h%d][%d:v:0]overlay=format=yuv444:eof_action=repeat' % (index, names)
	return graph + [ '%s,%s[v%d]' % (stacked, ','.join(fitting + [ 'setsar=1', 'fps=%s' % rate, 'trim=end_frame=%d' % count ]), index) ]


def fit_filters(clip : Dict[str, Any], size : tuple, fit : str) -> List[str]:
	"""the clip's picture brought to the size of the output"""
	width, height = framed_size(clip)
	if (width, height) == size:
		return []
	plain = 'scale=%d:%d:%s' % (size + (SCALE_FLAGS,))
	# the same shape but for the rounding to even sides
	if abs(width / height - size[0] / size[1]) * size[1] <= 3:
		return [ plain ]
	if fit == 'fill':
		return [ plain + ':force_original_aspect_ratio=increase', 'crop=%d:%d' % size ]
	return [ plain + ':force_original_aspect_ratio=decrease', 'pad=%d:%d:(ow-iw)/2:(oh-ih)/2' % size ]


def part_rate(job : Dict[str, Any], clip : Dict[str, Any], fps : Optional[float], direct : bool) -> Optional[float]:
	"""the steady frame rate a part is brought to, None to leave it. a clip that changes speed keeps its own frames until then"""
	if direct:
		return fps
	return fps or job.get('clips')[0].get('fps') if effect(clip, 'speed') == 1 else clip.get('fps')


def steady_file(index : int) -> str:
	"""in the folder ffmpeg runs in, a full path with its drive colon is trouble inside a filter"""
	return 'steady%d.trf' % index


def steady_commands(job : Dict[str, Any], fps : Optional[float], sound : bool) -> List[List[str]]:
	"""the runs that look how the camera moves, one per part of a clip to steady, over the very frames the save then takes"""
	commands = []
	index = 0
	for clip in job.get('clips'):
		for part in clip.get('parts'):
			if effect(clip, 'steady') != 'off':
				rate = part_rate(job, clip, fps, is_direct(job, sound))
				filters = ([ 'fps=%s' % rate_text(rate) ] if rate else []) + [ 'vidstabdetect=shakiness=6:accuracy=15:result=%s' % steady_file(index) ]
				commands.append(input_args(clip, part) + [ '-map', '0:v:0', '-vf', ','.join(filters), '-f', 'null', '-' ])
			index += 1
	return commands


def speed_filters(clip : Dict[str, Any], rate : str) -> List[str]:
	"""the picture faster or slower. fps after setpts, which on its own makes ffmpeg fall back to 25"""
	speed = effect(clip, 'speed')
	if speed == 1:
		return []
	# new frames need a few to go by
	smooth = speed < 1 and effect(clip, 'smooth') and kept_frames(clip) >= 5
	return\
	[
		# the last frame stays a little longer, then the picture is cut to the length it should have
		'tpad=stop_mode=clone:stop=8',
		'settb=AVTB',
		'setpts=PTS/%s' % speed,
		('minterpolate=fps=%s:mi_mode=mci' if smooth else 'fps=%s') % rate,
		'trim=end_frame=%d' % max(1, round(clip_seconds(clip) * Fraction(rate)))
	]


def sound_filters(job : Dict[str, Any], clip : Dict[str, Any]) -> List[str]:
	"""a clip's sound: less noise, evened out, at its speed and its volume, and exactly as long as its picture"""
	speed, volume = effect(clip, 'speed'), effect(clip, 'volume')
	filters = []
	if clip.get('audio'):
		filters += [ NOISE[mix(job, 'noise')] ] if mix(job, 'noise') != 'off' else []
		# before the volume, or it would undo that
		filters += [ 'loudnorm=I=-16:TP=-1.5:LRA=11', 'aresample=48000' ] if mix(job, 'even') else []
		if speed != 1 and effect(clip, 'pitch'):
			# half and double at most in one go
			while not 0.5 <= speed <= 2:
				step = 0.5 if speed < 1 else 2.0
				filters.append('atempo=%s' % step)
				speed /= step
			filters.append('atempo=%s' % speed)
		elif speed != 1:
			filters += [ 'asetrate=%d' % round(48000 * speed), 'aresample=48000' ]
		filters += [ 'volume=%s' % volume ] if volume != 1 else []
	return filters + [ 'aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo', 'apad', 'atrim=duration=%.6f' % clip_seconds(clip) ]


def build_graph(job : Dict[str, Any], size : tuple, fps : Optional[float], sound : bool, pictures : bool = True) -> tuple:
	"""the filters that turn the inputs of job_inputs into one picture [v] and, with sound, one sound [a].
	parts of a clip follow each other with a straight cut, clips with the join's style. returns the inputs it needs after those
	of the clips, and the filters"""
	clips, join = job.get('clips'), job.get('join') or {}
	if is_direct(job, sound):
		filters = ([ 'fps=%s' % rate_text(fps) ] if fps else []) + picture_filters(clips[0]) + fit_filters(clips[0], size, join.get('fit') or 'bars')
		extra, drawn = draw_filters(job, '[p]', 1, rate_text(fps or clips[0].get('fps'))) if pictures else ([], [])
		return extra, ';'.join(([ '[0:v:0]%s[p]' % ','.join(filters or [ 'null' ]) ] + drawn if pictures else []) + ([ '[0:a:0]anull[a]' ] if sound else []))
	# what is put together needs one steady frame rate
	rate = rate_text(fps or clips[0].get('fps'))
	graph = []
	extra : List[str] = []
	index = 0
	first_extra = len([ part for clip in clips for part in clip.get('parts') ])

	def silence(seconds : float, name : str) -> None:
		# as an input: ffmpeg crashes when a source inside the filters is all that is left to read from
		graph.append('[%d:a:0]aformat=sample_fmts=fltp:channel_layouts=stereo,apad,atrim=duration=%.6f[%s]' % (first_extra + extra.count('-i'), seconds, name))
		extra.extend([ '-f', 'lavfi', '-t', '%.6f' % seconds, '-i', 'anullsrc=r=48000:cl=stereo' ])

	# ffmpeg gives a single frame no length when it is put together with others, sound beside it does
	lone_clip = pictures and any(clip_seconds(clip) * clip.get('fps') < 1.5 for clip in clips)
	for number, clip in enumerate(clips):
		own_rate = rate_text(part_rate(job, clip, fps, False))
		names, sound_names = '', ''
		lone_part = any(end - start == 1 for start, end in clip.get('parts'))
		for start, end in clip.get('parts'):
			# as long as its picture to the sample
			seconds = (end - start) / clip.get('fps')
			if pictures:
				filters, fitting = picture_filters(clip, index), fit_filters(clip, size, join.get('fit') or 'bars')
				if clip.get('side'):
					original = first_extra + extra.count('-i')
					extra.extend(original_input(clip, (start, end)) + ([ '-i', 'names%d.png' % number ] if has_names(clip) else []))
					graph += side_graph(clip, index, original, original + 1, own_rate, (start, end), [ 'fps=%s' % own_rate ] + filters, fitting)
				else:
					filters = filters + still_filters(clip, (start, end), own_rate, fitting) if clip.get('still') else [ 'fps=%s' % own_rate ] + filters + fitting
					graph.append('[%d:v:0]%s[v%d]' % (index, ','.join(filters + [ 'setsar=1' ]), index))
				names += '[v%d]' % index
				if lone_part:
					silence(seconds, 'q%d' % index)
					names += '[q%d]' % index
			if sound and clip.get('audio'):
				source = index
				if clip.get('sound_file'):
					source = first_extra + extra.count('-i')
					begin = start / clip.get('fps') + clip.get('sound_start', 0)
					extra.extend(([ '-ss', '%.6f' % begin ] if begin > 0 else []) + [ '-t', '%.6f' % seconds, '-vn', '-i', clip.get('sound_file') ])
				# silence goes on where the sound is over. apad would wait forever for a sound that ended before the part starts
				silence(seconds, 'm%d' % index)
				graph.append('[%d:a:0]aresample=48000:async=1:first_pts=0,aformat=sample_fmts=fltp:channel_layouts=stereo[n%d];[n%d][m%d]concat=n=2:v=0:a=1,atrim=duration=%.6f[a%d]' % (source, index, index, index, seconds, index))
				sound_names += '[a%d]' % index
			index += 1
		count = len(clip.get('parts'))
		if pictures:
			graph.append('%sconcat=n=%d:v=1:a=%d[j%d]%s' % (names, count, lone_part, number, '[o%d];[o%d]anullsink' % (number, number) if lone_part else ''))
			graph.append('[j%d]%s[c%d]' % (number, ','.join([ 'fps=%s' % own_rate ] + speed_filters(clip, rate) + [ 'settb=AVTB' ]), number))
		if sound_names:
			graph.append('%sconcat=n=%d:v=0:a=1,%s[s%d]' % (sound_names, count, ','.join(sound_filters(job, clip)), number))
		elif sound or lone_clip:
			silence(clip_seconds(clip), 's%d' % number)
	with_sound = sound or lone_clip
	last, last_sound = '[c0]', '[s0]'
	fade = fade_seconds(job)
	if fade:
		length = clip_seconds(clips[0])
		for number in range(1, len(clips)):
			if pictures:
				graph.append('%s[c%d]xfade=transition=%s:duration=%.6f:offset=%.6f[x%d]' % (last, number, 'fadeblack' if join.get('style') == 'black' else 'fade', fade, length - fade, number))
				last = '[x%d]' % number
			if with_sound:
				# a sound that has all arrived before the fade begins makes acrossfade stop there and drop the rest, so it goes on with
				# silence that is cut off after the clip. by samples, times are rounded and would drift
				graph.append('[s%d]apad[e%d];%s[e%d]acrossfade=d=%.6f,atrim=end_sample=%d[y%d]' % (number, number, last_sound, number, fade, round((length + clip_seconds(clips[number]) - fade) * 48000), number))
			last_sound = '[y%d]' % number
			length += clip_seconds(clips[number]) - fade
	elif len(clips) > 1:
		names = ''.join(('[c%d]' % number if pictures else '') + ('[s%d]' % number if with_sound else '') for number in range(len(clips)))
		graph.append('%sconcat=n=%d:v=%d:a=%d%s%s' % (names, len(clips), pictures, with_sound, '[x]' if pictures else '', '[y]' if with_sound else ''))
		last, last_sound = '[x]', '[y]'
	if pictures:
		graph.append('%sfps=%s[p]' % (last, rate))
		drawn_inputs, drawn = draw_filters(job, '[p]', first_extra + extra.count('-i'), rate)
		extra += drawn_inputs
		graph += drawn
	if sound:
		graph += mix_filters(job, last_sound, first_extra + extra.count('-i'))
		extra += music_input(job)
	elif with_sound:
		graph.append('%sanullsink' % last_sound)
	return extra, ';'.join(graph)


def draw_filters(job : Dict[str, Any], name : str, index : int, rate : str) -> tuple:
	"""the texts, logos and subtitles over the joined picture, as [v], and the inputs they need, the first with this index.
	their files are the ones write_files makes"""
	total = total_seconds(job)
	# the drawn pictures last a little longer than the video, which ends it with shortest
	# yuv444 and not auto, with which ffmpeg 7.0.2 picks colors that crash it when the clip is steadied
	extra, graph = [], []
	for number, item in enumerate(job.get('items') or []):
		start, end = item_span(job, item)
		filters = [ 'format=rgba' ]
		if start > 0 or end < total:
			fade = min(ITEM_FADE, (end - start) / 2)
			filters += [ 'fade=t=in:st=%.6f:d=%.6f:alpha=1' % (start, fade), 'fade=t=out:st=%.6f:d=%.6f:alpha=1' % (end - fade, fade) ]
		extra += [ '-loop', '1', '-framerate', rate, '-t', '%.6f' % (total + 1), '-i', 'item%d.png' % number ]
		graph.append('[%d:v:0]%s[i%d]' % (index + number, ','.join(filters), number))
		graph.append("%s[i%d]overlay=x=main_w*%.6f-overlay_w/2:y=main_h*%.6f-overlay_h/2:format=yuv444:shortest=1:enable='between(t,%.6f,%.6f)'[d%d]" % (name, number, item.get('x'), item.get('y'), start - 0.001, end + 0.001, number))
		name = '[d%d]' % number
	burned = timeline_cues(job) and not has_track(job)
	graph.append('%s%s[v]' % (name, 'ass=subtitles.ass' if burned else 'null'))
	return extra, graph


def write_files(job : Dict[str, Any], folder : str) -> None:
	"""the files draw_filters and the subtitle track read, in the folder ffmpeg runs in"""
	from ffstudio.video_text import item_image, names_image, write_ass, write_srt

	job = as_still(job)
	size = output_size(job)
	for number, item in enumerate(job.get('items') or []):
		if not item_image(item, size).save(os.path.join(folder, 'item%d.png' % number)):
			raise OSError('a text or a logo could not be drawn')
	for number, clip in enumerate(job.get('clips')):
		if has_names(clip) and not names_image(clip.get('side'), framed_size(clip)).save(os.path.join(folder, 'names%d.png' % number)):
			raise OSError('the names could not be drawn')
	cues = timeline_cues(job)
	if cues and has_track(job):
		write_srt(os.path.join(folder, 'subtitles.srt'), cues)
	elif cues:
		look = dict(SUBTITLES, **(job.get('subtitles') or {}))
		write_ass(os.path.join(folder, 'subtitles.ass'), cues, size, look.get('size'), look.get('place'))


def makes_sound_apart(job : Dict[str, Any]) -> bool:
	"""whether a video's sound is made in a run before the picture. with several files for both in one run ffmpeg can wait for
	itself and never finish"""
	options = job.get('options')
	return job.get('kind') == 'video' and bool(options.get('sound')) and not options.get('copy') and has_sound(job) and not is_direct(job, True)


def needs_folder(job : Dict[str, Any]) -> bool:
	return job.get('kind') != 'audio' and (makes_sound_apart(job) or is_drawn_on(job) or any(effect(clip, 'steady') != 'off' or has_names(clip) for clip in job.get('clips')))


def as_still(job : Dict[str, Any]) -> Dict[str, Any]:
	"""for a single picture: the job of one frame from the playhead as the page shows it, wherever the cuts are"""
	if job.get('kind') != 'images' or job.get('options').get('every') != 'current' or job.get('canvas'):
		return job
	number, frame = job.get('current')
	clip = dict(job.get('clips')[number], parts = [ (frame, frame + 1) ], speed = 1.0, steady = 'off')
	seconds = output_time(job, number, frame)
	items = [ dict(item, shows = 'whole') for item in job.get('items') or [] if item_opacity(job, item, seconds) > 0 ]
	# what is drawn has its place on the whole picture, alone the clip keeps its own size
	return dict(job, clips = [ clip ], items = items, canvas = canvas_size(job) if is_drawn_on(job) else framed_size(clip))


def mix_filters(job : Dict[str, Any], name : str, music_index : int) -> List[str]:
	"""the sound of the joined clips with the music and the fades, as [a]"""
	total = total_seconds(job)
	graph = []
	if mix(job, 'music'):
		away = min(MUSIC_FADE, total / 2)
		graph.append('[%d:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,atrim=duration=%.6f,volume=%s,afade=t=out:st=%.6f:d=%.6f[music]' % (music_index, total, mix(job, 'music_volume'), total - away, away))
		if mix(job, 'keep'):
			graph.append('%s[music]amix=inputs=2:duration=first:normalize=0[mixed]' % name)
			name = '[mixed]'
		else:
			graph.append('%sanullsink' % name)
			name = '[music]'
	filters = []
	if mix(job, 'fade'):
		length = min(mix(job, 'fade'), total / 2)
		filters += [ 'afade=t=in:d=%.6f' % length, 'afade=t=out:st=%.6f:d=%.6f' % (total - length, length) ]
	if mix(job, 'music') or any(effect(clip, 'volume') > 1 for clip in job.get('clips')):
		# what got louder than the file can hold is held back and does not crackle
		filters.append('alimiter=limit=0.95:level=0:latency=1')
	return graph + [ '%s%s[a]' % (name, ','.join(filters or [ 'anull' ])) ]


def has_sound(job : Dict[str, Any]) -> bool:
	return bool(mix(job, 'music')) or any(clip.get('audio') for clip in job.get('clips'))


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
	stem = os.path.splitext(os.path.basename(clip.get('path')))[0]
	# frame_0001 and so on are together called frame
	return stem.rstrip('0123456789').rstrip(' _-.') or 'images' if clip.get('sequence') else stem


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
	if clips[0].get('side'):
		return stem + ' side by side'
	return stem + (' trimmed' if is_trimmed(clips[0]) else ' cropped' if clips[0].get('crop') else ' turned' if is_edited(clips[0]) else '' if can_copy(job) or is_image(clips[0]) else ' edited')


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
	job = as_still(job)
	return { 'video': video_commands, 'animation': animation_commands, 'images': image_commands, 'audio': audio_commands }[job.get('kind')](job, target)


def video_commands(job : Dict[str, Any], target : str) -> List[List[str]]:
	options = job.get('options')
	sound = bool(options.get('sound')) and has_sound(job)
	if options.get('copy'):
		return [ job_inputs(job) + [ '-map', '0:v:0' ] + ([ '-map', '0:a:0' ] if sound else [ '-an' ]) + [ '-c', 'copy', target ] ]
	_, codec, quality_flag, qualities, video_args, audio_args = VIDEO_FORMATS[options.get('format')]
	quality = [ quality_flag, str(qualities[QUALITIES.index(options.get('quality'))]) ]
	steps = []
	sound_args = [ '-map', '[a]' ] if sound else []
	apart = makes_sound_apart(job)
	extra, graph = build_graph(job, output_size(job), options.get('fps'), sound and not apart)
	if apart:
		sound_extra, sound_graph = build_graph(job, output_size(job), options.get('fps'), True, False)
		steps = [ job_inputs(job) + sound_extra + [ '-filter_complex', sound_graph, '-map', '[a]', '-c:a', 'flac', '-sample_fmt', 's32', SOUND_FILE ] ]
		sound_args = [ '-map', '%d:a:0' % (job_inputs(job) + extra).count('-i') ]
		extra = extra + [ '-i', SOUND_FILE ]
	track = []
	if has_track(job):
		track = [ '-map', '%d:s:0' % (job_inputs(job) + extra).count('-i'), '-c:s', SUBTITLE_CODECS[output_extension(job)] ]
		extra = extra + [ '-i', 'subtitles.srt' ]
	return steady_commands(job, options.get('fps'), sound and not apart) + steps + [ job_inputs(job) + extra + [ '-filter_complex', graph, '-map', '[v]' ] + sound_args + track + [ '-c:v', codec ] + quality + video_args + (audio_args if sound else []) + [ target ] ]


def animation_commands(job : Dict[str, Any], target : str) -> List[List[str]]:
	options = job.get('options')
	extra, graph = build_graph(job, output_size(job), options.get('fps'), False)
	inputs = job_inputs(job) + extra
	once = options.get('loop') == 'once'
	steady = steady_commands(job, options.get('fps'), False)
	if options.get('format') == 'webp':
		return steady + [ inputs + [ '-filter_complex', graph, '-map', '[v]', '-c:v', 'libwebp_anim', '-quality', '80', '-loop', '1' if once else '0', target ] ]
	# the best 256 colors first, then the gif with them. in one run ffmpeg would hold every frame in memory in between
	palette = target + '.palette.png'
	return steady +\
	[
		inputs + [ '-filter_complex', graph + ';[v]palettegen=stats_mode=diff[p]', '-map', '[p]', '-frames:v', '1', '-update', '1', palette ],
		inputs + [ '-i', palette, '-filter_complex', graph + ';[v][%d:v]paletteuse=dither=sierra2_4a:diff_mode=rectangle[g]' % inputs.count('-i'), '-map', '[g]', '-loop', '-1' if once else '0', target ]
	]


def image_commands(job : Dict[str, Any], target : str) -> List[List[str]]:
	options = job.get('options')
	every = options.get('every')
	extra, graph = build_graph(job, output_size(job), None, False)
	filters = []
	if every.endswith('s'):
		filters.append("select='isnan(prev_selected_t)+gte(t-prev_selected_t,%.4f)'" % (1 / float(every[:-1]) - 0.002))
	elif every not in [ 'all', 'current' ]:
		filters.append("select='not(mod(n,%d))'" % int(every))
	if options.get('format') == 'jpg':
		filters.append('format=yuvj420p')
	args = job_inputs(job) + extra + [ '-filter_complex', graph + ';[v]%s[i]' % ','.join(filters or [ 'null' ]), '-map', '[i]' ] + IMAGE_ARGS[options.get('format')]
	if every == 'current':
		return [ args + [ '-frames:v', '1', '-update', '1', target ] ]
	# a percent sign in a name would read as another number
	return steady_commands(job, None, False) + [ args + [ '-fps_mode', 'passthrough', os.path.join(target, path_stem(job.get('clips')[0]) + '_').replace('%', '%%') + '%05d.' + options.get('format') ] ]


def audio_commands(job : Dict[str, Any], target : str) -> List[List[str]]:
	options = job.get('options')
	rate = [] if options.get('format') in LOSSLESS_AUDIO else [ '-b:a', AUDIO_RATES[options.get('quality')] ]
	extra, graph = build_graph(job, edited_size(job.get('clips')[0]), None, True, False)
	return [ job_inputs(job) + extra + [ '-filter_complex', graph, '-map', '[a]', '-vn' ] + AUDIO_FORMATS[options.get('format')][1] + rate + [ target ] ]


def is_too_long(args : List[str]) -> bool:
	"""windows starts no program with more than 32767 characters of arguments, some are left for the rest of the command"""
	return IS_WINDOWS and len(subprocess.list2cmdline(args)) > COMMAND_LIMIT


def with_filter_file(args : List[str], path : str) -> List[str]:
	"""the same command with its filters read from a file, which is written here"""
	index = args.index('-filter_complex')
	with open(path, 'w', encoding = 'utf-8') as filter_file:
		filter_file.write(args[index + 1])
	return args[:index] + [ '-/filter_complex', path ] + args[index + 2:]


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
		# a folder of its own for the texts, the subtitles, the sound and what ffmpeg finds out about the camera, '' when it is not needed
		self.folder = ''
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
			long_steps = [ step for step, args in enumerate(self.commands) if is_too_long(args) and '-filter_complex' in args ]
			self.folder = tempfile.mkdtemp(prefix = 'studioff-') if needs_folder(job) or long_steps else ''
			if needs_folder(job):
				write_files(job, self.folder)
			for step in long_steps:
				self.commands[step] = with_filter_file(self.commands[step], os.path.join(self.folder, 'filters%d.txt' % step))
		except OSError as error:
			self.clean_up()
			self.finished.emit('', 'The save could not be prepared: %s' % (error.strerror or error))
			return
		self.run_step()

	def run_step(self) -> None:
		self.buffer = b''
		self.process = QProcess(self)
		if self.folder:
			self.process.setWorkingDirectory(self.folder)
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
			self.drop_folder()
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
		self.drop_folder()

	def drop_folder(self) -> None:
		if self.folder:
			shutil.rmtree(self.folder, ignore_errors = True)
			self.folder = ''

	def stop(self, wait : bool = False) -> None:
		if self.process:
			self.stopped = True
			process = self.process
			process.kill()
			if wait:
				process.waitForFinished(3000)
