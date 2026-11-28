"""TLS integration of B timeline events through A to C's parser."""
from datetime import datetime, timedelta, timezone

from common.protocol import recv_message, send_message
from admin_gui.exam_events import ExamStore
from server.contracts import exam_event
from tests.test_server_exam_stream import ExamStreamTests


DEPARTURE_ID = "b8cb9b27-44de-4919-b4ec-b0a5cd7df253"


class ChromeTimelineTests(ExamStreamTests):
    def test_site_event_validation(self):
        event = self.event() | {"kind": "EXAM_TAB_SITE_CHANGED", "domain": "xn--bcher-kva.example"}
        self.assertEqual(exam_event(event, "PC-01")["domain"], event["domain"])
        for fields in (
            {"pc_id": "PC-02"}, {"exam_id": "../exam"}, {"domain": None}, {"domain": "localhost"},
            {"domain": "192.0.2.1"}, {"domain": "https://example.com"}, {"domain": "example.com/path"},
            {"domain": "example.com:443"}, {"domain": "-label.example"}, {"domain": "a" * 64 + ".example"},
            {"domain": ("a" * 63 + ".") * 4 + "example"},
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                exam_event(event | fields, "PC-01")

    def test_departure_id_is_optional_and_requires_lowercase_uuid_v4(self):
        for fields in (
            {"kind": "EXAM_TAB_CHANGED", "transition": "left"},
            {"kind": "EXAM_TAB_SITE_CHANGED", "domain": "example.com"},
        ):
            event = self.event(**fields)
            self.assertNotIn("departure_id", exam_event(event, "PC-01"))
            self.assertEqual(exam_event(event | {"departure_id": DEPARTURE_ID}, "PC-01")["departure_id"],
                             DEPARTURE_ID)
            for invalid in (None, 123, "", DEPARTURE_ID.upper(), DEPARTURE_ID.replace("-4919-", "-1919-"),
                            DEPARTURE_ID.replace("-b4ec-", "-74ec-"), DEPARTURE_ID + "\n"):
                with self.subTest(kind=event["kind"], invalid=invalid), self.assertRaises(ValueError):
                    exam_event(event | {"departure_id": invalid}, "PC-01")
        for transition in ("returned", "closed"):
            event = self.event(kind="EXAM_TAB_CHANGED", transition=transition, departure_id=DEPARTURE_ID)
            self.assertNotIn("departure_id", exam_event(event, "PC-01"))

    def test_site_event_tls_relay_and_audit_history(self):
        agent, registered = self.connect("agent")
        self.assertIs(registered["exam_chrome_tab_site_v1"], True)
        self.assertIs(registered["exam_chrome_tab_departure_id_v1"], True)
        subscriber, registered = self.connect(subscribe_exam=True)
        self.assertIs(registered["exam_chrome_tab_site_v1"], True)
        self.assertIs(registered["exam_chrome_tab_departure_id_v1"], True)
        send_message(subscriber, {"type": "LIST_DEVICES"})
        self.assertEqual(recv_message(subscriber)["type"], "DEVICE_LIST")

        now = datetime.now(timezone.utc)
        base = dict(type="EXAM_EVENT", version=1, pc_id="PC-01", exam_id="exam-1",
                    timestamp=now.isoformat(), departure_id=DEPARTURE_ID)
        left = dict(base, event_id="left-1", kind="EXAM_TAB_CHANGED", transition="left")
        event = dict(base, event_id="site-1", kind="EXAM_TAB_SITE_CHANGED", domain="docs.example.com")
        send_message(agent, left)
        self.assertEqual(recv_message(subscriber), left)
        send_message(agent, event | {"url": "https://docs.example.com/ignored", "title": "Ignored"})
        self.assertEqual(recv_message(subscriber), event)
        send_message(agent, event | {"domain": "duplicate.example"})
        self.barrier(agent)

        send_message(subscriber, dict(type="GET_AUDIT_HISTORY", version=1, request_id="site-history",
                                      pc_id="PC-01", kind="exam",
                                      start_at=(now - timedelta(seconds=5)).isoformat(),
                                      end_at=(now + timedelta(seconds=5)).isoformat()))
        reply = recv_message(subscriber)
        self.assertEqual(reply["type"], "AUDIT_HISTORY_RESULT")
        self.assertTrue(reply["done"])
        saved = [row["event"] for row in reply["rows"]]
        self.assertCountEqual(saved, [left, event])

    def test_chrome_events_are_durable_deduplicated_and_relayed(self):
        agent, registered = self.connect('agent')
        self.assertTrue(registered.get('exam_chrome_timeline_v1'))
        subscriber, _ = self.connect(subscribe_exam=True)
        send_message(subscriber, {'type': 'LIST_DEVICES'})
        self.assertEqual(recv_message(subscriber)['type'], 'DEVICE_LIST')
        events = [
            {'kind': 'EXAM_TAB_CHANGED', 'transition': value}
            for value in ('left', 'returned', 'closed')
        ] + [
            {'kind': 'EXAM_CAMERA_STATUS', 'status': value}
            for value in ('on', 'off', 'permission_denied', 'unavailable')
        ] + [
            {'kind': 'EXAM_TAB_MONITOR_STATUS', 'status': 'monitoring', 'reason': 'extension_connected'},
            {'kind': 'EXAM_TAB_MONITOR_STATUS', 'status': 'unavailable', 'reason': 'event_buffer_overflow', 'dropped_count': 2},
        ]
        store = ExamStore()
        for index, fields in enumerate(events):
            event = dict(type='EXAM_EVENT', version=1, pc_id='PC-01', exam_id='exam-1',
                         event_id=f'chrome-{index}', timestamp=datetime.now(timezone.utc).isoformat(), **fields)
            send_message(agent, event)
            self.assertEqual(recv_message(subscriber), event)
            store.accept(event)
            send_message(agent, event)
        self.barrier(agent)
        count = self.audit.db.execute('SELECT count(*) FROM exam_events').fetchone()[0]
        self.assertEqual(count, len(events))
