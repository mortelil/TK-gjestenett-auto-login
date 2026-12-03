#!/usr/bin/env python3
"""Sign in to the Tk-gjestenett captive portal."""
import argparse
import configparser
import os
import re
import sys
import time
from urllib.parse import urlsplit

import requests
from plyer import notification
from selenium import webdriver
from selenium.common.exceptions import (
    ElementClickInterceptedException, ElementNotInteractableException,
    StaleElementReferenceException, TimeoutException, WebDriverException,
)
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait

CONFIG_PATH = "/etc/wifi-login.conf"
PROBE_URL = "http://connectivity-check.ubuntu.com/"
PORTAL_ORIGIN = "https://gjestenett3.trondheim.kommune.no:8445"
PORTAL_KEYWORDS = ("login", "captive", "portal", "sign", "auth")
TERMS_ID = "aupAccepted"
SUBMIT_ID = "ui_login_signon_button"
CLICK_BLOCKED = (ElementClickInterceptedException, ElementNotInteractableException)


def network_state():
    try:
        with requests.get(PROBE_URL, timeout=5, allow_redirects=False) as response:
            if response.is_redirect:
                return "portal"
            if response.status_code == 204:
                return "online"
            if response.status_code == 200:
                if (response.headers.get("X-NetworkManager-Status", "").lower() == "online"
                        or response.text.strip() == "NetworkManager is online"):
                    return "online"
                if any(word in response.text.lower() for word in PORTAL_KEYWORDS):
                    return "portal"
    except requests.RequestException as exc:
        print(f"[INFO] Connectivity check failed ({type(exc).__name__}).")
    return "unknown"


def browser_options(visible):
    options = webdriver.ChromeOptions()
    if not visible:
        options.add_argument("--headless")
    if os.geteuid() == 0:  # The installed systemd unit runs Chromium as root.
        options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.accept_insecure_certs = False
    # This preference belongs to ChromeDriver's temporary profile. Only the
    # initial connectivity probe needs HTTP, the login form itself uses HTTPS.
    options.add_experimental_option("prefs", {
        "https_upgrades.policy.http_allowlist": [urlsplit(PROBE_URL).hostname],
    })
    return options


def portal_control(driver, field_id):
    def ready(browser):
        if not browser.current_url.startswith(PORTAL_ORIGIN + "/"):
            return False
        matches = browser.find_elements(By.ID, field_id)
        for element in matches:
            if (element.is_displayed() and element.is_enabled()
                    and element.get_dom_attribute("aria-disabled") != "true"):
                return element
        # Styled checkboxes can have a visible label over a hidden native input.
        if (field_id == TERMS_ID and len(matches) == 1 and matches[0].is_enabled()
                and matches[0].get_dom_attribute("aria-disabled") != "true"):
            return matches[0]
        return False

    try:
        return WebDriverWait(driver, 20, ignored_exceptions=(StaleElementReferenceException,)).until(ready)
    except TimeoutException:
        raise RuntimeError(f"Timed out waiting for {field_id} on {PORTAL_ORIGIN}.") from None


def click_control(driver, control, field_id):
    try:
        control.click()
        return
    except CLICK_BLOCKED as exc:
        # Chrome's full error may contain page HTML. Log only the blocking tag.
        match = re.search(r"would receive the click:\s*<([a-zA-Z][\w-]*)", exc.msg or "", re.I)
        blocker = f" (covered by <{match[1]}>)" if match else ""
        print(f"[INFO] {field_id}: {type(exc).__name__}{blocker}.", flush=True)

    control = portal_control(driver, field_id)
    if field_id == TERMS_ID:
        if control.is_selected():
            return
        for label in driver.execute_script("return Array.from(arguments[0].labels || []);", control):
            if label.is_displayed():
                print(f"[INFO] {field_id}: clicking its label.", flush=True)
                try:
                    label.click()
                    return
                except CLICK_BLOCKED:
                    continue

    # Keyboard activation targets the control itself when its decoration catches the mouse.
    key, name = (Keys.SPACE, "Space") if field_id == TERMS_ID else (Keys.ENTER, "Enter")
    print(f"[INFO] {field_id}: pressing {name}.", flush=True)
    control.send_keys(key)


def login(driver, username, password):
    driver.set_page_load_timeout(30)
    driver.get(PROBE_URL)
    for field_id, value in (("user.username", username), ("user.password", password)):
        field = portal_control(driver, field_id)
        field.clear()
        field.send_keys(value)
    print("[INFO] Accepting terms (aupAccepted)...", flush=True)
    checkbox = portal_control(driver, TERMS_ID)
    if not checkbox.is_selected():
        click_control(driver, checkbox, TERMS_ID)

        def terms_selected(browser):
            return (browser.current_url.startswith(PORTAL_ORIGIN + "/")
                    and any(el.is_selected() for el in browser.find_elements(By.ID, TERMS_ID)))

        try:
            WebDriverWait(driver, 5, ignored_exceptions=(StaleElementReferenceException,)).until(terms_selected)
        except TimeoutException:
            raise RuntimeError("The terms checkbox (aupAccepted) remained unchecked.") from None

    print("[INFO] Terms checked. Activating login button (ui_login_signon_button)...", flush=True)
    click_control(driver, portal_control(driver, SUBMIT_ID), SUBMIT_ID)
    print("[INFO] Login submitted. Checking connectivity...")
    for attempt in range(4):
        if attempt:
            time.sleep(2)
        if network_state() == "online":
            return True
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--visible", action="store_true", help="show Chromium during automatic login")
    args = parser.parse_args()
    if network_state() == "online":
        print("[INFO] Already online.")
        return 0

    config = configparser.ConfigParser(interpolation=None)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as stream:
            config.read_file(stream)
        username = config.get("DEFAULT", "WIFI_USERNAME", fallback="")
        password = config.get("DEFAULT", "WIFI_PASSWORD", fallback="")
        if not username or not password:
            raise RuntimeError(f"Missing credentials in {CONFIG_PATH}.")

        print("[INFO] Opening the connectivity probe and waiting for the TK login form...")
        with webdriver.Chrome(service=Service("/usr/bin/chromedriver"),
                              options=browser_options(args.visible)) as driver:
            try:
                if not login(driver, username, password):
                    raise RuntimeError("Login submitted, but the Ubuntu check did not confirm access.")
            except (RuntimeError, WebDriverException) as exc:
                detail = type(exc).__name__ if isinstance(exc, WebDriverException) else str(exc)
                print(f"[ERROR] {detail}", file=sys.stderr, flush=True)
                if args.visible and sys.stdin.isatty():
                    try:
                        input("Inspect the page or finish manually. Press Enter here to close Chromium: ")
                    except (EOFError, KeyboardInterrupt):
                        pass
                return 1
    except RuntimeError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    except (WebDriverException, OSError, configparser.Error, UnicodeError) as exc:
        print(f"[ERROR] Auto-login failed ({type(exc).__name__}).", file=sys.stderr)
        return 1

    print("[SUCCESS] Internet access confirmed.")
    try:
        notification.notify(title="WiFi Auto-Login", message="Logged into Tk-gjestenett!", timeout=5)
    except Exception:
        print("[INFO] Desktop notification unavailable.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
