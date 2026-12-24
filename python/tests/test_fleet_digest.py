"""Tests for scripts/fleet_digest.py — the daily fleet health digest / heartbeat.

The script lives in ../scripts (not in the installed package), so we load it by
path. No real network: _latest_run and notify are monkeypatched.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPT = os.path.normpath(
    os.path.join(_HERE, "..", "..", "scripts", "fleet_digest.py")
)


def _load():
    spec = importlib.util.spec_from_file_location("fleet_digest", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


fd = _load()
_NOW = datetime(2026, 7, 1, 0, 0, tzinfo=UTC)

# The autouse fixture below stubs fd._workflow_states for every test; grab the
# real one now so the two tests that exercise it directly aren't testing the stub.
_REAL_WORKFLOW_STATES = fd._workflow_states
_REAL_REPO_INFO = fd._repo_info


@pytest.fixture(autouse=True)
def _isolate_state(tmp_path, monkeypatch):
    """Never touch the repo's real state/ file during tests."""
    monkeypatch.setattr(fd, "_STATE_FILE", str(tmp_path / "fleet_history.json"))


@pytest.fixture(autouse=True)
def _no_network_workflow_states(monkeypatch):
    """main() also asks GitHub for each workflow's on/off state and whether the
    repo is archived. Default both to "couldn't read" so every existing test stays
    offline and behaves exactly as it did before those lookups existed; tests that
    care override them.

    ⚠ 2026-09-07:這裡必須是 None 而不是 {}。改判讀之後 {} 的意思變成「我成功讀到
    清單了,而且裡面一支都沒有」= 每條監控的檔案都不存在,整份 digest 會被判成 off。
    None 才是「沒讀到」,判讀退回 run-based —— 也就是這些測試原本要驗的路徑。"""
    monkeypatch.setattr(fd, "_workflow_states", lambda repo, token: None)
    monkeypatch.setattr(fd, "_repo_info", lambda repo, token: (None, "main", None))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setattr(
        fd.urllib.request,
        "urlopen",
        lambda *a, **k: pytest.fail("unexpected network in fleet digest test"),
    )


