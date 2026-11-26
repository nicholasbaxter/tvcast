#!/usr/bin/env python3
"""tvcast - play videos from this Mac on a DLNA TV (built for Hisense VIDAA).

Usage:
  python3 tvcast.py                 open the control page, browse ~/Movies
  python3 tvcast.py movie.mp4       cast a file right away
  python3 tvcast.py ~/Videos        open the control page in that folder
  python3 tvcast.py --list          list DLNA renderers on the network

Keys in the terminal: space pause/resume, <-/-> seek 30s, up/down volume,
s stop, q quit. No third-party packages needed (Python 3.8+). If ffmpeg is
installed, the page shows thumbnails and video lengths.
"""
import argparse
import atexit
import errno
import hashlib
import html
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

VIDEO_TYPES = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mkv": "video/x-matroska",
    ".mov": "video/quicktime", ".avi": "video/x-msvideo", ".webm": "video/webm",
    ".ts": "video/mp2ts", ".m2ts": "video/mp2ts", ".mts": "video/mp2ts",
    ".mpg": "video/mpeg", ".mpeg": "video/mpeg", ".wmv": "video/x-ms-wmv",
    ".asf": "video/x-ms-asf", ".flv": "video/x-flv", ".3gp": "video/3gpp",
}
DLNA_FEATURES = "DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
DEV_NS = "{urn:schemas-upnp-org:device-1-0}"
STATE_FILE = os.path.expanduser("~/Library/Application Support/tvcast/state.json")
CACHE_DIR = os.path.expanduser("~/Library/Caches/tvcast")
UPLOAD_DIR = os.path.join(CACHE_DIR, "uploads")   # files dropped on the page that Spotlight couldn't find


class DLNAError(Exception):
    pass


LOCAL_NETWORK_HELP = (
    "macOS is blocking local network access for the app you started tvcast from.\n"
    "  Fix: System Settings > Privacy & Security > Local Network, switch on your terminal\n"
    "  app (e.g. iTerm or Terminal), then quit and reopen that app and run tvcast again.")


def find_tool(name):
    return shutil.which(name) or next(
        (p for p in ("/opt/homebrew/bin/" + name, "/usr/local/bin/" + name) if os.path.exists(p)), None)


# ---------------------------------------------------------------- discovery

def ssdp_search(timeout=3.0):
    """Return description URLs of MediaRenderers that answer an SSDP search."""
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n"
           'MAN: "ssdp:discover"\r\nMX: 2\r\n'
           "ST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n\r\n").encode()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    s.settimeout(0.5)
    locations = []
    try:
        try:
            for _ in range(2):
                s.sendto(msg, ("239.255.255.250", 1900))
        except OSError as e:
            # Multicast needs no ARP, so "no route" here means macOS privacy blocked it.
            if e.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EPERM, errno.EACCES):
                raise DLNAError(LOCAL_NETWORK_HELP)
            raise DLNAError("Can't search the network: %s" % e)
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, _ = s.recvfrom(65535)
            except socket.timeout:
                continue
            m = re.search(rb"^location:\s*(\S+)", data, re.I | re.M)
            if m:
                loc = m.group(1).decode(errors="replace")
                if loc not in locations:
                    locations.append(loc)
    finally:
        s.close()
    return locations


def parse_time(t):
    """'H:MM:SS(.mmm)' -> seconds; anything else -> 0."""
    m = re.match(r"^(\d+):(\d{1,2}):(\d{1,2})(?:\.\d+)?$", (t or "").strip())
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) if m else 0


