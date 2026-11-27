from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import NoSuchElementException, TimeoutException
from urllib.parse import urlparse
from pathlib import Path
import subprocess
import shutil
import os
import threading
import argparse
import queue
import time
import sys


# Persistent Firefox profile, isolated from the user's own Firefox profile.
# It keeps the Cloudflare clearance cookie between runs.
PROFILE_DIR = Path(__file__).resolve().parent / "firefox_profile"
DEFAULT_DOWNLOAD_DIR = Path.cwd() / "download"
SETUP_URL = "https://www.hltv.org/stats"

MATCH_ROWS = ".group-1.first, .group-2.first"
PAGE_TIMEOUT = 15  # seconds to wait for a page element before giving up
STATS_PAGE_TIMEOUT = 30  # stats pages can be slow, or show a short automatic Cloudflare check
PAGE_DELAY = 3  # seconds between page loads; loading pages too fast makes Cloudflare check again
DOWNLOAD_START_TIMEOUT = 30  # seconds to wait for a download to start
DOWNLOAD_STALL_TIMEOUT = 60  # seconds without progress before a download counts as stuck

# Shown by both the CLI and the GUI before the setup opens Firefox
SETUP_STEPS = (
    "A Firefox window will open on HLTV:\n"
    "  1. Pass the Cloudflare check (if it shows up).\n"
    "  2. Accept or reject the cookies (if the pop-up shows up).\n"
    "  3. Close the Firefox window.\n"
    "You don't need to log in to HLTV, the script doesn't use an account."
)


class CloudflareError(RuntimeError):
    """The page didn't load, most likely because the Cloudflare pass expired."""


class StoppedError(RuntimeError):
    """The user asked to stop."""


# ---------------------------------------------------------------------------
# Shared logic (used by both the CLI and the GUI)
# ---------------------------------------------------------------------------


def profile_exists() -> bool:
    """Returns True if the setup has been run at least once."""
    return PROFILE_DIR.is_dir() and any(PROFILE_DIR.iterdir())


firefox_path_override = None  # set from the --firefox option


def find_firefox() -> str:
    """
    Returns the path of the Firefox program. Looks at the --firefox option, the PATH,
    the Windows registry and the usual install folders on Windows and macOS.
    """
    if firefox_path_override:
        if Path(firefox_path_override).is_file():
            return str(firefox_path_override)
        raise RuntimeError(f"Firefox wasn't found at: {firefox_path_override}")

    found = shutil.which("firefox")
    if found:
        return found

    candidates = []
    if sys.platform == "win32":
        candidates += windows_registry_firefox()
        for folder in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            if os.environ.get(folder):
                candidates.append(Path(os.environ[folder]) / "Mozilla Firefox" / "firefox.exe")
    elif sys.platform == "darwin":
        candidates.append(Path("/Applications/Firefox.app/Contents/MacOS/firefox"))
        candidates.append(Path.home() / "Applications/Firefox.app/Contents/MacOS/firefox")

    for candidate in candidates:
        if Path(candidate).is_file():
            return str(candidate)

    raise RuntimeError(
        "Firefox wasn't found. Install Firefox, or tell the script where it is with "
        '--firefox "C:\\path\\to\\firefox.exe"'
    )


def windows_registry_firefox() -> list:
    """Firefox paths registered by the Windows installer (system-wide or per-user installs)."""
    import winreg

    paths = []
    key_name = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\firefox.exe"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, key_name) as key:
                paths.append(Path(winreg.QueryValue(key, None).strip('"')))
        except OSError:
            pass
    return paths


def open_setup_browser():
    """
    Opens a normal (non-automated) Firefox with the script's profile so the user can
    pass the Cloudflare check. Cloudflare rejects the check inside a Selenium-controlled
    browser, but accepts the cookie earned here on later automated runs.
    Blocks until the Firefox window is closed.
    """
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    command = [find_firefox(), "-no-remote", "-profile", str(PROFILE_DIR)]
    if sys.platform == "win32":
        # On Windows firefox.exe starts the browser in another process and exits right away;
        # this makes it wait until the browser window is closed
        command.append("-wait-for-browser")
    subprocess.run(command + [SETUP_URL])


