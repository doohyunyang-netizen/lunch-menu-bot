import os
import sys
import time
import base64
import requests
import re
import io
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from PIL import Image

GEMINI_API_KEY    = os.environ["GEMINI_API_KEY"]
# 10시 정각 예약 전송에 필요 (Doobot 앱의 Bot User OAuth Token, xoxb-로 시작)
SLACK_BOT_TOKEN   = os.environ.get("SLACK_BOT_TOKEN", "")
SLACK_CHANNEL_ID  = os.environ.get("SLACK_CHANNEL_ID", "")
# 위 두 값이 없을 때만 쓰는 예전 방식 (예약 불가, 즉시 전송)
SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL", "")
KAKAO_URL         = "https://pf.kakao.com/_yxgQDb/posts"

SEND_HOUR, SEND_MINUTE = 10, 0   # 메뉴 받을 시각 (한국시간)

KST        = ZoneInfo("Asia/Seoul")
STATE_FILE = Path("last_sent.txt")      # 오늘 이미 보냈는지 기록 (저장소에 커밋됨)
DEBUG_IMG  = Path("menu_image.jpg")     # 디버그용 캡처 (Actions 아티팩트로 저장)

# 앞에서부터 순서대로 시도. 2.0 계열은 2026-06-01에 종료돼서 뺐음.
MODELS = [
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash",
]


def today_kst():
    # GitHub 러너는 UTC라서 date.today()를 쓰면 날짜가 어긋날 수 있음
    return datetime.now(KST).date()


def already_sent_today() -> bool:
    return STATE_FILE.exists() and STATE_FILE.read_text().strip() == today_kst().isoformat()


def mark_sent():
    STATE_FILE.write_text(today_kst().isoformat() + "\n")


def get_latest_image() -> bytes | None:
    """카카오 채널 최신 글의 메뉴 이미지. 오늘 것인지는 Gemini가 사진 속 날짜로 판단."""
    last_error = None
    for attempt in range(1, 4):
        try:
            print(f"   시도 {attempt}/3")
            return _fetch_image()
        except Exception as e:
            last_error = e
            print(f"   실패: {e}")
            if attempt < 3:
                print("   10초 후 재시도...")
                time.sleep(10)

    raise last_error