def fmt_time(sec):
    sec = max(0, int(sec))
    return "%d:%02d:%02d" % (sec // 3600, sec // 60 % 60, sec % 60)


class Renderer:
    def __init__(self, location):
        with urllib.request.urlopen(location, timeout=4) as r:
            root = ET.fromstring(r.read())
        dev = root.find(DEV_NS + "device")
        if dev is None:
            raise DLNAError("no device element")
        txt = lambda el, tag: (el.findtext(DEV_NS + tag) or "").strip()
        self.location = location
        self.host = urllib.parse.urlparse(location).hostname
        self.name = txt(dev, "friendlyName") or self.host
        self.udn = txt(dev, "UDN") or location
        manufacturer, desc = txt(dev, "manufacturer"), txt(dev, "modelDescription")
        base = (root.findtext(DEV_NS + "URLBase") or "").strip() or location
        self.controls = {}
        for svc in dev.iter(DEV_NS + "service"):
            stype = txt(svc, "serviceType")   # urn:...:service:AVTransport:1
            parts = stype.split(":")
            if len(parts) >= 2:
                self.controls[parts[-2]] = (stype, urllib.parse.urljoin(base, txt(svc, "controlURL")))
        blob = (manufacturer + " " + desc + " " + self.name).lower()
        self.is_tv = any(k in blob for k in ("brand=his", "hisense", "vidaa", " tv", "tv "))
        # Hisense lists its MAC addresses in modelDescription; used for Wake-on-LAN.
        self.macs = sorted(set(re.findall(r"mac(?:wifi|ethernet)?=([0-9a-f]{12})", desc.lower())))

    def soap(self, service, action, args=(), retries=3, timeout=5):
        if service not in self.controls:
            raise DLNAError("%s has no %s service" % (self.name, service))
        stype, url = self.controls[service]
        body = "".join("<%s>%s</%s>" % (k, escape(str(v)), k) for k, v in args)
        env = ('<?xml version="1.0" encoding="utf-8"?>'
               '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
               's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
               '<u:%s xmlns:u="%s">%s</u:%s></s:Body></s:Envelope>' % (action, stype, body, action))
        req = urllib.request.Request(url, env.encode("utf-8"), {
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": '"%s#%s"' % (stype, action)})
        for attempt in range(retries):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    data = r.read()
                break
            except urllib.error.HTTPError as e:
                data = e.read()
                code = re.search(rb"<errorCode>(\d+)", data)
                desc = re.search(rb"<errorDescription>([^<]*)", data)
                raise DLNAError("%s failed (UPnP %s %s)" % (
                    action, code.group(1).decode() if code else e.code,
                    desc.group(1).decode() if desc else ""))
            except OSError:
                # The TV's network goes quiet for a moment in standby/power-saving.
                if attempt == retries - 1:
                    raise DLNAError("The TV isn't responding. It may be off or asleep.")
                time.sleep(0.6)
        out = {}
        for el in ET.fromstring(data).iter():
            if el.tag.endswith("Response"):
                for child in el:
                    out[child.tag.split("}")[-1]] = child.text or ""
        return out

    def avt(self, action, *args, **kw):
        return self.soap("AVTransport", action, (("InstanceID", 0),) + args, **kw)

    def play_url(self, url, title, mime, size, duration=0):
        meta = ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/" '
                'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
                'xmlns:dlna="urn:schemas-dlna-org:metadata-1-0/">'
                '<item id="tvcast" parentID="-1" restricted="1">'
                '<dc:title>%s</dc:title><upnp:class>object.item.videoItem</upnp:class>'
                '<res protocolInfo="http-get:*:%s:%s" size="%d"%s>%s</res></item></DIDL-Lite>'
                % (escape(title), mime, DLNA_FEATURES, size,
                   ' duration="%s.000"' % fmt_time(duration) if duration else "", escape(url)))
        try:
            self.avt("Stop", retries=1)
        except DLNAError:
            pass
        self.avt("SetAVTransportURI", ("CurrentURI", url), ("CurrentURIMetaData", meta))
        for attempt in range(4):   # some TVs need a moment after SetAVTransportURI
            try:
                self.avt("Play", ("Speed", "1"))
                return
            except DLNAError:
                if attempt == 3:
                    raise
                time.sleep(0.7)

    def seek(self, seconds):
        target = fmt_time(seconds)
        try:
            self.avt("Seek", ("Unit", "REL_TIME"), ("Target", target))
        except DLNAError:
            self.avt("Seek", ("Unit", "ABS_TIME"), ("Target", target))

    def state(self, **kw):
        return self.avt("GetTransportInfo", **kw).get("CurrentTransportState", "UNKNOWN")

    def position(self, with_title=False, **kw):
        p = self.avt("GetPositionInfo", **kw)
        pos, dur = parse_time(p.get("RelTime")), parse_time(p.get("TrackDuration"))
        if not with_title:
            return pos, dur
        m = re.search(r"<dc:title>([^<]*)</dc:title>", p.get("TrackMetaData") or "")
        return pos, dur, html.unescape(m.group(1)).strip() if m else ""

    def volume(self, **kw):
        v = self.soap("RenderingControl", "GetVolume", (("InstanceID", 0), ("Channel", "Master")), **kw)
        return int(v.get("CurrentVolume") or 0)

    def set_volume(self, v):
        self.soap("RenderingControl", "SetVolume",
                  (("InstanceID", 0), ("Channel", "Master"), ("DesiredVolume", max(0, min(100, int(v))))))

    def wake(self):
        """Send Wake-on-LAN magic packets (needs 'Wake on Wireless Network' on the TV)."""
        if not self.macs:
            raise DLNAError("%s doesn't advertise a MAC address for Wake-on-LAN" % self.name)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            targets = ["255.255.255.255", self.host.rsplit(".", 1)[0] + ".255", self.host]
            for mac in self.macs:
                packet = b"\xff" * 6 + bytes.fromhex(mac) * 16
                for addr in targets:
                    for port in (9, 7):
                        try:
                            s.sendto(packet, (addr, port))
                        except OSError:
                            pass
        finally:
            s.close()

    def info(self):
        return {"id": self.udn, "name": self.name, "host": self.host,
                "is_tv": self.is_tv, "can_wake": bool(self.macs)}


# ---------------------------------------------------------------- app state

class App:
    def __init__(self, port, tv_filter, start_dir):
        self.port = port
        self.tv_filter = (tv_filter or "").lower()
        self.start_dir = start_dir
        self.renderers = {}
        self.current = None
        self.media = {}        # token -> file path (only these are served to the LAN)
        self.now = None
        self.lock = threading.Lock()
        self.cast_seq = 0
        self.fail_count = 0
        self.last_discover = 0
        self.discovering = False
        self.durations = {}    # (path, mtime) -> seconds
        self.thumb_failed = set()
        self.probe_sem = threading.Semaphore(4)
        self.thumb_sem = threading.Semaphore(2)
        self.saved_at = 0
        self.changed = {}       # resume entries this copy changed but hasn't saved (None = removed)
        self.history = self._load_history()
        self.queue = []         # paths that play after the current one
        self.now_started = 0
        self.seen = (0, 0)      # last position/duration seen while self.now was playing
        self.advancing = False
        self.net_error = None
        self.status_lock = threading.Lock()   # one TV poll at a time (see status())
        self.last_status = None
        self.status_at = 0      # when last_status's poll started
        self.stale_at = 0       # when something changed that makes last_status out of date

    # -- devices
    def discover(self):
        self.discovering = True
        try:
            found = {}
            try:
                locations = ssdp_search()
                self.net_error = None
            except DLNAError as e:
                locations, self.net_error = [], str(e)
            for loc in locations:
                try:
                    r = Renderer(loc)
                except Exception:
                    continue
                if "AVTransport" in r.controls and r.udn not in found:
                    found[r.udn] = r
        finally:
            self.last_discover = time.time()
            self.discovering = False
        with self.lock:
            cur = self.current
            if cur is not None:
                # Same TV may come back on a new IP; if it didn't answer, keep it selected.
                found[cur.udn] = found.get(cur.udn, cur)
            ordered = sorted(found.values(), key=lambda r: (not r.is_tv, r.name.lower()))
            self.renderers = {r.udn: r for r in ordered}
            if cur is not None:
                self.current = self.renderers[cur.udn]
            else:
                match = [r for r in ordered if self.tv_filter and
                         (self.tv_filter in r.name.lower() or self.tv_filter == r.host)]
                self.current = (match or ordered or [None])[0]
        return ordered

    def rediscover_soon(self):
        if not self.discovering and time.time() - self.last_discover > 20:
            self.discovering = True
            threading.Thread(target=self._discover_quietly, daemon=True).start()

    def _discover_quietly(self):
        try:
            self.discover()
        except DLNAError as e:
            sys.stderr.write("\n! %s\n" % e)

    def renderer(self):
        if self.current is None:
            raise DLNAError("No TV found. Is it switched on and on the same Wi-Fi?")
        return self.current

    def local_ip_for(self, host):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((host, 9))
            return s.getsockname()[0]
        finally:
            s.close()

    # -- media info
    def duration(self, path):
        try:
            key = (path, os.path.getmtime(path))
        except OSError:
            return 0
        if key in self.durations:
            return self.durations[key]
        exe, dur = find_tool("ffprobe"), 0
        if exe:
            with self.probe_sem:
                try:
                    out = subprocess.run([exe, "-v", "error", "-show_entries", "format=duration",
                                          "-of", "default=nw=1:nk=1", path],
                                         capture_output=True, text=True, timeout=15).stdout
                    dur = int(float(out.strip()))
                except (OSError, ValueError, subprocess.SubprocessError):
                    dur = 0
        self.durations[key] = dur
        return dur

    def thumbnail(self, path):
        st = os.stat(path)
        key = hashlib.sha1(("%s|%s|%s" % (path, st.st_mtime, st.st_size)).encode()).hexdigest()
        out = os.path.join(CACHE_DIR, key + ".jpg")
        if os.path.exists(out):
            return out
        exe = find_tool("ffmpeg")
        if not exe or key in self.thumb_failed:
            return None
        with self.thumb_sem:
            if os.path.exists(out):
                return out
            os.makedirs(CACHE_DIR, exist_ok=True)
            dur = self.duration(path)
            at = min(dur * 0.1, 90) if dur else 5
            tmp = out + ".part.jpg"
            try:
                subprocess.run([exe, "-v", "error", "-ss", "%.1f" % at, "-i", path, "-frames:v", "1",
                                "-vf", "scale=480:-2", "-q:v", "5", "-y", tmp],
                               capture_output=True, timeout=30)
            except (OSError, subprocess.SubprocessError):
                pass
            if os.path.exists(tmp) and os.path.getsize(tmp) > 0:
                os.replace(tmp, out)
                return out
            self.thumb_failed.add(key)
            return None

    # -- resume history
    def _load_history(self):
        try:
            with open(STATE_FILE) as f:
                h = json.load(f)
        except (OSError, ValueError):
            h = {}
        if not isinstance(h.get("positions"), dict):
            h["positions"] = {}
        return h

    def refresh_history(self):
        """Re-read the file (another tvcast may have written it) and keep our unsaved changes."""
        disk = self._load_history()
        with self.lock:
            for path, entry in self.changed.items():
                if entry is None:
                    disk["positions"].pop(path, None)
                else:
                    disk["positions"][path] = entry
            self.history = disk

    def save_history(self, force=False):
        """Write only what this copy changed, merged into the file as it is now."""
        if not self.changed or (not force and time.time() - self.saved_at < 10):
            return
        self.saved_at = time.time()
        self.refresh_history()
        try:
            os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
            with self.lock:
                data = json.dumps(self.history)
                self.changed = {}
            with open(STATE_FILE + ".tmp", "w") as f:
                f.write(data)
            os.replace(STATE_FILE + ".tmp", STATE_FILE)
        except OSError:
            pass

    def _record(self, pos, dur):
        if not self.now:
            return
        path, dur = self.now["path"], dur or self.now.get("duration") or 0
        with self.lock:
            if dur and pos >= dur - min(45, dur * 0.05):   # last 5% (max 45 s) = watched
                self.history["positions"].pop(path, None)        # finished
                self.changed[path] = None
            elif pos >= 10:
                entry = {"pos": pos, "dur": dur, "t": time.time()}
                self.history["positions"][path] = self.changed[path] = entry
        self.save_history()

    def resume_for(self, path):
        p = self.history["positions"].get(path)
        return {"pos": p["pos"], "dur": p.get("dur", 0)} if p else None

    # -- playback
    def cast(self, path, start=0):
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.isfile(path):
            raise DLNAError("File not found: %s" % path)
        ext = os.path.splitext(path)[1].lower()
        mime = VIDEO_TYPES.get(ext, "video/mp4")
        r = self.renderer()
        token = secrets.token_urlsafe(9)
        self.media[token] = path
        name = os.path.basename(path)
        url = "http://%s:%d/media/%s/%s" % (self.local_ip_for(r.host), self.port, token,
                                           urllib.parse.quote(name))
        title = os.path.splitext(name)[0]
        duration = self.duration(path)
        self.cast_seq += 1
        self.now_started = time.time()   # so the Stop play_url sends doesn't look like the last video ending
        try:
            r.play_url(url, title, mime, os.path.getsize(path), duration)
        except Exception:
            self.media.pop(token, None)
            raise
        self.media = {token: path}       # links to earlier videos stop working
        self.now_started = time.time()
        self.seen = (0, duration)
        self.now = {"path": path, "title": title, "duration": duration}
        self.stale_at = time.time()
        if start and start > 5:
            threading.Thread(target=self._seek_when_playing,
                             args=(r, start, self.cast_seq), daemon=True).start()
        return self.now

    def _seek_when_playing(self, r, start, seq):
        end = time.time() + 20
        while time.time() < end and seq == self.cast_seq:
            try:
                if r.state(retries=1) == "PLAYING":
                    time.sleep(1)
                    r.seek(start)
                    return
            except DLNAError:
                pass
            time.sleep(0.7)

    def control(self, action, value=None):
        try:
            return self._control(action, value)
        finally:
            self.stale_at = time.time()

    def _control(self, action, value=None):
        r = self.renderer()
        if action == "wake":
            r.wake()
            self.rediscover_soon()
            return
        if action == "next":
            with self.lock:
                path = self.queue.pop(0) if self.queue else None
            if not path:
                raise DLNAError("Nothing queued")
            res = self.resume_for(path)
            self.cast(path, res["pos"] if res else 0)
            return
        if action == "unqueue":
            i = int(value)
            with self.lock:
                if 0 <= i < len(self.queue):
                    self.queue.pop(i)
            return
        if action == "clear_queue":
            with self.lock:
                self.queue = []
            return
        if action == "toggle":
            action = "pause" if r.state() == "PLAYING" else "play"
        if action == "play":
            r.avt("Play", ("Speed", "1"))
        elif action == "pause":
            r.avt("Pause")
        elif action == "stop":
            if self.now:
                try:
                    self._record(*r.position(retries=1))
                    self.save_history(force=True)
                except DLNAError:
                    pass
            r.avt("Stop")
            self.now = None
        elif action == "seek":
            r.seek(float(value))
        elif action == "skip":
            pos, dur = r.position()
            dur = dur or (self.now or {}).get("duration", 0)
            target = pos + float(value)
            r.seek(max(0, min(target, dur - 1) if dur else target))
        elif action == "volume":
            r.set_volume(value)
        elif action == "volume_step":
            r.set_volume(r.volume() + int(value))
        else:
            raise DLNAError("Unknown action %s" % action)

    def status(self, max_age=0):
        """What the TV is doing. The page, the tracker and the keyboard all ask, but only
        one poll runs at a time, so two of them can't both act on the same video ending.
        A caller may accept a result up to max_age seconds old instead of asking the TV."""
        with self.status_lock:
            started = time.time()
            if self.last_status and self.status_at > self.stale_at and started - self.status_at < max_age:
                return self.last_status
            out = self._poll()
            out["now"] = self.now
            self.last_status, self.status_at = out, started
            return out

    def _poll(self):
        r = self.current
        out = {"device": r.info() if r else None, "state": "NO_TV",
               "position": 0, "duration": 0, "volume": None, "searching": self.discovering,
               "net_error": self.net_error,
               "queue": [{"path": q, "title": os.path.splitext(os.path.basename(q))[0]}
                         for q in list(self.queue)]}
        if r is None:
            return out
        try:
            out["state"] = r.state(retries=1, timeout=3)
            out["position"], out["duration"], out["tv_title"] = r.position(
                with_title=True, retries=1, timeout=3)
            self.fail_count = 0
        except DLNAError as e:
            self.fail_count += 1
            if self.fail_count >= 3:
                self.rediscover_soon()
            out["state"], out["error"] = "UNREACHABLE", str(e)
            return out
        if out["state"] in ("STOPPED", "NO_MEDIA_PRESENT"):
            out["position"], out["duration"] = 0, 0   # TV keeps a stale position after Stop
            if self.now and time.time() - self.now_started > 8:
                # Stopped on the TV (our own Stop clears self.now first). Only move on to
                # Up next if it reached the end, not if someone pressed Stop on the remote.
                self.now = None
                pos, dur = self.seen
                if (pos >= dur - max(min(45, dur * 0.05), 15)) if dur else pos > 0:
                    self.play_next_async()
        else:
            if self.now and out["tv_title"] and out["tv_title"] != self.now["title"]:
                self.now = None    # another app took over the TV; don't record its position
            if not out["duration"] and self.now:
                out["duration"] = self.now.get("duration", 0)
            if self.now and out["state"] in ("PLAYING", "PAUSED_PLAYBACK"):
                self.seen = (out["position"], out["duration"])
                self._record(out["position"], out["duration"])
        try:
            out["volume"] = r.volume(retries=1, timeout=3)
        except DLNAError:
            pass
        return out

    # -- library
    def browse(self, path):
        self.refresh_history()
        path = os.path.abspath(os.path.expanduser(path or self.start_dir))
        if os.path.isfile(path):
            path = os.path.dirname(path)
        dirs, files = [], []
        for name in os.listdir(path):
            if name.startswith("."):
                continue
            full = os.path.join(path, name)
            try:
                if os.path.isdir(full):
                    dirs.append({"name": name, "path": full})
                elif os.path.splitext(name)[1].lower() in VIDEO_TYPES:
                    st = os.stat(full)
                    files.append({"name": name, "path": full, "size": st.st_size,
                                  "mtime": int(st.st_mtime), "resume": self.resume_for(full)})
            except OSError:
                continue
        parent = os.path.dirname(path)
        return {"path": path, "parent": parent if parent != path else None,
                "dirs": dirs, "files": files}

    def play_next_async(self):
        with self.lock:
            if self.advancing or not self.queue:
                return
            self.advancing = True
            path = self.queue.pop(0)

        def run():
            try:
                res = self.resume_for(path)
                self.cast(path, res["pos"] if res else 0)
            except DLNAError as e:
                sys.stderr.write("! %s\n" % e)
            finally:
                self.advancing = False
        threading.Thread(target=run, daemon=True).start()

    def open_files(self, paths):
        """Play the first video, queue the rest. Folders expand to the videos inside."""
        files = []
        for p in paths:
            p = os.path.abspath(os.path.expanduser(p))
            if os.path.isdir(p):
                inside = sorted((n for n in os.listdir(p) if not n.startswith(".")),
                                key=lambda n: [int(t) if t.isdigit() else t.lower()
                                               for t in re.split(r"(\d+)", n)])
                files += [os.path.join(p, n) for n in inside]
            else:
                files.append(p)
        files = [f for f in files if os.path.isfile(f) and os.path.splitext(f)[1].lower() in VIDEO_TYPES]
        if not files:
            raise DLNAError("No playable videos in what you dropped")
        end = time.time() + 8          # the app may send files while the first search is running
        while self.current is None and time.time() < end:
            time.sleep(0.3)
        res = self.resume_for(files[0])
        now = self.cast(files[0], res["pos"] if res else 0)
        with self.lock:
            self.queue = files[1:]
        return {"now": now, "queued": len(self.queue), "resumed": bool(res)}

    def locate(self, name, size, mtime_ms=0):
        """Find a file dropped on the page (browsers hide the path) by name and size."""
        name = os.path.basename(name)

        def score(p):
            try:
                st = os.stat(p)
            except OSError:
                return 0
            if st.st_size != size:
                return 0
            return 2 if mtime_ms and abs(st.st_mtime * 1000 - mtime_ms) < 3000 else 1

        q = "kMDItemFSName == '%s'" % name.replace("\\", "\\\\").replace("'", "\\'")
        try:
            hits = subprocess.run(["mdfind", q], capture_output=True, text=True, timeout=8).stdout.splitlines()
        except (OSError, subprocess.SubprocessError):
            hits = []
        ranked = sorted((h for h in hits if score(h)), key=score, reverse=True)
        if ranked:
            return ranked[0]
        # Not indexed by Spotlight: look through the usual places.
        home = os.path.expanduser("~")
        roots = [self.start_dir] + [os.path.join(home, d) for d in ("Movies", "Downloads", "Desktop")]
        try:
            roots += [os.path.join("/Volumes", v) for v in os.listdir("/Volumes")
                      if os.path.realpath(os.path.join("/Volumes", v)) != "/"]
        except OSError:
            pass
        budget = [20000]
        for root in roots:
            for dirpath, dirnames, filenames in os.walk(root):
                budget[0] -= 1
                if budget[0] < 0:
                    return None
                dirnames[:] = [d for d in dirnames if not d.startswith(".")
                               and dirpath.count(os.sep) - root.count(os.sep) < 5]
                if name in filenames and score(os.path.join(dirpath, name)):
                    return os.path.join(dirpath, name)
        return None

    def home(self):
        home = os.path.expanduser("~")
        places = []
        for label, sub, icon in (("Movies", "Movies", "film"), ("Downloads", "Downloads", "download"),
                                 ("Desktop", "Desktop", "desktop"), ("Home", "", "home")):
            p = os.path.join(home, sub) if sub else home
            if os.path.isdir(p):
                places.append({"label": label, "path": p, "icon": icon})
        try:
            for name in sorted(os.listdir("/Volumes")):
                p = os.path.join("/Volumes", name)
                if os.path.ismount(p) and os.path.realpath(p) != "/":
                    places.append({"label": name, "path": p, "icon": "drive"})
        except OSError:
            pass
        self.refresh_history()
        with self.lock:
            items = sorted(self.history["positions"].items(), key=lambda kv: -kv[1].get("t", 0))
        cont = []
        for path, p in items:
            if os.path.isfile(path):
                cont.append({"path": path, "name": os.path.basename(path),
                             "title": os.path.splitext(os.path.basename(path))[0],
                             "mtime": int(os.path.getmtime(path)),
                             "pos": p["pos"], "dur": p.get("dur", 0)})
            if len(cont) == 6:
                break
        return {"home": home, "start": self.start_dir, "places": places, "continue": cont}


# ---------------------------------------------------------------- HTTP server

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    app = None        # set in main()
    verbose = False

    def log_message(self, fmt, *args):
        if self.verbose:
            sys.stderr.write("[http] %s %s\n" % (self.client_address[0], fmt % args))

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            self.close_connection = True

    # The control page and API are only for this Mac; the TV only gets /media/<token>/.
    def _local_only(self, api=True):
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        ok = self.client_address[0] in ("127.0.0.1", "::1") and host in ("127.0.0.1", "localhost", "::1")
        if ok and api:
            # A web page open in a browser on this Mac also connects from 127.0.0.1, so
            # refuse requests a browser says came from another site. Browsers send Origin
            # with every POST; the tvcast app's curl sends neither header.
            origins = ["http://%s:%d" % (h, self.app.port) for h in ("127.0.0.1", "localhost", "[::1]")]
            origin = self.headers.get("Origin")
            site = self.headers.get("Sec-Fetch-Site")
            ok = (origin is None or origin in origins) and site in (None, "same-origin", "none")
        if ok:
            return True
        self._json({"error": "forbidden"}, 403)
        return False

    def _send(self, data, ctype, status=200, cache="no-store", head=False):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        if not head:
            self.wfile.write(data)

    def _json(self, obj, status=200):
        self._send(json.dumps(obj).encode(), "application/json", status)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_HEAD(self):
        self._route(head=True)

    def do_GET(self):
        self._route(head=False)

    def _route(self, head):
        url = urllib.parse.urlparse(self.path)
        if url.path.startswith("/media/"):
            return self._media(url.path, head)
        if not self._local_only(api=url.path != "/"):
            return
        q = urllib.parse.parse_qs(url.query)
        qpath = (q.get("path") or [""])[0]
        app = self.app
        try:
            if url.path == "/":
                self._send(PAGE.encode(), "text/html; charset=utf-8", head=head)
            elif url.path == "/api/ping":
                self._json({"ok": True, "app": "tvcast"})
            elif url.path == "/api/status":
                self._json(app.status(max_age=0.9))
            elif url.path == "/api/devices":
                if q.get("refresh"):
                    app.discover()
                cur = app.current.udn if app.current else None
                self._json({"devices": [r.info() for r in app.renderers.values()], "current": cur})
            elif url.path == "/api/browse":
                self._json(app.browse(qpath))
            elif url.path == "/api/home":
                self._json(app.home())
            elif url.path == "/api/info":
                self._json({"duration": app.duration(qpath), "resume": app.resume_for(qpath)})
            elif url.path == "/api/thumb":
                thumb = app.thumbnail(qpath) if os.path.isfile(qpath) else None
                if not thumb:
                    self._json({"error": "no thumbnail"}, 404)
                else:
                    with open(thumb, "rb") as f:
                        self._send(f.read(), "image/jpeg", cache="max-age=86400", head=head)
            else:
                self._json({"error": "not found"}, 404)
        except PermissionError:
            self._json({"error": "macOS blocked access to that folder. Allow your terminal app under "
                                 "System Settings > Privacy & Security > Files and Folders."}, 403)
        except (DLNAError, OSError) as e:
            self._json({"error": str(e)}, 400)

    def _upload(self):
        name = os.path.basename((urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                                 .get("name") or ["video.mp4"])[0])
        if os.path.splitext(name)[1].lower() not in VIDEO_TYPES:
            raise DLNAError("tvcast can only play video files")
        remaining = int(self.headers.get("Content-Length") or 0)
        folder = os.path.join(UPLOAD_DIR, secrets.token_hex(4))
        os.makedirs(folder, exist_ok=True)
        dest = os.path.join(folder, name)
        with open(dest, "wb") as f:
            while remaining > 0:
                chunk = self.rfile.read(min(1 << 20, remaining))
                if not chunk:
                    break
                f.write(chunk)
                remaining -= len(chunk)
        if remaining:
            raise DLNAError("The copy was interrupted")
        return dest

    def do_POST(self):
        if not self._local_only():
            return
        app = self.app
        try:
            if self.path.startswith("/api/upload"):
                return self._json({"path": self._upload()})
            ctype = self.headers.get("Content-Type") or ""
            if ctype.startswith("application/x-www-form-urlencoded"):   # from the tvcast app
                n = int(self.headers.get("Content-Length") or 0)
                body = {k: v for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode()).items()}
            else:
                body = self._body()
            if self.path == "/api/open":
                paths = body.get("paths") or body.get("path") or []
                self._json(dict(app.open_files(paths), ok=True))
            elif self.path == "/api/locate":
                self._json({"path": app.locate(body["name"], int(body["size"]), float(body.get("mtime") or 0))})
            elif self.path == "/api/quit":
                self._json({"ok": True})
                threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGTERM)).start()
            elif self.path == "/api/cast":
                self._json({"ok": True, "now": app.cast(body["path"], float(body.get("start") or 0))})
            elif self.path == "/api/control":
                app.control(body.get("action"), body.get("value"))
                self._json({"ok": True})
            elif self.path == "/api/device":
                if body.get("id") not in app.renderers:
                    raise DLNAError("Unknown device")
                app.current = app.renderers[body["id"]]
                app.fail_count = 0
                self._json({"ok": True})
            else:
                self._json({"error": "not found"}, 404)
        except (DLNAError, OSError, KeyError, ValueError) as e:
            self._json({"error": str(e)}, 400)

    def _media(self, path, head):
        parts = path.split("/")
        fpath = self.app.media.get(parts[2]) if len(parts) > 2 else None
        if not fpath or not os.path.isfile(fpath):
            self.send_error(404)
            return
        size = os.path.getsize(fpath)
        start, end, status = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            else:
                start = max(0, size - int(m.group(2)))
            if start >= size or start > end:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        ext = os.path.splitext(fpath)[1].lower()
        self.send_response(status)
        self.send_header("Content-Type", VIDEO_TYPES.get(ext, "video/mp4"))
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("transferMode.dlna.org", "Streaming")
        self.send_header("contentFeatures.dlna.org", DLNA_FEATURES)
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        if head:
            return
        with open(fpath, "rb") as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = f.read(min(512 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)


# ---------------------------------------------------------------- terminal keys

def keyboard_loop(app):
    import termios
    import tty
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    atexit.register(termios.tcsetattr, fd, termios.TCSADRAIN, old)
    keys = {b" ": ("toggle", None), b"\x1b[C": ("skip", 30), b"\x1b[D": ("skip", -30),
            b"\x1b[A": ("volume_step", 5), b"\x1b[B": ("volume_step", -5), b"s": ("stop", None)}
    while True:
        ch = os.read(fd, 8)
        if ch in (b"q", b"Q", b"\x03"):
            os.kill(os.getpid(), signal.SIGINT)
            return
        if ch in keys:
            try:
                app.control(*keys[ch])
                s = app.status()
                print("\r  %-9s %s / %s  vol %s" % (s["state"], fmt_time(s["position"]),
                                                   fmt_time(s["duration"]), s["volume"]))
            except DLNAError as e:
                print("\r  ! %s" % e)


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="Play videos from this Mac on a DLNA TV.")
    ap.add_argument("path", nargs="?", help="video file to cast now, or folder to browse")
    ap.add_argument("--tv", help="part of the TV's name (or its IP) to pick it")
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--list", action="store_true", help="list renderers and exit")
    ap.add_argument("--no-browser", action="store_true", help="don't open the control page")
    ap.add_argument("--verbose", action="store_true", help="log HTTP requests")
    a = ap.parse_args()

    target = os.path.abspath(os.path.expanduser(a.path)) if a.path else None
    if target and os.path.isfile(target):
        start_dir = os.path.dirname(target)
    elif target and os.path.isdir(target):
        start_dir, target = target, None
    elif target:
        sys.exit("Not found: %s" % a.path)
    else:
        movies = os.path.expanduser("~/Movies")
        start_dir = movies if os.path.isdir(movies) else os.path.expanduser("~")

    app = App(a.port, a.tv, start_dir)
    if a.list:
        print("Looking for TVs...")
        for r in app.discover():
            print("  %s%-24s %s" % ("* " if r is app.current else "  ", r.name, r.host))
        if app.net_error:
            print("\n! %s" % app.net_error)
        return

    shutil.rmtree(UPLOAD_DIR, ignore_errors=True)
    Handler.app, Handler.verbose = app, a.verbose
    try:
        server = ThreadingHTTPServer(("0.0.0.0", a.port), Handler)
    except OSError as e:
        sys.exit("Can't listen on port %d (%s). Is tvcast already running? Or try --port 8100." % (a.port, e))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()   # page is up while we search
    page = "http://127.0.0.1:%d/" % a.port
    print("Control page: %s" % page)
    print("Looking for TVs...")
    found = app.discover()
    if app.net_error:
        print("\n! %s\n" % app.net_error)
    elif not found:
        print("  No DLNA renderer found. Is the TV on and on the same Wi-Fi?")
    else:
        print("  Using: %s (%s)%s" % (app.current.name, app.current.host,
              "   [others: %s]" % ", ".join(r.name for r in found if r is not app.current)
              if len(found) > 1 else ""))

    def tracker():   # keeps resume positions fresh even with the page closed
        while True:
            time.sleep(5)
            if app.now:
                try:
                    app.status(max_age=4.5)   # skipped while the open page is polling
                except Exception:
                    pass
    threading.Thread(target=tracker, daemon=True).start()

    if target and app.current:
        try:
            print("Casting %s ..." % os.path.basename(target))
            res = app.resume_for(target)
            app.cast(target, res["pos"] if res else 0)
            if res:
                print("  Resuming at %s" % fmt_time(res["pos"]))
        except DLNAError as e:
            print("  ! %s" % e)
    if not a.no_browser:
        webbrowser.open(page)
    if sys.stdin.isatty():
        print("Keys: space pause/resume  <-/-> seek 30s  up/down volume  s stop  q quit")
        threading.Thread(target=keyboard_loop, args=(app,), daemon=True).start()
    else:
        print("Press Ctrl+C to quit.")

    def interrupt(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGINT, interrupt)    # also when started in the background
    signal.signal(signal.SIGTERM, interrupt)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    if app.now and app.current:
        try:
            app.control("stop")
        except DLNAError:
            pass
    app.save_history(force=True)
    shutil.rmtree(UPLOAD_DIR, ignore_errors=True)
    server.shutdown()
    print("\nBye.")


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>tvcast</title>
<style>
:root{--bg:#f6f6f4;--surface:#fff;--surface-2:#efefec;--fg:#18181b;--muted:#6f6f78;--line:#e4e4df;
  --accent:#3a66f0;--accent-fg:#fff;--accent-soft:rgba(58,102,240,.12);--ok:#1f9d55;--bad:#d93d32;--warn:#c27c0e;
  --shadow:0 1px 2px rgba(0,0,0,.05),0 4px 14px rgba(0,0,0,.06);--r:12px;color-scheme:light}
