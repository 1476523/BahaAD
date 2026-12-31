"""番劇完結自動偵測。規格見 docs/requirements/completion_detection.md。

信號：一部**已訂閱**番劇從**週期表**上消失、連續幾輪檢查都沒再出現 → 視為完結。例外：
這段期間有對得上的「下架」官方公告 → 是下架不是完結。

2026-09-28 使用者定案改版：原本要等跨過一整個週一～週日日曆週（消失得早的話最多要等
快兩週）才判定完結，使用者要求改成「移除後視為完結」，但保留一個小緩衝（連續
`_DEFAULT_COMPLETION_ABSENCE_ROUNDS` 輪檢查都沒出現才算，不是消失第一輪就立刻判定）
——避免動畫瘋週期表單輪偶發抽動就誤判。多部同一輪一起完結時，站外通知合併成一則
（比照 `gossip_watch.py` 每日新番通知的可摺疊引用格式），不會每部各發一則洗版。

「還在不在週期表」靠**標題比對**，不是 sn——週期表項目連的是「最新一集」的 video_sn、
每週新集數上架就變。`completion_watch` 表存每個訂閱 sn 在週期表看過的標題、
連續缺席輪數（`absence_count`）。

處置由設定 `completion_action` 決定（`unsubscribe` 預設 / `notify` / `mark`）。不管哪種，
都會寫一筆站內通知（`NotificationStore`，每部各自一筆，個別可操作）；站外通知
（`notify/` `anime_completed`）則是這一輪所有完結項目合併發送一則。
"""

from __future__ import annotations

import logging
import re
import threading
import time
import unicodedata
from datetime import datetime
from typing import Any, Callable

from bahaad.gamer_client.activation import skip_if_busy
from bahaad.gamer_client.browse import get_weekly_schedule
from bahaad.notify.dispatch import send_notification
from bahaad.store.completion_watch import CompletionWatchStore
from bahaad.store.gossip import GossipStore
from bahaad.store.notifications import NotificationStore
from bahaad.store.schedule_list import ScheduleListStore
from bahaad.store.settings import SettingsStore
from bahaad.subscription_ops import unsubscribe_sn
from bahaad.youranimes.completion_status import (
    finale_episode_matches,
    is_finished as _youranimes_is_finished,
    is_still_airing as _youranimes_is_still_airing,
    lookup_status as _youranimes_lookup_status,
)

logger = logging.getLogger(__name__)


def _norm_title(title: str | None) -> str:
    """比對週期表標題用的正規化：全形／半形統一、去掉空白與標點（只留文字與數字）。同一部番劇在
    番劇頁與週期表的標點常不同（「・」／「·」、空白），字面比對會誤判成「不在週期表上」。"""
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", title or "")).casefold()

# 2026-09-28 使用者要求把完結偵測的檢查間隔從（原本沿用 gossip_check_interval_minutes
# 的）30 分鐘改成 10 分鐘。改用獨立的 `completion_check_interval_minutes` 設定，不直接
# 調低 gossip_check_interval_minutes 的預設值——那個是公告輪詢用的既有設定，使用者只
# 要求完結偵測變快，沒有要一併加快公告輪詢頻率。沒有 UI，只留設定當覆寫（比照
# update_check_interval_hours 的既有慣例）。
_DEFAULT_CHECK_INTERVAL_MINUTES = 10
_COMPLETION_ACTIONS = ("unsubscribe", "notify", "mark")
_DEFAULT_COMPLETION_ACTION = "unsubscribe"
# 連續幾輪檢查（每輪間隔見上面 _DEFAULT_CHECK_INTERVAL_MINUTES）都沒出現在週期表上才
# 判定完結。沒有 UI，只留設定當覆寫。
_DEFAULT_COMPLETION_ABSENCE_ROUNDS = 3
# 「最終話已播出」這條捷徑對同一部番劇、同一個最新集數，最多隔多久才再問一次 youranimes
_FINALE_RECHECK_SECONDS = 3 * 3600


