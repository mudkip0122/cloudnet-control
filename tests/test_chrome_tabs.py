from io import BytesIO
from argparse import Namespace
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import socket
import sqlite3
import ssl
import struct
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from agent.chrome_native_host import read_message, serve
from agent.chrome_tabs import ChromeTabMonitor, MAX_EVENTS, TabStore
from agent.exam import ExamMonitor
from agent.main import register, stream
from common.protocol import recv_message


def frame(**request):
    body = json.dumps(request).encode("utf-8")
    return struct.pack("=I", len(body)) + body


class ChromeTabTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.store = TabStore(Path(directory) / "chrome-tabs.sqlite3")

    def send(self, *requests):
        output = BytesIO()
        serve(BytesIO(b"".join(frame(**request) for request in requests)), output, self.store)
        output.seek(0)
        statuses = []
        while (response := read_message(output)) is not None:
            statuses.append(response["status"])
        return statuses

    def test_native_messages_require_active_exam_and_report_only_transitions(self):
        attach = {"kind": "attach"}
        self.assertEqual(self.send(attach), ["exam_off"])
        self.assertFalse(self.store.path.exists())
        self.assertTrue(self.store.start("exam-session"))
        self.assertEqual(self.send(attach, {"kind": "heartbeat"},
                                   {"kind": "transition", "transition": "left"},
                                   {"kind": "transition", "transition": "returned"},
                                   {"kind": "transition", "transition": "closed"}),
                         ["monitoring", "monitoring", "monitoring", "monitoring", "tab_closed"])
        attached, dropped, events = self.store.poll("exam-session")
        self.assertFalse(attached)
        self.assertEqual(dropped, 0)
        self.assertEqual([event[0] for event in events],
                         ["monitor_attached", "left", "returned", "closed", "monitor_detached"])
        self.assertEqual(self.send(attach, {"kind": "transition", "transition": "left", "url": "example"}),
                         ["monitoring", "invalid_message"])
        self.assertEqual([event[0] for event in self.store.poll("exam-session")[2]],
                         ["monitor_attached", "monitor_detached"])

    def test_binding_is_exclusive_and_old_exam_cannot_report_to_new_exam(self):
        self.assertTrue(self.store.start("first"))
        self.assertEqual(self.store.attach("host-one"), ("monitoring", "first"))
        self.assertEqual(self.store.attach("host-two"), ("tab_already_selected", None))
        self.assertFalse(self.store.start("second"))
        self.store.stop("first")
        self.assertTrue(self.store.start("second"))
        self.assertEqual(self.store.report("first", "host-one", "left"), "exam_off")
        self.assertEqual(self.store.poll("second"), (False, 0, []))
        self.assertEqual(self.store.attach("host-two"), ("monitoring", "second"))

    def test_waiting_for_exam_and_camera_status_never_accept_media_payloads(self):
        waiting = {"kind": "attach", "wait": True}
        self.assertEqual(self.send(waiting, waiting), ["waiting_for_exam", "waiting_for_exam"])
        self.assertFalse(self.store.path.exists())
        self.store.start("session")
        self.assertEqual(self.send(waiting, waiting, {"kind": "camera", "state": "on"},
                                   {"kind": "camera", "state": "off", "frame": "unexpected"}),
                         ["monitoring", "monitoring", "monitoring", "invalid_message"])
        self.assertEqual([event[0] for event in self.store.poll("session")[2]],
                         ["monitor_attached", "camera_on", "monitor_detached"])

    def test_expired_host_is_reported_as_unavailable_and_can_be_rebound(self):
        with patch("agent.chrome_tabs.time.time", return_value=100):
            self.store.start("session")
            self.store.attach("host-one")
        with patch("agent.chrome_tabs.time.time", return_value=106):
            self.store.poll("session")
        with patch("agent.chrome_tabs.time.time", return_value=109):
            self.assertEqual(self.store.poll("session"), (False, 0, [("monitor_detached", 108, None, None)]))
            self.assertEqual(self.store.report("session", "host-one", "left"), "exam_off")
            self.assertEqual(self.store.attach("host-two"), ("monitoring", "session"))

    def test_queue_is_bounded_and_drained_once(self):
        self.store.start("session")
        self.store.attach("host")
        for _ in range(MAX_EVENTS):
            self.store.report("session", "host", "left")
        attached, dropped, events = self.store.poll("session")
        self.assertTrue(attached)
        self.assertEqual(dropped, 1)
        self.assertEqual(len(events), MAX_EVENTS)
        self.assertEqual(self.store.poll("session"), (True, 0, []))

    def test_site_messages_are_scoped_to_an_away_tab_and_reject_non_domains(self):
        self.store.start("session")
        attach = {"kind": "attach"}
        left = {"kind": "transition", "transition": "left"}
        returned = {"kind": "transition", "transition": "returned"}
        site = {"kind": "site", "domain": "www.example.com"}
        self.assertEqual(self.send(attach, site), ["monitoring", "invalid_message"])
        self.assertEqual(self.send(attach, left, site, returned, site),
                         ["monitoring", "monitoring", "monitoring", "monitoring", "invalid_message"])
        for domain in ("https://example.com", "example.com?q=private", "192.168.0.1",
                       "example.com\n", ["example.com"]):
            self.assertEqual(self.send(attach, left, site | {"domain": domain}),
                             ["monitoring", "monitoring", "invalid_message"])
        events = self.store.poll("session")[2]
        self.assertEqual([domain for kind, _, domain, _ in events if kind == "site"], ["www.example.com"])

    def test_native_host_rejects_invalid_or_unmatched_departure_ids(self):
        self.store.start("session")
        departure_id = str(uuid4())
        attach = {"kind": "attach"}
        left = {"kind": "transition", "transition": "left", "departure_id": departure_id}
        site = {"kind": "site", "domain": "www.example.com", "departure_id": departure_id}
        self.assertEqual(self.send(attach, left | {"departure_id": "invalid"}),
                         ["monitoring", "invalid_message"])
        self.assertEqual(self.send(attach, left, site | {"departure_id": str(uuid4())}),
                         ["monitoring", "monitoring", "invalid_message"])
        self.assertEqual(self.send(attach, left, site, site),
                         ["monitoring", "monitoring", "monitoring", "invalid_message"])
        events = self.store.poll("session")[2]
        self.assertEqual([(domain, link) for kind, _, domain, link in events if kind == "site"],
                         [("www.example.com", departure_id)])

    def test_site_queue_migrates_existing_db_and_keeps_legacy_events(self):
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("CREATE TABLE tab_events (id INTEGER PRIMARY KEY, transition TEXT NOT NULL, observed REAL NOT NULL)")
            db.execute("INSERT INTO tab_events (transition, observed) VALUES ('left', 10)")
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT transition, observed, domain, departure_id FROM tab_events").fetchall(),
                             [("left", 10, None, None)])

    def test_monitor_logs_sites_locally_and_forwards_them_only_with_a_site_sender(self):
        exam = ExamMonitor("PC-02", "timeline")
        monitor = ChromeTabMonitor(exam.pc_id, self.store)
        self.addCleanup(monitor.stop)
        legacy, sites = [], []
        departure_id = str(uuid4())
        left = {"kind": "transition", "transition": "left", "departure_id": departure_id}
        attach = {"kind": "attach"}
        with self.assertLogs("cloudnet.agent", level="INFO") as logs:
            monitor.poll(exam, legacy.append)
            self.send(attach, left, {"kind": "site", "domain": "first.example.com", "departure_id": departure_id})
            monitor.next_poll = 0
            monitor.poll(exam, legacy.append)
            self.send(attach, left, {"kind": "site", "domain": "second.example.com", "departure_id": departure_id})
            monitor.next_poll = 0
            monitor.poll(exam, legacy.append, send_site=sites.append)
        self.assertIn("domain=first.example.com", "\n".join(logs.output))
        self.assertNotIn("EXAM_TAB_SITE_CHANGED", [event["kind"] for event in legacy])
        self.assertEqual(len(sites), 1)
        self.assertTrue(all("departure_id" not in event for event in legacy + sites))
        self.assertEqual((sites[0]["kind"], sites[0]["domain"], sites[0]["pc_id"], sites[0]["exam_id"]),
                         ("EXAM_TAB_SITE_CHANGED", "second.example.com", "PC-02", "timeline"))

    def test_agent_logs_and_releases_state_when_exam_ends(self):
        monitor = ChromeTabMonitor("PC-02", self.store)
        exam = SimpleNamespace(exam_id="demo")
        with self.assertLogs("cloudnet.agent", level="INFO") as logs:
            with patch("agent.chrome_tabs.time.monotonic", side_effect=[20, 21, 22]):
                monitor.poll(exam)
                status, session = self.store.attach("host")
                self.assertEqual(status, "monitoring")
                monitor.poll(exam)
                self.store.report(session, "host", "left")
                monitor.poll(exam)
            monitor.stop()
        self.assertIn("Chrome tab monitor unavailable", "\n".join(logs.output))
        self.assertIn("Chrome tab monitor monitoring", "\n".join(logs.output))
        self.assertIn("Chrome exam tab left: pc=PC-02 exam=demo", "\n".join(logs.output))
        self.assertEqual(self.store.report(session, "host", "returned"), "exam_off")

    def test_rejects_invalid_frame_before_reading_body(self):
        with self.assertRaises(ValueError):
            read_message(BytesIO(struct.pack("=I", 1025)))

    def test_camera_frame_reaches_agent_only_while_camera_is_on(self):
        exam = SimpleNamespace(exam_id="camera-test")
        monitor = ChromeTabMonitor("PC-02", self.store, share_camera=True)
        self.addCleanup(monitor.stop)
        sent = []
        replies = []
        encoded = base64.b64encode(b"\xff\xd8test\xff\xd9").decode("ascii")

        class BridgeOutput(BytesIO):
            def flush(self):
                self.seek(0)
                replies.append(read_message(self))
                self.seek(0)
                self.truncate()
                if len(replies) in (3, 5):
                    monitor.next_poll = 0
                    monitor.poll(exam, send_camera=sent.append)

        monitor.poll(exam, send_camera=sent.append)
        requests = b"".join([
            frame(kind="attach"), frame(kind="camera", state="on"),
            frame(kind="camera_frame", data=encoded), frame(kind="camera", state="off"),
            frame(kind="camera_frame", data=encoded),
        ])
        serve(BytesIO(requests), BridgeOutput(), self.store)

        self.assertTrue(replies[0]["share_camera"])
        self.assertEqual(replies[-1]["status"], "invalid_message")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["type"], "EXAM_CAMERA_FRAME")
        self.assertEqual(sent[0]["exam_id"], exam.exam_id)
        self.assertEqual(sent[0]["data"], encoded)

    def test_camera_capability_requires_opt_in_tls_and_current_registration(self):
        args = Namespace(pc_id="PC-02", pc_name="Test", host="localhost", port=5000,
                         token="test", share_exam_camera=False)
        connection = Mock(spec=ssl.SSLSocket)
        accepted = {"type": "REGISTER_RESULT", "ok": True, "pc_id": args.pc_id}
        capability = accepted | {"exam_camera_stream_v1": True}
        with patch("agent.main.send_message"), patch("agent.main.recv_message", side_effect=[
                capability, capability, capability, accepted]):
            register(connection, args)
            self.assertFalse(args.session_camera_enabled)
            args.share_exam_camera = True
            register(Mock(), args)
            self.assertFalse(args.session_camera_enabled)
            register(connection, args)
            self.assertTrue(args.session_camera_enabled)
            register(connection, args)
            self.assertFalse(args.session_camera_enabled)

    def test_timeline_uses_observation_times_and_keeps_quick_disconnect_and_reconnect(self):
        exam = ExamMonitor("PC-02", "timeline")
        monitor = ChromeTabMonitor(exam.pc_id, self.store)
        sent = []
        self.addCleanup(monitor.stop)
        with patch("agent.chrome_tabs.time.monotonic", side_effect=[10, 11, 12]), \
             patch("agent.chrome_tabs.time.time", return_value=100) as clock:
            monitor.poll(exam, sent.append)
            self.store.attach("host-one")
            clock.return_value = 100.25
            self.store.report(monitor.session, "host-one", "left")
            self.store.report(monitor.session, "host-one", "camera_on")
            clock.return_value = 101
            self.store.detach(monitor.session, "host-one")
            clock.return_value = 102
            self.store.attach("host-two")
            self.store.report(monitor.session, "host-two", "camera_off")
            monitor.poll(exam, sent.append)
            monitor.poll(exam, sent.append)

        self.assertEqual([(e["kind"], e.get("transition") or e["status"]) for e in sent], [
            ("EXAM_TAB_MONITOR_STATUS", "unavailable"), ("EXAM_TAB_MONITOR_STATUS", "monitoring"),
            ("EXAM_TAB_CHANGED", "left"), ("EXAM_CAMERA_STATUS", "on"),
            ("EXAM_TAB_MONITOR_STATUS", "unavailable"), ("EXAM_TAB_MONITOR_STATUS", "monitoring"),
            ("EXAM_CAMERA_STATUS", "off"),
        ])
        self.assertEqual(sent[2]["timestamp"], "1970-01-01T00:01:40.250000Z")
        self.assertEqual(sent[4]["timestamp"], "1970-01-01T00:01:41Z")
        self.assertEqual(len({event["event_id"] for event in sent}), len(sent))
        for event in sent:
            self.assertEqual((event["type"], event["version"], event["pc_id"], event["exam_id"]),
                             ("EXAM_EVENT", 1, "PC-02", "timeline"))

    def test_timeline_replaces_a_full_queue_with_coverage_notice_after_the_delivered_events(self):
        exam = ExamMonitor("PC-02", "timeline")
        monitor = ChromeTabMonitor(exam.pc_id, self.store)
        self.addCleanup(monitor.stop)
        sent = []
        with patch("agent.chrome_tabs.time.monotonic", side_effect=[10, 11]):
            monitor.poll(exam, sent.append)
            self.store.attach("host")
            for _ in range(MAX_EVENTS):
                self.store.report(monitor.session, "host", "returned")
            monitor.poll(exam, sent.append)
        self.assertEqual(sent[-2]["reason"], "event_buffer_overflow")
        self.assertEqual(sent[-2]["dropped_count"], 1)
        self.assertEqual(sent[-1]["status"], "monitoring")

    def test_timeline_capability_requires_authenticated_tls_and_is_reset_on_reconnect(self):
        args = Namespace(pc_id="PC-02", pc_name="Test", host="localhost", port=5000, token="test")
        connection = Mock(spec=ssl.SSLSocket)
        accepted = {"type": "REGISTER_RESULT", "ok": True, "pc_id": args.pc_id, "exam_events_v1": True}
        site_capability = accepted | {"exam_chrome_timeline_v1": True, "exam_chrome_tab_site_v1": True}
        capability = site_capability | {"exam_chrome_tab_departure_id_v1": True}
        with patch("agent.main.send_message"), patch("agent.main.recv_message", side_effect=[
                capability, site_capability, accepted, capability | {"exam_events_v1": False}, capability, capability,
                capability | {"exam_chrome_tab_site_v1": False}]):
            register(connection, args)
            self.assertTrue(args.session_chrome_timeline_enabled)
            self.assertTrue(args.session_chrome_tab_site_enabled)
            self.assertTrue(args.session_chrome_tab_departure_id_enabled)
            register(connection, args)
            self.assertTrue(args.session_chrome_tab_site_enabled)
            self.assertFalse(args.session_chrome_tab_departure_id_enabled)
            register(connection, args)
            self.assertFalse(args.session_chrome_timeline_enabled)
            self.assertFalse(args.session_chrome_tab_site_enabled)
            register(connection, args)
            self.assertFalse(args.session_chrome_timeline_enabled)
            self.assertFalse(args.session_chrome_tab_site_enabled)
            register(Mock(), args)
            self.assertFalse(args.session_chrome_timeline_enabled)
            self.assertFalse(args.session_chrome_tab_site_enabled)
            args.token = None
            register(connection, args)
            self.assertFalse(args.session_chrome_timeline_enabled)
            self.assertFalse(args.session_chrome_tab_site_enabled)
            args.token = "test"
            register(connection, args)
            self.assertTrue(args.session_chrome_timeline_enabled)
            self.assertFalse(args.session_chrome_tab_site_enabled)
            self.assertFalse(args.session_chrome_tab_departure_id_enabled)

    def test_stream_sends_negotiated_timeline_messages_over_the_agent_socket(self):
        args = Namespace(pc_id="PC-02", exam_mode=True, exam_id="timeline", forbid_process=["notepad.exe"],
                         exam_poll_interval=60, watch_chrome_tabs=True, session_chrome_timeline_enabled=True,
                         session_chrome_tab_site_enabled=True, session_chrome_tab_departure_id_enabled=True)
        departure_id = str(uuid4())
        monitor = ChromeTabMonitor(args.pc_id, self.store)
        client, peer = socket.socketpair()
        peer.settimeout(4)
        finished = Event()

        def samples(_pc_id):
            finished.wait(4)
            yield {"type": "METRICS", "pc_id": args.pc_id}

        with client, peer, patch("agent.main.ChromeTabMonitor", return_value=monitor), \
             patch("agent.collect.samples", samples), patch.object(ExamMonitor, "scan", return_value=[]), \
             ThreadPoolExecutor(max_workers=1) as executor:
            result = executor.submit(stream, client, args)
            try:
                self.assertEqual(recv_message(peer)["reason"], "awaiting_extension")
                self.assertEqual(self.send({"kind": "attach"},
                                           {"kind": "transition", "transition": "left", "departure_id": departure_id},
                                           {"kind": "site", "domain": "www.example.com", "departure_id": departure_id},
                                           {"kind": "site", "domain": "later.example.com"},
                                           {"kind": "camera", "state": "on"}),
                                 ["monitoring"] * 5)
                events = [recv_message(peer) for _ in range(6)]
                self.assertEqual([event["kind"] for event in events], ["EXAM_TAB_MONITOR_STATUS",
                                 "EXAM_TAB_CHANGED", "EXAM_TAB_SITE_CHANGED", "EXAM_TAB_SITE_CHANGED", "EXAM_CAMERA_STATUS",
                                 "EXAM_TAB_MONITOR_STATUS"])
                self.assertEqual(events[2]["domain"], "www.example.com")
                self.assertEqual([event.get("departure_id") for event in events],
                                 [None, departure_id, departure_id, None, None, None])
                self.assertEqual(events[-1]["status"], "unavailable")
            finally:
                finished.set()
            self.assertEqual(result.result(timeout=4), 1)