def firefox_driver(download_folder: Path, headless=True):
    """
    Returns a driver for an automated Firefox browser being controlled by Selenium.

    :param download_folder: The folder where files will be downloaded to.
    :param headless: If True, the browser window isn't shown.
    """
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    options = webdriver.FirefoxOptions()

    # Use the same Firefox as the setup, so the profile always matches the Firefox version
    options.binary_location = find_firefox()

    # Use the persistent profile in place (not a temp copy) so cookies are kept
    options.add_argument("-profile")
    options.add_argument(str(PROFILE_DIR))

    if headless:
        options.add_argument("-headless")

    options.set_preference("browser.download.folderList", 2)
    options.set_preference("browser.download.dir", str(download_folder))
    options.set_preference("browser.download.useDownloadDir", True)
    options.set_preference(
        "browser.helperApps.neverAsk.saveToDisk",
        "application/x-rar-compressed,application/vnd.rar,application/x-rar,application/octet-stream",
    )

    return webdriver.Firefox(options=options)


def is_valid_url(url: str) -> bool:
    """
    Checks if a string is a valid HLTV stats matches page URL,
    e.g. https://www.hltv.org/stats/players/matches/11816/ropz
    """
    parsed = urlparse(url.strip())
    return (
        parsed.scheme == "https"
        and parsed.netloc in ("www.hltv.org", "hltv.org")
        and parsed.path.startswith("/stats/")
        and "matches" in parsed.path
    )


def get_matches(stat_page_link: str, driver, should_stop=lambda: False) -> list:
    """
    Returns the match page links listed on a stats page (all of its pages).

    :param stat_page_link: Stats page URL.
    :param driver: Selenium driver to use.
    :param should_stop: Function that returns True when the user wants to stop.
    """
    driver.get(stat_page_link.strip())
    wait_for_match_rows(driver)

    match_page_links = []
    while True:
        if should_stop():
            raise StoppedError("Stopped")

        # Each match starts with a ".first" row; rows come back in page order
        for row in driver.find_elements(By.CSS_SELECTOR, MATCH_ROWS):
            try:
                href = row.find_element(By.TAG_NAME, "a").get_attribute("href")
            except NoSuchElementException:
                continue
            if href:
                match_page_links.append(href.split("?")[0])

        # Go to the next page if there is one
        try:
            next_href = driver.find_element(By.CSS_SELECTOR, ".pagination-next").get_attribute("href")
        except NoSuchElementException:
            break
        if not next_href:
            break

        time.sleep(PAGE_DELAY)
        driver.get(next_href)
        wait_for_match_rows(driver)

    # Remove duplicates, keeping the order
    return list(dict.fromkeys(match_page_links))


def wait_for_match_rows(driver):
    try:
        WebDriverWait(driver, STATS_PAGE_TIMEOUT).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, MATCH_ROWS))
        )
    except TimeoutException:
        if is_cloudflare_page(driver):
            raise CloudflareError(
                "Cloudflare is checking the browser again (the pass expired, or too many "
                "pages were loaded in a short time). Run the setup again, then retry."
            )
        raise CloudflareError(
            "Couldn't load the stats page. It may have no matches, or the Cloudflare pass "
            "may have expired (run the setup again)."
        )


def is_cloudflare_page(driver) -> bool:
    """True if the browser is showing Cloudflare's "Just a moment..." check page."""
    return "just a moment" in driver.title.lower()


def download_all_demos(match_page_links, driver, download_folder: Path, on_status, should_stop=lambda: False) -> list:
    """
    Goes through all the match pages and downloads all the demos.

    :param on_status: Function called as on_status(index, status, detail) for every status change.
                      status is one of "downloading", "completed", "failed".
    :param should_stop: Function that returns True when the user wants to stop.
    :return: The links that failed.
    """
    rename_part_files(download_folder)

    failed_links = []
    for index, link in enumerate(match_page_links):
        if should_stop():
            break
        if index > 0:
            time.sleep(PAGE_DELAY)
        on_status(index, "downloading", "")
        try:
            download_demo(link, driver, download_folder, should_stop)
            on_status(index, "completed", "")
        except StoppedError:
            on_status(index, "failed", "Stopped")
            failed_links.append(link)
            break
        except CloudflareError as e:
            # Every following demo would fail too, so stop here
            on_status(index, "failed", str(e))
            failed_links.extend(match_page_links[index:])
            break
        except Exception as e:
            on_status(index, "failed", str(e) or type(e).__name__)
            failed_links.append(link)

    return failed_links


