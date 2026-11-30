"""CGV 예매 오픈 알림: targets.json 의 (극장, 날짜, 영화, 상영관) 목록을 확인하고 카카오톡(나에게 보내기)으로 알림.

CGV 사이트는 해외(GitHub) 서버 접속을 차단하므로, 네이버 플레이스의 날짜별 상영시간표(CGV 데이터)를 읽는다.
- targets.json : 감시할 목록. place_id 를 비워 두면 theater 이름으로 네이버에서 찾아 로그에 출력한다.
- notified.json: 이미 알림을 보낸 항목 id 목록 (각 항목은 1번만 알림).
"""
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote

import requests
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent
TARGETS_FILE = ROOT / "targets.json"
STATE_FILE = ROOT / "notified.json"
DEBUG = os.environ.get("DEBUG", "false").lower() == "true"
NOTIFY = os.environ.get("NOTIFY", "true").lower() == "true"
KST = dt.timezone(dt.timedelta(hours=9))
UA_MOBILE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")


def sq(s):
    return re.sub(r"\s+", " ", s or "").strip()


def load_targets():
    # 수동 테스트: TEST_DATE 가 있으면 targets.json 대신 그 1건만 확인 (상태 저장 안 함)
    if os.environ.get("TEST_DATE"):
        return [{
            "id": "manual-test",
            "theater": os.environ.get("TEST_THEATER") or "CGV 센텀시티",
            "place_id": os.environ.get("TEST_PLACE_ID") or ("13082085" if not os.environ.get("TEST_THEATER") else ""),
            "date": os.environ["TEST_DATE"],
            "movie": os.environ.get("TEST_MOVIE") or "듄",
            "format": os.environ.get("TEST_FORMAT") or "IMAX",
        }], True
    return json.loads(TARGETS_FILE.read_text(encoding="utf-8")), False


def resolve_place_id(browser, theater):
    """네이버 PC 검색 결과의 플레이스 링크 후보를 모은 뒤, 실제 상영시간표가 있는 곳을 고른다."""
    ctx = browser.new_context(locale="ko-KR", viewport={"width": 1400, "height": 2000})
    pg = ctx.new_page()
    mctx = browser.new_context(locale="ko-KR", viewport={"width": 420, "height": 2400}, user_agent=UA_MOBILE)
    mpg = mctx.new_page()
    seen = []
    try:
        for q in (f"{theater} 상영시간표", theater):
            pg.goto("https://search.naver.com/search.naver?query=" + quote(q), wait_until="networkidle", timeout=60000)
            for i in re.findall(r"(?:/place/|placeId[\"'=:\s]+)(\d{6,})", pg.content()):
                if i not in seen:
                    seen.append(i)
        for pid in seen[:8]:
            mpg.goto(f"https://m.place.naver.com/place/{pid}/movie", wait_until="networkidle", timeout=60000)
            mpg.wait_for_timeout(1500)
            text = sq(mpg.inner_text("body"))
            if "상영시간표" in text or re.search(r"\d{1,2}\.\d{1,2}\((?:오늘|[월화수목금토일])\)", text):
                print(f"place candidate {pid}: OK ({text[:30]})")
                return pid
            print(f"place candidate {pid}: no schedule ({text[:30]})")
    finally:
        ctx.close()
        mctx.close()
    raise RuntimeError(f"'{theater}' 의 네이버 플레이스 ID를 찾지 못함 (targets.json 에 place_id 를 직접 넣어 주세요)")


def fetch_schedule(page, place_id, date):
    url = f"https://m.place.naver.com/place/{place_id}/movie?datefilter={date}"
    last_err = None
    for _ in range(3):
        try:
            page.goto(url, wait_until="networkidle", timeout=60000)
            page.wait_for_timeout(2000)
            text = sq(page.inner_text("body"))
            if "상영시간표" in text or re.search(r"\d{1,2}\.\d{1,2}\((?:오늘|[월화수목금토일])\)", text):
                return text.split("이용약관")[0]
            last_err = "페이지에 상영 정보가 없음: " + text[:200]
        except Exception as e:
            last_err = str(e)
        page.wait_for_timeout(5000)
    raise RuntimeError(f"{url}: {last_err}")


def evaluate(text, t):
    """returns (status, detail). status: 'found' | 'movie_no_format' | 'date_no_movie' | 'no_date'"""
    labels = re.findall(r"(\d{1,2})\.(\d{1,2})\((?:오늘|[월화수목금토일])\)", text)
    want = (str(int(t["date"][5:7])), str(int(t["date"][8:10])))
    if want not in labels:
        return "no_date", "열린 날짜: " + ", ".join(f"{m}.{d}" for m, d in labels)
    kws = [k.strip() for k in t["movie"].split(",") if k.strip()]
    hits = [i for k in kws for i in [text.find(k)] if i >= 0]
    if not hits:
        return "date_no_movie", ""
    i = min(hits)
    s1 = text.find("상영시간표", i)
    s2 = text.find("상영시간표", s1 + 1)
    halls = text[s1 + len("상영시간표"): s2 if s2 > 0 else len(text)]
    fmt = t.get("format") or ""
    if not fmt:  # 상영관 상관없이 영화만
        return ("found", halls.strip()) if re.search(r"\d{1,2}:\d{2}", halls) else ("movie_no_format", halls.strip())
    m = re.search(re.escape(fmt) + r"[^:]*?((?:\d{1,2}:\d{2}\s*)+)", halls, flags=re.I)
    if m:
        return "found", m.group(0).strip()
    return "movie_no_format", halls.strip()[:200]


