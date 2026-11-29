import os

APP_NAME = 'StudioFF'
# the tag of the github release this code ships as, raise it before each release
APP_VERSION = '0.69.1'
APP_REPOSITORY = 'Icey321/StudioFF'
# the branch Get Latest Beta installs from
BETA_BRANCH = 'main'
# False hides installing FaceFusion and checking or switching its version (Nik, 2026-11-07, for now). True brings them back
FACEFUSION_MANAGEMENT = False
# the facefusion v4 commit this release was tested with, Setup offers to switch to it. raise it after testing a newer one
TESTED_FACEFUSION_COMMIT = '1ea5c3e8421f0b6838b0023955fc6a425c7b8320'
TESTED_FACEFUSION_DATE = '2026-11-26'

# Get Latest Beta writes the commit it installed here (first line, then its date). a release has no such file, and
# installing one replaces the ffstudio folder as a whole, so the file goes with the beta
BETA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'BETA')


def read_beta() -> tuple:
	"""the commit and date of the installed beta, empty strings on a release"""
	try:
		with open(BETA_FILE, encoding = 'utf-8') as beta_file:
			lines = beta_file.read().split()
	except OSError:
		return '', ''
	return (lines + [ '', '' ])[0], (lines + [ '', '' ])[1]


BETA_COMMIT, BETA_DATE = read_beta()
# the version as shown: v0.70, or v0.70 beta (test 6ffa9d4) on a beta
APP_VERSION_TEXT = 'v%s beta (test %s)' % (APP_VERSION, BETA_COMMIT[:7]) if BETA_COMMIT else 'v' + APP_VERSION