def download_demo(match_page_url: str, driver, download_folder: Path, should_stop=lambda: False):
    """
    Downloads the demo of a match and waits until the download finishes.
    Raises an exception if it fails.
    """
    driver.get(match_page_url)

    try:
        WebDriverWait(driver, PAGE_TIMEOUT).until(
            EC.element_to_be_clickable((By.PARTIAL_LINK_TEXT, "More info on match page"))
        ).click()
    except TimeoutException:
        if is_cloudflare_page(driver):
            raise CloudflareError("Cloudflare is checking the browser again. Run the setup again, then retry.")
        raise RuntimeError("Couldn't open the match page")

    files_before = set(download_folder.iterdir())

    try:
        WebDriverWait(driver, PAGE_TIMEOUT).until(
            EC.element_to_be_clickable((By.PARTIAL_LINK_TEXT, "Demo download"))
        ).click()
    except TimeoutException:
        raise RuntimeError("Demo isn't available")

    wait_for_download(download_folder, files_before, should_stop)


def wait_for_download(folder: Path, files_before: set, should_stop=lambda: False) -> Path:
    """
    Waits until a new file in the folder has finished downloading.

    Firefox creates an empty placeholder file plus a ".part" file while downloading;
    the download is finished when the ".part" file is gone and the new file has data.

    :return: The path of the downloaded file.
    """
    start = time.time()
    last_size = -1
    last_progress = time.time()

    while True:
        if should_stop():
            raise StoppedError("Stopped")

        new_files = set(folder.iterdir()) - files_before
        parts = [f for f in new_files if f.suffix == ".part"]
        finished = [f for f in new_files if f.suffix != ".part" and size_of(f) > 0]

        if parts:
            size = sum(size_of(p) for p in parts)
            if size != last_size:
                last_size = size
                last_progress = time.time()
            elif time.time() - last_progress > DOWNLOAD_STALL_TIMEOUT:
                raise RuntimeError("Download stuck without progress")
        elif finished:
            return max(finished, key=size_of)
        elif time.time() - start > DOWNLOAD_START_TIMEOUT:
            raise RuntimeError("Download didn't start")

        time.sleep(1)


def size_of(path: Path) -> int:
    """Size of a file, or 0 if it disappeared (e.g. a .part file that just finished)."""
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def rename_part_files(folder: Path):
    """Renames .part files left over from earlier runs, so they aren't mistaken for new downloads."""
    for file in folder.glob("*.part"):
        target = file.with_suffix(".part.old")
        index = 1
        while target.exists():
            target = file.with_suffix(f".part.old{index}")
            index += 1
        print(f"Renaming {file.name} -> {target.name}")
        file.rename(target)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def run_cli(args):
    print("*** HLTV DEMO DOWNLOADER ***")

    if args.setup or not profile_exists():
        if not profile_exists():
            print("\nFirst run: the browser profile needs to be set up.")
        cli_setup()

    stat_page_link = args.url  # only used for the first download
    while True:
        stat_page_link = ask_stat_page_link(stat_page_link)
        cli_download(stat_page_link, args)
        stat_page_link = None

        print()
        if not ask_yes_no("Do you want to download from another link? (y/n): "):
            print("Closing.")
            return


def ask_stat_page_link(stat_page_link=None) -> str:
    """Keeps asking until the user enters a valid stats page link."""
    while not stat_page_link or not is_valid_url(stat_page_link):
        if stat_page_link:
            print("[ERROR] Incorrect link format. Example: https://www.hltv.org/stats/players/matches/11816/ropz")
        stat_page_link = input("Enter the stats page link: ").strip()
    return stat_page_link