class CompletionWatcher:
    def __init__(
        self,
        schedule_store: ScheduleListStore,
        completion_watch_store: CompletionWatchStore,
        notification_store: NotificationStore,
        gossip_store: GossipStore,
        notify_store: Any,
        settings: SettingsStore,
        http: Any,
        anime_cache: Any = None,
        orphan_cleanup: Callable[..., Any] | None = None,
        now_fn: Callable[[], datetime] = datetime.now,
        on_gamer_activity: Callable[[], None] | None = None,
        activation_lock: Any = None,
        subscriber_notifier: Any = None,
        youranimes_fetcher: Any = None,
    ) -> None:
        self._schedule_store = schedule_store
        self._watch = completion_watch_store
        self._notifications = notification_store
        self._gossip_store = gossip_store
        self._notify_store = notify_store
        self._settings = settings
        self._http = http
        # youranimes 完結確認關卡（使用者 2026-09-29 提議）：真的要判定完結前，最後
        # 拿它的 `status`（播映中／播映完畢）再確認一次，沒帶就跳過這道關卡（None 一律
        # 當「不確定」，不擋原本的判斷，見 `youranimes/completion_status.py`）。
        self._youranimes_fetcher = youranimes_fetcher
        # 抓週期表 / 查集數會讓伺服器輪換 BAHARUNE——下載交握進行中就這輪跳過
        # （跟 playlist / guest_access / gossip_watch / cookie_warmup 共用同一把鎖，
        # 見 gamer_client/activation.py）
        self._activation_lock = activation_lock
        self._anime_cache = anime_cache
        self._orphan_cleanup = orphan_cleanup
        # 每輪都抓動畫瘋週期表 → 順便叫 gossip_watcher 查一次公告（使用者 2026-09-04）
        self._on_gamer_activity = on_gamer_activity
        self._subscriber_notifier = subscriber_notifier
        self._now_fn = now_fn
        # {sn: 上次算缺席時用的週期表快取時間戳}——同一份快取不重複算輪數（見 _run_check）
        self._last_absence_snapshot: dict[int, object] = {}
        # {sn: (查詢時的最新集數, monotonic 時間)}——最終話捷徑的查詢節流
        self._finale_checked: dict[int, tuple[int, float]] = {}
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- 對外 ------------------------------------------------------------

    def check_once(self) -> dict[str, int]:
        """跑一次檢查。回一個小 summary（給測試看）。"""
        subscribed = {
            sn: entry
            for sn, entry in self._schedule_store.get_entries().items()
            if entry.schedule_weekday is not None
        }
        self._watch.prune(subscribed.keys())
        if not subscribed:
            return {"present": 0, "gone": 0, "completed": 0}

        # 抓週期表會讓伺服器輪換 BAHARUNE——下載交握進行中就這輪跳過（下輪再來），
        # 避免把下載的 cookie 換掉觸發 code 1007。
        with skip_if_busy(self._activation_lock) as free:
            if not free:
                logger.debug("完結偵測：下載交握進行中，這輪跳過")
                return {"present": 0, "gone": 0, "completed": 0, "skipped": 1}
            return self._run_check(subscribed)

    def _run_check(self, subscribed: dict) -> dict[str, int]:
        schedule = self._fetch_weekly_schedule()
        if schedule is None:
            # 抓不到週期表——這輪什麼都不推進（不能因為自己沒抓到就把所有訂閱當消失）
            return {"present": 0, "gone": 0, "completed": 0, "skipped": 1}

        present_titles = {e.title.strip() for w in schedule for e in w.entries if e.title}
        present_sns = {e.video_sn for w in schedule for e in w.entries}
        present_norm = {_norm_title(t) for t in present_titles}
        present_norm.discard("")
        snapshot_at = None
        if self._anime_cache is not None and hasattr(self._anime_cache, "home_fetched_at"):
            try:
                snapshot_at = self._anime_cache.home_fetched_at()
            except Exception:  # noqa: BLE001
                snapshot_at = None

        now = self._now_fn()
        now_iso = now.strftime("%Y-%m-%d %H:%M:%S")
        summary = {"present": 0, "gone": 0, "completed": 0}
        completed_sns = self._watch.completed_sns()
        absence_threshold = self._settings.get(
            "completion_absence_rounds", _DEFAULT_COMPLETION_ABSENCE_ROUNDS
        )
        # 這一輪所有判定完結的項目先收集起來，迴圈跑完才一次送出合併通知（不逐部各發
        # 一則），見檔頭說明。
        completed_this_round: list[tuple[int, str | None]] = []

        for sn in subscribed:
            if sn in completed_sns:
                continue
            row = self._watch.get(sn)
            match_title = self._resolve_match_title(sn, row, present_sns, schedule)

            is_present = (match_title in present_titles) if match_title else (sn in present_sns)
            if not is_present:
                # 標點／空白差異不算缺席；同一部番劇的任一集（週期表連的是最新一集）在週期表上也算還在
                if match_title and _norm_title(match_title) in present_norm:
                    is_present = True
                elif self._any_episode_present(sn, present_sns):
                    is_present = True
            if is_present and self._finale_reached(sn, match_title, schedule):
                # 還掛在週期表上，但最終話已播出（youranimes 播映完畢＋集數對得上）→ 直接完結
                # （使用者 2026-12-28：站方週期表會把完結番劇多留一陣子，只靠消失判斷會一直不完結）
                self._watch.mark_seen(sn, match_title, now_iso)
                resolved_title = self._resolve_display_title(sn, match_title)
                self._apply_completion(sn, resolved_title, now_iso)
                completed_this_round.append((sn, resolved_title))
                summary["completed"] += 1
                continue
            if is_present:
                self._watch.mark_seen(sn, match_title, now_iso)
                summary["present"] += 1
                continue

            # 不在週期表上
            row = self._watch.get(sn)  # mark_seen 可能剛建過列
            if row is None or row.last_seen_at is None:
                # 從沒看過它在週期表上 → 不套用完結偵測（可能是舊番/劇場版）
                continue
            # 同一份週期表快取只算一輪缺席（使用者 2026-10-12：亂世千金被誤判完結——快取很久才更新，
            # 每 10 分鐘一輪讀到的都是同一份，三輪其實只是同一份快取看三次）
            if snapshot_at is not None and self._last_absence_snapshot.get(sn) == snapshot_at:
                continue
            self._last_absence_snapshot[sn] = snapshot_at
            self._watch.mark_gone(sn, now_iso)
            summary["gone"] += 1

            row = self._watch.get(sn)  # 重新讀，拿到 mark_gone() 剛更新的 absence_count
            if row.absence_count < absence_threshold:
                continue
            if self._gossip_store.has_takedown_since(sn, row.last_seen_at):
                continue  # 這段期間有「下架」公告 → 是下架不是完結
            if self._youranimes_still_airing(match_title or row.anime_title):
                continue  # youranimes 說還在播映中 → 這輪先不判定，下輪再查

            resolved_title = self._resolve_display_title(sn, match_title or row.anime_title)
            self._apply_completion(sn, resolved_title, now_iso)
            completed_this_round.append((sn, resolved_title))
            summary["completed"] += 1

        if completed_this_round:
            self._notify_completed_batch(completed_this_round)

        return summary

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="completion-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None

    # ---- 內部 ------------------------------------------------------------

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.check_once()
                if self._on_gamer_activity is not None:
                    self._on_gamer_activity()  # 剛抓過週期表 → 順便查公告
            except Exception:  # noqa: BLE001
                logger.exception("completion_watch 這一輪檢查發生未預期的例外")
            interval_minutes = self._settings.get(
                "completion_check_interval_minutes", _DEFAULT_CHECK_INTERVAL_MINUTES
            )
            self._stop_event.wait(interval_minutes * 60)

    def _fetch_weekly_schedule(self):
        if self._anime_cache is not None:
            cached = self._anime_cache.get_home()
            if cached is not None:
                return cached[1]
        try:
            return get_weekly_schedule(self._http)
        except Exception as exc:  # noqa: BLE001
            logger.warning("completion_watch 抓週期表失敗：%s", exc)
            return None

    def _resolve_match_title(self, sn: int, row, present_sns: set[int], schedule) -> str | None:
        """跟週期表比對「還在不在」用的標題——**不能**用使用者更名，使用者的自訂顯示
        名稱幾乎不可能跟站方原始標題字面一致（使用者 2026-09-29 回報真實案例：更名成
        「...第四季 領主的養女」，但站方週期表原文是「...領主的養女」，中間標點也不同、
        沒有「第四季」，字串比對永遠對不上，導致仍在播出的番劇被誤判連續缺席、最後誤
        判完結）。優先用先前在週期表上學到、存進 `completion_watch.anime_title` 的站方
        原始標題，找不到才退回去這一輪的週期表項目或 detail 快取現查。"""
        if row is not None and row.anime_title:
            return row.anime_title
        if sn in present_sns:
            for w in schedule:
                for e in w.entries:
                    if e.video_sn == sn and e.title:
                        return e.title.strip()
        if self._anime_cache is not None:
            hit = self._anime_cache.get_detail(sn)
            if hit is not None and hit[0].title:
                title = hit[0].title.strip()
                self._watch.learn_title(sn, title)
                return title
        return None

    def _any_episode_present(self, sn: int, present_sns: set[int]) -> bool:
        cache = self._anime_cache
        if cache is None or not hasattr(cache, "resolve_subscription_expansion"):
            return False
        try:
            members, _origin = cache.resolve_subscription_expansion([sn])
        except Exception:  # noqa: BLE001
            return False
        return bool(set(members) & present_sns)

    def _latest_scheduled_episode(self, sn: int, match_title: str | None, schedule) -> int | None:
        """這部番劇在週期表上標的「最新一集」集數（`第36集` → 36）；找不到回 None。"""
        norm = _norm_title(match_title)
        for w in schedule:
            for e in w.entries:
                if e.video_sn == sn or (norm and _norm_title(e.title) == norm):
                    m = re.search(r"\d+", e.episode_text or "")
                    if m:
                        return int(m.group())
        return None

    def _season_first_episode(self, sn: int) -> int | None:
        """動畫瘋這一季「本篇」最小的集數（跨季累計編號的番劇，第三季是從 25 開始）。"""
        cache = self._anime_cache
        if cache is None or not hasattr(cache, "get_detail_with_sibling_fallback"):
            return None
        try:
            hit = cache.get_detail_with_sibling_fallback(sn)
        except Exception:  # noqa: BLE001
            return None
        if hit is None:
            return None
        cats = hit[0].episode_categories
        main = next((c for c in cats if c.name == "本篇"), cats[0] if cats else None)
        if main is None:
            return None
        numbers = []
        for ep in main.episodes:
            m = re.fullmatch(r"\s*(\d+)\s*", str(ep.number))
            if m:
                numbers.append(int(m.group(1)))
        return min(numbers) if numbers else None

    def _finale_reached(self, sn: int, match_title: str | None, schedule) -> bool:
        """youranimes 說「播映完畢」，而且動畫瘋最新一集就是它說的最後一話（先用動畫瘋集數
        比，對不上再換算成本季話數）。查不到／配不到／集數對不上一律 False。"""
        if self._youranimes_fetcher is None or not match_title:
            return False
        latest = self._latest_scheduled_episode(sn, match_title, schedule)
        if latest is None:
            return False
        row = self._watch.get(sn)
        if row is not None and row.finale_floor is not None and latest == row.finale_floor:
            return False  # 重新訂閱（新一季沿用舊網址）後頁面還停在上一季最終話，不算
        now = time.monotonic()
        last = self._finale_checked.get(sn)
        if last is not None and last[0] == latest and now - last[1] < _FINALE_RECHECK_SECONDS:
            return False
        self._finale_checked[sn] = (latest, now)
        found = _youranimes_lookup_status(self._youranimes_fetcher, match_title)
        if found is None:
            return False
        status, total = found
        if not _youranimes_is_finished(status) or total is None:
            return False
        first = self._season_first_episode(sn)
        reached = finale_episode_matches(latest, first, total)
        logger.info(
            "最終話確認：《%s》週期表最新第 %s 集（本季起始 %s）／youranimes %s 共 %s 話 → %s",
            match_title, latest, first, status, total, "已完結" if reached else "尚未到最終話",
        )
        return reached

    def _youranimes_still_airing(self, title: str | None) -> bool:
        """youranimes 確認關卡（使用者 2026-09-29 提議）：沒設 fetcher 或查不到／不確定
        一律當 `False`（不擋），只有明確查到「播映中」才回 `True` 讓這輪暫緩判定完結。"""
        if self._youranimes_fetcher is None or not title:
            return False
        return _youranimes_is_still_airing(self._youranimes_fetcher, title) is True

    def _resolve_display_title(self, sn: int, match_title: str | None) -> str | None:
        """完結通知要顯示的標題——這裡才輪到使用者更名優先（完結通知要用改後的名稱，
        使用者 2026-09-03），跟上面「比對用」的標題是兩件事，不能共用同一個值。"""
        try:
            entry = self._schedule_store.get_entries().get(sn)
        except Exception:  # noqa: BLE001
            entry = None
        if entry is not None and entry.rename:
            return entry.rename
        return match_title

    def _apply_completion(self, sn: int, title: str | None, now_iso: str) -> None:
        """單一 sn 判定完結後的個別狀態處置——退訂／標記、站內通知（每部各自一筆，
        面板要能個別操作）、訂閱者通知。**不**在這裡發站外通知，那個交給
        `_notify_completed_batch()` 這一輪結束後合併一次發送。"""
        action = self._settings.get("completion_action", _DEFAULT_COMPLETION_ACTION)
        if action not in _COMPLETION_ACTIONS:
            action = _DEFAULT_COMPLETION_ACTION

        self._watch.set_completed(sn, now_iso)

        if action == "unsubscribe":
            result = unsubscribe_sn(self._schedule_store, sn)
            if result["removed"] and self._orphan_cleanup is not None:
                try:
                    self._orphan_cleanup(sn)
                except Exception:  # noqa: BLE001
                    logger.exception("completion_watch 自動退訂後清孤兒紀錄失敗（sn=%s）", sn)
            action_taken = "unsubscribe"
        elif action == "mark":
            action_taken = "mark"  # 靠 completed_sns() 讓 custom_schedule 跳過，不動排程
        else:
            action_taken = "none"

        if not self._notifications.has_unresolved_for_sn(sn, "completion"):
            self._notifications.add(
                kind="completion", sn=sn, anime_title=title, action_taken=action_taken
            )

        if self._subscriber_notifier is not None:
            try:
                self._subscriber_notifier.notify_anime_completed(sn, title or f"sn {sn}")
            except Exception:  # noqa: BLE001
                logger.exception("completion_watch 發送訂閱者完結通知失敗（sn=%s）", sn)

        logger.info("番劇完結偵測：sn=%s（%s）處置=%s", sn, title, action)

    def _notify_completed_batch(self, completed: list[tuple[int, str | None]]) -> None:
        """這一輪判定完結的項目（可能不只一部）合併發一則站外通知，格式比照
        `gossip_watch.py` 每日新番通知的可摺疊引用（見 `notify/categories.py`
        `anime_completed` 的預設範本）。"""
        names = [title or f"sn {sn}" for sn, title in completed]
        try:
            send_notification(
                self._notify_store,
                self._settings,
                self._http,
                "anime_completed",
                completed_count=str(len(names)),
                completed_list="\n".join(f"《{name}》" for name in names),
            )
        except Exception:  # noqa: BLE001
            logger.exception("completion_watch 發送完結通知失敗（%s）", names)
