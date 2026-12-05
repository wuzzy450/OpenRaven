# Polymega GC01 light gun: Open Raven on SteamOS

Play Open Raven with the Polymega GC01 light gun on SteamOS: a Steam Deck in its dock
on a TV, or a Steam Machine. Plug the gun in and start the game from Steam as usual.
The launcher finds the gun, runs the calibration, and the gun plays player 1. Without
the gun the game starts exactly as before.

| | |
|---|---|
| Tested (2026-12-05) | Steam Deck OLED docked to a 4K TV, SteamOS, Desktop Mode, started from a terminal and from Steam: gun found, calibration (9 targets), driver, white frame drawn by the game, aim (reported accurate), trigger, reload, grenade, start, coin. Player 2 joining through a used gamepad (virtual test pad). Game without the gun unchanged |
| Gaming Mode (2026-12-05) | **All checks pass** with the serial port fix: calibration on the TV, the gun as player 1 (aim, trigger, join), a real Steam Controller (2nd gen) as player 2 with gyro aiming, and a fresh handheld start without the gun (Deck controls and gyro on player 1). See *Tested setup* below |
| Not yet tested | A Steam Machine |
| Players | The gun is player 1. Gamepads start at player 2 |

## How it works on SteamOS

The Windows add-on draws the white frame as an always-on-top window and moves the
system mouse pointer. Neither works well in Gaming Mode. Gamescope shows only the game's
own windows, and the mouse is needed for a second player. On SteamOS, two small changes to
Open Raven take their place:

- **The game draws the frame itself** (`RAVEN_GUN_BORDER`, or F1 > Input > *Light gun
  border*): a white frame, 3.5% of the picture's short side, with a 3% black gap inside it.
  These are the settings proven with the gun on Windows.
- **The driver talks straight to the game** through a small "gun feed" file on a RAM disk
  (`/run/user/<uid>/openraven-gunfeed`, `RIO2PAD_GUNFEED`). The gun gets its own player,
  and the system pointer is never touched.
- While the gun is live, **the mouse aims for the player whose gamepad was used last**
  (player 2 until then). A Steam Controller or the Deck itself, with its gyro set to *mouse*
  in Steam Input, can therefore aim player 2 while the gun plays player 1.
- With a Deck docked, its own controls are gamepad 1. A gamepad that is **used** takes over
  the lowest player slot whose pad has not been used, so a Steam Controller becomes player 2
  as soon as you press a button on it.

`start_linux.sh` hands over to `gc01-openraven.sh`, which runs these steps:

1. `detect`: is the gun plugged in (camera `16d0:1097`, serial `0403:6015`), can the user
   open its serial port and camera, and does the Python environment work? It takes well
   under a second and does nothing when the gun is not plugged in.
2. Calibration: the driver's full-screen calibration screen. Sweep the gun across the
   screen, then shoot 9 targets (about a minute). In Gaming Mode the screen is labelled
   with the game's Steam app id (`steam_window.py`) so Gamescope shows it. After 180 s
   without a result the last calibration is used.
3. The driver starts (`gundriver.py --feed ... --no-overlay`), then the game starts with
   `RIO2PAD_GUNFEED`, `RAVEN_GUN_BORDER`, `RIO2PAD_PADSTART=2` and `RIO2PAD_PLAYERS=2`.
4. When the game ends, the driver is stopped.

