# Polymega GC01 light gun on PC (Windows)

Play OpenRaven with the **Polymega GC01** light gun, the gun that was made for the
Polymega console. Out of the box the GC01 does nothing on a PC: it is not a mouse, and
there is no PC driver for it. This folder holds a small open-source helper (Python, MIT
licence) that reads the gun over USB, moves the mouse pointer to where the gun is
aimed, and turns the trigger and buttons into the mouse buttons and keys OpenRaven
already understands.

Nothing in OpenRaven itself is changed. The game is used in its default
"Mouse aim = screen" mode.

| | |
|---|---|
| Tested with | OpenRaven v1.1.4 on Windows 11, one GC01 gun, a 3440x1440 monitor, Python 3.14 |
| Works | Aim, fire, reload (button or shoot off-screen), grenade, start, coin, F1 menu |
| SteamOS / Linux | See [`steamos/README.md`](steamos/README.md): the game draws the frame and the gun plays its own player. Tested in Desktop Mode on a docked Steam Deck; Gaming Mode not yet |
| Players | One gun, player 1. The mouse can only drive one player |

Contributed by ChaoticSPARTAN1. Not affiliated with or endorsed by Playmaji
(Polymega) or Sinden Technology; the names are used only to say which hardware this
works with. It contains no code, firmware or files from either.

## How it works, in short

The GC01 has a small camera in the barrel and a serial port for its buttons, both
behind one USB cable. Like other camera light guns, it finds the screen by a bright
frame drawn around the picture:

1. The helper draws a white frame over the game window (a click-through window on
   top; the game is not touched).
2. It finds that frame in the gun's camera picture 50 times a second and works out
   where on the screen the barrel points.
3. It moves the Windows mouse pointer there and sends the gun's buttons as mouse
   buttons and keys.

It only reads from the gun and never writes firmware to it. (One optional,
experimental switch, `--exposure`, changes the camera's exposure setting. The scripts
in this folder do not use it.)

## What you need

- A Polymega GC01 light gun and a free USB port. Windows installs the two drivers it
  needs by itself (a standard webcam and an FTDI serial port) the first time you plug
  it in.
