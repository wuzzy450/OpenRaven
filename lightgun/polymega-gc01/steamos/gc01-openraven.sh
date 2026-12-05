#!/usr/bin/env bash
# Polymega GC01 light gun for Open Raven on SteamOS (Steam Deck docked, Steam Machine, other Linux).
#
#   gc01-openraven.sh detect                     exit 0 when the gun is plugged in and ready to use
#   gc01-openraven.sh play WxH -- CMD [ARGS...]  calibrate, start the driver, run "CMD ARGS... <res>",
#                                                stop the driver when the game ends. WxH "-" = the game picks
#                                                (graphics.ini resolution); the game command then gets no size
#   gc01-openraven.sh check                      print what is found (for set-up and bug reports)
#
# Open Raven's launchers call "detect" and, when it says yes, "play" with their usual game command
# (openraven/play_halo.sh). Anything that goes wrong on the gun side falls back to starting the game
# exactly as without the gun, so a missing or unready gun never stops the game from starting.
#
# Settings: gc01.conf next to this script. Environment: OPENRAVEN_GC01=0 turns the gun off;
# GC01_TEST=sim plays a simulated gun (steamos/feed_test.py, no gun or calibration needed).
# Log: lightgun/polymega-gc01/logs/steamos.log (and driver.log, calibration.log).
set -u
HERE="$(cd -- "$(dirname -- "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
GUN="$(dirname "$HERE")"
ROOT="$(dirname "$(dirname "$GUN")")"      # the Open Raven folder (lightgun/polymega-gc01/steamos)
PY="$GUN/.venv/bin/python"
LOGDIR="$GUN/logs"
mkdir -p "$LOGDIR" 2>/dev/null || LOGDIR="${XDG_RUNTIME_DIR:-/tmp}"
LOG="$LOGDIR/steamos.log"
log() { printf '%s [gc01] %s\n' "$(date '+%F %T')" "$*" >>"$LOG"; printf '[gc01] %s\n' "$*" >&2; }

conf() {   # conf key default
  local v=""
  [ -f "$HERE/gc01.conf" ] && v=$(sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*\([^#[:space:]]*\).*/\1/p" "$HERE/gc01.conf" | tail -1)
  echo "${v:-$2}"
}

# USB ids: the camera in the barrel and the FTDI serial chip for trigger/buttons/stick.
CAM_ID="16d0:1097"
SER_ID="0403:6015"
usb_present() {   # usb_present vid:pid
  local d
  for d in /sys/bus/usb/devices/*; do
    [ -f "$d/idVendor" ] || continue
    [ "$(cat "$d/idVendor" 2>/dev/null):$(cat "$d/idProduct" 2>/dev/null)" = "$1" ] && return 0
  done
  return 1
}
tty_of() {   # /dev/ttyUSBn of a USB serial device vid:pid
  local t dev
  for t in /sys/class/tty/ttyUSB*; do
    [ -e "$t" ] || continue
    dev=$(readlink -f "$t/device")
    while [ -n "$dev" ] && [ "$dev" != / ]; do
      if [ -f "$dev/idVendor" ]; then
        [ "$(cat "$dev/idVendor"):$(cat "$dev/idProduct")" = "$1" ] && { echo "/dev/$(basename "$t")"; return 0; }
        break
      fi
      dev=$(dirname "$dev")
    done
  done
  return 1
}
video_of() {   # /dev/videoN of the gun camera (capture node, not metadata)
  local v dev
  for v in /sys/class/video4linux/video*; do
    [ -e "$v" ] || continue
    [ "$(cat "$v/index" 2>/dev/null)" = 0 ] || continue
    dev=$(readlink -f "$v/device")
    while [ -n "$dev" ] && [ "$dev" != / ]; do
      if [ -f "$dev/idVendor" ]; then
        [ "$(cat "$dev/idVendor"):$(cat "$dev/idProduct")" = "$CAM_ID" ] && { echo "/dev/$(basename "$v")"; return 0; }
        break
      fi
      dev=$(dirname "$dev")
    done
  done
  return 1
}

# Why the gun can't be used (empty = ready). Fast: no Python start unless the hardware is there.
not_ready() {
  usb_present "$CAM_ID" || { echo "gun not plugged in (no camera $CAM_ID)"; return; }
  usb_present "$SER_ID" || { echo "gun camera found but not its serial port ($SER_ID): unplug and replug the gun"; return; }
  local tty vid
  tty=$(tty_of "$SER_ID") || { echo "serial driver ftdi_sio not loaded for the gun (try: sudo modprobe ftdi_sio)"; return; }
  [ -r "$tty" ] && [ -w "$tty" ] || { echo "no permission for $tty: run steamos/setup-steamos.sh once on this machine (installs a udev rule)"; return; }
  vid=$(video_of) || { echo "gun camera has no /dev/video node yet (uvcvideo)"; return; }
  [ -r "$vid" ] || { echo "no permission for $vid"; return; }
  [ -x "$PY" ] || { echo "no Python environment: run steamos/setup-steamos.sh once (Desktop Mode, internet)"; return; }
  env -u LD_PRELOAD "$PY" -c 'import cv2, numpy' 2>/dev/null || { echo "Python environment broken on this machine (other Python version?): run steamos/setup-steamos.sh again"; return; }
}

cmd_detect() {
  if [ "${OPENRAVEN_GC01:-1}" = 0 ]; then log "detect: off (OPENRAVEN_GC01=0)"; return 1; fi
  if [ "${GC01_TEST:-}" = sim ]; then log "detect: GC01_TEST=sim, simulated gun"; return 0; fi
  local why; why=$(not_ready)
  if [ -n "$why" ]; then
    # only worth a log line when part of the gun is there
    if usb_present "$CAM_ID" || usb_present "$SER_ID"; then log "detect: gun NOT used: $why"; fi
    return 1
  fi
  log "detect: gun ready ($(tty_of "$SER_ID"), $(video_of))"
  return 0
}

cmd_check() {
  echo "camera $CAM_ID: $(usb_present "$CAM_ID" && echo "plugged in, $(video_of || echo 'no video node')" || echo missing)"
  echo "serial $SER_ID: $(usb_present "$SER_ID" && echo "plugged in, $(tty_of "$SER_ID" || echo 'no tty')" || echo missing)"
  local t; t=$(tty_of "$SER_ID") && echo "  $t readable/writable: $([ -r "$t" ] && [ -w "$t" ] && echo yes || echo NO)" \
    && echo "  latency timer: $(cat /sys/class/tty/"$(basename "$t")"/device/latency_timer 2>/dev/null || echo ?) ms"
  echo "udev rule: $([ -f /etc/udev/rules.d/70-pmgun-lightgun.rules ] && echo installed || echo 'not installed')"
  echo "python: $PY $([ -x "$PY" ] && env -u LD_PRELOAD "$PY" -c 'import cv2, numpy, sys; print(sys.version.split()[0], "opencv", cv2.__version__, "numpy", numpy.__version__)' 2>&1 || echo missing)"
  echo "calibration: $([ -f "$GUN/calibration.json" ] && date -r "$GUN/calibration.json" '+%F %T' || echo none)"
  local why; why=$(not_ready); echo "ready: ${why:-yes}"
}

DRV=""; LABEL=""
cleanup() {
  local p
  for p in $DRV $LABEL; do kill "$p" 2>/dev/null; done
  for p in $DRV $LABEL; do wait "$p" 2>/dev/null; done
  DRV=""; LABEL=""
  rm -f "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/openraven-gunfeed" "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/openraven-gunfeed.new"
}

cmd_play() {
  local res_in="$1"; shift
  [ "${1:-}" = -- ] && shift
  local game=("$@")
  local feed="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/openraven-gunfeed"
  local border gap cal res w h desktop=0
  border=$(conf border 0.035); gap=$(conf gap 0.03)
  [[ "${XDG_CURRENT_DESKTOP:-}" == *KDE* || "${XDG_SESSION_DESKTOP:-}" == KDE ]] && desktop=1
  unset LD_PRELOAD   # Steam's overlay is not wanted in the gun helpers (play_halo.sh sets the game's own)

  # Game resolution: the display's own size in Gaming Mode (frame on the screen edge, as calibrated)
  local screen; screen=$(xdpyinfo 2>/dev/null | awk '/dimensions:/{print $2; exit}')
  [[ "$screen" =~ ^([0-9]+)x([0-9]+)$ ]] && (( BASH_REMATCH[1] >= 640 && BASH_REMATCH[1] > BASH_REMATCH[2] )) || screen=""
  [ "$res_in" = - ] && res_in=""
  res="$res_in"
  if [ "$desktop" = 0 ]; then
    local want; want=$(conf resolution screen)
    if [ "$want" = screen ] && [ -n "$screen" ]; then
      # same shape as the screen, at most max_width wide (a docked Deck on a 4K TV renders 1920x1080)
      local sw=${screen%x*} sh=${screen#*x} mw; mw=$(conf max_width 1920)
      if [[ "$mw" =~ ^[0-9]+$ ]] && (( sw > mw )); then sh=$(( (sh * mw / sw + 1) / 2 * 2 )); sw=$mw; fi
      res="${sw}x${sh}"
    elif [[ "$want" =~ ^[0-9]+x[0-9]+$ ]]; then res="$want"; fi
  fi
  # The driver needs the picture's shape: the size given, else graphics.ini's resolution, else the screen
  local shape="$res"
  if [ -z "$shape" ]; then
    shape=$(sed -n 's/^[[:space:]]*resolution[[:space:]]*=[[:space:]]*\([0-9]*x[0-9]*\).*/\1/p' "$ROOT/openraven/graphics.ini" 2>/dev/null | tail -1)
    [[ "$shape" =~ ^[0-9]+x[0-9]+$ ]] || shape="${screen:-1920x1080}"
  fi
  w=${shape%x*}; h=${shape#*x}
  log "play: game ${game[*]} at ${res:-its own resolution} (launcher asked ${res_in:--}), picture $shape, desktop=$desktop, border $border gap $gap"

  trap cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM

  if [ "${GC01_TEST:-}" = sim ]; then
    python3 -I "$HERE/feed_test.py" "$feed" "${GC01_TEST_SECONDS:-600}" --fire >"$LOGDIR/driver.log" 2>&1 &
    DRV=$!
  else
    # 1. calibration (a full-screen window; in Gaming Mode it needs the STEAM_GAME label to be shown)
    cal="${GC01_CALIBRATE:-$(conf calibrate always)}"
    if [ "$cal" = always ] || { [ "$cal" = if-needed ] && [ ! -f "$GUN/calibration.json" ]; }; then
      log "calibration: starting (timeout $(conf calibration_timeout 180) s)"
      ( cd "$GUN" && exec timeout "$(conf calibration_timeout 180)" "$PY" -u demo.py --start calibrate --exit-after-cal \
          --border-color white --border "$border" ) >"$LOGDIR/calibration.log" 2>&1 &
      local calpid=$!
      if [[ "${SteamAppId:-}" =~ ^[1-9][0-9]*$ ]]; then
        python3 -I "$HERE/steam_window.py" "$calpid" "$SteamAppId" >>"$LOGDIR/calibration.log" 2>&1 &
        LABEL=$!
      fi
      wait "$calpid"; local rc=$?
      [ -n "$LABEL" ] && { kill "$LABEL" 2>/dev/null; wait "$LABEL" 2>/dev/null; LABEL=""; }
      if [ "$rc" = 0 ]; then log "calibration: done"; else log "calibration: not finished (exit $rc)"; fi
    fi
    if [ ! -f "$GUN/calibration.json" ]; then
      log "no calibration saved: starting the game WITHOUT the gun"
      trap - EXIT INT TERM
      exec "${game[@]}" ${res_in:+"$res_in"}
    fi

    # 2. the driver: camera + serial -> Open Raven's gun feed (no system pointer, no X11 overlay)
    ( cd "$GUN" && exec "$PY" -u gundriver.py --profile profiles/openraven-steamos.json --no-overlay --stay-open \
        --rect "0,0,$w,$h" --border "$border" --gutter "$gap" --feed "$feed" --feed-player "$(conf gun_player 1)" ) \
        >"$LOGDIR/driver.log" 2>&1 &
    DRV=$!
  fi

  # wait for the feed to appear (driver up), max 15 s
  local i
  for i in $(seq 1 150); do
    [ -f "$feed" ] && break
    kill -0 "$DRV" 2>/dev/null || break
    sleep 0.1
  done
  if [ ! -f "$feed" ]; then
    log "driver did not start (see $LOGDIR/driver.log): starting the game WITHOUT the gun"
    cleanup; trap - EXIT INT TERM
    exec "${game[@]}" ${res_in:+"$res_in"}
  fi
  log "driver running (pid $DRV), feed $feed"

  # 3. the game, with the gun on player 1, pads from player 2, the frame drawn by the game
  export RIO2PAD_GUNFEED="$feed"
  export RAVEN_GUN_BORDER="$border,$gap"
  export RIO2PAD_PADSTART=2
  export RIO2PAD_PLAYERS="$(conf players 2)"
  "${game[@]}" ${res:+"$res"}
  local status=$?
  log "game ended (exit $status): stopping the driver"
  cleanup
  return $status
}

case "${1:-}" in
  detect) cmd_detect ;;
  check) cmd_check ;;
  play) shift; [ $# -ge 3 ] || { echo "usage: $0 play WxH -- CMD [ARGS...]" >&2; exit 2; }; cmd_play "$@" ;;
  *) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