@media (prefers-color-scheme:dark){:root{--bg:#0e0e10;--surface:#17171a;--surface-2:#222226;--fg:#f2f2f3;--muted:#9d9da6;
  --line:#29292e;--accent:#7090ff;--accent-fg:#0b1020;--accent-soft:rgba(112,144,255,.16);--ok:#3ccf7a;--bad:#ff6a5e;--warn:#f0b03a;
  --shadow:0 1px 2px rgba(0,0,0,.4),0 6px 20px rgba(0,0,0,.3);color-scheme:dark}}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 -apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI",sans-serif;-webkit-font-smoothing:antialiased}
button{font:inherit;color:inherit;background:none;border:0;padding:0;cursor:pointer}
button:focus-visible,input:focus-visible,select:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
svg{width:18px;height:18px;display:block;flex:none}
.app{display:grid;height:100vh;height:100dvh;grid-template-columns:236px minmax(0,1fr);grid-template-rows:auto auto minmax(0,1fr) auto;
  grid-template-areas:"top top" "alert alert" "side main" "player player"}

/* top bar */
.top{grid-area:top;display:flex;align-items:center;gap:16px;padding:10px 20px;background:var(--surface);border-bottom:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:9px;font-weight:650;font-size:16px;letter-spacing:-.01em;width:200px;flex:none}
.logo{width:28px;height:28px;border-radius:8px;background:var(--accent);color:var(--accent-fg);display:grid;place-items:center}
.logo svg{width:16px;height:16px}
.search{flex:1;max-width:440px;display:flex;align-items:center;gap:8px;background:var(--surface-2);border-radius:10px;padding:0 10px 0 12px;height:36px;color:var(--muted)}
.search input{flex:1;border:0;background:none;outline:none;color:var(--fg);font:inherit;min-width:0}
kbd{font:600 11px/1 ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--muted);border:1px solid var(--line);border-radius:5px;padding:3px 5px;background:var(--surface)}
.tv{margin-left:auto;display:flex;align-items:center;gap:4px}
.tvsel{position:relative;display:flex;align-items:center;gap:2px;background:var(--surface-2);border-radius:10px;height:36px;padding-left:12px}
.tvsel select{appearance:none;-webkit-appearance:none;border:0;background:none;color:var(--fg);font:inherit;font-weight:550;height:100%;padding:0 30px 0 6px;outline:none;cursor:pointer;max-width:230px;text-overflow:ellipsis}
.tvsel::after{content:"";position:absolute;right:13px;top:50%;width:6px;height:6px;border-right:1.5px solid var(--muted);border-bottom:1.5px solid var(--muted);transform:translateY(-70%) rotate(45deg);pointer-events:none}
.dot{width:8px;height:8px;border-radius:50%;background:var(--muted);flex:none;transition:background .2s}
.dot.ok{background:var(--ok);box-shadow:0 0 0 3px color-mix(in srgb,var(--ok) 22%,transparent)}
.dot.bad{background:var(--bad)}
.dot.wait{background:var(--warn);animation:pulse 1.2s ease-in-out infinite}
@keyframes pulse{50%{opacity:.35}}
.iconbtn{width:36px;height:36px;border-radius:10px;display:grid;place-items:center;color:var(--muted)}
.iconbtn:hover{background:var(--surface-2);color:var(--fg)}
.spin svg{animation:spin .9s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}

