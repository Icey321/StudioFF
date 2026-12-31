"""
Runs inside the FaceFusion Python environment (NOT the UI environment).

FaceFusion does not accept GIF targets, so this converts the GIF to a lossless
MP4, runs FaceFusion on it and turns the result back into a looping GIF.
A video target (such as the copy studio makes of an animated WebP) is run as it is
and turned into a looping GIF or animated WebP, whichever the output path names.

usage: python gif_run.py <target_gif_or_video> <output_gif_or_webp> <work_dir> -- <facefusion run args without -t / -o>
       python gif_run.py --finish <video> <output_gif_or_webp> <target_gif_or_video> [<facefusion run args>]   (face mapping's last step)
preview_worker.py imports run_gif to make the same run on the models it keeps loaded
"""
import os
import shutil
import subprocess
import sys
from typing import Callable, List, Optional, Tuple


def run_ffmpeg(ffmpeg : str, args) -> int:
	return subprocess.call([ ffmpeg, '-hide_banner', '-loglevel', 'error', '-y' ] + args)


def gif_to_video_args(gif_path : str, video_path : str) -> List[str]:
	"""the ffmpeg arguments that turn the gif into the video facefusion runs on, the nsfw check and previews use them too,
	since facefusion's nsfw filter can judge the converted frames differently from the gif's own"""
	# h264 needs even sizes, the padding is cropped off again at the end
	return [ '-i', gif_path, '-vf', 'pad=ceil(iw/2)*2:ceil(ih/2)*2', '-c:v', 'libx264', '-qp', '0', '-pix_fmt', 'yuv444p', video_path ]


def main() -> int:
	if sys.argv[1:2] == [ '--finish' ]:
		return finish(sys.argv[2:])
	return run_gif(sys.argv[1:], lambda args: subprocess.call([ sys.executable, 'facefusion.py' ] + args))


def run_gif(argv : List[str], run_facefusion : Callable[[List[str]], int]) -> int:
	"""argv as the usage above, run_facefusion makes the run from facefusion.py's arguments and returns its exit code"""
	separator = argv.index('--')
	target_path, output_path, work_dir = argv[:separator]
	facefusion_args = argv[separator + 1:]
	ffmpeg = shutil.which('ffmpeg')
	if not ffmpeg:
		print('ffmpeg was not found on PATH, it is needed to convert GIF files', flush = True)
		return 1

	os.makedirs(work_dir, exist_ok = True)
	gif_target = target_path.lower().endswith('.gif')
	temp_target = os.path.join(work_dir, 'target.mp4') if gif_target else target_path
	temp_output = os.path.join(work_dir, 'output.mp4')
	try:
		if gif_target:
			print('Converting GIF to video', flush = True)
			if run_ffmpeg(ffmpeg, gif_to_video_args(target_path, temp_target)):
				print('Could not convert ' + target_path, flush = True)
				return 1
		exit_code = run_facefusion(facefusion_args + [ '-t', temp_target, '-o', temp_output ])
		if exit_code or not os.path.isfile(temp_output):
			return exit_code or 1

		return video_to_animation(ffmpeg, temp_output, output_path, target_path, trim_filter(facefusion_args))
	finally:
		shutil.rmtree(work_dir, ignore_errors = True)


def trim_filter(facefusion_args : List[str]) -> str:
	"""the ffmpeg filter that keeps the frames --media-start and --media-end keep of the target, empty when it is not trimmed"""
	limits = []
	for flag, name in [ ('--media-start', 'start_frame'), ('--media-end', 'end_frame') ]:
		if flag in facefusion_args[:-1]:
			limits.append('%s=%d' % (name, int(facefusion_args[facefusion_args.index(flag) + 1])))
	return 'trim=%s,setpts=PTS-STARTPTS,' % ':'.join(limits) if limits else ''