def cli_download(stat_page_link: str, args):
    """Downloads all the demos from one stats page link, offering the setup if Cloudflare blocks it."""
    while True:
        driver = firefox_driver(args.output, headless=not args.show_browser)
        try:
            print("Fetching match pages...")
            match_page_links = get_matches(stat_page_link, driver)

            for link in match_page_links:
                print(link)
            print(f"Found {len(match_page_links)} demos.")

            def print_status(index, status, detail):
                if status == "downloading":
                    print(f"\n*** ({index + 1}/{len(match_page_links)}) Demo download ***")
                    print(f"Link: {match_page_links[index]}")
                    print("Downloading...")
                elif status == "completed":
                    print("*** Download completed ***")
                else:
                    print(f"[ERROR]: {detail}")

            failed_links = download_all_demos(match_page_links, driver, args.output, print_status)
            print_summary(len(match_page_links), failed_links)
            return
        except CloudflareError as e:
            print(f"[ERROR]: {e}")
            if not ask_yes_no("Run the setup now and try again? (y/n): "):
                return
        finally:
            driver.quit()

        # The browser must be closed before the setup can use the same profile
        cli_setup()


def cli_setup():
    print("\n*** SETUP ***")
    print(SETUP_STEPS)
    input("Press Enter to open Firefox...")
    open_setup_browser()
    print("*** SETUP COMPLETED ***\n")


def ask_yes_no(question: str) -> bool:
    while True:
        answer = input(question).strip().lower()
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print("Invalid input.")


def print_summary(total: int, failed_links: list):
    success_count = total - len(failed_links)
    print(f"\n*** Finished: {success_count} of {total} demos downloaded successfully ***")
    if failed_links:
        print("URL of failed links:")
        for i, link in enumerate(failed_links, start=1):
            print(f"{i}: {link}")


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------