def _fetch_image() -> bytes | None:
    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--window-size=1280,1800")
    opts.add_argument(
        "user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
    driver = webdriver.Chrome(options=opts)
    driver.set_page_load_timeout(60)
    try:
        driver.get(KAKAO_URL)
        WebDriverWait(driver, 20).until(
            EC.presence_of_element_located((By.TAG_NAME, "body"))
        )
        for _ in range(10):
            driver.execute_script("window.scrollBy(0, 300);")
            time.sleep(0.5)
        time.sleep(3)

        source = driver.page_source
        urls = list(dict.fromkeys(
            re.findall(r'https://k\.kakaocdn\.net/dn/[^"\']+/img_xl\.jpg', source)
        ))
        print(f"   img_xl URL {len(urls)}개 발견")

        if not urls:
            print("   이미지 URL을 찾지 못했어요.")
            return None

        img_url = urls[0]
        print(f"   선택: {img_url}")
        res = requests.get(img_url, timeout=15)
        res.raise_for_status()

        img_obj = Image.open(io.BytesIO(res.content)).convert("RGB")
        img_obj.thumbnail((1200, 1200))
        buf = io.BytesIO()
        img_obj.save(buf, format="JPEG", quality=85)
        data = buf.getvalue()
        DEBUG_IMG.write_bytes(data)
        return data

    finally:
        driver.quit()


def parse_menu_date(first_line: str):
    """'날짜: 26.12.10' 같은 줄에서 날짜를 꺼냄. 못 읽으면 None."""
    m = re.search(r"(\d{2,4})\s*[./\-년]\s*(\d{1,2})\s*[./\-월]\s*(\d{1,2})", first_line)
    if not m:
        return None
    y, mo, d = (int(x) for x in m.groups())
    if y < 100:
        y += 2000
    try:
        return datetime(y, mo, d).date()
    except ValueError:
        return None


def extract_menu(image_bytes: bytes) -> str | None:
    """Gemini API로 이미지에서 메뉴 추출 (모델 순차 시도).
    사진 속 날짜가 오늘이 아니면 None (아직 오늘 메뉴가 안 올라온 것)."""
    b64 = base64.standard_b64encode(image_bytes).decode("utf-8")

    text_prompt = (
        "이 이미지는 구내식당 메뉴판입니다.\n"
        "첫 줄에는 이미지에 적힌 날짜를 '날짜: YY.MM.DD' 형식으로 쓰세요 "
        "(예: 26.12.10.목 → '날짜: 26.12.10'). 날짜가 안 보이면 '날짜: 없음'.\n"
        "둘째 줄부터 이미지에 보이는 메뉴를 아래 형식으로 보기 좋게 정리해 주세요.\n\n"
        "형식 예시:\n"
        "🍜 국/찌개: 감자탕\n"
        "🍗 메인: 순살닭다리살양념볶음, 통살후르츠탕수육\n"
        "🥘 사이드: 해물부추전, 미니찐빵찜\n"
        "🥗 샐러드: 양배추샐러드\n"
        "🥒 김치/반찬: 수제깍두기, 콩나물무침, 배추김치\n"
        "🍰 후식: 필라델피아크림치즈, 누텔라쵸코, 제철과일\n"
        "☕ 음료: 매실차, 보리차, 믹스커피\n"
        "🌙 저녁: 김치찌개/된장찌개 (17:30~20:30, 돌판고기 ~22:00)\n\n"
        "메뉴판에 번호만 매겨져 있으면 음식 종류를 보고 알맞은 항목으로 나누세요. "
        "인사말이나 설명 문장 없이 위 형식의 줄만 출력하세요. "
        "마크다운 굵게(**)는 쓰지 마세요. "
        "이미지에 없는 항목은 생략하고, "
        "각 줄 앞에 어울리는 이모지를 붙여 주세요. "
        "메뉴 정보가 전혀 보이지 않으면 "
        "'메뉴 이미지를 확인할 수 없습니다.'라고만 답해 주세요."
    )

    payload = {
        "contents": [{
            "parts": [
                {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
                {"text": text_prompt}
            ]
        }]
    }

    for model in MODELS:
        print(f"   모델 시도: {model}")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        res = requests.post(
            url, json=payload, timeout=60,
            headers={"x-goog-api-key": GEMINI_API_KEY},  # 키가 로그 URL에 안 찍히게 헤더로
        )
        print(f"   응답코드: {res.status_code}")
        if res.status_code == 200:
            text = res.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
            text = text.replace("**", "")
            first, _, rest = text.partition("\n")
            menu_date = parse_menu_date(first)
            print(f"   사진 속 날짜: {first.strip()} → {menu_date}")
            if menu_date is None:
                # 날짜를 못 읽은 날은 그냥 보냄 (최신 글이라 대부분 오늘 것)
                print("   날짜를 못 읽었지만 최신 글이라 그대로 보내요.")
                return (rest if first.strip().startswith("날짜") else text).strip()
            if menu_date != today_kst():
                print(f"   최신 메뉴가 오늘({today_kst()}) 것이 아니에요. 다음 회차에 다시 확인.")
                return None
            return rest.strip()
        print(f"   실패: {res.text[:200]}")

    raise Exception("모든 Gemini 모델 시도 실패")


def _slack_api(method: str, payload: dict) -> dict:
    res = requests.post(
        f"https://slack.com/api/{method}",
        json=payload,
        headers={"Authorization": f"Bearer {SLACK_BOT_TOKEN}"},
        timeout=15,
    )
    data = res.json()
    if not data.get("ok"):
        # 예: channel_not_found / not_in_channel(봇을 채널에 초대 필요) / is_archived / invalid_auth
        raise Exception(f"Slack {method} 실패: {data.get('error')}")
    return data


def send_to_slack(menu_text: str):
    today = today_kst().strftime("%Y년 %m월 %d일")
    text = f"🍽️ *{today} 점심 메뉴*\n{menu_text}"

    if SLACK_BOT_TOKEN and SLACK_CHANNEL_ID:
        try:
            _send_with_token(text)
            return
        except Exception as e:
            if not SLACK_WEBHOOK_URL:
                raise
            # 예: invalid_auth (회사 IP 제한으로 토큰이 막힌 경우) → 웹훅으로 대신 보냄
            print(f"   토큰 전송 실패({e}) → 웹훅으로 보내요.")

    _send_with_webhook(text)


def _send_with_token(text: str):
    """봇 토큰 방식: 10시 전이면 슬랙 예약 전송, 지났으면 즉시 전송"""
    now = datetime.now(KST)
    send_at = now.replace(hour=SEND_HOUR, minute=SEND_MINUTE, second=0, microsecond=0)
    # 슬랙 예약은 최소 몇십 초 뒤여야 해서 2분 여유를 둠
    if (send_at - now).total_seconds() > 120:
        _slack_api("chat.scheduleMessage", {
            "channel": SLACK_CHANNEL_ID,
            "text": text,
            "post_at": int(send_at.timestamp()),
        })
        print(f"Slack 예약 완료! {send_at:%H:%M}에 전송됩니다.")
    else:
        # 10시 직전이거나 지났으면(메뉴가 늦게 올라온 날) 바로 보냄
        _slack_api("chat.postMessage", {"channel": SLACK_CHANNEL_ID, "text": text})
        print("Slack 즉시 전송 완료! (10시 직전/이후라 예약 없이 보냄)")


def _send_with_webhook(text: str):
    """웹훅 방식: 회사 IP 제한에 안 걸림. 예약이 안 돼서 10시까지 기다렸다 보냄"""
    if not SLACK_WEBHOOK_URL:
        raise Exception("SLACK_BOT_TOKEN+SLACK_CHANNEL_ID 또는 SLACK_WEBHOOK_URL이 필요해요.")

    # 웹훅은 예약 전송이 안 돼서, 10시 전에 찾았으면 10시까지 기다렸다가 보냄
    now = datetime.now(KST)
    send_at = now.replace(hour=SEND_HOUR, minute=SEND_MINUTE, second=0, microsecond=0)
    wait = (send_at - now).total_seconds()
    if 0 < wait <= 90 * 60:
        print(f"   {send_at:%H:%M}까지 {int(wait // 60)}분 기다렸다가 보내요...")
        time.sleep(wait)
    res = requests.post(SLACK_WEBHOOK_URL, json={"text": text}, timeout=15)
    if res.status_code != 200:
        # 예: channel_is_archived(채널 보관됨), no_service(웹훅 삭제됨), invalid_token
        raise Exception(f"Slack 전송 실패 {res.status_code}: {res.text}")
    print("Slack 전송 완료! (웹훅 방식)")


def main():
    if already_sent_today():
        print("오늘은 이미 보냈어요. 종료합니다.")
        return

    print("1) 최신 게시글 이미지 가져오는 중...")
    img = get_latest_image()

    if img is None:
        print("   이미지를 못 찾아 종료합니다. (다음 예약 시간에 다시 확인)")
        return

    print(f"   완료 ({len(img):,} bytes)")

    print("2) Gemini로 메뉴 분석 중...")
    menu = extract_menu(img)
    if menu is None:
        print("   오늘 메뉴가 아직 없어 종료합니다. (다음 예약 시간에 다시 확인)")
        return
    print("   추출된 메뉴:\n", menu)

    print("3) Slack으로 전송 중...")
    send_to_slack(menu)
    mark_sent()
    print("완료!")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"오류: {e}")
        sys.exit(1)
