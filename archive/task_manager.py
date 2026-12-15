import asyncio
import json
import shutil
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import chzzk_api, config, credential_store, naver_auth, recorder, recovery, video_processor, youtube_uploader
from .database import Database
from .logger import setup
from .monitor import EndConfirmation

KST = ZoneInfo("Asia/Seoul")
REMOVABLE_UPLOAD_STATES = ("done", "failed", "uncertain")

def broadcast_metadata(observed, channel):
    start = observed.get("openDate")
    if not start:
        raise ValueError("방송 시작 시각 누락")
    dt = datetime.fromisoformat(start)
    dt = dt.replace(tzinfo=KST) if dt.tzinfo is None else dt.astimezone(KST)
    return dict(date=dt.date().isoformat(), start=dt.isoformat(), name=channel["name"],
                title=observed.get("liveTitle") or "방송", adult=observed["adult"],
                category=observed.get("liveCategoryValue") or observed.get("liveCategory") or "",
                upload=channel.get("upload", False), privacy=channel.get("privacy", "private"))


def broadcast_upload_status(rows, progress):
    states = {row["state"] for row in rows}
    if "uncertain" in states:
        return "Studio에서 확인 필요"
    if "failed" in states:
        return "업로드 실패"
    if "uploading" in states:
        total = sum(row["size"] for row in rows)
        if total:
            transferred = sum(row["size"] * (100 if row["video"] else
                              progress.get((row["broadcast"], row["part"]), (0, 0))[0]) for row in rows)
            return f"전송 중 · {min(99, int(transferred / total))}%"
        return "전송 중"
    if "queued" in states:
        return "업로드 대기"
    if "checking" in states:
        return "YouTube 처리 중 · 전송 100%"
    return "업로드 완료" if states == {"done"} else ""


