'''
Author:     Sai Vignesh Golla
License:    MIT License
            https://opensource.org/license/mit
GitHub:     https://github.com/GodsScion/Auto_job_applier_linkedIn

Modified for job-autopilot (see NOTICE.md): the overrides now come from the JSON file
named by the AP_LINKEDIN_CONFIG environment variable. job-autopilot generates that file
for every run from config/{search,profile,answers,resume}.yaml
(src/autopilot/linkedin/botconfig.py). Without it the config/*.py defaults apply, and
those defaults are inert: no search terms, dry run, no AI.
'''

import os
import json

CONFIG_ENV = "AP_LINKEDIN_CONFIG"

_cache: dict | None = None


def load_user_config() -> dict:
    '''
    Returns the full override dictionary from the generated JSON file, or an empty dict
    if the variable is unset or the file is missing or invalid. Never raises.
    '''
    global _cache
    path = os.environ.get(CONFIG_ENV, "")
    if _cache is not None and _cache.get("__path__") == path:
        return _cache
    data: dict = {}
    if path:
        try:
            with open(path, "r", encoding="utf-8") as file:
                loaded = json.load(file)
                data = loaded if isinstance(loaded, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError, OSError, ValueError):
            data = {}
    data["__path__"] = path
    _cache = data
    return data


def apply(module_name: str, module_globals: dict) -> None:
    '''
    Overrides a config module's existing globals with values from the matching section
    of the generated JSON ("config.settings" -> section "settings").

    Only keys that ALREADY exist as globals in the module are applied, so the JSON can
    never introduce new names into the config namespace.
    '''
    section_name = module_name.split(".")[-1]
    section = load_user_config().get(section_name, {})
    if not isinstance(section, dict):
        return
    for key, value in section.items():
        if key in module_globals:
            module_globals[key] = value
