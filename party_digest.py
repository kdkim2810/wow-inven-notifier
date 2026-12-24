import json
import os
import re
from pathlib import Path
from datetime import datetime, timezone, timedelta

CONTROL_FILE = Path("party_alert_control.json")
STATE_FILE = Path("party_digest_state.json")
WEBHOOK_ENV = "DISCORD_PARTY_WEBHOOK"
MAX_AGE_HOURS = 4
REVIEW_QUEUE_MAX = 50
REVIEW_QUEUE_MAX_AGE_DAYS = 7
DISCORD_MESSAGE_LIMIT = 1900

RECRUIT = re.compile(r"(구함|구인|모집|자리|모셔요|모셔|모십니다|구합니다|충원|합류|대타|한\s*자리|자리\s*있)", re.I)
NEXT_SEASON = re.compile(r"(3\s*시즌)", re.I)
ROLE = re.compile(r"(?:법사|마법사|비법|비전\s*법사|화법|냉법|원딜|원거리\s*딜러|근딜|딜러|딜\s*아무나|아무\s*딜|(?<![가-힣])딜(?![가-힣])|알\s*특임|특임\s*딜러|특임딜|특임|탱커|탱[0-9]?|죽탱|보기|전탱|악탱|양조|수드|혈죽|힐러|힐사제|신사|수사|회드|운무|복술|신기|보존|냥꾼|사냥꾼|조드|야드|흑마|전클|악딜|풍운|고술|정술|암사|암흑사제|징기|무전|분전|냉죽|부죽|도적|기원사|증강|황폐|파멸|법[0-9]+|법(?=\s*(?:구함|구인|모집|자리|한\s*자리)))", re.I)
CUSTOMER_ONLY = re.compile(r"(손님\s*(모집|구함|구합니다|자리|팟)|손님팟\s*(판매|모집)|손님\s*자리)", re.I)
CUSTOMER_WITH_ROLE = re.compile(r"(손님.{0,60}(법사|마법사|딜러|딜|원딜|근딜|알\s*특임|특임|탱커|탱|힐러|힐|냥꾼|죽탱|전클)|(?:법사|마법사|딜러|딜|원딜|근딜|특임|탱커|탱|힐러|힐|냥꾼|죽탱|전클).{0,60}손님)", re.I)
COMPLETED = re.compile(r"(구인\s*완료|모집\s*완료|인원\s*완료|마감|마감합니다|모집끝|구인끝|완료했습니다)", re.I)
ULATEK = re.compile(r"(울라텍|울라.?텍)", re.I)
KEYSIX = re.compile(r"(키식스|키\s*식스)", re.I)
TRIAL = re.compile(r"(트라이|학습|연습|진도팟)", re.I)
TRIAL_FEE = re.compile(r"(대타비|대타\s*비|대타\s*비용|대타비용|대타\s*페이|대타페이|용병비|용병\s*비|교체비|교체\s*비)", re.I)
NO_TRIAL_FEE = re.compile(r"(대타비\s*(없음|없습니다|미정|X|x)|대타\s*비용\s*(없음|없습니다|미정)|용병비\s*(없음|없습니다|미정)|교체비\s*(없음|없습니다|미정)|대타비\s*미포함)", re.I)
KNOWN_CLEAR = re.compile(r"(올킬|178|올신화|올신)", re.I)
ULATEK_ROUTE = re.compile(r"1\s*[,./+ㆍ ]\s*7\s*[,./+ㆍ ]\s*8(?:\s*[,./+ㆍ ]\s*2)?", re.I)
REKILL = re.compile(r"(리클|리클팟|재클|재진행)", re.I)
DISCUSSION = re.compile(r"(질문|후기|공략|팁|정보|토론|어떻게|가능한가요|추천)", re.I)
MAGE_TERMS = re.compile(r"(비전\s*법사|마법사|법사|비법|화법|냉법|법[0-9]+|법(?=\s*(?:구함|구인|모집|자리|한\s*자리)))", re.I)
MAGE_EXCLUDED = re.compile(r"(?:법사|마법사|비법|화법|냉법)\s*(?:제외|불가|X|x|안\s*받|안받)", re.I)
GENERAL_MAGE_ROLES = re.compile(r"(원딜|원거리\s*딜러|근딜|딜러|딜\s*아무나|아무\s*딜|알\s*특임|특임\s*딜러|특임딜|특임|전클)", re.I)
CLASS_NAMES = re.compile(r"(사냥꾼|냥꾼|조드|야드|수드|회드|도적|흑마|죽탱|혈죽|냉죽|부죽|보기|전탱|무전|분전|악딜|풍운|양조|운무|고술|정술|복술|신기|신사|수사|암사|징기|기원사|증강|황폐|파멸)", re.I)
CLASS_ROLE_CONTEXT = re.compile(r"(구인\s*클래스|모집\s*클래스|딜러\s*[:：]|원딜\s*[:：]|근딜\s*[:：]|탱커?\s*[:：]|힐러\s*[:：]|구인\s*자리|모집\s*자리)", re.I)
CLASS_ONLY_HINT = re.compile(r"(만\s*(?:모집|구인|받|가능|충원)?|전용|한정)", re.I)