/* unreachable banner */
.alert{grid-area:alert;display:none;align-items:center;gap:12px;padding:10px 20px;background:color-mix(in srgb,var(--warn) 14%,var(--surface));border-bottom:1px solid color-mix(in srgb,var(--warn) 30%,var(--line));font-size:13.5px}
.alert.show{display:flex}
.alert svg{color:var(--warn)}
.alert .grow{flex:1;min-width:0}
.alert b{font-weight:600}
.alert .muted{color:var(--muted)}

/* sidebar */
.side{grid-area:side;overflow-y:auto;padding:12px 12px 20px;border-right:1px solid var(--line)}
.sec{font-size:11px;font-weight:650;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);padding:14px 10px 6px}
.place{display:flex;align-items:center;gap:10px;width:100%;padding:7px 10px;border-radius:8px;text-align:left}
.place svg{color:var(--muted)}
.place span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.place:hover{background:var(--surface-2)}
.place.on{background:var(--accent-soft);color:var(--accent);font-weight:550}
.place.on svg{color:var(--accent)}
.cw{display:flex;gap:10px;align-items:center;width:100%;padding:6px;border-radius:8px;text-align:left}
.cw:hover{background:var(--surface-2)}
.cw .t{width:68px;aspect-ratio:16/9;border-radius:6px;overflow:hidden;position:relative;flex:none;background:linear-gradient(135deg,hsl(var(--h) 40% 40%),hsl(calc(var(--h) + 40) 45% 22%))}
.cw .t img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.cw .t i{position:absolute;left:0;bottom:0;height:3px;background:var(--accent)}
.cw .n{font-size:13px;line-height:1.3;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.cw .l{font-size:12px;color:var(--muted);margin-top:1px}
.none{color:var(--muted);font-size:13px;padding:2px 10px}

/* main */
.main{grid-area:main;overflow-y:auto;padding:18px 24px 32px}
.bar{display:flex;align-items:center;gap:12px;margin-bottom:6px;min-height:36px}
.crumbs{display:flex;align-items:center;gap:1px;flex:1;min-width:0;overflow-x:auto;white-space:nowrap;scrollbar-width:none}
.crumbs::-webkit-scrollbar{display:none}
.crumbs button{padding:4px 7px;border-radius:6px;color:var(--muted);flex:none}
.crumbs button:hover{background:var(--surface-2);color:var(--fg)}
.crumbs button.last{color:var(--fg);font-weight:650;font-size:20px;letter-spacing:-.015em}
.crumbs .sep{color:var(--muted);opacity:.55}
.crumbs .sep svg{width:14px;height:14px}
.pathin{flex:1;min-width:0;height:34px;border:1px solid var(--line);background:var(--surface);color:var(--fg);border-radius:8px;padding:0 10px;font:inherit}
.seg{display:flex;background:var(--surface-2);border-radius:9px;padding:2px;flex:none}
.seg button{padding:5px 11px;border-radius:7px;color:var(--muted);font-size:13px}
.seg button.on{background:var(--surface);color:var(--fg);box-shadow:var(--shadow);font-weight:550}
.count{color:var(--muted);font-size:13px;margin:0 7px 16px}
.folders{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:8px;margin-bottom:26px}
.folder{display:flex;align-items:center;gap:10px;padding:10px 12px;background:var(--surface);border:1px solid var(--line);border-radius:10px;text-align:left;min-width:0;transition:border-color .15s}
.folder:hover{border-color:color-mix(in srgb,var(--accent) 55%,var(--line))}
.folder svg{color:var(--accent)}
.folder span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:22px 16px}
.card{text-align:left;display:block;min-width:0;border-radius:var(--r)}
.thumb{position:relative;aspect-ratio:16/9;border-radius:var(--r);overflow:hidden;box-shadow:var(--shadow);transition:transform .18s ease,box-shadow .18s;
  background:linear-gradient(135deg,hsl(var(--h) 40% 40%),hsl(calc(var(--h) + 40) 45% 20%))}
