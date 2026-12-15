import asyncio
import json
import threading
import sys
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QSettings, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QMainWindow,
    QMenu, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QStyle,
    QSystemTrayIcon, QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from . import chzzk_api, config, credential_store, naver_auth, startup, youtube_uploader
from .cookie_manager import netscape
from .task_manager import Manager, REMOVABLE_UPLOAD_STATES

APP_VERSION = "2026.12.11.1"
APP_TITLE = f"CHZZK Auto Archive {APP_VERSION}"
STATES = dict(open="방송 중", ended="변환 대기", processing="영상 처리 중", archived="저장 완료",
              vod_queued="다운로드 대기", vod_downloading="다운로드 중", vod_stopping="다운로드 정리 중",
              vod_paused="다운로드 중지됨", vod_failed="다운로드 실패", vod_canceling="다운로드 취소 중",
              failed="실패", queued="업로드 대기", uploading="전송 중", checking="YouTube 처리 중",
              done="완료", uncertain="Studio에서 결과 확인 필요")
QUALITY = ["auto", "best", "1080p", "720p", "480p"]
PRIVACY = youtube_uploader.PRIVACY
PRIVACY_LABELS = ["비공개", "일부 공개", "공개"]
PRIVACY_OPTIONS = list(zip(PRIVACY_LABELS, PRIVACY))

def options(parent, title, items, default_folder=None, note=None):
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    layout = QVBoxLayout(dialog)
    body = QWidget()
    form = QFormLayout(body)
    controls = {}
    for key, name, value, choices in items:
        if choices:
            control = QComboBox()
            for label, option in choices:
                control.addItem(label, option)
            control.setCurrentIndex(max(0, control.findData(value)))
        elif isinstance(value, bool):
            control = QCheckBox()
            control.setChecked(value)
        else:
            control = QLineEdit(str(value))
        controls[key] = (control, type(value))
        if key == "folder":
            control.setReadOnly(True)
            folder_row = QHBoxLayout()
            folder_row.addWidget(control, 1)
            browse = QPushButton("찾아보기…")

            def choose_folder(field=control):
                initial = field.text() or default_folder or str(Path.home())
                current = Path(initial).expanduser()
                if not current.is_dir():
                    current = Path.home()
                selected = QFileDialog.getExistingDirectory(dialog, "녹화 폴더 선택", str(current))
                if selected:
                    field.setText(selected)

            browse.clicked.connect(lambda _checked=False, choose=choose_folder: choose())
            folder_row.addWidget(browse)
            if default_folder is not None:
                control.setPlaceholderText("기본 녹화 폴더 사용")
                reset = QPushButton("기본값")
                reset.clicked.connect(control.clear)
                folder_row.addWidget(reset)
            form.addRow(name, folder_row)
        else:
            form.addRow(name, control)
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setWidget(body)
    layout.addWidget(scroll)
    if note:
        layout.addWidget(QLabel(note))
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    buttons.button(QDialogButtonBox.StandardButton.Ok).setText("저장")
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("취소")
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    dialog.resize(540, min(730, 120 + 38 * len(items)))
    if not dialog.exec():
        return None
    result = {}
    for key, (control, kind) in controls.items():
        if isinstance(control, QComboBox):
            result[key] = control.currentData()
        elif isinstance(control, QCheckBox):
            result[key] = control.isChecked()
        else:
            result[key] = kind(control.text().strip())
    return result


class AccountStatusDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.owner = window
        self.requests = {}
        self.setWindowTitle("연동 상태")
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.naver = self.status_label()
        self.youtube = self.status_label()
        form.addRow("네이버 계정", self.naver)
        form.addRow("YouTube 업로드 채널", self.youtube)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText("닫기")
        buttons.addButton("새로고침", QDialogButtonBox.ButtonRole.ActionRole).clicked.connect(self.refresh)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.resize(490, self.sizeHint().height())

    @staticmethod
    def status_label():
        label = QLabel()
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        label.setWordWrap(True)
        return label

    def refresh(self):
        self.probe(self.naver, naver_auth.account_status)
        self.probe(self.youtube, youtube_uploader.account_status)

    def probe(self, label, callback):
        request_id = self.requests[label] = object()
        label.setText("확인 중…")

        def lookup():
            try:
                return callback()
            except (chzzk_api.LookupError, youtube_uploader.UploadError) as error:
                return str(error)
            except Exception as error:
                return f"확인 실패 ({type(error).__name__})"

        def show_result(value):
            if self.requests.get(label) is request_id:
                label.setText(value)

        self.owner.background(lookup, show_result)