def mage_eligibility(title, body):
    """Return include/exclude/review for Mage-focused party recruitment."""
    text = f"{title} {body or ''}"
    if MAGE_EXCLUDED.search(text):
        return "exclude"
    if MAGE_TERMS.search(text) or re.search(r"전클", text, re.I):
        return "include"
    classes = CLASS_NAMES.findall(text)
    if classes:
        if CLASS_ROLE_CONTEXT.search(text) or CLASS_NAMES.search(title) or CLASS_ONLY_HINT.search(text):
            return "exclude"
        return "review"
    if GENERAL_MAGE_ROLES.search(text):
        return "include"
    # 탱커·힐러 자리만 여는 글은 법사가 들어갈 자리가 없으므로 검토 대상이 아니다.
    if re.search(r"(탱커|탱[0-9]?|죽탱|보기|전탱|악탱|양조|힐러|힐사제|신사|수사|회드|운무|복술|신기|보존)", text, re.I):
        return "exclude"
    return "review"

def enabled():
    try:
        return json.loads(CONTROL_FILE.read_text(encoding="utf-8")).get("enabled") is True
    except (OSError, ValueError, AttributeError):
        return False

def classify(title, body):
    text = f"{title} {body}"
    # "3시즌" 구인은 다음 시즌 인원 모집이므로 현재 시즌 파티 알림에서 제외한다.
    if NEXT_SEASON.search(text):
        return None
    if not RECRUIT.search(text) or not ROLE.search(text):
        return None
    if mage_eligibility(title, body) != "include":
        return None
    if DISCUSSION.search(title) and not re.search(r"(구함|구인|모집|구합니다|모십니다)", title):
        return None
    if CUSTOMER_ONLY.search(text) and not CUSTOMER_WITH_ROLE.search(text):
        return None
    # 178/올신/올킬은 현재 울라텍 레이드의 통용 구인 표기이므로
    # 게시글에 보스 이름(울라텍)이 직접 적히지 않아도 분류한다.
    is_route = bool(ULATEK_ROUTE.search(text))
    is_ulatek = bool(ULATEK.search(text) or KNOWN_CLEAR.search(text) or is_route or (REKILL.search(text) and re.search(r"(?:1\s*[,./+ㆍ ]\s*7|이지보스|넴드)", text, re.I)))
    is_keysix = bool(KEYSIX.search(text))
    if not (is_ulatek or is_keysix):
        return None
    if is_ulatek:
        if TRIAL.search(text) and (not TRIAL_FEE.search(text) or NO_TRIAL_FEE.search(text)):
            return None
        if not TRIAL.search(text) and not KNOWN_CLEAR.search(text) and not REKILL.search(text) and not is_route:
            return None
    if is_keysix:
        category = "키식스"
    elif re.search(r"178", text, re.I):
        category = "울라텍 · 178"
    elif re.search(r"올신화|올신", text, re.I):
        category = "울라텍 · 올신화"
    elif re.search(r"올킬", text, re.I):
        category = "울라텍 · 올킬"
    elif REKILL.search(text):
        category = "울라텍 · 리클"
    elif is_route:
        category = "울라텍 · 기타(지정 넴드)"
    else:
        category = "울라텍 · 트라이"
    return {"status": "completed" if COMPLETED.search(title) else "open",
            "kind": "키식스" if is_keysix else "울라텍", "category": category}

def load_state():
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or not isinstance(state.get("posts", []), list):
            raise ValueError("invalid state")
        return state
    except FileNotFoundError:
        return {"posts": [], "runs": 0}
    except (OSError, ValueError):
        # 손상 상태를 임의 초기화하면 누락될 수 있으므로 실행을 중단한다.
        raise RuntimeError("파티 알림 대기열 상태 파일 손상")

def save_state(state):
    temp = STATE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(STATE_FILE)

