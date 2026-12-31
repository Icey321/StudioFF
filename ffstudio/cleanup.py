"""removes what StudioFF keeps for files that are not used any more: converted copies, source faces cut out of photos and the
pictures of the people found for Face Mapping. each has a folder of its own, named after the file it was made for"""
import json
import os
import re
import shutil
import time
from typing import Any, Dict, List, Optional, Set

from ffstudio.config import CONVERTED_DIR, SOURCE_FACES_DIR
from ffstudio.face_mapping import PEOPLE_DIR, people_dir

# a folder no setting names is still kept this long after its last use, the file may be opened again
UNUSED_DAYS = 30
FOLDER_NAME = re.compile('[0-9a-f]{16}')


def used_names(data : Dict[str, Any]) -> Set[str]:
	"""the folder names anywhere in the settings: sources, targets, presets, clips, removed files that can be restored"""
	names = set(FOLDER_NAME.findall(json.dumps(data)))
	return names | { os.path.basename(people_dir(target)) for target in data.get('face_maps') or {} }


def last_used(folder : str) -> float:
	return max([ os.path.getmtime(folder) ] + [ os.path.getmtime(os.path.join(folder, name)) for name in os.listdir(folder) ])


def remove_unused(used : Set[str], parents : Optional[List[str]] = None) -> List[str]:
	"""removes the old folders whose names are not among the used ones, and gives their paths"""
	removed = []
	for parent in parents or [ CONVERTED_DIR, SOURCE_FACES_DIR, PEOPLE_DIR ]:
		if not os.path.isdir(parent):
			continue
		for name in os.listdir(parent):
			folder = os.path.join(parent, name)
			if name in used or not FOLDER_NAME.fullmatch(name) or not os.path.isdir(folder):
				continue
			try:
				if time.time() - last_used(folder) < UNUSED_DAYS * 24 * 60 * 60:
					continue
			except OSError:
				continue
			shutil.rmtree(folder, ignore_errors = True)
			removed.append(folder)
	return removed