.card:hover .thumb{transform:translateY(-2px)}
.thumb img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;opacity:0;transition:opacity .3s}
.thumb img.in{opacity:1}
.ext{position:absolute;inset:0;display:grid;place-items:center;color:rgba(255,255,255,.72);font-weight:700;letter-spacing:.1em;font-size:12px}
.dur{position:absolute;right:8px;bottom:8px;background:rgba(0,0,0,.72);color:#fff;font-size:11.5px;font-weight:600;padding:2px 6px;border-radius:5px;font-variant-numeric:tabular-nums}
.dur:empty{display:none}
.rbar{position:absolute;left:0;right:0;bottom:0;height:4px;background:rgba(255,255,255,.3)}
.rbar i{display:block;height:100%;background:var(--accent)}
.ov{position:absolute;inset:0;display:grid;place-items:center;background:rgba(0,0,0,.32);opacity:0;transition:opacity .15s}
.ov span{width:50px;height:50px;border-radius:50%;background:rgba(255,255,255,.95);color:#111;display:grid;place-items:center;box-shadow:0 4px 16px rgba(0,0,0,.3)}
.ov svg{width:22px;height:22px;margin-left:3px}
.card:hover .ov,.card:focus-visible .ov,.card.casting .ov{opacity:1}
.card.casting .ov span{background:transparent;box-shadow:none;border:3px solid rgba(255,255,255,.35);border-top-color:#fff;animation:spin .8s linear infinite}
.card.casting .ov svg{display:none}
.live{position:absolute;left:8px;top:8px;background:var(--accent);color:var(--accent-fg);font-size:11px;font-weight:700;padding:3px 8px 3px 7px;border-radius:6px;display:none;align-items:center;gap:6px}
.eq{display:flex;gap:2px;align-items:flex-end;height:10px}
.eq i{width:2px;background:currentColor;border-radius:1px;animation:eq .9s ease-in-out infinite}
.eq i:nth-child(2){animation-delay:-.3s}.eq i:nth-child(3){animation-delay:-.6s}
@keyframes eq{0%,100%{height:3px}50%{height:10px}}
.card.playing .live{display:flex}
.card.playing .thumb{box-shadow:0 0 0 2px var(--accent),var(--shadow)}
.meta{padding:9px 2px 0}
.name{font-weight:550;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;line-height:1.3;word-break:break-word}
.sub{color:var(--muted);font-size:12.5px;margin-top:3px}
.empty{display:flex;flex-direction:column;align-items:center;gap:8px;text-align:center;color:var(--muted);padding:64px 16px}
.empty svg{width:36px;height:36px;opacity:.5}
.empty b{color:var(--fg);font-weight:600;font-size:15px}

/* player */
.player{grid-area:player;display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.5fr) minmax(0,1fr);grid-template-areas:"np center right";align-items:center;gap:20px;padding:12px 20px;background:var(--surface);border-top:1px solid var(--line)}
.np{grid-area:np;display:flex;align-items:center;gap:12px;min-width:0}
.art{width:92px;aspect-ratio:16/9;border-radius:8px;overflow:hidden;background:var(--surface-2);flex:none;position:relative;display:grid;place-items:center;color:var(--muted)}
.art img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.np .tt{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.np .st{font-size:12.5px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.center{grid-area:center;display:flex;flex-direction:column;align-items:center;gap:4px;min-width:0}
.ctrls{grid-area:ctrls;display:flex;align-items:center;gap:8px}
.cbtn{width:40px;height:40px;border-radius:50%;display:grid;place-items:center;position:relative;color:var(--fg)}
.cbtn:hover:not(:disabled){background:var(--surface-2)}
.cbtn small{position:absolute;left:50%;top:50%;transform:translate(-50%,-40%);font-size:7.5px;font-weight:750;letter-spacing:-.02em}
#back svg,#fwd svg{width:26px;height:26px}
.cbtn.big{width:46px;height:46px;background:var(--fg);color:var(--bg);transition:transform .12s}
.cbtn.big:hover:not(:disabled){background:var(--fg);transform:scale(1.06)}
.cbtn.big svg{width:20px;height:20px}
.cbtn:disabled{opacity:.3;cursor:default}
.prog{grid-area:prog;display:flex;align-items:center;gap:10px;width:100%;font-size:11.5px;color:var(--muted);font-variant-numeric:tabular-nums}
.prog span{width:50px;flex:none}
.prog span:first-child{text-align:right}
.right{grid-area:right;display:flex;align-items:center;justify-content:flex-end;gap:8px;color:var(--muted)}
.right input{max-width:120px}
.right .v{width:22px;font-size:12px;font-variant-numeric:tabular-nums;text-align:right}
input[type=range]{-webkit-appearance:none;appearance:none;flex:1;min-width:0;height:4px;border-radius:4px;margin:8px 0;cursor:pointer;outline-offset:6px;
  background:linear-gradient(to right,var(--fg) var(--p,0%),var(--line) var(--p,0%))}
input[type=range]:hover:not(:disabled){background:linear-gradient(to right,var(--accent) var(--p,0%),var(--line) var(--p,0%))}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:13px;height:13px;border-radius:50%;background:var(--fg);border:0;opacity:0;transition:opacity .15s}
input[type=range]:hover::-webkit-slider-thumb,input[type=range]:focus-visible::-webkit-slider-thumb{opacity:1}
input[type=range]::-moz-range-thumb{width:13px;height:13px;border-radius:50%;background:var(--fg);border:0}
input[type=range]:disabled{cursor:default;opacity:.45}

/* dialog + toast */
dialog{border:0;border-radius:16px;padding:0;width:min(420px,calc(100% - 32px));background:var(--surface);color:var(--fg);box-shadow:0 24px 64px rgba(0,0,0,.35);overflow:hidden}
dialog::backdrop{background:rgba(0,0,0,.45);backdrop-filter:blur(3px)}
.dlg-art{aspect-ratio:16/9;position:relative;background:linear-gradient(135deg,hsl(var(--h,220) 40% 40%),hsl(calc(var(--h,220) + 40) 45% 20%))}
.dlg-art img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.dlg-art .rbar{height:5px}
.dlg-body{padding:18px 20px 20px}
.dlg-body h3{margin:0 0 4px;font-size:17px;line-height:1.3;word-break:break-word}
.dlg-body p{margin:0 0 18px;color:var(--muted)}
.dlg-actions{display:flex;gap:8px;justify-content:flex-end}
.btn{padding:8px 16px;border-radius:9px;background:var(--surface-2);font-weight:550}
.btn:hover{filter:brightness(.97)}
.btn.primary{background:var(--accent);color:var(--accent-fg)}
.btn.sm{padding:6px 12px;font-size:13px}
#toast{position:fixed;left:50%;bottom:112px;transform:translate(-50%,8px);background:var(--fg);color:var(--bg);padding:10px 16px;border-radius:10px;font-size:13.5px;max-width:calc(100% - 32px);opacity:0;transition:opacity .2s,transform .2s;pointer-events:none;box-shadow:0 8px 24px rgba(0,0,0,.25);z-index:10}
#toast.show{opacity:1;transform:translate(-50%,0)}
#toast.err{background:var(--bad);color:#fff}

/* drop overlay */
.drop{position:fixed;inset:0;z-index:20;display:none;place-items:center;background:color-mix(in srgb,var(--bg) 72%,transparent);backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px)}
.drop.show{display:grid}
.drop-card{display:flex;flex-direction:column;align-items:center;gap:8px;text-align:center;padding:40px 48px;border:2px dashed var(--accent);border-radius:20px;background:var(--surface);box-shadow:var(--shadow);width:min(460px,calc(100% - 32px));pointer-events:none}
.drop-card svg{width:42px;height:42px;color:var(--accent)}
.drop-card b{font-size:17px;word-break:break-word}
.drop-card .muted{color:var(--muted);font-size:13px}
.dbar{width:240px;max-width:100%;height:6px;border-radius:6px;background:var(--surface-2);overflow:hidden;margin-top:6px}
.dbar i{display:block;height:100%;width:0;background:var(--accent);transition:width .2s}
/* up next */
.qi{display:flex;align-items:center;gap:8px;padding:6px 6px 6px 10px;border-radius:8px;font-size:13px}
.qi:hover{background:var(--surface-2)}
.qi .n{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.qi .k{color:var(--muted);font-variant-numeric:tabular-nums;width:14px;flex:none}
.qi button{width:24px;height:24px;border-radius:6px;display:grid;place-items:center;color:var(--muted);opacity:0}
.qi:hover button,.qi button:focus-visible{opacity:1}
.qi button:hover{background:var(--line);color:var(--fg)}
.qi button svg{width:14px;height:14px}
.hint{display:flex;gap:8px;align-items:flex-start;margin:22px 10px 0;padding:10px 12px;border:1px dashed var(--line);border-radius:10px;color:var(--muted);font-size:12.5px;line-height:1.4}
.hint svg{width:16px;height:16px;margin-top:1px}

@media (max-width:780px){
  .app{grid-template-columns:minmax(0,1fr);grid-template-rows:auto auto auto minmax(0,1fr) auto;grid-template-areas:"top" "alert" "side" "main" "player"}
  .top{flex-wrap:wrap;gap:8px 10px;padding:10px 16px}
  .brand{width:auto}
  .search{order:3;flex-basis:100%;max-width:none}
  .search kbd{display:none}
  .tvsel select{max-width:150px}
  .alert{padding:10px 16px}
  .side{display:flex;gap:6px;overflow-x:auto;padding:10px 16px;border-right:0;border-bottom:1px solid var(--line);scrollbar-width:none}
  .side .sec,.side .cwwrap,.side .qwrap,.side .hint{display:none}
  .places{display:contents}
  .place{width:auto;flex:none;background:var(--surface-2);border-radius:999px;padding:6px 12px}
  .main{padding:14px 16px 24px}
  .grid{grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:18px 12px}
  .folders{grid-template-columns:repeat(auto-fill,minmax(150px,1fr))}
  .player{grid-template-columns:minmax(0,1fr) auto;grid-template-areas:"np ctrls" "prog prog";gap:6px 12px;padding:10px 16px 12px}
  .center{display:contents}
  .right,.cbtn.opt{display:none}
  .art{width:64px}
  #toast{bottom:130px}
}
</style></head>
<body>
<div class="app">
  <header class="top">
    <div class="brand"><span class="logo" id="logo"></span>tvcast</div>
    <label class="search"><span id="searchIcon"></span><input id="q" type="text" placeholder="Filter this folder" spellcheck="false" autocomplete="off"><kbd>/</kbd></label>
    <div class="tv">
      <div class="tvsel"><span class="dot" id="dot"></span><select id="dev" aria-label="TV"></select></div>
      <button class="iconbtn" id="rescan" title="Search for TVs again" aria-label="Search for TVs again"></button>
      <button class="iconbtn" id="quit" title="Quit tvcast" aria-label="Quit tvcast"></button>
    </div>
  </header>

  <div class="alert" id="alert" role="status">
    <span id="alertIcon"></span>
    <div class="grow"><b id="alertTitle">TV isn't responding</b> <span class="muted" id="alertText">It may be off or asleep. Retrying automatically.</span></div>
    <button class="btn sm" id="wake" hidden>Wake TV</button>
    <button class="btn sm" id="retry">Search again</button>
  </div>

  <aside class="side">
    <div class="sec">Places</div>
    <nav class="places" id="places"></nav>
    <div class="qwrap" id="qwrap" hidden><div class="sec">Up next</div><div id="queue"></div></div>
    <div class="cwwrap"><div class="sec">Continue watching</div><div id="cont"></div></div>
    <div class="hint"><span id="hintIcon"></span><span>Drop videos anywhere on this window to play them. Drop several to queue them.</span></div>
  </aside>

  <main class="main" id="main">
    <div class="bar">
      <div class="crumbs" id="crumbs"></div>
      <button class="iconbtn" id="editPath" title="Go to folder" aria-label="Go to folder"></button>
      <div class="seg" role="group" aria-label="Sort">
        <button data-sort="name">Name</button><button data-sort="recent">Newest</button>
      </div>
    </div>
    <div class="count" id="count"></div>
    <div class="folders" id="folders"></div>
    <div class="grid" id="grid"></div>
    <div class="empty" id="empty" hidden></div>
  </main>

  <footer class="player" id="player">
    <div class="np">
      <div class="art" id="art"></div>
      <div style="min-width:0"><div class="tt" id="title">Nothing playing</div><div class="st" id="state">Pick a video to play it on your TV</div></div>
    </div>
    <div class="center">
      <div class="ctrls">
        <button class="cbtn opt" id="stop" title="Stop" aria-label="Stop"></button>
        <button class="cbtn" id="back" title="Back 30 seconds (←)" aria-label="Back 30 seconds"></button>
        <button class="cbtn big" id="toggle" title="Play / pause (space)" aria-label="Play or pause"></button>
        <button class="cbtn" id="fwd" title="Forward 30 seconds (→)" aria-label="Forward 30 seconds"></button>
        <button class="cbtn opt" id="next" title="Play next" aria-label="Play next" style="visibility:hidden"></button>
      </div>
      <div class="prog"><span id="pos">0:00</span><input type="range" id="bar" min="0" max="0" value="0" step="1" aria-label="Position"><span id="dur">0:00</span></div>
    </div>
    <div class="right"><span id="volIcon"></span><input type="range" id="vol" min="0" max="100" value="0" aria-label="Volume"><span class="v" id="volv">–</span></div>
  </footer>
</div>

<dialog id="dlg">
  <form method="dialog">
    <div class="dlg-art" id="dlgArt"></div>
    <div class="dlg-body">
      <h3 id="dlgTitle"></h3>
      <p id="dlgText"></p>
      <div class="dlg-actions"><button class="btn" value="restart">Start over</button><button class="btn primary" value="resume" autofocus>Resume</button></div>
    </div>
  </form>
</dialog>
<div id="toast" role="status" aria-live="polite"></div>
<div class="drop" id="drop"><div class="drop-card"><span id="dropIcon"></span><b id="dropText">Drop to play</b>
  <span class="muted" id="dropSub">Videos play on your TV. Drop several to queue them.</span><div class="dbar" id="dropBar" hidden><i></i></div></div></div>

<script>
const $ = s => document.querySelector(s);
const svg = (d, fill) => '<svg viewBox="0 0 24 24" aria-hidden="true" ' + (fill ? 'fill="currentColor">' : 'fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">') + d + '</svg>';
const I = {
  play: svg('<path d="M8 5.6v12.8a1 1 0 0 0 1.52.85l10.2-6.4a1 1 0 0 0 0-1.7L9.52 4.75A1 1 0 0 0 8 5.6z"/>', 1),
  pause: svg('<rect x="6" y="5" width="4" height="14" rx="1.2"/><rect x="14" y="5" width="4" height="14" rx="1.2"/>', 1),
  stop: svg('<rect x="6.5" y="6.5" width="11" height="11" rx="2"/>', 1),
  back: svg('<path d="M3.5 12a8.5 8.5 0 1 0 2.6-6.1"/><path d="M3.5 4.5v4h4"/>'),
  fwd: svg('<path d="M20.5 12a8.5 8.5 0 1 1-2.6-6.1"/><path d="M20.5 4.5v4h-4"/>'),
  vol: svg('<path d="M11 5 6.5 9H3.5v6h3L11 19z"/><path d="M15.5 9a4.5 4.5 0 0 1 0 6"/><path d="M18.5 6a8.5 8.5 0 0 1 0 12"/>'),
  refresh: svg('<path d="M20.5 12a8.5 8.5 0 1 1-2.5-6"/><path d="M20.5 4v4.5H16"/>'),
  folder: svg('<path d="M3.5 7.5a2 2 0 0 1 2-2h3.8l2 2h7.2a2 2 0 0 1 2 2v7.5a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2z"/>'),
  film: svg('<rect x="3.5" y="4.5" width="17" height="15" rx="2"/><path d="M7.5 4.5v15M16.5 4.5v15M3.5 9.5h4M3.5 14.5h4M16.5 9.5h4M16.5 14.5h4"/>'),
  download: svg('<path d="M12 4v11"/><path d="m7.5 10.5 4.5 4.5 4.5-4.5"/><path d="M5 19.5h14"/>'),
  desktop: svg('<rect x="3.5" y="4.5" width="17" height="11.5" rx="2"/><path d="M8.5 19.5h7M12 16v3.5"/>'),
  home: svg('<path d="M4 11 12 4.5l8 6.5"/><path d="M6 9.5v10h12v-10"/>'),
  drive: svg('<rect x="3.5" y="13" width="17" height="6.5" rx="2"/><path d="M5.2 13 7.6 5.5h8.8l2.4 7.5"/><path d="M16.5 16.2h.01"/>'),
  search: svg('<circle cx="11" cy="11" r="6.5"/><path d="m20 20-4.2-4.2"/>'),
  tv: svg('<rect x="3" y="4.5" width="18" height="12.5" rx="2"/><path d="M8.5 20.5h7"/>'),
  chev: svg('<path d="m9.5 6 6 6-6 6"/>'),
  edit: svg('<path d="M4 20h4L19 9a2.8 2.8 0 0 0-4-4L4 16z"/>'),
  next: svg('<path d="M5.5 5.6v12.8a.9.9 0 0 0 1.4.75l9.3-6.4a.9.9 0 0 0 0-1.5L6.9 4.85a.9.9 0 0 0-1.4.75z"/><rect x="17" y="5" width="2.6" height="14" rx="1.1"/>', 1),
  power: svg('<path d="M12 3.5v8"/><path d="M6.7 6.7a7.5 7.5 0 1 0 10.6 0"/>'),
  drop: svg('<path d="M12 14.5V4"/><path d="m7.5 8.5 4.5-4.5 4.5 4.5"/><path d="M4.5 14v3.5a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2V14"/>'),
  x: svg('<path d="M6.5 6.5l11 11M17.5 6.5l-11 11"/>'),
  warn: svg('<path d="M12 4 2.8 19.5h18.4z"/><path d="M12 10v4.5M12 17.2h.01"/>'),
};
const PLACE_ICON = {film: I.film, download: I.download, desktop: I.desktop, home: I.home, drive: I.drive};

function h(tag, props, ...kids){
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})){
    if (v == null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'html') el.innerHTML = v;
    else if (k.startsWith('on')) el[k] = v;
    else if (k === 'style') el.style.cssText = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const c of kids.flat()) if (c != null && c !== false) el.append(c.nodeType ? c : document.createTextNode(c));
  return el;
}
const fmt = s => { s = Math.max(0, Math.floor(s || 0)); const hh = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, ss = String(s % 60).padStart(2, '0');
  return hh ? hh + ':' + String(m).padStart(2, '0') + ':' + ss : m + ':' + ss; };
