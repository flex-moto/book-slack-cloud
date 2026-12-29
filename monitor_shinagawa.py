#!/usr/bin/env python3
"""
SEIBU FAST SPORTS FIELD（品川プリンスホテル）ピックルボール 空き監視スクリプト

平日の19:00 / 20:00開始と、土日祝の12:00〜17:00開始の枠について、
予約受付ウィンドウ内（約2週間）の空き状況を TableCheck のカート検証APIで確認し、
前回状態(pickleball_shinagawa_state.json)と比較して変化があれば Slack へ通知する。

方式:
  予約画面と同じ availability_v5/grid にピックルボールコートの
  カテゴリーを指定する。返された正確な時刻とカテゴリーを確認する。
  レスポンス全体が空の場合は失敗として前回状態を保持する。

実行間隔:
  15分毎に受付中の全対象を確認する。利用開始の14日前の同時刻から
  予約できるため、開放直後はその日を最初に調べる。

依存: requests, jpholiday
環境変数:
  SLACK_BOT_TOKEN    (必須) 既存と共用。chat.postMessage で投稿
  SLACK_CHANNEL_PB   (任意) 投稿先チャンネルID。未設定なら #reservation の C0BJ3ETJ1H7
"""

import json
import os
import sys
import time
import uuid
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from email.utils import parsedate_to_datetime

import jpholiday
import requests

RESERVE_PAGE_URL = "https://www.tablecheck.com/ja/seibu-fast-sports/reserve/menu"
GRID_URL = "https://production-booking.tablecheck.com/v2/booking/availability_v5/grid"
SHOP_SLUG = "seibu-fast-sports"
# 予約画面のピックルボールコートカテゴリー
COURT_CATEGORY_ID = "69b24a9e253d8783f0482c91"
PAX_ADULT = 2

TARGET_HOURS_JST = [19, 20]       # 平日
WEEKEND_HOURS_JST = list(range(12, 18))  # 土日祝: 12:00〜17:00開始
BOOKING_LEAD = timedelta(days=14)  # 利用時刻のちょうど2週間前に開放される
OPENING_MARGIN = timedelta(minutes=20)
JST = ZoneInfo("Asia/Tokyo")
REQUEST_INTERVAL = 3.0            # リクエスト間隔（秒）
WINDOW_DAYS = 15                  # 受付ウィンドウ側で打ち切られるので広めでよい
STATE_FILE = os.path.join(os.path.dirname(__file__),
                          "pickleball_shinagawa_state.json")
RATE_LIMIT_FILE = os.path.join(os.path.dirname(__file__), "pickleball_shinagawa_cooldown.json")
DEFAULT_CHANNEL = "C0BJ3ETJ1H7"   # #reservation
WEEKDAYS_JP = ["月", "火", "水", "木", "金", "土", "日"]
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/126.0.0.0 Safari/537.36")


def _grid_body(session_ref, start_at_utc):
    return {
        "shop_id": SHOP_SLUG,
        "start_at": start_at_utc,
        "pax_adult": PAX_ADULT, "pax_senior": 0, "pax_child": 0, "pax_baby": 0,
        "service_category_ids": [COURT_CATEGORY_ID], "manual_duration": None, "voucher_ids": [],
        "smoking": "none",
        "orders": [],
        "use_experience_page": False, "locale": "ja",
        "session_ref": session_ref,
    }


def is_day_off(d):
    """土日または日本の祝日・振替休日なら True（休日メニューの日）。"""
    return d.weekday() >= 5 or jpholiday.is_holiday(d)


def target_hours(d):
    return WEEKEND_HOURS_JST if is_day_off(d) else TARGET_HOURS_JST


def planned_slots(now_jst):
    """受付開始済みの未来枠。開放直後の日を先頭にする。"""
    latest = now_jst + BOOKING_LEAD
    slots = []
    for i in range(WINDOW_DAYS + 1):
        d = now_jst.date() + timedelta(days=i)
        for hour in target_hours(d):
            slot = datetime(d.year, d.month, d.day, hour, tzinfo=JST)
            if now_jst < slot <= latest:
                slots.append(slot)
    if slots and latest - slots[-1] <= OPENING_MARGIN:
        opening_day = slots[-1].date()
        slots.sort(key=lambda slot: slot.date() != opening_day)
    return slots


