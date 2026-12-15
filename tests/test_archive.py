import asyncio
import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import requests

from archive import chzzk_api, cookie_manager, naver_auth, recorder, recovery, video_processor, youtube_uploader
from archive.database import Database
from archive.monitor import EndConfirmation
from archive.task_manager import Manager, broadcast_metadata, broadcast_upload_status

class MonitorTests(unittest.TestCase):
    def test_invalid_status_is_not_closed(self):
        with patch.object(chzzk_api, "query", return_value={"status": "UNAVAILABLE"}):
            with self.assertRaises(chzzk_api.LookupError):
                chzzk_api.live("x")

    def test_network_failure(self):
        with patch.object(chzzk_api.requests, "get", side_effect=requests.Timeout):
            with self.assertRaisesRegex(chzzk_api.LookupError, "네트워크"):
                chzzk_api.live("x")

    def test_profile_uses_discovered_proxy(self):
        response = Mock(status_code=200)
        response.json.return_value = {"code": 200, "content": {"channelName": "아야츠노 유니"}}
        proxy = {"https": "http://proxy.example:8080"}
        with patch.object(chzzk_api, "proxies_for", return_value=proxy), \
                patch.object(chzzk_api.requests, "get", return_value=response) as get:
            self.assertEqual(chzzk_api.profile("a" * 32)["channelName"], "아야츠노 유니")
        self.assertEqual(get.call_args.kwargs["proxies"], proxy)
        self.assertFalse(get.call_args.kwargs["allow_redirects"])

    def test_vod_metadata_uses_same_user_agent_as_streamlink(self):
        from streamlink import Streamlink

        data = {"adult": False, "channel": {"channelName": "시험"}}
        response = Mock(status_code=200)
        response.json.return_value = {"code": 200, "content": data}
        with patch.object(chzzk_api.requests, "get", return_value=response) as get:
            self.assertEqual(chzzk_api.vod("123"), data)
        self.assertEqual(get.call_args.args[0], f"{chzzk_api.API}/v3/videos/123")
        self.assertEqual(get.call_args.kwargs["headers"]["User-Agent"], Streamlink().http.headers["User-Agent"])

    def test_vod_uses_same_endpoint_for_listing_and_streamlink(self):
        cookies = {"NID_AUT": "test", "NID_SES": "test"}
        data = {"adult": False, "channel": {"channelName": "시험"}}
        payload = {"code": 200, "content": data}
        with patch.object(chzzk_api, "request_http", return_value=payload) as request, \
                patch.object(chzzk_api, "request_payload") as v2:
            self.assertEqual(chzzk_api.vod("123", cookies), data)
            with requests.Session() as session:
                chzzk_api.configure_streamlink(session, "123", cookies, video=True)
                response = session.get(f"{chzzk_api.API}/v2/videos/123")
                self.assertEqual(response.json(), payload)
            self.assertEqual(request.call_count, 2)
            for call in request.call_args_list:
                self.assertEqual(call.args, (f"{chzzk_api.API}/v3/videos/123", cookies))
            v2.assert_not_called()

    def test_vod_falls_back_to_v2_on_network_failure_but_not_on_permission_failure(self):
        data = {"adult": False, "channel": {"channelName": "시험"}}
        with patch.object(chzzk_api, "request_http", side_effect=chzzk_api.TransportFailure("test timeout")), \
                patch.object(chzzk_api, "request_payload", return_value={"code": 200, "content": data}) as fallback:
            self.assertEqual(chzzk_api.vod("123"), data)
            fallback.assert_called_once_with(f"{chzzk_api.API}/v2/videos/123", None)
        with patch.object(chzzk_api, "request_http", return_value={"code": 403}), \
                patch.object(chzzk_api, "request_payload") as fallback:
            with self.assertRaisesRegex(chzzk_api.LookupError, "시청 권한"):
                chzzk_api.vod("123")
            fallback.assert_not_called()

    def test_network_diagnostics_keep_secrets_out_of_errors(self):
        cases = (
            (requests.exceptions.SSLError, "HTTPS 인증서"),
            (requests.exceptions.ProxyError, "프록시 연결"),
            (requests.exceptions.ConnectionError, "서버 연결"),
        )
        for error, message in cases:
            with self.subTest(error=error), patch.object(
                    chzzk_api.requests, "get", side_effect=error("secret")):
                with self.assertRaisesRegex(chzzk_api.LookupError, message) as caught:
                    chzzk_api.profile("a" * 32)
                self.assertNotIn("secret", str(caught.exception))

    def test_browser_fallback_is_reused_by_monitor_and_streamlink(self):
        cid = "a" * 32
        cookies = {"NID_AUT": "test", "NID_SES": "test"}
        payload = {"code": 200, "content": {"status": "OPEN", "adult": False, "liveId": 123}}
        browser = Mock(return_value=payload)
        with patch.object(chzzk_api, "browser_transport", browser), \
                patch.object(chzzk_api, "prefer_browser", False), \
                patch.object(chzzk_api.requests, "get", side_effect=requests.Timeout) as direct:
            self.assertEqual(chzzk_api.live(cid, cookies)["liveId"], 123)
            self.assertEqual(chzzk_api.live(cid, cookies)["liveId"], 123)
            self.assertEqual(direct.call_count, 1)
            with requests.Session() as session:
                chzzk_api.configure_streamlink(session, cid, cookies)
                response = session.get(f"{chzzk_api.API}/v2/channels/{cid}/live-detail")
                self.assertEqual(response.json(), payload)
            self.assertEqual(browser.call_count, 3)
            self.assertTrue(all(call.args[1] == cookies for call in browser.call_args_list))

    def test_http_authorization_failure_does_not_change_transport(self):
        with patch.object(chzzk_api, "browser_transport") as browser, \
                patch.object(chzzk_api, "prefer_browser", False), \
                patch.object(chzzk_api.requests, "get", return_value=Mock(status_code=403)):
            with self.assertRaisesRegex(chzzk_api.LookupError, "권한"):
                chzzk_api.profile("a" * 32)
        browser.assert_not_called()

    def test_end_requires_consecutive_closed_responses(self):
        state = EndConfirmation()
        self.assertFalse(state.update({"status": "CLOSE"}, 1, 2))
        self.assertFalse(state.update(None, 1, 2))
        self.assertFalse(state.update({"status": "CLOSE"}, 1, 2))
        self.assertTrue(state.update({"status": "CLOSE"}, 1, 2))

    def test_next_broadcast_ends_previous_id(self):
        self.assertTrue(EndConfirmation().update({"status": "OPEN", "liveId": 2}, 1, 2))

    def test_live_date_in_seoul_and_adult_flag(self):
        data = broadcast_metadata({"openDate": "2026-04-01T15:05:00Z", "adult": True},
                                  {"name": "시험"})
        self.assertEqual(data["date"], "2026-04-02")
        self.assertTrue(data["adult"])

    def test_cookie_import_uses_approved_domain_and_cookie_names(self):
        cookies = cookie_manager.netscape(
            "#HttpOnly_.naver.com\tTRUE\t/\tTRUE\t0\tNID_AUT\tabc\n"
            ".naver.com\tTRUE\t/\tTRUE\t0\tNID_SES\tdef\n"
            ".naver.com.example\tTRUE\t/\tTRUE\t0\tNID_SES\tbad")
        self.assertEqual(cookies, {"NID_AUT": "abc", "NID_SES": "def"})