const left = (pos, dur) => { const m = Math.round((dur - pos) / 60); return m >= 60 ? Math.floor(m / 60) + ' h ' + (m % 60) + ' min left' : m + ' min left'; };
const size = b => { const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0; while (b >= 1024 && i < 4){ b /= 1024; i++ } return b.toFixed(i > 2 ? 1 : 0) + ' ' + u[i]; };
const ext = n => (n.match(/\.([^.]+)$/) || ['', ''])[1].toUpperCase();
const stem = n => n.replace(/\.[^.]+$/, '');
const hue = s => { let x = 0; for (const c of s) x = (x * 31 + c.charCodeAt(0)) >>> 0; return x % 360; };
const thumbUrl = (p, m) => '/api/thumb?path=' + encodeURIComponent(p) + '&m=' + (m || 0);
const store = { get(k, d){ try { return localStorage.getItem(k) ?? d } catch(e){ return d } }, set(k, v){ try { localStorage.setItem(k, v) } catch(e){} } };

let S = { status: {}, home: '', dir: '', dirs: [], files: [], sort: store.get('tvcast.sort', 'name'), q: '', dragging: false, volDragging: false, artPath: null, prevState: '' };
const durCache = {};
let toastT;

function toast(msg, err){ const t = $('#toast'); t.textContent = msg; t.className = 'show' + (err ? ' err' : ''); clearTimeout(toastT); toastT = setTimeout(() => t.className = '', err ? 5000 : 2200); }
async function api(path, body){
  const r = await fetch(path, body ? {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)} : {});
  const j = await r.json().catch(() => ({})); if (!r.ok) throw new Error(j.error || r.statusText); return j;
}
const ctl = (action, value) => api('/api/control', {action, value}).then(poll).catch(e => toast(e.message, true));
function setRange(el, v, max){ el.max = max; el.value = v; el.style.setProperty('--p', max ? Math.min(100, v / max * 100) + '%' : '0%'); }
function img(src, cls){ const i = h('img', {src, alt: '', loading: 'lazy', decoding: 'async'}); i.onload = () => i.classList.add('in'); i.onerror = () => i.remove(); return i; }