- OpenRaven set up and working with the mouse first (`start_windows.bat`).
- Python 3.12 or newer from [python.org](https://www.python.org/downloads/). The
  set-up script offers to install it for you if it is missing.
- An internet connection for the one-time set-up (it downloads NumPy and OpenCV).

## Set-up (once)

1. Plug the gun in.
2. Double-click **`setup_gc01.bat`** in this folder.

It does the following, and tells you what it is doing at each step:

1. Looks for Python. If it is missing and `winget` is available, it asks whether to
   install Python for you. Nothing is installed without a yes.
2. Makes a private Python environment in `.venv` inside this folder and installs
   NumPy and OpenCV into it. Nothing is installed system-wide.
3. Runs the helper's self-test (a simulated gun; nothing is sent to the PC).
4. Checks that the gun's camera and serial port are found.
5. Offers to switch OpenRaven to the 2-player cabinet (`players = 2` in
   `openraven/graphics.ini`). With one gun this is the one to use: the 4-player
   cabinet starts with four player slots and rescales the aim's height in missions.
   You can also set it in the game: F1 > Cabinet > Players.

Set-up can be run again at any time; it skips what is already done.

<details>
<summary>Set-up by hand, if you prefer</summary>

```bat
cd lightgun\polymega-gc01
py -3 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python gundriver.py --profile profiles\openraven.json --selftest
.venv\Scripts\python gundriver.py --check
```

Then add `players = 2` to `openraven\graphics.ini`.
</details>

## Play

Double-click **`play_with_gc01.bat`**. It runs three steps:

1. **Gun check.** Stops with a message if the gun is not found.
2. **Calibration.** A full-screen page with a white frame. Sweep the gun slowly across
   the screen when asked, then shoot the nine targets as they appear (holding the gun
   steady on a target for a second also counts). Esc cancels.
3. **Game.** OpenRaven starts with the white frame around it.

The frame is shown only while the game is the window in front, so it does not sit over
your desktop when you Alt+Tab away. When you close the game, the helper stops by
itself about 12 seconds later. **Ctrl+Alt+Q stops the helper at any time.**

To skip calibration and reuse the last one (same seat, same screen):

```bat
play_with_gc01.bat nocal
```

Calibration belongs to your gun, your screen and where you stand. Redo it when one of
those changes.

## Controls

| Gun | Sends | In the game |
|---|---|---|
| Trigger, aiming at the screen | Left mouse button | Fire |
| Trigger, aiming away from the screen | Right mouse button | Reload |
| Side button 1 | Right mouse button | Reload |
| Side button 2 | Middle mouse button | Grenade |
| Side button 3 | Enter | Start / join / skip cutscene |
| Side button 4 | `5` | Insert coin |
| Stick click | F1 | Settings menu |
| Stick | Arrow keys | Menu navigation |
| Side buttons 3 + 4 held 1.5 s | (helper) | Pause / resume the helper |

Esc and Tab (used only inside the F1 menu) are not on the gun; every control on it is
already in use. While the F1 menu is open, OpenRaven uses the mouse for the menu, so
close it before playing on.

The numbers 1 to 4 are the helper's own names for the side buttons, not labels on the
gun. Press each one once to learn which is which. To change the mapping, edit
`profiles/openraven.json`; it is a short text file.

## Tips

- **Stand far enough back.** The gun's camera has to see the whole white frame. If the
  aim cuts out when you point at the far left or right of a wide screen, step back.
- **The frame and the gap.** The frame covers the outer 3.5% of the picture, with a
  black gap of 3% inside it. The gap keeps the white frame apart from bright parts of
  the picture. A thinner gap (1.2%) was tried and lost tracking in bright missions
  from further back, so 3% is the setting that ships.
- **White only.** A blue frame was tried and the gun's camera could not find it in a
  dark room. White is the only colour that has been proven.
- **Screen glare.** A lamp or window reflected in the screen near the frame can break
  the lock. The helper's console window shows a `lock` percentage once a second: near
  100% is good.
- **Black bars.** If OpenRaven's `resolution` has a different shape than your monitor
  and the picture has black bars, tell the helper the picture's shape so the frame
  sits on the picture: add `--aspect 16:9` to the last line of `play_with_gc01.bat`.
- **Do not run as administrator** unless the game also is. Windows blocks input sent
  from a normal program to an elevated one.

## If something is off

| Symptom | Likely cause |
|---|---|
| "gun camera 'CamE': NOT FOUND" | Gun not plugged in, or another program has the camera open |
| "gun serial port: NOT FOUND" | Windows has not finished installing the FTDI serial driver (it normally arrives by itself through Windows Update), or the port is in use |
| No white frame over the game | The game is not the window in front, or another always-on-top window covers it |
| Aim is right in calibration, shifted in the game | The game picture does not fill the monitor: use `--aspect` (see Tips) |
| Aim does not move in the game | "Mouse aim" in F1 > Audio & Input is not `screen`, or the F1 menu is open |
| Reload on every shot | The lock is being lost (see the `lock` figure): glare, standing too close, or a bright scene |
| Aim worse toward the corners | Recalibrate from where you actually stand; accuracy is best near the middle |
| Four players at the start | Set the 2-player cabinet (set-up step 5) |

For a closer look, start it with `debug`. The helper then saves two camera pictures a
second, the calibration recording and a log in `captures\session_<date>-<time>\`:

```bat
play_with_gc01.bat debug
```

Those pictures show your room. Look at them before sharing them with anyone.

## Removing it

Delete this folder (`lightgun\polymega-gc01`). The Python environment, your
calibration and any saved pictures are all inside it. If set-up installed Python and
you do not want it, remove it under Windows Settings > Apps. To go back to the
4-player cabinet, set Players in F1 > Cabinet.

## What is in this folder

| File | What it is |
|---|---|
| `setup_gc01.bat`, `setup_gc01.ps1` | One-time set-up |
| `play_with_gc01.bat` | Gun check, calibration, then helper + game |
| `gundriver.py` | The helper: frame overlay, tracking, pointer and buttons |
| `demo.py` | The calibration screen (also a small stand-alone demo and target game) |
| `pmgun/` | The code both use: camera, tracker, serial link, overlay, mouse and key output |
| `profiles/openraven.json` | The control mapping and frame settings for OpenRaven |
| `profiles/default.json` | A plain "mouse light gun" mapping for other programs |
| `requirements.txt` | The two Python packages set-up installs |
| `LICENSE` | MIT licence for the files in this folder |

Files made on your PC and never meant for the repository: `.venv/`,
`calibration.json`, `backups/` (earlier calibrations) and `captures/`.

## Licence

The files in this folder are MIT licensed, copyright (c) 2026 ChaoticSPARTAN1; see
`LICENSE`. NumPy (BSD licence) and OpenCV (Apache 2.0 licence) are downloaded from
PyPI by the set-up script and are not included here.