class InboxTests(unittest.IsolatedAsyncioTestCase):
    def test_notification_parser_reads_only_chzzk_live_alerts(self):
        first, second = "a" * 32, "b" * 32
        response = Mock(status_code=200)
        response.json.return_value = {"code": 200, "content": {"result": {"today": [
            {"notificationId": 123, "notificationType": "GLIVE_LIVE_OPEN",
             "read": True, "landingPcUrl": f"/live/{first}"},
            {"notificationId": 124, "notificationType": "GLIVE_LIVE_OPEN",
             "landingUrl": f"https://chzzk.naver.com/live/{second}?test=1"},
            {"notificationId": 125, "notificationType": "GLIVE_VIDEO_UPLOAD",
             "landingPcUrl": f"/live/{first}"},
            {"notificationId": 126, "notificationType": "GLIVE_LIVE_OPEN",
             "landingPcUrl": f"https://example.com/live/{first}"},
        ], "recentWeek": []}}}
        cookies = {"NID_AUT": "test", "NID_SES": "test"}
        with patch.object(chzzk_api.requests, "get", return_value=response) as get:
            with self.assertRaisesRegex(chzzk_api.LookupError, "네이버 로그인"):
                chzzk_api.live_notifications(None)
            self.assertEqual(chzzk_api.live_notifications(cookies), {"123": first, "124": second})
        get.assert_called_once()
        self.assertEqual(get.call_args.args[0], chzzk_api.INBOX_URL)
        self.assertEqual(get.call_args.kwargs["cookies"], cookies)
        self.assertFalse(get.call_args.kwargs["allow_redirects"])

    async def test_new_alert_wakes_only_its_enabled_channel_and_failure_restores_polling(self):
        first, second, disabled = "a" * 32, "b" * 32, "c" * 32
        manager = Manager()
        manager.settings = {"inbox_alerts": True, "poll": 30}
        manager.db = Mock()
        manager.db.channels.return_value = {
            first: {"enabled": True}, second: {"enabled": True}, disabled: {"enabled": False}
        }
        manager.watch_checks = {cid: asyncio.Event() for cid in (first, second, disabled)}
        manager.inbox_wakeup = asyncio.Event()
        manager.inbox_online = manager.stopping = False
        manager.credential_version = 0
        manager.cookies = AsyncMock(return_value={"NID_AUT": "test", "NID_SES": "test"})
        manager.note = Mock()
        manager.last_live, manager.stops = {}, {}
        baseline_ready = asyncio.Event()
        fallback_ready = asyncio.Event()

        def report(message):
            if "연결됨" in message:
                baseline_ready.set()
            if "일반 상태 확인 사용" in message:
                fallback_ready.set()

        manager.note.side_effect = report
        responses = [
            {"old": second},
            {"old": second, "new": first, "ignored": disabled},
            chzzk_api.TransportFailure("test timeout"),
        ]
        with patch.object(chzzk_api, "live_notifications", side_effect=responses):
            inbox = asyncio.create_task(manager.watch_inbox())
            try:
                await asyncio.wait_for(baseline_ready.wait(), 3)
                self.assertFalse(any(check.is_set() for check in manager.watch_checks.values()))
                self.assertEqual(manager.live_check_delay(first, 0), 300)
                manager.stops[first + "-123"] = asyncio.Event()
                self.assertEqual(manager.live_check_delay(first, 0), 30)
                manager.inbox_wakeup.set()
                await asyncio.wait_for(manager.watch_checks[first].wait(), 3)
                self.assertFalse(manager.watch_checks[second].is_set())
                self.assertFalse(manager.watch_checks[disabled].is_set())
                manager.inbox_wakeup.set()
                await asyncio.wait_for(fallback_ready.wait(), 3)
                self.assertTrue(manager.watch_checks[second].is_set())
                self.assertEqual(manager.live_check_delay(second, 0), 30)
            finally:
                inbox.cancel()
                await asyncio.gather(inbox, return_exceptions=True)


class AccountStatusTests(unittest.TestCase):
    def test_naver_shows_authenticated_nickname_and_detects_an_expired_session(self):
        cookies = {"NID_AUT": "test", "NID_SES": "test"}
        with patch.object(naver_auth, "session", return_value=cookies), \
                patch.object(chzzk_api, "request_http") as request:
            request.return_value = {"code": 200, "content": {"loggedIn": True, "nickname": "테스터"}}
            self.assertEqual(naver_auth.account_status(), "연결됨 · 치지직 닉네임 테스터")
            request.assert_called_once_with(chzzk_api.GAME_API + "/user/getUserStatus", cookies, origin=chzzk_api.WEB)
            request.return_value["content"]["loggedIn"] = False
            with self.assertRaisesRegex(chzzk_api.LookupError, "로그인 만료"):
                naver_auth.account_status()

    def test_youtube_shows_the_actual_authorized_channel(self):
        response = Mock(status_code=200)
        response.json.return_value = {"items": [{"id": "UC123", "snippet": {
            "title": "테스트 채널", "customUrl": "@tester",
        }}]}
        with patch.object(youtube_uploader.secrets, "get", return_value={"refresh_token": "test"}), \
                patch.object(youtube_uploader, "authorized_session") as authorized, \
                patch.object(youtube_uploader, "request", return_value=response) as request:
            session = authorized.return_value.__enter__.return_value
            self.assertEqual(youtube_uploader.account_status(), "연결됨 · 테스트 채널 (@tester)")
            self.assertEqual(request.call_args.args, (session, "GET", youtube_uploader.CHANNELS))
            self.assertEqual(request.call_args.kwargs["params"]["mine"], "true")

    def test_disconnected_accounts_do_not_contact_either_provider(self):
        with patch.object(naver_auth, "session", return_value=None), \
                patch.object(chzzk_api, "request_http") as naver, \
                patch.object(youtube_uploader.secrets, "get", return_value=None), \
                patch.object(youtube_uploader, "authorized_session") as youtube:
            self.assertEqual(naver_auth.account_status(), "연결 안 됨")
            self.assertEqual(youtube_uploader.account_status(), "연결 안 됨")
            naver.assert_not_called()
            youtube.assert_not_called()


