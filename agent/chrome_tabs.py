"""Local Chrome handoff and optional timeline events for an active exam."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import logging
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

from agent.exam_camera import CameraFrames

LOG = logging.getLogger("cloudnet.agent")
DEFAULT_DB = Path(__file__).resolve().parents[1] / "runtime" / "chrome-tabs.sqlite3"
LEASE_SECONDS = 8
MAX_EVENTS = 128
TRANSITIONS = ("left", "returned", "closed")
CAMERA_STATES = ("on", "permission_denied", "unavailable", "off")
WEB_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
DEPARTURE_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def valid_domain(value):
    return isinstance(value, str) and len(value) <= 253 and WEB_DOMAIN.fullmatch(value) is not None


def valid_departure_id(value):
    return isinstance(value, str) and DEPARTURE_ID.fullmatch(value) is not None


class TabStore:
    def __init__(self, path=DEFAULT_DB):
        self.path = path

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS tab_session (
                slot INTEGER PRIMARY KEY CHECK(slot = 1), session TEXT NOT NULL,
                agent_until REAL NOT NULL, host TEXT, host_until REAL, dropped INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS tab_events (
                id INTEGER PRIMARY KEY, transition TEXT NOT NULL, observed REAL NOT NULL,
                domain TEXT, departure_id TEXT)""")
            columns = {column[1] for column in db.execute("PRAGMA table_info(tab_events)")}
            if "domain" not in columns:
                db.execute("ALTER TABLE tab_events ADD COLUMN domain TEXT")
            if "departure_id" not in columns:
                db.execute("ALTER TABLE tab_events ADD COLUMN departure_id TEXT")
            db.execute("""CREATE TABLE IF NOT EXISTS camera_route (
                session TEXT PRIMARY KEY, port INTEGER NOT NULL)""")
            yield db

    def start(self, session, camera_port=None):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            now = time.time()
            active = db.execute("SELECT 1 FROM tab_session WHERE agent_until > ?", (now,)).fetchone()
            if active:
                return False
            db.execute("DELETE FROM camera_route")
            if camera_port is not None:
                db.execute("INSERT INTO camera_route VALUES (?, ?)", (session, camera_port))
            db.execute("DELETE FROM tab_events")
            db.execute("INSERT OR REPLACE INTO tab_session VALUES (1, ?, ?, NULL, NULL, 0)",
                       (session, now + LEASE_SECONDS))
            return True

    def poll(self, session):
        with self.transaction() as db:
            now = time.time()
            current = db.execute("SELECT host_until FROM tab_session WHERE session = ?", (session,)).fetchone()
            if current is None:
                return None
            host_until, = current
            attached = host_until is not None and host_until > now
            if host_until is not None and not attached:
                db.execute("UPDATE tab_session SET host = NULL, host_until = NULL")
                self.record(db, "monitor_detached", host_until)
            events = db.execute("SELECT transition, observed, domain, departure_id FROM tab_events ORDER BY id").fetchall()
            dropped, = db.execute("SELECT dropped FROM tab_session").fetchone()
            db.execute("DELETE FROM tab_events")
            db.execute("UPDATE tab_session SET agent_until = ?, dropped = 0", (now + LEASE_SECONDS,))
            return attached, dropped, events

    def stop(self, session):
        with self.transaction() as db:
            if db.execute("DELETE FROM tab_session WHERE session = ?", (session,)).rowcount:
                db.execute("DELETE FROM tab_events")
                db.execute("DELETE FROM camera_route WHERE session = ?", (session,))

    def camera_port(self, session, host):
        with self.transaction() as db:
            now = time.time()
            route = db.execute("""SELECT port FROM camera_route JOIN tab_session USING (session)
                                  WHERE session = ? AND host = ? AND agent_until > ? AND host_until > ?""",
                               (session, host, now, now)).fetchone()
            return route[0] if route else None

    def attach(self, host):
        if not self.path.is_file():
            return "exam_off", None
        with self.transaction() as db:
            now = time.time()
            current = db.execute("SELECT session, host, host_until FROM tab_session WHERE agent_until > ?",
                                 (now,)).fetchone()
            if current is None:
                return "exam_off", None
            session, current_host, host_until = current
            if current_host is not None and current_host != host and host_until > now:
                return "tab_already_selected", None
            if host_until is not None and host_until <= now:
                self.record(db, "monitor_detached", host_until)
            if host_until is None or host_until <= now:
                self.record(db, "monitor_attached", now)
            db.execute("UPDATE tab_session SET host = ?, host_until = ?", (host, now + LEASE_SECONDS))
            return "monitoring", session

    def report(self, session, host, transition=None, *, domain=None, departure_id=None):
        with self.transaction() as db:
            now = time.time()
            active = db.execute("""UPDATE tab_session SET host_until = ? WHERE session = ? AND host = ?
                                  AND agent_until > ? AND host_until > ?""",
                                (now + LEASE_SECONDS, session, host, now, now)).rowcount
            if not active:
                return "exam_off"
            if transition is not None:
                self.record(db, transition, now, domain=domain, departure_id=departure_id)
            return "monitoring"

    @staticmethod
    def record(db, transition, observed, *, domain=None, departure_id=None):
        count, = db.execute("SELECT COUNT(*) FROM tab_events").fetchone()
        if count >= MAX_EVENTS:
            db.execute("UPDATE tab_session SET dropped = dropped + 1")
        else:
            db.execute("INSERT INTO tab_events (transition, observed, domain, departure_id) VALUES (?, ?, ?, ?)",
                       (transition, observed, domain, departure_id))

    def detach(self, session, host):
        with self.transaction() as db:
            now = time.time()
            current = db.execute("SELECT host_until FROM tab_session WHERE session = ? AND host = ?",
                                 (session, host)).fetchone()
            if current is not None:
                db.execute("UPDATE tab_session SET host = NULL, host_until = NULL")
                self.record(db, "monitor_detached", min(current[0], now))