def _run(conclusion, mins_ago, url="https://gh/run/1"):
    created = (_NOW - timedelta(minutes=mins_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "conclusion": conclusion,
        "created_at": created,
        "html_url": url,
        "status": "in_progress" if conclusion is None else "completed",
        "run_attempt": 1,
        "id": 1,
        "event": "schedule",
        "head_branch": "main",
    }


def _recent(conclusion, mins_ago, url="https://gh/run/1"):
    """Like _run but anchored to real now — main() measures age against the
    live clock, so its fixtures must be relative to now, not the fixed _NOW."""
    created = (datetime.now(UTC) - timedelta(minutes=mins_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    return {
        "conclusion": conclusion,
        "created_at": created,
        "html_url": url,
        "status": "in_progress" if conclusion is None else "completed",
        "run_attempt": 1,
        "id": 1,
        "event": "schedule",
        "head_branch": "main",
    }


# ── _humanize ────────────────────────────────────────────────────────────────
def test_humanize_scales():
    assert fd._humanize(timedelta(minutes=5)) == "5m"
    assert fd._humanize(timedelta(minutes=59)) == "59m"
    assert fd._humanize(timedelta(hours=3)) == "3h"
    assert fd._humanize(timedelta(hours=47)) == "47h"
    assert fd._humanize(timedelta(days=3)) == "3d"


def test_humanize_exact_unit_boundaries():
    assert fd._humanize(timedelta(minutes=60)) == "1h"
    assert fd._humanize(timedelta(hours=48)) == "2d"


# ── _assess ──────────────────────────────────────────────────────────────────
def test_assess_ok_recent_success():
    a = fd._assess("voc daily", "daily", _run("success", 120), _NOW)
    assert a["kind"] == "ok"
    assert a["url"] == "https://gh/run/1"


def test_assess_failure_is_a_problem_with_link():
    a = fd._assess("th-ops remind", "daily", _run("failure", 180), _NOW)
    assert a["kind"] == "fail"
    assert "失敗" in a["detail"]
    assert a["url"] == "https://gh/run/1"


def test_assess_stale_daily_flagged():
    # 31h old daily run is past the 26h staleness bound -> stale.
    a = fd._assess("voc daily", "daily", _run("success", 31 * 60), _NOW)
    assert a["kind"] == "stale"
    assert "沒動靜" in a["detail"]


def test_assess_fresh_weekly_not_stale():
    # 3 days is fine for a weekly cadence.
    a = fd._assess("GOLD adoption", "weekly", _run("success", 3 * 24 * 60), _NOW)
    assert a["kind"] == "ok"


def test_assess_unknown_when_unreadable():
    a = fd._assess("KaiOS ig-sync", "daily", None, _NOW)
    assert a["kind"] == "unknown"
    assert a["url"] == ""


def test_assess_running_is_not_a_problem():
    # In-progress (conclusion None) means "moving", not a failure.
    assert fd._assess("bot", "frequent", _run(None, 3), _NOW)["kind"] == "ok"


def test_assess_cancelled_is_a_problem():
    # 2026-07-26 反轉先前的判讀(原 test_assess_running_or_cancelled_not_a_problem
    # 把 cancelled 當「還在動」)。理由:job 層 `timeout-minutes` 逾時被殺，
    # conclusion 是 cancelled 而不是 failure。一條每 10 分鐘跑的下載佇列卡到逾時，
    # 對 owner 就是「這輪沒做完工作」，跟失敗同級 —— 而看門狗原本會回報「沒事」。
    # 這正是 media-sorter 管線 2026-07-02～07-26 靜默死 24 天那類事故的同款盲區，
    # 只是這次出現在監控器自己身上。
    a = fd._assess("bot", "frequent", _run("cancelled", 3), _NOW)
    assert a["kind"] == "fail"
    # 措辭要讓「人為按停」和「跑失敗」分得出來，否則 owner 無法判斷該不該動手。
    assert "中止" in a["detail"]


def test_monitored_covers_media_sorter_queue_health():
    # 名單缺口的迴歸釘子:本 repo 曾只監控 media-sorter 的 ytdlp 週檢，沒監控真正的
    # 下載佇列，於是那條管線死 24 天而 digest 全綠。
    #
    # 2026-09-07 換靶不撤哨:collector.yml / ytdlp-weekly-check.yml 都已從該 repo
    # 刪除(下載改走 GAS webhook relay)，哨兵改指向現在真正看佇列健康的
    # backlog-watch.yml。**上面那個教訓沒有過期，所以這支測試不是刪掉而是改指**。
    entries = {(repo, wf) for repo, wf, _name, _cadence in fd.MONITORED}
    assert ("media-sorter", "backlog-watch.yml") in entries, (
        "media-sorter 的佇列健康不在監控名單 —— 它死掉時 digest 會報全綠"
    )
    # 名單指著不存在的檔案 = digest 把「檔案不見了」報成「該跑沒跑」，連喊 21 天。
    for dead in ("collector.yml", "ytdlp-weekly-check.yml"):
        assert ("media-sorter", dead) not in entries, (
            f"{dead} 已從 media-sorter 刪除，留在名單裡只會每天產生一則假 ⏰"
        )


def test_monitored_has_no_deleted_adoption_metrics():
    # 2026-09-30:GOLD / KaiOS 的 adoption-metrics.yml 已從預設分支消失(API 回
    # state=deleted)。留在名單 = 每天一行「名單過期」的 off,永遠不會自己好。
    entries = {(repo, wf) for repo, wf, _name, _cadence in fd.MONITORED}
    for repo in ("GOLD-ContentSystem", "KaiOS-ContentSystem"):
        assert (repo, "adoption-metrics.yml") not in entries, (
            f"{repo}/adoption-metrics.yml 已刪除，不該還在 MONITORED"
        )


def test_monitored_covers_collector_core_bump():
    # 迴歸釘子(2026-07-31):core-bump 是 reusable caller,被呼叫端 timeout 逾時
    # = cancelled、if:failure() 通知免疫;它同時又不在本名單 → 兩層盲區疊加,
    # 「這輪沒開 bump PR」可以無聲無息。caller 端已補 notify-cancelled(collector
    # #91),本名單是第二層,兩層都要在。
    entries = {(repo, wf) for repo, wf, _name, _cadence in fd.MONITORED}
    assert ("collector", "core-bump.yml") in entries, (
        "collector core-bump 不在監控名單 —— 它被中止時 digest 會報全綠"
    )


def test_archived_repo_is_not_monitored():
    # 原本這裡釘的是「ig token 續期必須在名單裡」(2026-07-31)。2026-09-07 該 repo
    # 已 archived —— archived repo 唯讀、GitHub 停止派送排程，卻**不會**把 workflow
    # 的 state 改成 disabled_*(實測 token-refresh.yml 仍回報 active)，所以它只會
    # 靜靜走進 stale 門檻然後每天喊一次假 ⏰。監控一個結構上不可能再跑的排程沒有意義。
    #
    # 這條是弱釘子(釘值)；真正的防線是下面 _assess 的 archived / exists 行為測試 ——
    # 那組保證下一個被封存或被刪掉的目標會「被報出來」而不是「變成假警報」。
    repos = {repo for repo, _wf, _name, _cadence in fd.MONITORED}
    assert "ig-insights-sync" not in repos, (
        "ig-insights-sync 已 archived，留在名單裡每天都會產生假 ⏰"
    )


def test_monitored_covers_fitbit_freshness():
    # 迴歸釘子(2026-09-02):fitbit 的 freshness.yml 是該 repo 唯一雲端看門狗,
    # 紅了只停在 Actions 頁 —— 09-01 紅過兩次、owner 收到零則。該 repo 刻意不放
    # 通知 secret,由本名單讀 run 結論補上最後一哩;cadence 貼著它的每日排程。
    by_key = {(repo, wf): cadence for repo, wf, _name, cadence in fd.MONITORED}
    assert ("fitbit", "freshness.yml") in by_key, (
        "fitbit 新鮮度不在監控名單 —— 攝入停了 owner 不會知道"
    )
    assert by_key[("fitbit", "freshness.yml")] == "daily"


def test_gdrive_audit_registered_as_bi_monthly():
    # 迴歸釘子(2026-08-23):gdrive 的 cron 是 `0 1 1 1,3,5,7,9,11 *`(單數月 1 號),
    # 最長一段 7/1→9/1 = 62 天。先前登記成 monthly(32 天門檻),於是每個週期會有
    # 約 30 天被誤判成 ⏰ stale —— 唯一每天會叫的通道被訓練成可以忽略。
    by_key = {(repo, wf): cadence for repo, wf, _name, cadence in fd.MONITORED}
    assert by_key[("gdrive-organizer", "monthly-drive-audit.yml")] == "bi-monthly", (
        "gdrive 雙月審被登記成別的節奏 —— 節奏比 cron 密就會每輪喊假 stale"
    )
    # 62 天的真實間隔必須還算新鮮,63 天才過期。
    assert (
        fd._assess("gdrive", "bi-monthly", _run("success", 62 * 24 * 60), _NOW)["kind"]
        == "ok"
    )
    assert (
        fd._assess("gdrive", "bi-monthly", _run("success", 64 * 24 * 60), _NOW)["kind"]
        == "stale"
    )


def test_every_monitored_cadence_is_defined():
    # 節奏打錯字會靜靜退回 daily 的 26 小時門檻(_STALE_AFTER.get 的預設值),
    # 對任何比 daily 稀疏的 cron 都等於每天喊假 stale。載入期就該叫,不留到執行期。
    for repo, wf, _name, cadence in fd.MONITORED:
        assert cadence in fd._STALE_AFTER, (
            f"{repo}/{wf} 的節奏 {cadence!r} 沒有 stale 門檻"
        )
        assert cadence in fd._CADENCE_HUMAN, (
            f"{repo}/{wf} 的節奏 {cadence!r} 沒有白話說明"
        )


def test_assess_frequent_stale_when_idle_too_long():
    # A 5-min collector silent for 3h is past its 2h bound.
    a = fd._assess("collector", "frequent", _run("success", 180), _NOW)
    assert a["kind"] == "stale"


def test_assess_exact_stale_boundary_is_still_fresh():
    a = fd._assess("voc daily", "daily", _run("success", 26 * 60), _NOW)
    assert a["kind"] == "ok"


# ── main() message composition ───────────────────────────────────────────────
def _capture_notify(monkeypatch):
    box = {}
    monkeypatch.setattr(
        fd, "notify", lambda text: box.__setitem__("text", text) or True
    )
    return box


def test_main_all_green_is_one_reassuring_line(monkeypatch):
    monkeypatch.setenv("FLEET_READ_TOKEN", "x")
    monkeypatch.setattr(
        fd, "_latest_run", lambda r, w, t, *_scope: (_recent("success", 10), None)
    )
    box = _capture_notify(monkeypatch)
    assert fd.main() == 0
    text = box["text"]
    assert "自然排程紀錄未見異常" in text
    assert "👇" not in text  # no problem list when all green
    assert "沒來" in text  # heartbeat footer present


def test_main_lists_only_problems(monkeypatch):
    monkeypatch.setenv("FLEET_READ_TOKEN", "x")

    def fake_latest(repo, wf, token, *_scope):
        # Make exactly one monitored entry fail; the rest succeed (fresh).
        if repo == "th-ops" and wf == "remind.yml":
            return (_recent("failure", 10, url="https://gh/run/BAD"), None)
        return (_recent("success", 10), None)

    monkeypatch.setattr(fd, "_latest_run", fake_latest)
    box = _capture_notify(monkeypatch)
    assert fd.main() == 0
    text = box["text"]
    assert "要你看一下" in text
    assert "th-ops remind" in text
    assert "https://gh/run/BAD" in text
    # the other N-1 are summarized, not listed
    assert f"其他 {len(fd.MONITORED) - 1} 個自然排程未見異常" in text


def test_main_degraded_reads_do_not_fake_all_green(monkeypatch):
    # (a) honesty: if most reads fail on auth, say so — never imply health.
    monkeypatch.setenv("FLEET_READ_TOKEN", "x")
    monkeypatch.setattr(fd, "_latest_run", lambda r, w, t, *_scope: (None, "auth"))
    box = _capture_notify(monkeypatch)
    assert fd.main() == 0
    text = box["text"]
    assert "自然排程紀錄未見異常" not in text
    assert "報不準" in text and "FLEET_READ_TOKEN" in text
    # history must NOT be written on a degraded run
    assert not os.path.exists(fd._STATE_FILE)


def test_main_degrades_at_exactly_half_blind_reads(monkeypatch):
    monkeypatch.setenv("FLEET_READ_TOKEN", "x")
    calls = {"n": 0}

    def half_blind(repo, wf, token, *_scope):
        calls["n"] += 1
        if calls["n"] <= len(fd.MONITORED) // 2:
            return (None, "auth")
        return (_recent("success", 10), None)

    monkeypatch.setattr(fd, "_latest_run", half_blind)
    monkeypatch.setattr(
        fd,
        "_save_history",
        lambda hist: (_ for _ in ()).throw(
            AssertionError("history must stay untouched")
        ),
    )
    box = _capture_notify(monkeypatch)
    assert fd.main() == 0
    assert "報不準" in box["text"]


def test_main_streak_suffix_from_history(monkeypatch):
    # History contains daily observations, potentially of the very same run.
    monkeypatch.setenv("FLEET_READ_TOKEN", "x")
    monkeypatch.setattr(
        fd, "_load_history", lambda: {"th-ops/remind.yml": ["fail", "fail"]}
    )

    def fake_latest(repo, wf, token, *_scope):
        if repo == "th-ops" and wf == "remind.yml":
            return (_recent("failure", 10), None)
        return (_recent("success", 10), None)

    monkeypatch.setattr(fd, "_latest_run", fake_latest)
    box = _capture_notify(monkeypatch)
    assert fd.main() == 0
    assert "最近 3 則早報皆列此狀態，非執行次數" in box["text"]  # 2 prior + today


def test_streak_suffix_reports_exactly_two_days():
    assert (
        fd._streak_suffix(["fail"], "fail") == "(最近 2 則早報皆列此狀態，非執行次數)"
    )


def test_streak_suffix_does_not_claim_first_occurrence():
    assert fd._streak_suffix(["ok"], "fail") == "(狀態與上次早報不同)"


def test_main_green_streak_shown_when_long(monkeypatch):
    monkeypatch.setenv("FLEET_READ_TOKEN", "x")
    monkeypatch.setattr(
        fd, "_load_history", lambda: {"_fleet": ["green", "green", "green"]}
    )
    monkeypatch.setattr(
        fd, "_latest_run", lambda r, w, t, *_scope: (_recent("success", 10), None)
    )
    box = _capture_notify(monkeypatch)
    assert fd.main() == 0
    assert "連續 4 天未見排程警訊" in box["text"]  # 3 prior + today


def test_main_history_is_idempotent_within_a_day(monkeypatch):
    # A second same-day run (agent test / workflow_dispatch) must still SEND but
    # must NOT append another sample — else streak/flapping memory inflates.
    monkeypatch.setenv("FLEET_READ_TOKEN", "x")
    monkeypatch.setattr(
        fd, "_latest_run", lambda r, w, t, *_scope: (_recent("success", 10), None)
    )
    _capture_notify(monkeypatch)
    key = f"{fd.MONITORED[0][0]}/{fd.MONITORED[0][1]}"

    assert fd.main() == 0
    assert len(fd._load_history()[key]) == 1  # recorded once
    assert fd.main() == 0  # same-day re-run
    hist = fd._load_history()
    assert len(hist[key]) == 1  # not doubled
    assert hist["_last_date"]  # stamped for the idempotency guard


def test_main_degraded_when_no_pat(monkeypatch):
    monkeypatch.delenv("FLEET_READ_TOKEN", raising=False)
    box = _capture_notify(monkeypatch)
    assert fd.main() == 0
    assert "看不到各 repo" in box["text"]


@pytest.mark.parametrize("branch", ["missing_pat", "auth_reads"])
@pytest.mark.parametrize("outcome", ["accepted", "forbidden", "missing_credentials"])
def test_degraded_status_reflects_actual_notification_result(
    monkeypatch, capsys, branch, outcome
):
    from unittest.mock import MagicMock, Mock

    import kai_notify

    if branch == "missing_pat":
        monkeypatch.delenv("FLEET_READ_TOKEN", raising=False)
    else:
        monkeypatch.setenv("FLEET_READ_TOKEN", "fake-read-token")
    monkeypatch.setenv("KAI_NOTIFY_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("KAI_NOTIFY_CHAT_ID", "fake-chat")
    if outcome == "missing_credentials":
        monkeypatch.delenv("KAI_NOTIFY_BOT_TOKEN")
    lookups = Mock(return_value=(None, "auth"))
    save = Mock(side_effect=AssertionError("degraded scans must not update history"))
    load = Mock(side_effect=AssertionError("degraded scans must not load history"))
    monkeypatch.setattr(fd, "_latest_run", lookups)
    monkeypatch.setattr(fd, "_save_history", save)
    monkeypatch.setattr(fd, "_load_history", load)
    monkeypatch.setattr(fd, "notify", kai_notify.notify)
    requests = []

    def transport(request, timeout=None):
        requests.append(request)
        if outcome == "forbidden":
            raise kai_notify.urllib.error.HTTPError(
                "fake-url",
                403,
                "Forbidden",
                {},
                io.BytesIO(b'{"description":"Forbidden"}'),
            )
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"ok":true}'
        return response

    sleep = Mock(side_effect=AssertionError("these sends must not retry"))
    monkeypatch.setattr(kai_notify.urllib.request, "urlopen", transport)
    monkeypatch.setattr(kai_notify.time, "sleep", sleep)
    assert fd.main() == 0
    output = capsys.readouterr().out
    if outcome == "accepted":
        assert "sent" in output
        assert "skipped/failed" not in output
    else:
        assert "sent degraded heartbeat" not in output
        assert "sent honest warning" not in output
        assert "skipped/failed (fail-soft)" in output
    if branch == "auth_reads":
        assert "history untouched" in output
        assert lookups.call_count == len(fd.MONITORED)
    else:
        lookups.assert_not_called()
    assert len(requests) == (0 if outcome == "missing_credentials" else 1)
    if requests:
        payload = json.loads(requests[0].data)
        assert ("看不到各 repo" if branch == "missing_pat" else "只讀到") in payload[
            "text"
        ]
    sleep.assert_not_called()
    load.assert_not_called()
    save.assert_not_called()


# ── _transitions / _is_flapping / _recovered ─────────────────────────────────
def test_transitions_counts_health_flips():
    assert fd._transitions(["ok", "ok", "ok"]) == 0
    assert fd._transitions(["ok", "fail", "ok"]) == 2
    assert fd._transitions(["ok", "fail", "ok", "fail"]) == 3
    # 'unknown' is neutral — a blind day neither starts nor breaks a run.
    assert fd._transitions(["ok", "unknown", "ok"]) == 0
    assert fd._transitions(["ok", "unknown", "fail"]) == 1


def test_is_flapping_needs_real_oscillation():
    # one clean incident (down then back up) is NOT flapping
    assert fd._is_flapping(["ok", "ok", "fail"], "ok") is False
    # genuine oscillation over >=4 samples IS flapping
    assert fd._is_flapping(["ok", "fail", "ok"], "fail") is True
    # too little history can't false-positive
    assert fd._is_flapping(["fail"], "ok") is False


def test_recovered_only_from_real_breakage():
    assert fd._recovered(["fail"], "ok") is True
    assert fd._recovered(["stale"], "ok") is True
    # readable-again after a blind day is not a recovery
    assert fd._recovered(["unknown"], "ok") is False
    # still broken today is not a recovery
    assert fd._recovered(["fail"], "fail") is False
    # no history -> nothing to recover from
    assert fd._recovered([], "ok") is False


def test_main_reports_recovery_even_when_all_green(monkeypatch):
    # yesterday th-ops failed; today it's green -> a recovery line, not silence.
    monkeypatch.setenv("FLEET_READ_TOKEN", "x")
    monkeypatch.setattr(
        fd, "_load_history", lambda: {"th-ops/remind.yml": ["fail", "fail"]}
    )
    monkeypatch.setattr(
        fd, "_latest_run", lambda r, w, t, *_scope: (_recent("success", 10), None)
    )
    box = _capture_notify(monkeypatch)
    assert fd.main() == 0
    text = box["text"]
    assert "恢復了" in text
    assert "th-ops remind" in text
    assert (
        "自然排程紀錄未見異常" not in text
    )  # a recovery is news, not a plain all-green


def test_main_flags_flapping_cron_even_when_ok_today(monkeypatch):
    monkeypatch.setenv("FLEET_READ_TOKEN", "x")
    # oscillating history ending on ok yesterday too -> not a recovery, purely
    # the flapping signal.
    monkeypatch.setattr(
        fd,
        "_load_history",
        lambda: {"benchmark-radar/radar-watchdog.yml": ["fail", "ok", "fail", "ok"]},
    )
    monkeypatch.setattr(
        fd, "_latest_run", lambda r, w, t, *_scope: (_recent("success", 10), None)
    )
    box = _capture_notify(monkeypatch)
    assert fd.main() == 0
    assert "反覆" in box["text"]
    assert "radar watchdog" in box["text"]
    assert "恢復了" not in box["text"]  # ok yesterday too -> not a recovery


def test_main_tags_flapping_on_a_current_problem(monkeypatch):
    monkeypatch.setenv("FLEET_READ_TOKEN", "x")
    monkeypatch.setattr(
        fd,
        "_load_history",
        lambda: {"th-ops/remind.yml": ["fail", "ok", "fail", "ok"]},
    )

    def fake_latest(repo, wf, token, *_scope):
        if repo == "th-ops" and wf == "remind.yml":
            return (_recent("failure", 10), None)
        return (_recent("success", 10), None)

    monkeypatch.setattr(fd, "_latest_run", fake_latest)
    box = _capture_notify(monkeypatch)
    assert fd.main() == 0
    assert "時好時壞" in box["text"]


# ── workflow 開關狀態(active / disabled_manually / disabled_inactivity)─────────
#
# 真事故:2026-08-01 owner 裁示停掉 th-customs-scan/scan.yml(MOC open-data API
# 對外關閉,每月只是燒 runner 到逾時)。停用的 workflow 不會再產生新 run,所以它
# 最後一次 run 的結論(07-25 cancelled)被永遠凍結,digest 於是每天回報
# 「❌ th-customs 月掃 — 被中止(連 N 天)」,天數還一直長。它沒壞,是被關掉了。
def test_assess_manually_disabled_is_not_a_failure():
    a = fd._assess(
        "th-customs 月掃",
        "monthly",
        _run("cancelled", 8 * 24 * 60),
        _NOW,
        "disabled_manually",
    )
    assert a["kind"] == "off"
    assert "停用" in a["detail"]


def test_assess_disabled_beats_a_frozen_bad_run():
    """開關狀態要先於 run 判讀 —— 否則凍結的舊 run 會蓋過「它已經關了」。"""
    stale_fail = _run("failure", 400 * 24 * 60)  # 又老又紅
    assert (
        fd._assess("x", "daily", stale_fail, _NOW, "disabled_manually")["kind"] == "off"
    )
    # 沒有 state 資訊時(讀不到 workflow 清單)行為完全不變 —— 這是 fail-soft 的底線
    assert fd._assess("x", "daily", stale_fail, _NOW, None)["kind"] == "fail"


# ── 名單腐爛:目標被刪掉 / repo 被封存 ────────────────────────────────────────
#
# 真事故(2026-09-07 實測):media-sorter 的 collector.yml 與 ytdlp-weekly-check.yml
# 都已從 repo 刪除(下載改走 GAS webhook relay,最後一次 collector run 是 08-29),
# 但 MONITORED 還指著它們。digest 於是把「這個檔案不存在」報成 ⏰ 該跑沒跑,
# 連續 12～21 天,「後端一切正常」整整 13 天不可能出現。
# 同期 ig-insights-sync 被 archived,GitHub 停止派送排程卻不改 workflow 的 state
# (token-refresh.yml 至今仍是 active),所以 disabled_* 那層完全接不住。
def test_assess_deleted_workflow_is_not_a_failure():
    """名單指著一個已經不存在的檔案 —— 那是名單過期,不是 cron 壞掉。"""
    stale = _run(
        "success", 400 * 24 * 60
    )  # 又老(GitHub 會保留已刪 workflow 的 run 歷史)
    a = fd._assess(
        "media-sorter collector", "frequent", stale, _NOW, None, exists=False
    )
    assert a["kind"] == "off", "檔案不存在被報成該跑沒跑 = 每天一則假警報"
    assert "不在 repo 裡" in a["detail"]


def test_assess_unreadable_workflow_list_is_not_deleted():
    """**本組最重要的一條**:exists=None(沒讀到清單)絕不可以被當成 exists=False
    (讀到了、裡面沒有它)。把自己的失明報成全世界的死亡,是看門狗最不能犯的錯 ——
    一次網路抖動就會讓整份 digest 變成「所有 cron 都消失了」。"""
    stale = _run("success", 400 * 24 * 60)
    a = fd._assess("x", "daily", stale, _NOW, None, exists=None)
    assert a["kind"] == "stale", "讀不到清單時判讀必須原樣退回 run-based"


def test_assess_archived_repo_is_not_a_failure():
    """archived repo 唯讀、排程不再派送,但 workflow 的 state 仍是 active ——
    這是 disabled_* 接不住、只能靠 repo 層判斷的一類。"""
    stale = _run("success", 30 * 24 * 60)
    a = fd._assess("ig token 續期", "weekly", stale, _NOW, "active", archived=True)
    assert a["kind"] == "off"
    assert "封存" in a["detail"]


def test_assess_archived_beats_everything_else():
    """repo 層的封存要先於 workflow 層的 state 與 run —— 否則凍結的舊 run 會蓋過它。"""
    stale_fail = _run("failure", 400 * 24 * 60)
    assert (
        fd._assess("x", "daily", stale_fail, _NOW, "active", archived=True)["kind"]
        == "off"
    )
    # 反向:沒封存(False)或讀不到(None)時,行為完全不變
    for archived in (False, None):
        assert (
            fd._assess("x", "daily", stale_fail, _NOW, "active", archived=archived)[
                "kind"
            ]
            == "fail"
        ), f"archived={archived} 不該改變判讀"


def test_deleted_and_archived_still_get_a_line_every_day():
    """honesty 不變式:可以不喊狼,不可以假裝那條 cron 不存在。
    兩者都判 off —— off 不進「要你看一下」的計數,但每天照列在「另外」區塊。"""
    stale = _run("success", 400 * 24 * 60)
    gone = fd._assess("a", "daily", stale, _NOW, None, exists=False)
    arch = fd._assess("b", "daily", stale, _NOW, "active", archived=True)
    for a in (gone, arch):
        assert a["kind"] == "off"
        assert a["kind"] in fd._NEUTRAL_KINDS, "off 必須是中性 kind,不計入健康趨勢"


def test_assess_inactivity_disabled_is_loud():
    """GitHub 會把「repo 太久沒動靜」的排程自動關掉,而且不通知任何人 ——
    這是真的靜默死亡,跟人為停用必須分開報,不可以一起被靜音。"""
    a = fd._assess("某條月排程", "monthly", None, _NOW, "disabled_inactivity")
    assert a["kind"] == "fail"
    assert "自動停用" in a["detail"]


def test_neutral_kinds_do_not_look_like_instability():
    """被關掉的那幾天不算「時好時壞」—— 它根本沒在跑,沒有擺盪可言。"""
    assert fd._is_flapping(["ok", "off", "off", "off"], "ok") is False
    # 真的擺盪還是要抓到(對照組,證明上面不是因為函式壞了才回 False)
    assert fd._is_flapping(["ok", "fail", "ok", "fail"], "ok") is True


def _all_success_except_disabled(monkeypatch, disabled_repo, disabled_wf, state):
    monkeypatch.setenv("FLEET_READ_TOKEN", "x")
    monkeypatch.setattr(
        fd,
        "_latest_run",
        lambda r, w, t, *_scope: (
            (_recent("cancelled", 10), None)
            if (r, w) == (disabled_repo, disabled_wf)
            else (_recent("success", 10), None)
        ),
    )

    def _states(repo, token):
        # 從 MONITORED 推導,不手寫清單:2026-09-07 起「讀到了、裡面沒有它」
        # 就是「這支被刪了」,所以少列一支等於把它判成消失。
        out = {wf: "active" for r, wf, _n, _c in fd.MONITORED if r == repo}
        if repo == disabled_repo:
            out[disabled_wf] = state
        return fd._WorkflowListing(out, True)

    monkeypatch.setattr(
        fd,
        "_workflow_states",
        _states,
    )


def test_main_disabled_workflow_is_shown_but_not_counted_as_a_problem(monkeypatch):
    repo, wf = "th-customs-scan", "scan.yml"
    assert (repo, wf) in [(r, w) for r, w, _n, _c in fd.MONITORED], "監測名單前提變了"
    _all_success_except_disabled(monkeypatch, repo, wf, "disabled_manually")
    box = _capture_notify(monkeypatch)
    assert fd.main() == 0
    text = box["text"]

    # 不喊狼:它不該出現在「要你看一下」的清單裡
    assert "要你看一下" not in text
    # 但也不准消失 —— 每天照列一行,owner 才不會忘了有這條 cron 被關著
    assert "th-customs 月掃" in text and "🔕" in text
    # 停用項不列入「首輪回報成功」的概括。
    assert "個自然排程首輪回報成功" not in text


def test_main_inactivity_disabled_still_demands_attention(monkeypatch):
    """反向:GitHub 自動關掉的排程必須留在「要你看一下」裡。
    這條和上一條共用同一個 code path,只差 state 字串 —— 一起釘才擋得住
    「乾脆把所有 disabled_* 都靜音」這種看似合理的簡化。"""
    repo, wf = "th-customs-scan", "scan.yml"
    _all_success_except_disabled(monkeypatch, repo, wf, "disabled_inactivity")
    box = _capture_notify(monkeypatch)
    assert fd.main() == 0
    text = box["text"]
    assert "要你看一下" in text
    assert "th-customs 月掃" in text and "自動停用" in text


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def test_workflow_states_maps_basename_to_state(monkeypatch):
    """回傳要以檔名為鍵(MONITORED 存的是檔名,API 給的是 .github/workflows/x.yml)。"""
    captured = {}
    payload = {
        "workflows": [
            {"path": ".github/workflows/scan.yml", "state": "disabled_manually"},
            {"path": ".github/workflows/ci.yml", "state": "active"},
            {"path": "", "state": "active"},  # 殘缺條目要被跳過
            {"path": ".github/workflows/x.yml"},  # 沒 state 也跳過
        ]
    }

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        return _FakeResp(payload)

    monkeypatch.setattr(fd.urllib.request, "urlopen", fake_urlopen)
    out = _REAL_WORKFLOW_STATES("th-customs-scan", "tok")
    assert out == fd._WorkflowListing(
        {"scan.yml": "disabled_manually", "ci.yml": "active"}, False
    )
    assert "th-customs-scan" in captured["url"]


def test_workflow_states_is_fail_soft(monkeypatch):
    """讀不到就回 None,讓判讀退回原本行為 —— 絕不能讓整份摘要死掉。

    ⚠ 2026-09-07 從 `{}` 改成 `None`,而且這個差別是承重的:這份清單同時是
    「這支 workflow 還在不在 repo 裡」的唯一依據。回 `{}` 的話,一次網路失敗
    就等於宣告「這個 repo 一支 workflow 都沒有」= 每條監控都被判成檔案不見了。
    看門狗把自己的失明報成全世界的死亡,比不報還糟。"""

    def boom(req, timeout=None):
        raise OSError("network down")

    monkeypatch.setattr(fd.urllib.request, "urlopen", boom)
    assert _REAL_WORKFLOW_STATES("any", "tok") is None
    assert _REAL_WORKFLOW_STATES("any", "tok") != {}, (
        "回 {} 會被判讀成『讀到了、這個 repo 沒有任何 workflow』"
    )


def test_save_history_is_fail_soft(monkeypatch):
    monkeypatch.setattr(fd.os, "makedirs", lambda *a, **k: None)
    monkeypatch.setattr(
        "builtins.open", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full"))
    )
    fd._save_history({"x": ["ok"]})


def test_latest_run_reads_workflow_runs_and_uses_first(monkeypatch):
    payload = {
        "workflow_runs": [
            {"id": 2, "event": "schedule", "head_branch": "main", "run_attempt": 1},
            {"id": 1, "event": "schedule", "head_branch": "main", "run_attempt": 1},
        ]
    }
    monkeypatch.setattr(
        fd.urllib.request, "urlopen", lambda *a, **k: _FakeResp(payload)
    )
    run, err = fd._latest_run("repo", "ci.yml", "tok", "schedule", "main")
    assert err is None
    assert run == payload["workflow_runs"][0]


def _raise_http(code, headers=None):
    raise fd.urllib.error.HTTPError(
        "url", code, "error", headers or {}, io.BytesIO(b"{}")
    )


def test_latest_run_classifies_403_auth(monkeypatch):
    monkeypatch.setattr(fd.urllib.request, "urlopen", lambda *a, **k: _raise_http(403))
    assert fd._latest_run("repo", "ci.yml", "tok", "schedule", "main") == (None, "auth")


def test_latest_run_classifies_403_rate_limit(monkeypatch):
    monkeypatch.setattr(
        fd.urllib.request,
        "urlopen",
        lambda *a, **k: _raise_http(403, {"x-ratelimit-remaining": "0"}),
    )
    assert fd._latest_run("repo", "ci.yml", "tok", "schedule", "main") == (
        None,
        "ratelimit",
    )


def test_latest_run_classifies_429_rate_limit(monkeypatch):
    monkeypatch.setattr(fd.urllib.request, "urlopen", lambda *a, **k: _raise_http(429))
    assert fd._latest_run("repo", "ci.yml", "tok", "schedule", "main") == (
        None,
        "ratelimit",
    )


def test_latest_run_is_fail_soft_on_plain_oserror(monkeypatch):
    monkeypatch.setattr(
        fd.urllib.request,
        "urlopen",
        lambda *a, **k: (_ for _ in ()).throw(OSError("socket closed")),
    )
    assert fd._latest_run("repo", "ci.yml", "tok", "schedule", "main") == (
        None,
        "network",
    )


def test_monitored_covers_av_health():
    # 迴歸釘子(2026-09-03):AV/health.yml 是該 repo 唯一的感測器,repo 刻意不放通知
    # secret,由本名單讀 run 結論補最後一哩;cadence 貼著它的週一排程。
    by_key = {(repo, wf): cadence for repo, wf, _name, cadence in fd.MONITORED}
    assert ("AV", "health.yml") in by_key, (
        "AV health 不在監控名單 —— 感測器紅了 owner 不會知道"
    )
    assert by_key[("AV", "health.yml")] == "weekly"


def _polling_scenario(monkeypatch, *, delays=None, default_delay=0, error=None):
    """Exercise the real serial lookup helpers without network or wall-clock waits."""
    box = {"now": 0.0, "calls": [], "sent": [], "saved": []}
    prior = {"_last_date": "2000-01-01", "_fleet": ["green"]}
    box["history"] = prior
    monkeypatch.setenv("FLEET_READ_TOKEN", "synthetic-token")
    # Replace the module binding, not the shared time module used by other tests.
    monkeypatch.setattr(
        fd, "time", SimpleNamespace(monotonic=lambda: box["now"]), raising=False
    )
    monkeypatch.setattr(fd, "_workflow_states", _REAL_WORKFLOW_STATES)
    monkeypatch.setattr(fd, "_repo_info", _REAL_REPO_INFO)
    monkeypatch.setattr(fd, "_load_history", lambda: prior)
    monkeypatch.setattr(fd, "_save_history", lambda hist: box["saved"].append(hist))
    monkeypatch.setattr(
        fd, "notify", lambda text: box["sent"].append((box["now"], text)) or True
    )

    def fake_urlopen(req, timeout):
        assert timeout == 15  # The repair must keep the existing per-request timeout.
        box["calls"].append(req.full_url)
        box["now"] += (delays or {}).get(len(box["calls"]), default_delay)
        # With no default-branch metadata we correctly skip run requests.
        # Model successful (slow) metadata plus timing-out required run reads.
        if error == "timeout" and "/runs?" in req.full_url:
            raise TimeoutError("synthetic timeout")
        if error == "auth":
            _raise_http(401)
        repo = req.full_url.split("/repos/pei760730/", 1)[1].split("/", 1)[0]
        if "/runs?" in req.full_url:
            return _FakeResp({"workflow_runs": [_recent("success", 1)]})
        if "/actions/workflows?" in req.full_url:
            return _FakeResp(
                {
                    "workflows": [
                        {"path": f".github/workflows/{wf}", "state": "active"}
                        for r, wf, _name, _cadence in fd.MONITORED
                        if r == repo
                    ]
                }
            )
        return _FakeResp({"archived": False, "default_branch": "main"})

    monkeypatch.setattr(fd.urllib.request, "urlopen", fake_urlopen)
    return box


def _assert_incomplete_poll(box):
    assert len(box["sent"]) == 1
    at, text = box["sent"][0]
    assert at < 600, f"heartbeat arrived at {at}s, after the job deadline"
    assert "掃描未完成" in text and "報不準" in text
    assert "自然排程紀錄未見異常" not in text and "PAT 可能失效" not in text
    assert box["saved"] == []
    assert box["history"] == {"_last_date": "2000-01-01", "_fleet": ["green"]}


def test_polling_all_slow_sends_before_job_deadline(monkeypatch):
    box = _polling_scenario(monkeypatch, default_delay=15, error="timeout")
    assert fd.main() == 0
    _assert_incomplete_poll(box)
    assert box["now"] <= 480
    assert len(box["calls"]) < 2 * len({r for r, *_ in fd.MONITORED}) + len(
        fd.MONITORED
    )


@pytest.mark.parametrize("elapsed", [464.999, 465.0, 465.001, 480.0])
def test_polling_reserves_a_full_request_timeout(monkeypatch, elapsed):
    # A clock jump during a read represents time already consumed; admission
    # depends on remaining budget, not a claim that socket reads are hard-bounded.
    box = _polling_scenario(monkeypatch, delays={1: elapsed})
    assert fd.main() == 0
    if elapsed > 465:
        assert len(box["calls"]) == 1  # Do not start the first archive query.
        _assert_incomplete_poll(box)
    else:
        assert len(box["calls"]) > 1  # Exactly 15 seconds remaining is sufficient.
        assert len(box["sent"]) == 1 and "掃描未完成" not in box["sent"][0][1]


def test_polling_checks_budget_after_archive_read(monkeypatch):
    box = _polling_scenario(monkeypatch, delays={2: 466})
    assert fd.main() == 0
    assert len(box["calls"]) == 2  # No next repository's workflow query.
    _assert_incomplete_poll(box)


def test_polling_partial_success_does_not_advance_history(monkeypatch):
    metadata_reads = 2 * len({r for r, *_ in fd.MONITORED})
    box = _polling_scenario(monkeypatch, delays={metadata_reads + 1: 466})
    assert fd.main() == 0
    assert len(box["calls"]) == metadata_reads + 1
    assert "/runs?" in box["calls"][-1]  # One successful run was read.
    _assert_incomplete_poll(box)


def test_polling_fast_success_keeps_normal_digest(monkeypatch):
    box = _polling_scenario(monkeypatch, default_delay=1)
    assert fd.main() == 0
    assert len(box["sent"]) == 1 and "掃描未完成" not in box["sent"][0][1]
    assert len(box["saved"]) == 1


def test_polling_auth_failure_keeps_existing_degraded_message(monkeypatch):
    box = _polling_scenario(monkeypatch, error="auth")
    assert fd.main() == 0
    assert len(box["sent"]) == 1 and "PAT 可能失效" in box["sent"][0][1]
    assert box["saved"] == []


def test_polling_missing_token_skips_all_queries(monkeypatch):
    box = _polling_scenario(monkeypatch)
    monkeypatch.delenv("FLEET_READ_TOKEN")
    assert fd.main() == 0
    assert box["calls"] == []
    assert len(box["sent"]) == 1 and "FLEET_READ_TOKEN" in box["sent"][0][1]
    assert box["saved"] == []


def test_polling_failed_notification_remains_fail_soft(monkeypatch, capsys):
    box = _polling_scenario(monkeypatch, default_delay=15, error="timeout")

    def failed_notify(text):
        box["sent"].append((box["now"], text))
        return False

    monkeypatch.setattr(fd, "notify", failed_notify)
    assert fd.main() == 0
    _assert_incomplete_poll(box)
    assert "skipped/failed" in capsys.readouterr().out


def test_collector_cadence_matches_heartbeat_alert_not_requested_cron():
    cadence = next(
        c
        for repo, wf, _, c in fd.MONITORED
        if (repo, wf) == ("collector", "collect.yml")
    )
    assert cadence == "collector-drain"
    assert fd._STALE_AFTER[cadence] == timedelta(hours=18)
    for minutes in (4 * 60, 10 * 60, 18 * 60):
        assert (
            fd._assess("collector", cadence, _run("success", minutes), _NOW)["kind"]
            == "ok"
        )
    assert (
        fd._assess("collector", cadence, _run("success", 18 * 60 + 1), _NOW)["kind"]
        == "stale"
    )


@pytest.mark.parametrize("conclusion", ["failure", "cancelled"])
@pytest.mark.parametrize("minutes", [1, 4 * 60, 19 * 60])
def test_collector_failures_are_not_hidden_by_longer_freshness(conclusion, minutes):
    assert (
        fd._assess("collector", "collector-drain", _run(conclusion, minutes), _NOW)[
            "kind"
        ]
        == "fail"
    )


def test_other_cadence_thresholds_are_unchanged():
    assert fd._STALE_AFTER["frequent"] == timedelta(hours=2)
    assert fd._STALE_AFTER["daily"] == timedelta(hours=26)
    assert fd._STALE_AFTER["weekly"] == timedelta(days=8)
    assert fd._STALE_AFTER["monthly"] == timedelta(days=32)
    assert fd._STALE_AFTER["bi-monthly"] == timedelta(days=63)


@pytest.mark.parametrize("cadence", list(fd._STALE_AFTER))
@pytest.mark.parametrize("minutes", [1, 100 * 24 * 60])
def test_assess_timed_out_is_failure_even_when_stale(cadence, minutes):
    result = fd._assess("bot", cadence, _run("timed_out", minutes), _NOW)
    assert result["kind"] == "fail"
    assert result["name"] == "bot"
    assert result["url"] == "https://gh/run/1"
    assert "逾時" in result["detail"]
    assert "人為" not in result["detail"]
    assert result["detail"] not in [
        fd._assess("bot", cadence, _run(c, minutes), _NOW)["detail"]
        for c in ("failure", "cancelled")
    ]


def test_assess_timed_out_with_unreadable_age():
    run = _run("timed_out", 1)
    run["created_at"] = "invalid"
    result = fd._assess("bot", "daily", run, _NOW)
    assert result["kind"] == "fail"
    assert result["detail"].startswith("?前")


@pytest.mark.parametrize(
    "kwargs,kind,detail",
    [
        ({"archived": True}, "off", "封存"),
        ({"exists": False}, "off", "不在 repo"),
        ({"state": "disabled_manually"}, "off", "被停用中"),
        ({"state": "disabled_inactivity"}, "fail", "自動停用"),
    ],
)
def test_assess_timed_out_preserves_workflow_precedence(kwargs, kind, detail):
    result = fd._assess("bot", "daily", _run("timed_out", 1), _NOW, **kwargs)
    assert result["kind"] == kind
    assert detail in result["detail"]
    assert result["url"] == ""


@pytest.mark.parametrize("conclusion", ["success", None, "neutral", "skipped", "stale"])
@pytest.mark.parametrize("cadence", list(fd._STALE_AFTER))
def test_other_conclusions_keep_freshness_boundary(conclusion, cadence):
    minutes = int(fd._STALE_AFTER[cadence].total_seconds() / 60)
    for age, expected in ((minutes, "ok"), (minutes + 1, "stale")):
        result = fd._assess("bot", cadence, _run(conclusion, age), _NOW)
        assert result["kind"] == expected


def test_main_timed_out_never_claims_all_green(monkeypatch):
    monkeypatch.setenv("FLEET_READ_TOKEN", "x")
    monkeypatch.setattr(
        fd,
        "_latest_run",
        lambda r, w, t, *_scope: (
            _recent("timed_out" if r == "collector" else "success", 1),
            None,
        ),
    )
    box = _capture_notify(monkeypatch)
    assert fd.main() == 0
    assert "自然排程紀錄未見異常" not in box["text"]
    assert "要你看一下" in box["text"]
    assert "逾時" in box["text"]
    assert "https://gh/run/1" in box["text"]


@pytest.mark.parametrize("minutes", [1, 48 * 60])
def test_main_action_required_reports_the_run_and_records_a_problem(
    monkeypatch, minutes
):
    repo, wf, name = "example", "daily.yml", "每日檢查"
    run = {**_recent("action_required", minutes), "status": "completed"}
    monkeypatch.setenv("FLEET_READ_TOKEN", "x")
    monkeypatch.setattr(fd, "MONITORED", [(repo, wf, name, "daily")])
    monkeypatch.setattr(fd, "_latest_run", lambda *args: (run, None))
    box = _capture_notify(monkeypatch)

    assert fd.main() == 0
    assert "自然排程紀錄未見異常" not in box["text"]
    assert "1 個要你看一下" in box["text"]
    assert name in box["text"] and "需要人工處理" in box["text"]
    assert run["html_url"] in box["text"]
    history = fd._load_history()
    assert history[f"{repo}/{wf}"] == ["fail"]
    assert history["_fleet"] == ["problem"]


# Natural evidence is filtered by GitHub and verified again at the local boundary.
_DEFAULT = "release/stable"
_SCHEDULE = "schedule"
_DISPATCH = "workflow_dispatch"


def _evidence(
    conclusion,
    minutes=1,
    *,
    event=_SCHEDULE,
    branch=_DEFAULT,
    attempt=1,
    run_id=42,
    status=None,
):
    run = _recent(conclusion, minutes, url=f"https://gh/run/{run_id}")
    run.update(
        id=run_id,
        run_attempt=attempt,
        event=event,
        head_branch=branch,
        head_sha="a" * 40,
        status=status or run["status"],
    )
    return run


def _evidence_scenario(
    monkeypatch,
    *,
    scheduled=(),
    dispatch=(),
    originals=None,
    branch=_DEFAULT,
    archived=False,
    state="active",
    schedule_cost=0,
    workflow_payload=None,
):
    box = {"calls": [], "messages": [], "clock": 0.0}
    monkeypatch.setenv("FLEET_READ_TOKEN", "synthetic-token")
    monkeypatch.setattr(fd, "MONITORED", [("sample", "work.yml", "樣本", "daily")])
    monkeypatch.setattr(fd, "_DISPATCH_EQUALS_SCHEDULE", {"sample/work.yml"})
    monkeypatch.setattr(fd, "_workflow_states", _REAL_WORKFLOW_STATES)
    monkeypatch.setattr(fd, "_repo_info", _REAL_REPO_INFO)
    monkeypatch.setattr(fd, "time", SimpleNamespace(monotonic=lambda: box["clock"]))
    monkeypatch.setattr(
        fd, "notify", lambda message: box["messages"].append(message) or True
    )

    def fake_get(req, timeout):
        assert timeout == fd._TIMEOUT
        parsed = fd.urllib.parse.urlsplit(req.full_url)
        assert parsed.hostname == "api.github.com"
        if parsed.path.endswith("/actions/workflows"):
            box["calls"].append("workflow-list")
            payload = workflow_payload
            if payload is None:
                payload = {
                    "total_count": 1,
                    "workflows": [
                        {"path": ".github/workflows/work.yml", "state": state}
                    ],
                }
            return _FakeResp(payload)
        if parsed.path.endswith("/repos/pei760730/sample"):
            box["calls"].append("repo-info")
            return _FakeResp({"default_branch": branch, "archived": archived})
        if "/attempts/" in parsed.path:
            box["calls"].append(parsed.path.rsplit("/actions/", 1)[1])
            result = (originals or {}).get(parsed.path)
            if result is None:
                _raise_http(404)
            return _FakeResp(result)
        assert parsed.path.endswith("/actions/workflows/work.yml/runs")
        params = fd.urllib.parse.parse_qs(parsed.query)
        assert params["branch"] == [branch]
        assert params["per_page"] == ["1"]
        [event] = params["event"]
        box["calls"].append(event)
        if event == _SCHEDULE:
            box["clock"] += schedule_cost
            return _FakeResp({"workflow_runs": list(scheduled)})
        assert event == _DISPATCH
        return _FakeResp({"workflow_runs": list(dispatch)})

    monkeypatch.setattr(fd.urllib.request, "urlopen", fake_get)
    return box


@pytest.mark.parametrize(
    "schedule_result, age, kind",
    [
        ("success", 27 * 60, "stale"),
        ("failure", 20, "fail"),
        ("cancelled", 20, "fail"),
        ("timed_out", 20, "fail"),
        ("action_required", 20, "fail"),
    ],
)
def test_fresh_default_branch_dispatch_never_cures_the_natural_schedule(
    monkeypatch,
    schedule_result,
    age,
    kind,
):
    box = _evidence_scenario(
        monkeypatch,
        scheduled=[_evidence(schedule_result, age)],
        dispatch=[_evidence("success", 1, event=_DISPATCH, run_id=43)],
    )
    assert fd.main() == 0
    (message,) = box["messages"]
    assert "1 個要你看一下" in message
    assert "預設分支非排程補跑回報成功（未驗證產出）" in message
    assert "https://gh/run/42" in message and "https://gh/run/43" in message
    assert fd._load_history()["sample/work.yml"] == [kind]
    assert fd._load_history()["_fleet"] == ["problem"]
    assert box["calls"] == ["workflow-list", "repo-info", _SCHEDULE, _DISPATCH]


@pytest.mark.parametrize(
    "wrong",
    [
        {"head_branch": "topic"},
        {"event": _DISPATCH},
        {"id": True},
        {"run_attempt": None},
    ],
)
def test_inconsistent_schedule_metadata_cannot_turn_green(monkeypatch, wrong):
    bad = {**_evidence("success"), **wrong}
    box = _evidence_scenario(monkeypatch, scheduled=[bad])
    assert fd.main() == 0
    assert "無法核對目前預設分支的自然排程" in box["messages"][0]
    assert fd._load_history()["sample/work.yml"] == ["unknown"]


@pytest.mark.parametrize(
    "extra",
    [
        _evidence("success", 1, event=_DISPATCH, branch="topic", run_id=43),
        _evidence("success", 1, event="push", run_id=43),
        _evidence("success", 29 * 60, event=_DISPATCH, run_id=43),
        _evidence("success", 27 * 60, event=_DISPATCH, run_id=43),
    ],
)
def test_unrelated_or_not_later_dispatch_is_not_supplementary_evidence(
    monkeypatch, extra
):
    box = _evidence_scenario(
        monkeypatch,
        scheduled=[_evidence("success", 27 * 60)],
        dispatch=[extra],
    )
    assert fd.main() == 0
    assert "1 個要你看一下" in box["messages"][0]
    assert "預設分支非排程補跑" not in box["messages"][0]
    assert fd._load_history()["sample/work.yml"] == ["stale"]


def test_dispatch_without_any_natural_run_is_not_good_schedule_evidence(monkeypatch):
    box = _evidence_scenario(
        monkeypatch,
        dispatch=[_evidence("success", 1, event=_DISPATCH, run_id=43)],
    )
    assert fd.main() == 0
    (message,) = box["messages"]
    assert "查不到目前預設分支的自然排程紀錄" in message
    assert "回報成功（未驗證產出）" in message
    assert fd._load_history()["sample/work.yml"] == ["unknown"]


_ATTEMPT_PATH = "/repos/pei760730/sample/actions/runs/42/attempts/1"


def test_successful_same_id_rerun_does_not_hide_first_attempt_failure(monkeypatch):
    latest = _evidence("success", 20, attempt=2)
    original = {**latest, "run_attempt": 1, "conclusion": "failure"}
    box = _evidence_scenario(
        monkeypatch,
        scheduled=[latest],
        originals={_ATTEMPT_PATH: original},
    )
    assert fd.main() == 0
    (message,) = box["messages"]
    assert "自然排程：" in message and "跑失敗" in message
    assert "同次排程第 2 次重跑回報成功（未驗證產出）" in message
    assert fd._load_history()["sample/work.yml"] == ["fail"]
    assert box["calls"] == [
        "workflow-list",
        "repo-info",
        _SCHEDULE,
        "runs/42/attempts/1",
        _DISPATCH,
    ]


@pytest.mark.parametrize(
    "invalid_original",
    [
        None,
        {"id": 43},
        {"run_attempt": 2},
        {"event": _DISPATCH},
        {"head_branch": "topic"},
        {"id": True},
    ],
)
def test_unavailable_or_mismatched_first_attempt_keeps_rerun_success_auxiliary(
    monkeypatch,
    invalid_original,
):
    latest = _evidence("success", 20, attempt=2)
    original = (
        None
        if invalid_original is None
        else {
            **latest,
            "run_attempt": 1,
            **invalid_original,
        }
    )
    box = _evidence_scenario(
        monkeypatch,
        scheduled=[latest],
        originals={_ATTEMPT_PATH: original},
    )
    assert fd.main() == 0
    (message,) = box["messages"]
    assert "首輪結果未能核對" in message
    assert "同次排程第 2 次重跑回報成功（未驗證產出）" in message
    assert fd._load_history()["sample/work.yml"] == ["unknown"]


@pytest.mark.parametrize(
    "run, extra_detail, kind",
    [
        (_evidence("success", 1), "自然排程首輪回報成功", "ok"),
        (_evidence(None, 1, status="queued"), "仍未有完成結果", "pending"),
        (_evidence("skipped", 1), "無法確認成功或進行中", "unknown"),
        (
            _evidence("success", 1, status="in_progress"),
            "無法確認成功或進行中",
            "unknown",
        ),
        (
            {**_evidence("success", 1), "created_at": None},
            "自然排程時間無法確認",
            "unknown",
        ),
        ({**_evidence(None, 1), "status": []}, "無法確認成功或進行中", "unknown"),
    ],
)
def test_run_metadata_is_not_work_output_proof(monkeypatch, run, extra_detail, kind):
    box = _evidence_scenario(monkeypatch, scheduled=[run])
    assert fd.main() == 0
    (message,) = box["messages"]
    assert extra_detail in message
    assert "未核對實際工作產出或下游通知" in message
    assert fd._load_history()["sample/work.yml"] == [kind]


@pytest.mark.parametrize(
    "kwargs, kind",
    [
        ({"branch": None}, "unknown"),
        ({"archived": True}, "off"),
        ({"state": "disabled_manually"}, "off"),
        ({"state": "disabled_inactivity"}, "fail"),
    ],
)
def test_no_run_query_when_branch_unknown_or_workflow_off(monkeypatch, kwargs, kind):
    box = _evidence_scenario(monkeypatch, **kwargs)
    assert fd.main() == 0
    assert box["calls"] == ["workflow-list", "repo-info"]
    assert fd._load_history()["sample/work.yml"] == [kind]


def test_optional_evidence_cannot_abort_finished_natural_scan(monkeypatch):
    box = _evidence_scenario(
        monkeypatch,
        scheduled=[_evidence("success", 20, attempt=2)],
        schedule_cost=466,
    )
    assert fd.main() == 0
    (message,) = box["messages"]
    assert "首輪結果未能核對" in message
    assert "同次排程第 2 次重跑回報成功" in message
    assert "掃描未完成" not in message
    assert box["calls"] == ["workflow-list", "repo-info", _SCHEDULE]
    assert fd._load_history()["sample/work.yml"] == ["unknown"]


def test_manual_digest_cannot_claim_the_same_taipei_history_slot(monkeypatch):
    box = _evidence_scenario(monkeypatch, scheduled=[_evidence("success")])
    monkeypatch.setenv("GITHUB_EVENT_NAME", _DISPATCH)
    assert fd.main() == 0
    assert len(box["messages"]) == 1
    assert fd._load_history() == {}
    monkeypatch.setenv("GITHUB_EVENT_NAME", _SCHEDULE)
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")  # UI rerun retains event=schedule.
    assert fd.main() == 0
    assert fd._load_history() == {}
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    assert fd.main() == 0
    assert len(box["messages"]) == 3
    first = fd._load_history()
    assert first["sample/work.yml"] == ["ok"]
    assert fd.main() == 0
    assert fd._load_history() == first


def _state_item(filename, state="active"):
    return {"path": f".github/workflows/{filename}", "state": state}


@pytest.mark.parametrize(
    "payload",
    [
        {
            "total_count": 101,
            "workflows": [_state_item(f"other-{i}.yml") for i in range(100)],
        },
        {
            "total_count": 2,
            "workflows": [_state_item("other.yml"), {"path": "malformed"}],
        },
        {"total_count": True, "workflows": [_state_item("other.yml")]},
        {"workflows": [_state_item("other.yml")]},
        {"total_count": 0, "workflows": [_state_item("other.yml")]},
        {"total_count": 1, "workflows": "malformed"},
    ],
)
def test_incomplete_workflow_information_never_proves_absence(monkeypatch, payload):
    box = _evidence_scenario(
        monkeypatch,
        workflow_payload=payload,
        scheduled=[_evidence("failure")],
    )
    assert fd.main() == 0
    assert box["calls"] == ["workflow-list", "repo-info", _SCHEDULE, _DISPATCH]
    (message,) = box["messages"]
    assert "跑失敗" in message
    assert "不存在" not in message and "不在 repo" not in message
    assert fd._load_history()["sample/work.yml"] == ["fail"]


def test_incomplete_listing_still_knows_positive_disabled_state(monkeypatch):
    box = _evidence_scenario(
        monkeypatch,
        workflow_payload={
            "total_count": 101,
            "workflows": [
                _state_item("work.yml", "disabled_manually"),
                *[_state_item(f"other-{i}.yml") for i in range(99)],
            ],
        },
    )
    assert fd.main() == 0
    assert box["calls"] == ["workflow-list", "repo-info"]
    assert "被停用中" in box["messages"][0]
    assert fd._load_history()["sample/work.yml"] == ["off"]


def test_complete_listing_can_prove_workflow_was_removed(monkeypatch):
    box = _evidence_scenario(
        monkeypatch,
        workflow_payload={"total_count": 0, "workflows": []},
    )
    assert fd.main() == 0
    assert box["calls"] == ["workflow-list", "repo-info"]
    assert "不在 repo" in box["messages"][0]
    assert fd._load_history()["sample/work.yml"] == ["off"]


def test_fail_pending_success_retains_real_recovery_and_never_reports_pending_green(
    monkeypatch,
):
    date = datetime(2026, 11, 20, 12, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return date if tz is None else date.astimezone(tz)

    monkeypatch.setattr(fd, "datetime", Clock)
    scheduled = []
    box = _evidence_scenario(monkeypatch, scheduled=scheduled)
    for conclusion in ("failure", None, "success"):
        scheduled[:] = [
            {
                **_evidence(conclusion),
                "created_at": (date - timedelta(minutes=1)).isoformat(),
            },
        ]
        assert fd.main() == 0
        date += timedelta(days=1)
    failed, waiting, recovered = box["messages"]
    assert "要你看一下" in failed
    assert "仍未有完成結果" in waiting
    assert "今天恢復" not in waiting
    assert "未見異常" not in waiting and "回報成功" not in waiting
    assert "今天恢復" in recovered
    history = fd._load_history()
    assert history["sample/work.yml"] == ["fail", "pending", "ok"]
    assert history["_fleet"] == ["problem", "pending", "green"]
    assert fd._transitions(["fail", "pending", "ok"]) == 1


def test_pending_breaks_a_duration_claim_but_not_prior_confirmed_failure():
    assert (
        fd._streak_suffix(["fail", "pending"], "fail")
        == "(早報上次有結論時也是這個狀態)"
    )
    assert fd._streak_suffix(["pending"], "fail") == ""
    assert (
        fd._streak_suffix(["fail", "fail"], "fail")
        == "(最近 3 則早報皆列此狀態，非執行次數)"
    )


def test_pending_past_its_existing_freshness_threshold_is_stale(monkeypatch):
    box = _evidence_scenario(
        monkeypatch,
        scheduled=[_evidence(None, 27 * 60, status="queued")],
    )
    assert fd.main() == 0
    assert "要你看一下" in box["messages"][0]
    assert "未見異常" not in box["messages"][0]
    assert fd._load_history()["sample/work.yml"] == ["stale"]
    assert fd._load_history()["_fleet"] == ["problem"]


# --- 失敗後有人重跑成功:照列、不叫人(gdrive 雙月審 2026-11-01 失敗、11-29 人工
# 重跑成功,digest 卻要連喊到下次雙月排程) ---

_HUMAN = {"triggering_actor": {"login": "someone", "type": "User"}}
_BOT = {"triggering_actor": {"login": "github-actions[bot]", "type": "Bot"}}


def _ended(run, minutes):
    """補上這次執行結束的時間(GitHub 的 updated_at)。"""
    return {**run, "updated_at": _recent(None, minutes)["created_at"]}


def _failed(result="failure", minutes=20, ended=15):
    return _ended(_evidence(result, minutes), ended)


def _rerun(conclusion="success", minutes=1, actor=_HUMAN, **kwargs):
    run = _evidence(conclusion, minutes, event=_DISPATCH, run_id=43, **kwargs)
    return {**run, **actor}


@pytest.mark.parametrize(
    "result", ["failure", "cancelled", "timed_out", "action_required"]
)
def test_human_rerun_success_settles_a_failed_schedule(monkeypatch, result):
    box = _evidence_scenario(
        monkeypatch, scheduled=[_failed(result)], dispatch=[_rerun()]
    )
    assert fd.main() == 0
    (message,) = box["messages"]
    assert "要你看一下" not in message
    assert "沒有要你處理的" in message
    assert "未見異常" not in message
    assert "🔧 樣本 — 自然排程：" in message
    assert "https://gh/run/42" in message and "https://gh/run/43" in message
    # 歷史記的是自然排程:失敗就是失敗,也不能累積成連續全綠。
    assert fd._load_history()["sample/work.yml"] == ["fail"]
    assert fd._load_history()["_fleet"] == ["problem"]


def test_human_rerun_of_the_same_run_settles_it(monkeypatch):
    latest = {**_evidence("success", 20, attempt=2), **_HUMAN}
    original = {**latest, "run_attempt": 1, "conclusion": "failure"}
    box = _evidence_scenario(
        monkeypatch, scheduled=[latest], originals={_ATTEMPT_PATH: original}
    )
    assert fd.main() == 0
    assert "要你看一下" not in box["messages"][0]
    assert "同次排程第 2 次重跑回報成功" in box["messages"][0]
    assert "https://gh/run/42" in box["messages"][0]
    assert fd._load_history()["sample/work.yml"] == ["fail"]


@pytest.mark.parametrize(
    "scheduled, dispatch",
    [
        # 機器人補跑、看不出是誰:沒有人看過
        (_failed(), _rerun(actor=_BOT)),
        (_failed(), _rerun(actor={})),
        (_failed(), _rerun(actor={"triggering_actor": None})),
        # 重跑沒成功或還沒跑完
        (_failed(), _rerun("failure")),
        (_failed(), _rerun(None)),
        # 重跑比失敗早、或在別的分支
        (_failed(), _rerun(minutes=30)),
        (_failed(), _rerun(branch="topic")),
        # 兩次重疊:重跑開始時排程還沒失敗;或失敗何時結束讀不到
        (_failed(minutes=60, ended=1), _rerun(minutes=30)),
        (_evidence("failure", 20), _rerun()),
        ({**_failed(), "updated_at": "not-a-time"}, _rerun()),
        # 排程沒來:重跑證明不了排程會來
        (_ended(_evidence("success", 27 * 60), 27 * 60 - 1), _rerun()),
        (_failed(minutes=27 * 60, ended=27 * 60 - 1), _rerun()),
        # 首輪結果無法確認:不是「失敗後修好」
        (_failed("neutral"), _rerun()),
    ],
)
def test_weak_rerun_evidence_still_asks_for_attention(monkeypatch, scheduled, dispatch):
    box = _evidence_scenario(monkeypatch, scheduled=[scheduled], dispatch=[dispatch])
    assert fd.main() == 0
    assert "1 個要你看一下" in box["messages"][0]
    assert "🔧" not in box["messages"][0]


def test_rerun_started_in_the_same_second_as_the_failure_is_not_proof():
    failed = {"id": 1, "updated_at": "2026-07-01T00:00:00Z"}
    same = {"id": 2, "created_at": "2026-07-01T00:00:00Z"}
    after = {"id": 2, "created_at": "2026-07-01T00:00:01Z"}
    assert not fd._follows_failure(same, failed, True)
    assert fd._follows_failure(after, failed, True)
    assert not fd._follows_failure(after, failed, False)


def test_dispatch_that_may_do_less_than_the_schedule_does_not_settle(monkeypatch):
    """可選試跑、或有只在 schedule 才跑的 job:手動成功不代表排程那份工作補好了。"""
    box = _evidence_scenario(monkeypatch, scheduled=[_failed()], dispatch=[_rerun()])
    monkeypatch.setattr(fd, "_DISPATCH_EQUALS_SCHEDULE", frozenset())
    assert fd.main() == 0
    assert "1 個要你看一下" in box["messages"][0]


def test_dispatch_equivalence_list_only_names_low_cadence_monitored_crons():
    cadence = {f"{repo}/{wf}": c for repo, wf, _name, c in fd.MONITORED}
    assert fd._DISPATCH_EQUALS_SCHEDULE <= cadence.keys()
    assert {cadence[key] for key in fd._DISPATCH_EQUALS_SCHEDULE} <= {
        "weekly",
        "monthly",
        "bi-monthly",
    }


def test_later_failed_dispatch_overrides_a_successful_human_rerun(monkeypatch):
    latest = {**_evidence("success", 20, attempt=2), **_HUMAN}
    original = {**latest, "run_attempt": 1, "conclusion": "failure"}
    box = _evidence_scenario(
        monkeypatch,
        scheduled=[latest],
        originals={_ATTEMPT_PATH: original},
        dispatch=[_rerun("failure")],
    )
    assert fd.main() == 0
    assert "1 個要你看一下" in box["messages"][0]


def _started(run, minutes):
    """補上這次嘗試開始的時間(GitHub 的 run_started_at,每次重跑都會更新)。"""
    return {**run, "run_started_at": _recent(None, minutes)["created_at"]}


@pytest.mark.parametrize(
    "rerun_started, dispatch, settled",
    [
        # 先試手動觸發沒成、結束了,之後才對原本那次按重跑且成功
        (5, _ended(_rerun("failure", 15), 10), True),
        (5, _ended(_rerun("cancelled", 15), 10), True),
        # 成功重跑之後才失敗
        (12, _ended(_rerun("failure", 5), 1), False),
        # 重疊:重跑開始時手動觸發還沒失敗
        (12, _ended(_rerun("failure", 15), 10), False),
        # 還沒跑完
        (5, _ended(_rerun(None, 15), 10), False),
        # 任一時間讀不到
        (5, _rerun("failure", 15), False),
        (5, {**_rerun("failure", 15), "updated_at": "not-a-time"}, False),
        (None, _ended(_rerun("failure", 15), 10), False),
        # 手動觸發跑的是較新的 commit,或讀不到 commit:舊版重跑成功證明不了新版沒壞
        (5, {**_ended(_rerun("failure", 15), 10), "head_sha": "b" * 40}, False),
        (5, {**_ended(_rerun("failure", 15), 10), "head_sha": None}, False),
    ],
)
def test_failed_dispatch_is_superseded_only_by_a_rerun_started_after_it_ended(
    monkeypatch, rerun_started, dispatch, settled
):
    latest = {**_evidence("success", 20, attempt=2), **_HUMAN}
    if rerun_started is not None:
        latest = _started(latest, rerun_started)
    original = {**latest, "run_attempt": 1, "conclusion": "failure"}
    box = _evidence_scenario(
        monkeypatch,
        scheduled=[latest],
        originals={_ATTEMPT_PATH: original},
        dispatch=[dispatch],
    )
    assert fd.main() == 0
    (message,) = box["messages"]
    assert ("🔧 樣本" in message) is settled
    assert ("1 個要你看一下" in message) is not settled
    # 舊的失敗仍照列,歷史仍記自然排程失敗。
    assert "https://gh/run/43" in message
    assert fd._load_history()["sample/work.yml"] == ["fail"]


def test_same_second_is_not_proof_the_dispatch_ended_before_the_rerun():
    at = "2026-07-01T00:00:00Z"
    good = {
        "id": 1,
        "status": "completed",
        "conclusion": "success",
        "run_started_at": at,
        "head_sha": "a" * 40,
        **_HUMAN,
    }
    failed = {
        "id": 2,
        "status": "completed",
        "conclusion": "failure",
        "head_sha": "a" * 40,
    }
    for ended, expected in ((at, False), ("2026-06-30T23:59:59Z", True)):
        run = {**failed, "updated_at": ended}
        assert fd._ended_before_good_rerun(run, {"id": 1}, [good, run]) is expected
    # 兩邊都讀不到 commit 不等於「同一個 commit」。
    del good["head_sha"], run["head_sha"]
    assert not fd._ended_before_good_rerun(run, {"id": 1}, [good, run])


def _human_attempt_two(monkeypatch):
    latest = {**_evidence("success", 20, attempt=2), **_HUMAN}
    original = {**latest, "run_attempt": 1, "conclusion": "failure"}
    return _evidence_scenario(
        monkeypatch, scheduled=[latest], originals={_ATTEMPT_PATH: original}
    )


@pytest.mark.parametrize(
    "answer",
    [
        (None, "network"),
        (None, "ratelimit"),
        (None, "auth"),
        (None, "invalid"),
        ({**_rerun("failure"), "created_at": "not-a-time"}, None),
    ],
)
def test_unread_dispatch_lookup_cannot_settle_a_rerun(monkeypatch, answer):
    """查不到有沒有更晚的手動觸發 ≠ 沒有:它可能正是失敗的那次。"""
    box = _human_attempt_two(monkeypatch)
    real = fd._latest_run
    monkeypatch.setattr(
        fd,
        "_latest_run",
        lambda repo, wf, token, event, branch: (
            answer if event == _DISPATCH else real(repo, wf, token, event, branch)
        ),
    )
    assert fd.main() == 0
    assert "1 個要你看一下" in box["messages"][0]


def test_dispatch_lookup_skipped_by_budget_cannot_settle_a_rerun(monkeypatch):
    box = _human_attempt_two(monkeypatch)
    real = fd._first_attempt

    def first(*args):
        box["clock"] = fd._POLL_BUDGET
        return real(*args)

    monkeypatch.setattr(fd, "_first_attempt", first)
    assert fd.main() == 0
    assert _DISPATCH not in box["calls"]
    assert "1 個要你看一下" in box["messages"][0]


def test_settled_failure_does_not_hide_another_problem(monkeypatch):
    box = _evidence_scenario(monkeypatch, scheduled=[_failed()], dispatch=[_rerun()])
    monkeypatch.setattr(
        fd,
        "MONITORED",
        [
            ("sample", "work.yml", "樣本", "daily"),
            ("sample", "gone.yml", "壞的", "daily"),
        ],
    )
    real = fd._latest_run

    def latest(repo, wf, token, event, branch):
        if wf == "work.yml":
            return real(repo, wf, token, event, branch)
        run = _evidence("failure", 5, run_id=99) if event == _SCHEDULE else None
        return run, None

    monkeypatch.setattr(fd, "_latest_run", latest)
    monkeypatch.setattr(fd, "_workflow_states", lambda repo, token: None)
    assert fd.main() == 0
    (message,) = box["messages"]
    assert "1 個要你看一下" in message
    assert message.index("❌ 壞的") < message.index("🔧 樣本")


def test_history_drops_entries_no_longer_monitored(monkeypatch):
    fd._save_history({"gone/old.yml": ["stale"] * 7, "_fleet": ["green"]})
    _evidence_scenario(monkeypatch, scheduled=[_evidence("success", 1)])
    assert fd.main() == 0
    history = fd._load_history()
    assert "gone/old.yml" not in history
    assert history["sample/work.yml"] == ["ok"]
    assert history["_fleet"] == ["green", "green"]
