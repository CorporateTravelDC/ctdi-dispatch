"""config/device-access/device_access.py, the privacy window (2027-01-01, operator): "a privacy window in multiple
phases": captive (at most 10 minutes, through Pi-hole but not blocked), open (at most 30), bypass (the whole device
"completely outside of Pi-hole, with zero records") and travel (the same, up to 24 hours), each per device, under a
window policy by device, user, tag or group.

Stand-ins from docs/SYNTHETIC_FIXTURES.md only: tailnet peers 100.64.0.11 / .12, made-up device names alpha and bravo,
the two known-good logins, a LAN address in 192.0.2.0/24 is NOT a home LAN (refused on purpose), 2001:db8:: for IPv6,
and example.com names. nft and systemctl are recording stand-ins (FakeNft below); nothing touches the real firewall. The Pi-hole database is a copy of the real schema's tables and
triggers (Pi-hole v6 gravity.db.sql): a new client or domain row is put in the Default group by a trigger."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("da_win", REPO / "config/device-access/device_access.py")
da = importlib.util.module_from_spec(spec); spec.loader.exec_module(da)

SCHEMA = """
CREATE TABLE "group" (id INTEGER PRIMARY KEY AUTOINCREMENT, enabled BOOLEAN NOT NULL DEFAULT 1, name TEXT UNIQUE NOT NULL,
  date_added INTEGER NOT NULL DEFAULT 0, date_modified INTEGER NOT NULL DEFAULT 0, description TEXT);
CREATE TABLE domainlist (id INTEGER PRIMARY KEY AUTOINCREMENT, type INTEGER NOT NULL DEFAULT 0, domain TEXT NOT NULL,
  enabled BOOLEAN NOT NULL DEFAULT 1, date_added INTEGER NOT NULL DEFAULT 0, date_modified INTEGER NOT NULL DEFAULT 0,
  comment TEXT, UNIQUE(domain, type));
CREATE TABLE adlist (id INTEGER PRIMARY KEY AUTOINCREMENT, address TEXT NOT NULL, enabled BOOLEAN NOT NULL DEFAULT 1,
  comment TEXT, type INTEGER NOT NULL DEFAULT 0, UNIQUE(address, type));
CREATE TABLE adlist_by_group (adlist_id INTEGER NOT NULL REFERENCES adlist (id) ON DELETE CASCADE,
  group_id INTEGER NOT NULL REFERENCES "group" (id) ON DELETE CASCADE, PRIMARY KEY (adlist_id, group_id));
CREATE TABLE domainlist_by_group (domainlist_id INTEGER NOT NULL REFERENCES domainlist (id) ON DELETE CASCADE,
  group_id INTEGER NOT NULL REFERENCES "group" (id) ON DELETE CASCADE, PRIMARY KEY (domainlist_id, group_id));
CREATE TABLE client (id INTEGER PRIMARY KEY AUTOINCREMENT, ip TEXT NOT NULL UNIQUE, date_added INTEGER NOT NULL DEFAULT 0,
  date_modified INTEGER NOT NULL DEFAULT 0, comment TEXT);
CREATE TABLE client_by_group (client_id INTEGER NOT NULL REFERENCES client (id) ON DELETE CASCADE,
  group_id INTEGER NOT NULL REFERENCES "group" (id) ON DELETE CASCADE, PRIMARY KEY (client_id, group_id));
CREATE TRIGGER tr_domainlist_add AFTER INSERT ON domainlist BEGIN
  INSERT INTO domainlist_by_group (domainlist_id, group_id) VALUES (NEW.id, 0); END;
CREATE TRIGGER tr_client_add AFTER INSERT ON client BEGIN
  INSERT INTO client_by_group (client_id, group_id) VALUES (NEW.id, 0); END;
CREATE TRIGGER tr_adlist_add AFTER INSERT ON adlist BEGIN
  INSERT INTO adlist_by_group (adlist_id, group_id) VALUES (NEW.id, 0); END;
CREATE TRIGGER tr_group_zero AFTER DELETE ON "group" BEGIN
  INSERT OR IGNORE INTO "group" (id,enabled,name) VALUES (0,1,'Default'); END;
