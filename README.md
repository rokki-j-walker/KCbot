# KCbot — Evolutionary bot for Kingdom: Classic

A bot for **Windows** and **Kingdom: Classic** (Steam 368230). It controls
only the king (A/D, Shift, S), reads the game state through a patched
logger and trains a strategy via evolution: **CEM + Pareto**, with the old
**GA** mode kept.

**Release v0.1c:**
https://github.com/rokki-j-walker/KCbot/releases/tag/v0.1c

---

## Features

### Launcher
- Fluent UI on CustomTkinter, **9 themes** and **RU / EN**.
- New Fluent icon: dark square, golden crown, green accent.
- Window scale: **Auto / 100% / 110% / 125%** (list to the left of the
  language); "Auto" follows the Windows scale; **changing the scale
  restarts the launcher** (§3.3).
- **Fixed-size main window**; resize is only for the console, the help
  window is fixed too.
- The window **remembers its position**; if the monitor was disconnected
  it opens centered on the primary screen instead of off-screen. Same for
  the console and help.
- Compact path row with "folder", "auto-detect" and "patch/rollback" icons.
- **Update button**: checks GitHub Releases, downloads the new installer
  and runs it (SHA256 verified). Statuses ("Checking…", "already up to
  date", "Downloading…") are shown in a **tooltip**, not a modal dialog
  (§1.6, 9.2).
- "Help" and "Update" are icons; the status text goes to the tooltip, not
  on the button (§1.6).
- `Assembly-CSharp.dll` patcher with backup and rollback.
- "Details": total time, generations/bots count and a per-round breakdown
  without duplicating parameters.
- Installer has a dark theme (`WizardStyle=modern dark`).

### Bot
- King control via Win32 `SendInput`; focus is held, on focus loss the bot
  **sleeps**, metrics and timers pause, after 5 minutes focus returns
  automatically.
- **F8** — pause: the game is paused via ESC; resume = focus → ESC → bot.
- Loss detection: the bot ends the episode immediately, evo starts a new
  one.
- Economic bootstrap: the first base and tools are bought before
  recruiting; rewards for workers, archers and buildings are balanced.

### Training
- **CEM** (adaptive search) by default, **GA** is kept and selectable in
  the launcher.
- **Pareto selection**: survival strictly first, then score and economy.
- **1–3 evaluations per genome** (2 balances noise and time).
- Warm start from `data/best_genome.json`; the best genome of the whole
  run is saved.
- History, genomes and detailed logs live in `data/` and `logs/` (runtime,
  not committed).

---

## Installation

### Installer
Download `KCbot-0.1c.exe` from
[Releases](https://github.com/rokki-j-walker/KCbot/releases/tag/v0.1c)
and run it. Installed into the user folder; Python is not required.

> Note: patches are marked with a **letter suffix** (`0.1` → `0.1a` →
> `0.1b` → `0.1c` → `0.2`); the number changes only for major versions.

### Portable version
Download `KCbot-0.1c-portable.zip`, unpack it into any folder and run
`KCbot.exe`.

**Requirements:** Windows 10/11 x64, **Kingdom: Classic** installed
(Steam). The game is not included.

### First run
1. Set the game folder (or press "Auto-detect").
2. Check/apply the game patch — without it the logger does not write
   `kcdbg.txt`. The `KCLog5.dll` logger ships with the app and
   **installs itself** into `Kingdom_Data/Managed` when patching (on a
   clean game install nothing needs to be copied manually).
3. Choose the algorithm, the number of evaluations and the run
   parameters.
4. Press **Start**; the console and "Details" show the progress.

---

## How it works

1. **KCLog5** inside `Assembly-CSharp.dll` writes the game state to
   `kcdbg.txt`: king position, coins, citizens, enemies, buildings.
2. `bot3.py` reads the last line, makes a decision and sends keys to the
   game window.
3. `evo.py` runs episodes, computes fitness from `bounties.txt` and
   updates the genome population.
4. `data/best_genome.json` — the best found set of 31 parameters (purchase
   priorities, unit targets, movement thresholds).
5. `logs/` — detailed bot logs and run history.

---

## Training parameters

| Parameter | Meaning |
|---|---|
| Population | Bots in one generation |
| Rounds | Training generations |
| Episode, sec | Duration of one episode **in game seconds** (any speed) |
| Increment, sec | How many **game** seconds the episode grows each round |
| Speed | 1x / 2x / 3x (4x+ breaks the game) |
| Top | Share of the best selected |
| Algorithm | CEM (adaptive) / GA (classic) |
| Evaluations per genome | 1 / 2 / 3 — less noise, but longer |

The time in "Details" is recalculated for population, rounds, episodes and
the number of evaluations. **`episode` is in game seconds**: real run time
= game seconds ÷ speed, while game restarts are real seconds and are not
divided by speed. So in "Details" **"Real time" depends on 1x/2x/3x** and
**"Game time" is the same at any speed**; both numbers update when the
speed changes.

---

## Building from source

```powershell
py -m pip install -r requirements.txt   # lower bounds (>=)
py -m PyInstaller KCbot.spec --noconfirm --clean
& "C:\Program Files\utils\Inno Setup 7\ISCC.exe" KCbot.iss
Compress-Archive -Path 'dist\KCbot\*' -DestinationPath 'dist\KCbot-0.1c-portable.zip' -CompressionLevel Optimal
```

> T31: for a **reproducible** build (exact versions, including transitive
> `darkdetect`/`packaging`/`pyinstaller-hooks-contrib`) use
> `py -m pip install -r requirements.lock` instead of `requirements.txt`.

Outputs:
- `dist/KCbot/KCbot.exe` — onedir build (Windows x64);
- `Setup/KCbot-0.1c.exe` — Inno Setup 7 installer;
- `dist/KCbot-0.1c-portable.zip` — portable version.

The exe version is set by `KCbot_version.txt` (FileVersion/ProductVersion
= `0.1c`; the numeric `filevers` stays `(0,1,0,0)` — Windows resources
cannot encode a letter).

### Checks
```powershell
py -m pyflakes (Get-ChildItem -Filter *.py).FullName   # all code, §13
py scantest.py
py difftest.py check
py tracktest.py check
py exectest.py check
py paytest.py check
```

---

## Project structure

```
KCbot/
├── bot3.py              # bot: decisions, input, metrics
├── evo.py               # CEM/GA, Pareto, episodes
├── bounties.txt         # rewards and penalties
├── launcher.py          # GUI launcher
├── baseline.py          # baseline save
├── human_trainer.py     # record human actions
├── recorder.py          # record state frames
├── converter.py         # human recording -> genome
├── patcher.py, dotnet.py# patch Assembly-CSharp.dll
├── gamepath.py, kc_common.py
├── restart.py, hold.py, shot.py
├── kcbot.py             # CLI
├── speedtest.py         # game speed measurement
├── uishow.py            # auto UI snapshot for checks
├── difftest.py, tracktest.py, exectest.py, paytest.py, scantest.py
├── tests/ref/           # golden refs for diff tests (in git)
├── locales/             # ru.json, en.json
├── assets/              # icon, styling
├── tools/               # KCLog5.dll + source
├── requirements.txt     # dependencies (+ "Development" section)
├── KCbot.spec           # PyInstaller
├── KCbot.iss            # Inno Setup
├── KCbot_version.txt    # exe version
├── data/                # runtime: genome, history (not committed)
├── saves/               # baseline.dat (not committed)
└── logs/                # run logs (not committed)
```

---

## Documentation and status

- `TODO.md` — development plan.
- Release **v0.1c** is published; a clean-VM check is unavailable in the
  current environment.
- All post-release fixes are in `master`; the `v0.1c` assets were built
  from HEAD (`d39d98a`).

This project is not affiliated with the Kingdom developers and is
distributed as a single-player tool. Use at your own risk.