/* ---------- devices ---------- */
async function loadDevices(refresh){
  const btn = $('#rescan'); if (refresh) btn.classList.add('spin');
  try {
    const d = await api('/api/devices' + (refresh ? '?refresh=1' : ''));
    const sel = $('#dev'); sel.innerHTML = '';
    if (!d.devices.length) sel.append(h('option', {}, 'No TV found'));
    for (const x of d.devices) sel.append(h('option', {value: x.id, selected: x.id === d.current}, x.name));
    if (refresh) toast(d.devices.length ? 'Found ' + d.devices.map(x => x.name).join(', ') : 'No TVs found on this network', !d.devices.length);
  } catch(e){ toast(e.message, true) }
  btn.classList.remove('spin');
}

/* ---------- places + continue watching ---------- */
async function loadHome(){
  try {
    const d = await api('/api/home'); S.home = d.home; S.places = d.places;
    if (!S.dir) S.dir = d.start;
    renderPlaces();
    const c = $('#cont'); c.innerHTML = '';
    if (!d.continue.length) c.append(h('div', {class: 'none'}, 'Videos you stop partway show up here'));
    for (const f of d.continue){
      const pct = f.dur ? Math.min(100, f.pos / f.dur * 100) : 0;
      c.append(h('button', {class: 'cw', title: 'Resume ' + f.name, onclick: () => cast({path: f.path, name: f.name}, f.pos)},
        h('div', {class: 't', style: '--h:' + hue(f.name)}, img(thumbUrl(f.path, f.mtime)), h('i', {style: 'width:' + pct + '%'})),
        h('div', {style: 'min-width:0'}, h('div', {class: 'n'}, f.title), h('div', {class: 'l'}, f.dur ? left(f.pos, f.dur) : 'At ' + fmt(f.pos)))));
    }
  } catch(e){}
}
function renderPlaces(){
  const nav = $('#places'); nav.innerHTML = '';
  let best = null;
  for (const p of S.places || []) if ((S.dir === p.path || S.dir.startsWith(p.path + '/')) && (!best || p.path.length > best.path.length)) best = p;
  for (const p of S.places || [])
    nav.append(h('button', {class: 'place' + (p === best ? ' on' : ''), onclick: () => browse(p.path), title: p.path}, h('span', {html: PLACE_ICON[p.icon] || I.folder}), h('span', {}, p.label)));
}

/* ---------- browsing ---------- */
async function browse(path, keepScroll){
  try {
    const d = await api('/api/browse?path=' + encodeURIComponent(path || ''));
    S.dir = d.path; S.dirs = d.dirs; S.files = d.files;
    if (!keepScroll){ S.q = ''; $('#q').value = ''; $('#main').scrollTop = 0; }
    renderCrumbs(); renderPlaces(); renderBrowse();
  } catch(e){ toast(e.message, true) }
}
function renderCrumbs(){
  const c = $('#crumbs'); c.innerHTML = '';
  const p = S.dir; let base, segs;
  if (S.home && (p === S.home || p.startsWith(S.home + '/'))){ base = S.home; segs = [['Home', S.home]]; }
  else if (p.startsWith('/Volumes/')){ const n = p.split('/')[2]; base = '/Volumes/' + n; segs = [[n, base]]; }
  else { base = ''; segs = [['Mac', '/']]; }
  let acc = base;
  for (const part of p.slice(base.length).split('/').filter(Boolean)){ acc += '/' + part; segs.push([part, acc]); }
  segs.forEach(([label, path], i) => {
    if (i) c.append(h('span', {class: 'sep', html: I.chev}));
    c.append(h('button', {class: i === segs.length - 1 ? 'last' : '', onclick: () => browse(path)}, label));
  });
  c.scrollLeft = c.scrollWidth;
}
function editPath(){
  const c = $('#crumbs');
  const input = h('input', {class: 'pathin', value: S.dir, spellcheck: 'false', 'aria-label': 'Folder path'});
  c.replaceWith(input); input.focus(); input.select();
  const done = go => { if (!input.isConnected) return; input.replaceWith(c); if (go && input.value.trim()) browse(input.value.trim()); };
  input.onkeydown = e => { if (e.key === 'Enter') done(true); if (e.key === 'Escape') done(false); };
  input.onblur = () => done(false);
}

const io = new IntersectionObserver(es => { for (const e of es) if (e.isIntersecting){ io.unobserve(e.target); queueInfo(e.target); } }, {root: null, rootMargin: '300px'});
let infoQ = [], infoBusy = 0;
function queueInfo(el){ const p = el.dataset.path; if (p in durCache) return setDur(el, durCache[p]); infoQ.push(el); pump(); }
function pump(){
  while (infoBusy < 4 && infoQ.length){
    const el = infoQ.shift(), p = el.dataset.path; infoBusy++;
    api('/api/info?path=' + encodeURIComponent(p)).then(d => { durCache[p] = d.duration; setDur(el, d.duration); })
      .catch(() => {}).finally(() => { infoBusy--; pump(); });
  }
}
function setDur(el, d){ const s = el.querySelector('.dur'); if (s && d) s.textContent = fmt(d); }

function renderBrowse(){
  io.disconnect(); infoQ = [];
  const q = S.q.trim().toLowerCase();
  const dirs = S.dirs.filter(d => d.name.toLowerCase().includes(q)).sort((a, b) => a.name.localeCompare(b.name, undefined, {numeric: true, sensitivity: 'base'}));
  const files = S.files.filter(f => f.name.toLowerCase().includes(q));
  if (S.sort === 'recent') files.sort((a, b) => b.mtime - a.mtime);
  else files.sort((a, b) => a.name.localeCompare(b.name, undefined, {numeric: true, sensitivity: 'base'}));
  document.querySelectorAll('.seg button').forEach(b => b.classList.toggle('on', b.dataset.sort === S.sort));

  const fo = $('#folders'); fo.innerHTML = ''; fo.hidden = !dirs.length;
  for (const d of dirs) fo.append(h('button', {class: 'folder', title: d.name, onclick: () => browse(d.path)}, h('span', {html: I.folder}), h('span', {}, d.name)));

  const g = $('#grid'); g.innerHTML = '';
  for (const f of files) g.append(card(f));

  const parts = [];
  if (files.length) parts.push(files.length + (files.length === 1 ? ' video' : ' videos'));
  if (dirs.length) parts.push(dirs.length + (dirs.length === 1 ? ' folder' : ' folders'));
  $('#count').textContent = parts.join(' · ');

  const em = $('#empty'); em.innerHTML = '';
  em.hidden = !!(files.length || dirs.length);
  if (!em.hidden) em.append(h('span', {html: q ? I.search : I.film}), h('b', {}, q ? 'Nothing matches “' + S.q.trim() + '”' : 'No videos here'),
    h('span', {}, q ? 'Try a different filter.' : 'Open another folder from Places, or click the pencil to type a path.'));
  markPlaying();
}
function card(f){
  const pct = f.resume && f.resume.dur ? Math.min(100, f.resume.pos / f.resume.dur * 100) : 0;
  const sub = [size(f.size), ext(f.name)];
  if (f.resume) sub.push(f.resume.dur ? left(f.resume.pos, f.resume.dur) : 'At ' + fmt(f.resume.pos));
  const el = h('button', {class: 'card', title: f.name, onclick: () => pick(f)},
    h('div', {class: 'thumb', style: '--h:' + hue(f.name)},
      h('span', {class: 'ext'}, ext(f.name)), img(thumbUrl(f.path, f.mtime)),
      h('span', {class: 'dur'}, durCache[f.path] ? fmt(durCache[f.path]) : ''),
      pct ? h('div', {class: 'rbar'}, h('i', {style: 'width:' + pct + '%'})) : null,
      h('div', {class: 'ov'}, h('span', {html: I.play})),
      h('span', {class: 'live'}, h('span', {class: 'eq'}, h('i'), h('i'), h('i')), 'On TV')),
    h('div', {class: 'meta'}, h('div', {class: 'name'}, stem(f.name)), h('div', {class: 'sub'}, sub.join(' · '))));
  el.dataset.path = f.path;
  io.observe(el);
  return el;
}
function markPlaying(){
  const p = S.status.now && ['PLAYING', 'PAUSED_PLAYBACK', 'TRANSITIONING'].includes(S.status.state) ? S.status.now.path : null;
  document.querySelectorAll('.card').forEach(c => c.classList.toggle('playing', c.dataset.path === p));
}

/* ---------- casting ---------- */
function pick(f){
  if (f.resume && f.resume.pos > 30){
    const dlg = $('#dlg');
    $('#dlgTitle').textContent = stem(f.name);
    $('#dlgText').textContent = 'You stopped at ' + fmt(f.resume.pos) + (f.resume.dur ? ' of ' + fmt(f.resume.dur) : '') + '.';
    const art = $('#dlgArt'); art.innerHTML = ''; art.style.setProperty('--h', hue(f.name));
    art.append(img(thumbUrl(f.path, f.mtime)));
    if (f.resume.dur) art.append(h('div', {class: 'rbar'}, h('i', {style: 'width:' + Math.min(100, f.resume.pos / f.resume.dur * 100) + '%'})));
    dlg.returnValue = '';
    dlg.onclose = () => { if (dlg.returnValue === 'resume') cast(f, f.resume.pos); else if (dlg.returnValue === 'restart') cast(f, 0); };
    dlg.showModal();
  } else cast(f, 0);
}
async function cast(f, start){
  const el = [...document.querySelectorAll('.card')].find(c => c.dataset.path === f.path);
  if (el) el.classList.add('casting');
  $('#title').textContent = stem(f.name); $('#state').textContent = 'Starting on the TV…';
  try {
    await api('/api/cast', {path: f.path, start});
    toast((start ? 'Resuming ' : 'Playing ') + stem(f.name));
  } catch(e){ toast(e.message, true) }
  if (el) el.classList.remove('casting');
  poll(); loadHome();
}