def run_gui(args):
    try:
        import tkinter as tk
        from tkinter import ttk, messagebox
    except ImportError:
        print("[ERROR] The GUI needs tkinter, which isn't installed.")
        print("On Debian/Ubuntu: sudo apt install python3-tk   (or use --cli)")
        sys.exit(1)

    class App:
        def __init__(self, root):
            self.root = root
            self.events = queue.Queue()  # worker thread -> GUI messages
            self.stop_event = threading.Event()
            self.worker = None
            self.closing = False

            root.title("HLTV Demo Downloader")
            root.geometry("820x520")
            root.minsize(560, 320)

            # Link input and buttons
            top = ttk.Frame(root, padding=10)
            top.pack(fill="x")
            ttk.Label(top, text="Stats page link:").pack(side="left")
            self.url_var = tk.StringVar(value=args.url or "")
            self.url_entry = ttk.Entry(top, textvariable=self.url_var)
            self.url_entry.pack(side="left", fill="x", expand=True, padx=(6, 6))
            self.url_entry.bind("<Return>", lambda e: self.start())
            self.start_button = ttk.Button(top, text="Start", command=self.start)
            self.start_button.pack(side="left")
            self.stop_button = ttk.Button(top, text="Stop", command=self.stop, state="disabled")
            self.stop_button.pack(side="left", padx=(6, 0))
            self.setup_button = ttk.Button(top, text="Setup", command=self.setup)
            self.setup_button.pack(side="left", padx=(6, 0))

            # Table of demos
            table_frame = ttk.Frame(root, padding=(10, 0))
            table_frame.pack(fill="both", expand=True)
            self.table = ttk.Treeview(table_frame, columns=("n", "link", "status"), show="headings")
            self.table.heading("n", text="#")
            self.table.heading("link", text="Match")
            self.table.heading("status", text="Status")
            self.table.column("n", width=50, stretch=False, anchor="e")
            self.table.column("link", width=480)
            self.table.column("status", width=220, stretch=False)
            self.table.tag_configure("downloading", foreground="#1565c0")
            self.table.tag_configure("completed", foreground="#2e7d32")
            self.table.tag_configure("failed", foreground="#c62828")
            scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self.table.yview)
            self.table.configure(yscrollcommand=scrollbar.set)
            self.table.pack(side="left", fill="both", expand=True)
            scrollbar.pack(side="right", fill="y")

            # Progress and status line
            bottom = ttk.Frame(root, padding=10)
            bottom.pack(fill="x")
            self.progress = ttk.Progressbar(bottom, mode="determinate")
            self.progress.pack(fill="x")
            self.status_var = tk.StringVar(value=f"Demos are saved to: {args.output}")
            ttk.Label(bottom, textvariable=self.status_var).pack(anchor="w", pady=(6, 0))

            root.protocol("WM_DELETE_WINDOW", self.on_close)
            root.after(100, self.process_events)

            if not profile_exists():
                root.after(300, self.first_run_setup)

        # --- Buttons -------------------------------------------------------

        def start(self):
            if self.busy():
                return
            url = self.url_var.get().strip()
            if not is_valid_url(url):
                messagebox.showerror(
                    "Invalid link",
                    "Enter an HLTV stats matches page, for example:\n"
                    "https://www.hltv.org/stats/players/matches/11816/ropz",
                )
                return

            self.table.delete(*self.table.get_children())
            self.progress.configure(value=0, maximum=1)
            self.stop_event.clear()
            self.set_running(True)
            self.status_var.set("Fetching match pages...")
            self.worker = threading.Thread(target=self.download_worker, args=(url,), daemon=True)
            self.worker.start()

        def stop(self):
            self.stop_event.set()
            self.stop_button.configure(state="disabled")
            self.status_var.set("Stopping...")

        def setup(self):
            if self.busy():
                return
            if not messagebox.askokcancel("Setup", SETUP_STEPS):
                return
            self.set_running(True, setup=True)
            self.status_var.set("Setup: waiting for the Firefox window to be closed...")
            self.worker = threading.Thread(target=self.setup_worker, daemon=True)
            self.worker.start()

        def first_run_setup(self):
            if messagebox.askyesno(
                "First run",
                "The browser profile needs to be set up before downloading.\nRun the setup now?",
            ):
                self.setup()

        def on_close(self):
            if not self.busy():
                self.root.destroy()
                return
            # Let the worker close Firefox cleanly before exiting
            self.closing = True
            self.stop()

        # --- Background work (runs in a thread, talks to the GUI via the queue) ---

        def download_worker(self, url):
            driver = None
            try:
                driver = firefox_driver(args.output, headless=not args.show_browser)
                links = get_matches(url, driver, self.stop_event.is_set)
                self.events.put(("links", links))
                failed = download_all_demos(
                    links,
                    driver,
                    args.output,
                    lambda i, status, detail: self.events.put(("status", i, status, detail)),
                    self.stop_event.is_set,
                )
                self.events.put(("done", len(links), len(failed)))
            except StoppedError:
                self.events.put(("message", "Stopped."))
            except CloudflareError as e:
                self.events.put(("cloudflare", str(e)))
            except Exception as e:
                self.events.put(("error", str(e) or type(e).__name__))
            finally:
                if driver:
                    driver.quit()
                self.events.put(("finished",))

        def setup_worker(self):
            try:
                open_setup_browser()
                self.events.put(("message", "Setup completed."))
            except Exception as e:
                self.events.put(("error", str(e)))
            finally:
                self.events.put(("finished",))

        # --- Handle messages from the worker (runs in the GUI thread) ---------

        def process_events(self):
            try:
                while True:
                    self.handle_event(*self.events.get_nowait())
            except queue.Empty:
                pass
            self.root.after(100, self.process_events)

        def handle_event(self, kind, *data):
            if kind == "links":
                (links,) = data
                for i, link in enumerate(links):
                    self.table.insert("", "end", iid=str(i), values=(i + 1, link, "Pending"))
                self.progress.configure(maximum=max(len(links), 1))
                self.status_var.set(f"Found {len(links)} demos.")
            elif kind == "status":
                index, status, detail = data
                text = status.capitalize() + (f": {detail}" if detail else "")
                values = self.table.item(str(index), "values")
                self.table.item(str(index), values=(values[0], values[1], text), tags=(status,))
                if status == "downloading":
                    self.table.see(str(index))
                    self.status_var.set(f"Downloading demo {index + 1} of {len(self.table.get_children())}...")
                else:
                    # step() wraps around to 0 at the maximum, so set the value directly
                    self.progress.configure(value=self.progress["value"] + 1)
            elif kind == "done":
                total, failed = data
                self.status_var.set(
                    f"Finished: {total - failed} of {total} demos downloaded successfully. Saved to: {args.output}"
                )
            elif kind == "message":
                self.status_var.set(data[0])
            elif kind == "error":
                self.status_var.set(f"Error: {data[0]}")
                if not self.closing:
                    messagebox.showerror("Error", data[0])
            elif kind == "cloudflare":
                self.status_var.set(data[0])
                if not self.closing:
                    self.root.after(100, self.offer_setup_after_cloudflare, data[0])
            elif kind == "finished":
                self.set_running(False)
                if self.closing:
                    self.root.destroy()

        def offer_setup_after_cloudflare(self, message):
            if messagebox.askyesno("Couldn't load the page", message + "\n\nRun the setup now?"):
                self.setup()

        # --- Helpers ----------------------------------------------------------

        def busy(self):
            return self.worker is not None and self.worker.is_alive()

        def set_running(self, running, setup=False):
            state = "disabled" if running else "normal"
            self.start_button.configure(state=state)
            self.setup_button.configure(state=state)
            self.url_entry.configure(state=state)
            self.stop_button.configure(state="normal" if running and not setup else "disabled")

    root = tk.Tk()
    App(root)
    root.mainloop()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def parse_args():
    parser = argparse.ArgumentParser(description="Downloads HLTV demos in bulk from a stats matches page.")
    parser.add_argument("url", nargs="?", help="HLTV stats matches page link")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cli", action="store_true", help="use the command line version")
    mode.add_argument("--gui", action="store_true", help="use the window (GUI) version")
    parser.add_argument("--setup", action="store_true", help="open Firefox to pass the Cloudflare check again")
    parser.add_argument("--output", type=Path, default=DEFAULT_DOWNLOAD_DIR, help="folder to save the demos to (default: ./download)")
    parser.add_argument("--firefox", type=Path, help="path to the Firefox program, if it isn't found automatically")
    parser.add_argument("--show-browser", action="store_true", help="show the automated Firefox window (useful for debugging)")
    return parser.parse_args()