class RecoveryTests(unittest.TestCase):
    def test_recovery_keeps_attempt_marker_and_part_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Database(Path(temp) / "test.sqlite")
            db.execute("INSERT INTO uploads(broadcast,part,file,size,mtime,state,attempted) "
                       "VALUES('live',1,'video',10,20,'uploading',1)")
            db.conn.close()
            db = Database(Path(temp) / "test.sqlite")
            recovery.recover(db)
            row = db.conn.execute("SELECT * FROM uploads").fetchone()
            self.assertEqual((row["state"], row["part"], row["attempted"]), ("queued", 1, 1))
            db.conn.close()

class ManualStopTests(unittest.IsolatedAsyncioTestCase):
    async def test_manual_stop_is_persisted_and_same_broadcast_does_not_restart(self):
        manager = Manager()
        manager.db = Database(":memory:")
        self.addCleanup(manager.db.conn.close)
        manager.stops = {"channel-123": recorder.CaptureStop()}
        stop = manager.stops["channel-123"]
        manager.confirmations = {}
        manager.note = Mock()
        manager.status = {}
        manager.last_live = {}
        manager.tasks = {}
        manager.db.execute(
            "INSERT INTO broadcasts(id,channel,live_id,data,folder,state) VALUES(?,?,?,?,?,?)",
            ("channel-123", "channel", 123, '{"adult": false, "upload": true}', "test", "open"))

        self.assertTrue(manager.stop_recording("channel-123"))
        self.assertTrue(stop.is_set())
        self.assertTrue(stop.immediate)
        self.assertFalse(manager.stop_recording("channel-123"))
        observation = {"status": "OPEN", "adult": False, "liveId": 123, "liveTitle": "테스트"}
        manager.observe("channel", {}, observation, None)
        self.assertIn("녹화 중지됨", manager.status["channel"])
        self.assertEqual(manager.tasks, {})
        row = manager.db.conn.execute(
            "SELECT state, ended, json_extract(data,'$.upload') AS upload FROM broadcasts").fetchone()
        self.assertEqual(row["state"], "ended")
        self.assertIsNotNone(row["ended"])
        self.assertEqual(row["upload"], 1)

    async def test_resume_starts_a_new_take_and_keeps_previous_video_and_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = Manager()
            manager.db = Database(":memory:")
            self.addCleanup(manager.db.conn.close)
            manager.stops = {}
            manager.confirmations = {}
            manager.status = {}
            manager.last_live = {"channel": 123}
            manager.tasks = {}
            manager.stopping = False
            manager.settings = {"folder": tmp, "general_session": False, "end_checks": 2}
            manager.capture = AsyncMock()
            manager.cookies = AsyncMock(return_value=None)
            manager.note = Mock()
            manager.db.execute(
                "INSERT INTO channels VALUES (?,?)",
                ("channel", '{"enabled": true, "name": "테스트", "upload": true}'))
            manager.db.execute(
                "INSERT INTO broadcasts(id,channel,live_id,data,folder,state) VALUES(?,?,?,?,?,?)",
                ("channel-123", "channel", 123, '{"adult": false, "manual_stop": true}', tmp, "archived"))
            manager.db.execute(
                "INSERT INTO uploads(broadcast,part,file,size,mtime,state) VALUES(?,?,?,?,?,?)",
                ("channel-123", 0, "prior.mp4", 1, 1, "done"))
            manager.lookup_live = AsyncMock(return_value={
                "status": "OPEN", "adult": False, "liveId": 123, "liveTitle": "테스트",
                "openDate": "2026-12-07T10:00:00"})
            self.assertEqual(manager.restartable_key("channel"), "channel-123")
            self.assertTrue(await manager.restart_recording("channel", "channel-123"))
            self.assertFalse(await manager.restart_recording("channel", "channel-123"))
            await manager.tasks["record", "channel-123-2"]
            manager.capture.assert_awaited_once()
            self.assertIsNone(manager.restartable_key("channel"))
            row = manager.db.latest_recording("channel", 123)
            self.assertEqual((row["id"], row["take"], row["state"]), ("channel-123-2", 2, "open"))
            self.assertEqual(Path(row["folder"]), Path(tmp) / "channel-123-2")
            previous = manager.db.conn.execute("SELECT state FROM broadcasts WHERE id='channel-123'").fetchone()
            upload = manager.db.conn.execute("SELECT file FROM uploads WHERE broadcast='channel-123'").fetchone()
            self.assertEqual((previous["state"], upload["file"]), ("archived", "prior.mp4"))

    async def test_resume_rechecks_that_the_broadcast_is_still_live(self):
        manager = Manager()
        manager.db = Database(":memory:")
        self.addCleanup(manager.db.conn.close)
        manager.stops = {}
        manager.status = {}
        manager.last_live = {"channel": 123}
        manager.stopping = False
        manager.cookies = AsyncMock(return_value=None)
        manager.lookup_live = AsyncMock(return_value={"status": "CLOSE"})
        manager.db.execute("INSERT INTO channels VALUES (?,?)", ("channel", '{"enabled": true}'))
        manager.db.execute(
            "INSERT INTO broadcasts(id,channel,live_id,data,folder,state) VALUES(?,?,?,?,?,?)",
            ("channel-123", "channel", 123, '{"manual_stop": true}', "old", "ended"))
        self.assertFalse(await manager.restart_recording("channel", "channel-123"))
        self.assertIsNone(manager.restartable_key("channel"))


