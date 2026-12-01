#!/usr/bin/env python3
###############################################################################
#   Copyright (C) 2026 Shane Daley, M0VUB <shane@freestar.network>
#
#   This program is free software; you can redistribute it and/or modify
#   it under the terms of the GNU General Public License as published by
#   the Free Software Foundation; either version 3 of the License, or
#   (at your option) any later version.
#
#   This program is distributed in the hope that it will be useful,
#   but WITHOUT ANY WARRANTY; without even the implied warranty of
#   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#   GNU General Public License for more details.
#
#   You should have received a copy of the GNU General Public License
#   along with this program; if not, write to the Free Software Foundation,
#   Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301  USA
###############################################################################
"""IPSC2-style dashboard sidecar for RYSEN / System X.

Connects to the RYSEN TCP report socket (default :4321), keeps an in-memory
table of peers / bridges / last heard, and serves a static IPSC2-lookalike
UI plus JSON at /api/*.
"""

from __future__ import annotations

import configparser
import csv
import json
import logging
import os
import sys
from collections import deque
from pathlib import Path
from pickle import loads
from time import localtime, strftime, time

from twisted.internet import reactor, task
from twisted.internet.threads import deferToThread
from twisted.internet.protocol import ReconnectingClientFactory
from twisted.protocols.basic import NetstringReceiver
from twisted.web.resource import Resource
from twisted.web.server import Site
from twisted.web.static import File

NetstringReceiver.MAX_LENGTH = 5_000_000

OPCODE = {
    "CONFIG_SND": "\x01",
    "BRIDGE_SND": "\x03",
    "LINK_EVENT": "\x06",
    "BRDG_EVENT": "\x07",
    "SERVER_INFO_SND": "\x08",
}

UNIT_DATA_LASTHEARD_TYPES = frozenset(("UNIT DATA HEADER", "UNIT CSBK"))
BRIDGE_DATA_SILENT_TYPES = frozenset((
    "UNIT DATA",
    "UNIT VCSBK 1/2 DATA BLOCK",
    "UNIT VCSBK 3/4 DATA BLOCK",
    "DATA HEADER",
    "OTHER DATA",
    "VCSBK 1/2 DATA BLOCK",
    "VCSBK 3/4 DATA BLOCK",
))
UNIT_SMS_RECENT = {}
UNIT_SMS_DEDUPE_SECS = 30

ROUTING_MASTER_MODES = ("MASTER", "IPSC", "HYTERA")
HERE = Path(__file__).resolve().parent
WEB_DIR = HERE / "web"
VERSION_FILE = HERE / "VERSION"


def dash_version():
    try:
        text = VERSION_FILE.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError):
        text = "0.1.2rc.1"
    if not text:
        text = "0.1.2rc.1"
    if text.lower().startswith("v"):
        return text
    return f"v{text}"


logger = logging.getLogger("ipsc2mon")

CONFIG = {}
BRIDGES = {}
CTABLE = {"MASTERS": {}, "PEERS": {}, "OPENBRIDGES": {}}
LASTHEARD = deque(maxlen=70)
STREAM_RSSI = {}
ACTIVE = {}
HANG = {}
ENDED_SID = {}
ENDED_KEY = {}
DYNAMIC = {}
HANG_SECS = 4
ACTIVE_MAX_SECS = 180
END_GUARD_SECS = 3
UA_TIMER_DEFAULT = 10
DIAL_SERVICE = frozenset(("0", "9", "4000", "5000"))
RYSEN_VERSION = ""
CONFIG_RX = ""
CONNECTED = False
STARTED = time()
LAST_RX = 0.0
REPORT_STALE_SECS = 180
SITE = {}
REPORT_FACTORY = None
ALIASES = {"peer": {}, "sub": {}, "tg": {}}
ALIAS_STAMPS = {}
ALIAS_MIN_BYTES = 32
ALIAS_RELOAD_PENDING = False


def int_id(value):
    if isinstance(value, int):
        return value
    if isinstance(value, bytes):
        return int.from_bytes(value, "big")
    return int(value)


def bytes_4(value):
    return int(value).to_bytes(4, "big")