class Manager:
    async def run(self):
        self.loop = asyncio.get_running_loop()
        self.settings = config.load()
        self.log = setup(config.ROOT)
        self.db = Database(config.ROOT / "archive.sqlite3")
        recovery.recover(self.db)
        self.tasks = {}
        self.monitors = {}
        self.watch_checks = {}
        self.stops = {}
        self.vod_stops = {}
        self.vod_progress = {}
        self.vod_percent = {}
        self.processing_progress = {}
        self.confirmations = {}
        self.record_info = {}
        self.last_live = {}
        self.gaps = {}
        self.status = {}
        self.progress = {}
        self.credential_version = 0
        self.stopping = False
        self.limit = asyncio.Semaphore(self.settings["recordings"])
        self.api_limit = asyncio.Lock()
        self.inbox_online = False
        self.inbox_wakeup = asyncio.Event()
        inbox = asyncio.create_task(self.watch_inbox())
        try:
            while not self.stopping:
                for cid, data in self.db.channels().items():
                    if data["enabled"] and (cid not in self.monitors or self.monitors[cid].done()):
                        self.monitors[cid] = asyncio.create_task(self.watch(cid))
                self.schedule()
                await asyncio.sleep(.5)
        finally:
            inbox.cancel()
            for task in self.monitors.values():
                task.cancel()
            for event in self.stops.values():
                event.set()
            for event in self.vod_stops.values():
                event.request_now()
            await asyncio.gather(inbox, *self.monitors.values(), *self.tasks.values(), return_exceptions=True)
            self.db.conn.close()

    def save_settings(self, values):
        config.save(values)
        self.settings = values
        self.inbox_wakeup.set()

    async def register(self, cid, data):
        previous = self.db.channels().get(cid)
        if previous:
            data = previous | data
        else:
            profile = await asyncio.to_thread(chzzk_api.profile, cid)
            data |= dict(name=profile["channelName"], image=profile.get("channelImageUrl"))
        self.db.execute("INSERT OR REPLACE INTO channels VALUES (?,?)", (cid, json.dumps(data)))

    def remove(self, cid):
        self.db.execute("DELETE FROM channels WHERE id=?", (cid,))
        self.status.pop(cid, None)
        self.last_live.pop(cid, None)
        self.request_channel_check(cid)

    async def cookies(self):
        try:
            return await asyncio.to_thread(naver_auth.session)
        except RuntimeError:
            return None

    def note(self, message):
        self.log.info(message)

    async def lookup_live(self, cid, cookies):
        async with self.api_limit:
            try:
                return await asyncio.to_thread(chzzk_api.live, cid, cookies)
            finally:
                await asyncio.sleep(.35)

    def set_inbox_online(self, online):
        if self.inbox_online and not online:
            for pending_check in self.watch_checks.values():
                pending_check.set()
        self.inbox_online = online

    def accept_inbox(self, broadcasts, seen):
        if seen is not None:
            channels = self.db.channels()
            for cid in {cid for key, cid in broadcasts.items() if key not in seen}:
                if channels.get(cid, {}).get("enabled"):
                    self.request_channel_check(cid)
        return dict(list((broadcasts if seen is None else seen | broadcasts).items())[-512:])

    async def watch_inbox(self):
        seen = None
        credential_version = self.credential_version
        status = None
        while not self.stopping:
            message = None
            delay = 5
            online = False
            if self.settings["inbox_alerts"] and any(c["enabled"] for c in self.db.channels().values()):
                delay = max(15, self.settings["poll"])
                if credential_version != self.credential_version:
                    credential_version = self.credential_version
                    seen = None
                try:
                    cookies = await self.cookies()
                    broadcasts = await asyncio.to_thread(chzzk_api.live_notifications, cookies)
                    if self.settings["inbox_alerts"] and credential_version == self.credential_version:
                        seen = self.accept_inbox(broadcasts, seen)
                        online = True
                        message = "치지직 수신함 연결됨 · 새 방송 시작 알림을 확인합니다"
                except chzzk_api.LookupError as error:
                    message = f"치지직 수신함 확인 실패 · 일반 상태 확인 사용 · {error}"
                except Exception as error:
                    message = f"치지직 수신함 확인 실패 · 일반 상태 확인 사용 ({type(error).__name__})"
            else:
                seen = None
            self.set_inbox_online(online)
            if message and message != status:
                self.note(message)
            status = message
            try:
                await asyncio.wait_for(self.inbox_wakeup.wait(), delay)
            except TimeoutError:
                pass
            self.inbox_wakeup.clear()

    def live_check_delay(self, cid, failures):
        interval = max(5, self.settings["poll"])
        backoff = min(900, interval * 2 ** min(failures, 5))
        if (self.inbox_online and cid not in self.last_live
                and not any(key.startswith(cid + "-") for key in self.stops)):
            return max(300, backoff)
        return backoff

    async def watch(self, cid):
        check = self.watch_checks[cid] = asyncio.Event()
        failures = 0
        while (channel := self.db.channels().get(cid)) and channel["enabled"]:
            try:
                cookies = await self.cookies()
                observation = await self.lookup_live(cid, cookies)
                self.observe(cid, channel, observation, cookies)
                failures = 0
            except (chzzk_api.LookupError, ValueError) as error:
                self.last_live.pop(cid, None)
                self.status[cid] = str(error)
                self.note(f"{cid} {error}")
                for row in self.db.conn.execute(
                        "SELECT id FROM broadcasts WHERE channel=? AND state='open'", (cid,)):
                    self.confirmations.pop(row["id"], None)
                failures += 1
            except Exception as error:
                self.last_live.pop(cid, None)
                self.status[cid] = f"방송 상태 확인 실패 ({type(error).__name__})"
                self.note(f"{cid} {self.status[cid]}")
                failures += 1
            try:
                await asyncio.wait_for(check.wait(), self.live_check_delay(cid, failures))
            except TimeoutError:
                pass
            check.clear()
        self.watch_checks.pop(cid, None)
        self.last_live.pop(cid, None)
        for row in self.db.conn.execute(
                "SELECT id FROM broadcasts WHERE channel=? AND state='open'", (cid,)):
            if row["id"] in self.stops:
                self.stops[row["id"]].set()

    def request_channel_check(self, cid):
        if check := self.watch_checks.get(cid):
            check.set()
            return True
        return False

    def observe(self, cid, channel, observation, cookies, restart_key=None):
        for row in self.db.conn.execute(
                "SELECT * FROM broadcasts WHERE channel=? AND state='open'", (cid,)).fetchall():
            key = row["id"]
            if self.confirmations.setdefault(key, EndConfirmation()).update(
                    observation, row["live_id"], self.settings["end_checks"]):
                self.db.execute("UPDATE broadcasts SET state='ended', ended=? WHERE id=?",
                                (datetime.now(KST).isoformat(), key))
                self.confirmations.pop(key, None)
                if key in self.stops:
                    self.stops[key].set()
        if observation["status"] == "CLOSE":
            self.last_live.pop(cid, None)
            self.status[cid] = "방송 종료" if not cookies else "방송 종료 · 세션 연결됨"
            return
        adult = observation["adult"]
        live_id = observation["liveId"]
        self.last_live[cid] = live_id
        self.status[cid] = ("19세 · " if adult else "") + (observation.get("liveTitle") or "방송 중")
        row = self.db.latest_recording(cid, live_id)
        if not row:
            # A request to resume one broadcast must not start a different broadcast.
            if restart_key is not None:
                return
            key = self.create_recording(cid, channel, observation, 1)
        else:
            key = row["id"]
        if row and row["state"] != "open":
            if not json.loads(row["data"]).get("manual_stop"):
                return
            if restart_key != key or key in self.stops:
                self.status[cid] += " · 녹화 중지됨"
                return
        elif restart_key is not None:
            return
        if row and row["state"] == "open" and adult and not json.loads(row["data"])["adult"]:
            self.db.execute("UPDATE broadcasts SET data=json_set(data,'$.adult',json('true')) WHERE id=?", (key,))
        if adult and (not self.settings["adult"] or not cookies or not observation.get("livePlaybackJson")):
            self.status[cid] += (" · 19세 녹화 꺼짐" if not self.settings["adult"] else
                                 " · 로그인 필요" if not cookies else " · 세션 만료·성인 인증·시청 권한 확인 필요")
            if key in self.stops:
                self.stops[key].set()
            return
        if restart_key is not None:
            key = self.create_recording(cid, channel, observation, row["take"] + 1)
            self.note(f"{key} 녹화 다시 시작")
        job = ("record", key)
        if job not in self.tasks or self.tasks[job].done():
            stop = self.stops[key] = recorder.CaptureStop()
            use_cookies = cookies if adult or self.settings["general_session"] else None
            self.tasks[job] = asyncio.create_task(self.capture(key, cid, channel, use_cookies, stop))
            return key

    def create_recording(self, cid, channel, observation, take):
        live_id = observation["liveId"]
        key = f"{cid}-{live_id}" if take == 1 else f"{cid}-{live_id}-{take}"
        data = broadcast_metadata(observation, channel)
        folder = Path(channel.get("folder") or self.settings["folder"]).expanduser().resolve() / key
        self.db.execute(
            "INSERT INTO broadcasts(id,channel,live_id,data,folder,state,take) VALUES(?,?,?,?,?,'open',?)",
            (key, cid, live_id, json.dumps(data), str(folder), take))
        return key

    def restartable_key(self, cid):
        live_id = self.last_live.get(cid)
        if live_id is not None and (row := self.db.latest_recording(cid, live_id)):
            if row["id"] not in self.stops and json.loads(row["data"]).get("manual_stop"):
                return row["id"]
        return None

    async def restart_recording(self, cid, key):
        if self.stopping or self.restartable_key(cid) != key:
            return False
        cookies = await self.cookies()
        observation = await self.lookup_live(cid, cookies)
        channel = self.db.channels().get(cid)
        if self.stopping or not channel or not channel["enabled"] or self.restartable_key(cid) != key:
            return False
        return bool(self.observe(cid, channel, observation, cookies, restart_key=key))

    def stop_recording(self, key):
        stop = self.stops.get(key)
        if stop is None:
            return False
        updated = self.db.execute(
            "UPDATE broadcasts SET state='ended', ended=?, data=json_set(data,'$.manual_stop',json('true')) "
            "WHERE id=? AND state='open'", (datetime.now(KST).isoformat(), key))
        if not updated.rowcount:
            return False
        self.confirmations.pop(key, None)
        stop.request_now()
        self.note(f"{key} 녹화 수동 중지 요청")
        return True

    async def capture(self, key, cid, channel, cookies, stop):
        row = self.db.conn.execute("SELECT * FROM broadcasts WHERE id=?", (key,)).fetchone()
        folder = Path(row["folder"])
        failures = 0
        version = self.credential_version
        try:
            while not stop.is_set() and failures <= self.settings["retries"]:
                async with self.limit:
                    if stop.is_set() or self.stopping or version != self.credential_version:
                        break
                    def progress(quality, path):
                        self.record_info[key] = (quality, path, time.time())
                        if key in self.gaps:
                            gap = time.time() - self.gaps.pop(key)
                            self.note(f"{key} 스트림 재연결 · 수신 중단 추정 {gap:.0f}초")
                    try:
                        folder.mkdir(parents=True, exist_ok=True)
                        result = await recorder.record(cid, channel.get("quality") or self.settings["quality"],
                                                       cookies, folder, stop, progress,
                                                       self.settings["drain"])
                        if result and stop.is_set():
                            break
                    except Exception as error:
                        detail = str(error) if type(error) is RuntimeError else type(error).__name__
                        self.note(f"{key} 녹화 재연결 ({detail})")
                    else:
                        self.note(f"{key} 스트림 종료 · 다음 연결 전 녹화 공백 가능")
                    finally:
                        self.record_info.pop(key, None)
                self.gaps.setdefault(key, time.time())
                failures += 1
                try:
                    await asyncio.wait_for(stop.wait(), min(120, 2 ** failures))
                except TimeoutError:
                    pass
            if failures > self.settings["retries"]:
                self.note(f"{key} 연속 녹화 실패 · 다음 방송 상태 확인 후 다시 시도")
        finally:
            self.stops.pop(key, None)

    def schedule(self):
        for job in list(self.tasks):
            if self.tasks[job].done():
                if not self.tasks[job].cancelled() and self.tasks[job].exception():
                    self.note(f"{job[0]} 작업 오류 ({type(self.tasks[job].exception()).__name__})")
                del self.tasks[job]
        for row in self.db.conn.execute("SELECT id,folder FROM broadcasts WHERE state='vod_canceling'").fetchall():
            if row["id"] not in self.vod_stops:
                self.discard_vod(row["id"], Path(row["folder"]) / ".download")
        if not self.vod_stops:
            row = self.db.conn.execute(
                "SELECT * FROM broadcasts WHERE state='vod_queued' ORDER BY rowid LIMIT 1").fetchone()
            if row:
                key = row["id"]
                stop = self.vod_stops[key] = recorder.CaptureStop()
                self.tasks["vod", key] = asyncio.create_task(self.download_vod(row, stop))
        if not any(job[0] == "process" for job in self.tasks):
            for row in self.db.conn.execute("SELECT * FROM broadcasts WHERE state='ended'"):
                if ("record", row["id"]) not in self.tasks:
                    self.tasks["process", row["id"]] = asyncio.create_task(self.finish(row))
                    break
        available = self.settings["uploads"] - sum(job[0] == "upload" for job in self.tasks)
        for row in self.db.conn.execute(
                "SELECT * FROM uploads WHERE state IN ('queued','checking') AND ready<=? ORDER BY ready",
                (time.time(),)):
            job = ("upload", row["broadcast"], row["part"])
            if available > 0 and job not in self.tasks:
                self.tasks[job] = asyncio.create_task(self.send(row))
                available -= 1

    async def queue_vod(self, video, upload, *, folder=None, privacy=None):
        if privacy is not None and privacy not in youtube_uploader.PRIVACY:
            raise ValueError("지원하지 않는 YouTube 공개 범위입니다")
        video = chzzk_api.video_id(video)
        live_id = -int(video)
        if self.db.vod_registration(live_id)["visible"]:
            return False
        cookies = await self.cookies()
        async with self.api_limit:
            try:
                vod = await asyncio.to_thread(chzzk_api.vod, video, cookies)
            finally:
                await asyncio.sleep(.35)
        if self.stopping:
            return False
        if vod["adult"] and (not self.settings["adult"] or not cookies):
            raise chzzk_api.LookupError("19세 다시보기를 받으려면 19세 녹화를 켜고 네이버 계정을 연결하세요")
        channel = vod["channel"]
        cid = channel.get("channelId") or ""
        profile = self.db.channels().get(cid, {})
        recorded = vod.get("liveOpenDate") or vod.get("publishDate")
        data = broadcast_metadata(
            dict(openDate=recorded or datetime.now(KST).isoformat(), adult=vod["adult"],
                 liveTitle=vod.get("videoTitle") or f"다시보기 {video}",
                 liveCategoryValue=vod.get("videoCategoryValue") or vod.get("videoCategory")),
            profile | dict(name=channel["channelName"], upload=upload))
        duration = vod.get("duration")
        data.update(video=video, video_date=data["date"] if recorded else None,
                    source_url=f"{chzzk_api.WEB}/video/{video}",
                    duration=duration if type(duration) in {int, float} and duration > 0 else None,
                    quality=profile.get("quality") or self.settings["quality"],
                    privacy="private" if vod["adult"] else privacy or data["privacy"])
        base = Path(folder or profile.get("folder") or self.settings["folder"]).expanduser().resolve()
        with self.db.conn:
            self.db.conn.execute("BEGIN IMMEDIATE")
            registration = self.db.vod_registration(live_id)
            if registration["visible"]:
                return False
            take = registration["next_take"]
            key = f"vod-{video}" if take == 1 else f"vod-{video}-{take}"
            destination = base / key
            while destination.exists() or destination.is_symlink():
                take += 1
                key = f"vod-{video}-{take}"
                destination = base / key
            self.db.conn.execute(
                "INSERT INTO broadcasts(id,channel,live_id,data,folder,state,take) "
                "VALUES(?,?,?,?,?,'vod_queued',?)",
                (key, cid, live_id, json.dumps(data), str(destination), take))
        return True

    def set_vod_folder(self, key, folder):
        if key in self.vod_stops:
            return False
        row = self.db.conn.execute(
            "SELECT folder FROM broadcasts WHERE id=? AND state IN ('vod_queued','vod_paused','vod_failed')",
            (key,)).fetchone()
        if not row or (Path(row["folder"]) / "capture-00000001.ts").is_file():
            return False
        destination = Path(folder).expanduser().resolve() / key
        if destination != Path(row["folder"]) and (destination.exists() or destination.is_symlink()):
            return False
        self.db.execute("UPDATE broadcasts SET folder=? WHERE id=?", (str(destination), key))
        return True

    async def download_vod(self, row, stop):
        key = row["id"]
        folder = Path(row["folder"])
        output = folder / "capture-00000001.ts"
        stage = folder / ".download"
        try:
            if stop.is_set():
                return
            self.db.execute("UPDATE broadcasts SET state='vod_downloading',error=NULL WHERE id=?", (key,))
            data = json.loads(row["data"])
            expected = data.get("duration")
            if expected:
                self.vod_percent[key] = 0
            if not output.is_file():
                cookies = await self.cookies() if data["adult"] or self.settings["general_session"] else None
                if data["adult"] and (not self.settings["adult"] or not cookies):
                    raise chzzk_api.LookupError("19세 녹화 설정 또는 네이버 계정 연결을 확인하세요")
                if stop.is_set():
                    return
                stage.mkdir(parents=True, exist_ok=True)
                for leftover in stage.glob("capture-*.ts"):
                    leftover.unlink()

                def progress(_quality, path):
                    self.vod_progress[key] = path

                def media_time(seconds):
                    percent = min(99, int(seconds * 100 / expected))
                    self.vod_percent[key] = max(self.vod_percent[key], percent)

                result = await recorder.record(data["video"], data["quality"], cookies, stage,
                                               stop, progress, drain=0, video=True,
                                               on_media_time=media_time if expected else None)
                if stop.is_set():
                    return
                if not result:
                    raise ValueError("다시보기 데이터를 끝까지 받지 못했습니다")
                downloaded = stage / output.name
                length, _ = await video_processor.probe(downloaded)
                if expected and abs(length - expected) > max(3, min(30, expected * .01)):
                    raise ValueError(f"다운로드한 다시보기의 길이가 원본과 다릅니다 (받은 영상 {length:.0f}초, 원본 {expected:.0f}초)")
                if stop.is_set():
                    return
                downloaded.replace(output)
            self.db.execute("UPDATE broadcasts SET state='ended',ended=?,error=NULL WHERE id=?",
                            (datetime.now(KST).isoformat(), key))
        except Exception as error:
            if not stop.is_set():
                message = recorder.vod_error_message(error)
                if message is None and isinstance(error, (ValueError, RuntimeError, chzzk_api.LookupError)):
                    message = str(error)
                error_type = type(error).__name__
                detail = " ".join((message or error_type).split())[:200]
                self.db.execute("UPDATE broadcasts SET state='vod_failed',error=? WHERE id=?", (detail, key))
                self.note(f"{key} 다시보기 다운로드 실패 ({error_type}) · {detail}")
        finally:
            self.vod_progress.pop(key, None)
            self.vod_percent.pop(key, None)
            self.vod_stops.pop(key, None)
            self.clean_vod_stage(key, stage)
            if stop.is_set():
                self.db.execute(
                    "UPDATE broadcasts SET state='vod_queued' WHERE id=? AND state='vod_downloading'", (key,))
                self.db.execute("DELETE FROM broadcasts WHERE id=? AND state='vod_canceling'", (key,))

    def clean_vod_stage(self, key, stage):
        try:
            if stage.is_symlink():
                return
            for leftover in stage.glob("capture-*.ts"):
                leftover.unlink()
            if stage.is_dir():
                stage.rmdir()
        except OSError:
            self.note(f"{key} 임시 다시보기 파일 정리 실패")

    def discard_vod(self, key, stage):
        self.clean_vod_stage(key, stage)
        self.db.execute("DELETE FROM broadcasts WHERE id=? AND state='vod_canceling'", (key,))

    def cancel_vod(self, key):
        row = self.db.conn.execute(
            "SELECT folder FROM broadcasts WHERE id=? AND state IN "
            "('vod_queued','vod_downloading','vod_paused','vod_failed')", (key,)).fetchone()
        if row is None:
            return False
        self.db.execute("UPDATE broadcasts SET state='vod_canceling',error=NULL WHERE id=?", (key,))
        if stop := self.vod_stops.get(key):
            stop.request_now()
        else:
            self.discard_vod(key, Path(row["folder"]) / ".download")
        return True

    def stop_vod(self, key):
        updated = self.db.execute(
            "UPDATE broadcasts SET state='vod_paused' WHERE id=? AND state IN ('vod_queued','vod_downloading')",
            (key,))
        if (stop := self.vod_stops.get(key)) and updated.rowcount:
            stop.request_now()
        return bool(updated.rowcount)

    def restart_vod(self, key):
        if key in self.vod_stops:
            return False
        updated = self.db.execute(
            "UPDATE broadcasts SET state='vod_queued',error=NULL WHERE id=? AND state IN ('vod_paused','vod_failed')", (key,))
        return bool(updated.rowcount)

    async def finish(self, row):
        key = row["id"]
        if key in self.gaps:
            self.note(f"{key} 마지막 수신 이후 {time.time() - self.gaps.pop(key):.0f}초 · 영상 미수신 가능")
        self.db.execute("UPDATE broadcasts SET state='processing' WHERE id=?", (key,))
        self.processing_progress[key] = ("원본 확인 중", None)

        def report(stage, percent):
            self.processing_progress[key] = stage, percent

        try:
            data = json.loads(row["data"])
            files = await video_processor.process(row["folder"], self.settings["filename"].format(**data),
                                                  self.settings["split_seconds"], self.settings["limit_bytes"],
                                                  report=report)
            with self.db.conn:
                if data["upload"]:
                    for part, path in enumerate(files, 1 if len(files) > 1 else 0):
                        stat = path.stat()
                        self.db.conn.execute(
                            "INSERT OR IGNORE INTO uploads(broadcast,part,file,size,mtime) VALUES(?,?,?,?,?)",
                            (key, part, str(path), stat.st_size, stat.st_mtime_ns))
                self.db.conn.execute("UPDATE broadcasts SET state='archived',error=NULL WHERE id=?", (key,))
        except Exception as error:
            self.db.execute("UPDATE broadcasts SET state='failed',error=? WHERE id=?",
                            (str(error)[:300], key))
            self.note(f"{key} 영상 처리 실패 ({type(error).__name__})")
        finally:
            self.processing_progress.pop(key, None)

    async def send(self, row):
        key = (row["broadcast"], row["part"])
        def update(values, args=()):
            self.db.execute(f"UPDATE uploads SET {values} WHERE broadcast=? AND part=?", (*args, *key))
        identifier = row["video"]
        try:
            if not identifier:
                update("state='uploading'")
                data = json.loads(self.db.conn.execute(
                    "SELECT data FROM broadcasts WHERE id=?", (key[0],)).fetchone()["data"])
                suffix = f" ({key[1]}부)" if key[1] else ""
                title = self.settings["title"].format(**data)
                title = title.replace("<", "").replace(">", "").replace("\n", " ")
                description = "\n".join([data["name"], data["date"], data["title"], data["category"],
                                          data.get("source_url") or f"https://chzzk.naver.com/{key[0].split('-')[0]}",
                                          suffix.strip(), "19세 제한 방송 · Studio 검토 필요" if data["adult"] else ""])
                metadata = dict(snippet=dict(title=(title[:100-len(suffix)] + suffix).strip() or "방송",
                                             description=description.replace("<", "").replace(">", "")[:1200]),
                                status=dict(privacyStatus="private" if data["adult"] else data["privacy"]))
                def mark():
                    asyncio.run_coroutine_threadsafe(self.mark_upload(key), self.loop).result()
                def progress(percent, speed):
                    self.loop.call_soon_threadsafe(self.progress.__setitem__, key, (percent, speed))
                identifier = await asyncio.to_thread(youtube_uploader.upload, dict(row), metadata, mark, progress)
                update("video=?,state='checking',ready=0,retries=0,error=NULL", (identifier,))
                try:
                    await asyncio.to_thread(credential_store.remove, f"upload:{key[0]}:{key[1]}")
                except Exception:
                    self.note(f"{key} 완료된 재개 세션 정리 실패")
            status = await asyncio.to_thread(youtube_uploader.processing_status, identifier)
            if status == "succeeded":
                update("state='done',error=NULL")
                if self.settings["delete_uploaded"]:
                    try:
                        Path(row["file"]).unlink(missing_ok=True)
                    except OSError:
                        self.note(f"{key} 업로드 완료 파일 삭제 실패")
            elif status in {"terminated", "failed"}:
                update("state='failed',error=?", ("YouTube 영상 처리 실패",))
            else:
                update("state='checking',ready=?,error=NULL", (time.time() + 120,))
        except Exception as error:
            retry = isinstance(error, youtube_uploader.UploadError) and error.retry
            count = row["retries"] + 1
            state = "uncertain" if getattr(error, "uncertain", False) else "failed"
            if retry and count <= self.settings["retries"]:
                state = "checking" if identifier else "queued"
            message = str(error) if isinstance(error, youtube_uploader.UploadError) else type(error).__name__
            update("state=?,retries=?,ready=?,error=?", (state, count, time.time() + min(3600, 15 * 2 ** min(count, 8)), message))
        finally:
            self.progress.pop(key, None)

    async def mark_upload(self, key):
        self.db.execute("UPDATE uploads SET attempted=1 WHERE broadcast=? AND part=?", key)

    def retry(self, key, part=None):
        if part is None:
            if self.restart_vod(key):
                return
            self.db.execute("UPDATE broadcasts SET state='ended',error=NULL WHERE id=? AND state='failed'", (key,))
        else:
            self.db.execute("UPDATE uploads SET state='queued',retries=0,ready=0,error=NULL "
                            "WHERE broadcast=? AND part=? AND state='failed' AND history_hidden=0", (key, part))

    def idle_live_history(self, row):
        return row["state"] == "open" and row["live_id"] > 0 and row["id"] not in self.stops

    def remove_history(self, key):
        row = self.db.conn.execute(
            "SELECT id,live_id,state FROM broadcasts WHERE id=? AND history_hidden=0", (key,)).fetchone()
        if not row:
            return False
        if self.idle_live_history(row):
            # Keep automatic recording from silently reopening the dismissed session.
            updated = self.db.execute(
                "UPDATE broadcasts SET history_hidden=1,state='failed',data=json_set(data,'$.manual_stop',json('true')) "
                "WHERE id=? AND state='open' AND history_hidden=0", (key,))
            return bool(updated.rowcount)
        updated = self.db.execute(
            "UPDATE broadcasts SET history_hidden=1 WHERE id=? AND state IN ('archived','failed') AND history_hidden=0",
            (key,))
        return bool(updated.rowcount)

    def remove_upload_history(self, key, part):
        updated = self.db.execute(
            "UPDATE uploads SET history_hidden=1 "
            "WHERE broadcast=? AND part=? AND history_hidden=0 AND state IN (?,?,?)",
            (key, part, *REMOVABLE_UPLOAD_STATES))
        return bool(updated.rowcount)

    def snapshot(self):
        channels = self.db.channels()
        recordings = {}
        for key, (quality, path, started) in self.record_info.items():
            try:
                stop = self.stops[key]
                recordings[key.split("-")[0]] = (
                    quality, path.stat().st_size, int(time.time() - started), started,
                    None if stop.is_set() else key)
            except FileNotFoundError:
                pass
        broadcasts = [dict(row) for row in self.db.conn.execute(
            "SELECT * FROM broadcasts WHERE history_hidden=0 ORDER BY rowid DESC LIMIT 500")]
        upload_groups = {}
        for row in self.db.conn.execute(
                "SELECT broadcast,part,size,state,video FROM uploads WHERE broadcast IN "
                "(SELECT id FROM broadcasts WHERE history_hidden=0 ORDER BY rowid DESC LIMIT 500)"):
            upload_groups.setdefault(row["broadcast"], []).append(row)
        for row in broadcasts:
            key = row["id"]
            if group := upload_groups.get(key):
                row["upload_status"] = broadcast_upload_status(group, self.progress)
            if self.idle_live_history(row):
                row["idle_live"] = True
            elif row["state"] == "open" and (stop := self.stops.get(key)) is not None and not stop.is_set():
                row["can_stop_recording"] = True
            if key in self.vod_stops and row["state"] == "vod_paused":
                row["state"] = "vod_stopping"
            if path := self.vod_progress.get(key):
                try:
                    row["download_bytes"] = path.stat().st_size
                except FileNotFoundError:
                    pass
            if key in self.vod_percent:
                row["download_percent"] = self.vod_percent[key]
            if key in self.processing_progress:
                row["processing_progress"] = self.processing_progress[key]
        uploads = [dict(row) for row in self.db.conn.execute(
            "SELECT * FROM uploads WHERE history_hidden=0 ORDER BY rowid DESC LIMIT 500")]
        target = Path(self.settings["folder"]).expanduser().resolve()
        while not target.exists() and target != target.parent:
            target = target.parent
        restartable = {cid: self.restartable_key(cid) for cid, channel in channels.items() if channel["enabled"]}
        return (channels, dict(self.status), recordings, restartable, broadcasts, uploads,
                dict(self.progress), shutil.disk_usage(target).free)
