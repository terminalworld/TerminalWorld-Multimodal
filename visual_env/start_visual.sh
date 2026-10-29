#!/usr/bin/env bash
set -e

export DISPLAY="${DISPLAY:-:99}"
export TERM="${TERM:-xterm-256color}"

SCREEN_WIDTH="${SCREEN_WIDTH:-1280}"
SCREEN_HEIGHT="${SCREEN_HEIGHT:-720}"
WINDOW_TITLE="${WINDOW_TITLE:-TerminalWorld-MM}"
TW_MM_XTERM_UTF8="${TW_MM_XTERM_UTF8:-false}"
TW_MM_XTERM_SIXEL="${TW_MM_XTERM_SIXEL:-false}"
TW_MM_XTERM_COLS="${TW_MM_XTERM_COLS:-120}"
TW_MM_XTERM_ROWS="${TW_MM_XTERM_ROWS:-30}"
TW_MM_TASK_USER="${TW_MM_TASK_USER:-}"
ENABLE_HTTP="${ENABLE_HTTP:-false}"
OBS_HTTP_PORT="${OBS_HTTP_PORT:-8080}"
ENABLE_FFMPEG="${ENABLE_FFMPEG:-false}"
ENABLE_VNC="${ENABLE_VNC:-false}"
VNC_PASSWORD="${VNC_PASSWORD:-vncpassword}"

# The overlay image installs its packages as root, so its default user is
# root even when the task image declared an unprivileged USER. The controller
# therefore starts the container with `--user <task user>` (read from the
# task image), and Xvfb, the window manager, xterm and the task's launch
# command all run without privileges, exactly as the task image intended.
# This fallback covers a container that was started as root anyway (for
# example a privileged debugging run): drop to the task user here. It needs
# CAP_SETUID, which the hardened default run does not grant, so the
# controller path above is the one that matters.
if [ -n "$TW_MM_TASK_USER" ] && [ "$(id -u)" = "0" ] && [ "$TW_MM_TASK_USER" != "root" ]; then
  exec runuser -u "$TW_MM_TASK_USER" -- "$0" "$@"
fi

mkdir -p /tmp/tw_mm

LOCK_FILE="/tmp/.X${DISPLAY#:}-lock"
rm -f "$LOCK_FILE" 2>/dev/null || true

if [ -d /app ]; then
  cd /app
fi

# -ac disables X access control: the display may be owned by the task user
# while the controller's screenshot and input tools exec as root. The
# container has no network, so the display is reachable only from inside.
Xvfb "$DISPLAY" -ac -screen 0 "${SCREEN_WIDTH}x${SCREEN_HEIGHT}x24" &
sleep 1

openbox &
sleep 1

xterm_utf8_args=()
case "${TW_MM_XTERM_UTF8,,}" in
  1|true|yes|on)
    xterm_utf8_args=(-u8)
    ;;
esac

xterm_sixel_args=()
case "${TW_MM_XTERM_SIXEL,,}" in
  1|true|yes|on)
    # textual-image requires locale filtering to be disabled so Sixel DCS
    # bytes reach xterm unchanged. VT340 advertises Sixel in the primary DA
    # response. Match the graphics limit to the Xvfb canvas because xterm
    # silently discards images larger than maxGraphicSize; use 256 registers
    # instead of the VT340 default of 16 for smooth scientific colormaps.
    xterm_sixel_args=(
      +lc
      -ti vt340
      -xrm "*maxGraphicSize: ${SCREEN_WIDTH}x${SCREEN_HEIGHT}"
      -xrm "*numColorRegisters: 256"
      -xrm "*privateColorRegisters: true"
    )
    ;;
esac

# xterm runs the PTY tee wrapper, which runs the task's launch command (or the
# legacy interactive shell when none is configured). Geometry comes from the
# task manifest; the controller sized the Xvfb canvas to fit it.
xterm \
  "${xterm_utf8_args[@]}" \
  "${xterm_sixel_args[@]}" \
  -geometry "${TW_MM_XTERM_COLS}x${TW_MM_XTERM_ROWS}+0+0" \
  -fa "DejaVu Sans Mono" \
  -fs 12 \
  -bg black \
  -fg white \
  -title "$WINDOW_TITLE" \
  -e /usr/local/bin/tw-visual-launch.sh &

sleep 2

xdotool search --name "$WINDOW_TITLE" windowactivate || true

if [ "$ENABLE_HTTP" = "true" ]; then
  cd /tmp/tw_mm
  python3 -m http.server "$OBS_HTTP_PORT" &
  cd - >/dev/null
fi

if [ "$ENABLE_FFMPEG" = "true" ]; then
  ffmpeg -y \
    -video_size "${SCREEN_WIDTH}x${SCREEN_HEIGHT}" \
    -framerate 5 \
    -f x11grab \
    -i "${DISPLAY}.0+0,0" \
    -c:v libx264 \
    -preset ultrafast \
    -pix_fmt yuv420p \
    /tmp/tw_mm/trajectory.mp4 &
fi

sleep infinity