INSERT INTO "group" (id, enabled, name) VALUES (0, 1, 'Default');
"""

STATUS = json.dumps({"Peer": {"a": {"HostName": "alpha", "TailscaleIPs": ["100.64.0.11", "2001:db8::11"],
                                    "ID": "nAAAA1CNTRL"},
                              "p": {"HostName": "bravo", "TailscaleIPs": ["100.64.0.12"], "ID": "nPPPP1CNTRL"}}})
USER_A, USER_B = "swimuser@example.com", "someone@corporatetraveldc-dispatch.invalid"
POLICY = f"""# the test policy
class default: tiers=captive,open max_min=30 self=yes
class exec: tiers=captive,open,bypass,travel max_min=30 travel_max_min=1440 self=yes approve_bypass=operator
device alpha + user {USER_A} = exec
"""


def peers_run(nodekey="nodekey:a", user_a=USER_A, tags_a=()):
    def run(cmd):
        if cmd[1] == "status":
            return STATUS
        a = cmd[-1] == "100.64.0.11"
        return json.dumps({"Node": {"Machine": "mkey:a1" if a else "mkey:p1", "Key": nodekey if a else "nodekey:p",
                                    "Tags": list(tags_a) if a else []},
                           "UserProfile": {"LoginName": user_a if a else USER_B}})
    return run


class FakeNft:
    """The guard chains as lists of rules, the per-device egress tables, and the quarantine sets. Records every call.
    `list table` prints the table as loaded (the real nft prints its own canonical form; the proof hashes that)."""

    def __init__(self, loaded=None):
        self.chains = {(t, ch): [] for t, ch, _ in da.BYPASS_GUARDS if loaded is None or t in loaded}
        self.tables = {}
        self.quar = ""
        self.handle = 100
        self.calls = []

    def __call__(self, args, text=None):
        self.calls.append((list(args), text))
        if args[:3] == ["-a", "list", "chain"]:
            k = (args[4], args[5])
            if k not in self.chains:
                return 1, ""
            return 0, "".join(f"\t\t{r} # handle {h}\n" for h, r in self.chains[k])
        if args == ["list", "tables"]:
            return 0, "".join(f"table inet {t}\n" for t in self.tables)
        if args[:3] == ["list", "table", "inet"]:
            return (0, self.tables[args[3]]) if args[3] in self.tables else (1, "")
        if args[:3] == ["delete", "table", "inet"]:
            return (0, "") if self.tables.pop(args[3], None) is not None else (1, "")
        if args[:3] == ["list", "set", "inet"]:
            return 0, self.quar if args[4] == "quar4" else ""
        if args == ["-f", "-"]:
            if text.startswith(f"table inet {da.BYPASS_TABLE}_"):
                name = text.split()[2]
                self.tables[name] = text.split(f"delete table inet {name}\n", 1)[1]
                return 0, ""
            for line in text.splitlines():
                f = line.split()
                k = (f[3], f[4])
                if k not in self.chains:
                    return 1, ""
                if f[0] == "delete":
                    self.chains[k] = [x for x in self.chains[k] if x[0] != int(f[6])]
                else:
                    self.handle += 1
                    self.chains[k].insert(0, (self.handle, line.split(f" {f[4]} ", 1)[1]))
            return 0, ""
        return 1, ""

    def rules(self):
        return [r for rs in self.chains.values() for _, r in rs]


@pytest.fixture()
def box(tmp_path):
    (tmp_path / "p").write_text("alpha mkey:a1\nbravo mkey:p1\n")
    (tmp_path / "policy.conf").write_text(POLICY)
    (tmp_path / "tag.key").write_text(bytes(range(32)).hex())
    g = tmp_path / "gravity.db"
    db = sqlite3.connect(g)
    db.executescript(SCHEMA)
    db.execute("INSERT INTO adlist (address) VALUES ('https://lists.example.com/ads.txt')")
    db.execute("INSERT INTO domainlist (type, domain, comment) VALUES (1, 'tracker.example.com', 'operator deny')")
    db.commit(); db.close()
    c = da.parse_conf(f"STATE_DIR={tmp_path}/s\nLOCK_DIR={tmp_path}/l\nPINS={tmp_path}/p\nREPORT={tmp_path}/r.json\n"
                      f"LEDGER={tmp_path}/ledger.json\nSIGNERS={tmp_path}/signers\nBOOT_TABLE={tmp_path}/boot.nft\n"
                      f"TS_API_TOKEN_FILE={tmp_path}/token\nLOCK_PIN={tmp_path}/no-pin\nTS_LOGIN_LIST={tmp_path}/none\n"
                      f"TAG_KEY_FILE={tmp_path}/tag.key\nPIHOLE_GRAVITY_DB={g}\nPIHOLE_CMD=/bin/true\n"
                      f"WINDOW_POLICY={tmp_path}/policy.conf\nPRIVWIN_RUN_DIR={tmp_path}/run\n")
    sent, sysc = [], []
    nft = FakeNft()
    c["_nft_runner"], c["_sys_runner"] = nft, lambda a: sysc.append(list(a)) or 0
    box = {"c": c, "tmp": tmp_path, "g": g, "sent": sent, "nft": nft, "sys": sysc,
           "notify": lambda c_, t, *a, **kw: sent.append((t, kw.get("urgent", False)))}
    go(box, now=1000.0)                                                        # first pass: bindings recorded
    return box


def go(box, now, nodekey="nodekey:a", user_a=USER_A, **kw):
    return da.run(box["c"], peers_run=peers_run(nodekey, user_a), nft=lambda t: True, notify=box["notify"], identity="box-1",
                  now=now, **kw)


def req(tier="open", **kw):
    a = {"minutes": None, "allow": None, "all_": False, "lan": None, "reason": "a demo for a client",
         "confirm": tier == "bypass", "self_": False}
    a.update(kw)
    return da.window_args(tier, a["minutes"], a["allow"], a["all_"], a["lan"], a["reason"], a["confirm"], a["self_"])


def open_(box, tier="open", now=2000.0, ref="alpha", pihole_run=lambda cmd: 0, override=False, prun=None, **kw):
    return da.window_open(box["c"], ref, req(tier, **kw), now=now, peers_run=prun or peers_run(), notify=box["notify"],
                          pihole_run=pihole_run, override=override)


def ledger(box):
    return json.loads((box["tmp"] / "ledger.json").read_text())


def save(box, led):
    (box["tmp"] / "ledger.json").write_text(json.dumps(led))


def tag_a(box):
    return da.tag_of("mkey:a1", path=box["c"]["TAG_KEY_FILE"])


def rows(box, sql, args=()):
    db = sqlite3.connect(box["g"])
    try:
        return db.execute(sql, args).fetchall()
    finally:
        db.close()


def snapshot(box):
    return {t: rows(box, f'SELECT * FROM "{t}" ORDER BY 1, 2') for t in
            ("group", "domainlist", "client", "client_by_group", "domainlist_by_group", "adlist_by_group")}


# -- the four tiers and their limits ---------------------------------------------------------------------------------
def test_tiers_default_and_cap():
    assert req("captive")["minutes"] == 10 and req("open")["minutes"] == 30
    assert req("bypass")["minutes"] == 30 and req("travel")["minutes"] == 1440
    assert req("captive", minutes="4")["minutes"] == 4
    for tier, m in (("captive", "11"), ("open", "31"), ("open", "0"), ("bypass", "31"), ("travel", "1441")):
        with pytest.raises(da.WindowError):
            req(tier, minutes=m)


def test_captive_is_not_blocked_by_default_and_allow_keeps_the_blocks():
    assert req("captive")["all"] is True and req("captive", allow="portal.example.com")["all"] is False
    assert req("open")["all"] is False
    with pytest.raises(da.WindowError, match="at most 5"):
        req("captive", allow=",".join(f"n{i}.example.com" for i in range(6)))
    assert len(req("open", allow=",".join(f"n{i}.example.com" for i in range(25)))["allow"]) == 25


def test_bypass_needs_the_flag_travel_does_not_and_neither_takes_names_or_lan():
    with pytest.raises(da.WindowError, match="i-understand-no-records"):
        req("bypass", confirm=False)
    assert req("bypass", confirm=False, self_=True)["tier"] == "bypass"       # the device path: the policy decides
    assert req("travel")["reason"] == "a demo for a client"                   # kept as text (bypass and travel)
    for tier in ("bypass", "travel"):
        with pytest.raises(da.WindowError, match="whole device"):
            req(tier, allow="a.example.com")
        with pytest.raises(da.WindowError, match="whole device"):
            req(tier, all_=True)
        with pytest.raises(da.WindowError, match="OFF the home network"):
            req(tier, lan="10.x.x.x")
    assert "reason" not in req("open")


def test_only_exact_names_and_a_home_lan_address():
    for bad in ("*.example.com", "example", "ex ample.com", "(\\.|^)example\\.com$"):
        with pytest.raises(da.WindowError):
            req(allow=bad)
    with pytest.raises(da.WindowError, match="home-LAN"):
        req(allow="a.example.com", lan="192.0.2.10")                          # documentation range: not a LAN
    with pytest.raises(da.WindowError, match="only matters"):
        req(lan="10.x.x.x")
    with pytest.raises(da.WindowError, match="pick one"):
        req(allow="a.example.com", all_=True)
    with pytest.raises(da.WindowError, match="reason"):
        req(reason="")


def test_captive_and_open_keep_the_reason_only_as_a_hash(box):
    open_(box, reason="something private about a client")
    led = ledger(box)
    w = json.dumps({"windows": led["windows"], "log": led["window_log"]})
    assert "private" not in w and "100.64" not in w and "mkey" not in w and "alpha" not in json.dumps(led["window_log"])
    assert "private" not in json.dumps(led)


# -- re-logins -------------------------------------------------------------------------------------------------------
def test_a_relogin_inside_the_window_is_accepted_and_the_new_key_recorded(box):
    open_(box, "captive", now=2000.0)
    r = go(box, now=2100.0, nodekey="nodekey:a-captive")                      # re-login on hotel Wi-Fi
    assert r["gate"] == 0 and not (box["tmp"] / "s/rebind/alpha").exists()
    assert any("re-login accepted inside its privacy window" in n for n in r["notes"])
    go(box, now=2000.0 + 601, nodekey="nodekey:a-captive")                    # the window ended: closed
    assert not ledger(box).get("windows")
    assert any("CLOSED (captive, expired)" in t for t, _ in box["sent"])
    r = go(box, now=2000.0 + 700, nodekey="nodekey:a-captive")
    assert r["gate"] == 0                                                     # the captive key is the recorded one


def test_after_the_window_a_relogin_is_held_again(box):
    open_(box, "captive", now=2000.0, minutes="2")
    go(box, now=2200.0)                                                       # closed at its end
    r = go(box, now=2300.0, nodekey="nodekey:a-later")
    assert r["gate"] == 2 and (box["tmp"] / "s/rebind/alpha").exists()       # its two addresses are gate-only


def test_a_window_is_for_that_device_only(box):
    open_(box, "open", now=2000.0)
    bad = lambda cmd: (STATUS if cmd[1] == "status" else json.dumps({"Node": {
        "Machine": "mkey:a1" if cmd[-1] == "100.64.0.11" else "mkey:p1",
        "Key": "nodekey:a" if cmd[-1] == "100.64.0.11" else "nodekey:p-new"}}))
    r = da.run(box["c"], peers_run=bad, nft=lambda t: True, notify=box["notify"], identity="box-1", now=2100.0)
    assert r["gate"] == 1 and (box["tmp"] / "s/rebind/bravo").exists()       # the other device's re-login is held


def test_never_during_a_lockdown_and_a_lockdown_closes_every_window(box):
    open_(box, "open", now=2000.0, allow="a.example.com")
    led = ledger(box)
    led["lockdown"] = {"start": 2050.0, "nodekeys": {}}
    save(box, led)
    go(box, now=2100.0, verify=lambda *a: False)
    assert not ledger(box).get("windows") and any("CLOSED (open, lockdown)" in t for t, _ in box["sent"])
    assert rows(box, "SELECT count(*) FROM \"group\" WHERE name LIKE 'ctdc-window-%'") == [(0,)]
    with pytest.raises(da.WindowError, match="lockdown"):
        open_(box, "captive", now=2200.0)


def test_one_per_device_two_per_box_and_not_for_a_held_device(box):
    open_(box, "captive", now=2000.0)
    with pytest.raises(da.WindowError, match="already has a window"):
        open_(box, "open", now=2010.0)
    open_(box, "open", now=2020.0, ref="bravo")
    led = ledger(box)
    led["pins"]["third"] = {"machine": "mkey:t1", "role": "device"}
    save(box, led)
    with pytest.raises(da.WindowError, match="limit"):
        open_(box, "open", now=2030.0, ref="third")
    led["windows"] = {}
    led["rebind"] = {"third": {"since": 1.0, "b": ""}}
    save(box, led)
    with pytest.raises(da.WindowError, match="HELD"):
        open_(box, "open", now=2040.0, ref="third")


def test_a_device_is_found_by_its_tag(box):
    msg = open_(box, "captive", ref=tag_a(box))
    assert tag_a(box) in msg and "alpha" not in msg and "100.64" not in msg


# -- the Pi-hole side ------------------------------------------------------------------------------------------------
def test_allow_adds_names_for_that_device_only_and_keeps_every_other_block(box):
    before = snapshot(box)
    open_(box, "open", allow="tracker.example.com,portal.example.com", lan="10.x.x.x")
    gid = rows(box, "SELECT id FROM \"group\" WHERE name LIKE 'ctdc-window-dev-%'")[0][0]
    assert sorted(rows(box, "SELECT ip FROM client JOIN client_by_group ON client.id = client_id WHERE group_id = ?",
                       (gid,))) == [("10.x.x.x",), ("100.64.0.11",), ("2001:db8::11",)]
    assert rows(box, "SELECT count(*) FROM client_by_group WHERE group_id = 0") == [(0,)]   # not in Default now
    allows = rows(box, "SELECT d.domain, g.group_id FROM domainlist d JOIN domainlist_by_group g ON d.id = "
                       "g.domainlist_id WHERE d.type = 0 ORDER BY 1")
    assert allows == [("portal.example.com", gid), ("tracker.example.com", gid)]          # never Default
    deny = rows(box, "SELECT g.group_id FROM domainlist d JOIN domainlist_by_group g ON d.id = g.domainlist_id "
                     "WHERE d.type = 1 ORDER BY 1")
    assert deny == [(0,), (gid,)]                                             # the deny is kept, and still for everyone
    assert rows(box, "SELECT group_id FROM adlist_by_group ORDER BY 1") == [(0,), (gid,)]
    assert rows(box, "SELECT enabled, comment FROM domainlist WHERE type = 1") == [(1, "operator deny")]
    go(box, now=2000.0 + 30 * 60 + 1)                                         # closed at the end
    assert snapshot(box) == before                                            # exactly as it was


def test_all_and_captive_mean_no_block_for_that_group_only(box):
    before = snapshot(box)
    open_(box, "captive")                                                     # the default: through Pi-hole, no block
    gid = rows(box, "SELECT id FROM \"group\" WHERE name LIKE 'ctdc-window-%'")[0][0]
    assert rows(box, "SELECT count(*) FROM adlist_by_group WHERE group_id = ?", (gid,)) == [(0,)]
    assert rows(box, "SELECT count(*) FROM domainlist_by_group WHERE group_id = ?", (gid,)) == [(0,)]
    assert rows(box, "SELECT group_id FROM adlist_by_group") == [(0,)]       # Default keeps its lists
    da.window_main(box["c"], ["close", "alpha"])
    assert snapshot(box) == before


def test_an_existing_client_and_allow_are_restored_not_deleted(box):
    db = sqlite3.connect(box["g"])
    db.execute("INSERT INTO \"group\" (name) VALUES ('kids')")
    db.execute("INSERT INTO client (ip, comment) VALUES ('100.64.0.11', 'laptop')")
    db.execute("INSERT INTO client_by_group (client_id, group_id) VALUES (1, 1)")
    db.execute("INSERT INTO domainlist (type, domain, comment) VALUES (0, 'portal.example.com', 'operator allow')")
    db.commit(); db.close()
    before = snapshot(box)
    open_(box, "open", allow="portal.example.com")
    gid = rows(box, "SELECT id FROM \"group\" WHERE name LIKE 'ctdc-window-%'")[0][0]
    assert rows(box, "SELECT group_id FROM client_by_group WHERE client_id = 1") == [(gid,)]
    go(box, now=2000.0 + 30 * 60 + 1)
    assert snapshot(box) == before
    assert rows(box, "SELECT comment FROM domainlist WHERE domain = 'portal.example.com'") == [("operator allow",)]


def test_a_failed_reload_at_open_undoes_everything_and_refuses(box):
    before = snapshot(box)
    with pytest.raises(da.WindowError, match="undone"):
        open_(box, "open", allow="a.example.com", pihole_run=lambda cmd: 1)
    assert snapshot(box) == before
    assert not ledger(box).get("windows")


def test_a_failed_close_is_retried_with_an_urgent_notice(box):
    open_(box, "open", all_=True)
    good = box["c"]["PIHOLE_CMD"]
    box["c"]["PIHOLE_CMD"] = "/bin/false"
    for k in range(3):
        go(box, now=4000.0 + 60 * k)
    urgent = [t for t, u in box["sent"] if u]
    assert len(urgent) == 1 and "close FAILED" in urgent[0]                   # once, not every minute
    assert ledger(box)["windows"]["alpha"]["close_failed"] == 3
    box["c"]["PIHOLE_CMD"] = good
    go(box, now=4300.0)
    assert not ledger(box).get("windows")
    assert rows(box, "SELECT count(*) FROM \"group\" WHERE name LIKE 'ctdc-window-%'") == [(0,)]


def test_a_leftover_group_blocks_a_new_window(box):
    db = sqlite3.connect(box["g"])
    db.execute("INSERT INTO \"group\" (name) VALUES (?)", (f"ctdc-window-{tag_a(box)}",))
    db.commit(); db.close()
    with pytest.raises(da.WindowError, match="left from an earlier window"):
        open_(box, "open", all_=True)


def test_an_offline_device_gets_no_pihole_or_bypass_window(box):
    off = lambda cmd: json.dumps({"Peer": {}}) if cmd[1] == "status" else "{}"
    for tier, kw in (("open", {"all_": True}), ("captive", {}), ("bypass", {})):
        with pytest.raises(da.WindowError, match="not on the tailnet"):
            open_(box, tier, prun=off, override=tier == "bypass", **kw)   # offline: its login is unknown
    msg = open_(box, "open", prun=off)
    assert "Pi-hole unchanged" in msg                                          # the gate-only window still opens


def test_status_and_notices_name_tags_only(box):
    open_(box, "open", allow="a.example.com")
    out = da.window_status(box["c"], now=2100.0)
    assert "OPEN" in out and "1 allowed" in out and "28 min left" in out
    text = out + " ".join(t for t, _ in box["sent"])
    assert "alpha" not in text and "100.64" not in text and "a.example.com" not in text


def test_the_gate_raises_the_priority_of_an_urgent_notice():
    src = (REPO / "scripts/device-release-gate.py").read_text()
    assert 'a[3] == "urgent"' in src and "NOTICE_URGENT_PRIORITY = 4" in src


# -- the window policy -----------------------------------------------------------------------------------------------
FULL = f"""class default: tiers=captive max_min=10 self=yes
class c_triple: tiers=captive,open,bypass,travel
class c_du: tiers=captive,open,bypass
class c_dg: tiers=captive,open,travel
class c_dev: tiers=captive,open
class c_user: tiers=open
class c_tag: tiers=captive,open max_min=20
class c_group: tiers=captive max_min=5
members board = alpha
device alpha + user {USER_A} + group board = c_triple
device alpha + user {USER_B} = c_du
device alpha + group board = c_dg
device bravo = c_dev
user {USER_A} = c_user
tag tag:exec = c_tag
group board = c_group
"""


def resolve(text, host, user=USER_A, tags=(), tag="dev-0000000000", online=True):
    pol = da.parse_policy(text)
    return da.resolve_policy(pol, host, tag, {"user": user, "tags": list(tags)} if online else None)


def test_policy_precedence_most_specific_first():
    assert resolve(FULL, "alpha")["name"] == "c_triple"                       # device + user + group
    assert resolve(FULL, "alpha", user=USER_B)["name"] == "c_du"              # device + user
    assert resolve(FULL, "alpha", user="other@example.com")["name"] == "c_dg" # device + group
    assert resolve(FULL, "bravo")["name"] == "c_dev"                          # device over user
    assert resolve(FULL, "charlie")["name"] == "c_user"                       # user
    assert resolve(FULL, "charlie", user="", tags=["tag:exec"])["name"] == "c_tag"
    r = resolve(FULL, "charlie", user="")
    assert r["name"] == "default" and r["source"] == "default"
    noa = "\n".join(ln for ln in FULL.splitlines() if not ln.startswith(("device alpha", "user "))) + "\n"
    assert resolve(noa, "alpha")["name"] == "c_group"                         # group, last before default
    assert resolve(FULL, "charlie")["line"] == 14                             # the matched line number


def test_policy_deny_wins_and_fails_closed():
    with pytest.raises(da.WindowError, match="deny line for this device"):
        resolve(FULL + "deny device alpha\n", "alpha")
    with pytest.raises(da.WindowError, match="deny line for this user"):
        resolve(FULL + f"deny user {USER_A}\n", "alpha")
    with pytest.raises(da.WindowError, match="group of this device"):
        resolve(FULL + "deny group board\n", "alpha")
    with pytest.raises(da.WindowError, match="cannot be checked"):
        resolve(FULL + "deny tag tag:temp\n", "bravo", online=False)
    with pytest.raises(da.WindowError, match="ambiguous"):
        resolve("class default: tiers=captive\nclass a: tiers=open\nclass b: tiers=captive\nmembers g1 = alpha\n"
                "members g2 = alpha\ngroup g1 = a\ngroup g2 = b\n", "alpha", user="")
    for bad, why in (("class default: tiers=captive colour=red\n", "unknown key"),
                     ("class default: tiers=captive\nwhatever\n", "not understood"),
                     ("class x: tiers=captive\n", "no default"),
                     ("class default: tiers=captive\ngroup g = default\n", "no members"),
                     ("class default: tiers=captive,fly\n", "tiers"),
                     ("class default: tiers=captive max_min=45\n", "1-30"),
                     ("class default: tiers=captive\ndevice alpha = nope\n", "no class")):
        with pytest.raises(da.PolicyError, match=why):
            da.parse_policy(bad)


def test_policy_checks_tier_cap_self_and_compound_lines():
    pol = da.parse_policy(FULL.replace("class c_triple: tiers=captive,open,bypass,travel",
                                       "class c_triple: tiers=captive,open,bypass,travel travel_max_min=600 self=yes "
                                       "approve_travel=operator"))
    res = lambda host, **kw: da.resolve_policy(pol, host, "dev-0000000000", {"user": kw.get("user", USER_A),
                                                                             "tags": kw.get("tags", [])})
    t = res("alpha")
    assert da.check_policy(t, req("captive"), False) is False
    assert da.check_policy(t, req("bypass", minutes="10"), True) is True                   # approve_bypass=operator (the default)
    assert da.check_policy(t, req("travel", minutes="600"), True) is True    # approve_travel=operator here
    with pytest.raises(da.WindowError, match="at most 600"):
        da.check_policy(t, req("travel", minutes="601"), False)
    with pytest.raises(da.WindowError, match="at most 10"):
        da.check_policy(t, req("open", minutes="11"), False)                  # max_min defaults to 10
    with pytest.raises(da.WindowError, match="does not allow travel"):
        da.check_policy(res("alpha", user=USER_B), req("travel"), False)
    with pytest.raises(da.WindowError, match="does not let a device"):
        da.check_policy(res("alpha", user=USER_B), req("captive"), True)      # self=no by default
    wide = da.parse_policy("class default: tiers=captive,open,bypass,travel self=yes\n"
                           "class exec: tiers=captive,open,bypass,travel self=yes\ndevice alpha = exec\n"
                           "tag tag:exec = exec\n")
    for host, peer in (("alpha", {"user": USER_A}), ("charlie", {"user": "", "tags": ["tag:exec"]}),
                       ("charlie", {"user": ""})):
        r = da.resolve_policy(wide, host, "dev-0000000000", peer)
        for tier in ("bypass", "travel"):
            with pytest.raises(da.WindowError, match="compound membership line"):
                da.check_policy(r, req(tier), False)


def test_the_operator_path_goes_through_the_policy_unless_overridden(box):
    with pytest.raises(da.WindowError, match="does not allow bypass"):
        open_(box, "bypass", ref="bravo")                                     # class default: captive, open
    msg = open_(box, "bypass", ref="bravo", override=True)
    assert "OPEN (bypass" in msg
    assert ledger(box)["windows"]["bravo"]["approval"] == "operator (policy override)"
    (box["tmp"] / "policy.conf").write_text("class default: tiers=captive\nnonsense\n")
    with pytest.raises(da.WindowError, match="window policy is refused"):
        open_(box, "captive", now=2100.0)                                     # a bad policy fails closed
    (box["tmp"] / "policy.conf").unlink()
    with pytest.raises(da.WindowError, match="override-policy"):
        open_(box, "captive", now=2100.0)


def test_policy_report_names_tags_only(box):
    out = da.window_policy_report(box["c"], peers_run=peers_run())
    assert "class exec (device+user line 4)" in out and "class default" in out
    assert "alpha" not in out and "bravo" not in out and "100.64" not in out and USER_A not in out


# -- bypass and travel: the whole device out of every recorder -------------------------------------------------------
def test_bypass_exempts_the_whole_device_from_every_recorder_and_the_close_takes_it_all_back(box):
    nft, tag = box["nft"], tag_a(box)
    msg = open_(box, "bypass", reason="board member on their own VPN")
    for t, ch, dirs in da.BYPASS_GUARDS:
        got = [r for _, r in nft.chains[(t, ch)]]
        assert sorted(got) == sorted(da.bp_rules(tag, ["100.64.0.11", "2001:db8::11"], dirs)), (t, ch)
    assert any("ip daddr 100.64.0.11 accept" in r for _, r in nft.chains[("ctdc_uplink_meter", "count_flows")])
    ex = json.loads((box["tmp"] / f"run/exclude-{tag}.json").read_text())
    assert ex["ips"] == ["100.64.0.11", "2001:db8::11"] and ex["start"] == 2000.0
    assert ["try-restart", "ctdc-sniwatch-capture.service"] in box["sys"]
    assert "whole device" in msg and "board member" not in msg and "OFF the home network" in msg
    go(box, now=2000.0 + 30 * 60 + 1)
    assert nft.rules() == [] and not nft.tables and not (box["tmp"] / f"run/exclude-{tag}.json").exists()
    assert box["sys"].count(["try-restart", "ctdc-sniwatch-capture.service"]) == 2


def test_the_minute_pass_puts_back_what_a_reload_removed_and_skips_an_unloaded_table(box):
    nft = FakeNft(loaded={"ctdc_dnsleak", "ctdc_uplink_meter"})               # dnslock and exitnode not loaded
    box["c"]["_nft_runner"] = nft
    open_(box, "travel")
    assert set(k[0] for k, v in nft.chains.items() if v) == {"ctdc_dnsleak", "ctdc_uplink_meter"}
    nft.chains[("ctdc_dnsleak", "pre_dns")] = []                              # the daily reload flushed it
    nft.tables.clear()                                                        # a reboot without the boot table
    (box["tmp"] / f"run/exclude-{tag_a(box)}.json").unlink()                 # /run after a reboot
    go(box, now=2100.0)
    assert len(nft.chains[("ctdc_dnsleak", "pre_dns")]) == 2 and nft.tables
    assert (box["tmp"] / f"run/exclude-{tag_a(box)}.json").exists()
    eg = ledger(box)["windows"]["alpha"]["egress"]
    assert eg["reinstalled"][0]["at"] == 2100.0 and eg["reinstalled"][0]["sha256"] == eg["sha256"]
    assert [u for t, u in box["sent"] if "egress refusal was missing" in t] == [True]
    n = len(nft.calls)
    go(box, now=2160.0)
    assert not any(a == ["-f", "-"] for a, _ in nft.calls[n:])                # all in place: nothing rewritten


def test_a_stray_rule_file_or_table_never_outlives_its_window(box):
    nft = box["nft"]
    nft.chains[("ctdc_dnsleak", "forward_main")].append((7, 'ip saddr 100.64.0.13 accept comment "ctdc-privwin '
                                                            'dev-00000000aa"'))
    nft.tables["ctdc_privwin_dev_00000000aa"] = "table inet ctdc_privwin_dev_00000000aa {\n}\n"
    (box["tmp"] / "run").mkdir()
    (box["tmp"] / "run/exclude-dev-00000000aa.json").write_text(json.dumps({"tag": "dev-00000000aa",
                                                                          "ips": ["100.64.0.13"], "start": 1.0}))
    go(box, now=2000.0)
    assert nft.rules() == [] and not nft.tables and not list((box["tmp"] / "run").glob("exclude-*"))


def test_a_login_change_closes_bypass_at_once_and_the_new_login_is_held(box):
    open_(box, "bypass")
    go(box, now=2100.0, nodekey="nodekey:a-other", user_a="other@example.com")
    assert not ledger(box).get("windows") and box["nft"].rules() == [] and not box["nft"].tables
    closing = [(t, u) for t, u in box["sent"] if "CLOSED (bypass, login changed)" in t]
    assert closing and closing[0][1] is True and "HELD" in closing[0][0]
    assert (box["tmp"] / "s/rebind/alpha").exists()                           # not accepted as a window re-login


def test_the_same_login_may_relogin_inside_a_travel_window(box):
    open_(box, "travel")
    r = go(box, now=2100.0, nodekey="nodekey:a-hotel")
    assert ledger(box)["windows"]["alpha"]["accepted"] == 1 and r["gate"] == 0


def test_bypass_and_travel_keep_only_time_user_tag_approval_reason_and_proof(box):
    open_(box, "travel", reason="board meeting over VPN in transit")
    w = ledger(box)["windows"]["alpha"]
    assert set(w) == {"tier", "start", "end", "user", "approval", "reason", "bp", "ips", "accepted", "egress"}
    assert set(w["egress"]) == {"table", "sha256", "installed_at"}
    assert w["user"] == USER_A and w["reason"] == "board meeting over VPN in transit"
    assert w["approval"] == "operator (device+user line 4, class exec)"
    go(box, now=2000.0 + 1440 * 60 + 1)
    e = ledger(box)["window_log"][-1]
    assert set(e) == {"tag", "tier", "start", "end", "closed", "event", "why", "accepted", "user", "approval", "reason",
                      "egress"}
    assert e["tag"] == tag_a(box) and e["reason"].startswith("board meeting")
    sent = " ".join(t for t, _ in box["sent"])
    assert "board meeting" not in sent and USER_A not in sent and "alpha" not in sent and "100.64" not in sent


def test_travel_has_its_own_limit_and_a_lockdown_closes_it_urgently(box):
    led = ledger(box)
    led["windows"] = {"x1": {"tier": "captive", "end": 9e9}, "x2": {"tier": "open", "end": 9e9}}
    save(box, led)
    open_(box, "travel")                                                       # two others open: travel still opens
    led = ledger(box)
    led["windows"].pop("alpha")
    led["windows"]["x3"] = {"tier": "travel", "end": 9e9}
    save(box, led)
    box["c"]["TRAVEL_MAX_CONCURRENT"] = "1"
    with pytest.raises(da.WindowError, match="TRAVEL_MAX_CONCURRENT"):
        open_(box, "travel")
    box["c"]["TRAVEL_MAX_CONCURRENT"] = "4"
    save(box, {**led, "windows": {}})
    box["nft"].chains = FakeNft().chains
    box["nft"].tables.clear()
    open_(box, "travel", now=3000.0)
    led = ledger(box)
    led["lockdown"] = {"start": 3050.0, "nodekeys": {}}
    save(box, led)
    go(box, now=3100.0, verify=lambda *a: False)
    assert [u for t, u in box["sent"] if "CLOSED (travel, lockdown)" in t] == [True]
    assert box["nft"].rules() == [] and not box["nft"].tables


def test_one_bypass_on_the_box(box):
    led = ledger(box)
    led["windows"] = {"x1": {"tier": "bypass", "end": 9e9}}
    save(box, led)
    with pytest.raises(da.WindowError, match="1 bypass window"):
        open_(box, "bypass")


def test_a_quiet_reminder_an_hour_before_travel_ends(box):
    open_(box, "travel", minutes="120", now=2000.0)
    go(box, now=2000.0 + 50 * 60)
    assert not [t for t, _ in box["sent"] if "closes at" in t]
    go(box, now=2000.0 + 61 * 60)
    go(box, now=2000.0 + 62 * 60)
    rem = [(t, u) for t, u in box["sent"] if "travel window closes at" in t]
    assert len(rem) == 1 and rem[0][1] is False


def test_a_quarantined_device_gets_no_bypass(box):
    box["nft"].quar = "set quar4 { type ipv4_addr; elements = { 100.64.0.11 } }"
    with pytest.raises(da.WindowError, match="quarantine"):
        open_(box, "bypass")
    box["nft"].quar = "set quar4 { type ipv4_addr; elements = { 100.64.0.13 } }"
    open_(box, "bypass")


# -- what bypass proves: the box refuses to carry the device off the tailnet ------------------------------------------
def test_egress_is_refused_for_exactly_that_device_and_only_during_the_window(box):
    nft, tag = box["nft"], tag_a(box)
    open_(box, "bypass")
    t = nft.tables[da.bp_table(tag)]
    assert "ip saddr { 100.64.0.11 } ip daddr != 100.64.0.0/10 drop" in t
    assert "ip daddr { 100.64.0.11 } ip saddr != 100.64.0.0/10 drop" in t
    assert "ip6 saddr { 2001:db8::11 } ip6 daddr != fd7a:115c:a1e0::/48 drop" in t
    assert "priority filter - 30" in t and "tcp dport 2242 accept" in t and "saddr { 100.64.0.11 } reject" in t
    assert "100.64.0.12" not in t                                              # the other device is untouched
    assert "masquerade" not in t and "counter" not in t and " log " not in t  # no NAT, no counters, no log lines
    go(box, now=2100.0)
    assert da.bp_table(tag) in (box["tmp"] / "boot.nft").read_text()          # in place at a reboot too
    go(box, now=2000.0 + 30 * 60 + 1)
    assert da.bp_table(tag) not in nft.tables and da.bp_table(tag) not in (box["tmp"] / "boot.nft").read_text()


def test_the_egress_proof_is_recorded_at_open_and_at_close(box):
    open_(box, "travel", now=2000.0)
    eg = ledger(box)["windows"]["alpha"]["egress"]
    text = box["nft"].tables[eg["table"]]
    assert eg["sha256"] == hashlib.sha256(text.encode()).hexdigest() and eg["installed_at"] == 2000.0
    da.window_main(box["c"], ["close", "alpha"])
    e = ledger(box)["window_log"][-1]["egress"]
    assert e["sha256"] == e["sha256_close"] == hashlib.sha256(text.encode()).hexdigest()
    assert e["installed_at"] == 2000.0 and e["removed_at"] > 2000.0 and e["table"] == da.bp_table(tag_a(box))


def test_the_home_network_notice_fires_once_with_the_tag_only(box, monkeypatch):
    box["c"]["HOME_LAN_NETS"] = "10.x.x.x/24"
    open_(box, "travel")
    st = json.loads(STATUS)
    st["Peer"]["a"]["CurAddr"] = "10.x.x.x:41641"
    monkeypatch.setitem(globals(), "STATUS", json.dumps(st))
    go(box, now=2100.0)
    go(box, now=2160.0)
    home = [(t, u) for t, u in box["sent"] if "device on home network" in t]
    assert home == [(f"{tag_a(box)}: device on home network during travel", True)]


def test_home_nets_auto_reads_the_box_own_private_networks(box):
    box["c"]["_ip_runner"] = lambda: json.dumps([
        {"ifname": "lo", "addr_info": [{"local": "127.0.0.1", "prefixlen": 8}]},
        {"ifname": "tailscale0", "addr_info": [{"local": "100.64.0.1", "prefixlen": 32}]},
        {"ifname": "eth0", "addr_info": [{"local": "10.x.x.x", "prefixlen": 24}]},
        {"ifname": "wwan0", "addr_info": [{"local": "192.0.2.10", "prefixlen": 24}]}])
    nets = da.home_nets(box["c"])
    assert [str(n) for n in nets] == ["10.x.x.x/24"]
    assert da.on_home_network(box["c"], {"endpoint": "10.x.x.x"}, nets)
    assert not da.on_home_network(box["c"], {"endpoint": ""}, nets)
    assert not da.on_home_network(box["c"], {"endpoint": "198.51.100.7"}, nets)


# -- a device opens its own window (the release gate files it, the root pass opens it) --------------------------------
def request(box, host="alpha", tier="travel", minutes=None, at=2000.0, approval=""):
    d = box["tmp"] / "s/window-requests"
    d.mkdir(parents=True, exist_ok=True)
    (d / host).write_text(json.dumps({"tier": tier, "minutes": minutes, "at": at, "approval": approval}))


def result(box, host="alpha"):
    return json.loads((box["tmp"] / f"s/window-results/{host}").read_text())


def receipt(box, rid="appr1", at=2000.0, host="alpha"):
    (box["tmp"] / "signers").write_text("operator ssh-ed25519 AAAA\n")
    d = box["tmp"] / "s/receipts"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"window-{host}").write_text(json.dumps({
        "id": rid, "kind": "device-access", "requester": "device:x", "expires_at": at + 900,
        "command": json.dumps({"type": "device-access", "what": "window", "host": host}),
        "command_pattern": f"device-access-window-{host}", "resolved_by": "operator",
        "resolution_sig": base64.b64encode(b"sig").decode(), "resolved_at": at + 5}))


def test_a_self_opened_travel_window_needs_no_signature_in_this_class(box):
    request(box, at=2000.0)
    go(box, now=2010.0)
    assert result(box)["ok"] and ledger(box)["windows"]["alpha"]["approval"].startswith("self (device+user line 4")
    assert any(f"Self-opened by {tag_a(box)}" in t for t, _ in box["sent"])
    assert not (box["tmp"] / "s/window-requests/alpha").exists()


def test_a_self_bypass_needs_a_verified_signature_used_once(box):
    request(box, tier="bypass", at=2000.0)
    go(box, now=2010.0)
    assert not result(box)["ok"] and "signature" in result(box)["text"]
    receipt(box, at=2000.0)
    request(box, tier="bypass", at=2000.0, approval="appr1")
    go(box, now=2020.0, verify=lambda *a: True)
    assert result(box)["ok"] and ledger(box)["windows"]["alpha"]["approval"].startswith("signed appr1 (self")
    da.window_main(box["c"], ["close", "alpha"])
    request(box, tier="bypass", at=2000.0, approval="appr1")                 # the same receipt again
    go(box, now=2030.0, verify=lambda *a: True)
    assert not result(box)["ok"] and not ledger(box).get("windows")


def test_self_requests_are_refused_when_old_over_the_class_or_not_allowed(box):
    request(box, at=1000.0)
    go(box, now=2000.0)
    assert "too old" in result(box)["text"]
    request(box, host="bravo", tier="travel", at=2000.0)
    go(box, now=2010.0)
    assert not result(box, "bravo")["ok"] and "does not allow travel" in result(box, "bravo")["text"]
    request(box, host="bravo", tier="open", minutes="31", at=2000.0)
    go(box, now=2020.0)
    assert "1-30" in result(box, "bravo")["text"]
    (box["tmp"] / "policy.conf").write_text(POLICY.replace("max_min=30 self=yes\nclass exec", "max_min=30\nclass exec"))
    request(box, host="bravo", tier="captive", at=2000.0)
    go(box, now=2030.0)
    assert "does not let a device" in result(box, "bravo")["text"]


# -- the SNI watch and the gate --------------------------------------------------------------------------------------
sspec = importlib.util.spec_from_file_location("sni_win", REPO / "config/sni-watch/sni_watch.py")
sni = importlib.util.module_from_spec(sspec); sspec.loader.exec_module(sni)


def test_the_sni_capture_leaves_a_bypass_device_out(tmp_path):
    c = {"ports": [443], "client_nets": ["100.64.0.0/10"], "exclude_src": []}
    assert "not src host" not in sni.render_bpf(c, tmp_path)
    (tmp_path / "exclude-dev-00000000aa.json").write_text(json.dumps({"tag": "dev-00000000aa",
                                                                     "ips": ["100.64.0.11", "2001:db8::11"],
                                                                     "start": 50.0}))
    bpf = sni.render_bpf(c, tmp_path)
    assert "and not src host 100.64.0.11" in bpf and "and not src host 2001:db8::11" in bpf
    rows_ = [{"client": "100.64.0.11", "ts": 40.0}, {"client": "100.64.0.11", "ts": 60.0},
             {"client": "100.64.0.12", "ts": 60.0}]
    assert sni.drop_privwin(rows_, tmp_path) == [rows_[0], rows_[2]]


def test_the_gate_files_a_self_request_only_after_the_tailnet_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("DEVICE_RELEASE_PINS", str(tmp_path / "pins"))
    monkeypatch.setenv("DEVICE_ACCESS_DIR", str(tmp_path / "access"))
    monkeypatch.setenv("DEVICE_RELEASE_LOCK_DIR", str(tmp_path / "locks"))
    (tmp_path / "pins").write_text("alpha mkey:a1\n")
    gspec = importlib.util.spec_from_file_location("gate_win", REPO / "scripts/device-release-gate.py")
    gate = importlib.util.module_from_spec(gspec); gspec.loader.exec_module(gate)
    monkeypatch.setattr(gate, "say", lambda m: None)
    locks = []
    monkeypatch.setattr(gate, "lock", lambda h, why, notify=None: locks.append(why))
    who = lambda m: (lambda cmd: json.dumps({"Node": {"Machine": m}, "UserProfile": {"LoginName": USER_A}}))
    assert gate.window_self("alpha", "travel", None, client_ip="100.64.0.11", whois_runner=who("mkey:zz"),
                            precheck=lambda *a: (False, "")) == 7 and locks
    assert not (tmp_path / "access/window-requests/alpha").exists()
    assert gate.window_self("alpha", "travel", None, client_ip="100.64.0.11", whois_runner=who("mkey:a1"),
                            precheck=lambda *a: (False, "")) == 0
    r = json.loads((tmp_path / "access/window-requests/alpha").read_text())
    assert r["tier"] == "travel" and r["approval"] == ""
    assert gate.window_self("alpha", "travel", None, client_ip="100.64.0.11", whois_runner=who("mkey:a1"),
                            precheck=lambda *a: (False, "refused by policy")) == 9
    pol = tmp_path / "policy.conf"
    pol.write_text(POLICY)
    monkeypatch.setattr(gate, "WINDOW_POLICY", pol)
    monkeypatch.setattr(gate, "dev_tag", lambda h: "dev-0000000000")
    assert gate.window_precheck("alpha", "bypass", None, "100.64.0.11", who("mkey:a1")) == (True, "")
    assert gate.window_precheck("alpha", "travel", None, "100.64.0.11", who("mkey:a1")) == (False, "")
    _, why = gate.window_precheck("bravo", "travel", None, "100.64.0.11", who("mkey:a1"))
    assert "does not allow travel" in why
