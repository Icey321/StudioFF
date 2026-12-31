import copy
import json
import os
import shutil
import time
from typing import Any, Callable, Dict, List, Optional

from ffstudio.platforms import data_root

APP_DIR = os.path.dirname(os.path.abspath(__file__))
APPDATA_DIR = data_root()
DATA_DIR = os.environ.get('FFSTUDIO_DATA_DIR') or os.path.join(APPDATA_DIR, 'StudioFF')
# the app was called FaceFusion Studio before v0.40
LEGACY_DATA_DIR = os.path.join(APPDATA_DIR, 'FaceFusionStudio')
CONFIG_FILE = os.path.join(DATA_DIR, 'config.json')
SCHEMA_FILE = os.path.join(DATA_DIR, 'schema.json')
PREVIEW_DIR = os.path.join(DATA_DIR, 'preview')
# preview frames go to facefusion as jpg, which reads and writes about 0.3 s faster than png, at a quality the eye cannot tell apart
PREVIEW_IMAGE_QUALITY = 95
# a copy of the settings file per day it was used, the newest few are kept
BACKUP_FOLDER = 'backups'
BACKUP_DAYS = 5
# copies of avif, heic, jfif and flash video files, see media.usable_path
CONVERTED_DIR = os.path.join(DATA_DIR, 'converted')
# the faces cut out of source photos that show several, see media.split_faces
SOURCE_FACES_DIR = os.path.join(DATA_DIR, 'source_faces')


def replace_path_prefix(value : Any, old_prefix : str, new_prefix : str) -> Any:
	if isinstance(value, str) and os.path.normcase(value).startswith(os.path.normcase(old_prefix + os.sep)):
		return new_prefix + value[len(old_prefix):]
	if isinstance(value, list):
		return [ replace_path_prefix(item, old_prefix, new_prefix) for item in value ]
	if isinstance(value, dict):
		return { key: replace_path_prefix(item, old_prefix, new_prefix) for key, item in value.items() }
	return value


# facefusion options that were renamed, the old name -> the new one, so saved values, presets and favorites carry over
RENAMED_OPTIONS =\
{
	# facefusion v4 1ea5c3e, 2026-11-26
	'reference_face_distance': 'reference_match_distance',
	# facefusion v4 cae3427, 2026-12-24
	'trim_frame_start': 'media_start',
	'trim_frame_end': 'media_end',
	# facefusion v4 3f1d1af, 2026-12-30
	'face_selector_gender': 'face_selector_genders',
	'face_selector_race': 'face_selector_races'
}


def rename_options(value : Any) -> Any:
	if isinstance(value, str):
		return RENAMED_OPTIONS.get(value, value)
	if isinstance(value, list):
		return [ rename_options(item) for item in value ]
	if isinstance(value, dict):
		return { RENAMED_OPTIONS.get(key, key): rename_options(item) for key, item in value.items() }
	return value


def migrate_data_dir(old_dir : str = LEGACY_DATA_DIR, new_dir : str = DATA_DIR) -> None:
	"""moves the data folder of an older version to the new name once, and points the saved paths into it at the new folder"""
	if os.environ.get('FFSTUDIO_DATA_DIR') or os.path.exists(new_dir) or not os.path.isdir(old_dir):
		return
	# right after an update the helper may still hold its log open for a moment
	for attempt in range(10):
		try:
			os.rename(old_dir, new_dir)
			break
		except OSError:
			time.sleep(0.3)
	else:
		try:
			shutil.copytree(old_dir, new_dir)
		except OSError:
			return
		shutil.rmtree(old_dir, ignore_errors = True)
	config_file = os.path.join(new_dir, 'config.json')
	try:
		with open(config_file, encoding = 'utf-8') as file:
			data = json.load(file)
		with open(config_file, 'w', encoding = 'utf-8') as file:
			json.dump(replace_path_prefix(data, old_dir, new_dir), file, indent = 1)
	except (OSError, ValueError):
		pass


DEFAULT_CONFIG : Dict[str, Any] =\
{
	'facefusion_root': '',
	'python_path': '',
	'theme': 'auto',
	'output_dir': os.path.join(os.path.expanduser('~'), 'Videos', 'FaceFusion'),
	'open_output_when_done': False,
	# 0 keeps the preview models loaded until the app closes
	'preview_keep_loaded_minutes': 5,
	'output_subfolders': False,
	# graphics card, processor and memory use in the title bar
	'show_system_monitor': True,
	# the drives the output folders are on, in the title bar after the memory (they update with the system monitor)
	'show_drives_in_title_bar': False,
	# the before / after divider over a preview in Studio and Batch, off shows only the result
	'preview_compare_divider': True,
	# processors switched off in Settings: no button or option group in Studio, Batch and Benchmark
	'hidden_processors': [],
	# pages switched off in Settings are not built at startup, StudioFF opens faster without them
	'show_batch_page': True,
	'show_webcam_page': True,
	'show_editor_page': True,
	# what the window's X button does: close, minimize or tray
	'close_action': 'close',
	# look for a newer studioff release when the app opens, and say so with an Update Now button
	'check_updates_at_startup': True,
	'check_facefusion_updates_at_startup': True,
	# how the window was left: maximized, and the normal size and position as [ x, y, width, height ]
	'window_state': {},
	# where the Add buttons for source faces and targets open: the folder set in Settings, else the folder last picked from
	'source_folder': '',
	'target_folder': '',
	'last_source_folder': '',
	'last_target_folder': '',
	'source_paths': [],
	'target_path': '',
	'options': {},
	'batch': {},
	# the Video Editor page: its options by tab, and where it saves ('' is the edited folder in the output folder)
	'editor': {},
	# how clips are joined and which groups of the Edit tab are open, and the tab that was last open
	'editor_edit': {},
	'editor_tab': 'edit',
	'last_music_folder': '',
	'last_logo_folder': '',
	'last_subtitle_folder': '',
	'editor_output_dir': '',
	'editor_muted': False,
	# how tall the film strip was dragged, in pixels
	'editor_strip_height': 58,
	# the clips on the page and all that was done to them, opened again at the next start
	'editor_work': {},
	'last_editor_folder': ''
}