def kakao_access_token():
    data = {
        "grant_type": "refresh_token",
        "client_id": os.environ["KAKAO_REST_API_KEY"],
        "refresh_token": os.environ["KAKAO_REFRESH_TOKEN"],
    }
    if os.environ.get("KAKAO_CLIENT_SECRET"):
        data["client_secret"] = os.environ["KAKAO_CLIENT_SECRET"]
    r = None
    for attempt in range(3):
        try:
            r = requests.post("https://kauth.kakao.com/oauth/token", data=data, timeout=40)
            break
        except requests.exceptions.RequestException as e:
            print(f"kakao token attempt {attempt+1} failed: {e}")
            if attempt == 2:
                raise
    print("kakao token:", r.status_code, r.text[:200] if r.status_code != 200 else "ok")
    r.raise_for_status()
    if "refresh_token" in r.json():
        print("::warning::카카오 refresh token이 갱신되었습니다. KAKAO_REFRESH_TOKEN 시크릿을 업데이트하세요.")
    return r.json()["access_token"]


def send_kakao(text, link):
    if not NOTIFY:
        print("[NOTIFY=false] would send:", text)
        return
    token = kakao_access_token()
    template = {
        "object_type": "text",
        "text": text[:200],
        "link": {"web_url": link, "mobile_web_url": link},
        "button_title": "예매하러 가기",
    }
    r = None
    for attempt in range(3):
        try:
            r = requests.post(
                "https://kapi.kakao.com/v2/api/talk/memo/default/send",
                headers={"Authorization": f"Bearer {token}"},
                data={"template_object": json.dumps(template, ensure_ascii=False)},
                timeout=40,
            )
            break
        except requests.exceptions.RequestException as e:
            print(f"kakao send attempt {attempt+1} failed: {e}")
            if attempt == 2:
                raise
    print("kakao:", r.status_code, r.text)
    r.raise_for_status()


def pretty_date(d):
    return f"{int(d[5:7])}월 {int(d[8:10])}일"


def main():
    targets, is_test = load_targets()
    done = set() if is_test else set(json.loads(STATE_FILE.read_text(encoding="utf-8")))
    today = dt.datetime.now(KST).date().isoformat()
    active = [t for t in targets if t["id"] not in done and t["date"] >= today]
    print(f"targets={len(targets)} active={len(active)} done={sorted(done)}")

    results = []
    newly_done = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(locale="ko-KR", viewport={"width": 420, "height": 2400}, user_agent=UA_MOBILE)
        page = ctx.new_page()
        cache = {}
        for t in active:
            if not t.get("place_id"):
                t["place_id"] = resolve_place_id(browser, t["theater"])
                print(f"::notice::{t['theater']} -> place_id {t['place_id']} (targets.json 에 넣어 두면 더 빠릅니다)")
            key = (t["place_id"], t["date"])
            if key not in cache:
                try:
                    cache[key] = fetch_schedule(page, *key)
                    print(f"page for {key}: {cache[key][:40]}")
                except Exception as e:
                    cache[key] = None
                    print(f"::warning::{t['theater']} {t['date']} 페이지 읽기 실패 (다음 실행에 다시 시도): {str(e)[:200]}")
            if cache[key] is None:
                results.append((t, "error", ""))
                continue
            status, detail = evaluate(cache[key], t)
            print(f"[{t['id']}] {t['theater']} {t['date']} {t['movie']} {t.get('format','')} -> {status} | {detail[:150]}")
            results.append((t, status, detail))
        browser.close()

    for t, status, detail in results:
        if status == "found":
            link = f"https://m.place.naver.com/place/{t['place_id']}/movie?datefilter={t['date']}"
            fmt = f" {t['format']}" if t.get("format") else ""
            send_kakao(f"🎬 예매 오픈!\n{t['theater']} {t['movie']}{fmt}\n{pretty_date(t['date'])} 회차가 열렸습니다.\n{detail}\n지금 예매하세요!", link)
            newly_done.append(t["id"])

    if DEBUG and not newly_done:
        label = {"error": "확인 실패", "no_date": "날짜 미오픈", "date_no_movie": "날짜 열림, 영화 없음", "movie_no_format": "영화 있음, 상영관 없음"}
        lines = [f"- {t['theater']} {pretty_date(t['date'])} {t['movie']} {t.get('format','')}: {label.get(s, s)}"
                 for t, s, _ in results]
        send_kakao("[테스트] 예매 알림 체크 정상 동작\n" + ("\n".join(lines) or "감시 중인 항목 없음"),
                   "https://github.com/happycocoo/cgv-dune-alert")

    if results and all(st == "error" for _, st, _ in results):
        raise RuntimeError("모든 항목의 페이지 읽기에 실패했습니다 (네이버 차단/구조 변경 가능성)")

    all_done = False
    if not is_test:
        done.update(newly_done)
        STATE_FILE.write_text(json.dumps(sorted(done), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        remaining = [t for t in targets if t["id"] not in done and t["date"] >= today]
        all_done = len(remaining) == 0
        print(f"newly_done={newly_done} remaining={len(remaining)}")

    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a") as f:
            f.write(f"found={'true' if newly_done else 'false'}\n")
            f.write(f"all_done={'true' if all_done else 'false'}\n")


if __name__ == "__main__":
    sys.exit(main())