class DatabaseMigrationTests(unittest.TestCase):
    def test_legacy_upload_history_can_be_removed_without_deleting_files_or_active_jobs(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = folder / "archive.sqlite3"
        media = folder / "saved.mp4"
        media.write_bytes(b"saved video")
        legacy = sqlite3.connect(path)
        try:
            with legacy:
                legacy.executescript("""
                    CREATE TABLE uploads (
                        broadcast TEXT NOT NULL, part INTEGER NOT NULL, file TEXT NOT NULL,
                        size INTEGER NOT NULL, mtime INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
                        video TEXT, retries INTEGER NOT NULL DEFAULT 0, ready REAL NOT NULL DEFAULT 0,
                        error TEXT, attempted INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(broadcast, part));
                """)
                legacy.executemany("INSERT INTO uploads(broadcast,part,file,size,mtime,state,video) VALUES(?,?,?,?,?,?,?)", [
                    ("vod-123", 1, str(media), 11, 0, "done", "abcdefghijk"),
                    ("vod-124", 1, str(media), 11, 0, "failed", None),
                    ("vod-124", 2, str(media), 11, 0, "uncertain", None),
                    ("vod-124", 3, str(media), 11, 0, "queued", None),
                    ("vod-124", 4, str(media), 11, 0, "uploading", None),
                    ("vod-124", 5, str(media), 11, 0, "checking", "lmnopqrstuv"),
                ])
        finally:
            legacy.close()

        manager = Manager()
        manager.settings = {"folder": str(folder)}
        manager.status, manager.record_info, manager.stops = {}, {}, {}
        manager.vod_progress, manager.vod_percent, manager.processing_progress = {}, {}, {}
        manager.vod_stops, manager.progress = {}, {}
        manager.db = Database(path)
        try:
            manager.db.execute("INSERT INTO broadcasts(id,channel,live_id,data,folder,state) VALUES(?,?,?,?,?,?)",
                               ("vod-123", "channel", -123, "{}", str(folder), "archived"))
            self.assertEqual(len(manager.snapshot()[5]), 6)
            self.assertTrue(manager.remove_upload_history("vod-123", 1))
            self.assertTrue(manager.remove_upload_history("vod-124", 1))
            self.assertTrue(manager.remove_upload_history("vod-124", 2))
            self.assertFalse(manager.remove_upload_history("vod-123", 1))
            for part in (3, 4, 5):
                self.assertFalse(manager.remove_upload_history("vod-124", part))
            manager.retry("vod-124", 1)
        finally:
            manager.db.conn.close()

        manager.db = Database(path)
        self.addCleanup(manager.db.conn.close)
        broadcasts, uploads = manager.snapshot()[4:6]
        self.assertEqual(broadcasts[0]["upload_status"], "업로드 완료")
        self.assertEqual({row["state"] for row in uploads}, {"queued", "uploading", "checking"})
        original = manager.db.conn.execute("SELECT video,state,history_hidden FROM uploads WHERE broadcast='vod-123'").fetchone()
        self.assertEqual(tuple(original), ("abcdefghijk", "done", 1))
        retry = manager.db.conn.execute("SELECT state FROM uploads WHERE broadcast='vod-124' AND part=1").fetchone()
        self.assertEqual(retry["state"], "failed")
        self.assertEqual(media.read_bytes(), b"saved video")

    def test_legacy_broadcasts_are_preserved_and_allow_a_second_take(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(tmp) / "archive.sqlite3"
        with sqlite3.connect(path) as legacy:
            legacy.executescript("""
                CREATE TABLE broadcasts (
                    id TEXT PRIMARY KEY, channel TEXT NOT NULL, live_id INTEGER NOT NULL,
                    data TEXT NOT NULL, folder TEXT NOT NULL, state TEXT NOT NULL,
                    ended TEXT, error TEXT, UNIQUE(channel,live_id));
                INSERT INTO broadcasts VALUES ('channel-123','channel',123,
                    '{"manual_stop": true}','existing','archived','2026-12-07','');
            """)
        legacy.close()
        db = Database(path)
        self.addCleanup(db.conn.close)
        previous = db.latest_recording("channel", 123)
        self.assertEqual((previous["take"], previous["folder"], previous["state"]), (1, "existing", "archived"))
        self.assertEqual(previous["history_hidden"], 0)
        db.execute(
            "INSERT INTO broadcasts(id,channel,live_id,data,folder,state,take) VALUES(?,?,?,?,?,?,?)",
            ("channel-123-2", "channel", 123, "{}", "new", "open", 2))
        self.assertEqual(db.latest_recording("channel", 123)["id"], "channel-123-2")

    def test_history_from_previous_version_can_be_removed_without_affecting_work(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = folder / "archive.sqlite3"
        media = folder / "saved.mp4"
        media.write_bytes(b"saved video")
        with sqlite3.connect(path) as legacy:
            legacy.executescript("""
                CREATE TABLE broadcasts (
                    id TEXT PRIMARY KEY, channel TEXT NOT NULL, live_id INTEGER NOT NULL,
                    data TEXT NOT NULL, folder TEXT NOT NULL, state TEXT NOT NULL,
                    ended TEXT, error TEXT, take INTEGER NOT NULL DEFAULT 1,
                    UNIQUE(channel,live_id,take));
            """)
            legacy.executemany("INSERT INTO broadcasts(id,channel,live_id,data,folder,state) VALUES(?,?,?,?,?,?)", [
                ("vod-123", "channel", -123, "{}", str(folder), "archived"),
                ("channel-234", "channel", 234, "{}", str(folder), "archived"),
                ("channel-345", "channel", 345, "{}", str(folder), "open"),
                ("channel-456", "channel", 456, "{}", str(folder), "open"),
                ("enabled-567", "enabled", 567, "{}", str(folder), "open"),
                ("channel-678", "channel", 678, "{}", str(folder), "failed"),
            ])
        legacy.close()

        manager = Manager()
        manager.settings = {"folder": str(folder)}
        manager.status, manager.record_info, manager.stops = {}, {}, {}
        manager.last_live = {}
        manager.vod_progress, manager.vod_percent, manager.processing_progress = {}, {}, {}
        manager.vod_stops, manager.progress = {}, {}
        manager.db = Database(path)
        try:
            manager.db.execute("INSERT INTO channels VALUES (?,?)", ("enabled", '{"enabled": true}'))
            manager.stops["channel-345"] = recorder.CaptureStop()
            manager.db.execute("INSERT INTO uploads(broadcast,part,file,size,mtime) VALUES(?,?,?,?,?)",
                               ("vod-123", 1, str(media), media.stat().st_size, 0))
            broadcasts = manager.snapshot()[4]
            self.assertEqual(len(broadcasts), 6)
            self.assertEqual([row["id"] for row in broadcasts if row.get("idle_live")],
                             ["enabled-567", "channel-456"])
            self.assertEqual([row["id"] for row in broadcasts if row.get("can_stop_recording")], ["channel-345"])
            self.assertTrue(manager.remove_history("vod-123"))
            self.assertTrue(manager.remove_history("channel-234"))
            self.assertTrue(manager.remove_history("channel-456"))
            self.assertTrue(manager.remove_history("channel-678"))
            self.assertFalse(manager.remove_history("vod-123"))
            self.assertFalse(manager.remove_history("channel-345"))
            self.assertTrue(manager.remove_history("enabled-567"))
        finally:
            manager.db.conn.close()

        manager.db = Database(path)
        self.addCleanup(manager.db.conn.close)
        broadcasts, uploads = manager.snapshot()[4:6]
        self.assertEqual([row["id"] for row in broadcasts], ["channel-345"])
        self.assertEqual(uploads[0]["broadcast"], "vod-123")
        self.assertEqual(manager.db.latest_recording("channel", 234)["state"], "archived")
        dismissed = manager.db.latest_recording("channel", 456)
        self.assertEqual(dismissed["state"], "failed")
        self.assertTrue(json.loads(dismissed["data"])["manual_stop"])
        self.assertEqual(media.read_bytes(), b"saved video")

class VodTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.manager = Manager()
        self.manager.db = Database(":memory:")
        self.addCleanup(self.manager.db.conn.close)
        self.manager.settings = {"folder": self.folder, "quality": "best", "adult": True,
                                 "general_session": False, "filename": "{title}",
                                 "split_seconds": 43140, "limit_bytes": 2000000}
        self.manager.vod_stops = {}
        self.manager.vod_progress = {}
        self.manager.vod_percent = {}
        self.manager.processing_progress = {}
        self.manager.gaps = {}
        self.manager.api_limit = asyncio.Lock()
        self.manager.cookies = AsyncMock(return_value=None)
        self.manager.note = Mock()
        self.manager.stopping = False
        self.metadata = {"adult": False, "duration": 1, "publishDate": "2026-12-07T10:00:00",
                         "videoTitle": "공개 다시보기", "channel": {"channelId": "a" * 32, "channelName": "테스트"}}

    def test_only_accepts_chzzk_video_urls_and_numbers(self):
        self.assertEqual(chzzk_api.video_id("https://chzzk.naver.com/video/123?from=share"), "123")
        self.assertEqual(chzzk_api.video_id("00123"), "123")
        for value in ("0", "https://chzzk.naver.com/live/123", "https://other.example/video/123"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                chzzk_api.video_id(value)

    async def queue(self, upload=False):
        with patch.object(chzzk_api, "vod", return_value=self.metadata):
            self.assertTrue(await self.manager.queue_vod("123", upload))
            self.assertFalse(await self.manager.queue_vod("123", upload))
        return self.manager.db.conn.execute("SELECT * FROM broadcasts WHERE id='vod-123'").fetchone()

    async def test_deleting_vod_history_allows_a_new_download_and_keeps_the_previous_upload(self):
        original = await self.queue(upload=True)
        original_folder = Path(original["folder"])
        original_folder.mkdir()
        saved_video = original_folder / "이전 다시보기.mp4"
        saved_video.write_bytes(b"previous recording")
        self.manager.db.execute("UPDATE broadcasts SET state='archived' WHERE id=?", (original["id"],))
        self.manager.db.execute(
            "INSERT INTO uploads(broadcast,part,file,size,mtime) VALUES(?,?,?,?,?)",
            (original["id"], 0, str(saved_video), saved_video.stat().st_size, saved_video.stat().st_mtime_ns))

        # Replays may return different channel metadata later, but their video number is stable.
        self.metadata["channel"]["channelId"] = "b" * 32
        with patch.object(chzzk_api, "vod", return_value=self.metadata):
            self.assertFalse(await self.manager.queue_vod("123", False))
            self.assertTrue(self.manager.remove_history(original["id"]))
            first, duplicate = await asyncio.gather(
                self.manager.queue_vod("123", False), self.manager.queue_vod("123", False))
        self.assertEqual(sorted((first, duplicate)), [False, True])
        retry = self.manager.db.conn.execute("SELECT * FROM broadcasts WHERE history_hidden=0").fetchone()
        self.assertEqual((retry["id"], retry["take"], retry["state"]), ("vod-123-2", 2, "vod_queued"))
        self.assertEqual(Path(retry["folder"]), original_folder.with_name("vod-123-2"))
        self.assertEqual(json.loads(retry["data"])["video"], "123")
        self.assertFalse(json.loads(retry["data"])["upload"])
        self.assertEqual(saved_video.read_bytes(), b"previous recording")
        upload = self.manager.db.conn.execute("SELECT broadcast,file FROM uploads").fetchone()
        self.assertEqual(tuple(upload), (original["id"], str(saved_video)))

    async def test_legacy_hidden_vod_reserves_the_next_unused_folder(self):
        previous = await self.queue()
        self.manager.db.execute("UPDATE broadcasts SET state='archived',history_hidden=1 WHERE id=?", (previous["id"],))
        existing = Path(self.folder) / "vod-123-2"
        existing.mkdir()
        original_source = existing / "capture-00000001.ts"
        original_source.write_bytes(b"old media")
        with patch.object(chzzk_api, "vod", return_value=self.metadata):
            self.assertTrue(await self.manager.queue_vod("123", False))
        retry = self.manager.db.conn.execute("SELECT * FROM broadcasts WHERE history_hidden=0").fetchone()
        self.assertEqual((retry["take"], retry["folder"]), (3, str(Path(self.folder) / "vod-123-3")))
        other = Path(self.folder) / "other"
        (other / retry["id"]).mkdir(parents=True)
        self.assertFalse(self.manager.set_vod_folder(retry["id"], other))
        self.assertEqual(original_source.read_bytes(), b"old media")

    async def test_replay_upload_uses_the_selected_privacy_and_keeps_adult_replays_private(self):
        self.manager.cookies.return_value = {"NID_AUT": "test", "NID_SES": "test"}
        self.manager.settings.update(title="{title}", retries=0, delete_uploaded=False)
        self.manager.progress = {}
        with patch.object(chzzk_api, "vod", return_value=self.metadata):
            for video, privacy in zip(("123", "124", "125"), youtube_uploader.PRIVACY):
                self.assertTrue(await self.manager.queue_vod(video, True, privacy=privacy))
            self.metadata["adult"] = True
            self.assertTrue(await self.manager.queue_vod("126", True, privacy="public"))
        for video, expected in zip(("123", "124", "125", "126"), ("private", "unlisted", "public", "private")):
            key = f"vod-{video}"
            job = {"broadcast": key, "part": 0, "video": None, "retries": 0}
            with patch.object(youtube_uploader, "upload", return_value="abcdefghijk") as upload, \
                    patch.object(youtube_uploader, "processing_status", return_value="succeeded"), \
                    patch.object(youtube_uploader.secrets, "remove"):
                await self.manager.send(job)
            metadata = upload.call_args.args[1]
            self.assertEqual(metadata["status"]["privacyStatus"], expected)

    async def test_stopped_download_can_be_queued_again_without_enabling_upload(self):
        row = await self.queue()
        self.assertFalse(json.loads(row["data"])["upload"])
        self.assertTrue(self.manager.stop_vod(row["id"]))
        self.assertTrue(self.manager.restart_vod(row["id"]))
        self.assertFalse(self.manager.restart_vod(row["id"]))
        self.assertEqual(self.manager.db.conn.execute("SELECT state FROM broadcasts").fetchone()["state"], "vod_queued")

    async def test_cancel_failed_download_can_be_added_again_to_another_folder(self):
        row = await self.queue(upload=True)
        self.manager.db.execute("UPDATE broadcasts SET state='vod_failed' WHERE id=?", (row["id"],))
        self.assertTrue(self.manager.cancel_vod(row["id"]))
        self.assertIsNone(self.manager.db.conn.execute("SELECT 1 FROM broadcasts").fetchone())
        alternate = Path(self.folder) / "another"
        with patch.object(chzzk_api, "vod", return_value=self.metadata):
            self.assertTrue(await self.manager.queue_vod("123", False, folder=alternate))
        new_row = self.manager.db.conn.execute("SELECT * FROM broadcasts").fetchone()
        self.assertEqual(Path(new_row["folder"]), alternate / row["id"])
        self.assertFalse(json.loads(new_row["data"])["upload"])

    async def test_cancel_active_download_discards_stage_after_worker_stops(self):
        row = await self.queue(upload=True)
        stop = self.manager.vod_stops[row["id"]] = recorder.CaptureStop()
        started = asyncio.Event()

        async def downloading(_id, _quality, _cookies, stage, source_stop, _progress, **_options):
            (stage / "capture-00000001.ts").write_bytes(b"partial")
            started.set()
            await source_stop.wait()
            return False

        with patch.object(recorder, "record", new=downloading):
            worker = asyncio.create_task(self.manager.download_vod(row, stop))
            await asyncio.wait_for(started.wait(), 2)
            self.assertTrue(self.manager.cancel_vod(row["id"]))
            self.assertTrue(stop.immediate)
            self.assertEqual(self.manager.db.conn.execute("SELECT state FROM broadcasts").fetchone()["state"],
                             "vod_canceling")
            await worker
        self.assertFalse((Path(row["folder"]) / ".download").exists())
        self.assertIsNone(self.manager.db.conn.execute("SELECT 1 FROM broadcasts").fetchone())
        self.assertIsNone(self.manager.db.conn.execute("SELECT 1 FROM uploads").fetchone())

    async def test_cancellation_recovery_leaves_completed_files_alone(self):
        row = await self.queue()
        self.manager.tasks = {}
        self.manager.settings["uploads"] = 1
        folder = Path(row["folder"])
        stage = folder / ".download"
        stage.mkdir(parents=True)
        (stage / "capture-00000001.ts").write_bytes(b"partial")
        completed = folder / "existing.mp4"
        completed.write_bytes(b"previous download")
        self.manager.db.execute("UPDATE broadcasts SET state='vod_canceling' WHERE id=?", (row["id"],))
        self.manager.schedule()
        self.assertFalse(stage.exists())
        self.assertTrue(completed.is_file())
        self.assertIsNone(self.manager.db.conn.execute("SELECT 1 FROM broadcasts").fetchone())

    async def test_selected_vod_folder_overrides_channel_and_default_folders(self):
        channel_folder = Path(self.folder) / "channel"
        selected_folder = Path(self.folder) / "selected"
        self.manager.db.execute(
            "INSERT INTO channels VALUES (?,?)",
            ("a" * 32, json.dumps({"folder": str(channel_folder)})))
        with patch.object(chzzk_api, "vod", return_value=self.metadata):
            self.assertTrue(await self.manager.queue_vod("123", False, folder=str(selected_folder)))
            self.assertTrue(await self.manager.queue_vod("124", False))
        stored = {row["id"]: Path(row["folder"]) for row in self.manager.db.conn.execute("SELECT * FROM broadcasts")}
        self.assertEqual(stored["vod-123"], selected_folder / "vod-123")
        self.assertEqual(stored["vod-124"], channel_folder / "vod-124")

    async def test_failed_vod_folder_can_change_without_moving_an_existing_download(self):
        row = await self.queue()
        key = row["id"]
        self.manager.db.execute("UPDATE broadcasts SET state='vod_failed' WHERE id=?", (key,))
        selected = Path(self.folder) / "selected"
        self.assertTrue(self.manager.set_vod_folder(key, selected))
        self.assertTrue(self.manager.restart_vod(key))
        stored = self.manager.db.conn.execute("SELECT folder FROM broadcasts WHERE id=?", (key,)).fetchone()
        current = Path(stored["folder"])
        self.assertEqual(current, selected / key)
        self.manager.vod_stops[key] = recorder.CaptureStop()
        self.assertFalse(self.manager.set_vod_folder(key, self.folder))
        del self.manager.vod_stops[key]
        current.mkdir(parents=True)
        (current / "capture-00000001.ts").write_bytes(b"existing")
        self.assertFalse(self.manager.set_vod_folder(key, self.folder))

    async def test_incomplete_download_never_enters_conversion(self):
        self.metadata["duration"] = 120
        row = await self.queue(upload=True)
        stop = self.manager.vod_stops[row["id"]] = recorder.CaptureStop()

        async def partial(_id, _quality, _cookies, stage, _stop, _progress, **_options):
            (stage / "capture-00000001.ts").write_bytes(b"partial")
            return True

        with patch.object(recorder, "record", new=partial), \
                patch.object(video_processor, "probe", new=AsyncMock(return_value=(5, []))):
            await self.manager.download_vod(row, stop)
        row = self.manager.db.conn.execute("SELECT * FROM broadcasts").fetchone()
        self.assertEqual(row["state"], "vod_failed")
        self.assertFalse((Path(row["folder"]) / "capture-00000001.ts").exists())
        self.assertIsNone(self.manager.db.conn.execute("SELECT 1 FROM uploads").fetchone())
        self.manager.note.assert_called_once_with(
            "vod-123 다시보기 다운로드 실패 (ValueError) · 다운로드한 다시보기의 길이가 원본과 다릅니다 (받은 영상 5초, 원본 120초)")

    def test_vod_uses_mpegts_for_streamlink_muxing(self):
        session = Mock()
        stream = Mock()
        session.streams.return_value = {"1080p": stream, "best": stream}
        with patch("streamlink.Streamlink", return_value=session):
            _, quality = recorder.open_stream("123", "best", None, video=True)
            self.assertEqual(quality, "1080p")
            session.set_option.assert_any_call("ffmpeg-fout", "mpegts")
            session.set_option.reset_mock()
            recorder.open_stream("channel", "best", None)
            self.assertNotIn("ffmpeg-fout", [call.args[0] for call in session.set_option.call_args_list])

    def test_vod_skips_muxing_only_when_the_transport_stream_contains_the_aac_track(self):
        from streamlink.stream.dash import DASHStream

        for codecs, expected in (("avc1.64002a,mp4a.40.2", True), ("avc1.64002a", False)):
            with self.subTest(codecs=codecs):
                session = Mock()
                stream = Mock(spec=DASHStream)
                audio = Mock(codecs="mp4a.40.2")
                stream.video_representation = Mock(mimeType="video/mp2t", codecs=codecs)
                stream.audio_representation = audio
                session.streams.return_value = {"1080p": stream, "best": stream}
                with patch("streamlink.Streamlink", return_value=session):
                    recorder.open_stream("123", "best", None, video=True)
                self.assertIs(stream.audio_representation, None if expected else audio)

    async def test_plugin_http_error_explains_failure_without_exposing_playback_key(self):
        from streamlink.exceptions import PluginError

        row = await self.queue()
        key = row["id"]
        stop = self.manager.vod_stops[key] = recorder.CaptureStop()
        response = requests.Response()
        response.status_code = 403
        plugin_error = PluginError("Unable to open URL: https://example.test/?key=signed-key")
        plugin_error.__cause__ = requests.HTTPError("signed-key", response=response)
        with patch.object(recorder, "record", new=AsyncMock(side_effect=plugin_error)):
            await self.manager.download_vod(row, stop)
        row = self.manager.db.conn.execute("SELECT state,error FROM broadcasts WHERE id=?", (key,)).fetchone()
        self.assertEqual(row["state"], "vod_failed")
        self.assertIn("시청 권한", row["error"])
        self.assertIn("HTTP 403", row["error"])
        self.manager.note.assert_called_once_with(f"{key} 다시보기 다운로드 실패 (PluginError) · {row['error']}")

    async def test_progress_uses_video_time_and_reaches_completion_only_after_validation(self):
        self.metadata["duration"] = 120
        row = await self.queue()
        key = row["id"]
        stop = self.manager.vod_stops[key] = recorder.CaptureStop()
        reported = []

        async def download(_id, _quality, _cookies, stage, _stop, progress, *, on_media_time, **_options):
            path = stage / "capture-00000001.ts"
            path.write_bytes(b"test clip")
            progress("720p", path)
            for time in (49, 48, 122):
                on_media_time(time)
                reported.append(self.manager.vod_percent[key])
            return True

        with patch.object(recorder, "record", new=download), \
                patch.object(video_processor, "probe", new=AsyncMock(return_value=(120, []))):
            await self.manager.download_vod(row, stop)
        self.assertEqual(reported, [40, 40, 99])
        self.assertNotIn(key, self.manager.vod_percent)
        self.assertEqual(self.manager.db.conn.execute("SELECT state FROM broadcasts").fetchone()["state"], "ended")

    async def test_vod_date_prefers_original_broadcast_over_publication(self):
        self.metadata["liveOpenDate"] = "2026-12-06T14:30:00Z"
        row = await self.queue()
        self.assertEqual(json.loads(row["data"])["video_date"], "2026-12-06")
        del self.metadata["liveOpenDate"]
        with patch.object(chzzk_api, "vod", return_value=self.metadata):
            await self.manager.queue_vod("124", False)
            del self.metadata["publishDate"]
            await self.manager.queue_vod("125", False)
        rows = self.manager.db.conn.execute("SELECT data FROM broadcasts ORDER BY rowid").fetchall()
        self.assertEqual([json.loads(row["data"])["video_date"] for row in rows],
                         ["2026-12-06", "2026-12-07", None])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "미디어 도구 필요")
    async def test_download_flows_through_ffmpeg_and_explicit_upload_queue(self):
        import io
        row = await self.queue(upload=True)
        stop = self.manager.vod_stops[row["id"]] = recorder.CaptureStop()
        clip = subprocess.check_output(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=128x96:rate=25",
             "-t", "1", "-c:v", "mpeg2video", "-f", "mpegts", "pipe:1"])
        with patch.object(recorder, "open_stream", return_value=(io.BytesIO(clip), "480p")) as stream:
            await self.manager.download_vod(row, stop)
        stream.assert_called_once_with("123", "best", None, video=True)
        row = self.manager.db.conn.execute("SELECT * FROM broadcasts").fetchone()
        self.assertEqual(row["state"], "ended")
        await self.manager.finish(row)
        row = self.manager.db.conn.execute("SELECT * FROM broadcasts").fetchone()
        upload = self.manager.db.conn.execute("SELECT * FROM uploads").fetchone()
        self.assertEqual(row["state"], "archived")
        self.assertEqual(upload["broadcast"], "vod-123")
        self.assertEqual(Path(upload["file"]).suffix, ".mp4")
        self.assertTrue(Path(upload["file"]).is_file())


class UploadTests(unittest.TestCase):
    def test_combined_upload_status_distinguishes_bytes_sent_and_youtube_processing(self):
        first = {"broadcast": "vod-123", "part": 1, "size": 300, "state": "done", "video": "video-one"}
        second = {"broadcast": "vod-123", "part": 2, "size": 100, "state": "queued", "video": None}
        rows = [first, second]
        self.assertEqual(broadcast_upload_status(rows, {}), "업로드 대기")
        second["state"] = "uploading"
        self.assertEqual(broadcast_upload_status(rows, {("vod-123", 2): (50, 100)}), "전송 중 · 87%")
        second.update(state="checking", video="video-two")
        self.assertEqual(broadcast_upload_status(rows, {}), "YouTube 처리 중 · 전송 100%")
        second["state"] = "done"
        self.assertEqual(broadcast_upload_status(rows, {}), "업로드 완료")
        second["state"] = "failed"
        self.assertEqual(broadcast_upload_status(rows, {}), "업로드 실패")

    def test_confirmed_offset(self):
        response = Mock(headers={"Range": "bytes=0-4194303"})
        self.assertEqual(youtube_uploader.offset(response, 10000000), 4194304)

    def test_missing_session_with_attempt_does_not_insert(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "video.mp4"
            path.write_bytes(b"x")
            row = dict(file=str(path), mtime=path.stat().st_mtime_ns, size=1,
                       attempted=1, broadcast="test", part=0)
            with patch.object(youtube_uploader.secrets, "get", return_value=None), \
                    patch.object(youtube_uploader, "authorized_session"), \
                    patch.object(youtube_uploader, "request") as request:
                with self.assertRaises(youtube_uploader.UploadError) as captured:
                    youtube_uploader.upload(row, {}, Mock(), Mock())
                self.assertTrue(captured.exception.uncertain)
                request.assert_not_called()

    def test_resumed_upload_sends_only_missing_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "video.mp4"
            path.write_bytes(b"abcdef")
            row = dict(file=str(path), mtime=path.stat().st_mtime_ns, size=6,
                       attempted=1, broadcast="test", part=0)
            response = Mock(status_code=201)
            response.json.return_value = {"id": "abcdefghijk"}
            progress = Mock()
            with patch.object(youtube_uploader.secrets, "get",
                              return_value={"url": "https://www.googleapis.com/upload"}), \
                    patch.object(youtube_uploader, "authorized_session"), \
                    patch.object(youtube_uploader, "request", side_effect=[
                        Mock(status_code=308, headers={"Range": "bytes=0-2"}), response]) as request:
                self.assertEqual(youtube_uploader.upload(row, {}, Mock(), progress), "abcdefghijk")
                self.assertEqual(progress.call_args_list[0].args, (50, 0))
                self.assertEqual(request.call_args.kwargs["data"], b"def")
                self.assertEqual(request.call_args.kwargs["headers"]["Content-Range"], "bytes 3-5/6")

@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg 필요")
class MediaTests(unittest.IsolatedAsyncioTestCase):
    async def test_long_single_ts_splits_directly_and_keeps_the_source(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            source = folder / "capture-00000001.ts"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=96x64:rate=10", "-f", "lavfi", "-i",
                            "sine=frequency=440", "-t", "95", "-c:v", "mpeg2video",
                            "-g", "10", "-b:v", "200k", "-c:a", "aac", "-f", "mpegts", str(source)], check=True)
            previous_temp = folder / "work-00000.mp4"
            previous_temp.write_bytes(b"left over from an earlier run")
            progress = Mock()
            limit = 200 * 1024**2
            files = await video_processor.process(folder, "direct", 30, limit, report=progress)
            self.assertGreater(len(files), 1)
            self.assertTrue(source.is_file())
            self.assertFalse(previous_temp.exists())
            self.assertNotIn("MP4 변환", [call.args[0] for call in progress.call_args_list])
            info = [await video_processor.probe(part) for part in files]
            self.assertAlmostEqual(sum(duration for duration, _ in info), 95, delta=1)
            for duration, streams in info:
                self.assertLess(duration, 90)
                self.assertEqual({stream[0] for stream in streams}, {"video", "audio"})

            original_split = video_processor.split_video

            async def split_after_remux(folder, path, *args, **kwargs):
                if path.suffix == ".ts":
                    raise ValueError("invalid direct split")
                return await original_split(folder, path, *args, **kwargs)

            fallback = Mock()
            with patch.object(video_processor, "split_video", new=split_after_remux):
                files = await video_processor.process(folder, "fallback", 30, limit, report=fallback)
            self.assertGreater(len(files), 1)
            self.assertIn("MP4 변환", [call.args[0] for call in fallback.call_args_list])
            self.assertTrue(source.is_file())

    async def test_record_from_stream_to_transport_stream(self):
        import io
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            source = subprocess.check_output(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=128x96:rate=25",
                 "-t", "1", "-c:v", "mpeg2video", "-f", "mpegts", "pipe:1"])
            progress = Mock()
            media_time = Mock()
            with patch.object(recorder, "open_stream", return_value=(io.BytesIO(source), "480p")):
                result = await recorder.record("test", "best", None, directory, recorder.CaptureStop(), progress, 0,
                                               on_media_time=media_time)
            self.assertTrue(result)
            self.assertGreater(media_time.call_args.args[0], 0)
            quality, output = progress.call_args.args
            self.assertEqual(quality, "480p")
            length, _ = await video_processor.probe(output)
            self.assertAlmostEqual(length, 1, delta=0.2)

    async def test_manual_stop_finalizes_captured_bytes_without_reading_to_end(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            clip = subprocess.check_output(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=128x96:rate=25",
                 "-t", "1", "-c:v", "mpeg2video", "-f", "mpegts", "pipe:1"])
            stop = recorder.CaptureStop()
            source = Mock()
            import asyncio
            loop = asyncio.get_running_loop()
            def read(_size):
                if source.read.call_count == 2:
                    loop.call_soon_threadsafe(stop.request_now)
                return clip
            source.read.side_effect = read
            progress = Mock()
            with patch.object(recorder, "open_stream", return_value=(source, "480p")):
                self.assertTrue(await recorder.record("test", "best", None, directory, stop, progress, 45))
            source.close.assert_called_once()
            self.assertEqual(source.read.call_count, 2)
            _, output = progress.call_args.args
            length, _ = await video_processor.probe(output)
            self.assertAlmostEqual(length, 1, delta=0.2)

    async def test_merge_and_size_split_preserve_sources(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            for index in range(2):
                subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                                "testsrc2=size=160x90:rate=25", "-f", "lavfi", "-i",
                                "sine=frequency=440", "-t", "3", "-c:v", "mpeg2video",
                                "-g", "12", "-c:a", "aac", "-f", "mpegts",
                                str(directory / f"capture-{index:08d}.ts")], check=True)
            progress = Mock()
            files = await video_processor.process(directory, "test", 43140, 100000, report=progress)
            self.assertGreater(len(files), 1)
            self.assertTrue(all(file.stat().st_size <= 100000 for file in files))
            self.assertEqual(len(list(directory.glob("capture-*.ts"))), 2)
            durations = [await video_processor.probe(file) for file in files]
            self.assertAlmostEqual(sum(duration for duration, _ in durations), 6, delta=0.5)
            events = [call.args for call in progress.call_args_list]
            for stage in ("MP4 변환 (1/2)", "MP4 변환 (2/2)", "영상 병합", "영상 분할"):
                with self.subTest(stage=stage):
                    self.assertIn((stage, 0), events)
                    self.assertTrue(any(name == stage and 0 < percent < 100 for name, percent in events))
