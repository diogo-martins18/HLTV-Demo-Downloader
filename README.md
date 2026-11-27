# **HLTV Demo Downloader**

Tool that downloads HLTV demos in bulk.  


It works as a command line tool (CLI):
![CLI](screenshots/cli.png)

Or with a simple window (GUI):
![GUI](screenshots/gui.png)


It works with stats pages that have "stats" and "matches" in the URL, for example [this player page](https://www.hltv.org/stats/players/matches/11816/ropz) or [this team page](https://www.hltv.org/stats/teams/matches/9565/vitality).

Pages with "results" in the URL, for example [this team page](https://www.hltv.org/results?team=9565), are not supported.


## Disclaimer

This project is not affiliated with HLTV. Automated downloading may conflict with HLTV's terms of service. Use it at your own risk and avoid excessive bulk downloads.

The `firefox_profile` folder contains the cookies of that browser profile. Don't share it, and never point the script at your everyday Firefox profile. Deleting the folder is safe: you'll just need to run the setup again.


## Prerequisites

1. Install [Firefox](https://www.firefox.com/). The script finds it automatically in its usual install location.
2. Install [Python 3](https://www.python.org/downloads/). On Windows, the python.org installer already includes everything the GUI needs.
3. Download this project (**Code → Download ZIP** on GitHub, then extract it), open a terminal in its folder and install the requirements:

   Windows:
   ```
   py -m pip install -r requirements.txt
   ```
   Linux / macOS:
   ```
   python3 -m pip install -r requirements.txt
   ```

On Debian/Ubuntu, the GUI also needs tkinter: `sudo apt install python3-tk`

## First-time setup

HLTV is protected by Cloudflare, which blocks browsers controlled by automation. To get around this, the script uses its own Firefox profile, stored in a `firefox_profile` folder next to the script:

1. On the first run, a normal Firefox window opens on HLTV.
2. Pass the Cloudflare check and accept or reject the cookies manually (if they show up).
3. Close the window. The script then reuses that profile when it downloads.

**You don't need to log in to HLTV in this window.** The script doesn't use an account. Logging in would store your HLTV session in the `firefox_profile` folder, so it's safer not to.

This profile is completely separate from your everyday Firefox profile: your cookies, logins and history are never used or changed.

The Cloudflare pass expires after a while (and only works from the same network). When that happens, the script tells you and offers to run the setup again. In the GUI use the **Setup** button, in the CLI use `--setup`.


## Usage

On Windows you can double-click `hltv_demo_downloader.py`, or run it from a terminal:

```
py hltv_demo_downloader.py
```

On Linux / macOS:

```
python3 hltv_demo_downloader.py
```

The script asks whether to use the CLI or the GUI. You can also choose directly (use `py` instead of `python3` on Windows):

```
python3 hltv_demo_downloader.py --gui
```

```
python3 hltv_demo_downloader.py --cli
```

You can pass a link on the command line, but make sure to put it in quotes: links with filters contain `&`, which the terminal would otherwise treat as a special character. Pasting the link when the script asks for it works without quotes.
```
python3 hltv_demo_downloader.py "https://www.hltv.org/stats/players/matches/11816/ropz?csVersion=CS2&startDate=2026-01-01&endDate=2026-12-31&maps=de_ancient"
```



The demos are downloaded to a folder called `download` in the folder the script is run from.

### Options

| Option | Description |
| --- | --- |
| `--cli` / `--gui` | Choose the version without being asked |
| `--setup` | Run the setup again (see [First-time setup](#first-time-setup)) |
| `--output <folder>` | Folder to save the demos to (default: `./download`) |
| `--firefox <path>` | Path to Firefox, if it isn't found automatically (e.g. a portable install or a Firefox fork) |
| `--show-browser` | Show the automated Firefox window, useful for debugging |




