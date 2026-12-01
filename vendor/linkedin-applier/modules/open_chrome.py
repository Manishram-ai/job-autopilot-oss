'''
Author:     Sai Vignesh Golla
LinkedIn:   https://www.linkedin.com/in/saivigneshgolla/

Copyright (c) 2024-2026 Sai Vignesh Golla

License:    MIT License
            https://opensource.org/license/mit

GitHub:     https://github.com/GodsScion/Auto_job_applier_linkedIn

Support me: https://github.com/sponsors/GodsScion

version:    26.01.20.5.08

Modified for job-autopilot (see NOTICE.md):
  * Chrome always runs on `chrome_user_data_dir` (data/browser/linkedin), the persistent
    profile the user signed in to by hand. No guest-profile retry, no safe mode: a
    profile without the LinkedIn session is useless, the bot reports it instead.
  * The pyautogui error dialog is gone; a failure is logged, emitted as a
    "chrome_failed" event and the process exits with code 4.
'''

import os, shutil, subprocess, sys

from modules.helpers import make_directories, critical_error_log, logger, print_lg, emit
from config.settings import (run_in_background, auto_manage_driver, disable_extensions, file_name,
                             failed_file_name, logs_folder_path, chrome_user_data_dir)
if auto_manage_driver:
    import undetected_chromedriver as uc
else:
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.support.ui import WebDriverWait
from selenium.common.exceptions import SessionNotCreatedException


EXIT_CHROME_FAILED = 4


def _adhoc_sign(path: str) -> None:
    """Re-sign `path` ad-hoc on macOS. MUST run AFTER UC has patched the binary."""
    if sys.platform != "darwin":    return      # Gatekeeper is a macOS-only problem
    try:
        subprocess.run(["codesign", "--force", "--sign", "-", path], check=True, capture_output=True)
    except Exception as e:
        # Not fatal, plenty of Macs run unsigned binaries fine. Say what to look for if it isn't one.
        logger.warning("Couldn't ad-hoc re-sign the Chrome driver (%s). If Chrome dies with 'Status code was: -9', install the Xcode command line tools: xcode-select --install", type(e).__name__)


def get_managed_driver_path() -> str | None:
    """Resolve a chromedriver that matches this machine's CPU, patch it, and re-sign it.

    Returns the path, or None to fall back to undetected_chromedriver's own download.

    ponytail: compatibility shim, not a driver manager. undetected-chromedriver 3.5.5
    (Feb 2024, the newest and final release, issue tracker returns HTTP 410) has no
    "mac-arm64" branch in Patcher._set_platform_name(), so every Apple Silicon user
    downloads an x86_64 driver and Chrome never launches:
        OSError: [Errno 86] Bad CPU type in executable
    Selenium Manager, already bundled with the installed selenium, resolves the right one.
    Ceiling: this fixes driver resolution and the Gatekeeper re-sign only, nothing else UC
    gets wrong. The real fix is upstream: UC is abandoned, the author's successor is
    `nodriver`. Delete this whole shim when the bot moves off UC.
    """
    try:
        from selenium.webdriver.common.selenium_manager import SeleniumManager
        source = SeleniumManager().binary_paths(["--browser", "chrome"])["driver_path"]
        # UC rewrites the driver in place, so never hand it the shared ~/.cache/selenium
        # copy that other tools use. Work on our own copy, in UC's own data dir.
        os.makedirs(uc.Patcher.data_path, exist_ok=True)
        target = os.path.join(uc.Patcher.data_path, "chromedriver")
        shutil.copy2(source, target)                    # fresh copy each run, so it can never go stale against a Chrome update
        uc.Patcher(executable_path=target).auto()       # applies UC's cdc_ patch in place
        _adhoc_sign(target)                             # ...which breaks the code signature, hence the re-sign, in this order
        return target                                   # uc.Chrome() then sees it already patched and leaves the signature alone
    except Exception as e:
        logger.warning("Selenium Manager couldn't resolve a Chrome driver (%s: %s). Falling back to undetected_chromedriver's own download.", type(e).__name__, e)
        return None


def createChromeSession():
    make_directories([file_name, failed_file_name, logs_folder_path+"/screenshots"])
    if not chrome_user_data_dir:
        raise RuntimeError("chrome_user_data_dir is not set: the bot only runs on the signed-in profile (data/browser/linkedin).")
    os.makedirs(chrome_user_data_dir, exist_ok=True)
    options = uc.ChromeOptions() if auto_manage_driver else Options()
    # "--headless" is the legacy mode and is trivially detectable, "=new" runs the real browser.
    if run_in_background:   options.add_argument("--headless=new")
    if disable_extensions:  options.add_argument("--disable-extensions")
    options.add_argument(f"--user-data-dir={chrome_user_data_dir}")
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    print_lg(f"Using the persistent Chrome profile at {chrome_user_data_dir}")
    if auto_manage_driver:
        print_lg("Setting up the matching Chrome driver...")
        driver_path = get_managed_driver_path()
        driver = uc.Chrome(options=options, driver_executable_path=driver_path) if driver_path else uc.Chrome(options=options)
    else:
        logger.warning("auto_manage_driver is False, so we're using plain Selenium with NO anti-detection at all.")
        driver = webdriver.Chrome(options=options)
    driver.maximize_window()
    wait = WebDriverWait(driver, 5)
    actions = ActionChains(driver)
    return options, driver, actions, wait


options, driver, actions, wait = None, None, None, None
try:
    options, driver, actions, wait = createChromeSession()
except Exception as e:
    hint = ("Is another Chrome window still open on this profile (ap login)? Quit it and retry."
            if isinstance(e, SessionNotCreatedException) else
            "Update Google Chrome, or check the driver download (Selenium Manager needs network access once).")
    critical_error_log("In Opening Chrome", e)
    emit({"type": "run", "event": "chrome_failed", "error": f"{type(e).__name__}: {e}"[:500], "hint": hint})
    try:
        if driver: driver.quit()
    except Exception:
        pass
    sys.exit(EXIT_CHROME_FAILED)