class Window(QMainWindow):
    result = Signal(object, object)
    notice = Signal(str)

    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_TITLE)
        self.resize(1100, 680)
        self.settings = config.load()
        self.table_layout = QSettings(str(config.ROOT / "table-layout.ini"), QSettings.Format.IniFormat, self)
        QApplication.instance().aboutToQuit.connect(self.table_layout.sync)
        self.theme()
        self.manager = Manager()
        self.closing = False
        self.refreshing = False
        self.recordings = {}
        self.restartable = {}
        self.channel_data = {}
        self.processing_rows = {}
        self.upload_rows = {}
        self.accounts_dialog = None
        self.notice.connect(lambda value: self.statusBar().showMessage(value, 10000))
        self.result.connect(self.display_result)
        self.tabs = QTabWidget()
        self.setCentralWidget(self.tabs)
        self.channels = self.table("방송인", [
            "방송인", "자동 녹화", "방송 상태", "화질", "녹화 시작", "경과", "용량"],
            (235, 100, 190, 85, 130, 105, 100))
        self.processing = self.table("녹화 및 영상 처리", [
            "방송", "상태", "진행률", "YouTube 업로드", "영상 날짜", "종료 시간", "저장 폴더", "오류"],
            (245, 125, 67, 158, 95, 125, 140, 175))
        self.uploads = self.table("YouTube", [
            "파일", "상태", "진행률", "전송 속도", "시도", "영상 URL", "오류"],
            (240, 125, 65, 95, 65, 185, 215))
        self.uploads.cellDoubleClicked.connect(self.open_video)
        self.logs = QPlainTextEdit()
        self.logs.setReadOnly(True)
        self.tabs.addTab(self.logs, "실시간 로그")
        menu = self.addToolBar("작업")
        for label, callback in [("방송인 추가", self.add_channel), ("다시보기 추가", self.add_vod),
                                ("환경설정", self.preferences)]:
            menu.addAction(label, callback)
        self.remove_upload_action = menu.addAction("업로드 기록 삭제", self.remove_selected_upload_history)
        self.tabs.currentChanged.connect(self.update_upload_history_action)
        self.uploads.itemSelectionChanged.connect(self.update_upload_history_action)
        self.update_upload_history_action()
        for table in (self.channels, self.processing, self.uploads):
            table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            table.customContextMenuRequested.connect(lambda position, table=table: self.show_row_menu(table, position))
        auth = self.menuBar().addMenu("계정")
        auth.addAction("연동 상태", self.show_account_status)
        auth.addSeparator()
        for label, callback in [
                ("네이버 로그인", self.browser_login), ("네이버 공식 로그인 사이트", naver_auth.open_login),
                ("쿠키 파일 가져오기", self.import_cookies), ("쿠키 직접 입력", self.manual_cookies),
                ("네이버 연결 해제", self.disconnect_naver),
                ("YouTube 계정 연결", self.connect_google), ("YouTube 연결 해제", self.disconnect_google)]:
            auth.addAction(label, callback)
        self.tray = QSystemTrayIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_MediaPlay), self)
        self.tray.setToolTip("CHZZK Auto Archive")
        tray_menu = QMenu(self)
        tray_menu.addAction("창 열기", self.showNormal)
        tray_menu.addAction("프로그램 종료", self.quit)
        self.tray.setContextMenu(tray_menu)
        self.tray.activated.connect(lambda reason: self.showNormal()
                                    if reason == QSystemTrayIcon.ActivationReason.DoubleClick else None)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()
        self.worker = threading.Thread(target=self.run_worker, daemon=False)
        self.worker.start()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(1200)

    def run_worker(self):
        try:
            asyncio.run(self.manager.run())
        except Exception as error:
            self.notice.emit(f"작업 관리자 시작 실패 ({type(error).__name__})")

    def table(self, title, fields, widths):
        table = QTableWidget(0, len(fields))
        table.setHorizontalHeaderLabels(fields)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        table.setAlternatingRowColors(True)
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        for column, width in enumerate(widths):
            saved_width = self.table_layout.value(f"{title}/{fields[column]}", width, type=int)
            header.resizeSection(column, saved_width if saved_width > 0 else width)
        header.sectionResized.connect(lambda column, _old, width: self.table_layout.setValue(
            f"{title}/{fields[column]}", width))
        self.tabs.addTab(table, title)
        return table

    def call(self, callback, done=None):
        if not getattr(self.manager, "loop", None) or not self.worker.is_alive():
            self.notice.emit("작업 관리자를 사용할 수 없습니다")
            return
        async def run():
            return callback() if not asyncio.iscoroutinefunction(callback) else await callback()
        future = asyncio.run_coroutine_threadsafe(run(), self.manager.loop)
        future.add_done_callback(lambda result: self.result.emit(result, done))

    def background(self, callback, done=None):
        async def run():
            return await asyncio.to_thread(callback)
        self.call(run, done)

    def display_result(self, future, callback):
        try:
            value = future.result()
            if callback:
                callback(value)
        except Exception as error:
            self.refreshing = False
            if isinstance(error, (chzzk_api.LookupError, youtube_uploader.UploadError)):
                self.notice.emit(str(error))
            else:
                self.notice.emit(f"작업 실패 ({type(error).__name__})")

    def refresh(self):
        if self.refreshing or not getattr(self.manager, "db", None):
            return
        self.refreshing = True
        self.call(self.manager.snapshot, self.render)

    def render(self, snapshot):
        self.refreshing = False
        self.channel_data, statuses, recordings, self.restartable, broadcasts, uploads, progress, free = snapshot
        self.recordings = recordings
        self.fill(self.channels, ((cid, [data["name"], "켜짐" if data["enabled"] else "꺼짐",
            statuses.get(cid, "확인 대기") if data["enabled"] else "자동 녹화 꺼짐", *self.record_cells(recordings.get(cid))])
            for cid, data in self.channel_data.items()))
        self.processing_rows = {row["id"]: row for row in broadcasts}
        self.upload_rows = {(row["broadcast"], row["part"]): row for row in uploads}
        self.fill(self.processing, ((row["id"], self.processing_cells(row)) for row in broadcasts))
        self.fill(self.uploads, (((row["broadcast"], row["part"]), [Path(row["file"]).name,
            STATES[row["state"]], self.upload_progress(row, progress)[0],
            self.upload_progress(row, progress)[1], row["retries"],
            f"https://youtu.be/{row['video']}" if row["video"] else "", row["error"]]) for row in uploads))
        self.update_upload_history_action()
        self.setWindowTitle(f"{APP_TITLE}  ·  여유 공간 {free / 1024**3:.1f} GiB")
        try:
            with (config.ROOT / "archive.log").open("rb") as handle:
                handle.seek(max(0, (config.ROOT / "archive.log").stat().st_size - 20000))
                log = handle.read().decode("utf-8", errors="replace")
            if self.logs.toPlainText() != log:
                self.logs.setPlainText(log)
                self.logs.verticalScrollBar().setValue(self.logs.verticalScrollBar().maximum())
        except OSError:
            pass

    @staticmethod
    def processing_cells(row):
        data = json.loads(row["data"])
        is_vod = row["id"].startswith("vod-")
        title = data.get("title") or "제목 없음"
        if is_vod:
            label = f"다시보기 · {title}"
        else:
            label = f"{data.get('name') or '방송인 정보 없음'} · {title}"
            if row.get("take", 1) > 1:
                label += f" · 녹화 {row['take']}"
        state = "녹화 작업 없음" if row.get("idle_live") else STATES[row["state"]]
        percent = ""
        if row["state"] == "processing" and (current := row.get("processing_progress")):
            state, progress = current
            if progress is not None:
                percent = f"{progress}%"
        elif row["state"] == "archived":
            percent = "100%"
        elif is_vod:
            if "download_bytes" in row:
                state += f" · {row['download_bytes'] / 1024**2:.1f} MiB"
            if "download_percent" in row:
                percent = f"{row['download_percent']}%"
            elif row["state"] in {"vod_queued", "vod_downloading"}:
                percent = "0%" if data.get("duration") else "확인 불가"
        ended = datetime.fromisoformat(row["ended"]).strftime("%Y-%m-%d %H:%M") if row["ended"] else ""
        video_date = data.get("video_date", data.get("date")) if is_vod else data.get("date")
        return [label, state, percent, row.get("upload_status", ""), video_date or "확인 불가",
                ended, row["folder"], row["error"]]

    @staticmethod
    def record_cells(record):
        if not record:
            return ["", "", "", ""]
        quality, size, elapsed, started, _ = record
        return [quality, datetime.fromtimestamp(started).strftime("%H:%M:%S"),
                f"{elapsed // 3600:02}:{elapsed // 60 % 60:02}:{elapsed % 60:02}", f"{size / 1024**2:.1f} MiB"]

    @staticmethod
    def upload_progress(row, progress):
        value = progress.get((row["broadcast"], row["part"]))
        if value:
            percent, speed = value
            return f"{percent:.1f}%", f"{speed / 1024**2:.2f} MiB/s" if speed else ""
        return ("100%" if row["video"] else ""), ""

    @staticmethod
    def current(table):
        row = table.currentRow()
        item = table.item(row, 0) if row >= 0 else None
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def update_upload_history_action(self):
        self.remove_upload_action.setVisible(self.tabs.currentWidget() is self.uploads)
        key = self.current(self.uploads)
        row = self.upload_rows.get(tuple(key)) if key and self.uploads.selectedItems() else None
        self.remove_upload_action.setEnabled(bool(row and row["state"] in REMOVABLE_UPLOAD_STATES))

    def remove_selected_upload_history(self):
        if key := self.current(self.uploads):
            self.remove_history(*key)

    def show_row_menu(self, table, position):
        row_number = table.rowAt(position.y())
        item = table.item(row_number, 0) if row_number >= 0 else None
        if not item:
            return
        key = item.data(Qt.ItemDataRole.UserRole)
        actions = self.row_actions(table, key)
        if not actions:
            return
        table.selectRow(row_number)
        menu = QMenu(table)
        callbacks = {menu.addAction(label): callback for label, callback in actions}
        chosen = menu.exec(table.viewport().mapToGlobal(position))
        menu.deleteLater()
        if chosen:
            callbacks[chosen]()

    def row_actions(self, table, key):
        if table is self.channels and (channel := self.channel_data.get(key)):
            actions = [("방송인 설정", lambda: self.channel_form(key, channel))]
            if channel["enabled"]:
                actions.append(("방송 상태 다시 확인", lambda: self.call(
                    lambda: self.manager.request_channel_check(key), self.channel_check_requested)))
            if (recording := self.recordings.get(key)) and recording[4]:
                actions.append(("녹화 중지", lambda: self.stop_recording(recording[4])))
            if stopped := self.restartable.get(key):
                actions.append(("녹화 다시 시작", lambda: self.restart_recording(key, stopped)))
            actions.append(("등록 해제", lambda: self.delete_channel(key)))
            return actions
        if table is self.processing and (row := self.processing_rows.get(key)):
            return self.processing_actions(key, row)
        if table is self.uploads and (row := self.upload_rows.get(tuple(key))):
            actions = []
            if row["state"] == "failed":
                actions.append(("업로드 재시도", lambda: self.retry(*key)))
            if row["state"] in REMOVABLE_UPLOAD_STATES:
                actions.append(("기록 삭제", lambda: self.remove_history(*key)))
            return actions
        return []

    def processing_actions(self, key, row):
        state = row["state"]
        actions = []
        if state in {"archived", "failed"} or row.get("idle_live"):
            actions.append(("기록 삭제", lambda: self.remove_history(key)))
        if state == "failed":
            actions.append(("영상 처리 재시도", lambda: self.retry(key)))
        if key.startswith("vod-"):
            if state in {"vod_queued", "vod_downloading"}:
                actions.append(("다운로드 중지", lambda: self.call(
                    lambda: self.manager.stop_vod(key), lambda _: self.refresh())))
            if state in {"vod_paused", "vod_failed"}:
                actions.append(("다운로드 다시 시작", lambda: self.call(
                    lambda: self.manager.restart_vod(key), lambda _: self.refresh())))
            if state in {"vod_queued", "vod_paused", "vod_failed"}:
                actions.append(("저장 폴더 변경", lambda: self.edit_vod_folder(key, row["folder"])))
            if state in {"vod_queued", "vod_downloading", "vod_paused", "vod_failed"}:
                actions.append(("다운로드 취소", lambda: self.cancel_vod(key)))
        else:
            cid = row["channel"]
            if row.get("can_stop_recording"):
                actions.append(("녹화 중지", lambda: self.stop_recording(key)))
            if self.restartable.get(cid) == key:
                actions.append(("녹화 다시 시작", lambda: self.restart_recording(cid, key)))
            if cid in self.channel_data:
                actions.append(("등록 해제", lambda: self.delete_channel(cid)))
        if row.get("error"):
            actions.append(("오류 상세 보기", lambda: self.show_error(row["error"])))
        return actions

    def remove_history(self, key, part=None):
        if part is None:
            prompt = "이 항목을 녹화 및 영상 처리 목록에서 삭제할까요?"
            details = "목록에서 기록을 삭제합니다. 영상 파일은 저장 폴더에서 확인할 수 있습니다."
            success = "목록에서 기록을 삭제했습니다."
            if key.startswith("vod-"):
                details = "기존 영상 파일은 보관됩니다. 같은 다시보기를 새로 추가할 수 있습니다."
                success = "기록 삭제 완료 · 같은 다시보기를 다시 추가할 수 있습니다."
        else:
            prompt = "이 항목을 YouTube 업로드 목록에서 삭제할까요?"
            details = "앱의 목록에서만 기록을 삭제합니다. YouTube 영상과 PC의 파일은 보관됩니다."
            success = "YouTube 목록에서 업로드 기록을 삭제했습니다."
        dialog = QMessageBox(self)
        dialog.setWindowTitle("기록 삭제")
        dialog.setText(prompt)
        dialog.setInformativeText(details)
        keep = dialog.addButton("취소", QMessageBox.ButtonRole.RejectRole)
        remove = dialog.addButton("기록 삭제", QMessageBox.ButtonRole.DestructiveRole)
        dialog.setDefaultButton(keep)
        dialog.setEscapeButton(keep)
        dialog.exec()
        if dialog.clickedButton() is remove:
            def removed(result):
                self.notice.emit(success if result else "삭제할 수 있는 기록이 없습니다.")
                self.refresh()

            if part is None:
                self.call(lambda: self.manager.remove_history(key), removed)
            else:
                self.call(lambda: self.manager.remove_upload_history(key, part), removed)

    def show_error(self, message):
        dialog = QMessageBox(self)
        dialog.setWindowTitle("오류 상세 보기")
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse |
                                       Qt.TextInteractionFlag.TextSelectableByKeyboard)
        dialog.setText(message)
        dialog.exec()

    def channel_check_requested(self, requested):
        self.notice.emit("방송 상태를 다시 확인합니다." if requested else "자동 녹화가 켜진 방송인을 선택하세요.")

    def cancel_vod(self, key):
        dialog = QMessageBox(self)
        dialog.setWindowTitle("다운로드 취소")
        dialog.setText("이 다시보기 작업을 취소하고 목록에서 뺄까요?")
        dialog.setInformativeText("받는 중인 임시 파일을 정리합니다. 같은 다시보기를 다시 추가할 수 있습니다.")
        keep = dialog.addButton("돌아가기", QMessageBox.ButtonRole.RejectRole)
        cancel = dialog.addButton("다운로드 취소", QMessageBox.ButtonRole.DestructiveRole)
        dialog.setDefaultButton(keep)
        dialog.setEscapeButton(keep)
        dialog.exec()
        if dialog.clickedButton() is cancel:
            def canceled(result):
                self.notice.emit("다운로드 취소를 요청했습니다." if result else "이미 다운로드를 마친 작업입니다.")
                self.refresh()

            self.call(lambda: self.manager.cancel_vod(key), canceled)

    def stop_recording(self, key):
        def stopped(result):
            self.notice.emit("녹화를 마무리하고 있습니다." if result else "이미 종료된 녹화입니다.")
            self.refresh()

        self.call(lambda: self.manager.stop_recording(key), stopped)

    def restart_recording(self, cid, key):
        async def restart():
            return await self.manager.restart_recording(cid, key)

        def restarted(result):
            message = "녹화 다시 시작을 요청했습니다." if result else "현재 상태에서 녹화를 다시 시작할 수 없습니다."
            self.notice.emit(message)
            self.refresh()

        self.call(restart, restarted)

    def fill(self, table, rows):
        selection = self.current(table)
        rows = list(rows)
        table.setUpdatesEnabled(False)
        table.setRowCount(len(rows))
        for index, (key, values) in enumerate(rows):
            for column, value in enumerate(values):
                item = QTableWidgetItem("" if value is None else str(value))
                if table is self.processing and value:
                    item.setToolTip(str(value))
                if column == 0:
                    item.setData(Qt.ItemDataRole.UserRole, key)
                table.setItem(index, column, item)
            if key == selection:
                table.selectRow(index)
        table.setUpdatesEnabled(True)

    def channel_form(self, cid, data):
        values = options(self, "방송인 설정", [
            ("enabled", "자동 녹화", data.get("enabled", True), None),
            ("quality", "녹화 화질", data.get("quality", ""), [("기본 설정", "")] + [(q, q) for q in QUALITY]),
            ("folder", "저장 폴더", data.get("folder", ""), None),
            ("upload", "YouTube에 자동 업로드", data.get("upload", False), None),
            ("privacy", "일반 방송 공개 범위", data.get("privacy", self.settings["privacy"]),
             list(zip(PRIVACY_LABELS, PRIVACY)))], default_folder=self.settings["folder"])
        if values:
            async def register():
                await self.manager.register(cid, values)
            self.call(register, lambda _: self.notice.emit("방송인 설정 저장 완료"))

    def add_channel(self):
        entry, okay = QInputDialog.getText(self, "방송인 추가", "채널 URL 또는 ID")
        if okay:
            try:
                self.channel_form(chzzk_api.channel_id(entry), {})
            except ValueError as error:
                self.notice.emit(str(error))

    def add_vod(self):
        values = options(self, "다시보기 추가", [
            ("video", "치지직 다시보기 주소", "", None),
            ("folder", "저장 폴더", "", None),
            ("privacy", "변환 후 YouTube 업로드", "", [("업로드 안 함", ""), *PRIVACY_OPTIONS]),
        ], default_folder=self.settings["folder"], note="19세 다시보기는 비공개로 업로드됩니다.")
        if values is None:
            return
        try:
            video = chzzk_api.video_id(values["video"])
        except ValueError as error:
            self.notice.emit(str(error))
            return

        async def enqueue():
            privacy = values["privacy"] or None
            return await self.manager.queue_vod(video, privacy is not None,
                                                folder=values["folder"], privacy=privacy)

        def queued(added):
            self.notice.emit("다시보기를 대기열에 추가했습니다." if added else "이미 추가된 다시보기입니다.")
            self.tabs.setCurrentWidget(self.processing)
            self.refresh()

        self.call(enqueue, queued)

    def edit_vod_folder(self, key, current_folder):
        values = options(self, "다시보기 저장 폴더 변경", [
            ("folder", "저장 폴더", str(Path(current_folder).parent), None),
        ])
        if values is None:
            return

        def saved(changed):
            self.notice.emit("다시보기 저장 폴더를 변경했습니다." if changed
                             else "저장 폴더를 변경할 수 없습니다. 다운로드 상태와 해당 경로의 기존 폴더를 확인하세요.")
            self.refresh()

        self.call(lambda: self.manager.set_vod_folder(key, values["folder"]), saved)

    def delete_channel(self, cid):
        name = self.channel_data[cid]["name"]
        if QMessageBox.question(self, "등록 해제", f"{name} 방송인을 목록에서 제거할까요?") == QMessageBox.StandardButton.Yes:
            self.call(lambda: self.manager.remove(cid), lambda _: self.refresh())

    def retry(self, key, part=None):
        self.call(lambda: self.manager.retry(key, part), lambda _: self.refresh())

    def open_video(self, row, column):
        item = self.uploads.item(row, 5)
        if item and item.text().startswith("https://youtu.be/"):
            QDesktopServices.openUrl(QUrl(item.text()))

    def preferences(self):
        fields = dict(folder="기본 녹화 폴더", quality="기본 녹화 화질", poll="감지 주기 (초)",
                      inbox_alerts="치지직 수신함으로 방송 시작 감지",
                      end_checks="종료 최소 확인 횟수", drain="종료 후 수신 대기 (초)",
                      recordings="동시 녹화 수", uploads="동시 업로드 수",
                      privacy="일반 방송 기본 공개 범위", adult="19세 방송 자동 녹화",
                      general_session="일반 방송에 네이버 세션 사용", split_seconds="분할 목표 (초)",
                      limit_bytes="파일 용량 제한 (바이트)", retries="자동 재시도 횟수",
                      delete_uploaded="처리 완료 후 업로드 MP4 삭제", tray="닫기 창에 트레이 최소화 표시",
                      dark="다크 모드", filename="파일명 형식", title="YouTube 제목 형식")
        choices = {"quality": [(q, q) for q in QUALITY], "privacy": PRIVACY_OPTIONS}
        current = self.settings.copy()
        if sys.platform == "win32":
            fields["autostart"] = "Windows 시작 시 자동 실행"
            current["autostart"] = startup.enabled()
        try:
            values = options(self, "환경설정", [(key, label, current[key], choices.get(key))
                                             for key, label in fields.items()])
            if not values:
                return
            limits = dict(poll=(5, 3600), end_checks=(1, 10), drain=(0, 180), recordings=(1, 32),
                          uploads=(1, 8), split_seconds=(1, 43140), limit_bytes=(1, 250000000000),
                          retries=(0, 15))
            for key, (minimum, maximum) in limits.items():
                if not minimum <= values[key] <= maximum:
                    raise ValueError(f"{fields[key]} 범위는 {minimum}~{maximum}입니다")
            if not values["folder"]:
                raise ValueError("기본 녹화 폴더를 입력하세요")
            for key in ("filename", "title"):
                import string
                approved = {"date", "name", "title", "category", "start"}
                for _, field, spec, conversion in string.Formatter().parse(values[key]):
                    if field is not None and (field not in approved or spec or conversion):
                        raise ValueError("지원하는 변수는 date, name, title, category, start입니다")
        except ValueError as error:
            self.notice.emit(str(error))
            return
        if "autostart" in values:
            try:
                startup.set_enabled(values.pop("autostart"))
            except OSError:
                self.notice.emit("Windows 시작 프로그램 설정을 저장할 수 없습니다")
                return
        changed = values["recordings"] != self.settings["recordings"]
        self.settings = values
        self.theme()
        self.call(lambda: self.manager.save_settings(values),
                  lambda _: self.notice.emit("동시 녹화 수는 다음 실행부터 적용됩니다" if changed else "환경설정 저장 완료"))

    def theme(self):
        self.setStyleSheet("""
        QMainWindow, QDialog, QMenu, QWidget { background-color:#181b23; color:#e7ebf4; }
        QTableWidget, QPlainTextEdit, QLineEdit, QComboBox { background:#202532; alternate-background-color:#242a38; }
        QHeaderView::section { background:#2a3344; color:#e7ebf4; padding:7px; border:0; }
        QTabBar::tab { background:#232a36; padding:10px 16px; }
        QTabBar::tab:selected { background:#34546a; }
        QPushButton, QToolButton { padding:7px; }
        """ if self.settings["dark"] else "")

    def browser_login(self):
        from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
        from PySide6.QtWebEngineWidgets import QWebEngineView
        dialog = QDialog(self)
        dialog.setWindowTitle("네이버 공식 로그인 · 세션 연결")
        dialog.resize(900, 680)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel("공식 페이지에서 로그인한 뒤 아래 버튼을 눌러 현재 세션을 연결하세요."))
        view = QWebEngineView(dialog)
        profile = QWebEngineProfile(dialog)
        page = QWebEnginePage(profile, view)
        view.setPage(page)
        layout.addWidget(view)
        cookies = {}
        def capture(cookie):
            name = bytes(cookie.name()).decode("ascii", errors="ignore")
            if name in {"NID_AUT", "NID_SES"} and cookie.domain().lstrip(".") == "naver.com" and cookie.isSecure():
                cookies[name] = bytes(cookie.value()).decode("ascii", errors="ignore")
        profile.cookieStore().cookieAdded.connect(capture)
        button = QPushButton("이 세션 연결에 동의")
        button.clicked.connect(dialog.accept)
        layout.addWidget(button)
        view.load(QUrl("https://nid.naver.com/nidlogin.login"))
        if dialog.exec():
            self.store_cookies(cookies)

    def store_cookies(self, cookies):
        def finished(_):
            self.manager_changed()
            self.refresh_account_status()
            self.notice.emit("네이버 세션 저장 · 계정 → 연동 상태에서 확인하세요")
        self.background(lambda: naver_auth.connect(cookies), finished)

    def manager_changed(self):
        def change():
            self.manager.credential_version += 1
            self.manager.set_inbox_online(False)
            self.manager.inbox_wakeup.set()
            for event in self.manager.stops.values():
                event.set()
        self.call(change)

    def import_cookies(self):
        path, _ = QFileDialog.getOpenFileName(self, "Netscape 쿠키 파일", filter="텍스트 (*.txt);;모든 파일 (*)")
        if path:
            try:
                self.store_cookies(netscape(Path(path).read_text(encoding="utf-8-sig")))
            except (ValueError, OSError):
                self.notice.emit("유효한 네이버 쿠키 파일을 읽지 못했습니다")

    def manual_cookies(self):
        values = {}
        for name in ("NID_AUT", "NID_SES"):
            value, okay = QInputDialog.getText(self, "네이버 쿠키 입력", name, QLineEdit.EchoMode.Password)
            if not okay:
                return
            values[name] = value.strip()
        self.store_cookies(values)

    def disconnect_naver(self):
        def disconnected(_):
            self.manager_changed()
            self.refresh_account_status()
            self.notice.emit("네이버 연결 해제")
        self.background(naver_auth.disconnect, disconnected)

    def show_account_status(self):
        if self.accounts_dialog is None:
            self.accounts_dialog = AccountStatusDialog(self)
        self.accounts_dialog.show()
        self.accounts_dialog.raise_()
        self.accounts_dialog.activateWindow()
        self.accounts_dialog.refresh()

    def refresh_account_status(self):
        if self.accounts_dialog is not None and self.accounts_dialog.isVisible():
            self.accounts_dialog.refresh()

    def connect_google(self):
        path, _ = QFileDialog.getOpenFileName(self, "Google 데스크톱 OAuth 클라이언트", filter="JSON (*.json)")
        if path:
            def connected(_):
                self.refresh_account_status()
                self.notice.emit("YouTube 계정 연결 완료")
            self.background(lambda: youtube_uploader.connect(path), connected)

    def disconnect_google(self):
        def disconnected(_):
            self.refresh_account_status()
            self.notice.emit("YouTube 연결 해제")
        self.background(lambda: credential_store.remove("google"), disconnected)

    def quit(self):
        self.closing = True
        if self.worker.is_alive():
            self.call(lambda: setattr(self.manager, "stopping", True))
            self.notice.emit("녹화 및 진행 중인 작업을 정리하는 중")
            QTimer.singleShot(300, self.wait_exit)
        else:
            QApplication.quit()

    def wait_exit(self):
        if self.worker.is_alive():
            QTimer.singleShot(300, self.wait_exit)
        else:
            QApplication.quit()

    def closeEvent(self, event):
        if self.closing and not self.worker.is_alive():
            event.accept()
            return
        event.ignore()
        if self.closing:
            return
        dialog = QMessageBox(self)
        dialog.setWindowTitle("CHZZK Auto Archive 닫기")
        dialog.setText("프로그램을 어떻게 닫을까요?")
        minimize = None
        if self.settings["tray"] and self.tray.isVisible():
            dialog.setInformativeText("트레이로 최소화하면 녹화와 업로드가 계속됩니다.")
            minimize = dialog.addButton("트레이로 최소화", QMessageBox.ButtonRole.ActionRole)
        quit_button = dialog.addButton("완전히 종료", QMessageBox.ButtonRole.AcceptRole)
        cancel = dialog.addButton("취소", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        clicked = dialog.clickedButton()
        if minimize is not None and clicked is minimize:
            self.hide()
        elif clicked is quit_button:
            self.quit()