def load_review_queue():
    path = Path("party_review_queue.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("posts", []), list):
            raise ValueError("invalid review queue")
        return data
    except FileNotFoundError:
        return {"posts": []}
    except (OSError, ValueError):
        raise RuntimeError("파찾 상세 검토 보관함 파일 손상")

def save_review_queue(queue):
    path = Path("party_review_queue.json")
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(queue, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)

def prune_review_queue(queue, now=None):
    """오래된 검토 항목을 버리고 보관함 크기를 상한으로 제한한다."""
    now = now or datetime.now(timezone.utc)
    kept = []
    for item in queue.get("posts", []):
        try:
            added = datetime.fromisoformat(item["added_at"])
            if added.tzinfo is None:
                added = added.replace(tzinfo=timezone.utc)
        except (KeyError, ValueError, TypeError):
            continue
        if now - added <= timedelta(days=REVIEW_QUEUE_MAX_AGE_DAYS):
            # 과거 형식에 남은 본문(연락처 포함 가능)은 공개 저장소에 두지 않는다.
            kept.append({key: value for key, value in item.items() if key != "body"})
    queue["posts"] = kept[-REVIEW_QUEUE_MAX:]
    return queue


def add_post(post, body):
    if not enabled():
        return
    title = post.get("title", "")
    text = f"{title} {body or ''}"
    if NEXT_SEASON.search(text) or not RECRUIT.search(text) or not ROLE.search(text):
        return
    if not (ULATEK.search(text) or KNOWN_CLEAR.search(text) or REKILL.search(text) or KEYSIX.search(text) or ULATEK_ROUTE.search(text)):
        return
    if DISCUSSION.search(title) and not re.search(r"(구함|구인|모집|구합니다|모십니다)", title):
        return
    if CUSTOMER_ONLY.search(text) and not CUSTOMER_WITH_ROLE.search(text):
        return
    eligibility = mage_eligibility(title, body)
    if eligibility == "review":
        queue = prune_review_queue(load_review_queue())
        if not any(str(item.get("id")) == str(post.get("id")) for item in queue["posts"]):
            queue["posts"].append({
                "id": post.get("id"),
                "title": title,
                # 본문 전체를 커밋 히스토리에 남기지 않는다. 판단 근거는 링크로 확인한다.
                "link": post.get("link", ""),
                "added_at": datetime.now(timezone.utc).isoformat(),
                "reason": "모집 대상 클래스에 법사 포함 여부를 자동 판별하기 어려움"
            })
            prune_review_queue(queue)
            save_review_queue(queue)
            print(f"파찾 상세 수동 검토 보관: {post.get('id')}")
        return
    if eligibility == "exclude":
        print(f"파찾 상세 제외(법사 모집 대상 아님): {post.get('id')}")
        return
    match = classify(title, body)
    if not match:
        return
    state = load_state()
    if any(str(item.get("id")) == str(post.get("id")) for item in state["posts"]):
        return
    state["posts"].append({"id": post["id"], "title": post["title"][:250],
                           "link": post["link"], "added_at": datetime.now(timezone.utc).isoformat(),
                           **match})
    save_state(state)
    print(f"파티 상세 대기열 추가: {post['id']} ({match['kind']}, {match['status']})")

def build_message(posts):
    now = datetime.now(timezone.utc)
    fresh = []
    for item in posts:
        try:
            created = datetime.fromisoformat(item["added_at"])
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if now - created <= timedelta(hours=MAX_AGE_HOURS):
                fresh.append(item)
        except (KeyError, ValueError, TypeError):
            continue
    active = [p for p in fresh if p["status"] == "open"]
    done = [p for p in fresh if p["status"] == "completed"]
    ulatek = [p for p in fresh if p.get("kind") == "울라텍"]
    keysix = [p for p in fresh if p.get("kind") == "키식스"]
    lines = [
        "📣 **파티 구인 상세 모음**",
        f"📊 **최근 수집 현황: 총 {len(fresh)}건**",
        f"• 울라텍 계열: **{len(ulatek)}건**",
        f"  └ 올신화 {sum(p.get('category') == '울라텍 · 올신화' for p in ulatek)}건 / 178 {sum(p.get('category') == '울라텍 · 178' for p in ulatek)}건 / 올킬 {sum(p.get('category') == '울라텍 · 올킬' for p in ulatek)}건 / 지정 넴드 {sum(p.get('category') == '울라텍 · 기타(지정 넴드)' for p in ulatek)}건 / 리클 {sum(p.get('category') == '울라텍 · 리클' for p in ulatek)}건 / 트라이 {sum(p.get('category') == '울라텍 · 트라이' for p in ulatek)}건",
        f"• 키식스: **{len(keysix)}건**",
        f"• 모집 중 {len(active)}건 / 구인 완료 {len(done)}건",
    ]
    for label, group in (("🟢 모집 중", active), ("⚪ 구인 완료 · 하단 별도", done)):
        if not group:
            continue
        lines += ["", f"**{label} ({len(group)}건)**"]
        for p in group:
            category = p.get("category", p.get("kind", "기타"))
            lines.append(f"• **[{category}]** [{p['title']}]({p['link']})")
    if not fresh:
        lines += ["", "현재 새로 수집된 조건에 맞는 구인 글이 없습니다."]
    return "\n".join(lines), fresh

def current_kst_hour(now=None):
    kst = timezone(timedelta(hours=9))
    current = (now or datetime.now(timezone.utc)).astimezone(kst)
    return current, current.strftime("%Y-%m-%d-%H")

def split_message(message, limit=DISCORD_MESSAGE_LIMIT):
    """Discord 길이 제한 안에 들어가도록 줄 단위로 나눈다."""
    chunks, current = [], ""
    for line in message.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or [""]


def _post_webhook(webhook, content):
    import time
    import requests
    for attempt in range(3):
        response = requests.post(webhook, json={"content": content, "allowed_mentions": {"parse": []}},
                                 timeout=(10, 30), allow_redirects=False)
        if 200 <= response.status_code < 300:
            return
        if response.status_code == 429 and attempt < 2:
            try:
                wait = float(response.json().get("retry_after", 5))
            except (ValueError, TypeError, AttributeError):
                wait = 5
            if wait > 60:
                break
            time.sleep(max(wait, 1))
            continue
        break
    raise RuntimeError(f"파티 상세 웹훅 전송 실패: HTTP {response.status_code}")


def is_digest_send_time(state, now=None):
    current, hour_key = current_kst_hour(now)
    # 외부 15분 주기 cron 중 KST 3시간 간격(00, 03, ..., 21시)의 첫 실행만 발송한다.
    if state.get("last_sent_hour") == hour_key:
        return False
    if current.hour % 3 == 0 and current.minute < 15:
        return True
    # 발송 창을 놓쳤으면, 발송 시각 전에 쌓인 글이 있을 때만 늦게라도 보낸다.
    # (다음 3시간 뒤로 밀리면 오래된 글이 버려지기 때문)
    slot_start = current.replace(minute=0, second=0, microsecond=0)
    slot_start = slot_start.replace(hour=current.hour - current.hour % 3)
    slot_key = slot_start.strftime("%Y-%m-%d-%H")
    if state.get("last_sent_hour") == slot_key:
        return False
    for item in state.get("posts", []):
        try:
            added = datetime.fromisoformat(item["added_at"]).astimezone(slot_start.tzinfo)
        except (KeyError, ValueError, TypeError):
            continue
        if added < slot_start:
            return True
    return False

def tick_and_maybe_send():
    if not enabled():
        print("파티 상세 알림 일시정지: 대기열 보존")
        return
    state = load_state()
    if not is_digest_send_time(state):
        current, _ = current_kst_hour()
        print(f"파티 상세 집계 대기: 다음 3시간 단위 발송 (현재 KST {current:%H:%M})")
        return
    current, _ = current_kst_hour()
    slot_start = current.replace(hour=current.hour - current.hour % 3, minute=0, second=0, microsecond=0)
    hour_key = slot_start.strftime("%Y-%m-%d-%H")
    message, fresh = build_message(state["posts"])
    state["posts"] = fresh
    webhook = os.environ.get(WEBHOOK_ENV)
    if not webhook:
        raise RuntimeError("DISCORD_PARTY_WEBHOOK Secret 누락 또는 Actions 환경변수 미설정")
    for chunk in split_message(message):
        _post_webhook(webhook, chunk)
    try:
        queue = load_review_queue()
        before = list(queue["posts"])
        prune_review_queue(queue)
        if queue["posts"] != before:
            save_review_queue(queue)
    except RuntimeError:
        pass
    # 발송 성공 후에만 해당 배치를 비우고 해당 시각의 중복 발송을 막는다.
    state["posts"] = []
    state["last_sent_hour"] = hour_key
    save_state(state)
    print(f"파티 상세 3시간 모음 전송 성공: {len(fresh)}건 (KST {hour_key})")


def test_webhook_once():
    flag = Path("party_webhook_test.json")
    try:
        config = json.loads(flag.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        raise RuntimeError("파티 웹훅 테스트 설정 파일 손상")
    if config.get("pending") is not True:
        return
    webhook = os.environ.get(WEBHOOK_ENV)
    if not webhook:
        raise RuntimeError("DISCORD_PARTY_WEBHOOK Secret 누락: 연결 테스트 보류")
    import requests
    response = requests.post(webhook, json={"content": "✅ #파찾-상세 웹훅 연결 테스트 성공", "allowed_mentions": {"parse": []}},
                             timeout=(10, 30), allow_redirects=False)
    if not 200 <= response.status_code < 300:
        raise RuntimeError(f"파티 웹훅 연결 테스트 실패: HTTP {response.status_code}")
    flag.write_text(json.dumps({"pending": False}, ensure_ascii=False, indent=2), encoding="utf-8")
    print("파티 상세 채널 실제 웹훅 발송 테스트 성공")