class ChromeTabMonitor:
    def __init__(self, pc_id, store=None, *, share_camera=False):
        self.pc_id = pc_id
        self.store = store or TabStore()
        self.exam = None
        self.session = None
        self.status = None
        self.next_poll = 0
        self.share_camera = share_camera
        self.camera_frames = None
        self.camera_on = False

    def poll(self, exam, send=None, *, send_camera=None, send_site=None, link_departures=False):
        if exam is not self.exam:
            self.stop()
            self.exam = exam
        now = time.monotonic()
        if exam is None or now < self.next_poll:
            return
        self.next_poll = now + 0.5
        observation = self.read_store()
        if observation is None:
            self.camera_on = False
            if self.camera_frames is not None and self.session is not None:
                self.camera_frames.latest(self.session)
            self.set_status("unavailable", "local_store_unavailable", send)
            return

        attached, dropped, events = observation
        disconnected = False
        if self.status is None and not events:
            self.set_status("unavailable", "awaiting_extension", send)
        for transition, observed, domain, departure_id in events:
            correlation = {"departure_id": departure_id} if link_departures and departure_id is not None else {}
            if transition == "monitor_attached":
                self.set_status("monitoring", "extension_connected", send, observed=observed)
            elif transition == "monitor_detached":
                disconnected = True
                self.camera_on = False
                self.set_status("unavailable", "extension_disconnected", send, observed=observed)
            elif transition.startswith("camera_"):
                status = transition.removeprefix("camera_")
                self.camera_on = status == "on"
                LOG.info("Chrome exam camera %s: pc=%s exam=%s observed_epoch=%.3f",
                         status, self.pc_id, exam.exam_id, observed)
                self.emit(send, "EXAM_CAMERA_STATUS", observed, status=status)
            elif transition in TRANSITIONS:
                LOG.info("Chrome exam tab %s: pc=%s exam=%s observed_epoch=%.3f",
                         transition, self.pc_id, exam.exam_id, observed)
                self.emit(send, "EXAM_TAB_CHANGED", observed, transition=transition, **correlation)
            elif transition == "site" and valid_domain(domain):
                LOG.info("Chrome exam tab site: pc=%s exam=%s domain=%s observed_epoch=%.3f",
                         self.pc_id, exam.exam_id, domain, observed)
                self.emit(send_site, "EXAM_TAB_SITE_CHANGED", observed, domain=domain, **correlation)
        if dropped:
            self.camera_on = False
            LOG.warning("Chrome tab events dropped: pc=%s exam=%s count=%s", self.pc_id, exam.exam_id, dropped)
            self.set_status("unavailable", "event_buffer_overflow", send, dropped_count=dropped)
        if attached:
            self.set_status("monitoring", "extension_connected", send)
        else:
            self.camera_on = False
            self.set_status("unavailable", "extension_disconnected", send)
        if self.camera_frames is not None:
            frame = self.camera_frames.latest(self.session)
            if frame and attached and self.camera_on and not disconnected and send_camera is not None:
                timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                send_camera({"type": "EXAM_CAMERA_FRAME", "version": 1, "pc_id": self.pc_id,
                             "exam_id": exam.exam_id, "timestamp": timestamp,
                             "format": "jpeg", "data": frame})

    def read_store(self):
        try:
            if self.session is None:
                session = uuid4().hex
                if self.share_camera and self.camera_frames is None:
                    try:
                        self.camera_frames = CameraFrames()
                    except OSError:
                        LOG.warning("Could not open the local exam camera receiver")
                        self.share_camera = False
                if not self.store.start(session, self.camera_frames.port if self.camera_frames else None):
                    return None
                self.session = session
            observation = self.store.poll(self.session)
            if observation is None:
                self.session = None
            return observation
        except (OSError, sqlite3.Error):
            return None

    def emit(self, send, kind, observed=None, **fields):
        if send is None:
            return
        message = self.exam.event(kind, **fields)
        if observed is not None:
            message["timestamp"] = datetime.fromtimestamp(observed, timezone.utc).isoformat().replace("+00:00", "Z")
        send(message)

    def set_status(self, status, reason, send, *, observed=None, dropped_count=0):
        if status != self.status or dropped_count:
            self.status = status
            LOG.info("Chrome tab monitor %s: pc=%s exam=%s", status, self.pc_id, self.exam.exam_id)
            fields = {"status": status, "reason": reason}
            if dropped_count:
                fields["dropped_count"] = dropped_count
            self.emit(send, "EXAM_TAB_MONITOR_STATUS", observed, **fields)

    def stop(self):
        if self.camera_frames is not None:
            self.camera_frames.close()
            self.camera_frames = None
        self.camera_on = False
        if self.session is not None:
            try:
                self.store.stop(self.session)
            except (OSError, sqlite3.Error):
                LOG.warning("Chrome tab monitor could not close local state; session will expire")
        self.exam = self.session = self.status = None
        self.next_poll = 0
