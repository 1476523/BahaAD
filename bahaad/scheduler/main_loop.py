"""全域週期背景迴圈。規格見 docs/requirements/scheduler_main_loop.md。

以固定的全域週期（`check_interval_minutes`）檢查排程清單裡沒有自訂時段的項目，發現新
集數就依序跑 catalog → playlist → segment → ffmpeg → danmu，組出最終輸出檔。
`check_and_download()` 是跟 `scheduler/custom_schedule.py` 共用的核心邏輯（見該模組），
兩者只差在「什麼時候被叫醒」。

**裝置啟用交握**（2026-09-10 補上）：`checklock()`／`unlock()`／`token.php`／`videoStart`
以前只有非 VIP／訪客（`video_src.php` 先回 code 1015）才會透過 `guest_access.clear_for_
download()` 跑到；VIP／已登入直接打 `video_src.php`。使用者實測發現一組 device_id 用一兩
小時後 `video_src.php` 就開始回 **code 1007**（裝置驗證異常），換全新的也一樣，日誌實證
登入態雜湊全程沒變——device_id 沒被站方後端「啟用」是主因。現在 `PlaylistClient.
get_playlist()` 在 `video_src.php` 之前先呼叫 `guest_access.activate_device()` 跑一次
`token.php`→`unlock`→`checklock`→`unlock`→`unlock`→`videoStart`→`token` 確認（比照
aniGamerPlus `Anime.__get_m3u8_dict()`——它每次下載不分 VIP 都跑這段）。非 VIP 交回
呼叫端讓 1015 流程處理。

**最大並發下載數**（見 docs/requirements/scheduler_main_loop.md「最大並發下載數」一節）：
`_maybe_download()` 搶到 `registry.py` 的鎖之後，不是自己同步跑完整個下載流程，而是把實際
下載工作丟進呼叫端傳入的共用 `scheduler/download_pool.py`（`custom_schedule.py` 之後會共用
同一個實例），`check_and_download()` 因此變成「提交工作、立刻回傳」，不會被下載本身的時間
卡住整個排程迴圈。

**手動下載入口**（見 docs/requirements/web_manual_download.md）：`_maybe_download(video,
display_name)` 是不依賴 `ScheduleEntry` 的核心方法，`check_and_download()`／
`trigger_manual_download()` 是兩種不同的觸發來源，都只呼叫這個核心方法——「要不要下載＋
怎麼提交」只在一個地方定義。可選依賴 `manual_task_store` 讓手動任務在下載結束（不管成功
或失敗）時自動從 `store/manual_tasks.py` 移除，呼應該模組「提交時寫入、終結時移除」的需求。
"""

from __future__ import annotations

import logging
import re
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Callable, Protocol

from bahaad.diagnostics.codes import ErrorCode, OperationType, classify_connection_error
from bahaad.diagnostics.reporter import DiagnosticsReporter
from bahaad.downloader.danmu import DanmuError, get_danmu, write_ass
from bahaad.downloader.ffmpeg import FfmpegError, FfmpegRunner
from bahaad.downloader.mediainfo import MediaInfo, probe_media
from bahaad.downloader.naming import (
    DEFAULT_PAD_WIDTH,
    DEFAULT_TEMPLATE,
    episode_zh,
    render_basename,
    sanitize_filename_part as _sanitize_filename_part,
)
from bahaad.downloader.segment import (
    DownloadInterrupted,
    LoginLostQualityHold,
    SegmentDownloadError,
    SegmentDownloader,
)
from bahaad.gamer_client.catalog import (
    GamerLoginStale,
    ParentPasswordRequired,
    VideoInfo,
    WatchingPermissionDenied,
)
from bahaad.gamer_client.device import DeviceIdError
from bahaad.gamer_client.guest_access import GuestAccessInterrupted
from bahaad.gamer_client.playlist import (
    GamerApiError,
    GamerServerError,
    GuestHandshakeError,
    PlaylistError,
)
from bahaad.notify.dispatch import send_notification
from bahaad.registry import DownloadRegistry
from bahaad.scheduler import recheck_pause
from bahaad.scheduler.download_dir_migration import DownloadDirMigration, MigrationPreview, MigrationStatus
from bahaad.scheduler.download_pool import DownloadPool
from bahaad.scheduler.seasons import (
    DEFAULT_AUTO_SEASON_FOLDER,
    DEFAULT_AUTO_SEASON_YEAR,
    _parse_air_date,
    _parse_date,
    season_folder,
)
from bahaad.stats.collector import resolve_first_ep_sn
from bahaad.store.gossip import GossipStore
from bahaad.store.manual_tasks import ManualTaskStore
from bahaad.store.notify import NotifyStore
from bahaad.store.anime_cache import AnimeCacheStore
from bahaad.store.pending_downloads import PendingDownloadStore
from bahaad.store.schedule_list import ScheduleEntry, ScheduleListStore
from bahaad.store.settings import SettingsStore
from bahaad.store.skipped_episodes import SkippedEpisodeStore

# 下載 worker 裡「當成可重試的下載失敗」處理的例外（不走 `except Exception` 未預期路徑，
# 也不送第二則診斷）。`DeviceIdError`＝申請裝置 ID 時網路不穩／回應異常，本質是暫時性
# 網路問題（使用者 2026-09-05 回報：一個網路異常送兩則診斷、還被判成硬失敗）。
_RETRYABLE_DOWNLOAD_ERRORS = (PlaylistError, SegmentDownloadError, FfmpegError, DeviceIdError)

# 整集重試之間的等待秒數：第 N 次重試等 base*(N+1) 秒（第 1 次 5s、第 2 次 10s...）。
# 使用者 2026-09-06 回報 code 1007 仍偶發：比對 aniGamerPlus 原始碼發現它每次都在同一秒
# 內連續打好幾次 video_src.php（中間還作廢、重新申請 device_id）、全部 1007——而
# aniGamerPlus 本身遇到 1007 是直接判這次失敗，等下一輪排程檢查（通常幾十分鐘後）才會
# 再試，完全不會在同一秒內連續狂打。這幾乎是同一種請求模式在短時間內被站方判定異常／
# 限流的訊號。不能照抄「等下一輪排程」（那樣 episode_retry_count 這個「同一次任務內
# 快速重試」的設計就沒意義了），但至少重試之間該留出間隔，別在同一秒內連環打好幾次
# video_src.php。走 SettingsStore（跟 download_cooldown_seconds 同一套慣例）而不是寫死
# 常數——測試才能設成 0（見 tests/test_scheduler_main_loop.py 的 `_make_loop` defaults），
# 不用每個會重試的測試都乾等好幾秒。
SETTINGS_KEY_RETRY_BACKOFF_SECONDS = "episode_retry_backoff_seconds"
_DEFAULT_RETRY_BACKOFF_SECONDS = 5

# 動畫瘋站方暫時性錯誤（`GamerServerError`＝503 維護中／回應不是 JSON）→ 排進延長重試
# 排程（使用者 2026-09-06）：每 3 分鐘試 10 次 → 每 5 分鐘試 10 次 → 每 10 分鐘試 10 次
# → 都失敗才真的放棄、等使用者手動重下。跟 `episode_retry_count` 那種「同一次任務內
# 秒級快速重試」不同層次——這是「站方壞了、過一陣子自己會好」的長時間等待，不能佔著
# download_pool 的 worker slot 乾等，改成登記進 pending_downloads 由 `_run_loop` 到點
# 重新提交。`(重試次數, 間隔秒數)` 一段一段接。
_SITE_ERROR_RETRY_SCHEDULE = ((10, 180), (10, 300), (10, 600))
_SITE_ERROR_RETRY_TOTAL = sum(count for count, _interval in _SITE_ERROR_RETRY_SCHEDULE)


def _site_error_retry_interval(attempt: int) -> int | None:
    """第 `attempt`（0 起算）次重試要等幾秒。超過總次數回 `None`（＝放棄）。"""
    seen = 0
    for count, interval in _SITE_ERROR_RETRY_SCHEDULE:
        if attempt < seen + count:
            return interval
        seen += count
    return None


def _parse_iso_dt(value: "str | None") -> "datetime | None":
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None

_ERROR_CODE_BY_EXCEPTION_TYPE = {
    # 遊客／非 VIP 看廣告交握失敗——年齡限制等未知 error code 靠這個收樣本
    # （docs/requirements/guest_download.md）。放在 PlaylistError 之前，type() 精確比對。
    GuestHandshakeError: ErrorCode.GUEST_HANDSHAKE_FAILED,
    GamerApiError: ErrorCode.PLAYLIST_FETCH_FAILED,
    PlaylistError: ErrorCode.PLAYLIST_FETCH_FAILED,
    DeviceIdError: ErrorCode.PLAYLIST_FETCH_FAILED,
    SegmentDownloadError: ErrorCode.SEGMENT_DOWNLOAD_FAILED,
    FfmpegError: ErrorCode.FFMPEG_MUX_FAILED,
}

# 已知的動畫瘋 API 錯誤代碼 → 建議操作（使用者 2026-09-02）。不在表裡的代碼由
# _download_failure_advice() 依「錯誤自動回報」設定給通用建議。
_GAMER_ERROR_ADVICE = {
    1007: "請重新登入動畫瘋。",
    1015: "請登入動畫瘋，或開啟「允許未登入／非 VIP 下載」。",
}


def _is_transient_fetch_error(exc: BaseException) -> bool:
    """查集數／申請裝置 ID 時的暫時性網路／回應異常（連線斷、逾時、DNS、空回應…）。
    沿 `__cause__`／`__context__` 鏈往回找 curl_cffi 的請求例外或 JSON 解析失敗。"""
    import json as _json

    from curl_cffi.requests import exceptions as _curl_exc

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (_json.JSONDecodeError, _curl_exc.RequestException)):
            return True
        current = current.__cause__ or current.__context__
    return False


def _download_failure_advice(code, *, diagnostics_on: bool) -> str:
    known = _GAMER_ERROR_ADVICE.get(code)
    if known:
        return known
    if diagnostics_on:
        return "該項目尚未紀錄，已透過錯誤自動回報回傳該項錯誤。"
    return "該項目尚未紀錄，請開啟自動回報來回傳錯誤項目。"

logger = logging.getLogger(__name__)

_DEFAULT_CHECK_INTERVAL_MINUTES = 30
_DEFAULT_DOWNLOAD_DIR = str(Path.home() / "Downloads" / "BahaAD")
# 排程檢查時，查詢每個追蹤項目的番劇資訊（catalog API）之間的等待秒數——放慢對站方
# API 的請求節奏。使用者 2026-08-27 要求預設／下限 2 秒（設定頁 frontend_min 擋在 2）。
_DEFAULT_SN_QUERY_COOLDOWN_SECONDS = 2.0
# round 7 第 10 項：「下載完一集之後」的等待秒數（放慢對站方的單一集請求頻率——風控看
# 的是這個，不是片段頻率）。使用者定案預設／下限 10 秒。冷卻期間 download_pool 的 worker
# slot 仍被佔著，所以也順帶達成「一批並發下載完後才放下一批」的效果。
_DEFAULT_DOWNLOAD_COOLDOWN_SECONDS = 10

# 判斷「這一集是否已下載過」用的標記：檔名裡含 [{video_sn}]，不是整個檔名一字不差比對，
# 使用者事後手動調整檔名其他部份不會讓判斷失效（見需求規格文件「已下載判斷」一節）
_SN_TAG_RE = re.compile(r"\[(\d+)\]")

class DownloadDirMissing(Exception):
    """整集已在暫存區下載＋合併完成，要搬進下載目錄時發現下載目錄不存在（網路磁碟／
    外接裝置沒接）。round 7 第 11 項定案：不刪暫存、不判失敗——改記成 `pending_downloads`
    的 `awaiting_move` 狀態，等使用者改下載目錄或把裝置接回來後按「再試一次」。"""

    def __init__(self, download_dir: str) -> None:
        super().__init__(f"下載目錄不存在：{download_dir}")
        self.download_dir = download_dir