def grid_queries(slots):
    """実測で指定時刻の前後3時間を含む。日ごとに中央の対象時刻を指定する。"""
    days = {}
    for slot in slots:
        days.setdefault(slot.date(), []).append(slot)
    for day_slots in days.values():
        pending = sorted(day_slots)
        while pending:
            # 対象時間が将来広がっても、前後3時間を超えた分は別途確認する。
            midpoint = pending[0] + min((pending[-1] - pending[0]) / 2, timedelta(hours=3))
            center = max(t for t in pending if t <= midpoint)
            covered = [t for t in pending if abs(t - center) <= timedelta(hours=3)]
            yield center, covered
            pending = [t for t in pending if t not in covered]


def _jst_to_utc_iso(d, hour_jst):
    """date + JST時 -> UTC ISO文字列（TableCheckはUTCで受ける）"""
    return f"{d.isoformat()}T{hour_jst - 9:02d}:00:00Z"


def cooldown_until():
    try:
        with open(RATE_LIMIT_FILE, encoding="utf-8") as f:
            return float(json.load(f).get("until", 0))
    except FileNotFoundError:
        return 0


def record_rate_limit(retry_after):
    now = time.time()
    try:
        delay = float(retry_after)
    except (ValueError, TypeError):
        try:
            delay = parsedate_to_datetime(retry_after).timestamp() - now
        except (ValueError, TypeError, OverflowError):
            delay = 0
    # Wait at least 30 minutes, and longer if the server requests it.
    until = now + max(1800, delay)
    with open(RATE_LIMIT_FILE, "w", encoding="utf-8") as f:
        json.dump({"until": until}, f)
    return until


def scan_availability(slots=None):
    """対象の空き枠を 'YYYY-MM-DD HH:MM' の集合で返す。"""
    until = cooldown_until()
    if time.time() < until:
        raise RuntimeError(f"TableCheck の429待機中: {datetime.fromtimestamp(until, JST).isoformat()}まで")
    headers = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "ja",
        "Booking-Page-Version": "v2",
        "Origin": "https://www.tablecheck.com",
        "Referer": "https://www.tablecheck.com/",
    }
    session_ref = str(uuid.uuid4())
    s = requests.Session()

    found = set()
    if slots is None:
        slots = planned_slots(datetime.now(JST))
    checked = 0
    total_entries = 0   # 全レスポンス合計のdata件数（API遮断の検知用）

    queries = 0
    for slot_at, covered in grid_queries(slots):
        queries += 1
        d, hour = slot_at.date(), slot_at.hour
        wanted = {_jst_to_utc_iso(d, t.hour): t.strftime("%Y-%m-%d %H:%M") for t in covered}
        body = _grid_body(session_ref, _jst_to_utc_iso(d, hour))
        for attempt in range(2):
            try:
                r = s.post(GRID_URL, headers=headers, timeout=30, json=body)
                break
            except requests.exceptions.Timeout:
                if attempt:
                    raise
                print(f"品川: {d.isoformat()} {hour:02d}:00 の取得タイムアウト。1回再試行")
                time.sleep(3)
        if r.status_code == 429:
            retry_after = r.headers.get("Retry-After")
            until = record_rate_limit(retry_after)
            raise RuntimeError(f"TableCheck HTTP 429; checked={checked} slot={slot_at.isoformat()}; 再試行を停止 (Retry-After: {retry_after or '未提示'}, 待機期限: {datetime.fromtimestamp(until, JST).isoformat()})")
        r.raise_for_status()
        grid = r.json().get("availability_grid") or {}
        data = grid.get("data")
        if grid.get("code") != "success" or not isinstance(data, list):
            raise RuntimeError(f"品川 {d}: 空き情報の形式が不正 (code={grid.get('code')})")
        checked += len(covered)
        total_entries += len(data)
        for ent in data:
            if not isinstance(ent, dict) or not {"t", "a", "sc"} <= ent.keys():
                raise RuntimeError(f"品川 {d}: 空き枠の形式が不正")
            if (ent.get("t") in wanted and ent.get("a") is True
                    and ent.get("sc") == COURT_CATEGORY_ID):
                found.add(wanted[ent["t"]])
        time.sleep(REQUEST_INTERVAL)   # APIへの負荷を抑える

    if checked == 0:
        raise RuntimeError("1件もチェックできなかった")
    if total_entries == 0:
        # 全レスポンスが空 = API遮断や仕様変更の疑い。誤って「全滅」と
        # 記録して大量の🔴通知を出さないよう、このランは記録しない。
        raise RuntimeError(f"全{queries}リクエストでdataが空（API遮断/仕様変更の疑い）")
    if until:
        with open(RATE_LIMIT_FILE, "w", encoding="utf-8") as f:
            json.dump({}, f)
    print(f"[{datetime.now()}] 品川scan: queries={queries} checked={checked} first={slots[0].date()} entries={total_entries} "
          f"空き={sorted(found)}", file=sys.stderr)
    return found