If anything fails (no calibration, the driver doesn't start, a broken Python environment),
the game starts **without** the gun, exactly as it would with the gun unplugged. The reason
is written to `../logs/steamos.log`.

## One-time set-up (per machine)

In Desktop Mode, in Konsole, from the Open Raven folder:

```bash
bash lightgun/polymega-gc01/steamos/setup-steamos.sh
```

- It makes `lightgun/polymega-gc01/.venv` with numpy 2.4.4 and OpenCV 4.13.0, the versions
  the driver was tested with (about 280 MB, needs internet). The environment sits next to
  the game, so it travels with the SD card. If it was made on a machine with a different
  Python version, the script makes it again.
- It installs `70-pmgun-lightgun.rules` into `/etc/udev/rules.d/`, which needs `sudo`. On a
  Deck, set a password first with `passwd`. The rule lets the user open the gun's serial port
  and sets a 1 ms latency timer. It belongs to the machine, so run the script again on a new
  Steam Machine. (On the test Deck, SteamOS already gave the user access to the port and set
  the 1 ms timer without the rule.)

Check:

```bash
bash lightgun/polymega-gc01/steamos/gc01-openraven.sh check
```

You want `ready: yes`.

## Playing

- **Gaming Mode:** plug the gun into the dock, then start Halo: Fireteam Raven from Steam.
  Calibrate, then press side button 3 (start) to join.
- **Desktop Mode / other Linux:** `start_linux.sh` does the same; the game uses its
  `graphics.ini` resolution. Keep the picture large on the screen: the gun's camera must see
  the whole frame.
- Calibration is per gun and screen. It runs at every start by default: set
  `calibrate=if-needed` in `gc01.conf` to reuse the last one.
- `OPENRAVEN_GC01=0` starts the game without the gun even when it is plugged in.

| Gun | In the game |
|---|---|
| Trigger | Fire |
| Trigger aimed off the screen | Reload |
| Side button 1 | Reload |
| Side button 2 | Grenade |
| Side button 3 | Start / join |
| Side button 4 | Coin |
| Side buttons 3 + 4 held 1.5 s | Pause / resume the driver |

The stick has no use in the game here.

**Player 2:** press a button on the second controller to claim player 2, then press Start to
join. With the game's Steam Input layout (gyro → mouse, as set up on the Deck), the gyro
aims player 2. In Desktop Mode, a game started from a terminal gets Steam's *desktop*
controller layout, so the controller sends keyboard and mouse there, not gamepad buttons.

## Tested setup: Steam Deck in Gaming Mode, step by step

This is the exact setup that passed every check on 2026-12-05. Follow it to get the same result.

**Hardware and software**

- Steam Deck OLED, SteamOS, in its dock, HDMI to a TV.
- One Polymega GC01 light gun (camera and serial cable) plugged into the dock's USB ports.
- A Steam Controller (2nd generation) for player 2, paired with the Deck.
- Open Raven v1.1.4 with the two patched libraries (`rio2pad.so`, `ravengfx.so`), added to Steam
  as a non-Steam game whose launch option calls Open Raven's launcher with `%command%`.
- The one-time set-up above, done once in Desktop Mode (`check` says `ready: yes`).

**Steam Input layout for the game** (same for the Deck's own controls and the Steam Controller):
a gamepad layout with the **gyro set to mouse** (the layout already used on the Deck). The game sees
the buttons as a gamepad and the gyro as the mouse. While the gun is live the game sends the mouse
to the player whose gamepad was used last, so the gyro aims player 2, not the gun's player.

**Two players: the gun and a Steam Controller**

1. Switch to Gaming Mode with the gun plugged in. Start Halo: Fireteam Raven from Steam.
2. The calibration screen appears on the TV. Sweep the gun across the screen, then shoot the 9
   targets (about 40 seconds). The game then starts with the white frame around the picture.
3. Press side button 3 on the gun: the gun joins as **player 1**. Trigger fires; aim off the
   screen and pull the trigger to reload.
4. Press any button on the Steam Controller: it takes **player 2** (`last_play.log` shows
   `light gun: ... is now player 2`). Press Start on it to join. Move the controller to aim
   with its gyro.

**One player, handheld, no gun**

1. Unplug the gun (or undock). Start the game from Steam as usual.
2. No calibration and no frame: the launcher sees no gun and starts the game exactly as before,
   at 1280x800 and 60 fps. The Deck's own controls are **player 1** and its gyro aims.

**Results on 2026-12-05**

| Check | Result |
|---|---|
| Calibration in Gaming Mode | Pass: screen shown on the TV, 9 targets in 36 s, fit error mean 21 px, worst 35 px (1280 px wide picture) |
| Gun as player 1 | Pass: joined with side button 3, aim and trigger in the game, camera 60 fps, lock mostly 100%, no serial errors (the port lock fix holds) |
| Steam Controller (2nd gen) as player 2 | Pass: took player 2 on its first button press, joined with Start, gyro aiming |
| Fresh handheld start without the gun | Pass: player 1 on the Deck's controls with gyro aiming, 1280x800, 60 fps |

About resolution and frame rate: in this run, with a Steam Deck docked to a 4K TV, Gamescope gave
the game 1280x720 at a steady 30 fps, and it played fine. That is what this one combination of
Deck and TV produced, **not a limit of SteamOS or of the gun**. Other machines (a Steam Machine,
for example), other TVs and other display settings can give a higher resolution or frame rate and
are worth experimenting with: the external display's resolution and refresh rate in Gaming Mode,
Steam's frame limiter, and `resolution` / `max_width` in `gc01.conf`. In handheld the Deck runs the
game at 1280x800 and 60 fps.

## Settings: `gc01.conf`

| Key | Default | |
|---|---|---|
| `calibrate` | `always` | `always`, `if-needed` or `never` |
| `calibration_timeout` | `180` | seconds before the last calibration is used instead |
| `border`, `gap` | `0.035`, `0.03` | frame and black gap. Change only one thing at a time |
| `resolution`, `max_width` | `screen`, `1920` | Gaming Mode: the game runs at the display's shape, at most 1920 pixels wide (a 4K TV gives 1920x1080), so the frame sits on the screen's edge as in calibration. Or `WxH` |
| `players` | `2` | the 2-player cabinet |
| `gun_player` | `1` | |

## Logs and trouble

`lightgun/polymega-gc01/logs/` holds `steamos.log` (each decision), `calibration.log`
(includes the fit error) and `driver.log` (lock %, aim and camera fps every 2 s). The game's
own log, `openraven/run_logs/last_play.log`, shows `light gun live`, `gun buttons ...` and
which pad is which player.

| Symptom | Look at |
|---|---|
| Game starts without the gun | `steamos.log`: the reason is in the `detect:` line |
| No calibration screen in Gaming Mode | `calibration.log`: `STEAM_GAME=... on window` must appear |
| Aim offset | Calibrate again from where you will play; stand far enough back that the whole frame stays in the camera's view |
| Gaming Mode: calibration works, but no aim or buttons in the game | `driver.log`: `gun serial: [Errno 5] Input/output error`. Another program (Wine/Proton's COM port scan, e.g. a Proton app starting with Gaming Mode) opened the gun's port and hung it up when it exited. The driver now opens the port for itself only and reopens it if it fails anyway (`(reopened Nx)` in `driver.log`) |
| Player 2 does not join | `last_play.log`: `light gun: ... is now player 2` after pressing a button on that pad |

The camera runs at 60 fps on SteamOS. (The first Desktop test ran at 30 fps: the driver asked
for a single capture buffer, which halves the rate on Linux. It now asks for two.) The feed can drop for a moment while the game loads
(`light gun feed stopped` followed by `live` again), which has no effect on play.

## Files

| File | |
|---|---|
| `gc01-openraven.sh` | detect / check / play, called by Open Raven's launchers |
| `gc01.conf` | settings |
| `setup-steamos.sh` | one-time set-up: Python environment + udev rule |
| `70-pmgun-lightgun.rules` | udev rule (serial port, latency, camera; no `/dev/uinput`) |
| `steam_window.py` | labels the calibration window for Gamescope |
| `feed_test.py` | a simulated gun for testing the game side without a gun (`GC01_TEST=sim`) |
| `../pmgun/feedout.py` | the driver's gun feed output (`gundriver.py --feed`) |
| `../profiles/openraven-steamos.json` | buttons for the feed |