class DownloadTrigger(Enum):
    """`_maybe_download()` 的結果，給 `web/manual_download.py` 分辨「提交了」／
    「已下載過」／「已經在下載中」三種情況用——單純的 bool 表達不出這三種差異，
    使用者手動補抓時看到的訊息應該要能區分「略過的原因」，不是只有「有/沒有動作」。

    「使用者標記為已下載」（`skipped_episodes`，階段 4）刻意**不**在這個列舉裡——那個
    檢查放在 `check_and_download()` 的迴圈裡、不在 `_maybe_download()`，所以只擋自動
    排程、手動補抓（`trigger_manual_download()`）照樣能下載（使用者手動要的就給）。"""

    SUBMITTED = "submitted"
    ALREADY_DOWNLOADED = "already_downloaded"
    ALREADY_ACTIVE = "already_active"
    BLOCKED_BY_ACCESS_GATE = "blocked_by_access_gate"


class CatalogClientProtocol(Protocol):
    def get_latest_episode(self, video_sn: int) -> VideoInfo: ...
    def get_all_episodes(self, video_sn: int) -> list[VideoInfo]: ...
    def list_episodes(self, video_sn: int) -> tuple[str, list]: ...


@dataclass(frozen=True)
class NewEpisode:
    """`MainLoop.list_new_episodes()` 的一筆——「重新檢查排程更新」找到的、還沒下載的
    集數。刻意不是完整的 `VideoInfo`：那個要逐集 get_video()（慢），這裡只需要
    video_sn（下載用）＋集數標籤＋番劇標題（顯示用）。"""

    video_sn: int
    episode_label: str
    anime_title: str


class PlaylistClientProtocol(Protocol):
    def get_playlist(
        self, video_sn: int, *, stop_check=None, on_phase=None, refresh_device_id=True
    ): ...


def _already_downloaded(output_dir: Path, video_sn: int) -> bool:
    if not output_dir.exists():
        return False
    for path in output_dir.iterdir():
        if not path.is_file():
            continue
        match = _SN_TAG_RE.search(path.name)
        if match and int(match.group(1)) == video_sn:
            return True
    return False


def _downloaded_video_sns(directory: Path) -> set[int]:
    """掃一次目錄，回傳所有檔名帶 `[video_sn]` 標記的 video_sn。給要「一次判斷一整批
    集數」的呼叫端用——`_already_downloaded()` 適合單集查詢（可提早 return），這支避免
    每一集各自 `iterdir()` 一次同一個目錄。"""
    if not directory.exists():
        return set()
    return {
        int(match.group(1))
        for path in directory.iterdir()
        if path.is_file() and (match := _SN_TAG_RE.search(path.name))
    }


_CARRYOVER_GAP_DAYS = 120


def _is_special_video(video) -> bool:
    """放季別資料夾外的「電影／特別篇」：番劇內標示 `[特別篇]`，或這一集在站方集數清單裡
    不屬於本篇（key 不是 `"0"`）。本篇的 13.5 之類小數點集數是正常集數（使用者 2026-10-06）。"""
    if getattr(video, "is_special_episode", False):
        return True
    for ep in getattr(video, "episodes", ()) or ():
        if ep.video_sn == video.video_sn:
            return getattr(ep, "category", "0") != "0"
    return False


def _episode_float(value) -> float | None:
    try:
        return float(str(value).strip())
    except ValueError:
        return None


def _aired_before(video, cutoff: date) -> bool:
    """這一集的上架日早於 `cutoff`（解析不出上架日就當不早於、照常處理）。"""
    aired = _parse_air_date(getattr(video, "up_time", "") or "")
    return aired is not None and aired < cutoff


_FRESH_EPISODE_HOURS = 24


def _latest_is_fresh(videos, now: datetime) -> bool:
    """集數最大的那一集上架時間是否在 `_FRESH_EPISODE_HOURS` 小時內；解析不出來回 True。"""
    if not videos:
        return True
    latest = max(videos, key=lambda v: getattr(v, "episode_index", 0))
    raw = (getattr(latest, "up_time", "") or "").strip()
    try:
        aired = datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        parsed = _parse_air_date(raw)
        if parsed is None:
            return True
        aired = datetime(parsed.year, parsed.month, parsed.day, 23, 59)
    return now - aired <= timedelta(hours=_FRESH_EPISODE_HOURS)


def _season_start_gap_days(video) -> int | None:
    """這一集上架日距離番劇首播日的天數；任一邊解析不出來回 None。"""
    start = _parse_date(video.season_start or "")
    aired = _parse_air_date(getattr(video, "up_time", "") or "")
    if start is None or aired is None:
        return None
    return (aired - start).days


def _parent_folder_path(folder: str) -> Path:
    """季別／分類父資料夾字串 → 可以 `download_dir / _parent_folder_path(...) / display_name`
    的 `Path`。先用 ASCII `/` 切段、每段各自全形化（`sanitize_filename_part` 會把 `/`
    翻成全形 `／`，所以一定要先切）。擋掉 `.`／`..` 的路徑穿越。空字串 → `Path()`（no-op）。"""
    path = Path()
    for segment in str(folder or "").split("/"):
        clean = _sanitize_filename_part(segment).strip()
        if clean and clean not in (".", ".."):
            path = path / clean
    return path