def field_str(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").rstrip("\x00").strip()
    if value is None:
        return ""
    return str(value).rstrip("\x00").strip()


def load_cfg(path):
    parser = configparser.ConfigParser()
    parser.read(path, encoding="utf-8")
    rows = max(10, parser.getint("SITE", "LASTHEARD_ROWS", fallback=70))
    global LASTHEARD
    LASTHEARD = deque(LASTHEARD, maxlen=rows)
    return {
        "rysen_host": parser.get("RYSEN", "HOST", fallback="127.0.0.1"),
        "rysen_port": parser.getint("RYSEN", "PORT", fallback=4321),
        "web_host": parser.get("WEB", "HOST", fallback="0.0.0.0"),
        "web_port": parser.getint("WEB", "PORT", fallback=8088),
        "theme": parser.get("WEB", "THEME", fallback="de").strip().lower() or "de",
        "title": parser.get("SITE", "TITLE", fallback="System X"),
        "contact_name": parser.get("SITE", "CONTACT_NAME", fallback=""),
        "contact_country": parser.get("SITE", "CONTACT_COUNTRY", fallback="United Kingdom"),
        "contact_email": parser.get("SITE", "CONTACT_EMAIL", fallback=""),
        "selfcare_url": parser.get("SITE", "SELFCARE_URL", fallback="/dashboard/sslogin.php").strip(),
        "files_path": parser.get("FILES", "PATH", fallback="./data"),
        "peer_file": parser.get("FILES", "PEER_FILE", fallback="peer_ids.json"),
        "sub_file": parser.get("FILES", "SUBSCRIBER_FILE", fallback="user.csv"),
        "tg_file": parser.get("FILES", "TGID_FILE", fallback="talkgroup_ids.json"),
        "log_level": parser.get("LOGGER", "LEVEL", fallback="INFO"),
    }


def now_stamp():
    return strftime("%Y-%m-%d %H:%M:%S", localtime())


def time_since(ts):
    try:
        elapsed = int(time()) - int(ts)
    except (TypeError, ValueError):
        return ""
    if elapsed < 0:
        elapsed = 0
    minutes, seconds = divmod(elapsed, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def comma_tg_list(value):
    if not value or value is False:
        return []
    parts = value if isinstance(value, (list, tuple)) else str(value).split(",")
    out, seen = [], set()
    for part in parts:
        part = str(part).strip()
        if part.isdigit() and part not in seen:
            seen.add(part)
            out.append(part)
    return out


def numbered_slots_from_options(options_value):
    """Return TS1/TS2 lists plus 1-9 slot maps from Homebrew OPTIONS."""
    ts1, ts2 = [], []
    numbered1, numbered2 = {}, {}
    extra = {}
    if not options_value:
        return ts1, ts2, numbered1, numbered2, extra
    text = field_str(options_value)
    for part in text.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = key.strip().upper()
        value = value.strip()
        if key in ("TS1", "TS1_STATIC"):
            ts1 = comma_tg_list(value)
        elif key in ("TS2", "TS2_STATIC"):
            ts2 = comma_tg_list(value)
        elif len(key) == 5 and key[3] == "_" and key[4].isdigit():
            idx = int(key[4])
            tgs = comma_tg_list(value)
            if key.startswith("TS1"):
                numbered1[idx] = tgs
            elif key.startswith("TS2"):
                numbered2[idx] = tgs
        elif key in (
            "REFLECTOR", "START_REF", "REF", "START",
            "DIAL", "STARTREF", "DEFAULT_REFLECTOR",
            "TIMER", "RELINKTIME", "DEFAULT_UA_TIMER",
        ):
            extra[key] = value
    if numbered1:
        ts1 = [tg for idx in range(1, 10) for tg in numbered1.get(idx, [])]
    if numbered2:
        ts2 = [tg for idx in range(1, 10) for tg in numbered2.get(idx, [])]
    return comma_tg_list(ts1), comma_tg_list(ts2), numbered1, numbered2, extra


def pick_dial_option(extra, keys):
    for key in keys:
        val = extra.get(key)
        if val and val not in ("0", "9"):
            return val
    return ""


def pick_ua_timer(extra):
    for key in ("TIMER", "RELINKTIME", "DEFAULT_UA_TIMER"):
        val = extra.get(key)
        if val is None or val == "":
            continue
        try:
            return max(0, int(val))
        except (TypeError, ValueError):
            continue
    return UA_TIMER_DEFAULT


def sticky_flag_from_options(options_value):
    """True/False if STICKY= is present and valid, else None."""
    if not options_value:
        return None
    text = field_str(options_value)
    for part in text.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        key, value = part.split("=", 1)
        if key.strip().upper() != "STICKY":
            continue
        low = value.strip().lower()
        if low in ("1", "true", "yes"):
            return True
        if low in ("0", "false", "no"):
            return False
        return None
    return None


def peer_sticky_enabled(syscfg, peer_conf=None, ts1_static=None, ts2_static=None):
    """Same rule as RYSEN: statics disable sticky; peer STICKY overrides system."""
    if ts1_static or ts2_static:
        return False
    flag = sticky_flag_from_options((peer_conf or {}).get("OPTIONS"))
    if flag is not None:
        return flag
    if peer_conf is not None and "STICKY" in peer_conf:
        return bool(peer_conf["STICKY"])
    return bool((syscfg or {}).get("STICKY_TG", False))


def peer_ua_map(peer_conf):
    """Per-slot UA from CONFIG_SND, or None when this master does not publish it."""
    if not peer_conf or "UA" not in peer_conf:
        return None
    ua = peer_conf.get("UA")
    if not isinstance(ua, dict):
        return {}
    out = {}
    for key, row in ua.items():
        try:
            slot = int(key)
        except (TypeError, ValueError):
            continue
        if not isinstance(row, dict):
            continue
        tgid = row.get("TGID")
        if tgid in (None, "", 0):
            continue
        try:
            out[slot] = {"TGID": int(tgid), "EXPIRES": row.get("EXPIRES")}
        except (TypeError, ValueError):
            continue
    return out


def lookup_peer_conf(syscfg, peer_id):
    peers = (syscfg or {}).get("PEERS") or {}
    if peer_id in peers:
        return peers[peer_id]
    try:
        raw = bytes_4(int_id(peer_id))
        if raw in peers:
            return peers[raw]
    except (TypeError, ValueError, OverflowError):
        pass
    return {}


def peer_own_options(syscfg, peer_id):
    if peer_id is not None:
        peer = (syscfg.get("PEERS") or {}).get(peer_id) or {}
        options = peer.get("OPTIONS")
        if options:
            return options
        if syscfg.get("MODE") == "MASTER":
            return ""
    return syscfg.get("OPTIONS") or ""


def alias_call(radio_id, kind="sub"):
    try:
        rid = int(radio_id)
    except (TypeError, ValueError):
        return str(radio_id or "")
    rec = ALIASES[kind].get(rid)
    if not rec:
        return str(rid)
    if isinstance(rec, dict):
        return rec.get("CALLSIGN") or rec.get("NAME") or str(rid)
    return str(rec)


def alias_name(radio_id, kind="sub"):
    try:
        rid = int(radio_id)
    except (TypeError, ValueError):
        return ""
    rec = ALIASES[kind].get(rid)
    if isinstance(rec, dict):
        return rec.get("NAME") or rec.get("CITY") or ""
    return ""


def alias_tg(tgid):
    try:
        tid = int(tgid)
    except (TypeError, ValueError):
        return ""
    rec = ALIASES["tg"].get(tid)
    if isinstance(rec, dict):
        return rec.get("NAME") or rec.get("CALLSIGN") or ""
    if rec:
        return str(rec)
    return ""


def _alias_base():
    base = Path(SITE.get("files_path") or "./data")
    if not base.is_absolute():
        base = HERE / base
    return base


def _alias_paths():
    base = _alias_base()
    return {
        "peer": base / (SITE.get("peer_file") or "peer_ids.json"),
        "tg": base / (SITE.get("tg_file") or "talkgroup_ids.json"),
        "sub": _subscriber_path(base, SITE.get("sub_file") or "user.csv"),
    }


def _path_stamp(path):
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def load_alias_files(cfg):
    reload_alias_files(force=True)


def reload_alias_files(force=False):
    global ALIAS_RELOAD_PENDING
    if not SITE:
        return
    paths = _alias_paths()
    jobs = []
    for kind, path in paths.items():
        stamp = _path_stamp(path)
        if stamp is None or stamp[1] < ALIAS_MIN_BYTES:
            continue
        if force or ALIAS_STAMPS.get(kind) != stamp:
            jobs.append((kind, path, stamp))
    if not jobs:
        return
    if force:
        changed = False
        for kind, path, stamp in jobs:
            if _apply_alias_file(kind, path):
                ALIAS_STAMPS[kind] = stamp
                changed = True
        if changed:
            _refresh_call_fields()
        return
    if ALIAS_RELOAD_PENDING:
        return
    ALIAS_RELOAD_PENDING = True
    deferToThread(_reload_aliases_worker, jobs).addCallback(
        _commit_alias_reload
    ).addErrback(_alias_reload_failed)


def _load_alias_file(kind, path):
    dest = {}
    if kind == "sub":
        count = _load_subscriber_file(path, dest)
        label = "subscriber"
    else:
        count = _load_json_aliases(path, dest)
        label = kind
    return count, dest, label


def _reload_aliases_worker(jobs):
    """Parse changed alias files off the reactor thread."""
    return [
        (kind, path, stamp, *_load_alias_file(kind, path))
        for kind, path, stamp in jobs
    ]


def _commit_alias_reload(results):
    global ALIAS_RELOAD_PENDING
    ALIAS_RELOAD_PENDING = False
    changed = False
    for kind, path, stamp, count, dest, label in results:
        if count:
            ALIASES[kind] = dest
            ALIAS_STAMPS[kind] = stamp
            logger.info("Loaded %s %s aliases from %s", count, label, path.name)
            changed = True
        else:
            logger.info(
                "Keeping %s %s aliases; %s is empty or not ready",
                len(ALIASES[kind]),
                label,
                path.name,
            )
    if changed:
        _refresh_call_fields()


def _alias_reload_failed(failure):
    global ALIAS_RELOAD_PENDING
    ALIAS_RELOAD_PENDING = False
    logger.warning("Alias reload failed: %s", failure.getErrorMessage())


def _apply_alias_file(kind, path):
    count, dest, label = _load_alias_file(kind, path)
    if count:
        ALIASES[kind] = dest
        logger.info("Loaded %s %s aliases from %s", count, label, path.name)
        return True
    logger.info(
        "Keeping %s %s aliases; %s is empty or not ready",
        len(ALIASES[kind]),
        label,
        path.name,
    )
    return False


def _refresh_call_fields():
    for rec in LASTHEARD:
        rec["call"] = alias_call(rec.get("id"), "sub")
        if rec.get("kind") in ("unit", "data") and rec.get("dest"):
            rec["dest_call"] = alias_call(rec.get("dest"), "sub")
            rec["alias"] = alias_name(rec.get("dest"), "sub") or rec["dest_call"]
            if rec.get("kind") == "unit":
                rec["tg"] = f"PC {rec['dest_call']}"
        else:
            rec["alias"] = alias_name(rec.get("id"), "sub")
    for item in list(ACTIVE.values()) + list(HANG.values()):
        item["call"] = alias_call(item.get("radio_id"), "sub")
        if item.get("kind") == "unit":
            item["dest_call"] = alias_call(item.get("dest"), "sub")
        else:
            item["name"] = alias_tg(item.get("tg"))
    for _, peer in iter_peers():
        for ts in (1, 2):
            slot = peer.get(ts) or {}
            src = slot.get("SRC")
            if src:
                slot["CALL"] = alias_call(src, "sub")


def _subscriber_path(base, configured):
    chosen = base / configured if configured else None
    if chosen and chosen.is_file():
        return chosen
    for name in ("subscriber_ids.json", "user.csv"):
        candidate = base / name
        if candidate.is_file():
            return candidate
    return chosen or (base / "subscriber_ids.json")


def _records_from_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.info("Alias file %s skipped: %s", path, exc)
        return []
    if isinstance(data, dict):
        for key in ("rptrs", "users", "talkgroups", "results"):
            if key in data and isinstance(data[key], list):
                return data[key]
        if all(str(k).isdigit() for k in list(data)[:5] or [0]):
            return [{"id": k, "callsign": v} for k, v in data.items()]
    if isinstance(data, list):
        return data
    return []


def _load_json_aliases(path, dest):
    if not path.is_file():
        return 0
    for rec in _records_from_json(path):
        try:
            rid = int(rec.get("id") or rec.get("ID"))
        except (TypeError, ValueError, AttributeError):
            continue
        if not isinstance(rec, dict):
            dest[rid] = {"CALLSIGN": str(rec)}
            continue
        dest[rid] = {
            "CALLSIGN": rec.get("callsign") or rec.get("call_sign") or rec.get("CALLSIGN") or "",
            "NAME": rec.get("name") or rec.get("fname") or rec.get("NAME") or "",
            "CITY": rec.get("city") or "",
            "STATE": rec.get("state") or "",
        }
    return len(dest)


def _subscriber_call(rec):
    if not isinstance(rec, dict):
        return str(rec or "")
    return (
        rec.get("callsign")
        or rec.get("call_sign")
        or rec.get("CALLSIGN")
        or rec.get("name")
        or rec.get("NAME")
        or ""
    )


def _load_subscriber_file(path, dest):
    if not path or not path.is_file():
        return 0
    if path.suffix.lower() == ".json":
        for rec in _records_from_json(path):
            try:
                rid = int(rec.get("id") or rec.get("ID") or rec.get("RADIO_ID") or 0)
            except (TypeError, ValueError, AttributeError):
                continue
            call = _subscriber_call(rec)
            if rid > 0 and call:
                dest[rid] = call
        return len(dest)
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            reader = csv.DictReader(handle)
            for rec in reader:
                try:
                    rid = int(rec.get("RADIO_ID") or rec.get("RADIOID") or rec.get("id") or 0)
                except (TypeError, ValueError):
                    continue
                call = _subscriber_call(rec)
                if rid > 0 and call:
                    dest[rid] = call
        return len(dest)
    except Exception as exc:
        logger.info("Subscriber file %s skipped: %s", path, exc)
        return 0


def format_freq(value):
    text = field_str(value)
    if not text or text in ("0", "000000000"):
        return "", ""
    if text[:1] == "0" or text[:3] == "000":
        return "N/A", ""
    if text.isdigit() and len(text) >= 7:
        mhz = f"{text[:3]}.{text[3:7]}"
        return mhz, text
    try:
        hz = int(value)
        return f"{hz / 1_000_000:.4f}", str(hz)
    except (TypeError, ValueError):
        return text, text


def qrg_text(tx, rx, slots):
    tx_mhz, tx_raw = format_freq(tx)
    rx_mhz, rx_raw = format_freq(rx)
    if not tx_mhz or tx_mhz == "N/A":
        return "0.0000"
    offset = ""
    try:
        if tx_raw and rx_raw and tx_raw.isdigit() and rx_raw.isdigit():
            delta = (int(tx_raw) - int(rx_raw)) / 1_000_000
            if abs(delta) >= 0.05:
                offset = f"@{'+' if delta > 0 else ''}{delta:.1f}"
    except (TypeError, ValueError):
        offset = ""
    return f"{tx_mhz}{offset}"


def slots_label(value):
    text = field_str(value)
    if text in ("0",):
        return "NONE", "0", "DMO"
    if text in ("1", "2"):
        return text, text, "OPTIONS"
    if text == "3":
        return "Duplex", "3", "OPTIONS"
    return "Simplex", "4", "DMO"


def classify_peer(peer_id, peer):
    protocol = peer.get("PROTOCOL") or "HOMEBREW"
    pid = str(peer.get("RADIO_ID") or peer_id)
    rx = peer.get("RX_FREQ") or ""
    tx = peer.get("TX_FREQ") or ""
    if pid.isdigit() and len(pid) <= 4:
        return "service"
    if protocol in ("IPSC", "HYTERA"):
        return "repeater"
    if protocol == "OPENBRIDGE":
        return "bridge"
    if rx in ("N/A", "") and tx in ("N/A", ""):
        return "bridge"
    if len(pid) >= 7:
        return "hotspot"
    return "repeater"


def empty_slot():
    return {
        "TS": False,
        "TRX": "",
        "CALL": "",
        "SRC": "",
        "DEST": "",
        "TG": "",
        "SID": "",
        "RSSI": "",
        "TIMEOUT": 0,
        "TYPE": "",
        "UNIT_FROM": "",
        "UNIT_TO": "",
    }


def apply_peer_fields(peer_conf, peer_id):
    tx_mhz, _ = format_freq(peer_conf.get("TX_FREQ"))
    rx_mhz, _ = format_freq(peer_conf.get("RX_FREQ"))
    if peer_conf.get("PROTOCOL") == "HYTERA":
        try:
            tx_mhz = f"{int(peer_conf.get('TX_FREQ') or 0) / 1_000_000:.6f} MHz"
            rx_mhz = f"{int(peer_conf.get('RX_FREQ') or 0) / 1_000_000:.6f} MHz"
        except (TypeError, ValueError):
            tx_mhz = rx_mhz = "N/A"
    slots_name, slots_num, mode = slots_label(peer_conf.get("SLOTS", b"3"))
    radio_id = field_str(peer_conf.get("RADIO_ID")) or str(int_id(peer_id) if not isinstance(peer_id, int) else peer_id)
    callsign = field_str(peer_conf.get("CALLSIGN"))
    if not callsign or callsign == radio_id:
        callsign = alias_call(radio_id, "peer")
        if callsign == str(radio_id):
            callsign = field_str(peer_conf.get("CALLSIGN")) or radio_id
    location = field_str(peer_conf.get("LOCATION")) or alias_name(radio_id, "peer")
    color_code = field_str(peer_conf.get("COLOR_CODE"))
    if location and color_code and color_code not in ("0",):
        location = f"{location} ({color_code})"
    ts1, ts2, n1, n2, extra = numbered_slots_from_options(peer_conf.get("OPTIONS"))
    proto = field_str(peer_conf.get("PROTOCOL")) or "HOMEBREW"
    return {
        "ID": int_id(peer_id) if not isinstance(peer_id, int) else peer_id,
        "RADIO_ID": radio_id,
        "CALLSIGN": callsign,
        "LOCATION": location,
        "PROTOCOL": proto,
        "TX_FREQ": tx_mhz or "N/A",
        "RX_FREQ": rx_mhz or "N/A",
        "QRG": qrg_text(peer_conf.get("TX_FREQ"), peer_conf.get("RX_FREQ"), slots_num),
        "SLOTS": slots_name,
        "SLOTS_NUM": slots_num,
        "CONFIG": mode if (ts1 or ts2) else ("DMO" if slots_num == "4" else "OPTIONS"),
        "PACKAGE_ID": field_str(peer_conf.get("PACKAGE_ID")),
        "SOFTWARE_ID": field_str(peer_conf.get("SOFTWARE_ID")),
        "DESCRIPTION": field_str(peer_conf.get("DESCRIPTION")),
        "CONNECTION": field_str(peer_conf.get("CONNECTION")),
        "CONNECTED": time_since(peer_conf.get("CONNECTED") or 0),
        "CONNECTED_TS": peer_conf.get("CONNECTED") or 0,
        "TS1_STATIC": ts1,
        "TS2_STATIC": ts2,
        "TS1_SLOTS": n1,
        "TS2_SLOTS": n2,
        "REFLECTOR": pick_dial_option(extra, ("DIAL", "DEFAULT_REFLECTOR", "REFLECTOR", "REF")),
        "START_REF": pick_dial_option(extra, ("STARTREF", "START_REF", "START")),
        "UA_TIMER": pick_ua_timer(extra),
        "OPTIONS": field_str(peer_conf.get("OPTIONS")),
        1: empty_slot(),
        2: empty_slot(),
    }


def add_or_refresh_peer(store, peer_id, peer_conf):
    key = int_id(peer_id) if not isinstance(peer_id, int) else peer_id
    existing = store.get(key)
    slots = {}
    if existing:
        slots = {1: existing.get(1) or empty_slot(), 2: existing.get(2) or empty_slot()}
    row = apply_peer_fields(peer_conf, peer_id)
    if slots:
        row[1] = slots[1]
        row[2] = slots[2]
    store[key] = row
    return row


def build_hblink_table(config):
    CTABLE["MASTERS"].clear()
    CTABLE["PEERS"].clear()
    CTABLE["OPENBRIDGES"].clear()
    for name, data in config.items():
        if not data.get("ENABLED"):
            continue
        mode = data.get("MODE")
        if mode in ROUTING_MASTER_MODES:
            CTABLE["MASTERS"][name] = {"MODE": mode, "PEERS": {}}
            for peer_id, peer_conf in (data.get("PEERS") or {}).items():
                if field_str(peer_conf.get("CONNECTION")) != "YES":
                    continue
                add_or_refresh_peer(CTABLE["MASTERS"][name]["PEERS"], peer_id, peer_conf)
        elif mode == "OPENBRIDGE":
            CTABLE["OPENBRIDGES"][name] = {
                "NETWORK_ID": int_id(data.get("NETWORK_ID") or 0),
                "TARGET_IP": field_str(data.get("TARGET_IP")),
                "TARGET_PORT": data.get("TARGET_PORT"),
                "STREAMS": {},
            }
        elif mode in ("PEER", "XLXPEER"):
            CTABLE["PEERS"][name] = {
                "MODE": mode,
                "CALLSIGN": field_str(data.get("CALLSIGN")),
                "RADIO_ID": int_id(data.get("RADIO_ID") or 0),
                "LOCATION": field_str(data.get("LOCATION")),
                1: empty_slot(),
                2: empty_slot(),
            }


def update_hblink_table(config):
    if not CTABLE["MASTERS"] and not CTABLE["OPENBRIDGES"]:
        build_hblink_table(config)
        _apply_options(config)
        return
    seen_masters = set()
    for name, data in config.items():
        if not data.get("ENABLED") or data.get("MODE") not in ROUTING_MASTER_MODES:
            continue
        seen_masters.add(name)
        if name not in CTABLE["MASTERS"]:
            CTABLE["MASTERS"][name] = {"MODE": data.get("MODE"), "PEERS": {}}
        live = set()
        for peer_id, peer_conf in (data.get("PEERS") or {}).items():
            if field_str(peer_conf.get("CONNECTION")) != "YES":
                continue
            key = int_id(peer_id)
            live.add(key)
            add_or_refresh_peer(CTABLE["MASTERS"][name]["PEERS"], peer_id, peer_conf)
        for key in list(CTABLE["MASTERS"][name]["PEERS"]):
            if key not in live:
                del CTABLE["MASTERS"][name]["PEERS"][key]
    for name in list(CTABLE["MASTERS"]):
        if name not in seen_masters:
            del CTABLE["MASTERS"][name]
    _apply_options(config)
    clean_timeouts()
    prune_activity()


def _apply_options(config):
    for system, master in CTABLE["MASTERS"].items():
        syscfg = config.get(system) or {}
        for peer_id, peer in master["PEERS"].items():
            options = peer_own_options(syscfg, bytes_4(peer_id))
            ts1, ts2, n1, n2, extra = numbered_slots_from_options(options)
            if options:
                peer["OPTIONS"] = field_str(options)
            if ts1:
                peer["TS1_STATIC"] = ts1
            if ts2:
                peer["TS2_STATIC"] = ts2
            if n1:
                peer["TS1_SLOTS"] = n1
            if n2:
                peer["TS2_SLOTS"] = n2
            dial = pick_dial_option(extra, ("DIAL", "DEFAULT_REFLECTOR", "REFLECTOR", "REF"))
            start = pick_dial_option(extra, ("STARTREF", "START_REF", "START"))
            if dial:
                peer["REFLECTOR"] = dial
            if start:
                peer["START_REF"] = start
            peer["UA_TIMER"] = pick_ua_timer(extra)
            if ts1 or ts2:
                peer["CONFIG"] = "OPTIONS"
            peer_conf = lookup_peer_conf(syscfg, peer_id)
            ts1_static = ts1 if options else (peer.get("TS1_STATIC") or [])
            ts2_static = ts2 if options else (peer.get("TS2_STATIC") or [])
            peer["STICKY"] = peer_sticky_enabled(
                syscfg, peer_conf, ts1_static, ts2_static)
            sync_dynamic_from_ua(peer, peer_ua_map(peer_conf))


def clean_timeouts():
    timeout = time()
    for master in CTABLE["MASTERS"].values():
        for peer in master["PEERS"].values():
            for ts in (1, 2):
                slot = peer.get(ts) or {}
                if slot.get("TS") and timeout - float(slot.get("TIMEOUT") or 0) > 180:
                    peer[ts] = empty_slot()
    for system in list(CTABLE["OPENBRIDGES"]):
        streams = CTABLE["OPENBRIDGES"][system].get("STREAMS") or {}
        for sid, stream in list(streams.items()):
            ts = stream.get("TIMEOUT", 0) if isinstance(stream, dict) else (stream[3] if len(stream) > 3 else 0)
            if timeout - float(ts or 0) > 180:
                del streams[sid]


def hw_label(peer):
    proto = (peer.get("PROTOCOL") or "").upper()
    package = (peer.get("PACKAGE_ID") or "").upper()
    software = (peer.get("SOFTWARE_ID") or "").upper()
    kind = classify_peer(peer.get("ID"), peer)
    if proto == "IPSC" or "IPSC" in package or "MOTOROLA" in package:
        return "IPSC"
    if proto == "HYTERA" or "HYTERA" in package:
        return "HYT"
    if proto == "OPENBRIDGE" or kind == "bridge":
        return "OBP"
    if kind == "service":
        return "SVC"
    app = app_hw_from_ids(package, software)
    if app:
        return app
    if "MMDVM" in package or kind in ("hotspot", "repeater"):
        return "MMDVM"
    return "MMDVM"


def rptr_role(peer):
    kind = classify_peer(peer.get("ID"), peer)
    if kind == "hotspot":
        return "HOTSPOT"
    if kind == "bridge":
        return "REFL"
    return peer.get("CALLSIGN") or ""


def iter_peers():
    for system, master in CTABLE["MASTERS"].items():
        for peer in master["PEERS"].values():
            yield system, peer


def find_peer(peer_id):
    try:
        pid = int(peer_id)
    except (TypeError, ValueError):
        return None
    for _, peer in iter_peers():
        if is_source_peer(peer, pid):
            return peer
    return None


def peer_id_set(peer):
    ids = set()
    for value in (peer.get("ID"), peer.get("RADIO_ID")):
        if value is None or value == "":
            continue
        ids.add(str(value))
        try:
            ids.add(str(int(value)))
        except (TypeError, ValueError):
            pass
    return ids


def is_source_peer(peer, source):
    if source is None or source == "":
        return False
    return str(source) in peer_id_set(peer)


def slot_state(slot):
    trx = (slot or {}).get("TRX") or ""
    if trx in ("RX", "UNIT_RX"):
        return "rx"
    if trx in ("TX", "UNIT_TX"):
        return "tx"
    return ""


def ipsc2_call_info(item):
    if item.get("kind") == "unit":
        return ipsc2_unit_info(item)
    tg = str(item.get("tg") or "")
    name = item.get("name") or ""
    radio_id = item.get("radio_id") or ""
    call = item.get("call") or str(radio_id)
    if name:
        headline = f"{tg}/{name} ({radio_id})"
    else:
        headline = f"{tg} ({radio_id})"
    return f"{headline}\n{call}"


def ipsc2_unit_info(item):
    caller = item.get("call") or str(item.get("radio_id") or "")
    callee = item.get("dest_call") or str(item.get("dest") or "")
    dest_id = item.get("dest") or ""
    src_id = item.get("radio_id") or ""
    if item.get("role") == "to":
        return f"PC {caller} ({src_id})\n{callee}"
    return f"PC {callee} ({dest_id})\n{caller}"


def prune_hang():
    now = time()
    for key in list(HANG):
        if now >= float(HANG[key].get("until") or 0):
            HANG.pop(key, None)


def prune_ended():
    now = time()
    for store in (ENDED_SID, ENDED_KEY):
        for key in list(store):
            if now >= float(store[key]):
                store.pop(key, None)


def prune_activity():
    now = time()
    prune_ended()
    prune_dynamic()
    for key in list(ACTIVE):
        seen = float(ACTIVE[key].get("seen") or 0)
        if seen and now - seen > ACTIVE_MAX_SECS:
            ended = ACTIVE.pop(key)
            ended["until"] = now + HANG_SECS
            HANG[key] = ended
    prune_hang()


def _is_local_radio(peer_id):
    peer = find_peer(peer_id)
    if not peer:
        return False
    return classify_peer(peer.get("ID"), peer) in ("repeater", "hotspot")


def _slot_from_activity(peer, ts, items, hang):
    for item in items:
        if item.get("ts") != ts:
            continue
        is_source = is_source_peer(peer, item.get("peer"))
        if item.get("kind") == "unit":
            if not is_source:
                continue
            origin = item.get("role") != "to"
            if hang:
                state = "tx-hang" if origin else "rx-hang"
            else:
                state = "tx" if origin else "rx"
            return {
                "state": state,
                "info": ipsc2_unit_info(item),
                "cq": "",
                "tg": "",
                "show_tg": "",
                "kind": "unit",
            }
        tg = str(item.get("tg") or "")
        if not peer_holds_tg(peer, tg, ts) and not is_source:
            continue
        if hang:
            state = "rx-hang" if is_source else "tx-hang"
        else:
            state = "rx" if is_source else "tx"
        return {
            "state": state,
            "info": ipsc2_call_info(item),
            "cq": "CQ",
            "tg": tg,
            "show_tg": tg if is_source and tg else "",
        }
    return None


def mark_keyed_tg(static_text, keyed_tg):
    tg = str(keyed_tg or "").strip()
    if not tg:
        return static_text
    tokens = static_text.split()
    if tg in tokens:
        return static_text
    return (static_text + f" ({tg})").strip()


def peer_ua_timer(peer):
    try:
        return max(0, int(peer.get("UA_TIMER")))
    except (TypeError, ValueError):
        return UA_TIMER_DEFAULT


def dynamic_key(peer, ts):
    return (str(peer.get("ID") or peer.get("RADIO_ID") or ""), int(ts))


def sync_dynamic_from_ua(peer, ua_map):
    """CONFIG_SND UA is authoritative when the master publishes it."""
    if ua_map is None:
        return
    sticky = bool(peer.get("STICKY"))
    for ts in (1, 2):
        key = dynamic_key(peer, ts)
        row = ua_map.get(ts)
        if not row:
            DYNAMIC.pop(key, None)
            continue
        tg = str(row.get("TGID") or "").strip()
        static = [str(item) for item in (peer.get(f"TS{ts}_STATIC") or [])]
        if not tg or tg in DIAL_SERVICE or tg in static:
            DYNAMIC.pop(key, None)
            continue
        expires = row.get("EXPIRES")
        DYNAMIC[key] = {
            "tg": tg,
            "until": None if sticky or expires is None else float(expires),
        }


def remember_dynamic(peer, ts, tgid):
    tg = str(tgid or "").strip()
    key = dynamic_key(peer, ts)
    static = [str(item) for item in (peer.get(f"TS{ts}_STATIC") or [])]
    if not tg or tg in DIAL_SERVICE or tg in static:
        DYNAMIC.pop(key, None)
        return
    minutes = peer_ua_timer(peer)
    sticky = bool(peer.get("STICKY"))
    DYNAMIC[key] = {
        "tg": tg,
        "until": None if sticky or minutes == 0 else time() + minutes * 60,
    }


def peer_dynamic_tg(peer, ts):
    key = dynamic_key(peer, ts)
    item = DYNAMIC.get(key)
    if not item:
        return ""
    until = item.get("until")
    if until is not None and time() >= float(until):
        DYNAMIC.pop(key, None)
        return ""
    tg = str(item.get("tg") or "")
    static = [str(value) for value in (peer.get(f"TS{ts}_STATIC") or [])]
    if not tg or tg in static:
        DYNAMIC.pop(key, None)
        return ""
    return tg


def prune_dynamic():
    now = time()
    for key in list(DYNAMIC):
        until = DYNAMIC[key].get("until")
        if until is not None and now >= float(until):
            DYNAMIC.pop(key, None)


def peer_holds_tg(peer, tg, ts):
    tg = str(tg)
    static = [str(item) for item in (peer.get(f"TS{ts}_STATIC") or [])]
    if tg in static:
        return True
    return str(peer.get("REFLECTOR") or "") == tg


def activity_is_local(item):
    if item.get("kind") == "unit":
        return bool(find_peer(item.get("peer")))
    tg = item.get("tg")
    ts = item.get("ts")
    for _, peer in iter_peers():
        if is_source_peer(peer, item.get("peer")):
            return True
        if peer_holds_tg(peer, tg, ts):
            return True
    return False


def _activity_from_slot(peer, ts):
    slot = peer.get(ts) or {}
    if not slot.get("TS") or not slot.get("TRX"):
        return None
    if slot.get("TYPE") == "UNIT VOICE":
        origin = slot.get("TRX") == "UNIT_TX"
        item = {
            "kind": "unit",
            "role": "origin" if origin else "to",
            "call": slot.get("UNIT_FROM") or slot.get("CALL") or "",
            "radio_id": _unit_from_id(slot),
            "dest": _unit_to_id(slot),
            "dest_call": slot.get("UNIT_TO") or "",
        }
        if " (" in item["call"]:
            item["call"] = item["call"].split(" (", 1)[0]
        if " (" in item["dest_call"]:
            item["dest_call"] = item["dest_call"].split(" (", 1)[0]
        return {
            "state": "tx" if origin else "rx",
            "info": ipsc2_unit_info(item),
            "cq": "",
            "tg": "",
            "show_tg": "",
            "kind": "unit",
        }
    tg = str(slot.get("TG") or slot.get("DEST") or "")
    is_rx = slot.get("TRX") == "RX"
    item = {
        "tg": tg,
        "name": alias_tg(tg) if tg else "",
        "call": slot.get("CALL") or "",
        "radio_id": slot.get("SRC") or "",
    }
    return {
        "state": "rx" if is_rx else "tx",
        "info": ipsc2_call_info(item),
        "cq": "CQ",
        "tg": tg,
        "show_tg": tg if is_rx and tg else "",
    }


def _unit_from_id(slot):
    text = str(slot.get("UNIT_FROM") or "")
    if "(" in text and text.endswith(")"):
        try:
            return int(text[text.rfind("(") + 1:-1])
        except ValueError:
            pass
    return slot.get("SRC") or ""


def _unit_to_id(slot):
    dest = slot.get("DEST")
    if isinstance(dest, int):
        return dest
    text = str(slot.get("UNIT_TO") or "")
    if "(" in text and text.endswith(")"):
        try:
            return int(text[text.rfind("(") + 1:-1])
        except ValueError:
            pass
    return dest or ""


def slot_activity(peer, ts):
    slot_live = _activity_from_slot(peer, ts)
    if slot_live and slot_live.get("state") == "rx":
        return slot_live
    live = _slot_from_activity(peer, ts, ACTIVE.values(), hang=False)
    if live:
        return live
    if slot_live:
        return slot_live
    hung = _slot_from_activity(peer, ts, HANG.values(), hang=True)
    if hung:
        return hung
    return {"state": "", "info": "", "cq": "", "tg": "", "show_tg": ""}


def _unit_leg(action):
    if action in ("START", "END", "RSSI"):
        return "ORIGIN", action
    if action.startswith("TO "):
        return "TO", action[3:]
    if action.startswith("VIA "):
        return "VIA", action[4:]
    return None, None


def _lookup_peer(system, peer_id):
    master = CTABLE["MASTERS"].get(system)
    if not master:
        return None
    peer = master["PEERS"].get(peer_id)
    if peer:
        return peer
    for item in master["PEERS"].values():
        if is_source_peer(item, peer_id):
            return item
    return None


def _set_unit_slot(slot, role, stream_id, source_sub, destination, timeout):
    caller = alias_call(source_sub, "sub")
    callee = alias_call(destination, "sub")
    origin = role == "ORIGIN"
    actor_id = source_sub if origin else destination
    actor_call = caller if origin else callee
    other_id = destination if origin else source_sub
    other_call = callee if origin else caller
    slot.update({
        "TIMEOUT": timeout,
        "TS": True,
        "TYPE": "UNIT VOICE",
        "CALL": actor_call,
        "SRC": actor_id,
        "DEST": destination if origin else source_sub,
        "TG": f"PC {other_call}",
        "TRX": "UNIT_TX" if origin else "UNIT_RX",
        "SID": stream_id,
        "RSSI": "",
        "UNIT_FROM": f"{caller} ({source_sub})",
        "UNIT_TO": f"{callee} ({destination})",
    })


def _unit_activity_item(role, source_peer, source_sub, destination, time_slot, stream_id, timeout):
    return {
        "kind": "unit",
        "role": "origin" if role == "ORIGIN" else "to",
        "tg": "",
        "ts": time_slot,
        "call": alias_call(source_sub, "sub"),
        "radio_id": source_sub,
        "dest": destination,
        "dest_call": alias_call(destination, "sub"),
        "peer": source_peer,
        "name": "",
        "sid": stream_id,
        "seen": timeout,
    }


def _remember_unit_activity(role, source_peer, source_sub, destination, time_slot, stream_id, timeout):
    if role == "VIA":
        return
    key = f"unit:{stream_id}:{role}:{source_peer}:{time_slot}"
    HANG.pop(key, None)
    ACTIVE[key] = _unit_activity_item(
        role, source_peer, source_sub, destination, time_slot, stream_id, timeout)


def _end_unit_activity(stream_id, role, source_peer, time_slot, timeout):
    prefix = f"unit:{stream_id}:{role}:"
    ended = None
    key = None
    for item_key, item in list(ACTIVE.items()):
        if not str(item_key).startswith(prefix):
            continue
        if source_peer and not is_source_peer({"ID": item.get("peer"), "RADIO_ID": item.get("peer")}, source_peer):
            if str(item.get("peer")) != str(source_peer):
                continue
        ended = ACTIVE.pop(item_key)
        key = item_key
        break
    if ended is None:
        for item_key, item in list(ACTIVE.items()):
            if item.get("kind") == "unit" and str(item.get("sid") or "") == str(stream_id):
                if role and item.get("role") != ("origin" if role == "ORIGIN" else "to"):
                    continue
                ended = ACTIVE.pop(item_key)
                key = item_key
                break
    if ended:
        ended["until"] = timeout + HANG_SECS
        HANG[key] = ended


def _slot_is_stream(slot, stream_id):
    current = str(slot.get("SID") or "")
    return current == "" or current == str(stream_id)


def _apply_unit_phase(peer, time_slot, leg, phase, stream_id, source_sub,
                      destination, timeout, parts, source_peer):
    if not peer or time_slot not in peer:
        return
    slot = peer[time_slot]
    if phase == "START":
        _set_unit_slot(slot, leg, stream_id, source_sub, destination, timeout)
        _remember_unit_activity(
            leg, peer.get("ID") or peer.get("RADIO_ID") or source_peer, source_sub,
            destination, time_slot, stream_id, timeout)
    elif phase == "RSSI" and _slot_is_stream(slot, stream_id):
        slot["RSSI"] = _event_rssi(parts)
    elif phase == "END" and _slot_is_stream(slot, stream_id):
        peer[time_slot] = empty_slot()
        _end_unit_activity(stream_id, leg, source_peer, time_slot, timeout)


def unit_rts_update(parts):
    if len(parts) < 9:
        return
    action = parts[1]
    trx = parts[2]
    system = parts[3]
    stream_id = str(parts[4])
    try:
        source_peer = int(parts[5])
        source_sub = int(parts[6])
        time_slot = int(parts[7])
        destination = int(parts[8])
    except (TypeError, ValueError):
        return
    if time_slot not in (1, 2):
        return
    leg, phase = _unit_leg(action)
    if phase not in ("START", "END", "RSSI"):
        return
    timeout = time()

    if leg in ("ORIGIN", "TO"):
        if system in CTABLE["MASTERS"]:
            _apply_unit_phase(
                _lookup_peer(system, source_peer), time_slot, leg, phase,
                stream_id, source_sub, destination, timeout, parts, source_peer)
        if system in CTABLE["PEERS"]:
            _apply_unit_phase(
                CTABLE["PEERS"][system], time_slot, leg, phase,
                stream_id, source_sub, destination, timeout, parts, source_peer)

    if leg == "VIA" and system in CTABLE["OPENBRIDGES"]:
        streams = CTABLE["OPENBRIDGES"][system]["STREAMS"]
        if phase == "START":
            streams[stream_id] = {
                "TRX": trx,
                "TYPE": "UNIT VOICE",
                "ROLE": "OUT" if trx == "TX" else "IN",
                "CALL": alias_call(source_sub, "sub"),
                "SOURCE_ID": source_sub,
                "DEST": alias_call(destination, "sub"),
                "DEST_ID": destination,
                "TIMEOUT": timeout,
            }
        elif phase == "END":
            streams.pop(stream_id, None)


def rts_update(parts):
    if len(parts) < 9:
        return
    if parts[0] == "UNIT VOICE":
        unit_rts_update(parts)
        return
    call_type = parts[0]
    action = parts[1]
    trx = parts[2]
    system = parts[3]
    stream_id = str(parts[4])
    try:
        source_peer = int(parts[5])
        source_sub = int(parts[6])
        time_slot = int(parts[7])
        destination = int(parts[8])
    except (TypeError, ValueError):
        return
    if time_slot not in (1, 2):
        return
    timeout = time()
    call = alias_call(source_sub, "sub")
    if system in CTABLE["MASTERS"]:
        for peer_id, peer in CTABLE["MASTERS"][system]["PEERS"].items():
            slot = peer[time_slot]
            crx = "RX" if is_source_peer(peer, source_peer) else "TX"
            if action == "START":
                slot.update({
                    "TIMEOUT": timeout,
                    "TS": True,
                    "TYPE": call_type,
                    "CALL": call,
                    "SRC": source_sub,
                    "DEST": destination,
                    "TG": str(destination),
                    "TRX": crx,
                    "SID": stream_id,
                    "RSSI": _event_rssi(parts) if crx == "RX" else slot.get("RSSI", ""),
                    "UNIT_FROM": "",
                    "UNIT_TO": "",
                })
            elif action == "RSSI" and str(slot.get("SID") or "") == stream_id:
                if crx == "RX":
                    slot["RSSI"] = _event_rssi(parts)
            elif action == "END" and (
                not slot.get("SID")
                or str(slot.get("SID")) == stream_id
                or str(slot.get("DEST") or "") == str(destination)
            ):
                peer[time_slot] = empty_slot()
        if action in ("START", "RSSI") and trx == "RX":
            note_stream_rssi(stream_id, _event_rssi(parts))
        if action == "START":
            talker = find_peer(source_peer)
            if not talker or not _is_local_radio(source_peer):
                for _, peer in iter_peers():
                    slot = peer.get(time_slot) or {}
                    if slot.get("TRX") == "RX" and str(slot.get("SID") or "") == stream_id:
                        talker = peer
                        break
            if talker:
                remember_dynamic(talker, time_slot, destination)
    if system in CTABLE["OPENBRIDGES"]:
        streams = CTABLE["OPENBRIDGES"][system]["STREAMS"]
        if action == "START":
            streams[stream_id] = {
                "TRX": trx,
                "CALL": call,
                "SOURCE_ID": source_sub,
                "DEST": destination,
                "TIMEOUT": timeout,
            }
        elif action == "END":
            streams.pop(stream_id, None)
    key = f"{destination}:{time_slot}"
    prune_ended()
    if action == "START":
        late = stream_id in ENDED_SID
        obp = system in CTABLE["OPENBRIDGES"]
        live = ACTIVE.get(key)
        if late:
            pass
        elif obp and (key in ENDED_KEY or (live and _is_local_radio(live.get("peer")))):
            pass
        else:
            source = source_peer
            if not _is_local_radio(source):
                for _, peer in iter_peers():
                    slot = peer.get(time_slot) or {}
                    if slot.get("TRX") == "RX" and str(slot.get("SID") or "") == stream_id:
                        source = peer.get("ID") or source
                        break
            HANG.pop(key, None)
            ACTIVE[key] = {
                "kind": "group",
                "tg": destination,
                "ts": time_slot,
                "call": call,
                "radio_id": source_sub,
                "peer": source,
                "name": alias_tg(destination),
                "sid": stream_id,
                "seen": timeout,
            }
    elif action == "END":
        ENDED_SID[stream_id] = timeout + END_GUARD_SECS
        ENDED_KEY[key] = timeout + END_GUARD_SECS
        ended = ACTIVE.pop(key, None)
        if not ended:
            for item_key, item in list(ACTIVE.items()):
                if str(item.get("sid") or "") == stream_id and item.get("kind") != "unit":
                    ended = ACTIVE.pop(item_key)
                    key = item_key
                    break
        if ended:
            ended["until"] = timeout + HANG_SECS
            HANG[key] = ended


def _event_rssi(parts):
    """Raw Homebrew RSSI as `-N dBm`. Zero, duration, and a missing field stay blank."""
    if len(parts) < 10:
        return ""
    raw = str(parts[9]).strip()
    if not raw or "." in raw:
        return ""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return f"-{value} dBm"


def note_stream_rssi(stream_id, label):
    if not stream_id or not label:
        return
    STREAM_RSSI[str(stream_id)] = label
    extra = len(STREAM_RSSI) - 200
    if extra > 0:
        for key in list(STREAM_RSSI)[:extra]:
            STREAM_RSSI.pop(key, None)


def take_stream_rssi(stream_id):
    return STREAM_RSSI.pop(str(stream_id), "")


def _heard_floor(stream_id):
    try:
        return f"{int(stream_id):08X}"
    except (TypeError, ValueError):
        return str(stream_id)


def _append_lastheard(peer, source_peer, source_sub, time_slot, stream_id, **extra):
    floor = extra.pop("floor", None) or _heard_floor(stream_id)
    if any(rec.get("floor") == floor and rec.get("kind") == extra.get("kind", "group")
           for rec in LASTHEARD):
        return
    LASTHEARD.appendleft({
        "hw": hw_label(peer) if peer else "",
        "time": now_stamp(),
        "sec": extra.pop("sec", ""),
        "rptr": str(source_peer),
        "rptr_call": rptr_role(peer) if peer else "",
        "id": source_sub,
        "call": alias_call(source_sub, "sub"),
        "alias": extra.pop("alias", alias_name(source_sub, "sub")),
        "ts": time_slot,
        "ber": "0.0",
        "rssi": extra.pop("rssi", "") or "",
        "floor": floor,
        **extra,
    })


def record_lastheard(parts):
    if len(parts) < 10:
        return
    if parts[1] != "END" or parts[2] == "TX":
        return
    if parts[3] in CTABLE["OPENBRIDGES"]:
        return
    try:
        duration = float(parts[9])
        source_peer = int(parts[5])
        source_sub = int(parts[6])
        time_slot = int(parts[7])
        destination = int(parts[8])
        stream_id = parts[4]
    except (TypeError, ValueError):
        return
    rssi = take_stream_rssi(stream_id)
    peer = find_peer(source_peer)
    if not peer:
        return
    if classify_peer(peer.get("ID"), peer) not in ("repeater", "hotspot"):
        return
    if parts[0] == "UNIT VOICE":
        if int(duration) <= 2:
            return
        dest_call = alias_call(destination, "sub")
        _append_lastheard(
            peer, source_peer, source_sub, time_slot, stream_id,
            kind="unit",
            sec=f"{duration:.1f}",
            tg=f"PC {dest_call}",
            dest=destination,
            dest_call=dest_call,
            alias=alias_name(destination, "sub") or dest_call,
            rssi=rssi,
        )
        return
    _append_lastheard(
        peer, source_peer, source_sub, time_slot, stream_id,
        kind="group",
        sec=f"{duration:.1f}",
        tg=destination,
        rssi=rssi,
    )


def bridge_data_telemetry(parts):
    return len(parts) > 8 and parts[1] == "DATA" and parts[2] in ("RX", "TX")


def record_unit_data_lastheard(parts):
    if parts[0] not in UNIT_DATA_LASTHEARD_TYPES:
        return
    if not bridge_data_telemetry(parts) or parts[2] == "TX":
        return
    if parts[3] in CTABLE["OPENBRIDGES"]:
        return
    stream = str(parts[4])
    now = time()
    last = UNIT_SMS_RECENT.get(stream)
    if last is not None and now - last < UNIT_SMS_DEDUPE_SECS:
        return
    UNIT_SMS_RECENT[stream] = now
    if len(UNIT_SMS_RECENT) > 500:
        cutoff = now - 60
        for key, stamp in list(UNIT_SMS_RECENT.items()):
            if stamp < cutoff:
                UNIT_SMS_RECENT.pop(key, None)
    try:
        source_peer = int(parts[5])
        source_sub = int(parts[6])
        time_slot = int(parts[7])
        destination = int(parts[8])
    except (TypeError, ValueError):
        return
    peer = find_peer(source_peer)
    if peer and classify_peer(peer.get("ID"), peer) not in ("repeater", "hotspot"):
        return
    dest_call = alias_call(destination, "sub")
    _append_lastheard(
        peer, source_peer, source_sub, time_slot, stream,
        kind="data",
        sec="",
        tg="DATA",
        dest=destination,
        dest_call=dest_call,
        alias=alias_name(destination, "sub") or dest_call,
        floor=f"data:{stream}",
    )


def note_report_rx():
    global LAST_RX
    LAST_RX = time()


def process_message(raw):
    global CONFIG, BRIDGES, RYSEN_VERSION, CONFIG_RX, CONNECTED
    note_report_rx()
    text = raw.decode("utf-8", "ignore")
    opcode = text[:1]
    if opcode == OPCODE["SERVER_INFO_SND"]:
        try:
            info = json.loads(raw[1:].decode("utf-8"))
            RYSEN_VERSION = info.get("rysen_version") or ""
            logger.info("RYSEN version %s", RYSEN_VERSION)
        except Exception as exc:
            logger.debug("SERVER_INFO_SND parse failed: %s", exc)
    elif opcode == OPCODE["CONFIG_SND"]:
        CONFIG = loads(raw[1:])
        CONFIG_RX = now_stamp()
        CONNECTED = True
        update_hblink_table(CONFIG)
        logger.info("CONFIG_SND: %s masters, %s peers",
                    len(CTABLE["MASTERS"]),
                    sum(len(m["PEERS"]) for m in CTABLE["MASTERS"].values()))
    elif opcode == OPCODE["BRIDGE_SND"]:
        BRIDGES = loads(raw[1:])
        logger.info("BRIDGE_SND: %s bridges", len(BRIDGES))
    elif opcode == OPCODE["BRDG_EVENT"]:
        parts = text[1:].split(",")
        if parts and parts[0] in ("GROUP VOICE", "UNIT VOICE"):
            rts_update(parts)
        if parts and parts[0] in ("GROUP VOICE", "UNIT VOICE") and len(parts) > 9:
            record_lastheard(parts)
        elif parts and parts[0] in UNIT_DATA_LASTHEARD_TYPES:
            record_unit_data_lastheard(parts)
    elif opcode == OPCODE["LINK_EVENT"]:
        logger.debug("LINK_EVENT %s", text[1:])


def peer_radio_id(peer):
    return str(peer.get("RADIO_ID") or peer.get("ID") or "")


def is_daprs_peer(peer):
    call = str(peer.get("CALLSIGN") or "").upper()
    compact = "".join(ch for ch in call if ch.isalnum())
    return "D-APRS" in call or compact == "DAPRS"


def peer_list_rank(peer):
    if is_daprs_peer(peer):
        return 3
    kind = classify_peer(peer.get("ID"), peer)
    if kind in ("bridge", "service"):
        return 2
    radio_id = peer_radio_id(peer)
    if radio_id.isdigit() and len(radio_id) == 6:
        return 0
    if radio_id.isdigit() and len(radio_id) >= 7:
        return 1
    return 2


def peer_sort_key(item):
    peer = item[1]
    radio_id = peer_radio_id(peer)
    return (peer_list_rank(peer), (peer.get("CALLSIGN") or "").upper(), radio_id)


def sorted_peers(kind=None):
    rows = []
    for system, peer in iter_peers():
        peer_kind = classify_peer(peer.get("ID"), peer)
        if kind and peer_kind != kind:
            continue
        rows.append((system, peer))
    rows.sort(key=peer_sort_key)
    return rows


def status_payload():
    prune_activity()
    registered = []
    seen = set()
    for item in ACTIVE.values():
        if item.get("kind") == "unit":
            continue
        if not activity_is_local(item):
            continue
        key = (item["tg"], item["ts"])
        if key in seen:
            continue
        seen.add(key)
        registered.append({
            "reflector": str(item["tg"]),
            "name": item.get("name") or "",
            "call_ts1": item["call"] if item["ts"] == 1 else "",
            "net_ts1": alias_tg(item["tg"]) if item["ts"] == 1 else "",
            "call_ts2": item["call"] if item["ts"] == 2 else "",
            "net_ts2": alias_tg(item["tg"]) if item["ts"] == 2 else "",
            "state": "rx",
        })
    registered.sort(key=lambda row: int(row["reflector"]) if str(row["reflector"]).isdigit() else 0)
    links = []
    for _, peer in sorted_peers():
        act1 = slot_activity(peer, 1)
        act2 = slot_activity(peer, 2)
        ts1 = mark_keyed_tg(" ".join(peer.get("TS1_STATIC") or []), peer_dynamic_tg(peer, 1))
        ts2 = mark_keyed_tg(" ".join(peer.get("TS2_STATIC") or []), peer_dynamic_tg(peer, 2))
        links.append({
            "repeater": peer.get("CALLSIGN") or "",
            "info": peer.get("LOCATION") or "",
            "id": str(peer.get("RADIO_ID") or peer.get("ID") or ""),
            "ts1": ts1,
            "cq": act1.get("cq") or act2.get("cq") or "",
            "ts1_info": act1.get("info") or "",
            "ts2": ts2,
            "ts2_info": act2.get("info") or "",
            "ref": peer.get("REFLECTOR") or "",
            "start": peer.get("START_REF") or "",
            "hardware": hw_label(peer),
            "kind": classify_peer(peer.get("ID"), peer),
            "ts1_state": act1.get("state") or "",
            "ts2_state": act2.get("state") or "",
            "connected": peer.get("CONNECTED") or "",
        })
    return {
        "stamp": now_stamp(),
        "version": RYSEN_VERSION or "System X",
        "ww_cq": sorted({
            str(item["tg"]) for item in ACTIVE.values()
            if item.get("kind") != "unit" and item.get("tg")
        }),
        "registered": registered,
        "links": links,
    }


def monitor_payload():
    rows = []
    for idx, rec in enumerate(LASTHEARD, 1):
        rows.append({"nr": idx, **rec})
    return {"stamp": now_stamp(), "version": RYSEN_VERSION or "System X", "rows": rows}


def matrix_payload():
    def grid(slot_key):
        tgs = []
        seen = set()
        peers = []
        for _, peer in sorted_peers():
            values = peer.get(slot_key) or []
            peers.append({
                "rptr": peer.get("CALLSIGN") or "",
                "id": str(peer.get("RADIO_ID") or peer.get("ID") or ""),
                "info": (peer.get("LOCATION") or "")[:22],
                "marks": values,
            })
            for tg in values:
                if tg not in seen:
                    seen.add(tg)
                    tgs.append(tg)
        tgs.sort(key=lambda item: int(item) if item.isdigit() else 0)
        return {"tgs": tgs, "rows": peers}

    return {"stamp": now_stamp(), "ts1": grid("TS1_STATIC"), "ts2": grid("TS2_STATIC")}


def peer_dial_tg(peer):
    dial = str(peer.get("REFLECTOR") or "").strip()
    if not dial or dial in DIAL_SERVICE:
        return ""
    return dial


def remap_ts(peer, tg):
    tg = str(tg or "")
    for ts in (2, 1):
        act = slot_activity(peer, ts)
        if str(act.get("tg") or "") == tg:
            return ts
        if peer_dynamic_tg(peer, ts) == tg:
            return ts
    return 2 if classify_peer(peer.get("ID"), peer) == "hotspot" else 1


def remap_payload():
    rows = []
    for _, peer in sorted_peers():
        dial = peer_dial_tg(peer)
        if not dial:
            continue
        tg, tg_state = app_tg_view(peer)
        if not tg:
            tg = dial
        rows.append({
            "call": peer.get("CALLSIGN") or "",
            "id": str(peer.get("RADIO_ID") or peer.get("ID") or ""),
            "hw": hw_label(peer),
            "dial": dial,
            "tg": tg,
            "name": alias_tg(tg) if tg else "",
            "ts": remap_ts(peer, tg),
            "timer": peer_ua_timer(peer),
            "sticky": "YES" if peer.get("STICKY") else "",
            "time": peer.get("CONNECTED") or "",
            "tg_state": tg_state,
        })
    return {"stamp": now_stamp(), "rows": rows}


def bridge_payload():
    rows = []
    for name, systems in (BRIDGES or {}).items():
        if not isinstance(systems, list):
            continue
        for system in systems:
            try:
                tgid = int_id(system.get("TGID"))
            except Exception:
                continue
            active = "Connected" if system.get("ACTIVE") else "stand by"
            rows.append({
                "tg": tgid,
                "info": alias_tg(tgid) or name,
                "ts": system.get("TS"),
                "type": field_str(system.get("SYSTEM")) or "bridge",
                "active": active,
            })
    for name, obp in CTABLE["OPENBRIDGES"].items():
        live = "active" if obp.get("STREAMS") else "stand by"
        rows.append({
            "tg": obp.get("NETWORK_ID"),
            "info": name,
            "ts": "",
            "type": "OpenBridge",
            "active": live,
        })
    return {"stamp": now_stamp(), "rows": rows}


APP_MARKERS = (
    (("qsoone", "qso one"), "QSO One"),
    (("voxdmr", "vox dmr"), "VoxDMR"),
    (("z3dmr",), "Z3DMR"),
)


def app_hw_from_ids(package, software):
    blob = f"{package or ''} {software or ''}".lower()
    for marks, label in APP_MARKERS:
        if any(mark in blob for mark in marks):
            return label
    return ""


def _app_blob(peer):
    return " ".join(
        str(peer.get(key) or "")
        for key in ("DESCRIPTION", "LOCATION", "PACKAGE_ID", "SOFTWARE_ID")
    ).lower()


def app_label(peer):
    hw = hw_label(peer)
    for _, label in APP_MARKERS:
        if hw == label:
            return label
    blob = _app_blob(peer)
    for marks, label in APP_MARKERS:
        if any(mark in blob for mark in marks):
            return label
    return ""


def is_app_peer(peer):
    return bool(app_label(peer))


def _parked_app_tg(peer):
    for ts in (2, 1):
        dyn = peer_dynamic_tg(peer, ts)
        if dyn:
            return dyn
    for ts in (2, 1):
        for tg in peer.get(f"TS{ts}_STATIC") or []:
            text = str(tg)
            if text and text not in DIAL_SERVICE:
                return text
    refl = str(peer.get("REFLECTOR") or "")
    if refl and refl not in DIAL_SERVICE:
        return refl
    return ""


def _app_activity_rank(act):
    if (act or {}).get("kind") == "unit":
        return 0
    if not (act or {}).get("tg"):
        return 0
    state = act.get("state") or ""
    if state in ("tx", "rx"):
        return 2
    if state in ("tx-hang", "rx-hang"):
        return 1
    return 0


def app_tg_view(peer):
    """TG the app is on, plus IPSC2 TX/RX/hang paint for that cell."""
    act1 = slot_activity(peer, 1)
    act2 = slot_activity(peer, 2)
    live = act2 if _app_activity_rank(act2) >= _app_activity_rank(act1) else act1
    if _app_activity_rank(live):
        return str(live.get("tg") or ""), live.get("state") or ""
    return _parked_app_tg(peer), ""


def dongle_payload():
    rows = []
    for _, peer in sorted_peers():
        if not is_app_peer(peer):
            continue
        tg, tg_state = app_tg_view(peer)
        rows.append({
            "call": peer.get("CALLSIGN") or "",
            "app": app_label(peer),
            "tg": tg,
            "id": str(peer.get("RADIO_ID") or peer.get("ID") or ""),
            "conn": "YES" if peer.get("CONNECTION") == "YES" else "NO",
            "tg_state": tg_state,
        })
    return {"stamp": now_stamp(), "rows": rows}


def service_payload():
    rows = []
    for _, peer in sorted_peers():
        n1 = peer.get("TS1_SLOTS") or {}
        n2 = peer.get("TS2_SLOTS") or {}
        if not n1 and peer.get("TS1_STATIC"):
            n1 = {i + 1: [tg] for i, tg in enumerate(peer["TS1_STATIC"][:9])}
        if not n2 and peer.get("TS2_STATIC"):
            n2 = {i + 1: [tg] for i, tg in enumerate(peer["TS2_STATIC"][:9])}
        rows.append({
            "config": peer.get("CONFIG") or "DMO",
            "hardware": hw_label(peer),
            "rptr": str(peer.get("RADIO_ID") or peer.get("ID") or ""),
            "call": peer.get("CALLSIGN") or "",
            "qrg": peer.get("QRG") or "0.0000",
            "slot": peer.get("SLOTS_NUM") or "4",
            "ts1": [",".join(n1.get(i) or ["0"]) for i in range(1, 10)],
            "ts2": [",".join(n2.get(i) or ["0"]) for i in range(1, 10)],
            "refl": peer.get("REFLECTOR") or "4000",
            "min": peer.get("START_REF") or "15",
            "firm": peer.get("SOFTWARE_ID") or "",
            "ser": peer.get("PACKAGE_ID") or "",
        })
    return {
        "stamp": now_stamp(),
        "version": RYSEN_VERSION or "System X",
        "email": SITE.get("contact_email") or "",
        "rows": rows,
    }


def site_payload():
    return {
        "title": SITE.get("title") or "System X",
        "theme": SITE.get("theme") or "uk",
        "version": RYSEN_VERSION or "",
        "connected": CONNECTED,
        "config_rx": CONFIG_RX,
        "uptime": time_since(STARTED),
        "contact_name": SITE.get("contact_name") or "",
        "contact_country": SITE.get("contact_country") or "",
        "contact_email": SITE.get("contact_email") or "",
        "selfcare_url": SITE.get("selfcare_url") or "",
        "peer_count": sum(len(m["PEERS"]) for m in CTABLE["MASTERS"].values()),
        "bridge_count": len(BRIDGES or {}),
        "assets": asset_version(),
        "dash_version": dash_version(),
    }


HANDLERS = {
    "status": status_payload,
    "monitor": monitor_payload,
    "matrix": matrix_payload,
    "remap": remap_payload,
    "bridge": bridge_payload,
    "dongle": dongle_payload,
    "service": service_payload,
    "site": site_payload,
}


class ApiLeaf(Resource):
    isLeaf = True

    def __init__(self, name):
        super().__init__()
        self.name = name

    def render_GET(self, request):
        request.setHeader(b"content-type", b"application/json; charset=utf-8")
        request.setHeader(b"cache-control", b"no-store")
        payload = HANDLERS[self.name]()
        return json.dumps(payload).encode("utf-8")


class ApiRoot(Resource):
    def getChild(self, path, request):
        name = path.decode("utf-8") if isinstance(path, bytes) else path
        if name in HANDLERS:
            return ApiLeaf(name)
        return Resource.getChild(self, path, request)


def asset_version():
    stamps = []
    for name in ("css/ipsc2.css", "js/app.js", "index.html"):
        path = WEB_DIR / name
        if path.is_file():
            stamps.append(path.stat().st_mtime)
    sidecar = Path(__file__).resolve()
    if sidecar.is_file():
        stamps.append(sidecar.stat().st_mtime)
    if VERSION_FILE.is_file():
        stamps.append(VERSION_FILE.stat().st_mtime)
    return str(int(max(stamps) if stamps else time()))


def set_no_store(request):
    request.setHeader(b"Cache-Control", b"no-store, no-cache, must-revalidate, max-age=0")
    request.setHeader(b"Pragma", b"no-cache")
    request.setHeader(b"Expires", b"0")


def versioned_index_html():
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    ver = asset_version()
    return (
        html.replace('href="css/ipsc2.css"', f'href="css/ipsc2.css?v={ver}"')
        .replace('src="js/app.js"', f'src="js/app.js?v={ver}"')
        .replace('content="ASSETVER"', f'content="{ver}"')
        .replace(">vDASHVER<", f">{dash_version()}<")
    )


class IndexPage(Resource):
    isLeaf = True

    def render_GET(self, request):
        request.setHeader(b"content-type", b"text/html; charset=utf-8")
        set_no_store(request)
        return versioned_index_html().encode("utf-8")


class WebRoot(File):
    def getChild(self, path, request):
        if path in (b"", b"index.html"):
            return IndexPage()
        child = File.getChild(self, path, request)
        if isinstance(child, File):
            child = NoCacheFile(child.path)
        return child

    def render_GET(self, request):
        return IndexPage().render_GET(request)


class NoCacheFile(File):
    def getChild(self, path, request):
        child = File.getChild(self, path, request)
        if isinstance(child, File) and not isinstance(child, NoCacheFile):
            return NoCacheFile(child.path)
        return child

    def render_GET(self, request):
        set_no_store(request)
        body = File.render_GET(self, request)
        set_no_store(request)
        return body


class Report(NetstringReceiver):
    def connectionMade(self):
        self.factory.client = self
        note_report_rx()

    def stringReceived(self, data):
        try:
            process_message(data)
        except Exception:
            logger.exception("process_message failed")

    def connectionLost(self, reason):
        if getattr(self.factory, "client", None) is self:
            self.factory.client = None
        return NetstringReceiver.connectionLost(self, reason)


class ReportFactory(ReconnectingClientFactory):
    def __init__(self):
        super().__init__()
        self.client = None

    def startedConnecting(self, connector):
        logger.info("Connecting to RYSEN report %s", connector.getDestination())

    def buildProtocol(self, addr):
        global CONNECTED
        CONNECTED = True
        self.resetDelay()
        logger.info("Connected to RYSEN report %s", addr)
        protocol = Report()
        protocol.factory = self
        return protocol

    def clientConnectionLost(self, connector, reason):
        global CONNECTED
        CONNECTED = False
        self.client = None
        logger.info("Lost RYSEN report: %s", reason)
        ReconnectingClientFactory.clientConnectionLost(self, connector, reason)

    def clientConnectionFailed(self, connector, reason):
        global CONNECTED
        CONNECTED = False
        logger.info("RYSEN report failed: %s", reason)
        ReconnectingClientFactory.clientConnectionFailed(self, connector, reason)


def watch_report_socket():
    if REPORT_FACTORY is None or not LAST_RX:
        return
    silent = time() - LAST_RX
    if silent < REPORT_STALE_SECS:
        return
    client = getattr(REPORT_FACTORY, "client", None)
    if client is None or client.transport is None:
        return
    logger.warning(
        "RYSEN report silent for %.0fs, reconnecting",
        silent,
    )
    client.transport.loseConnection()


def main(argv=None):
    argv = list(argv or sys.argv[1:])
    cfg_path = HERE / "ipsc2mon.cfg"
    if argv and not argv[0].startswith("-"):
        cfg_path = Path(argv[0])
    if not cfg_path.is_file():
        print(f"Config not found: {cfg_path}", file=sys.stderr)
        return 1
    cfg = load_cfg(cfg_path)
    SITE.update(cfg)
    logging.basicConfig(
        level=getattr(logging, cfg["log_level"].upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    load_alias_files(cfg)

    root = WebRoot(str(WEB_DIR))
    root.putChild(b"api", ApiRoot())
    site = Site(root)
    reactor.listenTCP(cfg["web_port"], site, interface=cfg["web_host"])
    global REPORT_FACTORY
    REPORT_FACTORY = ReportFactory()
    reactor.connectTCP(cfg["rysen_host"], cfg["rysen_port"], REPORT_FACTORY)
    task.LoopingCall(clean_timeouts).start(30, now=False)
    task.LoopingCall(prune_activity).start(1, now=False)
    task.LoopingCall(watch_report_socket).start(30, now=False)
    task.LoopingCall(reload_alias_files).start(60, now=False)
    logger.info(
        "IPSC2-MONITOR serving http://%s:%s  (RYSEN %s:%s)",
        cfg["web_host"], cfg["web_port"], cfg["rysen_host"], cfg["rysen_port"],
    )
    reactor.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
