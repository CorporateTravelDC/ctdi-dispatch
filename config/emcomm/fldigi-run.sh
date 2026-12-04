#!/bin/sh
# config/emcomm/fldigi-run.sh -- entrypoint of the ctdc-fldigi image (EMCOMM radio containers, 2026-11-27).
# Xvfb :99 -> fldigi (+ flmsg, flamp on demand) -> x11vnc on localhost -> noVNC (websockify) on 6080.
# The VNC password file is rendered on the host by `scripts/emcomm/emcomm-ctl.py render fldigi` and mounted read-only at
# /run/emcomm/vncpasswd; x11vnc refuses to start without it.
# XML-RPC (7362, internal network only) runs with a DENY list covering every method that transmits or hands
# text to the transmitter, so a platform or agent client can read decoded text and status but never key the
# radio. 2026-12-03: checked against fldigi 4.2.13's whole method table (src/network/xmlrpc.cxx, 175 methods; fldigi
# compiles it REG_EXTENDED and removes every match): NAVTEX and WEFAX sends, the flmsg transfers, the TX queue, the
# TX ID switches and io.* (enable_arq / enable_kiss open a second path to the transmitter) were missing. TX itself needs the radio-tx approval kind (a separate patch); no PTT method is configured before it.
set -eu
XMLRPC_DENY='^(main\.(tx|tune|run_macro|toggle_tx|rx_tx|set_tx|set_txid|toggle_txid|flmsg_transfer)|text\.(add_tx|add_tx_bytes|add_tx_queu|clear_tx)|navtex\.send_message|wefax\.(send_file|set_tx_abort_flag)|flmsg\.transfer|io\..*|rig\..*)$'
[ -r /run/emcomm/vncpasswd ] || { echo "fldigi-run: /run/emcomm/vncpasswd missing (emcomm-render.py did not run)" >&2; exit 64; }
Xvfb :99 -screen 0 1280x800x24 -nolisten tcp &
export DISPLAY=:99
sleep 2
x11vnc -display :99 -localhost -forever -shared -passwdfile /run/emcomm/vncpasswd -rfbport 5900 -quiet &
websockify --web /usr/share/novnc 6080 127.0.0.1:5900 &
exec fldigi --xmlrpc-server-address 0.0.0.0 --xmlrpc-server-port 7362 --xmlrpc-deny "$XMLRPC_DENY"