class MainLoop:
    def __init__(
        self,
        schedule_store: ScheduleListStore,
        settings: SettingsStore,
        registry: DownloadRegistry,
        catalog: CatalogClientProtocol,
        playlist: PlaylistClientProtocol,
        segment_downloader: SegmentDownloader,
        ffmpeg_runner: FfmpegRunner,
        danmu_session,
        download_pool: DownloadPool,
        manual_task_store: ManualTaskStore | None = None,
        diagnostics: DiagnosticsReporter | None = None,
        notify_store: NotifyStore | None = None,
        gossip_store: GossipStore | None = None,
        skipped_episode_store: SkippedEpisodeStore | None = None,
        anime_cache: AnimeCacheStore | None = None,
        staging_root: Path | None = None,
        downloaded_store: "DownloadedEpisodeStore | None" = None,
        pending_store: PendingDownloadStore | None = None,
        on_gamer_activity: "Callable[[], None] | None" = None,
        stats_collector=None,
        subscriber_notifier=None,
    ) -> None:
        self._schedule_store = schedule_store
        self._settings = settings
        self._registry = registry
        self._catalog = catalog
        self._playlist = playlist
        self._segment_downloader = segment_downloader
        self._ffmpeg_runner = ffmpeg_runner
        self._danmu_session = danmu_session
        self._download_pool = download_pool
        self._manual_task_store = manual_task_store
        self._diagnostics = diagnostics
        self._notify_store = notify_store
        self._gossip_store = gossip_store
        self._skipped_episode_store = skipped_episode_store
        self._anime_cache = anime_cache
        # 訂閱時間監視（使用者 2026-10-18）：隨時核對訂閱的更新時間與網站實際上架時間，不一致就校正
        from bahaad.scheduler.slot_watch import SlotWatcher

        self._slot_watcher = SlotWatcher(settings, schedule_store, weekly_slot_for=self._weekly_slot_for)
        self._staging_root = Path(staging_root) if staging_root is not None else None
        self._downloaded_store = downloaded_store
        self._pending_store = pending_store
        # 即時匿名使用統計（可選依賴，使用者 2026-09-08）——下載成功時 +1 總下載次數
        self._stats_collector = stats_collector
        # 訂閱者 Discord/Telegram 通知（可選依賴，見「真正的推播發送」筆記）——
        # 下載成功時，除了既有的擁有者通知，也順便通知追蹤這部番劇的訂閱者
        self._subscriber_notifier = subscriber_notifier
        # 每次跟動畫瘋互動（排程檢查／手動下載／重新檢查）順便叫 gossip_watcher 查一次公告
        # ——使用者 2026-09-04：只靠 gossip 自己的週期輪詢不夠即時。gossip 端有節流。
        self._on_gamer_activity = on_gamer_activity or (lambda: None)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        # 更改下載目錄時自動遷移既有檔案（規格見
        # docs/requirements/download_dir_migration.md）——`_downloaded_store`／
        # `_settings`／`_registry` 都已經是這個類別本來就有的依賴，不需要另外注入，
        # 比照 `_downloaded_store` 本身「沒帶就整組功能是 no-op」的可選依賴慣例。
        self._download_dir_migration = (
            DownloadDirMigration(downloaded_store, settings, registry)
            if downloaded_store is not None
            else None
        )

    def _poke_gamer_activity(self) -> None:
        try:
            self._on_gamer_activity()
        except Exception:  # noqa: BLE001 - 這只是「順便」，絕不能影響下載
            logger.debug("on_gamer_activity 回呼發生例外", exc_info=True)

    def check_and_download(
        self, entry: ScheduleEntry, *, force_all_episodes: bool = False, min_air_date: date | None = None
    ) -> int:
        """檢查這個追蹤項目、把該下載的集數提交進 download_pool，回傳「這次新提交下載」
        的集數（不含本來就下載過的，也不含已經在下載中的）——`scheduler/custom_schedule.py`
        處理監視公告的覆蓋排程重試視窗時，用這個數字判斷「等的那一集上架了沒」。

        `force_all_episodes`：不管追蹤項目自己設定的 `mode`，一律抓整季所有集數——監視
        公告「同時更新」（一次要等 ≥2 集）的覆蓋排程需要，`mode=latest` 一次只看得到
        最新一集會漏掉。

        監視公告的「本週暫停／下架」覆蓋（`gossip_store.is_skipped()`）在這裡擋下——
        `check_and_download()` 是 `main_loop.run_once()` 跟 `custom_schedule.py` 共用的
        自動下載入口，擋在這裡兩邊都涵蓋；手動補抓（`trigger_manual_download()`）走的是
        另一條路，不受這個覆蓋影響（使用者手動要的就給）。"""
        self._poke_gamer_activity()  # 跟動畫瘋互動了 → 順便查一次公告

        if self._gossip_store is not None and self._gossip_store.is_skipped(
            entry.sn, datetime.now().date().isoformat()
        ):
            logger.info("sn=%s 本週有監視公告的暫停/下架覆蓋，這次跳過檢查", entry.sn)
            return 0

        try:
            videos = self._fetch_videos(entry, force_all_episodes=force_all_episodes)
        except (WatchingPermissionDenied, ParentPasswordRequired) as exc:
            logger.warning("%s 這次檢查跳過：%s", self._entry_label(entry), exc)
            return 0
        except Exception as exc:  # noqa: BLE001
            # 網路不穩／回應異常（空 body、逾時、斷線）→ 這次當「還沒有新集數」處理：
            # 回 0 讓呼叫端開複查時窗、之後自動重試，不當硬失敗、不送未預期例外診斷
            # （使用者 2026-09-05）。真的是程式 bug 的例外照樣往外丟。
            if _is_transient_fetch_error(exc):
                logger.warning(
                    "%s 查詢新集數時網路／回應異常，這次跳過（會自動複查）：%s",
                    self._entry_label(entry), exc,
                )
                return 0
            raise

        if min_air_date is not None:
            # 跟舊季度共用同一個番劇頁的接續新番（鑽石王牌 第五季、夜櫻家大作戰 第二季這類）：
            # 整頁集數裡上架日早於這個日期的是舊季度，不能被「抓整季」一起下載（使用者 2026-10-09）
            videos = [v for v in videos if not _aired_before(v, min_air_date)]

        # 記下最新一集的實際上架時間，跟訂閱時間／網站週表核對（不一致就自動校正，見 slot_watch.py）。
        # 放在複查／下載之前——這次的檢查本身就是最好的觀察機會；任何例外都不影響下載。
        self._slot_watcher.observe(entry, videos, self._entry_label(entry))

        cooldown = self._settings.get("sn_query_cooldown_seconds", _DEFAULT_SN_QUERY_COOLDOWN_SECONDS)
        if cooldown > 0:
            time.sleep(cooldown)

        if not force_all_episodes:
            # force_all_episodes＝公告「同時更新」補抓 / 新番快訊集數捕齊——那正是要
            # 回頭抓好幾集，不能在這裡把它們標成「已下載」
            self._backfill_backlog_if_untouched(entry, videos)

        submitted = 0
        for video in videos:
            # 使用者在「重新檢查排程更新」把這一集標記為已下載（階段 4）——自動排程不
            # 再排入。擋在這裡（不在 _maybe_download），所以 trigger_manual_download()
            # 的手動補抓不受影響。
            if (
                self._skipped_episode_store is not None
                and self._skipped_episode_store.is_skipped(video.video_sn)
            ):
                continue
            display_name = _sanitize_filename_part(entry.rename or video.anime_title)
            parent_folder = self._season_folder_for(video, entry)
            if (
                self._maybe_download(video, display_name, parent_folder, automatic=True)
                is DownloadTrigger.SUBMITTED
            ):
                submitted += 1

        # 站上的集數比番劇頁快取多 → 快取作廢（不管這次有沒有提交下載）。使用者 2026-10-12：魔女第 2 集
        # 上架了，但那集沒被提交下載（被誤標），番劇頁一直停在只有第 1 集——原本只有「提交了下載」才會
        # 作廢快取。背景預抓看到作廢的快取會優先補。
        self._invalidate_detail_if_site_has_more(entry, videos)

        # 觸發 2（見 docs/requirements/anime_cache.md）：排程時段偵測到新集數 → 這部的
        # detail 快取作廢（下次造訪重爬）＋就地把首頁那張卡片的集數文字更新。背景不做
        # HTML 爬取，只動快取。
        if submitted and self._anime_cache is not None and videos:
            try:
                latest = max(videos, key=lambda v: v.episode_index).episode_number
                self._anime_cache.invalidate_detail(entry.sn)
                self._anime_cache.patch_home_card(entry.sn, episode_text=f"第{latest}集")
            except Exception:
                logger.debug("%s 更新番劇快取失敗（不影響下載）", self._entry_label(entry), exc_info=True)

        # 新集數上架 → 更新 episode_group（訂閱鈴鐺靠它把「週期表最新一集的 sn」對回
        # 訂閱項目的 sn；detail 已作廢但 group 不會自動跟上，這裡順手補，使用者 2026-09-05
        # 回報週期表把更新中的收藏番劇顯示成未訂閱）。
        if self._anime_cache is not None:
            for video in videos:
                members = {ep.video_sn for ep in getattr(video, "episodes", ()) or ()} | {video.video_sn}
                if members and video.anime_title:
                    try:
                        self._anime_cache.record_episode_group(members, video.anime_title)
                    except Exception:  # noqa: BLE001
                        logger.debug("更新 episode_group 失敗（不影響下載）", exc_info=True)

        return submitted

    def list_new_episodes(self, entry: ScheduleEntry) -> list[NewEpisode]:
        """「只檢查、不下載」——給「重新檢查排程更新」用（見 web_redesign_round2.md
        階段 4）。回傳這個追蹤項目目前有哪幾集是「還沒下載完成、沒在下載中、也沒被
        使用者標記為已下載」的。

        完全不碰 `download_pool`／`registry`，純查詢；而且用 `catalog.list_episodes()`
        （只打一次 API）粗篩，不逐集 get_video()——「重新檢查」大部分時候要掃十幾二十
        部收藏、每部十幾集，逐集查會慢到不能用。不管追蹤項目自己的 `mode`，一律看整季
        所有集數（「重新檢查」＝有沒有漏掉的，只看最新一集會漏）。"""
        self._poke_gamer_activity()  # 跟動畫瘋互動了 → 順便查一次公告
        try:
            anime_title, summaries = self._catalog.list_episodes(entry.sn)
        except (WatchingPermissionDenied, ParentPasswordRequired) as exc:
            logger.warning("sn=%s 重新檢查跳過（無觀看權限）：%s", entry.sn, exc)
            return []

        display_name = _sanitize_filename_part(entry.rename or anime_title)
        # 這裡只有 EpisodeSummary（沒有 season_start），拿不到自動季別——只吃手動「分類」
        # 覆寫。反正這個 output_dir 只餵無 DB 的 `_is_downloaded` fallback（正式有 DB 時
        # 是用 video_sn 查、跟路徑無關）。
        output_dir = self._download_dir() / _parent_folder_path(entry.tag or "") / display_name
        result: list[NewEpisode] = []
        for ep in summaries:
            if self._is_downloaded(ep.video_sn, output_dir) or self._was_downloaded(ep.video_sn):
                continue  # 曾經下載過（含檔案被使用者搬走／刪掉的）不算「漏掉」
            if self._registry.is_active(ep.video_sn):
                continue
            if (
                self._skipped_episode_store is not None
                and self._skipped_episode_store.is_skipped(ep.video_sn)
            ):
                continue
            result.append(
                NewEpisode(video_sn=ep.video_sn, episode_label=str(ep.episode), anime_title=anime_title)
            )
        return result

    def reserve_manual_downloads(
        self, video_sns: list[int], display_name: str | None
    ) -> set[int]:
        """集數選取器按下載的當下，**不打網路**先把「還沒下載過、也不在下載中」的集數
        全部登記進 registry——下載列表的「進行中」和集數格子的「下載中」立刻出現，不用
        等每一集逐一 `get_video()`（一集一次網路請求）掃完才看得到（使用者 2026-10-05）。
        回傳實際登記到的 sn；呼叫端接著對每一集呼叫
        `trigger_manual_download(sn, rename, reserved=True)`，沒送出（已下載／出錯）的
        要自己 `release_reservation()`。"""
        if self._settings.get("_access_gate_blocked"):
            return set()
        name = _sanitize_filename_part(display_name) if display_name else None
        reserved: set[int] = set()
        for sn in video_sns:
            if self._downloaded_store is not None and self._downloaded_store.is_downloaded(sn):
                continue
            if self._registry.try_start(sn, display_name=name):
                reserved.add(sn)
        return reserved

    def release_reservation(self, video_sn: int) -> None:
        """`reserve_manual_downloads()` 登記的集數最後沒送出（已下載過、查不到、出錯）
        → 從 registry 拿掉，不留「下載中」的空殼。"""
        self._registry.cancel(video_sn)

    def trigger_manual_download(
        self, video_sn: int, rename: str | None = None, *, reserved: bool = False
    ) -> DownloadTrigger:
        """直接抓指定的 video_sn，不經過 mode="all"/"latest" 的判斷——給
        web/manual_download.py 的手動補抓、以及程式啟動時接續未完成的手動任務用。

        季別資料夾：追蹤中的番劇（有排程項目）→ 依項目的「分類」或自動季別；沒追蹤的
        （手動下載陌生番劇）→ 沒有排程項目、`_season_folder_for` 收 `None` → 純自動，
        算不出就 `""`（維持 `下載目錄/番劇名/`，使用者定案）。

        `reserved=True`：呼叫端已用 `reserve_manual_downloads()` 先登記進 registry，
        這裡不再 `try_start()`，直接把已登記的 sn 交給下載池。"""
        self._poke_gamer_activity()  # 跟動畫瘋互動了 → 順便查一次公告
        video = self._catalog.get_video(video_sn)
        entry = self._entry_for_video(video)
        # 手動下載某一集時，如果這部番劇已經在訂閱清單裡設過「更名」，沿用它——不然
        # 資料夾／檔案會用原始番劇標題（使用者 2026-09-04：手動下載沒查更名）。呼叫端
        # （手動下載表單）自己有填 rename 就以表單為準。
        effective_rename = rename or (entry.rename if entry is not None else None)
        display_name = _sanitize_filename_part(effective_rename or video.anime_title)
        parent_folder = self._season_folder_for(video, entry)
        return self._maybe_download(video, display_name, parent_folder, reserved=reserved)

    def _entry_for_video(self, video: VideoInfo) -> "ScheduleEntry | None":
        """把一集 `video` 對到它所屬番劇的訂閱項目。排程項目的 `sn` 是「訂閱當下的某一集
        video_sn」，通常不等於現在這一集——先看精確命中，再看這集的整季集數集合裡有沒有
        哪個排程項目的 sn（＝同一部番劇）。`video.episodes` 是 `get_video()` 已經帶回來的
        集數清單，不用再打網路。"""
        entries = self._schedule_store.get_entries()
        hit = entries.get(video.video_sn)
        if hit is not None:
            return hit
        episode_sns = {ep.video_sn for ep in getattr(video, "episodes", ()) or ()}
        for sn, entry in entries.items():
            if sn in episode_sns:
                return entry
        return None

    def _weekly_slot_for(self, members: set[int]):
        """網站首頁週表（快取，不打網路）上這部番劇目前的時段 `(星期 1=週一…7=週日, 時, 分)`；
        `members`＝這部番劇所有集數的 video_sn（週表連的是當週最新一集，要靠集數集合對起來）。
        快取沒有或找不到回 None。"""
        if self._anime_cache is None:
            return None
        cached = self._anime_cache.get_home()
        if cached is None:
            return None
        for weekday, weekly in enumerate(cached[1], start=1):
            for item in weekly.entries:
                if item.video_sn in members:
                    try:
                        hour, minute = (int(x) for x in item.time_text.split(":"))
                    except ValueError:
                        return None
                    return weekday, hour, minute
        return None

    def _was_downloaded(self, video_sn: int) -> bool:
        """自動流程用：曾經下載過（有紀錄）就不再自動重抓，即使檔案已被使用者搬走／刪掉。
        沒有 DownloadedEpisodeStore（舊測試路徑）時沒有「曾經」的概念，一律 False。"""
        return self._downloaded_store is not None and self._downloaded_store.was_downloaded(video_sn)

    def _is_downloaded(self, video_sn: int, output_dir: Path) -> bool:
        """有 DownloadedEpisodeStore（round 6 第 11 項起）就查 DB＋確認檔案還在；
        沒有（舊測試路徑）退回掃檔名 `[video_sn]`。"""
        if self._downloaded_store is not None:
            return self._downloaded_store.is_downloaded(video_sn)
        return _already_downloaded(output_dir, video_sn)

    def downloaded_episode_sns(self, anime_title: str) -> set[int]:
        """給 `web/browse.py` 的集數選取器判斷「這一集是不是已經下載過」用。
        有 DB 表就用 `anime_title` 欄位查（跟路徑結構無關——季別資料夾多一層也沒差）；
        沒有退回掃檔名。"""
        if self._downloaded_store is not None:
            return self._downloaded_store.downloaded_video_sns_for_title(anime_title)
        return _downloaded_video_sns(self._download_dir() / _sanitize_filename_part(anime_title))

    def downloaded_episode_path(self, video_sn: int) -> str | None:
        """已下載且檔案還在的話回傳本地 .mp4 路徑（瀏覽器內建播放器用，使用者 2026-09-04）。"""
        if self._downloaded_store is None:
            return None
        return self._downloaded_store.playable_path(video_sn)

    def downloaded_episode_anime_title(self, video_sn: int) -> str | None:
        """這一集屬於的番劇原始標題（公開模式白名單過濾播放請求用）。"""
        if self._downloaded_store is None:
            return None
        return self._downloaded_store.anime_title_for_episode(video_sn)

    def removed_episode_sns(self, anime_title: str) -> set[int]:
        """集數選取器的「已移除」紫框用（round 7 第 7 項）——曾下載過、但檔案已被
        使用者刪掉的集數。只有 DB 表路徑支援（舊掃檔名路徑無法分辨）。"""
        if self._downloaded_store is None:
            return set()
        return self._downloaded_store.removed_video_sns_for_title(anime_title)

    def removed_download_history(self) -> list[dict]:
        """「資料庫整頓」的「刪除歷史」區塊（round 7 第 7 項）。"""
        if self._downloaded_store is None:
            return []
        return self._downloaded_store.list_removed()

    def clear_removed_download_history(self, video_sn: int | None = None) -> int:
        """硬刪「已移除」的已下載紀錄——使用者在「資料庫整頓」手動清。"""
        if self._downloaded_store is None:
            return 0
        return self._downloaded_store.clear_removed(video_sn)

    # ------------------------------------------------------------------
    # 更改下載目錄時自動遷移既有檔案（docs/requirements/download_dir_migration.md）
    # ------------------------------------------------------------------

    def migration_preview(self, old_dir: str, new_dir: str) -> MigrationPreview | None:
        """設定頁存檔前的確認視窗用：有幾筆、大約多少容量需要搬。"""
        if self._download_dir_migration is None:
            return None
        return self._download_dir_migration.preview(old_dir, new_dir)

    def start_migration(self, old_dir: str, new_dir: str) -> bool:
        """使用者在確認視窗按下確認才呼叫。已經有一輪在跑會回傳 `False`（規格：不接受
        疊加/排隊）。"""
        if self._download_dir_migration is None:
            return False
        return self._download_dir_migration.start(old_dir, new_dir)

    def migration_status(self) -> MigrationStatus | None:
        """遷移進度輪詢用。"""
        if self._download_dir_migration is None:
            return None
        return self._download_dir_migration.status()

    def resume_pending_migration(self) -> bool:
        """程式啟動時呼叫一次：上次沒跑完的遷移（程式中途被關掉）接著跑。"""
        if self._download_dir_migration is None:
            return False
        return self._download_dir_migration.resume_if_pending()

    def stop_migration_thread(self) -> None:
        """程式關閉時呼叫，讓遷移背景執行緒盡快結束當前這一輪迴圈（不中斷正在進行的
        單筆複製）。"""
        if self._download_dir_migration is not None:
            self._download_dir_migration.stop()

    def downloaded_anime_summaries(self) -> list[dict]:
        """下載列表頁「已下載的番劇」用——有 DB 表就直接回聚合結果（封面用正確的
        anime sn、完成即時可見）；沒有退回掃 `download_dir` 子資料夾＋檔名標記。"""
        if self._downloaded_store is not None:
            return self._downloaded_store.list_by_anime()
        # 無 DB 的退路（只剩舊測試會走到）：假設下載目錄底下第一層就是番劇資料夾——
        # 季別資料夾功能開啟後這個假設不成立（第一層變成季別），正式路徑一律有 store。
        download_dir = self._download_dir()
        if not download_dir.exists():
            return []
        out = []
        for folder in sorted(download_dir.iterdir()):
            if not folder.is_dir():
                continue
            sns = _downloaded_video_sns(folder)
            if sns:
                out.append(
                    {
                        "anime_sn": None,
                        "title": folder.name,
                        "cover_url": "",
                        "sample_video_sn": min(sns),
                        "episode_count": len(sns),
                        "latest_at": "",
                    }
                )
        return out

    def _fetch_videos(self, entry: ScheduleEntry, *, force_all_episodes: bool = False) -> list[VideoInfo]:
        if entry.mode == "all" or force_all_episodes:
            return self._catalog.get_all_episodes(entry.sn)
        latest = self._catalog.get_latest_episode(entry.sn)
        return [latest, *self._unreleased_gap_episodes(entry, latest)]

    def _unreleased_gap_episodes(self, entry: ScheduleEntry, latest: VideoInfo) -> list[VideoInfo]:
        """分批上架的番劇（使用者 2026-10-28：赤河戀影 1-7、16 先出，8-15、17 後出）只看「集數最大
        的一集」會漏掉後出那批裡集數比較小的 8-15。站方每集的 video_sn 是上架時配的，後出的那批
        sn 一定比先前已處理（已下載／已標記）的集數都大——所以「sn 比本季已處理的最大 sn 還大、
        還沒處理過」的本篇集數，就是這次新出的、該一起抓。

        舊集數（sn 較小）不會被補抓，所以不會因為使用者刪掉／略過舊集而一口氣下載整季；
        整季都還沒處理過（新訂閱、首次檢查）時沒有基準，回空串列，交給 `_backfill_backlog_if_untouched`。"""
        store = self._skipped_episode_store
        main = [
            ep for ep in (getattr(latest, "episodes", ()) or ())
            if getattr(ep, "category", "0") == "0" and str(getattr(ep, "episode", "")).strip().isdigit()
        ]

        def handled(ep: object) -> bool:
            sn = ep.video_sn
            return bool(store is not None and store.is_skipped(sn)) or self._was_downloaded(sn)

        handled_sns = [ep.video_sn for ep in main if ep.video_sn != latest.video_sn and handled(ep)]
        if not handled_sns:
            return []
        baseline = max(handled_sns)
        extra: list[VideoInfo] = []
        for ep in sorted(main, key=lambda e: e.video_sn):
            if ep.video_sn <= baseline or ep.video_sn == latest.video_sn or handled(ep):
                continue
            try:
                extra.append(self._catalog.get_video(ep.video_sn))
            except (WatchingPermissionDenied, ParentPasswordRequired):
                continue
        return extra

    def _season_folder_for(self, video: VideoInfo, entry: "ScheduleEntry | None") -> str:
        """這一集要放進哪個季別／分類父資料夾（相對於下載目錄）。回傳 `""` ＝直接放
        `下載目錄/番劇名/`。

        1. 排程項目的「分類」（`entry.tag`）有設 → 逐字用（可含 `/` 做多層），使用者
           手動覆寫最大，涵蓋跨季／提前更新／任何個人偏好。
        2. 否則「自動歸類至每季」開著 → 依 `video.season_start` 算季別（見
           `scheduler/seasons.py`；`total_episode <= 1` 的獨立特別篇／電影回 `""`）。
        3. 都沒有 → `""`。

        `total_episode <= 1` 這個「電影／特別篇」例外本來是給真的只有一集的作品設計
        的，但動畫瘋每一季會開一個新的 anime_sn，剛首播只有第一集時，這一季自己的
        `totalEpisode` 也會回 1——跟真正的電影長得一模一樣，會被誤判成沒有季別（使用者
        2026-09-29 回報：轉生貴族第三季第 25 集首播，下載沒有進季別資料夾）。追蹤中且
        已經有固定星期播出時段的番劇（`entry.schedule_weekday` 有值）確定不是電影，
        跳過這個例外判斷；沒有排程項目（手動下載陌生番劇）或還沒排定固定時段時，維持
        原本用 `total_episode` 判斷的行為，沒有更好的訊號可以用。
        """
        if entry is not None and entry.tag:
            return entry.tag
        if not self._settings.get("auto_season_folder", DEFAULT_AUTO_SEASON_FOLDER):
            return ""
        # 特別篇（含 13.5 這種小數點集數）放季別資料夾外，也不拿來當「前面有沒有下載」的
        # 依據（使用者 2026-10-06）
        if _is_special_video(video):
            return ""
        known_recurring_series = entry is not None and entry.schedule_weekday is not None
        total_episode = None if known_recurring_series else video.total_episode
        include_year = bool(self._settings.get("auto_season_year_folder", DEFAULT_AUTO_SEASON_YEAR))
        has_earlier, earlier_parent = self._earlier_main_download_parent(video)
        up_time = getattr(video, "up_time", "") or ""
        # 前面的集數沒下載過（或「全部下載」時前面的集數還在排隊、尚未完成）也一樣：只有這一集
        # 距離首播超過 `_CARRYOVER_DAYS` 天才算接著舊番的新季度、改用自己的上架日分季別
        # （`season_folder` 內判斷）。不能直接拿上架日分季——一季後段的集數（例：第 12 話
        # 9 月底上架，加 14 天寬限就跨進十月）會被誤放進下一季（使用者 2026-12-28）。
        if has_earlier and earlier_parent and (_season_start_gap_days(video) or 0) < _CARRYOVER_GAP_DAYS:
            # 前面有下載、這一集也沒跨季：跟前面的集數放同一個資料夾（一部番不被拆開）
            return earlier_parent
        return season_folder(
            video.season_start,
            total_episode=total_episode,
            air_date=up_time,
            include_year=include_year,
        )

    def _earlier_main_download_parent(self, video: VideoInfo) -> tuple[bool, str]:
        """同一部番劇「集數比這一集小的本篇」有沒有下載過；有的話回傳最近那一集所在的季別／
        分類父資料夾（相對下載目錄，沒有父資料夾＝`""`）。特別篇不算。"""
        if self._downloaded_store is None:
            return False, ""
        current = _episode_float(video.episode_number)
        if current is None:
            return False, ""
        earlier = []
        for ep in getattr(video, "episodes", ()) or ():
            number = _episode_float(ep.episode)
            if getattr(ep, "category", "0") == "0" and number is not None and number < current:
                earlier.append((number, ep.video_sn))
        for _number, sn in sorted(earlier, reverse=True):
            path = self._downloaded_store.playable_path(sn)
            if path:
                try:
                    rel = Path(path).relative_to(self._download_dir())
                except ValueError:
                    return True, ""
                return True, "/".join(rel.parts[:-2])
        return False, ""

    def _maybe_download(
        self,
        video: VideoInfo,
        display_name: str,
        parent_folder: str = "",
        *,
        reserved: bool = False,
        automatic: bool = False,
    ) -> DownloadTrigger:
        """不依賴 ScheduleEntry 的核心觸發邏輯：已下載判斷 → registry.try_start() →
        提交進 download_pool。check_and_download()／trigger_manual_download() 都只
        呼叫這個方法，「要不要下載」只在這裡判斷一次。

        `parent_folder`：季別／分類父資料夾字串（見 `_season_folder_for`），空字串＝
        直接放下載目錄底下。

        `automatic`：自動排程（`check_and_download()`）呼叫時為 True——**曾經下載過**的集數
        （有紀錄，即使檔案已被使用者搬走／刪掉）不再自動重抓，回 `ALREADY_DOWNLOADED`，讓呼叫端
        把這次當成「還沒有新集數」繼續複查。手動下載（`trigger_manual_download()`）維持
        「檔案不在就當沒下載過」，使用者要重下載隨時可以。

        access_gate/ 的同帳號多 IP 防護觸發時，`_access_gate_blocked` 為真——這裡是
        唯一的下載觸發入口，檢查放在這裡就同時涵蓋 check_and_download()（含
        custom_schedule.py，共用同一個 check_and_download()）／trigger_manual_
        download()／程式啟動時的 resume_manual_tasks() 三種來源，不用三個地方各自
        檢查一次，見 docs/requirements/access_gate.md「封鎖整個程式」定案。"""
        if self._settings.get("_access_gate_blocked"):
            return DownloadTrigger.BLOCKED_BY_ACCESS_GATE

        output_dir = self._download_dir() / _parent_folder_path(parent_folder) / display_name

        if self._is_downloaded(video.video_sn, output_dir):
            return DownloadTrigger.ALREADY_DOWNLOADED
        if automatic and self._was_downloaded(video.video_sn):
            logger.info(
                "%s 第 %s 集曾經下載過（檔案已不在原處），自動排程不重抓；要重下載請到集數選取器手動下載",
                display_name, getattr(video, "episode_number", "?"),
            )
            return DownloadTrigger.ALREADY_DOWNLOADED

        if reserved:
            if not self._registry.is_active(video.video_sn):
                # 預登記後被使用者中止了——不要又偷偷開始下載
                return DownloadTrigger.ALREADY_ACTIVE
        elif not self._registry.try_start(video.video_sn, display_name=display_name):
            return DownloadTrigger.ALREADY_ACTIVE

        # round 7 第 11 項：進行中的下載寫進 pending_downloads，程式異常關閉後
        # app_shell.resume_pending_downloads() 掃這張表重新提交（不做 segment 真續傳）。
        if self._pending_store is not None:
            self._pending_store.mark_downloading(
                video.video_sn,
                anime_sn=getattr(video, "anime_sn", None),
                anime_title=video.anime_title,
                display_name=display_name,
                parent_folder=parent_folder,
            )

        self._download_pool.submit(
            self._download_worker, video, display_name, output_dir, task_key=video.video_sn
        )
        return DownloadTrigger.SUBMITTED

    def _download_worker(self, video: VideoInfo, display_name: str, output_dir: Path) -> None:
        """在 download_pool 的 worker 執行緒裡跑：實際下載＋registry 收尾，
        搭配 max_concurrent_downloads 讓多部作品可以真的同時下載。兩個既有 except
        分支各自補一次診斷回報（Phase 7，`diagnostics` 可選依賴，`None` 時完全不
        影響原本行為），見 docs/requirements/diagnostics.md「誰呼叫 report()」。
        成功/失敗都各補一次 `notify/` 通知（Phase 8，`notify_store` 同樣可選依賴），
        見 docs/requirements/notify.md「通知類別」一節。"""
        started_at = time.monotonic()
        final_path: Path | None = None
        media = MediaInfo()
        finished_at = datetime.now()
        # 整集重試：下載失敗（非中斷、非未預期例外）自動重跑幾次才放棄（round 6 第 9 項）
        attempts = 1 + max(0, int(self._settings.get("episode_retry_count", 1)))
        try:
            last_exc: Exception | None = None
            for attempt in range(attempts):
                try:
                    final_path, media, finished_at = self._download_one(video, display_name, output_dir)
                    last_exc = None
                    break
                except _RETRYABLE_DOWNLOAD_ERRORS as exc:
                    last_exc = exc
                    if attempt + 1 < attempts and not self._download_pool.stop_event.is_set():
                        logger.warning(
                            "%s",
                            self._format_download_failure(
                                display_name, video, exc, attempt + 1, attempts
                            ),
                        )
                        self._wait_before_retry(video.video_sn, attempt)
            if last_exc is not None:
                raise last_exc
        except DownloadDirMissing as exc:
            # 整集下載好了、只差搬進下載目錄，但下載目錄不在。不判失敗——_download_one
            # 已把 pending 列改成 awaiting_move、保留暫存。UI 會出現「再試一次／改下載目錄」。
            logger.warning("%s 待搬移：%s", self._video_label(video, display_name), exc)
            self._registry.cancel(video.video_sn)
        except (DownloadInterrupted, GuestAccessInterrupted) as exc:
            label = self._video_label(video, display_name)
            if self._download_pool.stop_event.is_set():
                # 程式關閉中——不是失敗，pending 列留著讓重啟後續傳整集
                logger.info("%s 下載中斷（程式關閉中）：%s", label, exc)
                self._registry.finish(video.video_sn, success=False, error="已取消")
            else:
                # 使用者按了「中止」——移除 pending（不再下載）、不留失敗紀錄。暫存由
                # _download_one 的 finally 清掉。
                logger.info("%s 使用者中止下載", label)
                self._registry.cancel(video.video_sn)
                if self._pending_store is not None:
                    self._pending_store.remove(video.video_sn)
        except LoginLostQualityHold as exc:
            # 使用者設定「1080P 登入失效時不下載低畫質」：留在下載列表的失敗項目，等重新登入後
            # 手動重試。不是程式錯誤，不送診斷。
            logger.warning("%s %s", self._video_label(video, display_name), exc)
            self._registry.finish(video.video_sn, success=False, error=str(exc))
            self._persist_download_failure(video, display_name, str(exc))
            self._notify_download_failure(video, display_name, str(exc))
        except _RETRYABLE_DOWNLOAD_ERRORS as exc:
            logger.warning(
                "%s",
                self._format_download_failure(display_name, video, exc, attempts, attempts),
            )
            if isinstance(exc, GamerServerError) and self._schedule_site_error_retry(
                video, display_name
            ):
                # 已排進延長重試排程（動畫瘋 503 等站方暫時性錯誤）——registry 訊息在
                # 裡面設好了，不當「硬失敗」送診斷／通知，也不寫 stage='failed'。
                pass
            else:
                self._registry.finish(video.video_sn, success=False, error=str(exc))
                self._persist_download_failure(video, display_name, str(exc))
                self._note_gamer_login_stale_if_needed(exc)
                self._report_download_failure(exc, started_at)
                self._notify_download_failure(video, display_name, str(exc))
        except Exception as exc:
            # 連線逾時／斷線這類網路暫時性錯誤（curl_cffi 的 RequestException）：站方或網路一時不通，
            # 跟 503 同樣排進延長重試，不當未預期例外直接判失敗（使用者 2026-11-01：站方一陣子連不上，
            # 鑽石王牌 第四季第 17 集卡成失敗、要手動重下）。
            if _is_transient_fetch_error(exc) and self._schedule_site_error_retry(video, display_name):
                logger.warning("%s 下載時網路逾時／連線異常：%s", self._video_label(video, display_name), exc)
                return
            logger.exception("%s 下載時發生未預期的例外", self._video_label(video, display_name))
            self._registry.finish(video.video_sn, success=False, error="未預期的例外，詳見日誌")
            self._persist_download_failure(video, display_name, "未預期的例外，詳見日誌")
            self._report_download_failure(exc, started_at, unexpected=True)
            self._notify_download_failure(video, display_name, "未預期的例外，詳見日誌")
        else:
            self._registry.finish(video.video_sn, success=True)
            # pending 列已在 _download_one 搬檔成功後移除（「下載完成」＝資料夾進下載目錄）
            if self._downloaded_store is not None and final_path is not None:
                self._downloaded_store.record(
                    video_sn=video.video_sn,
                    anime_sn=getattr(video, "anime_sn", None),
                    anime_title=video.anime_title,
                    file_path=str(final_path),
                    display_name=display_name,
                )
            if final_path is not None:
                self._notify_download_success(
                    video, display_name, final_path, media, finished_at
                )
            if self._stats_collector is not None:
                try:
                    self._stats_collector.record_download()
                except Exception:  # noqa: BLE001 - 統計埋點不影響下載
                    logger.debug("stats: record_download 失敗", exc_info=True)
        finally:
            # 不管這次下載是不是手動觸發的都呼叫——remove_task() 對不存在的 sn
            # 就是刪除 0 筆，本來就是安全的空操作，不需要額外標記下載來源
            if self._manual_task_store is not None:
                self._manual_task_store.remove_task(video.video_sn)
            # 下載冷卻（round 7 第 10 項 + .0 改進.txt 第 12 項）：這條「下載線」處理完一集
            # 之後、放行下一部之前必須等的秒數，放慢對站方的請求節奏、降低風控（code 1007）。
            # 使用者 2026-09-09 訂正：**不分結果**都冷卻——成功、下載失敗（含重試用盡）、
            # 使用者中止、待搬移，都已經對站方發過一輪請求；freeing 後立刻抓下一部下載才是
            # 1007 連環觸發的主因。只有「程式關閉中」(全域 stop_event) 不睡、要盡快收工。
            # worker slot 在睡眠期間仍被佔著，一批並發各自跑完各自冷卻、滾動放行下一部。
            # registry 記下到期時間，下載列表頁才能顯示「冷卻中，約 N 秒後開始下一部」。
            cooldown = self._settings.get("download_cooldown_seconds", _DEFAULT_DOWNLOAD_COOLDOWN_SECONDS)
            if cooldown > 0 and not self._download_pool.stop_event.is_set():
                self._registry.mark_cooldown(video.video_sn, cooldown)
                try:
                    self._download_pool.stop_event.wait(cooldown)
                finally:
                    self._registry.clear_cooldown(video.video_sn)

    def _wait_before_retry(self, video_sn: int, attempt: int) -> None:
        """整集重試之間留出間隔（見 `SETTINGS_KEY_RETRY_BACKOFF_SECONDS` 上面的說明）。
        用 `stop_event.wait()` 而不是 `time.sleep()`——程式關閉中不用乾等這幾秒（比照
        `_download_worker` 下載完成後的冷卻等待，同一種寫法）。"""
        base = float(
            self._settings.get(SETTINGS_KEY_RETRY_BACKOFF_SECONDS, _DEFAULT_RETRY_BACKOFF_SECONDS)
        )
        if base <= 0:
            return
        delay = base * (attempt + 1)
        logger.debug("video_sn=%s 重試前等待 %s 秒", video_sn, delay)
        self._download_pool.stop_event.wait(delay)

    def _format_download_failure(
        self, display_name: str, video: VideoInfo, exc: BaseException,
        attempt: int, total: int,
    ) -> str:
        """下載失敗的日誌訊息（使用者 2026-09-02）——不把整包原始錯誤 dict 印出來，
        `GamerApiError` 拆成「錯誤代碼／錯誤訊息／建議操作」三段。"""
        ep_label = self._notify_episode_label(video)
        head = f"{display_name} {ep_label} 下載失敗（第 {attempt}/{total} 次）"
        if isinstance(exc, GamerApiError):
            diag_on = bool(self._settings.get("diagnostics_enabled", True))
            advice = _download_failure_advice(exc.code, diagnostics_on=diag_on)
            return (
                f"{head}，錯誤代碼：{exc.code}；"
                f"錯誤訊息：{exc.gamer_message}；建議操作：{advice}"
            )
        return f"{head}：{exc}"

    def _note_gamer_login_stale_if_needed(self, exc: BaseException) -> None:
        """下載重試（含換一組新 device_id）到底仍然 code 1007 ＝ 不是 device_id 過期，
        是動畫瘋登入態真的失效了——掛「需要重新登入」的網頁橫幅旗標（跟 cookie_warmup
        背景偵測到失效時同一個旗標／同一條橫幅，使用者 2026-09-02 回報 1007 沒提示）。"""
        if not (isinstance(exc, GamerApiError) and exc.code == 1007):
            return
        # 前綴底線＝執行期狀態；web/__init__.py 的 context processor 讀這個 key 掛橫幅，
        # GamerLoginCoordinator 登入成功時 reset 掉。
        if not self._settings.get("_gamer_login_stale"):
            self._settings.update(
                {"_gamer_login_stale": {"detected_at": datetime.now().isoformat(timespec="seconds")}}
            )

    def _schedule_site_error_retry(self, video: VideoInfo, display_name: str) -> bool:
        """動畫瘋站方暫時性錯誤（`GamerServerError`）→ 排進延長重試排程
        （`_SITE_ERROR_RETRY_SCHEDULE`）。還在排程內回 `True`（已登記，呼叫端不當硬
        失敗）；重試次數用完回 `False`（呼叫端走正常的「放棄、等使用者手動」流程）。
        使用者 2026-09-06。"""
        if self._pending_store is None:
            return False
        row = self._pending_store.get(video.video_sn)
        done = int(row["retry_attempt"]) if row else 0  # 已經自動重試過幾次
        interval = _site_error_retry_interval(done)     # 第 done 次（0 起算）等多久
        if interval is None:
            return False  # 30 次都試完了 → 放棄
        next_at = datetime.now() + timedelta(seconds=interval)
        mins = interval // 60
        label = self._video_label(video, display_name)
        msg = (
            f"動畫瘋暫時無法連線（站方維護中）——約 {mins} 分鐘後自動重試"
            f"（第 {done + 1}/{_SITE_ERROR_RETRY_TOTAL} 次）"
        )
        self._registry.finish(video.video_sn, success=False, error=msg)
        self._pending_store.mark_retry_pending(
            video.video_sn,
            error=msg,
            retry_attempt=done + 1,
            next_retry_at=next_at.isoformat(timespec="seconds"),
            anime_sn=getattr(video, "anime_sn", None),
            anime_title=video.anime_title,
            display_name=display_name,
            parent_folder=(row.get("parent_folder", "") if row else ""),
        )
        logger.info("%s %s", label, msg)
        return True

    def _fail_site_retry_permanently(self, row: dict, sn: int, msg: str) -> None:
        """把一筆延長重試列標成硬失敗、退出重試排程、發下載失敗通知。用在「再重試也
        沒用」的情況（無觀看權限、或重試次數／未預期錯誤用完）。"""
        name = row.get("display_name") or row.get("anime_title") or f"sn {sn}"
        self._pending_store.mark_failed(
            sn, error=msg,
            failure_count=self._registry.failure_count(sn) + 1,
            anime_sn=row.get("anime_sn"),
            anime_title=row.get("anime_title", ""),
            display_name=row.get("display_name", ""),
        )
        self._registry.finish(sn, success=False, error=msg)
        if self._notify_store is not None:
            send_notification(
                self._notify_store, self._settings, self._danmu_session,
                "download_failed", animation_name=name, episode="",
                fail_reason=msg,
                download_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )

    def _advance_site_retry(self, row: dict, sn: int, now: datetime, give_up_msg: str) -> None:
        """站方暫時性錯誤 or 未預期錯誤 → 把延長重試排程往後推一格；次數用完就照
        `give_up_msg` 放棄。**一定要更新 `next_retry_at`**——不然這一列會 past-due 卡在
        `list_retry_pending()` 裡，`_run_loop` 每輪都重打（緊迴圈狂打站方＋狂噴 log，
        使用者 2026-09-08 回報）。"""
        done = int(row.get("retry_attempt", 0))
        interval = _site_error_retry_interval(done)
        if interval is None:
            self._fail_site_retry_permanently(row, sn, give_up_msg)
            return
        mins = interval // 60
        msg = (
            f"動畫瘋暫時無法連線——約 {mins} 分鐘後自動重試"
            f"（第 {done + 1}/{_SITE_ERROR_RETRY_TOTAL} 次）"
        )
        self._pending_store.mark_retry_pending(
            sn, error=msg, retry_attempt=done + 1,
            next_retry_at=(now + timedelta(seconds=interval)).isoformat(timespec="seconds"),
            anime_sn=row.get("anime_sn"), anime_title=row.get("anime_title", ""),
            display_name=row.get("display_name", ""),
            parent_folder=row.get("parent_folder", ""),
        )
        self._registry.finish(sn, success=False, error=msg)

    def _process_site_error_retries(self) -> None:
        """`_run_loop` 每輪呼叫：把到期的 `retry_pending` 列重新提交下載。站方還是壞的話
        `trigger_manual_download` 會再拋 `GamerServerError` → `_download_worker` 或這裡
        接住、把 `retry_attempt` 往下推一格；推到底就標成 `failed`（放棄）。無觀看權限
        （VIP 限定／地區限制／家長密碼）則立刻終止重試——再打站方也不會變。"""
        if self._pending_store is None:
            return
        now = datetime.now()
        for row in self._pending_store.list_retry_pending():
            due = _parse_iso_dt(row.get("next_retry_at"))
            if due is not None and due > now:
                continue
            sn = row["video_sn"]
            try:
                trigger = self.trigger_manual_download(sn, row.get("display_name") or None)
                if trigger == DownloadTrigger.ALREADY_DOWNLOADED:
                    # 這一集其實已經下載好了（可能使用者手動補過）→ 收掉這個排程
                    self._pending_store.remove(sn)
                    self._registry.clear_failure(sn)
            except GamerLoginStale as exc:
                # 帶登入 cookie 還是拿不到權限、且 session 裡有登入身分 → 登入態失效。
                # 掛「動畫瘋登入態失效」橫幅、終止重試，訊息叫使用者重新登入（使用者
                # 2026-09-08：VIP 集數因 cookie 失效被當站方維護每 5 秒重試 30 次、
                # 狂噴例外 log；重新登入後就正常下載了）。
                name = row.get("display_name") or row.get("anime_title") or f"sn {sn}"
                if not self._settings.get("_gamer_login_stale"):
                    self._settings.update(
                        {"_gamer_login_stale": {"detected_at": datetime.now().isoformat(timespec="seconds")}}
                    )
                logger.info("《%s》延長重試終止（動畫瘋登入態失效）：%s", name, exc)
                self._fail_site_retry_permanently(
                    row, sn,
                    "動畫瘋登入態已失效——請到「設定 › 動畫瘋登入」重新登入後再手動重新下載。已停止自動重試。",
                )
            except (WatchingPermissionDenied, ParentPasswordRequired) as exc:
                # 站方沒壞、登入態也沒失效——這一集本來就沒有觀看權限。繼續重試沒有意義。
                msg = (
                    "沒有觀看權限——這一集可能是動畫瘋付費會員（VIP）限定、地區限制、"
                    "或需要家長密碼。已停止自動重試；若你的帳號有 VIP，請到「設定 › 動畫瘋登入」"
                    "重新登入後再手動重下。"
                )
                name = row.get("display_name") or row.get("anime_title") or f"sn {sn}"
                logger.info("《%s》延長重試終止（無觀看權限）：%s", name, exc)
                self._fail_site_retry_permanently(row, sn, msg)
            except _RETRYABLE_DOWNLOAD_ERRORS as exc:
                # 連 get_video 都失敗（站方還在維護）——把排程往下推一格。
                name = row.get("display_name") or row.get("anime_title") or f"sn {sn}"
                logger.warning("《%s》延長重試這一輪仍失敗：%s", name, exc)
                self._advance_site_retry(
                    row, sn, now,
                    "動畫瘋持續無法連線，已重試多次仍失敗——請稍後手動重新下載",
                )
            except Exception:  # noqa: BLE001
                # 未預期例外——不是站方 503、也不是權限問題。**不能**留著 past-due 的列
                # 讓 `_run_loop` 每輪重打（同上）。照重試排程往後推、次數用完就放棄。
                logger.exception("video_sn=%s 站方錯誤延長重試時發生未預期的例外", sn)
                self._advance_site_retry(
                    row, sn, now,
                    "重試多次仍失敗（未預期的錯誤）——請稍後手動重新下載，或到「設定 › 日誌」查看詳情",
                )

    def _next_site_error_retry_wait(self) -> float | None:
        """最近一筆 `retry_pending` 還要多久到期（給 `_run_loop` 調整睡眠時間用）。
        沒有回 `None`。"""
        if self._pending_store is None:
            return None
        now = datetime.now()
        dues = [
            _parse_iso_dt(row.get("next_retry_at"))
            for row in self._pending_store.list_retry_pending()
        ]
        future = [(d - now).total_seconds() for d in dues if d is not None and d > now]
        return min(future) if future else (0.0 if dues else None)

    def _persist_download_failure(self, video: VideoInfo, display_name: str, error: str) -> None:
        """整集重試都失敗 → `pending_downloads` 那一列從 `downloading` 改成 `failed`（不是
        刪掉），程式重啟／更新後 `resume_pending_downloads()` 會把「最近失敗」卡片還原
        （使用者 2026-09-03：「下載失敗的項目在更新或重啟後會遺失」）。"""
        if self._pending_store is None:
            return
        self._pending_store.mark_failed(
            video.video_sn,
            error=error,
            failure_count=self._registry.failure_count(video.video_sn),
            anime_sn=getattr(video, "anime_sn", None),
            anime_title=video.anime_title,
            display_name=display_name,
        )

    def _report_download_failure(self, exc: BaseException, started_at: float, unexpected: bool = False) -> None:
        if self._diagnostics is None:
            return
        error_code = ErrorCode.DOWNLOAD_UNEXPECTED_ERROR if unexpected else _ERROR_CODE_BY_EXCEPTION_TYPE.get(
            type(exc), ErrorCode.DOWNLOAD_UNEXPECTED_ERROR
        )
        # 例外類型名（不含訊息／堆疊，是非個資，見 PRIVACY_POLICY.md）。GamerApiError 一併帶
        # 站方數字回應碼；包裝過的例外（DeviceIdError←JSONDecodeError 之類）帶上根因類別名，
        # 這樣單看一則回報也知道「是 getdeviceid 拿到空回應」還是「連線斷了」（使用者
        # 2026-09-05 回報 #7 太簡潔、看不出線索）。
        if isinstance(exc, GamerApiError):
            exception_type = f"GamerApiError(code={exc.code})"
        else:
            names = [type(exc).__name__]
            cause = getattr(exc, "__cause__", None)
            if cause is not None and type(cause).__name__ not in names:
                names.append(type(cause).__name__)
            exception_type = "←".join(names)
        self._diagnostics.report(
            error_code,
            OperationType.DOWNLOAD_VIDEO,
            connection_status=classify_connection_error(exc),
            network_latency_ms=(time.monotonic() - started_at) * 1000,
            exception_type=exception_type,
        )

    def skip_existing_episodes(self, entry: ScheduleEntry) -> int:
        """把這個項目目前已上架的**所有**集數（含最新一集）標記為已下載，排程之後只抓新上架的。

        接續舊季度的新番（鑽石王牌 第五季、夜櫻家大作戰 第二季）轉訂閱時，番劇頁最新一集是
        上一期的舊集數；首次排程檢查的 `_backfill_backlog_if_untouched()` 會刻意放過「最新一集」
        （怕那是使用者在等的新集數），結果新集數還沒上架的那次檢查就把舊集數當成第一次下載
        （使用者 2026-10-11：該抓鑽石王牌 14 卻抓 13、夜櫻家大作戰 40 卻抓 39）。"""
        store = self._skipped_episode_store
        if store is None:
            return 0
        videos = self._fetch_videos(entry)
        episode_sns = {ep.video_sn for v in videos for ep in (getattr(v, "episodes", ()) or ())}
        episode_sns |= {v.video_sn for v in videos}
        if self._downloaded_store is not None:
            try:
                episode_sns -= set(self._downloaded_store.sns_with_records())
            except Exception:  # noqa: BLE001
                pass
        # 上架時間檢測：最新一集若是剛上架的（24 小時內）就是新集數，不能誤標成舊的
        if videos and _latest_is_fresh(videos, datetime.now()):
            latest = max(videos, key=lambda v: getattr(v, "episode_index", 0))
            episode_sns.discard(latest.video_sn)
        title = _sanitize_filename_part(entry.rename or (videos[0].anime_title if videos else ""))
        for sn in episode_sns:
            store.mark(entry.sn, sn, title)
        if episode_sns:
            logger.info("%s 接續舊季度：把目前已上架的 %d 集標記為已下載，只追新集數", self._entry_label(entry), len(episode_sns))
        return len(episode_sns)

    def _invalidate_detail_if_site_has_more(self, entry: ScheduleEntry, videos: list[VideoInfo]) -> None:
        cache = self._anime_cache
        if cache is None or not videos:
            return
        try:
            site_sns = {ep.video_sn for v in videos for ep in (getattr(v, "episodes", ()) or ())}
            site_sns |= {v.video_sn for v in videos}
            hit = cache.get_detail(entry.sn)
            if hit is None:
                return
            cached_sns = {ep.video_sn for cat in hit[0].episode_categories for ep in cat.episodes}
            if site_sns - cached_sns:
                cache.invalidate_detail(entry.sn)
        except Exception:  # noqa: BLE001 - 快取作廢失敗不影響下載
            logger.debug("%s 比對番劇頁快取集數失敗（不影響下載）", self._entry_label(entry), exc_info=True)

    def _latest_numbered_is_fresh(self, videos: list[VideoInfo], numbered: list[tuple[int, int]]) -> tuple[bool, str]:
        """集數最大的那一集（以集數清單為準，不是 `videos` 裡剛好抓到的那筆）是不是剛上架。

        回傳 (是否剛上架, 判斷依據)。查不到上架時間就當剛上架（寧可多放過、讓它被下載，也不誤把新集數
        標成已下載——使用者 2026-10-12：你好，身為魔女的我 第 2 集 20:30 上架，20:30:02 的首次排程檢查
        就把它標成已下載、沒有下載）。"""
        latest_sn = max(numbered)[1]
        video = next((v for v in videos if v.video_sn == latest_sn), None)
        if video is None:
            try:
                video = self._catalog.get_video(latest_sn)
            except Exception:  # noqa: BLE001 - 沒權限／網路問題：查不到就當剛上架
                return True, f"sn={latest_sn} 查不到上架時間"
        fresh = _latest_is_fresh([video], datetime.now())
        return fresh, f"sn={latest_sn} 上架時間 {getattr(video, 'up_time', '') or '(空)'}"

    def _backfill_backlog_if_untouched(self, entry: ScheduleEntry, videos: list[VideoInfo]) -> None:
        """使用者 2026-09-05：訂閱＝只自動追**之後**的新集數。web 端 `subscribe` 現在會在
        訂閱當下把既有集數標記為已下載，但那之前建立的舊訂閱沒有——第一次被排程檢查、
        且完全沒有「已標記／已下載」紀錄時補做一次：把當下已上架的所有集數標記為已下載
        （`skipped_episodes`），排程之後只抓新的。修「1007 時第一個抓的是舊集數（例：該抓
        47 卻抓 46）」——那一集其實是動畫瘋 API 還沒列出新集數時的『當下最新』，使用者
        根本沒打算讓排程回頭抓它。"""
        store = self._skipped_episode_store
        if store is None or entry.mode == "all" or not videos:
            return
        if store.count_for_sn(entry.sn) > 0:
            return  # 已經處理過（新訂閱走 web 端、或這裡上一輪補過）
        all_eps = [ep for v in videos for ep in (getattr(v, "episodes", ()) or ())]
        episode_sns = {ep.video_sn for ep in all_eps}
        if not episode_sns:
            return
        # 這個訂閱已經有下載紀錄 → 使用者確實在用排程抓這部，別動它的既有行為
        if self._downloaded_store is not None:
            try:
                if episode_sns & self._downloaded_store.sns_with_records():
                    return
            except Exception:  # noqa: BLE001
                pass
        # 不標記「目前的最新一集」——舊訂閱遷移時那一集可能正是使用者在等的新集數
        # （API 若還沒列出更新的一集，這裡放行的就是它）
        numbered = [
            (int(str(ep.episode).strip()), ep.video_sn)
            for ep in all_eps
            if str(getattr(ep, "episode", "")).strip().isdigit()
        ]
        # 最新一集只有「剛上架」才放過（上架時間檢測，使用者 2026-10-11）：接續舊季度的新番
        # 第一個時段新集數還沒上架時，最新一集其實是上週的舊集數（鑽石王牌 13／夜櫻家大作戰 39），
        # 不能當成第一次下載。解析不出上架時間就維持原本行為（放過）。
        basis = "沒有集數清單"
        if numbered:
            fresh, basis = self._latest_numbered_is_fresh(videos, numbered)
            if fresh:
                episode_sns.discard(max(numbered)[1])
                basis += "（剛上架，保留不標記）"
            else:
                basis += "（較早上架，一併標記）"
        if not episode_sns:
            return
        title = _sanitize_filename_part(entry.rename or videos[0].anime_title)
        for sn in episode_sns:
            store.mark(entry.sn, sn, title)
        logger.info(
            "%s 首次排程檢查：把當下已上架的 %d 集標記為已下載（訂閱只自動追之後的新集數）；最新一集：%s",
            self._entry_label(entry), len(episode_sns), basis,
        )

    def _entry_label(self, entry: ScheduleEntry) -> str:
        """排程檢查相關日誌的作品名（使用者 2026-09-05：日誌顯示番劇名不顯示 sn）——
        使用者更名 → 番劇快取標題 → 真的查不到才退回 `sn N`。"""
        if entry.rename:
            return f"《{entry.rename}》"
        cache = self._anime_cache
        if cache is not None:
            try:
                title = cache.anime_title_for(entry.sn)
            except Exception:  # noqa: BLE001
                title = None
            if title:
                return f"《{title}》"
        return f"sn {entry.sn}"

    def _video_label(self, video: VideoInfo, display_name: str) -> str:
        """下載相關日誌的「作品名 第N集」（使用者 2026-09-05）。`display_name` 已是
        使用者更名或乾淨標題。"""
        return f"《{display_name}》{self._notify_episode_label(video)}"

    def _notify_episode_label(self, video: VideoInfo) -> str:
        """通知裡的集數標籤——「第 008 集」（補齊長度照套），番劇內特別篇「特別篇 N」。
        使用者 2026-09-03：改用「第 N 集」（不再是 `[N]`）、依補齊長度補零。"""
        ep = video.episode_number
        pad = self._settings.get("filename_pad_width", DEFAULT_PAD_WIDTH)
        if getattr(video, "is_special_episode", False):
            return f"特別篇 {ep}"
        return episode_zh(ep, pad)

    def _notify_download_success(
        self, video: VideoInfo, display_name: str, final_path: Path,
        media: MediaInfo, finished_at: datetime,
    ) -> None:
        # 這一集自己的封面（動畫瘋 video.php 每集各自一張，不是整部番劇共用那張）——
        # `video` 已經是完整抓過的物件，這裡不用再打一次 API 查，見
        # `bahaad/web/browse.py` 的 `_lookup_episode_info()` 同樣的抓法。管理通知／
        # 訂閱通知（下面）共用同一次計算結果。
        episode_cover_url = next(
            (ep.cover for ep in video.episodes if ep.video_sn == video.video_sn), ""
        ) or None
        canonical_sn, _title = resolve_first_ep_sn(self._anime_cache, video.video_sn)
        anime_cover_url = None
        if self._anime_cache is not None:
            try:
                # 借用同一部番劇其他有快取集數的封面（`canonical_sn` 首集詳細頁可能
                # 從沒被瀏覽過而沒有快取）——見 `get_detail_with_sibling_fallback` 註解，
                # 使用者 2026-09-17 回報部分通知缺番劇封面就是這裡漏了 fallback。
                hit = self._anime_cache.get_detail_with_sibling_fallback(canonical_sn)
            except Exception:  # noqa: BLE001
                hit = None
            anime_cover_url = hit[0].cover_url if hit is not None else None

        if self._notify_store is not None:
            try:
                file_size_mb = round(final_path.stat().st_size / (1024 * 1024), 1)
            except OSError:
                file_size_mb = 0
            send_notification(
                self._notify_store, self._settings, self._danmu_session, "download_success",
                # 使用者 2026-09-03：通知要用已更改的番劇名（display_name＝entry.rename 或
                # 乾淨標題），不是原始 anime_title。@episode@ 現在是「第 N 集」不是「[N]」，
                # 不會再疊出「[1] [1]」。
                animation_name=display_name, episode=self._notify_episode_label(video),
                file_size=file_size_mb,
                # 使用者 2026-08-29 第 14 項：媒體資訊 token
                resolution=media.resolution, fps=media.fps,
                vcodec=media.video_codec, acodec=media.audio_codec, container=media.container,
                # @download_time@＝這一集下載＋壓縮完成的時間（完整日期時間）；
                # @mux_date@／@mux_time@＝同一個時間點拆成日期／時分秒兩段。都比
                # @finish_time@（通知送出時間、dispatch 自動補）早幾秒（使用者 2026-09-04）。
                download_time=finished_at.strftime("%Y-%m-%d %H:%M:%S"),
                mux_date=finished_at.strftime("%Y-%m-%d"), mux_time=finished_at.strftime("%H:%M:%S"),
                # 使用者 2026-09-12：跟訂閱通知同樣的「插入 token 附圖」設計，見
                # notify/dispatch.py 的 send_notification()。
                episode_cover=episode_cover_url, anime_cover=anime_cover_url,
            )

        # 訂閱者通知（見「真正的推播發送」筆記）——跟上面擁有者的管理通知完全獨立，
        # `notify_store` 沒設定不影響這裡。sn 要正規化成首集 sn，才會跟訂閱者當初
        # 按「訂閱通知」時存進 `subscriber_follows` 的 sn 一致。
        if self._subscriber_notifier is not None:
            self._subscriber_notifier.notify_episode(
                canonical_sn, display_name, self._notify_episode_label(video),
                episode_cover_url=episode_cover_url,
            )

    def _notify_download_failure(self, video: VideoInfo, display_name: str, fail_reason: str) -> None:
        if self._notify_store is None:
            return
        send_notification(
            self._notify_store, self._settings, self._danmu_session, "download_failed",
            animation_name=display_name, episode=self._notify_episode_label(video),
            fail_reason=fail_reason,
            download_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )

    def _episode_basename(
        self,
        display_name: str,
        video: VideoInfo,
        *,
        media: MediaInfo | None = None,
        finished_at: datetime | None = None,
    ) -> str:
        """輸出檔的基本檔名（不含副檔名），依設定頁的「檔案命名」模板算。
        `display_name` 已經是去過標題尾巴／使用者 rename 的資料夾名，直接當 @anime_title@。
        `media`／`finished_at` 只有合併完、ffprobe 過之後才有值（`@fps@` 這類 token）。"""
        episode_number = video.episode_number
        if getattr(video, "is_special_episode", False):
            # 番劇內特別篇：站方 episodes 裡的集數只是普通數字（實測「徹夜之歌 S2」的
            # 特別篇 episode=1），要靠標題的 [特別篇] 標記，這裡轉成 render_basename
            # 認得的 "特別篇 N" → 檔名變 SP N（補齊長度照樣套）。
            episode_number = f"特別篇 {episode_number}"
        return render_basename(
            self._settings.get("filename_template", DEFAULT_TEMPLATE),
            self._settings.get("filename_pad_width", DEFAULT_PAD_WIDTH),
            anime_title=display_name,
            sn=video.video_sn,
            episode_number=episode_number,
            media=media,
            finished_at=finished_at,
        )

    def _staging_dir(self) -> Path:
        """.ts 片段的暫存根目錄——round 6 第 15 項起放在下載目錄之外
        （app_shell 傳 %LOCALAPPDATA%\\BahaAD\\download_staging\\），下載目錄只會有成品。"""
        if self._staging_root is not None:
            return self._staging_root
        return self._download_dir() / ".staging"

    def _download_one(
        self, video: VideoInfo, display_name: str, output_dir: Path
    ) -> tuple[Path, MediaInfo, datetime]:
        """下載這一集、合併、（可選）寫彈幕，全部在 {staging}/{video_sn}/ 底下完成，
        最後把成品移進 output_dir（下載目錄的番劇資料夾）。回傳 (最終 .mp4 路徑, 媒體資訊, 合併完成時間)。
        使用者定案的流程：建 {sn}/ → 內建 {番劇名}/ → .ts 下到 {sn}/ → 在 {sn}/ 合併 →
        成品移進 {sn}/{番劇名}/ → 再移進下載目錄的 {番劇名}/ → 刪 {sn}/。"""
        # 合併前先算一次檔名（媒體資訊 token 這時還是空的）；合併完 ffprobe 拿到資訊後
        # 若檔名有變（模板用了 @fps@ 這類 token）就改名。
        basename = self._episode_basename(display_name, video)
        sn_dir = self._staging_dir() / str(video.video_sn)
        anime_dir = sn_dir / display_name
        park_staging = False
        try:
            anime_dir.mkdir(parents=True, exist_ok=True)
            # 遊客／非 VIP 下載時 get_playlist() 內部會等約 30 秒廣告——使用者按「中止」
            # 時停在等待迴圈（stop_event_for 是 per-task + 全域 stop 的聯集）。
            stop_check = lambda: self._download_pool.stop_event_for(video.video_sn).is_set()
            # 「前置準備」階段的細部狀態——遊客看廣告下載時卡片才不會一直只顯示「前置準備」
            on_phase = lambda text: self._registry.set_phase(video.video_sn, text)
            on_phase("取得節目資訊")
            video_label = self._video_label(video, display_name)
            playlist_info = self._playlist.get_playlist(
                video.video_sn, stop_check=stop_check, on_phase=on_phase, label=video_label
            )
            self._registry.set_phase(video.video_sn, None)  # 之後交給下載進度百分比
            quality = self._segment_downloader.select_quality(playlist_info, label=video_label)
            local_playlist = self._segment_downloader.download(
                playlist_info,
                quality,
                sn_dir,
                refresh=lambda: self._playlist.get_playlist(
                    video.video_sn, stop_check=stop_check, on_phase=on_phase,
                    refresh_device_id=False,  # 只是簽章網址過期重簽，沿用同一組 device_id
                    label=video_label,
                ),
                progress_callback=lambda p: self._registry.update_progress(video.video_sn, p),
                stop_event=self._download_pool.stop_event_for(video.video_sn),
            )
            muxed = anime_dir / f"{basename}.mp4"
            self._ffmpeg_runner.mux(local_playlist, muxed)

            media = probe_media(muxed)
            finished_at = datetime.now()
            final_basename = self._episode_basename(
                display_name, video, media=media, finished_at=finished_at
            )
            if final_basename != basename:
                muxed.rename(anime_dir / f"{final_basename}.mp4")
                basename = final_basename
            self._write_danmu(video, anime_dir, basename)

            # round 7 第 11 項：整集已下載＋合併完成。要搬進下載目錄時「下載目錄的上層」
            # 不在（網路磁碟／外接裝置沒接）→ 保留暫存、記成 awaiting_move，不判失敗。
            # 下載目錄本身、或季別／分類子資料夾不在（上層還在）＝正常首次下載，直接
            # mkdir。錨定 self._download_dir()、不從 output_dir.parent 往上推——季別資料夾
            # 讓 output_dir 多一層，用 .parent 推會誤判。
            download_dir = self._download_dir()
            if not download_dir.parent.exists():
                if self._pending_store is not None:
                    self._pending_store.mark_awaiting_move(video.video_sn, str(anime_dir))
                park_staging = True
                raise DownloadDirMissing(str(download_dir))

            output_dir.mkdir(parents=True, exist_ok=True)
            for item in anime_dir.iterdir():
                dest = output_dir / item.name
                if dest.exists():
                    dest.unlink()  # 重下同一集就覆蓋
                shutil.move(str(item), str(dest))
            # 「下載任務完成」＝番劇資料夾成功搬進下載目錄那一刻（使用者定案）
            if self._pending_store is not None:
                self._pending_store.remove(video.video_sn)
            return output_dir / f"{basename}.mp4", media, finished_at
        finally:
            # 一般情況（成功、失敗、中止）暫存 {sn}/ 整個清掉（修掉舊版「segment 失敗時
            # local_playlist 還是 None 就不清」的 bug）。只有 awaiting_move 要保留暫存。
            if not park_staging:
                shutil.rmtree(sn_dir, ignore_errors=True)

    def _write_danmu(self, video: VideoInfo, output_dir: Path, basename: str) -> None:
        if not self._settings.get("download_danmu", True):
            return
        try:
            entries = get_danmu(self._danmu_session, video.video_sn)
            write_ass(entries, output_dir / f"{basename}.ass")
        except DanmuError as exc:
            # 彈幕失敗不影響這一集判定為下載成功，只是沒有字幕檔
            logger.warning("video_sn=%s 彈幕抓取/轉檔失敗（不影響本集下載結果）：%s", video.video_sn, exc)

    def _download_dir(self) -> Path:
        return Path(self._settings.get("download_dir", _DEFAULT_DOWNLOAD_DIR))

    def wait_for_downloads(self, timeout: float | None = None) -> None:
        """等待目前已提交給 download_pool 的下載全部完成。測試用來讓非同步下載變成
        可斷言的同步結果；正式執行時不是常態呼叫（下載本來就該在背景默默進行）。"""
        self._download_pool.wait_idle(timeout=timeout)

    # ---- round 7 第 18 項：使用者從下載列表逐項控制 ----

    def abort_download(self, video_sn: int) -> bool:
        """「中止」——取消一個進行中／排隊中的下載。回傳是否真的有這個任務可取消。

        **立即**把它從 registry（進行中清單）＋ pending 列拿掉，不等 `_download_worker`
        攔到 `DownloadInterrupted`（使用者 2026-09-09：併發已滿、任務還 parked 在等 slot
        時，之前要等佇列處理到它才會消失，看起來像「取消沒生效」）。已經在跑的下載執行緒
        會在下一次檢查 stop_event 時（片段之間、看廣告等待迴圈）自己拋出中斷、清掉暫存，
        `update_progress()`／`registry.cancel()` 對已經不在 active 的 sn 都是安全的空操作。

        使用者 2026-09-23 回報的真實 bug：手動觸發的下載被 parked 在等併發 slot 時按
        「中止」，`manual_tasks` 那筆持久化紀錄本來要等 `_download_worker` 真的跑到
        `finally`（見 `_download_worker` 尾端）才會清掉——但 parked 任務要等輪到它才會
        真的執行，如果這段空窗期使用者剛好強制重啟（不是等 `_download_worker` 自己跑完
        清乾淨那種正常關閉），`manual_tasks` 那筆舊紀錄就會留著，開機 `resume_manual_
        tasks()` 掃到它、`registry.try_start()` 這時候已經不擋了（active 已經被這裡清
        掉），於是把已經中止的下載重新排回去。修法：跟 `registry`／`pending_store` 一樣，
        這裡也**立即**同步清掉 `manual_tasks` 那筆，不等 worker 自己收尾。"""
        cancelled = self._download_pool.cancel(video_sn)  # 設 per-task 中止旗標
        active = self._registry.is_active(video_sn)
        if not cancelled and not active:
            return False
        self._registry.cancel(video_sn)
        if self._pending_store is not None:
            self._pending_store.remove(video_sn)
        if self._manual_task_store is not None:
            self._manual_task_store.remove_task(video_sn)
        return True

    def discard_failed(self, video_sn: int) -> bool:
        """「丟棄」——不再下載一個失敗的集數。清 registry 失敗紀錄（卡片消失）＋標記
        skipped（自動排程不再排入）＋清 pending 列。"""
        self._registry.clear_failure(video_sn)
        if self._pending_store is not None:
            self._pending_store.remove(video_sn)
        if self._skipped_episode_store is not None:
            try:
                video = self._catalog.get_video(video_sn)
                self._skipped_episode_store.mark(
                    getattr(video, "anime_sn", 0) or 0, video_sn, video.anime_title
                )
            except Exception:  # noqa: BLE001
                logger.warning("丟棄 video_sn=%s：查番劇資訊失敗，僅清失敗紀錄", video_sn, exc_info=True)
        return True

    def awaiting_move_list(self) -> list[dict]:
        """下載完成、但還沒搬進下載目錄（下載目錄當時不在）的集數——下載列表頁顯示
        「再試一次／改下載目錄」提示用。"""
        if self._pending_store is None:
            return []
        out = []
        for row in self._pending_store.list_awaiting_move():
            out.append(
                {
                    "video_sn": row["video_sn"],
                    "anime_title": row["anime_title"],
                    "display_name": row["display_name"],
                }
            )
        return out

    def failed_download_names(self) -> dict[int, str]:
        """`{video_sn: 顯示名稱}`——持久化的失敗列存了下載當下的番劇名／使用者更名，
        下載列表頁的「最近失敗」卡片拿它當名稱來源（catalog 查不到時的後備），重啟後
        也有名字可顯示，不會變成 sn（使用者 2026-09-03）。"""
        if self._pending_store is None:
            return {}
        return {
            row["video_sn"]: (row["display_name"] or row["anime_title"] or "")
            for row in self._pending_store.list_failed()
        }

    def retry_pending_move(self, video_sn: int) -> tuple[bool, str]:
        """把一個 awaiting_move 的集數從暫存搬進下載目錄。下載目錄還是不在就回
        `(False, 原因)`。"""
        if self._pending_store is None:
            return False, "沒有待搬移的任務"
        row = self._pending_store.get(video_sn)
        if row is None or row["stage"] != "awaiting_move":
            return False, "沒有這個待搬移的任務"
        staged = Path(row["staged_dir"])
        download_root = self._download_dir()
        if not download_root.parent.exists():
            return False, "下載目錄還是找不到，請先確認路徑或把裝置接回來"
        if not staged.exists():
            self._pending_store.remove(video_sn)
            return False, "暫存檔已不存在，請重新下載這一集"
        dest_dir = download_root / _parent_folder_path(row.get("parent_folder", "")) / row["display_name"]
        dest_dir.mkdir(parents=True, exist_ok=True)
        mp4_name = next((p.name for p in staged.iterdir() if p.suffix.lower() == ".mp4"), None)
        for item in staged.iterdir():
            dest = dest_dir / item.name
            if dest.exists():
                dest.unlink()
            shutil.move(str(item), str(dest))
        if self._downloaded_store is not None and mp4_name is not None:
            self._downloaded_store.record(
                video_sn=video_sn,
                anime_sn=row["anime_sn"],
                anime_title=row["anime_title"],
                file_path=str(dest_dir / mp4_name),
                display_name=row["display_name"] or row["anime_title"],
            )
        self._pending_store.remove(video_sn)
        shutil.rmtree(staged.parent, ignore_errors=True)  # {sn}/
        return True, "已搬進下載目錄"

    def retry_all_pending_moves(self) -> int:
        """下載目錄變更／重新可用時，把所有 awaiting_move 的集數搬進去。回傳成功幾筆。"""
        if self._pending_store is None:
            return 0
        moved = 0
        for row in self._pending_store.list_awaiting_move():
            ok, _msg = self.retry_pending_move(row["video_sn"])
            if ok:
                moved += 1
        return moved

    def apply_download_concurrency_now(self) -> None:
        """設定頁改「最大一次下載數」儲存當下呼叫（使用者 2026-09-23 回報：調大要
        立即套用到正在下載＋parked 等併發 slot 的任務，不要等 `download_pool.py`
        背景 daemon 那 2 秒一輪的輪詢才反應）。調小維持 best effort，不中斷正在跑
        的下載——見 `download_pool.sync_now()`。"""
        self._download_pool.sync_now()

    def resume_pending_downloads(self) -> None:
        """程式啟動時：`pending_downloads` 裡還留著 `downloading` 的列＝上次異常關閉時
        正在下載到一半的集數，重新提交整集下載（不做 segment 真續傳）。`awaiting_move`
        的列不動——那要等使用者處理下載目錄。`failed` 的列灌回 `registry` 的失敗紀錄
        ——下載列表頁的「最近失敗」卡片重啟／更新後照樣在（使用者 2026-09-03）。
        `retry_pending`（站方 503 延長重試中）：灌回失敗訊息＋留著列，`_run_loop` 下一輪
        會依 `next_retry_at` 到點重新提交（使用者 2026-09-06）。"""
        if self._pending_store is None:
            return
        for row in self._pending_store.list_downloading():
            try:
                self.trigger_manual_download(row["video_sn"], row["display_name"] or None)
            except Exception:  # noqa: BLE001
                logger.exception("video_sn=%s 續傳未完成的下載失敗", row["video_sn"])
        for row in self._pending_store.list_failed() + self._pending_store.list_retry_pending():
            self._registry.restore_failure(
                row["video_sn"], row.get("failure_count") or 1, row.get("last_error") or None
            )

    def run_once(self) -> None:
        for entry in self._schedule_store.get_entries().values():
            if entry.schedule_weekday is not None or entry.inactive:
                continue
            self.check_and_download(entry)

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None

    def _run_loop(self) -> None:
        last_full_check = 0.0  # monotonic 時間；0＝還沒跑過 → 開機立刻跑一次
        while not self._stop_event.is_set():
            interval_minutes = self._settings.get(
                "check_interval_minutes", _DEFAULT_CHECK_INTERVAL_MINUTES
            )
            interval_seconds = interval_minutes * 60
            try:
                if not recheck_pause.is_active(self._settings):
                    # 「重新檢查排程更新」執行期間暫停自動觸發（不中斷進行中的下載），
                    # 見 docs/requirements/web_redesign_round2.md 階段 4。
                    #
                    # **排程檢查（run_once）只在 `check_interval_minutes` 真的到期時才跑**
                    # ——延長重試（3/5/10 分一格）會把整個迴圈叫醒得比較頻繁，但那是為了
                    # 那一集，不該連帶讓「掃全部 55 部訂閱、每部打一次 video.php」也跟著
                    # 每幾分鐘重跑一次（使用者 2026-09-08：某集因 cookie 失效卡在延長重試
                    # → 迴圈被拉到每 5 秒一輪 → run_once 每 5 秒對站方狂打 55 個請求 →
                    # 被站方限流 → 「番劇更新完全沒動靜」、封面圖也載不出來）。
                    now_mono = time.monotonic()
                    if last_full_check == 0.0 or now_mono - last_full_check >= interval_seconds:
                        self.run_once()
                        last_full_check = time.monotonic()
                    # 延長重試每輪都查（它自己看 next_retry_at 決定到期沒），成本低。
                    self._process_site_error_retries()
            except Exception:
                logger.exception("main_loop 這一輪檢查發生未預期的例外")

            # 下次醒來：預設等到下一次排程檢查到期；有延長重試在排隊就提早醒（但不低於
            # 60 秒——避免 past-due 的列把迴圈打成緊迴圈）。
            due_in = interval_seconds
            if last_full_check:
                due_in = max(5.0, interval_seconds - (time.monotonic() - last_full_check))
            next_retry = self._next_site_error_retry_wait()
            if next_retry is not None:
                due_in = min(due_in, max(60.0, next_retry))
            self._stop_event.wait(due_in)