def load_previous():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return set(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError):
        return set()


def save_state(slots):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(slots), f, ensure_ascii=False, indent=1)


def fmt(slot):
    d_str, t = slot.split(" ")
    d = date.fromisoformat(d_str)
    return f"{d.month}/{d.day}({WEEKDAYS_JP[d.weekday()]}) {t}"


def notify_slack(opened, filled):
    token = os.environ.get("SLACK_BOT_TOKEN")
    channel = os.environ.get("SLACK_CHANNEL_PB") or DEFAULT_CHANNEL
    if not token:
        raise RuntimeError("SLACK_BOT_TOKEN 未設定のため通知できません")
    import urllib.request

    lines = ["🏓 ピックルボール品川(SEIBU FAST SPORTS) 空き枠アラート"]
    if opened:
        lines.append("\n🟢 空きが出ました:")
        lines += [f"・{fmt(s)}" for s in sorted(opened)]
    if filled:
        lines.append("\n🔴 満席に戻りました:")
        lines += [f"・{fmt(s)}" for s in sorted(filled)]
    lines.append(f"\n{RESERVE_PAGE_URL}")
    payload = json.dumps({"channel": channel,
                          "text": "\n".join(lines)}).encode("utf-8")
    req = urllib.request.Request(
        "https://slack.com/api/chat.postMessage", data=payload,
        headers={"Content-Type": "application/json; charset=utf-8",
                 "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        resp = json.loads(r.read().decode("utf-8"))
    if not resp.get("ok"):
        raise RuntimeError(f"Slack投稿失敗: {resp.get('error')}")


def main():
    # 429後の待機中は想定内の見送りなので、失敗扱いにせず正常終了する
    # （429を受けた回そのものは従来どおり失敗として記録される）
    until = cooldown_until()
    if time.time() < until:
        print(f"[{datetime.now()}] 品川: TableCheck の429待機中のためスキップ "
              f"({datetime.fromtimestamp(until, JST).isoformat()}まで)")
        return

    try:
        slots = planned_slots(datetime.now(JST))
        current = scan_availability(slots)
    except Exception as e:
        print(f"[{datetime.now()}] 品川: 取得失敗のため通知・記録をスキップ: {e}",
              file=sys.stderr)
        sys.exit(1)

    previous = load_previous()
    checked = {slot.strftime("%Y-%m-%d %H:%M") for slot in slots}
    now_jst = datetime.now(JST)
    future = {slot for slot in previous
              if datetime.strptime(slot, "%Y-%m-%d %H:%M").replace(tzinfo=JST) > now_jst}
    opened = current - previous
    filled = (future & checked) - current
    merged = current | (future - checked)

    if opened or filled:
        notify_slack(opened, filled)
        print(f"[{datetime.now()}] 品川通知: 空く{sorted(opened)} / 満席復帰{sorted(filled)}")
    else:
        print(f"[{datetime.now()}] 品川: 変化なし (今回確認した空き: {sorted(current)})")

    save_state(merged)


if __name__ == "__main__":
    main()
