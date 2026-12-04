#!/bin/sh
# config/emcomm/direwolf-run.sh -- entrypoint of the ctdc-direwolf image (EMCOMM radio containers, 2026-11-27).
# DIREWOLF_MODE=igate: rtl_fm on 144.390 MHz from the serial-pinned RTL-SDR, piped into Dire Wolf with no audio
#                      output (ADEVICE stdin null in the rendered config), so this mode cannot transmit.
# DIREWOLF_MODE=radio: Dire Wolf on the sound-card interface. PTT stays unconfigured in the config until the
#                      radio-tx approval kind exists (a separate patch).
# The config is rendered on the host by scripts/emcomm/emcomm-render.py into a tmpfs path and mounted read-only
# at /run/emcomm; it holds the APRS-IS login, so it never lives in the image or the tracked tree.
set -eu
CONF=/run/emcomm/direwolf.conf
[ -r "$CONF" ] || { echo "direwolf-run: $CONF missing (emcomm-render.py did not run)" >&2; exit 64; }
case "${DIREWOLF_MODE:-}" in
  igate)
    : "${RTL_SERIAL:?RTL_SERIAL (the APRS dongle serial) is required}"
    exec sh -c 'rtl_fm -d "$1" -f 144.39M -s 24000 -g "${RTL_GAIN:-42}" - | direwolf -c "$2" -r 24000 -t 0 -' _ "$RTL_SERIAL" "$CONF" ;;
  radio)
    exec direwolf -c "$CONF" -t 0 ;;
  *)
    echo "direwolf-run: DIREWOLF_MODE must be igate or radio" >&2; exit 64 ;;
esac
