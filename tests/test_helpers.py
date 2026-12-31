"""checks for the parts of Studio that need no window or FaceFusion, run with: python -m unittest discover tests"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from types import SimpleNamespace

import cv2
import numpy
from PIL import Image
from PySide6.QtCore import QObject, QProcess, Signal

from unittest import mock

from ffstudio.benchmark_report import best_earlier, same_setup
from ffstudio.benchmark_results import format_fps, format_when, group_runs
from ffstudio import cleanup, config, gif_run, media, platforms, stream_client, virtual_camera
from ffstudio.config import AppConfig, migrate_data_dir
from ffstudio.environment import facefusion_stamp, is_newer_version, read_facefusion_commit
from ffstudio.face_mapping import SELECTED, pass_distance, person_face_maps, plan_passes, source_face_maps
from ffstudio.media import VideoReader, animation_to_video, format_seconds, frame_timing, read_frame, read_image
from ffstudio.output_name import build_output, build_output_path, clean_name, expand, replaced_original, unknown_tags
from ffstudio.pages.batch import BatchPage
from ffstudio.pages.benchmark import BenchmarkPage, benchmark_values
from ffstudio.pages.studio import SourceSelection, StudioPage
from ffstudio.pages.webcam import WebcamPage
from ffstudio.platforms import drive_is_off
from ffstudio.runner import WORKER_RETRY_SECONDS, PreviewWorker, ProcessRunner
from ffstudio.schema import Schema, build_option_args, effective_option_values, run_value, schema_is_stale
from ffstudio.session import OptionStore, Session, load_values
from ffstudio.monitor import SystemMonitor
from ffstudio.stream_client import FrameGate, StreamClient, allowed_api_keys, api_state_values, upload_ready_path
from ffstudio.webcam_options import webcam_locks
from ffstudio import video_export, video_images
from ffstudio.video_clips import CutList, PictureEdit
from ffstudio.updater import APP_ROOT, RETIRED_FILES, download_release

# facefusion's progress line and log line, as clis/cli_progress.py and clis/cli_formatter.py write them
BAR = '\x1b[G\x1b[K\x1b[38;5;250mcli.0   •\x1b[0m \x1b[38;5;244minfer         \x1b[0m  %s \x1b[38;5;250m%s\x1b[0m\x1b[38;5;244m%s\x1b[0m %s'
LOG = '\x1b[G\x1b[K\x1b[38;5;250m%s\x1b[0m \x1b[38;5;244m%-14s\x1b[0m  %s'


class FormatSecondsTest(unittest.TestCase):
	def test_seconds_under_a_minute(self) -> None:
		self.assertEqual(format_seconds(4.24), '4.2 s')
		self.assertEqual(format_seconds(59.4), '59.4 s')

	def test_minutes_from_a_minute_on(self) -> None:
		self.assertEqual(format_seconds(59.96), '1:00')
		self.assertEqual(format_seconds(84.2), '1:24')
		self.assertEqual(format_seconds(3725), '1:02:05')


class OutputNameTest(unittest.TestCase):
	def test_expand_fills_tags(self) -> None:
		self.assertEqual(expand('{target} - {source}', { 'target': 'clip', 'source': 'Ann' }), 'clip - Ann')

	def test_expand_closes_empty_tags(self) -> None:
		self.assertEqual(expand('{target}_{source}', { 'target': 'clip', 'source': '' }), 'clip')
		self.assertEqual(expand('{source}_{target}', { 'target': 'clip', 'source': '' }), 'clip')

	def test_expand_keeps_unknown_tags(self) -> None:
		self.assertEqual(expand('{target}_{foo}', { 'target': 'clip' }), 'clip_{foo}')
		self.assertEqual(unknown_tags('{target}_{foo}'), [ '{foo}' ])

	def test_clean_name(self) -> None:
		self.assertEqual(clean_name('a:b?. '), 'a_b_')

	def test_automatic_name_never_overwrites(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			values = { 'target': 'clip', 'processors': 'swap' }
			path, replaces = build_output_path('', values, folder, '.mp4')
			self.assertEqual(path, os.path.join(folder, 'clip_swap.mp4'))
			self.assertFalse(replaces)
			open(path, 'w').close()
			path, replaces = build_output_path('', values, folder, '.mp4')
			self.assertEqual(path, os.path.join(folder, 'clip_swap_2.mp4'))
			self.assertFalse(replaces)

	def test_typed_name_replaces(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			open(os.path.join(folder, 'clip.mp4'), 'w').close()
			path, replaces = build_output_path('{target}', { 'target': 'clip' }, folder, '.mp4')
			self.assertEqual(path, os.path.join(folder, 'clip.mp4'))
			self.assertTrue(replaces)

	def test_counter_skips_taken_paths(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			taken = { os.path.normcase(os.path.join(folder, 'clip-1.mp4')) }
			path, _ = build_output_path('{target}-{n}', { 'target': 'clip' }, folder, '.mp4', taken)
			self.assertEqual(path, os.path.join(folder, 'clip-2.mp4'))

	def test_only_media_extensions_count(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			path, _ = build_output_path('clip.v2', {}, folder, '.mp4')
			self.assertEqual(path, os.path.join(folder, 'clip.v2.mp4'))
			path, _ = build_output_path('clip.png', {}, folder, '.mp4')
			self.assertEqual(path, os.path.join(folder, 'clip.png'))

	def test_subfolders(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			path, _ = build_output('{target}', { 'target': 'clip', 'source': 'Ann' }, folder, '.jpg', True)
			self.assertEqual(path, os.path.join(folder, 'Ann', 'Images', 'clip.jpg'))
			path, _ = build_output('{target}', { 'target': 'clip', 'source': '' }, folder, '.mp4', True)
			self.assertEqual(path, os.path.join(folder, 'No source', 'Videos', 'clip.mp4'))
			path, _ = build_output('{target}', { 'target': 'clip', 'source': 'Ann' }, folder, '.gif', True)
			self.assertEqual(path, os.path.join(folder, 'Ann', 'Animated GIFs', 'clip.gif'))


SCHEMA = Schema(
{
	'processors': [ 'face_swapper', 'face_enhancer' ],
	'options':
	{
		'processors': { 'flag': '--processors', 'group': 'processors', 'default': [ 'face_swapper' ], 'multiple': True },
		'face_detector_score': { 'flag': '--face-detector-score', 'group': 'face_detector', 'default': 0.5 },
		'face_detector_angles': { 'flag': '--face-detector-angles', 'group': 'face_detector', 'default': [ 0 ], 'multiple': True },
		'keep_temp': { 'flag': '--keep-temp', 'group': 'misc', 'type': 'bool', 'default': False },
		'face_detector_model': { 'flag': '--face-detector-model', 'group': 'face_detector', 'default': 'yolo_face', 'choices': [ 'yolo_face', 'retinaface' ] },
		'face_detector_size': { 'flag': '--face-detector-size', 'group': 'face_detector', 'default': '640x640', 'choices': [ '640x640' ] },
		'face_enhancer_blend': { 'flag': '--face-enhancer-blend', 'group': 'face_enhancer', 'default': 80 }
	},
	'dependencies':
	{
		'face_detector_size': { 'driver': 'face_detector_model', 'variants': { 'retinaface': { 'choices': [ '320x320', '640x640' ] } } }
	}
})


class BuildOptionArgsTest(unittest.TestCase):
	def test_defaults_are_left_out(self) -> None:
		self.assertEqual(build_option_args(SCHEMA, { 'face_detector_score': 0.5, 'keep_temp': False, 'face_detector_angles': [ 0 ] }), [])

	def test_changed_values(self) -> None:
		args = build_option_args(SCHEMA, { 'face_detector_score': 0.60, 'keep_temp': True, 'face_detector_angles': [ 0, 90 ] })
		self.assertEqual(args, [ '--face-detector-score', '0.6', '--face-detector-angles', '0', '90', '--keep-temp' ])

	def test_managed_options_are_left_out(self) -> None:
		self.assertEqual(build_option_args(SCHEMA, { 'processors': [ 'face_enhancer' ] }), [])

	def test_options_of_processors_that_are_off(self) -> None:
		self.assertEqual(build_option_args(SCHEMA, { 'face_enhancer_blend': 50 }), [])
		self.assertEqual(build_option_args(SCHEMA, { 'processors': [ 'face_enhancer' ], 'face_enhancer_blend': 50 }), [ '--face-enhancer-blend', '50' ])

	def test_choices_follow_the_driver(self) -> None:
		self.assertEqual(build_option_args(SCHEMA, { 'face_detector_size': '320x320' }), [])
		self.assertEqual(build_option_args(SCHEMA, { 'face_detector_model': 'retinaface', 'face_detector_size': '320x320' }), [ '--face-detector-model', 'retinaface', '--face-detector-size', '320x320' ])

	def test_groups(self) -> None:
		self.assertEqual(build_option_args(SCHEMA, { 'face_detector_score': 0.7, 'keep_temp': True }, [ 'misc' ]), [ '--keep-temp' ])


class EffectiveOptionValuesTest(unittest.TestCase):
	def test_same_filter_as_the_args(self) -> None:
		values = { 'face_detector_score': 0.6, 'keep_temp': False, 'face_detector_size': '320x320', 'face_enhancer_blend': 50, 'processors': [ 'face_swapper' ] }
		self.assertEqual(effective_option_values(SCHEMA, values), { 'face_detector_score': 0.6 })

	def test_keep_defaults(self) -> None:
		values = { 'face_detector_score': 0.5, 'keep_temp': False }
		self.assertEqual(effective_option_values(SCHEMA, values, keep_defaults = True), { 'face_detector_score': 0.5, 'keep_temp': False })


class StreamClientHelpersTest(unittest.TestCase):
	def test_frame_gate_keeps_one_frame_in_flight(self) -> None:
		gate = FrameGate()
		self.assertEqual(gate.offer(b'1'), b'1')
		self.assertIsNone(gate.offer(b'2'))
		# a newer frame replaces the waiting one
		self.assertIsNone(gate.offer(b'3'))
		self.assertEqual(gate.answered(), b'3')
		self.assertIsNone(gate.answered())
		self.assertEqual(gate.offer(b'4'), b'4')

	def test_allowed_keys_and_state(self) -> None:
		capabilities = { 'arguments': { 'face_selector': { 'face_selector_mode': {}, 'face_detector_size': {} }, 'execution': { 'execution_providers': {}, 'face_selector_mode': {} } } }
		allowed = allowed_api_keys(capabilities)
		self.assertEqual(allowed, [ 'face_selector_mode', 'face_detector_size', 'execution_providers' ])
		self.assertEqual(api_state_values({ 'face_selector_mode': 'many', 'keep_temp': True, 'face_detector_margin': (0, 0) }, allowed + [ 'face_detector_margin' ]), { 'face_selector_mode': 'many', 'face_detector_margin': [ 0, 0 ] })

	def test_big_sources_are_scaled_down_for_the_api(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			small = os.path.join(folder, 'small.png')
			big = os.path.join(folder, 'big face.png')
			cv2.imwrite(small, numpy.zeros((100, 80, 3), numpy.uint8))
			cv2.imwrite(big, numpy.zeros((5000, 200, 3), numpy.uint8))
			self.assertEqual(upload_ready_path(small, os.path.join(folder, 'copies')), small)
			copy = upload_ready_path(big, os.path.join(folder, 'copies'))
			self.assertNotEqual(copy, big)
			self.assertEqual(cv2.imread(copy).shape[:2], (4096, 163))


class WebcamLocksTest(unittest.TestCase):
	def test_reference_and_file_rows_are_grayed_out(self) -> None:
		schema = Schema(
		{
			'options':
			{
				'face_selector_mode': { 'dest': 'face_selector_mode', 'group': 'face_selector', 'default': 'reference', 'choices': [ 'many', 'one', 'reference' ] },
				'reference_match_distance': { 'dest': 'reference_match_distance', 'group': 'face_selector', 'default': 0.3 },
				'output_video_quality': { 'dest': 'output_video_quality', 'group': 'output_creation', 'default': 80 },
				'face_detector_score': { 'dest': 'face_detector_score', 'group': 'face_detector', 'default': 0.5 }
			},
			'processors': [ 'face_swapper' ]
		})
		locks = webcam_locks(schema, { 'face_selector_mode': 'one', 'processors': [ 'face_swapper' ] })
		self.assertIn('reference_match_distance', locks)
		self.assertIn('output_video_quality', locks)
		self.assertNotIn('face_detector_score', locks)
		self.assertNotIn('face_selector_mode', locks)


MAP_SELECTOR_SCHEMA = Schema(
{
	'options':
	{
		'face_selector_maps': { 'dest': 'face_selector_maps', 'flag': '--face-selector-map', 'group': 'face_selector', 'default': [ '0:0 to 0' ], 'multiple': True },
		'face_swapper_maps': { 'dest': 'face_swapper_maps', 'flag': '--face-swapper-map', 'group': 'face_swapper', 'default': [ '0:0 to 0' ], 'multiple': True },
		'media_start': { 'dest': 'media_start', 'flag': '--media-start', 'group': 'media_composition', 'type': 'int', 'default': None },
		'reference_match_distance': { 'dest': 'reference_match_distance', 'flag': '--reference-match-distance', 'group': 'face_selector', 'default': 0.3 },
		'keep_temp': { 'dest': 'keep_temp', 'flag': '--keep-temp', 'group': 'misc', 'type': 'bool', 'default': False }
	}
})


class FaceSelectorMapTest(unittest.TestCase):
	def test_the_rows_come_back_in_place(self) -> None:
		self.assertEqual(list(MAP_SELECTOR_SCHEMA.options), [ 'face_selector_maps', 'reference_face_position', 'face_swapper_maps', 'media_start', 'reference_match_distance', 'reference_frame_index', 'keep_temp' ])
		self.assertEqual([ option.get('dest') for option in MAP_SELECTOR_SCHEMA.group_options('face_selector') ], [ 'reference_face_position', 'reference_match_distance', 'reference_frame_index' ])

	def test_frame_and_position_become_a_map(self) -> None:
		self.assertEqual(build_option_args(MAP_SELECTOR_SCHEMA, { 'reference_frame_index': 0, 'reference_face_position': 0 }), [])
		self.assertEqual(build_option_args(MAP_SELECTOR_SCHEMA, { 'reference_frame_index': 12, 'reference_face_position': 1 }), [ '--face-selector-map', '12:1 to 0' ])
		self.assertEqual(build_option_args(MAP_SELECTOR_SCHEMA, { 'reference_frame_index': 12 }, [ 'misc' ]), [])

	def test_given_maps_win(self) -> None:
		values = { 'reference_frame_index': 12, 'face_selector_maps': [ '4:1 to 0', '9:0 to 1' ], 'reference_match_distance': 0.4 }
		self.assertEqual(build_option_args(MAP_SELECTOR_SCHEMA, values), [ '--face-selector-map', '4:1 to 0', '9:0 to 1', '--reference-match-distance', '0.4' ])

	def test_stored_maps_are_not_kept(self) -> None:
		# facefusion's own '0:0 to 0' left in the options would replace the picked face of every run
		values = load_values(MAP_SELECTOR_SCHEMA, { 'face_selector_maps': [ '0:0 to 0' ], 'face_swapper_maps': [ '0:0 to 0' ], 'reference_face_position': 1 })
		self.assertNotIn('face_selector_maps', values)
		self.assertNotIn('face_swapper_maps', values)
		self.assertEqual(build_option_args(MAP_SELECTOR_SCHEMA, values), [ '--face-selector-map', '0:1 to 0' ])

	def test_person_face_maps(self) -> None:
		sources = [ 'a.jpg', 'b.jpg', 'c.jpg' ]
		people = [ { 'sources': [ 'b.jpg', 'c.jpg' ], 'frame': 40, 'position': 2 }, { 'sources': [ 'a.jpg' ], 'frame': 7, 'position': 0 } ]
		self.assertEqual(person_face_maps(people, sources, True), { 'face_selector_maps': [ '40:2 to 0', '7:0 to 1' ], 'face_swapper_maps': [ '1:0 2:0 to 0', '0:0 to 1' ] })
		self.assertEqual(person_face_maps(people, sources, False).get('face_selector_maps'), [ '0:2 to 0', '0:0 to 1' ])

	def test_source_face_maps(self) -> None:
		# every image is blended, by its place in the list, an audio file keeps its place
		self.assertEqual(source_face_maps([ 'a.jpg', 'b.jpg' ]), [ '0:0 1:0 to 0' ])
		self.assertEqual(source_face_maps([ 'voice.mp3', 'a.jpg' ]), [ '1:0 to 0' ])
		self.assertEqual(source_face_maps([ 'voice.mp3' ]), [])

	def test_source_maps_are_passed_to_the_swapper(self) -> None:
		blend = { 'processors': [ 'face_swapper' ], 'face_swapper_maps': [ '0:0 1:0 to 0' ] }
		self.assertEqual(build_option_args(MAP_SELECTOR_SCHEMA, blend), [ '--face-swapper-map', '0:0 1:0 to 0' ])
		self.assertEqual(build_option_args(MAP_SELECTOR_SCHEMA, dict(blend, face_swapper_maps = [ '0:0 to 0' ])), [])
		self.assertEqual(build_option_args(MAP_SELECTOR_SCHEMA, dict(blend, processors = [ 'face_enhancer' ])), [])
		self.assertEqual(build_option_args(MAP_SELECTOR_SCHEMA, blend, [ 'face_selector' ]), [])

	def test_trim_rows_keep_their_place_and_name(self) -> None:
		option = MAP_SELECTOR_SCHEMA.options.get('media_start')
		self.assertEqual(option.get('group'), 'frame_extraction')
		self.assertEqual(MAP_SELECTOR_SCHEMA.split_label(option), ('Start', 'Trim frame'))
		self.assertEqual(config.rename_options({ 'trim_frame_start': 5, 'trim_frame_end': 9 }), { 'media_start': 5, 'media_end': 9 })


FILTER_SCHEMA = Schema(
{
	'options':
	{
		'face_selector_genders': { 'dest': 'face_selector_genders', 'flag': '--face-selector-genders', 'group': 'face_selector', 'default': [ 'female', 'male' ], 'choices': [ 'auto', 'female', 'male' ], 'multiple': True },
		'face_selector_age_start': { 'dest': 'face_selector_age_start', 'flag': '--face-selector-age-start', 'group': 'face_selector', 'type': 'int', 'default': 0 }
	}
})


class FaceFilterTest(unittest.TestCase):
	def test_one_choice_is_passed_as_a_list(self) -> None:
		option = FILTER_SCHEMA.options.get('face_selector_genders')
		self.assertIsNone(option.get('default'))
		self.assertEqual(FILTER_SCHEMA.split_label(option), ('Gender', 'Face selector'))
		self.assertEqual(build_option_args(FILTER_SCHEMA, { 'face_selector_genders': 'male' }), [ '--face-selector-genders', 'male' ])
		self.assertEqual(build_option_args(FILTER_SCHEMA, { 'face_selector_genders': None }), [])
		self.assertEqual(effective_option_values(FILTER_SCHEMA, { 'face_selector_genders': 'auto' }), { 'face_selector_genders': [ 'auto' ] })

	def test_any_face_is_every_choice(self) -> None:
		option = FILTER_SCHEMA.options.get('face_selector_genders')
		self.assertEqual(run_value(option, None), [ 'female', 'male' ])
		self.assertEqual(run_value(option, [ 'male' ]), [ 'male' ])
		self.assertIsNone(run_value({}, None))

	def test_saved_filters_carry_over(self) -> None:
		stored = config.rename_options({ 'face_selector_gender': 'male', 'face_selector_age_start': None })
		self.assertEqual(load_values(FILTER_SCHEMA, stored), { 'face_selector_genders': 'male', 'face_selector_age_start': 0 })


class FakeSession(QObject):
	favorites_changed = Signal()
	schema_changed = Signal()

	def __init__(self, stored = None) -> None:
		super().__init__()
		self.schema = None
		self.values = {}
		self.config = mock.Mock()
		self.stored = dict(stored or {})
		self.config.get = self.stored.get
		self.config.set = self.stored.__setitem__


class OptionStoreTest(unittest.TestCase):
	SCHEMA = Schema({ 'options': { 'face_selector_mode': { 'default': 'reference', 'group': 'face_selector' } } })

	def load(self, stored = None):
		session = FakeSession(stored)
		store = OptionStore(session, 'webcam_options', 'webcam_processor_order', { 'face_selector_mode': 'many' })
		before = dict(session.stored)
		session.schema = self.SCHEMA
		session.values = { 'face_selector_mode': 'reference' }
		session.schema_changed.emit()
		return before, store.values.get('face_selector_mode')

	def test_page_default_survives_a_first_start_without_schema(self) -> None:
		self.assertEqual(self.load(), ({}, 'many'))
		self.assertEqual(self.load({ 'webcam_options': {} })[1], 'many')

	def test_stored_values_survive_a_start_without_schema(self) -> None:
		stored = { 'webcam_options': { 'face_selector_mode': 'one' } }
		self.assertEqual(self.load(stored), (stored, 'one'))


class FaceMappingTest(unittest.TestCase):
	def test_pass_distance(self) -> None:
		self.assertEqual(pass_distance({}, 0.3), 0.3)
		self.assertEqual(pass_distance({ 'nearest': 0.4 }, 0.3), 0.3)
		self.assertEqual(pass_distance({ 'nearest': 0.2 }, 0.3), 0.15)
		self.assertEqual(pass_distance({ 'nearest': 0.04 }, 0.3), 0.05)

	def test_nothing_mapped(self) -> None:
		self.assertEqual(plan_passes([ { 'source': '' }, { 'source': '' } ], [ 'a.jpg' ], [ 'a.jpg' ], 0.3), [])

	def test_same_sources_run_once(self) -> None:
		passes = plan_passes([ { 'source': SELECTED }, { 'source': SELECTED } ], [ 'a.jpg' ], [ 'a.jpg' ], 0.3)
		self.assertEqual(len(passes), 1)
		self.assertTrue(passes[0].get('many'))
		self.assertEqual(passes[0].get('people'), [ 0, 1 ])

	def test_a_pass_per_person(self) -> None:
		people = [ { 'source': 'a.jpg', 'frame': 4, 'position': 1, 'nearest': 0.2, 'name': 'Ann' }, { 'source': '' }, { 'source': 'b.jpg' } ]
		passes = plan_passes(people, [ 'a.jpg' ], [ 'a.jpg', 'b.jpg' ], 0.3)
		self.assertEqual([ item.get('person') for item in passes ], [ 0, 2 ])
		self.assertEqual(passes[0].get('sources'), [ 'a.jpg' ])
		self.assertEqual((passes[0].get('frame'), passes[0].get('position'), passes[0].get('distance'), passes[0].get('label')), (4, 1, 0.15, 'Ann'))
		self.assertEqual(passes[1].get('label'), 'Face 3')

	def test_a_group_gives_all_its_faces(self) -> None:
		# a group's faces count whether they are in use or not, a removed face drops out and a gone group leaves the person unchanged
		groups = [ { 'id': 1, 'name': 'Group 1', 'paths': [ 'a.jpg', 'b.jpg', 'gone.jpg' ] } ]
		passes = plan_passes([ { 'source': 'group:1' }, { 'source': 'group:2' } ], [ 'c.jpg' ], [ 'a.jpg', 'b.jpg', 'c.jpg' ], 0.3, groups)
		self.assertEqual([ item.get('person') for item in passes ], [ 0 ])
		self.assertEqual(passes[0].get('sources'), [ 'a.jpg', 'b.jpg' ])


class VersionTest(unittest.TestCase):
	def test_is_newer_version(self) -> None:
		self.assertTrue(is_newer_version('v0.3.1', '0.3'))
		self.assertTrue(is_newer_version('v0.10', '0.9'))
		self.assertFalse(is_newer_version('v0.3.0', '0.3'))
		self.assertFalse(is_newer_version('v0.3', '0.3.0'))
		self.assertFalse(is_newer_version('v0.2.9', '0.3'))
		self.assertFalse(is_newer_version('latest', '0.3'))
		# the release names after v0.30
		self.assertTrue(is_newer_version('v0.40', '0.30'))
		self.assertTrue(is_newer_version('v1.00', '0.30'))
		self.assertTrue(is_newer_version('v1.00', '0.40'))
		self.assertFalse(is_newer_version('v0.30', '0.30'))
		self.assertFalse(is_newer_version('v0.2', '0.30'))


class ProgressParsingTest(unittest.TestCase):
	def run_output(self, text : str) -> tuple:
		runner = ProcessRunner()
		lines, progress = [], []
		runner.log.connect(lines.append)
		runner.progress.connect(lambda title, ratio, status: progress.append((title, ratio, status)))
		runner.buffer = text
		runner.flush_buffer(final = True)
		return lines, progress

	def test_lines(self) -> None:
		lines, progress = self.run_output('\x1b[32mfirst\x1b[0m\nsecond\rthird\n\n')
		self.assertEqual(lines, [ 'first', 'second', 'third' ])
		self.assertEqual(progress, [])

	def test_progress_bar(self) -> None:
		# as facefusion's cli_progress.render writes it, the next line starts with cursor start and erase line
		lines, progress = self.run_output('before\n' + BAR % ('processing', '===', '=', '75% | 30/40 frames') + LOG % ('cli.0   ┬', 'to_video', 'after') + '\r\r\n')
		self.assertEqual(lines, [ 'before', '[to_video] after' ])
		self.assertEqual(progress, [ ('processing', 0.75, '75%  ·  30/40 frames') ])

	def test_a_line_before_a_growing_bar_is_told_once(self) -> None:
		runner = ProcessRunner()
		lines, progress = [], []
		runner.log.connect(lines.append)
		runner.progress.connect(lambda title, ratio, status: progress.append(ratio))
		for text in [ 'loading ' + BAR % ('processing', '=', '===', '2'), '5', '%' ]:
			runner.buffer += text
			runner.flush_buffer(final = False)
		runner.flush_buffer(final = True)
		self.assertEqual((lines, progress), ([ 'loading' ], [ 0.25 ]))

	def test_growing_status_waits(self) -> None:
		runner = ProcessRunner()
		progress = []
		runner.progress.connect(lambda title, ratio, status: progress.append(ratio))
		runner.buffer = BAR % ('processing', '=', '===', '25')
		runner.flush_buffer(final = False)
		self.assertEqual(progress, [])
		runner.flush_buffer(final = True)
		self.assertEqual(progress, [ 0.25 ])


class WorkerOutputTest(unittest.TestCase):
	def test_output_and_result_split(self) -> None:
		worker = PreviewWorker()
		worker.process = mock.Mock()
		worker.running_id = 1
		output, done = [], []
		worker.output.connect(output.append)
		worker.done.connect(done.append)
		bar = BAR % ('processing', '==', '==', '50%')
		# the result line arrives in two pieces, right after a progress bar
		for chunk in [ 'log line\n' + bar, 'PREV', 'IEW_DONE {"id": 1, "code": 0}\nidle talk\n' ]:
			worker.process.readAllStandardOutput.return_value.data.return_value = chunk.encode()
			worker.on_output()
		self.assertEqual(''.join(output), 'log line\n' + bar)
		self.assertEqual(done, [ 0 ])
		worker.idle_timer.stop()


class VideoReaderTest(unittest.TestCase):
	def test_reads_in_any_order(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			path = os.path.join(folder, 'frames.avi')
			# each frame is one flat gray level, lossless so the levels read back exactly
			writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*'FFV1'), 10, (32, 32))
			for level in range(0, 100, 10):
				writer.write(numpy.full((32, 32, 3), level, numpy.uint8))
			writer.release()
			reader = VideoReader(path)
			try:
				for index in [ 0, 1, 2, 2, 7, 8, 3, 0, 9 ]:
					self.assertEqual(int(reader.read(index)[0, 0, 0]), index * 10)
				self.assertIsNone(reader.read(10))
				self.assertEqual(int(reader.read(4)[0, 0, 0]), 40)
			finally:
				reader.release()


class DownloadReleaseTest(unittest.TestCase):
	def make_zip(self, folder : str) -> str:
		path = os.path.join(folder, 'release.zip')
		with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
			archive.writestr('owner-repo-abc123/ffstudio/__init__.py', '# ' + 'studio ' * 200)
		return path

	def test_good_download(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			source = download_release(pathlib.Path(self.make_zip(folder)).as_uri(), lambda done, total: None)
			self.assertEqual(os.path.basename(source), 'owner-repo-abc123')

	def test_damaged_download(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			path = self.make_zip(folder)
			data = bytearray(open(path, 'rb').read())
			data[60] ^= 0xff
			open(path, 'wb').write(bytes(data))
			with self.assertRaises(RuntimeError):
				download_release(pathlib.Path(path).as_uri(), lambda done, total: None)

	def test_not_a_zip(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			path = os.path.join(folder, 'release.zip')
			open(path, 'w').write('<html>rate limited</html>')
			with self.assertRaises(RuntimeError):
				download_release(pathlib.Path(path).as_uri(), lambda done, total: None)


class VideoColorTest(unittest.TestCase):
	def test_color_matrix(self) -> None:
		from ffstudio.video_export import color_matrix

		self.assertEqual(color_matrix({ 'pix_fmt': 'yuv420p', 'height': 1080, 'color_space': 'bt709' }), ('bt709', False))
		self.assertEqual(color_matrix({ 'pix_fmt': 'yuv420p', 'height': 1080, 'color_space': 'smpte170m' }), ('bt601', False))
		# a file that does not say goes by its height
		self.assertEqual(color_matrix({ 'pix_fmt': 'yuv420p', 'height': 1080 }), ('bt709', True))
		self.assertEqual(color_matrix({ 'pix_fmt': 'yuv420p', 'height': 480 }), ('bt601', True))
		self.assertEqual(color_matrix({ 'pix_fmt': 'gbrp', 'height': 1080 }), ('bt601', False))


if __name__ == '__main__':
	unittest.main()


class DataFolderTest(unittest.TestCase):
	def test_moves_old_folder_and_its_paths(self) -> None:
		saved = os.environ.pop('FFSTUDIO_DATA_DIR', None)
		try:
			with tempfile.TemporaryDirectory() as folder:
				old_dir = os.path.join(folder, 'FaceFusionStudio')
				new_dir = os.path.join(folder, 'StudioFF')
				os.makedirs(os.path.join(old_dir, 'people'))
				picture = os.path.join(old_dir, 'people', 'a.jpg')
				with open(os.path.join(old_dir, 'config.json'), 'w', encoding = 'utf-8') as file:
					json.dump({ 'theme': 'dark', 'people': [ picture ], 'target_path': os.path.join('C:' + os.sep, 'clip.mp4') }, file)
				migrate_data_dir(old_dir, new_dir)
				self.assertFalse(os.path.exists(old_dir))
				with open(os.path.join(new_dir, 'config.json'), encoding = 'utf-8') as file:
					data = json.load(file)
				self.assertEqual(data['people'], [ os.path.join(new_dir, 'people', 'a.jpg') ])
				self.assertEqual(data['target_path'], os.path.join('C:' + os.sep, 'clip.mp4'))
				self.assertEqual(data['theme'], 'dark')
				# a second start leaves everything alone
				os.makedirs(old_dir)
				migrate_data_dir(old_dir, new_dir)
				self.assertTrue(os.path.isdir(old_dir))
		finally:
			if saved is not None:
				os.environ['FFSTUDIO_DATA_DIR'] = saved


class AppConfigTest(unittest.TestCase):
	def test_a_file_held_for_a_moment_is_read_again(self) -> None:
		with tempfile.TemporaryDirectory() as data_dir:
			config_file = os.path.join(data_dir, 'config.json')
			with open(config_file, 'w', encoding = 'utf-8') as file:
				json.dump({ 'facefusion_root': 'C:\ff' }, file)
			real_open = open
			calls = []

			def busy_once(*args, **kwargs):
				calls.append(args[0])
				if len(calls) == 1:
					raise PermissionError('held by another program')
				return real_open(*args, **kwargs)
			with mock.patch.object(config, 'CONFIG_FILE', config_file), mock.patch('builtins.open', busy_once):
				app_config = AppConfig()
			self.assertTrue(app_config.loaded)
			self.assertEqual(app_config.get('facefusion_root'), 'C:\ff')

	def test_an_unread_file_is_moved_aside_not_written_over(self) -> None:
		with tempfile.TemporaryDirectory() as data_dir:
			config_file = os.path.join(data_dir, 'config.json')
			with open(config_file, 'w', encoding = 'utf-8') as file:
				file.write('{ "facefusion_root": ')
			with mock.patch.object(config, 'CONFIG_FILE', config_file), mock.patch.object(config, 'DATA_DIR', data_dir), mock.patch('time.sleep'):
				app_config = AppConfig()
				self.assertFalse(app_config.loaded)
				self.assertEqual(app_config.get('facefusion_root'), '')
				app_config.set('theme', 'dark')
				app_config.save()
			kept = [ name for name in os.listdir(data_dir) if name.startswith('config.unread-') ]
			self.assertEqual(len(kept), 1)
			with open(os.path.join(data_dir, kept[0]), encoding = 'utf-8') as file:
				self.assertEqual(file.read(), '{ "facefusion_root": ')
			with open(config_file, encoding = 'utf-8') as file:
				self.assertEqual(json.load(file)['theme'], 'dark')

	def test_renamed_options_carry_over(self) -> None:
		with tempfile.TemporaryDirectory() as data_dir:
			config_file = os.path.join(data_dir, 'config.json')
			with open(config_file, 'w', encoding = 'utf-8') as file:
				json.dump({ 'options': { 'reference_face_distance': 0.45 }, 'favorites': [ 'reference_face_distance' ], 'presets': { 'Mine': { 'reference_face_distance': 0.2 } } }, file)
			with mock.patch.object(config, 'CONFIG_FILE', config_file):
				app_config = AppConfig()
			self.assertEqual(app_config.get('options'), { 'reference_match_distance': 0.45 })
			self.assertEqual(app_config.get('favorites'), [ 'reference_match_distance' ])
			self.assertEqual(app_config.get('presets'), { 'Mine': { 'reference_match_distance': 0.2 } })


class VideoExportTest(unittest.TestCase):
	"""a video whose frames are each as bright as their number says, so a cut shows which frames it kept"""
	FRAMES = 60

	def setUp(self) -> None:
		self.ffmpeg = shutil.which('ffmpeg')
		if not self.ffmpeg:
			self.skipTest('needs ffmpeg')
		self.folder = tempfile.mkdtemp()
		self.addCleanup(shutil.rmtree, self.folder, True)
		self.source = os.path.join(self.folder, '100% clip.mp4')
		frames = b''.join(bytes([ 20 + index * 3 ]) * (64 * 48) for index in range(self.FRAMES))
		subprocess.run([ self.ffmpeg, '-loglevel', 'error', '-f', 'rawvideo', '-pix_fmt', 'gray', '-s', '64x48', '-r', '30000/1001', '-i', '-', '-f', 'lavfi', '-i', 'sine=duration=2', '-c:v', 'libx264', '-qp', '0', '-pix_fmt', 'yuv420p', '-c:a', 'aac', self.source ], input = frames, check = True)

	def job(self, kind : str, start : int, end : int, **options) -> dict:
		return { 'kind': kind, 'options': options, 'clips': [ self.clip((start, end)) ] }

	def clip(self, *parts, **changes) -> dict:
		return dict({ 'path': self.source, 'parts': list(parts), 'frames': self.FRAMES, 'fps': 30000 / 1001, 'width': 64, 'height': 48, 'hdr': False, 'audio': True, 'rotate': 0, 'flip_h': False, 'flip_v': False, 'crop': None }, **changes)

	def run_job(self, job : dict, name : str) -> str:
		target = os.path.join(self.folder, name)
		if not video_export.output_extension(job):
			os.makedirs(target)
		for args in video_export.build_commands(job, target):
			result = subprocess.run([ self.ffmpeg, '-loglevel', 'error', '-y' ] + args, capture_output = True, text = True, cwd = self.folder)
			self.assertEqual(result.returncode, 0, result.stderr)
		return target

	def frame_numbers(self, path : str) -> list:
		reader = cv2.VideoCapture(path)
		numbers = []
		while True:
			success, frame = reader.read()
			if not success:
				break
			numbers.append(self.number(frame))
		reader.release()
		return numbers

	def number(self, frame) -> int:
		# limited range video comes out as full range pixels
		return round((float(frame.mean()) - self.dark) / self.step)

	def read_levels(self) -> None:
		whole = cv2.VideoCapture(self.source)
		levels = [ float(whole.read()[1].mean()) for _ in range(self.FRAMES) ]
		whole.release()
		self.dark, self.step = levels[0], (levels[-1] - levels[0]) / (self.FRAMES - 1)

	def length(self, path : str, stream : str) -> float:
		return float(subprocess.run([ shutil.which('ffprobe'), '-v', 'error', '-select_streams', stream, '-show_entries', 'stream=duration', '-of', 'csv=p=0', path ], capture_output = True, text = True).stdout)

	def test_images(self) -> None:
		self.read_levels()
		image = os.path.join(self.folder, 'photo.png')
		cv2.imwrite(image, numpy.full((48, 64, 3), 200, numpy.uint8))
		options = { 'format': 'mp4', 'quality': 'high', 'size': None, 'fps': None, 'sound': True, 'copy': False }
		still = self.clip((0, 30), path = image, file = image, still = True, zoom = 'in', frames = 30, audio = False)
		job = { 'kind': 'video', 'options': options, 'clips': [ still, self.clip((0, 20)) ], 'join': { 'style': 'cut' } }
		self.assertFalse(video_export.can_copy(dict(job, clips = [ still ])))
		path = self.run_job(job, 'slides.mp4')
		self.assertEqual(len(self.frame_numbers(path)), 50)
		self.assertAlmostEqual(self.length(path, 'a:0'), self.length(path, 'v:0'), delta = 0.03)
		self.assertAlmostEqual(video_export.zoom_at(still, 1), 1 + video_export.ZOOM_SPEED * 1.001, 4)
		# numbered images, with a percent sign in the name
		run = [ os.path.join(self.folder, '100%% frame%d.png' % (index + 8)) for index in range(6) ]
		for index, frame_path in enumerate(run):
			cv2.imwrite(frame_path, numpy.full((48, 64, 3), 40 * index, numpy.uint8))
		self.assertEqual(video_images.numbered_run(run[::-1]), run)
		self.assertEqual(video_images.numbered_run(run[:2] + run[3:]), [])
		self.assertEqual(video_images.find_runs([ image ] + run), [ [ image ], run ])
		sequence = self.clip((1, 5), path = run[0], sequence = video_images.run_pattern(run), frames = 6, audio = False)
		path = self.run_job(dict(job, clips = [ sequence ]), 'run.mp4')
		reader = cv2.VideoCapture(path)
		levels = [ round(float(reader.read()[1].mean()) / 40) for _ in range(4) ]
		self.assertFalse(reader.read()[0])
		reader.release()
		self.assertEqual(levels, [ 1, 2, 3, 4 ])

	def test_side_by_side(self) -> None:
		self.read_levels()
		options = { 'format': 'mp4', 'quality': 'high', 'size': None, 'fps': None, 'sound': True, 'copy': False }
		for layout, size in [ ('side', (128, 48)), ('stack', (64, 96)), ('split', (64, 48)) ]:
			side = { 'path': self.source, 'fps': 30000 / 1001, 'width': 64, 'height': 48, 'hdr': False, 'start': 10 * 1001 / 30000, 'layout': layout, 'first': 'original', 'names': False }
			job = { 'kind': 'video', 'options': options, 'clips': [ self.clip((0, 5), (20, 21), side = side) ] }
			video_export.write_files(job, self.folder)
			reader = cv2.VideoCapture(self.run_job(job, layout + '.mp4'))
			frames = []
			while True:
				success, frame = reader.read()
				if not success:
					break
				frames.append(frame)
			reader.release()
			self.assertEqual((frames[0].shape[1], frames[0].shape[0]), size)
			self.assertEqual([ self.number(frame[-10:, -10:]) for frame in frames ], [ 0, 1, 2, 3, 4, 20 ])
			self.assertEqual([ self.number(frame[:10, :10]) for frame in frames ], [ 10, 11, 12, 13, 14, 30 ])

	def test_side_by_side_after_the_original_ended(self) -> None:
		# a part that starts after its end had no picture to go on with, and the save never finished
		self.read_levels()
		options = { 'format': 'mp4', 'quality': 'high', 'size': None, 'fps': None, 'sound': True, 'copy': False }
		for late in [ self.FRAMES - 3, self.FRAMES - 1, self.FRAMES + 20 ]:
			start = late * 1001 / 30000
			side = { 'path': self.source, 'fps': 30000 / 1001, 'frames': self.FRAMES, 'width': 64, 'height': 48, 'hdr': False, 'start': start, 'layout': 'side', 'first': 'original', 'names': False }
			job = { 'kind': 'video', 'options': options, 'clips': [ self.clip((0, 5), (20, 24), side = side, sound_file = self.source, sound_start = start) ] }
			reader = cv2.VideoCapture(self.run_job(job, 'late %d.mp4' % late))
			frames = [ reader.read()[1] for _ in range(9) ]
			self.assertFalse(reader.read()[0])
			reader.release()
			self.assertEqual([ self.number(frame[-10:, -10:]) for frame in frames ], [ 0, 1, 2, 3, 4, 20, 21, 22, 23 ])
			last = self.FRAMES - 1
			self.assertEqual([ self.number(frame[:10, :10]) for frame in frames ], [ min(last, late + index) for index in range(5) ] + [ last ] * 4)

	def test_steady_with_something_drawn(self) -> None:
		# with colors ffmpeg picked itself this crashed it
		self.read_levels()
		image = os.path.join(self.folder, 'item0.png')
		cv2.imwrite(image, numpy.full((10, 10, 4), 255, numpy.uint8))
		job = self.job('video', 0, 50, format = 'mp4', quality = 'high', size = None, fps = None, sound = True, copy = False)
		job['clips'][0]['steady'] = 'medium'
		job['items'] = [ { 'kind': 'logo', 'shows': 'whole', 'x': 0.5, 'y': 0.5, 'size': 0.2 } ]
		self.assertEqual(len(self.frame_numbers(self.run_job(job, 'steady.mp4'))), 50)

	def test_cut_out_and_joined(self) -> None:
		self.read_levels()
		options = { 'format': 'mp4', 'quality': 'high', 'size': None, 'fps': None, 'sound': True, 'copy': False }
		parts = [ (3, 10), (20, 21), (40, 60) ]
		kept = [ frame for start, end in parts for frame in range(start, end) ]
		cut = { 'kind': 'video', 'options': options, 'clips': [ self.clip(*parts) ] }
		path = self.run_job(cut, 'parts.mp4')
		self.assertEqual(self.frame_numbers(path), kept)
		self.assertAlmostEqual(self.length(path, 'a:0'), self.length(path, 'v:0'), delta = 0.03)
		# a clip of its own without sound after it, straight cut
		joined = dict(cut, clips = [ self.clip(*parts), self.clip((30, 40), audio = False) ], join = { 'style': 'cut', 'seconds': 0.5, 'fit': 'bars' })
		path = self.run_job(joined, 'joined.mp4')
		self.assertEqual(self.frame_numbers(path), kept + list(range(30, 40)))
		self.assertAlmostEqual(self.length(path, 'a:0'), 38 * 1001 / 30000, delta = 0.03)
		# a fade makes the whole that much shorter, and stays under half of the shortest clip
		for style in [ 'fade', 'black' ]:
			faded = dict(joined, join = { 'style': style, 'seconds': 0.5, 'fit': 'bars' })
			self.assertAlmostEqual(video_export.fade_seconds(faded), 5 * 1001 / 30000, 4)
			path = self.run_job(faded, style + '.mp4')
			numbers = self.frame_numbers(path)
			self.assertEqual(len(numbers), 33)
			self.assertEqual(numbers[:23], kept[:23])
			self.assertEqual(numbers[-4:], [ 36, 37, 38, 39 ])
		pictures = dict(cut, kind = 'images', options = { 'format': 'png', 'every': 'all', 'size': None })
		self.assertEqual(len(os.listdir(self.run_job(pictures, 'part frames'))), video_export.image_count(pictures, 'all'))

	def test_a_command_too_long_for_windows(self) -> None:
		image = os.path.join(self.folder, 'photo.png')
		cv2.imwrite(image, numpy.full((48, 64, 3), 90, numpy.uint8))
		still = { 'path': image, 'file': image, 'still': True, 'parts': [ (0, 30) ], 'frames': 30, 'fps': 30, 'width': 64, 'height': 48, 'hdr': False, 'audio': False, 'rotate': 0, 'flip_h': False, 'flip_v': False, 'crop': None, 'zoom': 'both' }
		job = { 'kind': 'video', 'options': { 'format': 'mp4', 'quality': 'small', 'fps': None, 'size': None, 'sound': False, 'copy': False }, 'clips': [ dict(still) for _ in range(40) ], 'join': { 'style': 'fade', 'seconds': 0.5, 'fit': 'bars' } }
		self.assertGreater(len(subprocess.list2cmdline(video_export.build_commands(job, 'out.mp4')[0])), 32767)
		exporter = video_export.Exporter()
		results = []
		exporter.finished.connect(lambda output, error: results.append((output, error)))
		target = os.path.join(self.folder, 'long.mp4')
		exporter.start(job, target)
		while exporter.is_running():
			exporter.process.waitForFinished(120000)
		self.assertEqual(results, [ (target, '') ])
		self.assertAlmostEqual(self.length(target, 'v'), video_export.total_seconds(job), delta = 0.1)
		self.assertEqual(exporter.folder, '')

	def test_fade_keeps_the_sound(self) -> None:
		# ffmpeg dropped the sound from the fade on in about one of four runs, or all of it
		options = { 'format': 'wav', 'quality': 'high' }
		clips = [ self.clip((3, 10), (20, 21), (40, 60)), self.clip((30, 40), audio = False), self.clip((0, 20)) ]
		for count in [ 2, 3 ]:
			job = { 'kind': 'audio', 'options': options, 'clips': clips[:count], 'join': { 'style': 'fade', 'seconds': 0.5, 'fit': 'bars' } }
			for number in range(15):
				path = self.run_job(job, 'fade %d %d.wav' % (count, number))
				self.assertAlmostEqual(self.length(path, 'a:0'), video_export.total_seconds(job), delta = 0.001)

	def test_speed(self) -> None:
		self.read_levels()
		options = { 'format': 'mp4', 'quality': 'high', 'size': None, 'fps': None, 'sound': True, 'copy': False }
		for speed, smooth, parts in [ (2.0, False, [ (10, 40) ]), (0.5, False, [ (10, 20), (30, 35) ]), (0.25, True, [ (10, 20) ]), (4.0, False, [ (5, 6) ]), (0.5, True, [ (5, 7) ]), (1.5, False, [ (0, 60) ]) ]:
			with self.subTest(speed = speed, smooth = smooth):
				job = { 'kind': 'video', 'options': options, 'clips': [ self.clip(*parts, speed = speed, smooth = smooth) ] }
				path = self.run_job(job, 'speed %s %s.mp4' % (speed, smooth))
				numbers = self.frame_numbers(path)
				self.assertEqual(len(numbers), max(1, round(sum(end - start for start, end in parts) / speed)))
				# faster takes one of the frames that share a place
				self.assertLessEqual(numbers[0] - parts[0][0], speed / 2)
				self.assertLessEqual(parts[-1][1] - 1 - numbers[-1], max(1, speed - 1))
				self.assertEqual(numbers, sorted(numbers))
				self.assertAlmostEqual(self.length(path, 'a:0'), len(numbers) * 1001 / 30000, delta = 0.03)
		# beside a clip at its own speed, with a fade
		job = { 'kind': 'video', 'options': options, 'clips': [ self.clip((0, 30), speed = 0.5), self.clip((30, 60)) ], 'join': { 'style': 'fade', 'seconds': 0.25, 'fit': 'bars' } }
		self.assertEqual(len(self.frame_numbers(self.run_job(job, 'mixed speeds.mp4'))), 60 + 30 - 7)

	def sound(self, path : str) -> numpy.ndarray:
		output = subprocess.run([ self.ffmpeg, '-loglevel', 'error', '-i', path, '-ac', '1', '-ar', '48000', '-f', 'f32le', '-' ], capture_output = True).stdout
		return numpy.frombuffer(output, numpy.float32)

	def loudness(self, sound : numpy.ndarray) -> float:
		return float(numpy.sqrt((sound ** 2).mean()))

	def pitch(self, sound : numpy.ndarray) -> float:
		return float(numpy.abs(numpy.fft.rfft(sound)).argmax() * 48000 / len(sound))

	def tone(self, name : str, frequency : int, seconds : float, volume : float) -> str:
		path = os.path.join(self.folder, name)
		subprocess.run([ self.ffmpeg, '-loglevel', 'error', '-f', 'lavfi', '-i', 'aevalsrc=%s*sin(2*PI*%d*t):s=48000:d=%s' % (volume, frequency, seconds), path ], check = True)
		return path

	def test_sound(self) -> None:
		def make(name : str, clips : list, **mix) -> numpy.ndarray:
			return self.sound(self.run_job({ 'kind': 'audio', 'options': { 'format': 'wav', 'quality': 'high' }, 'clips': clips, 'mix': mix, 'join': { 'style': 'cut' } }, name + '.wav'))

		loud, quiet = self.tone('loud.wav', 500, 4, 0.4), self.tone('quiet.wav', 500, 4, 0.02)
		def clip(path : str, **changes) -> dict:
			return self.clip((0, 40), path = path, frames = 40, fps = 10.0, **changes)
		plain = make('plain', [ clip(loud) ])
		self.assertAlmostEqual(self.loudness(make('half', [ clip(loud, volume = 0.5) ])) / self.loudness(plain), 0.5, 1)
		self.assertEqual(self.loudness(make('mute', [ clip(loud, volume = 0.0) ])), 0)
		for speed in [ 0.25, 0.5, 2.0, 4.0 ]:
			kept, changed = make('kept %s' % speed, [ clip(loud, speed = speed) ]), make('changed %s' % speed, [ clip(loud, speed = speed, pitch = False) ])
			self.assertAlmostEqual(len(kept) / 48000, 4 / speed, 2)
			self.assertAlmostEqual(self.pitch(kept), 500, delta = 10)
			self.assertAlmostEqual(self.pitch(changed), 500 * speed, delta = 10)
		# evened out, and the clip's own volume still counts
		even = make('even', [ clip(loud), clip(quiet) ], even = True)
		self.assertAlmostEqual(self.loudness(even[48000:180000]) / self.loudness(even[240000:372000]), 1, delta = 0.25)
		even = make('even half', [ clip(loud), clip(quiet, volume = 0.5) ], even = True)
		self.assertAlmostEqual(self.loudness(even[240000:372000]) / self.loudness(even[48000:180000]), 0.5, delta = 0.15)
		# music of a second starts over until the end, under the sound or in its place
		music = self.tone('music.wav', 2000, 1, 0.4)
		replaced = make('replaced', [ clip(loud), clip(quiet) ], music = music, keep = False, music_volume = 1.0)
		self.assertAlmostEqual(len(replaced) / 48000, 8, 2)
		self.assertAlmostEqual(self.pitch(replaced), 2000, delta = 10)
		self.assertAlmostEqual(self.loudness(replaced[240000:280000]), self.loudness(plain), delta = 0.05)
		self.assertLess(self.loudness(replaced[-2400:]), 0.02)
		under = numpy.abs(numpy.fft.rfft(make('under', [ clip(loud) ], music = music, music_volume = 0.25)[:96000]))
		self.assertAlmostEqual(under[4000] / under[1000], 0.25, delta = 0.05)
		faded = make('faded', [ clip(loud) ], fade = 1.0)
		self.assertLess(max(self.loudness(faded[:2400]), self.loudness(faded[-2400:])), 0.03)
		self.assertAlmostEqual(self.loudness(faded[72000:96000]), self.loudness(plain), 2)
		# hiss goes, the tone stays
		hiss = os.path.join(self.folder, 'hiss.wav')
		subprocess.run([ self.ffmpeg, '-loglevel', 'error', '-f', 'lavfi', '-i', 'aevalsrc=0.3*sin(2*PI*500*t)*gt(t\\,2)+0.02*(random(0)*2-1):s=48000:d=4', hiss ], check = True)
		before = self.sound(hiss)
		for noise, share in [ ('light', 0.5), ('strong', 0.3) ]:
			after = make(noise, [ clip(hiss) ], noise = noise)
			self.assertLess(self.loudness(after[48000:86400]) / self.loudness(before[48000:86400]), share)
			self.assertGreater(self.loudness(after[120000:]) / self.loudness(before[120000:]), 0.8)

	def test_drawn_on(self) -> None:
		from PySide6.QtGui import QGuiApplication
		from ffstudio.video_text import Item, parse_srt

		app = QGuiApplication.instance() or QGuiApplication([ '-platform', 'offscreen' ])
		self.assertIsNotNone(app)
		cues = parse_srt('1\n00:00:00,500 --> 00:00:01,500\n<b>Hi</b> there\n\n2\n00:00:09,000 --> 00:00:08,000\nwrong\n')
		self.assertEqual(cues, [ (0.5, 1.5, 'Hi there') ])
		# ten frames a second: a part cut out of the subtitle, then twice as fast
		clip = dict(path = self.source, frames = 60, fps = 10.0)
		job = { 'clips': [ self.clip((0, 8), (12, 60), **clip, cues = cues) ] }
		self.assertEqual([ [ round(value, 3) for value in cue[:2] ] for cue in video_export.timeline_cues(job) ], [ [ 0.5, 1.1 ] ])
		job.get('clips')[0]['speed'] = 2.0
		self.assertEqual([ [ round(value, 3) for value in cue[:2] ] for cue in video_export.timeline_cues(job) ], [ [ 0.25, 0.55 ] ])
		# a text at the end of 6 seconds comes softly, one for the whole video is there at once
		item = Item('text', 'Hello')
		job = { 'clips': [ self.clip((0, 60), **clip), self.clip((0, 20), **clip) ] }
		self.assertEqual(video_export.item_opacity(job, item.job([]), 0), 1)
		item.shows = 'last'
		self.assertEqual(video_export.item_span(job, item.job([])), (3.0, 8.0))
		self.assertAlmostEqual(video_export.item_opacity(job, item.job([]), 3.15), 0.5)
		self.assertEqual(video_export.item_opacity(job, item.job([]), 2.9), 0)
		self.assertAlmostEqual(video_export.output_time(job, 1, 10), 7.0)
		# saved: no longer than before, white where the text is and nothing where it is not
		self.read_levels()
		item.back, item.size, item.x, item.y = 'none', 0.8, 0.5, 0.5
		item.shows = 'whole'
		job = { 'kind': 'video', 'options': { 'format': 'mp4', 'quality': 'high', 'size': None, 'fps': None, 'sound': True, 'copy': False }, 'clips': [ self.clip((0, 30)) ], 'items': [ item.job([]) ] }
		video_export.write_files(job, self.folder)
		reader = cv2.VideoCapture(self.run_job(job, 'text.mp4'))
		self.assertEqual(reader.get(cv2.CAP_PROP_FRAME_COUNT), 30)
		picture = reader.read()[1]
		reader.release()
		self.assertGreater(picture[14:34].max(), 220)
		self.assertLess(picture[:4].max(), 120)

	def test_steady(self) -> None:
		# a window that shakes over a still picture
		random = numpy.random.RandomState(1)
		ground = cv2.GaussianBlur(random.randint(0, 255, (400, 500, 3)).astype(numpy.uint8), (0, 0), 3)
		ground = cv2.normalize(ground, None, 0, 255, cv2.NORM_MINMAX)
		frames = b''.join(ground[40 + y:280 + y, 40 + x:360 + x].tobytes() for x, y in random.randint(-6, 7, (40, 2)).tolist())
		self.source = os.path.join(self.folder, 'shaky.mp4')
		subprocess.run([ self.ffmpeg, '-loglevel', 'error', '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-s', '320x240', '-r', '20', '-i', '-', '-crf', '10', '-pix_fmt', 'yuv420p', self.source ], input = frames, check = True)

		def movement(path : str) -> float:
			reader = cv2.VideoCapture(path)
			grays = [ numpy.float32(cv2.cvtColor(reader.read()[1], cv2.COLOR_BGR2GRAY)[40:200, 40:280]) for _ in range(30) ]
			reader.release()
			return float(numpy.mean([ numpy.hypot(*cv2.phaseCorrelate(first, second)[0]) for first, second in zip(grays, grays[1:]) ]))

		shaky = movement(self.source)
		options = { 'format': 'mp4', 'quality': 'high', 'size': None, 'fps': None, 'sound': False, 'copy': False }
		clip = dict(frames = 40, fps = 20.0, width = 320, height = 240, audio = False)
		for name, parts, changes in [ ('zoom', [ (0, 40) ], {}), ('black', [ (0, 40) ], { 'edges': 'black' }), ('parts', [ (0, 18), (20, 40) ], {}), ('slow', [ (0, 40) ], { 'speed': 0.5 }) ]:
			with self.subTest(name = name):
				path = self.run_job({ 'kind': 'video', 'options': options, 'clips': [ self.clip(*parts, **dict(clip, steady = 'strong', **changes)) ] }, name + '.mp4')
				self.assertLess(movement(path), shaky * 0.4)

	def test_turned_and_cropped(self) -> None:
		# a colored corner shows where the picture went
		source = numpy.zeros((48, 64, 3), numpy.uint8)
		source[:16, :16] = (255, 255, 255)
		self.source = os.path.join(self.folder, 'corner.mp4')
		subprocess.run([ self.ffmpeg, '-loglevel', 'error', '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-s', '64x48', '-r', '10', '-i', '-', '-qp', '0', '-pix_fmt', 'yuv420p', self.source ], input = source.tobytes() * 5, check = True)
		for steps, corner in [ ([ 'right' ], 'tr'), ([ 'left' ], 'bl'), ([ 'right', 'right' ], 'br'), ([ 'side' ], 'tr'), ([ 'down' ], 'bl'), ([ 'side', 'right' ], 'br'), ([ 'right', 'side' ], 'tl') ]:
			with self.subTest(steps = steps):
				edit = PictureEdit()
				edit.set_shape('free', 64, 48)
				edit.box = (0.0, 0.0, 0.5, 0.5)
				for step in steps:
					if step in [ 'side', 'down' ]:
						edit.flip(step == 'side')
					else:
						edit.turn(step == 'right', 64, 48)
				# the box went along with the picture, so the corner is still in the cropped part
				job = { 'kind': 'images', 'options': { 'format': 'png', 'every': 'current', 'size': None }, 'current': (0, 2), 'clips': [ self.clip((0, 5), frames = 5, fps = 10.0, **edit.job(64, 48)) ] }
				picture = cv2.imread(self.run_job(job, '-'.join(steps) + '.png'))
				self.assertEqual((picture.shape[1], picture.shape[0]), edit.size(64, 48))
				height, width = picture.shape[:2]
				row, column = 4 if 't' in corner else height - 5, 4 if 'l' in corner else width - 5
				self.assertGreater(picture[row, column].mean(), 200)
				self.assertLess(picture.mean(), 150)

	def test_kept_frames(self) -> None:
		self.read_levels()
		for start, end in [ (0, 60), (0, 10), (7, 23), (31, 32), (50, 60) ]:
			with self.subTest(start = start, end = end):
				job = self.job('video', start, end, format = 'mp4', quality = 'high', size = None, fps = None, sound = True, copy = False)
				path = self.run_job(job, 'cut_%d_%d.mp4' % (start, end))
				self.assertEqual(self.frame_numbers(path), list(range(start, end)))
				reader = cv2.VideoCapture(path)
				self.assertAlmostEqual(reader.get(cv2.CAP_PROP_FPS), 30000 / 1001, 2)
				reader.release()
		for every, expected in [ ('all', list(range(7, 23))), ('5', [ 7, 12, 17, 22 ]), ('1s', [ 7 ]) ]:
			with self.subTest(every = every):
				job = self.job('images', 7, 23, format = 'png', every = every, size = None)
				folder = self.run_job(job, 'frames %s' % every)
				names = sorted(os.listdir(folder))
				self.assertEqual(names[0], '100% clip_00001.png')
				self.assertEqual([ self.number(cv2.imread(os.path.join(folder, name))) for name in names ], expected)
				self.assertEqual(video_export.image_count(job, every), len(expected))
		job = dict(self.job('images', 7, 23, format = 'png', every = 'current', size = None), current = (0, 59))
		self.assertEqual(self.number(cv2.imread(self.run_job(job, 'one.png'))), 59)

	def test_nothing_is_written_over(self) -> None:
		job = self.job('video', 0, 60, format = 'mp4', copy = False)
		self.assertEqual(os.path.basename(video_export.output_path(job, self.folder, '')), '100% clip (2).mp4')
		self.assertEqual(os.path.basename(video_export.output_path(job, self.folder, 'a:b.mp4')), 'a_b.mp4')

	def test_sizes(self) -> None:
		self.assertEqual(video_export.scaled_size(1920, 1080, 720), (1280, 720))
		self.assertEqual(video_export.scaled_size(1080, 1920, 720), (720, 1280))
		self.assertEqual(video_export.scaled_size(641, 359, None), (640, 360))


class CutListTest(unittest.TestCase):
	def test_closed_gaps(self) -> None:
		cuts = CutList(100)
		for frame in [ 20, 40, 60, 80 ]:
			cuts.split(frame)
		cuts.cut(20)
		cuts.cut(60)
		kept = cuts.ranges()
		self.assertEqual(cuts.shown_frame(50), 50)
		cuts.close_gap((20, 40))
		self.assertEqual((cuts.closed_gaps(), cuts.ranges()), ([ (20, 40) ], kept))
		self.assertEqual([ cuts.shown_frame(frame) for frame in [ 0, 19, 40, 50, 99 ] ], [ 0, 19, 20, 30, 79 ])
		# trimmed at the start the count begins there, and a gap that grows stays closed
		cuts.set_start(5)
		cuts.set_start(45)
		self.assertEqual((cuts.closed_gaps(), cuts.shown_frame(5), cuts.shown_frame(45)), ([ (20, 45) ], 0, 15))
		# cutting out the part beside it shows them both again
		cuts.split(50)
		cuts.cut(45)
		self.assertEqual((cuts.gaps(), cuts.closed_gaps()), ([ (20, 50), (60, 80) ], []))
		cuts.close_gap((20, 50))
		cuts.restore(30)
		self.assertEqual((cuts.gaps(), cuts.closed), ([ (60, 80) ], set()))
		cuts.close_gap((60, 80))
		cuts.reset()
		self.assertEqual((cuts.closed, cuts.is_reset()), (set(), True))

	def test_remove_split(self) -> None:
		cuts = CutList(100)
		for frame in [ 20, 40, 60, 80 ]:
			cuts.split(frame)
		cuts.cut(50)
		# the ends, the middle of a part and the edges of a cut are no splits
		self.assertEqual([ frame for frame in range(100) if cuts.is_split(frame) ], [ 20, 80 ])
		cuts.remove_split(40)
		self.assertEqual(cuts.marks, [ 0, 20, 40, 60, 80, 100 ])
		cuts.remove_split(20)
		self.assertEqual((cuts.marks, cuts.kept), ([ 0, 40, 60, 80, 100 ], [ True, False, True, True ]))
		self.assertEqual(cuts.ranges(), [ (0, 40), (60, 100) ])

	def test_cut_out_the_middle_and_put_it_back(self) -> None:
		cuts = CutList(100)
		self.assertFalse(cuts.can_cut(50))
		cuts.split(30)
		cuts.split(60)
		self.assertEqual(cuts.ranges(), [ (0, 100) ])
		cuts.cut(45)
		self.assertEqual(cuts.ranges(), [ (0, 30), (60, 100) ])
		self.assertTrue(cuts.can_restore(45))
		cuts.restore(45)
		self.assertTrue(cuts.is_whole())

	def test_start_and_end(self) -> None:
		cuts = CutList(100)
		cuts.set_start(20)
		cuts.set_end(79)
		self.assertEqual(cuts.ranges(), [ (20, 80) ])
		cuts.split(50)
		# inside the second part, what is before it goes
		cuts.set_start(55)
		self.assertEqual(cuts.ranges(), [ (20, 50), (55, 80) ])
		# in the cut out part, the next one starts sooner
		cuts.set_start(52)
		self.assertEqual(cuts.ranges(), [ (20, 50), (52, 80) ])
		cuts.set_end(51)
		self.assertEqual(cuts.ranges(), [ (20, 80) ])
		cuts.set_start(90)
		self.assertEqual(cuts.ranges(), [ (20, 80), (90, 100) ])

	def test_cutting_an_end_trims_it(self) -> None:
		cuts = CutList(100)
		cuts.split(40)
		cuts.cut(10)
		self.assertEqual((cuts.marks, cuts.kept), ([ 40, 100 ], [ True ]))
		cuts.restore(10)
		self.assertTrue(cuts.is_whole())

	def test_a_kept_part_keeps_a_frame(self) -> None:
		cuts = CutList(100)
		cuts.split(40)
		cuts.move_mark(1, 500)
		self.assertEqual(cuts.marks, [ 0, 99, 100 ])


class PictureEditTest(unittest.TestCase):
	def test_shapes(self) -> None:
		edit = PictureEdit()
		edit.set_shape('9:16', 1920, 1080)
		self.assertEqual(edit.size(1920, 1080), (608, 1080))
		edit.turn(True, 1920, 1080)
		self.assertEqual(edit.size(1920, 1080), (1080, 1920))
		edit.set_shape('1:1', 1920, 1080)
		edit.resize_box('br', 0.4, 0.4, 1920, 1080)
		width, height = edit.size(1920, 1080)
		self.assertAlmostEqual(width, height, delta = 2)
		edit.set_shape('', 1920, 1080)
		self.assertIsNone(edit.crop_pixels(1920, 1080))


class RetiredFilesTest(unittest.TestCase):
	def test_every_removed_top_level_file_is_retired(self) -> None:
		git = shutil.which('git')
		if not git or not os.path.isdir(os.path.join(APP_ROOT, '.git')):
			self.skipTest('needs the git checkout')
		log = subprocess.run([ git, '-C', APP_ROOT, 'log', '--diff-filter=DR', '--name-status', '--format=' ], capture_output = True, text = True, check = True).stdout
		current = set(subprocess.run([ git, '-C', APP_ROOT, 'ls-files' ], capture_output = True, text = True, check = True).stdout.splitlines())
		removed = { line.split('	')[1] for line in log.splitlines() if line[:1] in 'DR' and '	' in line }
		missing = sorted(path for path in removed - current if not path.startswith('ffstudio/') and path not in RETIRED_FILES)
		self.assertEqual(missing, [])


class SettingsSaveTest(unittest.TestCase):
	def setUp(self) -> None:
		folder = tempfile.TemporaryDirectory()
		self.addCleanup(folder.cleanup)
		self.config_file = os.path.join(folder.name, 'config.json')
		for patch in [ mock.patch.object(config, 'CONFIG_FILE', self.config_file), mock.patch.object(config, 'DATA_DIR', folder.name), mock.patch('time.sleep') ]:
			patch.start()
			self.addCleanup(patch.stop)

	def stored_theme(self) -> str:
		with open(self.config_file, encoding = 'utf-8') as file:
			return json.load(file)['theme']

	def test_a_file_held_for_a_moment_is_saved_after_all(self) -> None:
		app_config = AppConfig()
		app_config.set('theme', 'dark')
		with mock.patch('os.replace', side_effect = [ PermissionError('held'), PermissionError('held'), mock.DEFAULT ], wraps = os.replace):
			self.assertTrue(app_config.save())
		self.assertEqual(self.stored_theme(), 'dark')

	def test_autosave_writes_only_changes(self) -> None:
		app_config = AppConfig()
		app_config.set('theme', 'dark')
		self.assertTrue(app_config.save_if_changed())
		self.assertEqual(self.stored_theme(), 'dark')
		with mock.patch.object(app_config, 'write_file') as write_file:
			app_config.save_if_changed()
			write_file.assert_not_called()
			# also a change inside a list or a dict
			app_config.get('options')['face_mask_blur'] = 0.5
			app_config.save_if_changed()
			write_file.assert_called_once()

	def test_a_damaged_file_gives_way_to_its_backup(self) -> None:
		app_config = AppConfig()
		app_config.set('theme', 'dark')
		app_config.save()
		days = [ '2026-12-%02d' % day for day in range(1, 9) ]
		for day in days:
			with mock.patch('time.strftime', return_value = day):
				AppConfig().save()
		self.assertEqual(AppConfig.backup_names(), [ 'config-%s.json' % day for day in days[-config.BACKUP_DAYS:] ])
		pathlib.Path(self.config_file).write_text('{ "theme": ')
		restored = AppConfig()
		self.assertEqual((restored.get('theme'), restored.restored_day, restored.loaded, restored.from_file), ('dark', '2026-12-08', False, False))
		restored.save()
		self.assertEqual(self.stored_theme(), 'dark')

	def test_a_file_held_for_good_is_told_once_and_kept(self) -> None:
		app_config = AppConfig()
		app_config.set('theme', 'light')
		app_config.save()
		told = []
		app_config.on_save_failed = lambda: told.append(1)
		app_config.set('theme', 'dark')
		with mock.patch('os.replace', side_effect = PermissionError('held')):
			self.assertFalse(app_config.save())
			self.assertFalse(app_config.save())
		self.assertEqual(told, [ 1 ])
		self.assertEqual(self.stored_theme(), 'light')
		# the save that never took the file's place is found at the next start
		os.utime(self.config_file, (1, 1))
		self.assertEqual(AppConfig().get('theme'), 'dark')
		self.assertTrue(app_config.save())
		self.assertEqual(self.stored_theme(), 'dark')


class ReplaceTest(unittest.TestCase):
	"""an output that would land on a file that is there"""
	def setUp(self) -> None:
		folder = tempfile.TemporaryDirectory()
		self.addCleanup(folder.cleanup)
		self.target = os.path.join(folder.name, 'family.jpg')
		self.output = os.path.join(folder.name, 'result.jpg')
		for path in [ self.target, self.output ]:
			pathlib.Path(path).write_text('first')

	def start(self, output : str, answer : bool) -> tuple:
		page = mock.MagicMock(target_path = self.target)
		page.session.batch_running = False
		page.leaves_everyone.return_value = False
		page.mapping_passes.return_value = []
		page.suggest_output_path.return_value = output
		page.known_output.return_value = None
		page.active_sources.return_value = []
		page.session.option_args.return_value = []
		page.confirm_replace.return_value = answer
		StudioPage.start(page)
		return page.launch_whole_run.called, page.confirm_replace.called

	def test_the_original_is_never_replaced(self) -> None:
		self.assertEqual(self.start(self.target, True), (False, False))
		self.assertEqual(replaced_original(self.target.upper() if os.name == 'nt' else self.target, [ self.target ]), self.target)
		self.assertEqual(replaced_original(self.output, [ self.target ]), '')

	def test_another_file_is_asked_about(self) -> None:
		self.assertEqual(self.start(self.output, False), (False, True))
		self.assertEqual(self.start(self.output, True), (True, True))
		self.assertEqual(self.start(self.output + '.new.jpg', False), (True, False))

	def test_a_batch_refuses_its_own_target(self) -> None:
		page = mock.MagicMock()
		item = { 'target': self.target, 'sources': [], 'output': self.target }
		self.assertTrue(BatchPage.replaces_original(page, [ item ]))
		self.assertFalse(BatchPage.replaces_original(page, [ dict(item, output = self.output) ]))


class MadeBeforeTest(unittest.TestCase):
	"""results remembered by the settings they were made with, all saved under one fixed name"""
	def setUp(self) -> None:
		folder = tempfile.TemporaryDirectory()
		self.addCleanup(folder.cleanup)
		self.folder = folder.name
		self.output = os.path.join(folder.name, 'result.mp4')
		self.store = {}
		self.session = SimpleNamespace(config = SimpleNamespace(get = self.store.get, set = self.store.__setitem__))

	def test_studio_forgets_what_was_replaced(self) -> None:
		page = SimpleNamespace(session = self.session)
		pathlib.Path(self.output).write_text('settings A')
		StudioPage.remember_output(page, 'A', self.output, {})
		self.assertIsNotNone(StudioPage.known_output(page, 'A'))
		pathlib.Path(self.output).write_text('settings B, longer')
		# written over by something StudioFF did not see
		self.assertIsNone(StudioPage.known_output(page, 'A'))
		StudioPage.remember_output(page, 'B', self.output, {})
		self.assertIsNone(StudioPage.known_output(page, 'A'))
		self.assertIsNotNone(StudioPage.known_output(page, 'B'))

	def test_studio_entries_from_before_stamps(self) -> None:
		page = SimpleNamespace(session = self.session)
		pathlib.Path(self.output).write_text('settings B')
		self.store['studio_finished'] = { 'A': { 'output': self.output }, 'B': { 'output': self.output } }
		self.assertIsNone(StudioPage.known_output(page, 'A'))
		self.assertIsNotNone(StudioPage.known_output(page, 'B'))

	def test_batch(self) -> None:
		page = SimpleNamespace(session = self.session, finished_key = BatchPage.finished_key, made_with = lambda item: 'same', same_settings = lambda item, made_with: True, output_dir = lambda: self.folder)
		page.remember_finished = lambda item: BatchPage.remember_finished(page, item)
		items = []
		for name in [ 'one', 'two' ]:
			target = os.path.join(self.folder, name + '.mp4')
			pathlib.Path(target).write_text(name)
			os.utime(target, (1, 1))
			items.append({ 'target': target, 'sources': [], 'output': self.output, 'replaces': True })
		status = lambda item: BatchPage.made_before(page, dict(item)).get('status')
		pathlib.Path(self.output).write_text('made of one')
		page.remember_finished(items[0])
		self.assertEqual(status(items[0]), 'done')
		# the file at the planned name is the other target's result
		self.assertIsNone(status(items[1]))
		pathlib.Path(self.output).write_text('made of two, longer')
		page.remember_finished(items[1])
		self.assertIsNone(status(items[0]))
		self.assertEqual(status(items[1]), 'done')


class DriveOffTest(unittest.TestCase):
	"""files on a drive that is not connected are kept for when it is"""
	def setUp(self) -> None:
		folder = tempfile.TemporaryDirectory()
		self.addCleanup(folder.cleanup)
		self.here = [ os.path.join(folder.name, name) for name in [ 'a.jpg', 'c.jpg' ] ]
		for path in self.here:
			pathlib.Path(path).touch()
		self.away = '//no-such-drive/faces/b.jpg'
		self.deleted = os.path.join(folder.name, 'deleted.jpg')
		patch = mock.patch('ffstudio.pages.studio.drive_is_off', lambda path, known = None: path.startswith('//no-such-drive'))
		patch.start()
		self.addCleanup(patch.stop)

	def test_drive_is_off(self) -> None:
		self.assertFalse(drive_is_off(self.deleted))
		self.assertFalse(drive_is_off(''))
		with mock.patch('ffstudio.platforms.drive_root', return_value = os.path.join(self.deleted, 'root')):
			self.assertTrue(drive_is_off(self.away))

	def test_sources(self) -> None:
		first, last = self.here
		store = { 'source_paths': [ first, self.away, self.deleted, last ], 'unused_source_paths': [ self.away ], 'source_names': { self.away: 'Ann', first: 'Bo' }, 'source_groups': [ { 'id': 1, 'name': 'Both', 'paths': [ first, self.away ] }, { 'id': 2, 'name': 'Away', 'paths': [ self.away ] } ] }
		page = SourceSelection()
		page.session = SimpleNamespace(start_number = 1, config = SimpleNamespace(get = store.get, set = store.__setitem__))
		page.source_card = mock.MagicMock()
		page.load_sources()
		self.assertEqual(page.source_paths, self.here)
		self.assertEqual([ group['name'] for group in page.source_groups ], [ 'Both' ])
		page.store_sources()
		self.assertEqual(store['source_paths'], [ first, self.away, last ])
		self.assertEqual(store['unused_source_paths'], [ self.away ])
		self.assertEqual(store['source_names'], { self.away: 'Ann', first: 'Bo' })
		self.assertEqual({ group['name']: group['paths'] for group in store['source_groups'] }, { 'Both': [ first, self.away ], 'Away': [ self.away ] })
		# taken apart by the user, it stays apart
		page.remove_group(1)
		self.assertEqual([ group['name'] for group in store['source_groups'] ], [ 'Away' ])

	def test_face_maps(self) -> None:
		store = { 'face_maps': { self.away: { 'people': [ 1 ] }, self.deleted: { 'people': [ 2 ] } } }
		page = mock.MagicMock(target_path = self.here[0])
		page.session.config = SimpleNamespace(get = store.get, set = store.__setitem__)
		page.mapping_card.people = [ 3 ]
		StudioPage.save_mapping(page)
		self.assertEqual(sorted(store['face_maps']), sorted([ self.away, self.here[0] ]))


class AnimationResultTest(unittest.TestCase):
	def setUp(self) -> None:
		self.ffmpeg = shutil.which('ffmpeg')
		if not self.ffmpeg:
			self.skipTest('needs ffmpeg')
		folder = tempfile.TemporaryDirectory()
		self.addCleanup(folder.cleanup)
		self.folder = folder.name
		os.makedirs(os.path.join(self.folder, 'work'))

	def picture(self, name : str, size : str, *args : str, source : str = 'testsrc=r=10') -> str:
		path = os.path.join(self.folder, name)
		subprocess.run([ self.ffmpeg, '-v', 'error', '-y', '-f', 'lavfi', '-i', '%s:s=%s:d=0.5' % (source, size), *args, path ], check = True)
		return path

	def result_size(self, video : str, name : str, target : str) -> tuple:
		output = os.path.join(self.folder, name)
		self.assertEqual(gif_run.video_to_animation(self.ffmpeg, video, output, target), 0)
		with Image.open(output) as image:
			self.assertGreater(image.n_frames, 1)
			return image.size

	def test_gif_keeps_its_new_size(self) -> None:
		target = self.picture('target.gif', '101x81')
		for size, expected in [ ('102x82', (101, 81)), ('204x164', (202, 162)), ('52x42', (51, 41)) ]:
			video = self.picture('work/output.mp4', size, '-pix_fmt', 'yuv420p')
			self.assertEqual(self.result_size(video, 'result.gif', target), expected)

	def test_see_through_webp_at_any_scale(self) -> None:
		target = self.picture('target.mp4', '100x80', '-pix_fmt', 'yuv444p')
		self.picture('target.mp4.alpha.mp4', '100x80', '-pix_fmt', 'gray', source = 'color=c=gray:r=10')
		for size in [ (50, 40), (100, 80), (200, 160) ]:
			video = self.picture('work/output.mp4', '%dx%d' % size, '-pix_fmt', 'yuv420p')
			self.assertEqual(self.result_size(video, 'result.webp', target), size)
			with Image.open(os.path.join(self.folder, 'result.webp')) as image:
				self.assertLess(image.convert('RGBA').getchannel('A').getextrema()[1], 200)

	def test_a_run_stopped_or_failed_leaves_the_old_file(self) -> None:
		target = self.picture('target.gif', '100x80')
		output = os.path.join(self.folder, 'result.gif')
		pathlib.Path(output).write_text('old')
		broken = os.path.join(self.folder, 'work', 'broken.mp4')
		pathlib.Path(broken).write_text('no video')
		written = []
		real = gif_run.run_ffmpeg
		with mock.patch.object(gif_run, 'run_ffmpeg', lambda ffmpeg, args: written.append(args[-1]) or real(ffmpeg, args)):
			self.assertEqual(gif_run.video_to_animation(self.ffmpeg, broken, output, target), 1)
		self.assertEqual(os.path.dirname(written[0]), os.path.join(self.folder, 'work'))
		self.assertEqual(pathlib.Path(output).read_text(), 'old')
		self.assertFalse(os.path.exists(output + '.part'))

	def test_a_trimmed_see_through_webp(self) -> None:
		# see-through for the first 5 frames, solid for the last 5
		target = self.picture('target.mp4', '100x80', '-pix_fmt', 'yuv444p')
		self.picture('target.mp4.alpha.mp4', '100x80', '-vf', "geq=lum='if(lt(N,5),40,255)'", '-frames:v', '10', '-pix_fmt', 'gray', source = 'color=c=gray:r=20')
		video = self.picture('work/output.mp4', '100x80', '-frames:v', '4', '-pix_fmt', 'yuv420p', source = 'testsrc2=r=20')
		output = os.path.join(self.folder, 'result.webp')
		for args, solid in [ ([ '--media-start', '6', '--media-end', '10' ], True), ([ '--media-end', '4' ], False) ]:
			self.assertEqual(gif_run.video_to_animation(self.ffmpeg, video, output, target, gif_run.trim_filter([ 'run' ] + args)), 0)
			with Image.open(output) as image:
				self.assertEqual(image.n_frames, 4)
				for index in range(4):
					image.seek(index)
					self.assertEqual(image.convert('RGBA').getchannel('A').getextrema()[0] > 200, solid, (args, index))

	def test_an_animation_keeps_its_length(self) -> None:
		for durations, frames in [ ([ 33, 33, 34 ] * 5, 15), ([ 10 ] * 40, 40), ([ 100, 40, 60 ], 10), ([ 25, 90, 35, 47 ], None) ]:
			rate, counts = frame_timing(durations)
			top, bottom = rate.split('/')
			self.assertLessEqual(abs(sum(counts) * 1000 * int(bottom) / int(top) - sum(durations)), 10, durations)
			if frames:
				self.assertEqual(sum(counts), frames)
		path = os.path.join(self.folder, 'fast.webp')
		pictures = [ Image.new('RGB', (64, 48), (index * 8, 0, 0)) for index in range(30) ]
		pictures[0].save(path, save_all = True, append_images = pictures[1:], duration = [ 33, 33, 34 ] * 10, lossless = True)
		video = os.path.join(self.folder, 'fast.mp4')
		self.assertTrue(animation_to_video(path, video))
		reader = VideoReader(video)
		self.addCleanup(reader.release)
		self.assertEqual((reader.frame_count, round(reader.fps)), (30, 30))


class InstallCommandsTest(unittest.TestCase):
	def commands(self, pip : bool, uv : str) -> list:
		with mock.patch('importlib.util.find_spec', return_value = pip or None), mock.patch('shutil.which', return_value = uv):
			return [ command[1:4] for command in virtual_camera.install_commands() ]

	def test_an_environment_without_pip(self) -> None:
		self.assertEqual(self.commands(True, 'uv'), [ [ '-m', 'pip', 'install' ] ])
		self.assertEqual(self.commands(False, 'uv'), [ [ 'pip', 'install', '--python' ] ])
		self.assertEqual(self.commands(False, ''), [ [ '-m', 'ensurepip' ], [ '-m', 'pip', 'install' ] ])


class CrashLogTest(unittest.TestCase):
	def test_errors_are_written(self) -> None:
		script = 'import threading\nfrom ffstudio import crash_log\ncrash_log.start()\nthread = threading.Thread(target = lambda: 1 / 0, name = "worker")\nthread.start()\nthread.join()\n%s\n'
		with tempfile.TemporaryDirectory() as data_dir:
			for last in [ 'raise ValueError("on the main thread")', 'import faulthandler; faulthandler._sigsegv()' ]:
				subprocess.run([ sys.executable, '-c', script % last ], cwd = APP_ROOT, env = dict(os.environ, FFSTUDIO_DATA_DIR = data_dir), capture_output = True)
			log = pathlib.Path(data_dir, 'crash.log').read_text(encoding = 'utf-8')
		self.assertEqual(log.count(' started, Python '), 2)
		self.assertIn('in thread worker', log)
		self.assertIn('ZeroDivisionError', log)
		self.assertIn('ValueError: on the main thread', log)
		self.assertIn('most recent call first', log)


class EmptyPictureTest(unittest.TestCase):
	def test_an_empty_file_is_no_picture(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			path = os.path.join(folder, 'empty.jpg')
			pathlib.Path(path).touch()
			self.assertIsNone(read_image(path))
			self.assertIsNone(read_frame(path))


class FaceFusionChangeTest(unittest.TestCase):
	def setUp(self) -> None:
		folder = tempfile.TemporaryDirectory()
		self.addCleanup(folder.cleanup)
		self.root = folder.name
		self.module = pathlib.Path(self.root, 'facefusion', 'processors', 'modules', 'face_swapper', 'core.py')
		self.module.parent.mkdir(parents = True)
		self.module.write_text('one')
		pathlib.Path(self.root, '.git', 'refs', 'heads').mkdir(parents = True)
		pathlib.Path(self.root, '.git', 'HEAD').write_text('ref: refs/heads/v4\n')

	def commit(self, commit : str) -> None:
		pathlib.Path(self.root, '.git', 'refs', 'heads', 'v4').write_text(commit + '\n')

	def test_a_changed_processor_makes_the_options_stale(self) -> None:
		schema = Schema({ 'facefusion_root': self.root, 'scope_models': {}, 'facefusion_stamp': facefusion_stamp(self.root) })
		self.assertFalse(schema_is_stale(schema, self.root))
		self.module.write_text('two, older than the options')
		os.utime(self.module, (1, 1))
		self.assertTrue(schema_is_stale(schema, self.root))
		schema.data['facefusion_stamp'] = facefusion_stamp(self.root)
		self.module.with_name('locals.py').touch()
		self.assertTrue(schema_is_stale(schema, self.root))

	def test_commit(self) -> None:
		self.assertEqual(read_facefusion_commit(self.root), '')
		pathlib.Path(self.root, '.git', 'packed-refs').write_text('# pack-refs\nbbb refs/heads/other\naaa refs/heads/v4\n')
		self.assertEqual(read_facefusion_commit(self.root), 'aaa')
		self.commit('ccc')
		self.assertEqual(read_facefusion_commit(self.root), 'ccc')
		self.assertEqual(read_facefusion_commit(os.path.join(self.root, 'none')), '')

	def test_results_kept_until_the_commit_changes(self) -> None:
		store = {}
		session = SimpleNamespace(commit = '', facefusion_root = self.root, config = SimpleNamespace(get = store.get, set = store.__setitem__))
		seen = []
		for commit in [ 'aaa', 'aaa', 'bbb', 'aaa' ]:
			self.commit(commit)
			session.commit_read = float('-inf')
			seen.append(Session.facefusion_change(session))
		self.assertEqual(seen, [ '', '', 'bbb', '' ])


class PreviewWorkerRetryTest(unittest.TestCase):
	def test_it_gets_another_try(self) -> None:
		worker = PreviewWorker()
		worker.key = ('python', 'root')
		worker.count_failure()
		self.assertTrue(worker.is_usable('python', 'root'))
		worker.count_failure()
		self.assertFalse(worker.is_usable('python', 'root'))
		worker.failed_at -= WORKER_RETRY_SECONDS + 1
		self.assertTrue(worker.is_usable('python', 'root'))
		# and waits again when that one fails too
		worker.count_failure()
		self.assertFalse(worker.is_usable('python', 'root'))
		self.assertTrue(worker.is_usable('python', 'another root'))


class GifWaitTest(unittest.TestCase):
	def test_another_target_is_not_started(self) -> None:
		waiting = {}
		started = []
		session = SimpleNamespace(gif_waiting = waiting, gif_failed = set(), facefusion_video_ready = lambda path: False, notify = mock.Mock(), background = mock.Mock())
		session.prepare_facefusion_video = lambda *args: Session.prepare_facefusion_video(session, *args)
		page = SimpleNamespace(session = session, target_path = 'a.gif')
		start = lambda: started.append(page.target_path)
		StudioPage.prepare_target(page, start)
		StudioPage.prepare_target(page, start)
		page.target_path = 'b.mp4'
		Session.on_gif_video(session, 'a.gif', 'a.mp4')
		self.assertEqual(started, [])
		page.target_path = 'a.gif'
		StudioPage.prepare_target(page, start)
		StudioPage.prepare_target(page, start)
		Session.on_gif_video(session, 'a.gif', 'a.mp4')
		self.assertEqual(started, [ 'a.gif' ])


class StoredListsTest(unittest.TestCase):
	SCHEMA = Schema({ 'options':
	{
		'face_mask_types': { 'default': [ 'box' ], 'choices': [ 'box', 'occlusion' ], 'type': 'str', 'multiple': True, 'group': 'face_masker' },
		'face_mask_padding': { 'default': [ 0, 0, 0, 0 ], 'range': { 'min': 0, 'max': 100 }, 'type': 'int', 'multiple': True, 'group': 'face_masker' },
		'execution_device_ids': { 'default': [ '0' ], 'type': 'int', 'multiple': True, 'group': 'execution' },
		'face_mask_blur': { 'default': 0.3, 'range': { 'min': 0, 'max': 1 }, 'type': 'float', 'multiple': False, 'group': 'face_masker' }
	} })

	def load(self, dest : str, value):
		return load_values(self.SCHEMA, { dest: value })[dest]

	def test_good_values_stay(self) -> None:
		for dest, value in [ ('face_mask_types', [ 'occlusion', 'box' ]), ('face_mask_types', []), ('face_mask_padding', [ 1, 2, 3, 4 ]), ('execution_device_ids', [ '0', 1 ]), ('face_mask_blur', 0.5) ]:
			self.assertEqual(self.load(dest, value), value)

	def test_bad_values_go(self) -> None:
		self.assertEqual(self.load('face_mask_types', [ 'gone', 'occlusion' ]), [ 'occlusion' ])
		self.assertEqual(self.load('face_mask_types', [ 'gone' ]), [ 'box' ])
		self.assertEqual(self.load('face_mask_types', 'box'), [ 'box' ])
		self.assertEqual(self.load('face_mask_padding', [ 1, 2 ]), [ 0, 0, 0, 0 ])
		self.assertEqual(self.load('face_mask_padding', [ 1, 2, 'x', 4 ]), [ 0, 0, 0, 0 ])
		self.assertEqual(self.load('face_mask_blur', [ 0.5 ]), 0.3)
		self.assertEqual(self.load('face_mask_blur', 'x'), 0.3)


class UnusedFilesTest(unittest.TestCase):
	def test_only_old_folders_nothing_names_are_removed(self) -> None:
		with tempfile.TemporaryDirectory() as parent:
			def make(name : str, old : bool) -> str:
				path = pathlib.Path(parent, name, 'photo.png')
				path.parent.mkdir()
				path.touch()
				for one in [ path, path.parent ] if old else []:
					os.utime(one, (1, 1))
				return str(path)
			used, target = make('a' * 16, True), 'D:/clip.mp4'
			make('b' * 16, True)
			make('c' * 16, False)
			make('my folder', True)
			mapped = os.path.basename(cleanup.people_dir(target))
			make(mapped, True)
			names = cleanup.used_names({ 'batch': { 'target_files': [ used.replace('/', os.sep) ] }, 'face_maps': { target: {} } })
			cleanup.remove_unused(names, [ parent, os.path.join(parent, 'none') ])
			self.assertEqual(sorted(os.listdir(parent)), sorted([ 'a' * 16, 'c' * 16, 'my folder', mapped ]))


class SmallImageTest(unittest.TestCase):
	def test_a_big_photo_is_read_small_and_upright(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			path = os.path.join(folder, 'turned.jpg')
			exif = Image.Exif()
			exif[0x0112] = 6
			Image.new('RGB', (4000, 2000), (200, 30, 30)).save(path, exif = exif)
			small = media.read_small_image(path, 100)
			self.assertEqual(small.shape[:2], (500, 250))
			self.assertEqual(read_image(path).shape[:2], (4000, 2000))
			# a small one is read whole
			Image.new('RGB', (150, 100)).save(path)
			self.assertEqual(media.read_small_image(path, 100).shape[:2], (100, 150))
			pathlib.Path(path).write_bytes(b'')
			self.assertIsNone(media.read_small_image(path, 100))

	def test_the_size_is_read_without_the_picture(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			path = os.path.join(folder, 'face.png')
			cv2.imwrite(path, numpy.zeros((100, 80, 3), numpy.uint8))
			with mock.patch('cv2.imdecode', side_effect = AssertionError('decoded')):
				self.assertEqual(upload_ready_path(path, folder), path)
			big = os.path.join(folder, 'big.png')
			cv2.imwrite(big, numpy.zeros((5000, 100, 3), numpy.uint8))
			os.utime(big, (1000, 1000))
			copy = upload_ready_path(big, folder)
			self.assertEqual(media.image_size(copy)[1], 4096)
			# the copy is made once, and again when the photo changed
			with mock.patch('cv2.imdecode', side_effect = AssertionError('decoded')):
				self.assertEqual(upload_ready_path(big, folder), copy)
				os.utime(big, (4000000000, 4000000000))
				self.assertRaises(AssertionError, upload_ready_path, big, folder)


class GifVideosTest(unittest.TestCase):
	def test_the_last_used_are_kept(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			for number in range(7):
				path = pathlib.Path(folder, 'gif_%d.mp4' % number)
				path.touch()
				os.utime(path, (1000 + number, 1000 + number))
			pathlib.Path(folder, 'other.mp4').touch()
			media.drop_old_gif_videos(folder, 4)
			self.assertEqual(sorted(os.listdir(folder)), [ 'gif_3.mp4', 'gif_4.mp4', 'gif_5.mp4', 'gif_6.mp4', 'other.mp4' ])


class ShowInFolderTest(unittest.TestCase):
	@unittest.skipUnless(platforms.IS_WINDOWS, 'explorer')
	def test_a_comma_stays_in_the_path(self) -> None:
		with mock.patch('subprocess.Popen') as popen:
			platforms.show_in_folder('D:/a,b/c.mp4')
		self.assertEqual(popen.call_args.args[0], 'explorer /select,"%s"' % os.path.join('D:' + os.sep, 'a,b', 'c.mp4'))


class RunFrameTest(unittest.TestCase):
	def test_read_once_and_off_the_ui_thread(self) -> None:
		with tempfile.TemporaryDirectory() as folder:
			path = os.path.join(folder, 'clip.mp4')
			pathlib.Path(path).touch()
			with mock.patch.object(config, 'CONFIG_FILE', os.path.join(folder, 'config.json')):
				session = Session()
			session.config.set('python_path', sys.executable)
			work = []
			session.background.run = lambda job, then, fallback = None: work.append((job, then))
			frame = numpy.ones((4, 4, 3), numpy.uint8)
			called = []
			first = lambda: called.append('first')
			with mock.patch('ffstudio.session.read_facefusion_frame', return_value = frame) as read:
				self.assertFalse(session.run_frame_ready(path, 3))
				session.prepare_run_frame(path, 3, first)
				session.prepare_run_frame(path, 3, first)
				session.prepare_run_frame(path, 3, lambda: called.append('unwanted'), lambda: False)
				self.assertEqual((len(work), called, read.call_count), (1, [], 0))
				job, then = work[0]
				then(job())
				self.assertEqual(called, [ 'first' ])
				self.assertTrue(session.run_frame_ready(path, 3))
				self.assertIs(session.run_frame(path, 3, None), frame)
				self.assertEqual(read.call_count, 1)
				self.assertTrue(session.run_frame_ready(os.path.join(folder, 'photo.jpg'), 0))


class NoSchemaTest(unittest.TestCase):
	def test_saved_options_survive_without_a_schema(self) -> None:
		with tempfile.TemporaryDirectory() as folder, mock.patch.object(config, 'CONFIG_FILE', os.path.join(folder, 'config.json')), mock.patch.object(Schema, 'load', return_value = None):
			pathlib.Path(config.CONFIG_FILE).write_text(json.dumps({ 'options': { 'face_mask_blur': 0.7 } }))
			session = Session()
			for save in [ session.autosave, session.save ]:
				save()
				self.assertEqual(json.loads(pathlib.Path(config.CONFIG_FILE).read_text())['options'], { 'face_mask_blur': 0.7 })


class LostFrameTest(unittest.TestCase):
	def test_the_next_frame_goes_and_then_it_gives_up(self) -> None:
		client = StreamClient()
		client.is_open = lambda: True
		lost, hung = [], []
		client.frame_lost.connect(lost.append)
		client.hung.connect(lambda: hung.append(1))

		def wait(seconds : float) -> None:
			client.gate.offer(b'frame')
			client.gate.sent_at -= seconds
			client.check_answer()
		# models may still load
		client.loading_since = 0.0
		wait(stream_client.ANSWER_SECONDS + 1)
		self.assertEqual(lost, [])
		wait(stream_client.LOADING_SECONDS)
		self.assertEqual(lost, [ True ])
		self.assertFalse(client.gate.in_flight)
		client.loading_since = None
		for _ in range(stream_client.LOST_LIMIT):
			self.assertEqual(hung, [])
			wait(stream_client.ANSWER_SECONDS + 1)
		self.assertEqual((lost, hung), ([ True, False, False ], [ 1 ]))

	def test_a_slow_computer_gets_longer(self) -> None:
		client = StreamClient()
		client.is_open = lambda: True
		client.last_elapsed = 10.0
		client.gate.offer(b'frame')
		client.gate.sent_at -= stream_client.ANSWER_SECONDS + 1
		client.check_answer()
		self.assertTrue(client.gate.in_flight)


class WebcamLeftTest(unittest.TestCase):
	def test_models_go_only_when_nobody_uses_them(self) -> None:
		for visible, preloading, freed in [ (True, True, False), (False, False, False), (False, True, True) ]:
			page = mock.Mock(preloading = preloading, models_freed = False)
			page.isVisible.return_value = visible
			WebcamPage.free_models(page)
			self.assertEqual((page.models_freed, page.server.stop.called), (freed, freed))


class MonitorPauseTest(unittest.TestCase):
	def test_it_stops_while_nobody_looks(self) -> None:
		monitor = SystemMonitor(mock.Mock())
		cleared = []
		monitor.stopped.connect(lambda: cleared.append(1))
		monitor.wanted = True
		process = monitor.process = mock.Mock()
		process.state.return_value = QProcess.ProcessState.NotRunning
		monitor.set_paused(True)
		monitor.end_process()
		self.assertIsNone(monitor.process)
		self.assertEqual(cleared, [])
		monitor.start()
		self.assertIsNone(monitor.process)
		with mock.patch.object(monitor, 'start') as start:
			monitor.set_paused(False)
			start.assert_called_once()


class BenchmarkValuesTest(unittest.TestCase):
	SCHEMA = Schema({ 'processors': [ 'face_swapper' ], 'options':
	{
		'processors': { 'flag': '--processors', 'default': [ 'face_swapper' ], 'multiple': True },
		'face_mask_blur': { 'flag': '--face-mask-blur', 'default': 0.3, 'group': 'face_masker' },
		'face_swapper_model': { 'flag': '--face-swapper-model', 'default': 'a', 'choices': [ 'a', 'b' ], 'group': 'face_swapper' },
		'execution_providers': { 'flag': '--execution-providers', 'default': [ 'cuda' ], 'choices': [ 'cuda', 'cpu' ], 'multiple': True, 'group': 'execution' },
		'execution_thread_count': { 'flag': '--execution-thread-count', 'default': 8, 'group': 'execution' }
	} })

	def test_only_the_test_card_differs_from_the_defaults(self) -> None:
		settings = { 'processors': [ 'face_swapper' ], 'swapper_model': 'b', 'provider': 'cpu', 'threads': 4 }
		args = build_option_args(self.SCHEMA, benchmark_values(self.SCHEMA, settings))
		self.assertEqual(args, [ '--face-swapper-model', 'b', '--execution-providers', 'cpu', '--execution-thread-count', '4' ])

	def test_old_results_do_not_compare_with_new_ones(self) -> None:
		old = { 'processors': [ 'face_swapper' ], 'models': {} }
		self.assertTrue(same_setup(old, dict(old)))
		self.assertFalse(same_setup(old, dict(old, settings = 'default')))


class BenchmarkHistoryTest(unittest.TestCase):
	def test_only_earlier_runs_of_the_same_setup_count(self) -> None:
		def result(run_id : int, fps : float, **more : object) -> dict:
			return dict({ 'run_id': run_id, 'resolution': '240p', 'fps': fps, 'processors': [ 'face_swapper' ], 'models': {}, 'settings': 'default' }, **more)

		history = [ result(5, 90), result(4, 50), result(3, 70, settings = None), result(2, 40), result(1, 60, models = { 'face_swapper': 'b' }) ]
		self.assertEqual(best_earlier([ history[1] ], history), { '240p': 40.0 })
		self.assertEqual(best_earlier([ history[0] ], history), { '240p': 50.0 })
		self.assertEqual(best_earlier([ history[3] ], history), {})

	def test_one_row_per_run(self) -> None:
		history = [ { 'run_id': 2, 'resolution': '240p' }, { 'when': 'x', 'resolution': '1080p' }, { 'when': 'x', 'resolution': '240p' } ]
		self.assertEqual([ [ row.get('resolution') for row in rows ] for rows in group_runs(history) ], [ [ '240p' ], [ '240p', '1080p' ] ])

	def test_dates_and_speeds_read_easily(self) -> None:
		self.assertEqual(format_when('2001-01-05 00:07'), 'Jan 5 2001, 12:07 AM')
		self.assertEqual(format_when('2001-12-30 21:11'), 'Dec 30 2001, 9:11 PM')
		self.assertEqual(format_when('unknown'), 'unknown')
		self.assertEqual([ format_fps(fps) for fps in (118.13, 9.96, 5.09) ], [ '118', '10', '5.1' ])


class ClearResultsTest(unittest.TestCase):
	def test_it_asks_first(self) -> None:
		for answer, left in [ (False, 2), (True, 0) ]:
			store = { 'benchmark_history': [ {}, {} ] }
			page = mock.MagicMock()
			page.session.config = SimpleNamespace(get = store.get, set = store.__setitem__)
			with mock.patch('ffstudio.pages.benchmark.MessageBox') as box:
				box.return_value.exec.return_value = answer
				BenchmarkPage.clear_history(page)
			self.assertIn('(2) benchmark results', box.call_args.args[1])
			self.assertEqual(len(store['benchmark_history']), left)