class AppConfig:
	def __init__(self) -> None:
		# a copy all the way down, the lists and dicts inside must not be the defaults' own
		self.data : Dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
		# false when a settings file was there but could not be read, save then moves it aside instead of writing over it
		self.loaded = True
		# whether the settings came from the settings file itself, not from a backup or the defaults
		self.from_file = False
		# the day of the backup the settings came from when the file could not be read
		self.restored_day = ''
		# what the settings file holds since the last save, and the day its backup was made
		self.written = ''
		self.backup_day = ''
		# whether the last save did not get through, and who is told when saving starts to fail
		self.save_failed = False
		self.on_save_failed : Optional[Callable[[], None]] = None
		self.load()

	def load(self) -> None:
		# another program, a virus scanner say, can hold the file for a moment, so a failed read is tried again
		for attempt in range(10):
			if not os.path.exists(CONFIG_FILE):
				return
			try:
				with open(CONFIG_FILE, encoding = 'utf-8') as config_file:
					stored = json.load(config_file)
				# a damaged file can hold valid json that is not a set of settings
				if not isinstance(stored, dict):
					raise ValueError('not a settings object')
				self.data.update(rename_options(self.unsaved() or stored))
				self.from_file = True
				return
			except (OSError, ValueError):
				time.sleep(0.2)
		self.loaded = False
		self.restore_backup()

	@staticmethod
	def backup_names() -> List[str]:
		"""the backups, oldest first"""
		try:
			return sorted(name for name in os.listdir(os.path.join(os.path.dirname(CONFIG_FILE), BACKUP_FOLDER)) if name.startswith('config-') and name.endswith('.json'))
		except OSError:
			return []

	def restore_backup(self) -> None:
		"""the settings of the newest backup that can be read, in place of a settings file that can not"""
		for name in reversed(self.backup_names()):
			try:
				with open(os.path.join(os.path.dirname(CONFIG_FILE), BACKUP_FOLDER, name), encoding = 'utf-8') as backup_file:
					stored = json.load(backup_file)
			except (OSError, ValueError):
				continue
			if isinstance(stored, dict):
				self.data.update(rename_options(stored))
				self.restored_day = name[len('config-'):-len('.json')]
				return

	def keep_backup(self) -> None:
		"""copies the settings file before the first save of a day writes over it"""
		day = time.strftime('%Y-%m-%d')
		if day == self.backup_day or not os.path.isfile(CONFIG_FILE):
			return
		self.backup_day = day
		folder = os.path.join(os.path.dirname(CONFIG_FILE), BACKUP_FOLDER)
		backup = os.path.join(folder, 'config-%s.json' % day)
		try:
			if not os.path.isfile(backup):
				os.makedirs(folder, exist_ok = True)
				shutil.copyfile(CONFIG_FILE, backup)
			for name in self.backup_names()[:-BACKUP_DAYS]:
				os.remove(os.path.join(folder, name))
		except OSError:
			# the settings themselves are still saved
			pass

	@staticmethod
	def unsaved() -> Optional[Dict[str, Any]]:
		"""the settings of a last save that was written but could not take the place of the file, None when there are none"""
		temp_file = CONFIG_FILE + '.tmp'
		try:
			if os.path.getmtime(temp_file) < os.path.getmtime(CONFIG_FILE):
				return None
			with open(temp_file, encoding = 'utf-8') as config_file:
				stored = json.load(config_file)
			return stored if isinstance(stored, dict) else None
		except (OSError, ValueError):
			return None

	def save(self, attempts : int = 5) -> bool:
		"""writes the settings file, False when that failed. they stay in memory then and the next save writes them"""
		# while the file stays held, not every save waits for it again
		saved = self.write(1 if self.save_failed and attempts <= 5 else attempts)
		started_failing = not saved and not self.save_failed
		self.save_failed = not saved
		if started_failing and self.on_save_failed:
			self.on_save_failed()
		return saved

	def save_if_changed(self) -> bool:
		"""the autosave: writes only when something is different from what the file holds"""
		if not self.save_failed and json.dumps(self.data, indent = 1) == self.written:
			return True
		return self.save(attempts = 3)

	def write(self, attempts : int) -> bool:
		# another program, a virus scanner say, can hold the file for a moment, as in load
		for attempt in range(attempts):
			if attempt:
				time.sleep(0.1)
			try:
				self.write_file()
				return True
			except OSError:
				pass
		return False

	def write_file(self) -> None:
		os.makedirs(DATA_DIR, exist_ok = True)
		if not self.loaded and os.path.exists(CONFIG_FILE):
			os.replace(CONFIG_FILE, os.path.join(DATA_DIR, time.strftime('config.unread-%Y%m%d-%H%M%S.json')))
			self.loaded = True
		self.keep_backup()
		temp_file = CONFIG_FILE + '.tmp'
		text = json.dumps(self.data, indent = 1)
		with open(temp_file, 'w', encoding = 'utf-8') as config_file:
			config_file.write(text)
		os.replace(temp_file, CONFIG_FILE)
		self.written = text

	def get(self, key : str, fallback : Any = None) -> Any:
		return self.data.get(key, fallback)

	def set(self, key : str, value : Any) -> None:
		self.data[key] = value
