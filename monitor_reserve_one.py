#!/usr/bin/env python3
"""12/19/2026 Reserve One court monitoring (JST)."""
import argparse
import json
import os
import re
import sys
from datetime import datetime, date, time
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
from playwright.sync_api import sync_playwright, Error as PlaywrightError, TimeoutError as PlaywrightTimeout

TARGET = date(2026, 12, 19)
JST = ZoneInfo('Asia/Tokyo')
STATE = Path(__file__).with_name('pickleball_reserve_one_state.json')
FACILITIES = {
    'asics': ('ASICS PICKLEBALL CONNECT', 'https://rsv.pickle-one.com/pb1-asics-tokia/menus/43244f26-8220-4aa6-8773-7756983a7b8e', '2026-11-16T12:00:00+09:00', ['Aコート', 'Bコート']),
    'toyosu': ('PICKLEBALL PARK TOYOSU', 'https://rsv.pickle-one.com/pb1-toyosu/menus/0197f0b2-71e4-743f-bc29-500600164401', '2026-12-01T09:00:00+09:00', ['コートA', 'コートB', 'コートC', 'コートD']),
}

def validate_availability_response(body):
    result = next((line[2:] for line in body.splitlines() if line.startswith('1:')), None)
    if result is None:
        raise ValueError('unexpected availability response')
    data = json.loads(result)
    if isinstance(data, list):
        return
    if isinstance(data, dict) and all(isinstance(data.get(key), list) for key in ('reservations', 'closures', 'specialOpenings')):
        return
    raise ValueError('unexpected availability response')

TARGET_LABEL = f'{TARGET.month}月{TARGET.day}日(土)'
SLOT_STATUSES = {'空き枠': 'available', '予約済': 'booked', '予約不可': 'unavailable'}


def parse_slot_labels(labels, courts):
    """Require exactly one recognized status for each target court/hour."""
    expected = {f'{hour:02}:00 {court}' for hour in range(7, 22) for court in courts}
    slots = {}
    for label in labels:
        match = re.fullmatch(re.escape(TARGET_LABEL) + r'\s+(.+?)\s+(\d{1,2}):00\s+(\S+)', label)
        if not match:
            raise ValueError(f'unexpected target slot label: {label!r}')
        court, hour, status = match.groups()
        slot = f'{int(hour):02}:00 {court}'
        if slot not in expected or status not in SLOT_STATUSES:
            raise ValueError(f'unexpected target slot label: {label!r}')
        if slot in slots:
            raise ValueError(f'duplicate target slot: {slot}')
        slots[slot] = SLOT_STATUSES[status]
    if slots.keys() != expected:
        raise ValueError(f'incomplete target calendar: missing {sorted(expected - slots.keys())}')
    return slots


def read_grid(page, courts):
    # Select an alternate start if the target is already the initial day.
    # Selecting an already-displayed range may use a client cache and emit no
    # request, so require a fresh, independently verifiable range instead.
    initial_target = bool(page.get_by_role('button', name='表示期間 12/19').count())
    start_day = 18 if initial_target else 19
    expected_from = f'2026-12-{start_day:02}'
    day_label = f'2026年12月{start_day}日' + ('金曜日' if initial_target else '土曜日')
    page.get_by_role('button', name='表示期間').click()
    for _ in range(3):
        if page.get_by_role('button', name=day_label).count():
            break
        page.get_by_role('button', name='Go to the Next Month').click()
    url = page.url

    def is_availability_request(request):
        return (request.method == 'POST' and request.url == url
                and f'"from":"{expected_from}"' in (request.post_data or ''))

    body = None
    fetch_error = None

    def capture_availability(route):
        nonlocal body, fetch_error
        if not is_availability_request(route.request):
            route.continue_()
            return
        # Read the API response before Chromium can discard its network body.
        try:
            response = route.fetch(timeout=15000, max_redirects=0)
            try:
                body = response.text()
                route.fulfill(response=response)
            finally:
                response.dispose()
        except PlaywrightError as exc:
            fetch_error = exc
            route.abort()

    page.route(url, capture_availability)
    try:
        with page.expect_response(lambda r: is_availability_request(r.request), timeout=20000) as pending:
            page.get_by_role('button', name=day_label).click()
        if pending.value.status != 200 or body is None:
            raise ValueError(f'availability request failed (HTTP {pending.value.status})')
        validate_availability_response(body)
    except PlaywrightTimeout:
        if fetch_error is not None:
            raise fetch_error
        raise
    finally:
        page.unroute(url, capture_availability)
    page.get_by_role('button', name=f'表示期間 12/{start_day}').wait_for(timeout=15000)
    page.get_by_text('空き状況を読み込んでいます…').wait_for(state='hidden', timeout=15000)
    # The calendar is now a div grid, not a pair of HTML tables. The
    # slot accessibility label includes the date, court, hour and status.
    labels = page.locator(f'[aria-label^="{TARGET_LABEL} "]:visible')
    labels.first.wait_for(timeout=15000)
    return parse_slot_labels(
        labels.evaluate_all("(slots) => slots.map(slot => slot.getAttribute('aria-label'))"),
        courts,
    )


