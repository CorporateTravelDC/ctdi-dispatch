# tailscale-watchdog

**Restart tailscaled when the box has lost its control connection.** Operator, 2026-12-04 (casebook P63, G46).

On the 12-04 19:19Z reboot the hotspot (enu1) came up before the home ethernet, and tailscaled opened its control
connection over it. When ethernet took the default route seconds later, that connection went dead and tailscaled
did not notice: its map long-poll timed out every 2 minutes, the control server showed the box offline, and every
remote device lost the exit node. SSH over the tailnet kept working, because it rides the direct peer connection,
which needs no control server, so from inside the box nothing looked wrong. One restart fixed it in 2 seconds.

`ts_control_watchdog.py` runs 3 minutes after boot, then every 2 minutes, and 60 s after any uplink comes up or goes
down (the NetworkManager trigger `97-ctdc-ts-control-check`):

| tailscaled says | control server from this box | the watchdog |
|---|---|---|
| online | (not asked) | nothing; says "back online" if it had restarted it |
| offline, Running | unreachable | nothing: the internet is down, which is the failover watchdog's job |
| offline, Running | reachable, offline under 3 min or 1 reading | waits |
| offline, Running | reachable, offline 3+ min over 2+ readings | restarts tailscaled, once per 30 min |
| offline again within 30 min of a restart | reachable | holds and reports once; never loops |
| NeedsLogin / NeedsMachineAuth / Stopped | (not asked) | never restarts; reports once (a re-login means a new node key, so devices go gate-only until `bash /srv/ctdc-ea/rpass`) |
| `tailscale` fails | (not asked) | nothing: tailscaled not running is systemd's `Restart=` business |

A restart drops SSH sessions over the tailnet for a few seconds. It happens only when control is already lost, and
then the restart is the fix. Relays run in screen, so they survive it.

When it has something to say (a restart, a hold, a login needed, back online), the check exits 3. Its `OnFailure=`
runs `ts_control_notify.py` as the operator account, which holds the push credentials, and that sends one ops-health
push per message. Messages carry times and an interface name only: no address, key or peer.

    sudo config/tailscale-watchdog/apply.sh install   # scripts, units, trigger, timer, one check now
    sudo config/tailscale-watchdog/apply.sh status
    sudo config/tailscale-watchdog/apply.sh remove

Knobs (environment of the service): `TS_WATCHDOG_OFFLINE_MIN_S` (180), `TS_WATCHDOG_RESTART_GAP_S` (1800),
`TS_WATCHDOG_CONTROL_URL`. `ts_control_watchdog.py --dry-run` decides and prints without restarting or writing.

Limits:
- It watches the control connection only. A device that cannot reach the box at all (the box off the internet) is
  the failover watchdog's case, and the leak watch's "off the tunnel 5+ min" push still covers each device.
- It does not decide which uplink tailscaled uses; the route table does. The lockdown OOB channel
  (`scripts/ctdc-oob.sh`) pins tailscaled only while a network lockdown is open.