def video_to_animation(ffmpeg : str, video_path : str, output_path : str, target_path : str, alpha_trim : str = '') -> int:
	"""turns facefusion's video back into a looping gif or animated webp, cropped to the size of the target. the video is
	trimmed already, alpha_trim (see trim_filter) does the same to the see-through parts of the whole target"""
	webp_output = output_path.lower().endswith('.webp')
	print('Converting result to ' + ('animated WebP' if webp_output else 'GIF'), flush = True)
	size = result_size(probe_size(ffmpeg, target_path), probe_size(ffmpeg, video_path), target_path.lower().endswith('.gif'))
	# exact, or ffmpeg rounds an odd size down
	crop = 'crop=%d:%d:0:0:exact=1,' % size if size else ''
	# the see-through parts have the target's size, the result can be bigger or smaller
	alpha_scale = 'scale=%d:%d,' % size if size else ''
	# written beside the video first, so a run that is stopped here leaves no half finished file under the output's name
	temp_path = os.path.join(os.path.dirname(os.path.abspath(video_path)), 'animation_result' + os.path.splitext(output_path)[1])
	# media.animation_to_video keeps the see-through parts of an animated webp in a second video beside the copy
	alpha_path = target_path + '.alpha.mp4'
	if webp_output and os.path.isfile(alpha_path):
		encode_args = [ '-i', alpha_path, '-filter_complex', '[0:v]' + crop + 'format=rgb24[c];[1:v]' + alpha_trim + alpha_scale + 'format=gray[a];[c][a]alphamerge,format=rgba', '-c:v', 'libwebp_anim', '-quality', '90', '-loop', '0' ]
	elif webp_output:
		encode_args = [ '-vf', crop + 'null', '-c:v', 'libwebp_anim', '-quality', '90', '-loop', '0' ]
	else:
		encode_args = [ '-filter_complex', '[0:v]' + crop + 'split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=sierra2_4a', '-loop', '0' ]
	if run_ffmpeg(ffmpeg, [ '-i', video_path ] + encode_args + [ temp_path ]):
		print('Could not write ' + output_path, flush = True)
		return 1
	if webp_output and os.path.isfile(alpha_path):
		flag_alpha(temp_path)
	return put_in_place(temp_path, output_path)


def put_in_place(temp_path : str, output_path : str) -> int:
	"""moves the finished file to the output's name in one step, by way of a copy beside it when it is on another drive"""
	part_path = output_path + '.part'
	try:
		shutil.move(temp_path, part_path)
		os.replace(part_path, output_path)
	except OSError as error:
		print('Could not write %s: %s' % (output_path, error), flush = True)
		for path in [ temp_path, part_path ]:
			if os.path.isfile(path):
				os.remove(path)
		return 1
	return 0


def result_size(target_size : Tuple[int, int], video_size : Tuple[int, int], padded : bool) -> Optional[Tuple[int, int]]:
	"""the size of the finished animation: the target's times how much facefusion made it bigger or smaller, which leaves off
	the padding gif_to_video_args added. None when a size is not known"""
	if not all(target_size) or not all(video_size):
		return None
	sizes = []
	for target, video in zip(target_size, video_size):
		source = target + target % 2 if padded else target
		sizes.append(max(1, min(video, round(target * video / source))))
	return sizes[0], sizes[1]


def flag_alpha(webp_path : str) -> None:
	"""ffmpeg writes the see-through frames but not the header flag that says so, and readers such as pillow go by the flag"""
	with open(webp_path, 'r+b') as webp_file:
		header = webp_file.read(21)
		if header[12:16] == b'VP8X':
			webp_file.seek(20)
			webp_file.write(bytes([ header[20] | 0x10 ]))


def finish(argv : List[str]) -> int:
	"""--finish <video> <output_gif_or_webp> <target> [<facefusion run args>]: only the last step, for a face mapping that ran its passes on the video"""
	ffmpeg = shutil.which('ffmpeg')
	if not ffmpeg:
		print('ffmpeg was not found on PATH, it is needed to convert GIF files', flush = True)
		return 1
	video_path, output_path, target_path = argv[:3]
	return video_to_animation(ffmpeg, video_path, output_path, target_path, trim_filter(argv[3:]))


def probe_size(ffmpeg : str, path : str):
	ffprobe = os.path.join(os.path.dirname(ffmpeg), 'ffprobe' + os.path.splitext(ffmpeg)[1])
	try:
		output = subprocess.check_output([ ffprobe, '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=width,height', '-of', 'csv=p=0:s=x', path ], text = True)
		width, height = output.strip().split('x')[:2]
		return int(width), int(height)
	except (OSError, ValueError, subprocess.CalledProcessError):
		return 0, 0


if __name__ == '__main__':
	sys.exit(main())
