import os

from polyaxon._env_vars.keys import ENV_KEYS_CONFIG_ALLOW_FILES


os.environ["CONFIG_PREFIX"] = "haupt"
# Submitted content is parsed as documents, never read from files on the server
os.environ.setdefault(ENV_KEYS_CONFIG_ALLOW_FILES, "false")

from haupt.polyconf.config_manager import PLATFORM_CONFIG  # noqa
from haupt.polyconf.config_settings import *  # noqa