def ask_mode() -> str:
    # No terminal to ask in (e.g. the script was double-clicked): use the GUI
    if not sys.stdin or not sys.stdin.isatty():
        return "gui"
    print("HLTV Demo Downloader - which version do you want to use?")
    print("1) CLI (command line)")
    print("2) GUI (window)")
    while True:
        answer = input("Choose a version (1/2): ").strip().lower()
        if answer in ("1", "cli"):
            return "cli"
        if answer in ("2", "gui"):
            return "gui"
        print("Invalid input.")


def main():
    args = parse_args()
    args.output = args.output.expanduser().resolve()  # Firefox needs an absolute path
    args.output.mkdir(parents=True, exist_ok=True)

    global firefox_path_override
    firefox_path_override = args.firefox
    try:
        print(f"Using Firefox: {find_firefox()}")
    except RuntimeError as e:
        print(f"[ERROR] {e}")
        pause_before_closing()
        sys.exit(1)

    if args.cli or args.url:
        mode = "cli"
    elif args.gui:
        mode = "gui"
    elif args.setup:
        mode = "cli"
    else:
        mode = ask_mode()

    try:
        if mode == "cli":
            run_cli(args)
        else:
            run_gui(args)
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.")
    except Exception as e:
        print(f"[ERROR] {e}")
        pause_before_closing()
        raise


def pause_before_closing():
    """On Windows a double-clicked script's window closes immediately, so let the user read the error."""
    if sys.platform == "win32" and sys.stdin and sys.stdin.isatty():
        input("Press Enter to close...")


if __name__ == "__main__":
    main()