/* ---------- player ---------- */
const STATE_LABEL = {PLAYING: 'Playing', PAUSED_PLAYBACK: 'Paused', STOPPED: 'Stopped', TRANSITIONING: 'Loading…', NO_MEDIA_PRESENT: 'Ready'};
let polling = false;
async function poll(){
  if (polling) return; polling = true;
  try { S.status = await api('/api/status'); } catch(e){ S.status = {state: 'OFFLINE'}; }
  polling = false;
  renderPlayer();
}
function renderPlayer(){
  const s = S.status, dev = s.device, playing = s.state === 'PLAYING';
  const reachable = !['UNREACHABLE', 'NO_TV', 'OFFLINE'].includes(s.state);
  const busy = ['PLAYING', 'PAUSED_PLAYBACK', 'TRANSITIONING'].includes(s.state);
  const active = s.now && busy;
  $('#title').textContent = active ? s.now.title : busy ? (s.tv_title || 'Playing from another app') : 'Nothing playing';
  $('#state').textContent = s.state === 'OFFLINE' ? 'tvcast isn\u2019t running'
    : !dev ? 'No TV found' : !reachable ? dev.name + ' isn’t responding'
    : (STATE_LABEL[s.state] || s.state) + ' on ' + dev.name;
  $('#toggle').innerHTML = playing ? I.pause : I.play;
  for (const id of ['toggle', 'back', 'fwd', 'stop']) $('#' + id).disabled = !reachable;
  $('#bar').disabled = !reachable || !s.duration;
  if (!S.dragging){ setRange($('#bar'), s.position || 0, s.duration || 0); $('#pos').textContent = fmt(s.position); }
  $('#dur').textContent = s.duration ? fmt(s.duration) : '–:––';
  $('#vol').disabled = !reachable || s.volume == null;
  if (!S.volDragging && s.volume != null){ setRange($('#vol'), s.volume, 100); $('#volv').textContent = s.volume; }

  const artPath = active ? s.now.path : null;
  if (artPath !== S.artPath){
    S.artPath = artPath; const a = $('#art'); a.innerHTML = I.tv;
    if (artPath){ a.style.background = 'hsl(' + hue(s.now.title) + ' 35% 35%)'; a.append(img(thumbUrl(artPath))); } else a.style.background = '';
  }
  const dot = $('#dot'); dot.className = 'dot ' + (s.searching ? 'wait' : reachable ? 'ok' : dev ? 'bad' : '');
  const al = $('#alert'), down = dev && !reachable && s.state !== 'OFFLINE';
  al.classList.toggle('show', !!down || s.state === 'OFFLINE' || (!dev && s.state === 'NO_TV'));
  if (s.state === 'OFFLINE'){ $('#alertTitle').textContent = 'tvcast isn\u2019t running.'; $('#alertText').textContent = 'Open the tvcast app (or run tvcast.py) to start it again, then reload this page.'; }
  else if (!dev && s.net_error){ $('#alertTitle').textContent = 'macOS is blocking local network access.'; $('#alertText').textContent = 'In System Settings \u203a Privacy & Security \u203a Local Network, switch on tvcast (or your terminal app), then quit and reopen tvcast.'; }
  else if (!dev && s.searching){ $('#alertTitle').textContent = 'Looking for TVs\u2026'; $('#alertText').textContent = ''; }
  else if (!dev){ $('#alertTitle').textContent = 'No TV found.'; $('#alertText').textContent = 'Switch the TV on, make sure it\u2019s on the same Wi-Fi, then search again.'; }
  else { $('#alertTitle').textContent = dev.name + ' isn’t responding.'; $('#alertText').textContent = s.searching ? 'Looking for it on the network…' : 'It may be off or asleep. Retrying automatically.'; }
  $('#wake').hidden = !(down && dev.can_wake);
  $('#retry').hidden = s.state === 'OFFLINE';
  renderQueue(s.queue || []);
  $('#next').disabled = !reachable;
  document.title = active && playing ? '▶ ' + s.now.title + ' — tvcast' : 'tvcast';
  markPlaying();
  if (S.prevState && S.prevState !== s.state && ['STOPPED', 'NO_MEDIA_PRESENT'].includes(s.state)){ loadHome(); browse(S.dir, true); }
  S.prevState = s.state;
}

/* ---------- up next ---------- */
let queueKey = '';
function renderQueue(q){
  const key = JSON.stringify(q); if (key === queueKey) return; queueKey = key;
  $('#qwrap').hidden = !q.length;
  $('#next').style.visibility = q.length ? 'visible' : 'hidden';
  $('#next').title = q.length ? 'Play next: ' + q[0].title : 'Play next';
  const box = $('#queue'); box.innerHTML = '';
  q.forEach((it, i) => box.append(h('div', {class: 'qi', title: it.title}, h('span', {class: 'k'}, String(i + 1)), h('span', {class: 'n'}, it.title),
    h('button', {title: 'Remove from Up next', 'aria-label': 'Remove ' + it.title, html: I.x, onclick: () => ctl('unqueue', i)}))));
}

/* ---------- drag and drop ---------- */
const VIDEO_EXT = ['mp4', 'm4v', 'mkv', 'mov', 'avi', 'webm', 'ts', 'm2ts', 'mts', 'mpg', 'mpeg', 'wmv', 'asf', 'flv', '3gp'];
const isVideo = n => VIDEO_EXT.includes((n.split('.').pop() || '').toLowerCase());
const tvName = () => { const o = $('#dev').selectedOptions[0]; return o && o.value ? o.textContent : 'your TV'; };
const hasFiles = e => !!e.dataTransfer && [...e.dataTransfer.types].includes('Files');
let dragDepth = 0, dropBusy = false;
function dropUI(show, text, pct, sub){
  $('#drop').classList.toggle('show', show);
  if (text) $('#dropText').textContent = text;
  $('#dropSub').textContent = sub || (pct == null && !dropBusy ? 'Videos play on your TV. Drop several to queue them.' : '');
  $('#dropBar').hidden = pct == null;
  if (pct != null) $('#dropBar i').style.width = pct + '%';
}
window.addEventListener('dragenter', e => { if (!hasFiles(e) || dropBusy) return; e.preventDefault(); if (dragDepth++ === 0) dropUI(true, 'Drop to play on ' + tvName()); });
window.addEventListener('dragover', e => { if (!hasFiles(e)) return; e.preventDefault(); e.dataTransfer.dropEffect = dropBusy ? 'none' : 'copy'; });
window.addEventListener('dragleave', e => { if (!hasFiles(e) || dropBusy) return; if (--dragDepth <= 0){ dragDepth = 0; dropUI(false); } });
window.addEventListener('drop', e => { if (!hasFiles(e)) return; e.preventDefault(); dragDepth = 0; if (!dropBusy) handleDrop([...e.dataTransfer.files]); });

async function handleDrop(files){
  const vids = files.filter(f => isVideo(f.name));
  if (!vids.length){ dropUI(false); return toast(files.length ? 'Only video files can be played. To queue a whole folder, drop it on the tvcast app icon.' : 'Nothing to play', true); }
  dropBusy = true;
  try {
    const paths = [];
    for (const [i, f] of vids.entries()){
      dropUI(true, 'Finding ' + f.name + '\u2026', null, ' ');
      const r = await api('/api/locate', {name: f.name, size: f.size, mtime: f.lastModified});
      paths.push(r.path || await upload(f, i, vids.length));
    }
    dropUI(true, 'Starting on ' + tvName() + '\u2026', null, ' ');
    const r = await api('/api/open', {paths});
    toast((r.resumed ? 'Resuming ' : 'Playing ') + r.now.title + (r.queued ? ' \u00b7 ' + r.queued + ' more in Up next' : ''));
    if (!paths[0].includes('/Caches/tvcast/uploads/')) browse(paths[0].replace(/\/[^/]*$/, ''));
  } catch(e){ toast(e.message, true) }
  dropBusy = false; dropUI(false); poll(); loadHome();
}
function upload(f, i, n){
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open('POST', '/api/upload?name=' + encodeURIComponent(f.name));
    const label = 'Copying ' + f.name + (n > 1 ? ' (' + (i + 1) + ' of ' + n + ')' : '') + '\u2026';
    const why = 'Spotlight couldn\u2019t find it on disk, so it\u2019s being copied for the TV.';
    dropUI(true, label, 0, why);
    x.upload.onprogress = e => { if (e.lengthComputable) dropUI(true, label, e.loaded / e.total * 100, why); };
    x.onload = () => { let j = {}; try { j = JSON.parse(x.responseText) } catch(err){} x.status === 200 && j.path ? resolve(j.path) : reject(new Error(j.error || 'Copy failed')); };
    x.onerror = () => reject(new Error('Copy failed'));
    x.send(f);
  });
}

/* ---------- wiring ---------- */
$('#logo').innerHTML = I.tv; $('#searchIcon').innerHTML = I.search; $('#rescan').innerHTML = I.refresh; $('#editPath').innerHTML = I.edit;
$('#alertIcon').innerHTML = I.warn; $('#volIcon').innerHTML = I.vol; $('#art').innerHTML = I.tv;
$('#stop').innerHTML = I.stop; $('#back').innerHTML = I.back + '<small>30</small>'; $('#fwd').innerHTML = I.fwd + '<small>30</small>'; $('#toggle').innerHTML = I.play;

$('#rescan').onclick = () => loadDevices(true);
$('#quit').innerHTML = I.power; $('#next').innerHTML = I.next; $('#dropIcon').innerHTML = I.drop; $('#hintIcon').innerHTML = I.drop;
$('#next').onclick = () => ctl('next');
$('#quit').onclick = async () => {
  const busy = ['PLAYING', 'PAUSED_PLAYBACK'].includes(S.status.state) && S.status.now;
  if (busy && !confirm('Quit tvcast? This also stops the video on the TV.')) return;
  try { await api('/api/quit', {}); } catch(e){}
  toast('tvcast has quit. You can close this tab.');
  setTimeout(poll, 800);
};
$('#retry').onclick = () => loadDevices(true).then(poll);
$('#wake').onclick = () => { ctl('wake'); toast('Wake-up signal sent. Give the TV a few seconds.'); };
$('#dev').onchange = e => api('/api/device', {id: e.target.value}).then(poll).catch(err => toast(err.message, true));
$('#toggle').onclick = () => ctl('toggle');
$('#back').onclick = () => ctl('skip', -30);
$('#fwd').onclick = () => ctl('skip', 30);
$('#stop').onclick = () => ctl('stop');
$('#bar').oninput = e => { S.dragging = true; setRange(e.target, +e.target.value, +e.target.max); $('#pos').textContent = fmt(e.target.value); };
$('#bar').onchange = e => { S.dragging = false; ctl('seek', +e.target.value); };
$('#vol').oninput = e => { S.volDragging = true; setRange(e.target, +e.target.value, 100); $('#volv').textContent = e.target.value; };
$('#vol').onchange = e => { S.volDragging = false; ctl('volume', +e.target.value); };
$('#q').oninput = e => { S.q = e.target.value; renderBrowse(); };
$('#editPath').onclick = editPath;
document.querySelectorAll('.seg button').forEach(b => b.onclick = () => { S.sort = b.dataset.sort; store.set('tvcast.sort', S.sort); renderBrowse(); });
document.addEventListener('keydown', e => {
  if ($('#dlg').open || e.metaKey || e.ctrlKey || e.altKey) return;
  const typing = e.target.tagName === 'INPUT' && e.target.type === 'text';
  if (typing){ if (e.key === 'Escape'){ e.target.value = ''; S.q = ''; renderBrowse(); e.target.blur(); } return; }
  if (e.key === '/'){ e.preventDefault(); $('#q').focus(); }
  else if (e.key === ' ' && e.target.tagName !== 'BUTTON'){ e.preventDefault(); ctl('toggle'); }
  else if (e.key === 'ArrowRight' && e.target.type !== 'range') ctl('skip', 30);
  else if (e.key === 'ArrowLeft' && e.target.type !== 'range') ctl('skip', -30);
});

(async () => {
  await loadHome();
  loadDevices(false);
  browse(S.dir);
  poll();
  setInterval(() => { if (!document.hidden || Date.now() % 5000 < 1000) poll(); }, 1000);
  setInterval(loadHome, 15000);
})();
</script></body></html>
"""

if __name__ == "__main__":
    main()