def eligible_slots(current, now):
    if now.date() != TARGET:
        return current
    return {k: v for k, v in current.items()
            if datetime.combine(TARGET, time.fromisoformat(k.split()[0]), JST) > now}

def slack(text):
    token = os.environ['SLACK_BOT_TOKEN']
    r = requests.post('https://slack.com/api/chat.postMessage', headers={'Authorization': 'Bearer '+token}, json={'channel': os.getenv('SLACK_CHANNEL_PB') or 'C0BJ3ETJ1H7', 'text':text}, timeout=20)
    r.raise_for_status()
    if not r.json().get('ok'): raise RuntimeError('Slack: '+str(r.json().get('error')))

def main():
    p=argparse.ArgumentParser(); p.add_argument('--dry-run', action='store_true'); p.add_argument('--facility', choices=FACILITIES); args=p.parse_args()
    now=datetime.now(JST)
    # Last target slot begins at 21:00 JST; never report an already-started slot.
    if now >= datetime.combine(TARGET, time(21), JST):
        print('監視終了: 2026-12-19 21:00 JST')
        return
    state=json.loads(STATE.read_text()) if STATE.exists() else {}
    errors=[]
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True, executable_path=os.getenv('CHROMIUM_PATH') or None, args=['--no-sandbox'])
        for key,(name,url,opening,courts) in FACILITIES.items():
            if args.facility and key != args.facility: continue
            if now < datetime.fromisoformat(opening):
                print(f'{name}: 告知上の受付開始前 ({opening}); 実際の画面も確認')
            try:
                page=browser.new_page(locale='ja-JP', timezone_id='Asia/Tokyo')
                try:
                    page.goto(url, wait_until='networkidle', timeout=45000)
                    current=read_grid(page,courts)
                finally:
                    page.close()
                current=eligible_slots(current, now)
                print(name, json.dumps(current,ensure_ascii=False))
                if args.dry_run: continue
                old=state.get(key,{})
                opened=sorted(k for k,v in current.items() if v == 'available' and old.get(k) != 'available')
                changed=sorted((k,current[k]) for k,v in old.items() if v=='available' and current.get(k) in ('booked','unavailable'))
                if opened or changed:
                    lines=[f'🏓 {name} 12/19(土) 予約状況']
                    if opened: lines += ['空き表示:', *['・'+x for x in opened]]
                    if changed: lines += ['空き表示が終了:', *['・'+x+'（'+('予約済' if s=='booked' else '予約不可')+'）' for x,s in changed]]
                    lines += ['状況は変わるため予約画面でご確認ください。', url]
                    slack('\n'.join(lines))
                state[key]=current
                STATE.write_text(json.dumps(state,ensure_ascii=False,indent=2)+'\n')
            except Exception as e:
                errors.append(f'{name}: {e}')
        browser.close()
    if errors:
        print('\n'.join(errors),file=sys.stderr)
        sys.exit(1)

if __name__=='__main__': main()
