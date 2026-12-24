import argparse
import json
import math
import os
import random
import re
import smtplib
import socket
import ssl
import time
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from html import escape
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, quote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
import party_digest

WEBHOOK_URL = os.environ.get('DISCORD_WEBHOOK')
GMAIL_USER = os.environ.get('GMAIL_USER')
GMAIL_APP_PASSWORD = os.environ.get('GMAIL_APP_PASSWORD')
BOARD_URL = 'https://www.inven.co.kr/board/wow/2972'
LAST_ID_FILE = 'last_id.txt'
FAIL_COUNT_FILE = 'fail_count.txt'
FAIL_ALERT_SENT_FILE = 'fail_alert_sent.txt'
FAILURE_EVENTS_FILE = 'failure_events.json'
ADAPTIVE_STATE_FILE = 'adaptive_state.json'
ADAPTIVE_RECENT_CYCLES_MAX = 50
# 평소 시도는 짧게 끊고 재시도하되, 마지막 시도만 읽기 timeout을 늘려
# 느리지만 결국 응답하는 경우를 살리는지 계측으로 검증한다.
DIRECT_TIMEOUT = (8, 20)
DIRECT_FINAL_TIMEOUT = (8, 40)
PROXY_TIMEOUT = (8, 18)
PROXY_FINAL_TIMEOUT = (8, 36)
# 연속 실패가 쌓인 보조 경로는 하루 동안 건너뛰고, 쿨다운이 끝나면
# 한 번 다시 확인(프로브)한다. CorsProxy/CodeTabs가 16회 연속 실패로
# 죽은 경로임이 실측돼(2026-12-22) 매 사이클 두드리지 않기 위함이다.
ROUTE_COOLDOWN_CONSECUTIVE_FAILURES = 8
ROUTE_COOLDOWN_HOURS = 24
# 메일은 예외 상황 전용이다. 고립된 일시 실패는 장부에만 기록하고,
# 1시간(연속 4사이클) 이상 성공이 없거나, 스스로 낫지 않는 유형이거나,
# 24시간 실패가 급증했을 때만 보낸다.
FAILURE_ALERT_THRESHOLD = 4
# 고립 실패가 하루 12회 수준으로 일상적으로 발생하는 것이 실측돼(2026-12-21),
# 급증 기준은 그 두 배인 24회(하루 사이클의 1/4)로 둔다.
FAILURE_SURGE_THRESHOLD = 24
FAILURE_EVENTS_MAX = 200
# 본문을 못 찾은 글이 연속으로 이만큼 쌓이면 개별 글의 삭제가 아니라
# 게시판 본문 구조 변경으로 보고 파싱 실패로 알린다.
BODY_MISSING_ALERT_THRESHOLD = 3
ACTIONABLE_CATEGORIES = {'parse', 'state', 'config', 'discord_actionable'}
KST = timezone(timedelta(hours=9))
MAX_PAGES = 20
HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36'}


def read_counter(path):
    try:
        value = int(Path(path).read_text(encoding='utf-8').strip())
    except FileNotFoundError:
        if path == LAST_ID_FILE:
            raise RuntimeError('마지막 처리 ID 파일 없음: 알림 누락 방지를 위해 실행 중단') from None
        return 0
    except (ValueError, OSError):
        raise RuntimeError(f'{path}: 상태 파일 읽기 실패. 원본 보존') from None
    if value < 0:
        raise ValueError(f'{path}: 음수 상태 값')
    return value


def write_counter(path, value):
    temporary = Path(str(path) + '.tmp')
    temporary.write_text(str(value), encoding='utf-8')
    temporary.replace(path)


class PostNotFoundError(RuntimeError):
    """A single board post disappeared or became unavailable (HTTP 404)."""


def _exception_detail(exc):
    """Return useful, credential-free transport details from requests/urllib3 errors."""
    parts = []
    seen = set()
    current = exc
    for _ in range(5):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        name = type(current).__name__
        message = str(current).strip()
        # Never include URL query strings, credentials, or long arbitrary payloads.
        message = re.sub(r'https?://[^\s)]+', lambda m: urlparse(m.group(0)).scheme + '://' + (urlparse(m.group(0)).hostname or 'host'), message)
        message = re.sub(r'(?i)(authorization|cookie|token|password)=?[^ ,;)]*', r'\1=[redacted]', message)
        # Keep only actionable transport/system diagnostics; arbitrary exception
        # payloads may contain URLs, test sentinels, or private request data.
        useful = re.search(
            r'(?i)(errno\\s*\\d+|name or service not known|temporary failure in name resolution|'
            r'network is unreachable|connection refused|connection reset|timed out|'
            r'timed out|certificate verify failed|ssl error|handshake failure|'
            r'no route to host|broken pipe)',
            message,
        )
        message = message[:240] if useful else ''
        if message and message != name and message not in parts:
            parts.append(f'{name}: {message}')
        reason = getattr(current, 'reason', None)
        current = reason if isinstance(reason, BaseException) else current.__cause__ or current.__context__
    return ' <- '.join(parts)


def _http_failure_reason(exc):
    response = getattr(exc, 'response', None)
    status = getattr(response, 'status_code', None)
    if status is not None:
        headers = getattr(response, 'headers', {}) or {}
        retry_after = headers.get('Retry-After')
        suffix = f', Retry-After={retry_after}' if retry_after else ''
        return f'HTTP {status}{suffix}'
    detail = _exception_detail(exc)
    return f'{type(exc).__name__}: {detail}' if detail else type(exc).__name__


def diagnose_network_path(host='www.inven.co.kr', timeout=5):
    """Probe DNS, TCP/443 and TLS/SNI from the same Actions runner after a failure."""
    started = time.monotonic()
    try:
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        ips = list(dict.fromkeys(item[4][0] for item in addresses))
        dns_ms = (time.monotonic() - started) * 1000
        print(f'네트워크 진단 DNS 성공: {host} -> {", ".join(ips[:4])}, {dns_ms:.0f}ms', flush=True)
    except OSError as exc:
        print(f'네트워크 진단 DNS 실패: {host}, {type(exc).__name__}: {str(exc)[:180]}', flush=True)
        return {'dns': 'failed', 'tcp': 'not_run', 'tls': 'not_run'}

    tcp_started = time.monotonic()
    try:
        raw_socket = socket.create_connection((host, 443), timeout=timeout)
        tcp_ms = (time.monotonic() - tcp_started) * 1000
        print(f'네트워크 진단 TCP 성공: {host}:443, {tcp_ms:.0f}ms', flush=True)
    except OSError as exc:
        print(f'네트워크 진단 TCP 실패: {host}:443, {type(exc).__name__}: {str(exc)[:180]}', flush=True)
        return {'dns': 'ok', 'tcp': 'failed', 'tls': 'not_run'}

    tls_started = time.monotonic()
    try:
        with raw_socket:
            context = ssl.create_default_context()
            with context.wrap_socket(raw_socket, server_hostname=host) as secured:
                tls_ms = (time.monotonic() - tls_started) * 1000
                print(f'네트워크 진단 TLS 성공: {host}, {secured.version()}, {tls_ms:.0f}ms', flush=True)
    except (OSError, ssl.SSLError) as exc:
        print(f'네트워크 진단 TLS 실패: {host}, {type(exc).__name__}: {str(exc)[:180]}', flush=True)
        return {'dns': 'ok', 'tcp': 'ok', 'tls': 'failed'}
    return {'dns': 'ok', 'tcp': 'ok', 'tls': 'ok'}


# --- 2a 계측: 시도별 경로/결과/지연을 집계만 한다. 동작은 바꾸지 않는다. ---
_ATTEMPT_LOG = []


def _attempt_target(url):
    path = urlparse(url).path
    return 'post' if re.fullmatch(r'/board/wow/2972/\d+/?', path) else 'list'


def _record_attempt(route, outcome, started, url):
    _ATTEMPT_LOG.append({
        'route': route,
        'outcome': outcome,
        'target': _attempt_target(url),
        'latency_ms': int((time.monotonic() - started) * 1000),
    })


def _outcome_of(exc):
    status = getattr(getattr(exc, 'response', None), 'status_code', None)
    return f'http_{status}' if status else type(exc).__name__


def load_adaptive_state():
    try:
        data = json.loads(Path(ADAPTIVE_STATE_FILE).read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            raise ValueError('상태 형식 오류')
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError):
        print('적응 상태 파일 손상: 새 상태로 시작합니다')
        data = {}
    data.setdefault('version', 1)
    data.setdefault('routes', {})
    data.setdefault('cycles', {'total': 0, 'success': 0, 'failure': 0, 'maintenance': 0})
    data.setdefault('recent_cycles', [])
    data.setdefault('updated_at', None)
    return data


def flush_adaptive_state(cycle_outcome, cycle_started=None, now=None):
    """이번 사이클 시도 기록을 집계해 저장한다. 실패해도 본 작업을 막지 않는다."""
    global _ATTEMPT_LOG
    attempts, _ATTEMPT_LOG = _ATTEMPT_LOG, []
    try:
        now = now or datetime.now(KST)
        state = load_adaptive_state()
        for attempt in attempts:
            route = state['routes'].setdefault(attempt['route'], {
                'attempts': 0, 'successes': 0, 'failures': 0,
                'ewma_success': None, 'total_latency_ms': 0,
                'outcomes': {}, 'last_success_at': None,
                'last_failure_at': None, 'last_outcome': None,
            })
            success = attempt['outcome'] in ('success', 'success_slow')
            if 'consecutive_failures' not in route:
                # 기존 상태에는 연속 실패 수가 없다. 성공이 한 번도 없으면
                # 누적 실패 전체가 연속 실패로 이어진 것으로 본다.
                route['consecutive_failures'] = route['failures'] if route['successes'] == 0 else 0
            route['consecutive_failures'] = 0 if success else route['consecutive_failures'] + 1
            route['attempts'] += 1
            route['successes' if success else 'failures'] += 1
            value = 1.0 if success else 0.0
            route['ewma_success'] = value if route['ewma_success'] is None else round(
                route['ewma_success'] + 0.2 * (value - route['ewma_success']), 4)
            route['total_latency_ms'] += attempt['latency_ms']
            route['outcomes'][attempt['outcome']] = route['outcomes'].get(attempt['outcome'], 0) + 1
            route['last_outcome'] = attempt['outcome']
            route['last_success_at' if success else 'last_failure_at'] = now.isoformat()
        cycles = state['cycles']
        cycles['total'] = cycles.get('total', 0) + 1
        cycles[cycle_outcome] = cycles.get(cycle_outcome, 0) + 1
        state['recent_cycles'].append({
            'at': now.isoformat(),
            'outcome': cycle_outcome,
            'attempts': len(attempts),
            'routes': [a['route'] for a in attempts],
            'duration_ms': int((time.monotonic() - cycle_started) * 1000) if cycle_started else None,
        })
        state['recent_cycles'] = state['recent_cycles'][-ADAPTIVE_RECENT_CYCLES_MAX:]
        state['updated_at'] = now.isoformat()
        temporary = Path(ADAPTIVE_STATE_FILE + '.tmp')
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        temporary.replace(ADAPTIVE_STATE_FILE)
        return state
    except Exception as exc:
        print(f'적응 상태 저장 실패(무시): {type(exc).__name__}')
        return None


def _success_outcome(started, normal_read_seconds):
    # 늘린 timeout 덕분에 살았는지 구분할 수 있게 느린 성공을 따로 기록한다.
    elapsed = time.monotonic() - started
    return 'success_slow' if elapsed > normal_read_seconds else 'success'


def _route_in_cooldown(route_stats, now=None):
    """연속 실패가 기준 이상이고 마지막 실패가 쿨다운 기간 안이면 True."""
    if not route_stats:
        return False
    consecutive = route_stats.get('consecutive_failures')
    if consecutive is None:
        consecutive = route_stats.get('failures', 0) if route_stats.get('successes', 0) == 0 else 0
    if consecutive < ROUTE_COOLDOWN_CONSECUTIVE_FAILURES:
        return False
    last_failure = _parse_time(route_stats.get('last_failure_at'))
    if last_failure is None:
        return False
    now = now or datetime.now(KST)
    return now - last_failure < timedelta(hours=ROUTE_COOLDOWN_HOURS)


def fetch_with_retry(url, retries=4, delay=4, proxy_fallback=False):
    """Fetch Inven with bounded retries and independently diagnosed read-only fallbacks."""
    if retries < 1:
        raise ValueError('인벤 요청 횟수는 1 이상이어야 합니다')
    last_reason = '원인 미확인'
    fallback_allowed = False

    for attempt in range(1, retries + 1):
        print(f'인벤 직접 요청 시작 [{attempt}/{retries}]', flush=True)
        started = time.monotonic()
        timeout = DIRECT_FINAL_TIMEOUT if attempt == retries else DIRECT_TIMEOUT
        try:
            response = requests.get(url, headers=HEADERS, timeout=timeout)
            response.raise_for_status()
            if not response.content:
                _record_attempt('direct', 'empty_body', started, url)
                raise RuntimeError('인벤 직접 응답 본문이 비어 있습니다')
            _record_attempt('direct', _success_outcome(started, DIRECT_TIMEOUT[1]), started, url)
            print(f'인벤 직접 응답: HTTP {response.status_code}, {len(response.content)} bytes', flush=True)
            return response
        except requests.RequestException as exc:
            _record_attempt('direct', _outcome_of(exc), started, url)
            last_reason = _http_failure_reason(exc)
            response = getattr(exc, 'response', None)
            status = getattr(response, 'status_code', None)
            print(f'인벤 직접 요청 실패 [{attempt}/{retries}]: {last_reason}', flush=True)
            if status == 404:
                raise PostNotFoundError('게시글 상세 페이지 없음: HTTP 404') from None

            transient = (
                isinstance(exc, (requests.Timeout, requests.ConnectionError))
                or status in (408, 429)
                or (status is not None and 500 <= status < 600)
            )
            if isinstance(exc, requests.exceptions.SSLError):
                transient = False
            fallback_allowed = fallback_allowed or transient or status == 403
            if status == 403 and proxy_fallback:
                print('인벤 직접 접속이 HTTP 403으로 거부됨: 재시도 대기 없이 보조 경로로 전환', flush=True)
                break
            if not transient:
                raise RuntimeError(f'인벤 직접 요청 중단: {last_reason} (재시도 대상 아님)') from None

            if attempt < retries:
                wait = min(delay * (2 ** (attempt - 1)), 20) + random.uniform(0, 1.5)
                if status == 429:
                    try:
                        retry_after = float(response.headers.get('Retry-After', wait))
                    except (ValueError, TypeError):
                        retry_after = wait
                    if math.isfinite(retry_after):
                        if retry_after > 45:
                            raise RuntimeError(f'인벤 요청 제한({last_reason}): 다음 정기 실행에서 재시도') from None
                        wait = max(wait, retry_after)
                print(f'{wait:.1f}초 후 인벤 직접 재접속', flush=True)
                time.sleep(wait)

    if fallback_allowed:
        print('직접 접속 재시도 소진: 동일 실행 환경에서 DNS/TCP/TLS 진단 시작', flush=True)
        network_state = diagnose_network_path(urlparse(url).hostname or 'www.inven.co.kr')
        # If the transport path has recovered, retry the origin once before
        # depending on third-party proxy services.
        if all(network_state.get(stage) == 'ok' for stage in ('dns', 'tcp', 'tls')):
            print('DNS/TCP/TLS 경로 복구 확인: 인벤 직접 요청 1회 추가 시도', flush=True)
            started = time.monotonic()
            try:
                response = requests.get(url, headers=HEADERS, timeout=DIRECT_FINAL_TIMEOUT)
                response.raise_for_status()
                if not response.content:
                    _record_attempt('direct', 'empty_body', started, url)
                    raise RuntimeError('인벤 직접 재응답 본문이 비어 있습니다')
                _record_attempt('direct', _success_outcome(started, DIRECT_TIMEOUT[1]), started, url)
                print(f'인벤 직접 복구 성공: HTTP {response.status_code}, {len(response.content)} bytes', flush=True)
                return response
            except requests.RequestException as exc:
                _record_attempt('direct', _outcome_of(exc), started, url)
                last_reason = _http_failure_reason(exc)
                print(f'인벤 직접 복구 재시도 실패: {last_reason}', flush=True)

    fallback_errors = []
    if proxy_fallback and fallback_allowed:
        # Public read-only mirrors are independent providers. Never send credentials or cookies.
        encoded = quote(url, safe='')
        providers = (
            ('AllOrigins', 'https://api.allorigins.win/raw?url=' + encoded),
            ('CorsProxy', 'https://corsproxy.io/?url=' + encoded),
            ('CodeTabs', 'https://api.codetabs.com/v1/proxy?quest=' + encoded),
        )
        route_stats = load_adaptive_state().get('routes', {})
        active = [(name, u) for name, u in providers if not _route_in_cooldown(route_stats.get(name))]
        skipped = [name for name, _ in providers if (name, _) not in active]
        for name in skipped:
            print(f'인벤 보조 경로 쿨다운 중이라 건너뜀: {name}', flush=True)
            fallback_errors.append(f'{name}=쿨다운 중(연속 실패)')
        print(f'인벤 직접 접속 실패({last_reason}): 보조 경로 {len(active)}곳 순차 확인', flush=True)
        for index, (provider, proxy_url) in enumerate(active):
            started = time.monotonic()
            try:
                response = requests.get(
                    proxy_url,
                    headers={'User-Agent': HEADERS['User-Agent'], 'Accept': 'text/html,*/*'},
                    timeout=PROXY_FINAL_TIMEOUT if index == len(active) - 1 else PROXY_TIMEOUT,
                )
                response.raise_for_status()
                if not response.content or len(response.content) < 500:
                    raise RuntimeError(f'빈 응답 또는 비정상적으로 짧은 본문({len(response.content)} bytes)')
                content_type = response.headers.get('Content-Type', '미제공').split(';', 1)[0]
                print(
                    f'인벤 보조 경로 성공: {provider}, HTTP {response.status_code}, '
                    f'{len(response.content)} bytes, {content_type}',
                    flush=True,
                )
                _record_attempt(provider, _success_outcome(started, PROXY_TIMEOUT[1]), started, url)
                response.url = url
                return response
            except requests.RequestException as exc:
                _record_attempt(provider, _outcome_of(exc), started, url)
                reason = _http_failure_reason(exc)
                headers = getattr(getattr(exc, 'response', None), 'headers', {}) or {}
                content_type = headers.get('Content-Type', 'unknown')
                server = headers.get('Server', 'unknown')
                reason = f'{reason}, Content-Type={content_type}, Server={server}'
                fallback_errors.append(f'{provider}={reason}')
                print(f'인벤 보조 경로 실패: {provider}, {reason}', flush=True)
            except RuntimeError as exc:
                _record_attempt(provider, 'short_body', started, url)
                fallback_errors.append(f'{provider}={str(exc)}')
                print(f'인벤 보조 경로 실패: {provider}, {exc}', flush=True)

    if fallback_errors:
        details = '; '.join(fallback_errors)
        raise RuntimeError(
            f'인벤 직접 접속 {retries}회 실패({last_reason}); 보조 경로 전체 실패: {details}'
        )
    raise RuntimeError(f'인벤 접속 실패: {retries}회 재시도 소진, 최종 원인 {last_reason}')

def parse_posts(html):
    soup = BeautifulSoup(html, 'html.parser')
    if soup.select_one('#maintenancePage') and soup.title and '서버 점검' in soup.title.get_text():
        raise RuntimeError('인벤 서버 점검 중')
    rows = soup.select('.board-list tbody tr:not(.notice)')
    posts = {}
    expected_ids = set()
    for row in rows:
        number = row.select_one('.num')
        if number and not number.get_text(strip=True).replace(',', '').isdigit():
            continue  # 공지/광고는 최신 글 번호에 포함하지 않는다.
        if number:
            expected_ids.add(int(number.get_text(strip=True).replace(',', '')))
        tag = row.select_one('.subject-link') or row.select_one('.sj_line') or row.select_one('.tit a')
        if not tag:
            continue
        link = urljoin(BOARD_URL, tag.get('href', ''))
        parsed = urlparse(link)
        if parsed.hostname != 'www.inven.co.kr':
            continue
        match = re.fullmatch(r'/board/wow/2972/(\d+)/?', parsed.path)
        if match:
            post_id = int(match.group(1))
        elif parsed.path.rstrip('/') == '/board/wow/2972':
            candidate = parse_qs(parsed.query).get('l', [''])[0]
            if not candidate.isdigit():
                continue
            post_id = int(candidate)
        else:
            continue
        title = ' '.join(tag.get_text(' ', strip=True).split())
        if number and int(number.get_text(strip=True).replace(',', '')) != post_id:
            raise RuntimeError('게시글 번호와 링크가 일치하지 않습니다. 상태 유지')
        if post_id > 0 and title:
            posts[post_id] = {'id': post_id, 'title': title, 'link': link}
    if expected_ids.difference(posts):
        raise RuntimeError('일부 게시글 파싱 실패: 누락 방지를 위해 상태 유지')
    if not posts:
        raise RuntimeError('게시글 파싱 실패: 빈 목록/점검/차단 또는 게시판 구조 변경')
    return sorted(posts.values(), key=lambda post: post['id'])


def collect_new_posts(last_id):
    posts = {}
    previous_min = None
    for page in range(1, MAX_PAGES + 1):
        url = BOARD_URL if page == 1 else f'{BOARD_URL}?page={page}'
        batch = parse_posts(fetch_with_retry(url, retries=3, delay=4, proxy_fallback=True).text)
        print(f'목록 {page}쪽: {len(batch)}개, ID {batch[0]["id"]}~{batch[-1]["id"]}')
        posts.update((post['id'], post) for post in batch if post['id'] > last_id)
        if last_id == 0 or batch[0]['id'] <= last_id:
            result = sorted(posts.values(), key=lambda post: post['id'])
            return result[-1:] if last_id == 0 else result
        if previous_min is not None and batch[0]['id'] >= previous_min:
            raise RuntimeError('목록 페이지 반복: 누락 방지를 위해 상태를 유지합니다')
        previous_min = batch[0]['id']
    raise RuntimeError(f'{MAX_PAGES}쪽 이내에 이전 처리 지점에 도달하지 못했습니다. 상태 유지')



def fetch_post_body(post):
    response = fetch_with_retry(post['link'], retries=3, delay=4, proxy_fallback=True)
    soup = BeautifulSoup(response.text, 'html.parser')
    selectors = ('#powerbbsContent', '#articleContent', '.articleMain',
                 '.article-content', '.articleContent', '.board-content',
                 '.content-inner', 'article')
    body = next((node for selector in selectors if (node := soup.select_one(selector)) is not None), None)
    if body is None:
        return None
    for node in body.select('script, style, .comment, .comment-box, .reply, .reple'):
        node.decompose()
    text = ' '.join(body.get_text(' ', strip=True).split())
    return text or None



PARTY_ALERT_CONTROL_FILE = 'party_alert_control.json'


def party_alert_enabled():
    """Read the tracked control file. Missing/corrupt config fails closed."""
    try:
        config = json.loads(Path(PARTY_ALERT_CONTROL_FILE).read_text(encoding='utf-8'))
    except FileNotFoundError:
        print('파티 알림 제어 파일 없음: 안전을 위해 파티 알림 비활성화')
        return False
    except (OSError, json.JSONDecodeError):
        print('파티 알림 제어 파일 손상: 안전을 위해 파티 알림 비활성화')
        return False
    return config.get('enabled') is True



def send_discord_msg(title, link):
    if not WEBHOOK_URL:
        raise RuntimeError('DISCORD_WEBHOOK 설정 누락')
    data = {'content': f'🚨 **새로운 파티글이 올라왔습니다!**\n[{''.join(chr(92)+c if c in '[]'+chr(92) else c for c in title[:700])}]({link})',
            'allowed_mentions': {'parse': []}}
    for attempt in range(3):
        try:
            response = requests.post(WEBHOOK_URL, json=data, timeout=(10, 30), allow_redirects=False)
        except requests.RequestException as exc:
            # 웹훅 URL/토큰을 로그에 노출하지 않는다.
            raise RuntimeError(f'디스코드 접속 실패: {type(exc).__name__}') from None
        if 200 <= response.status_code < 300:
            print(f'디스코드 전송 성공: {title}')
            return
        if response.status_code == 429 and attempt < 2:
            try:
                wait = float(response.json().get('retry_after', 5))
                if not math.isfinite(wait):
                    wait = 5
            except (ValueError, TypeError, AttributeError):
                wait = 5
            if wait > 60:
                raise RuntimeError(f'디스코드 요청 제한: {wait:g}초, 다음 실행에서 재시도')
            time.sleep(max(wait, 1))
            continue
        raise RuntimeError(f'디스코드 전송 실패: HTTP {response.status_code}')


def send_email(subject, body):
    if not GMAIL_USER or not GMAIL_APP_PASSWORD:
        print('Gmail 설정 누락: 알림 메일을 보내지 못했습니다')
        return False
    rows = []
    for line in body.splitlines():
        if not line.strip():
            continue
        label, sep, value = line.partition(': ')
        if sep and len(label) <= 14 and not label.startswith('http'):
            rows.append(f'<tr><th style="padding:10px;text-align:left;vertical-align:top;border-bottom:1px solid #ddd;width:105px">{escape(label)}</th><td style="padding:10px;border-bottom:1px solid #ddd;overflow-wrap:anywhere">{escape(value)}</td></tr>')
        else:
            rows.append(f'<tr><td colspan="2" style="padding:10px;border-bottom:1px solid #ddd;overflow-wrap:anywhere">{escape(line)}</td></tr>')
    html = '<html><body style="font-family:Arial,sans-serif;font-size:15px;line-height:1.5"><h3>' + escape(subject) + '</h3><table style="border-collapse:collapse;width:100%;max-width:600px">' + ''.join(rows) + '</table></body></html>'
    try:
        msg = MIMEMultipart('alternative')
        msg['Subject'] = subject
        msg['From'] = GMAIL_USER
        msg['To'] = GMAIL_USER
        msg.attach(MIMEText(body, 'plain', 'utf-8'))
        msg.attach(MIMEText(html, 'html', 'utf-8'))
        with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=30) as smtp:
            smtp.login(GMAIL_USER, GMAIL_APP_PASSWORD)
            smtp.send_message(msg)
        print('알림 메일 전송 완료')
        return True
    except Exception as exc:
        print(f'알림 메일 전송 오류: {type(exc).__name__}')
        return False


def classify_failure(reason):
    """실패 원인을 (분류, 단계, 원인 표기, 안내)로 나눈다.

    분류는 메일 정책과 실패 장부의 기준이다. 일시적 네트워크 실패와
    스스로 낫지 않는 실패(파싱/상태/설정/웹훅 권한)를 구분한다.
    """
    # 직접 접속의 원인만 본다. 뒤에 붙는 보조 경로의 timeout/HTTP 상태가
    # 연결 리셋 같은 실제 원인을 가리지 않게 한다.
    reason = reason.split('; 보조 경로 전체 실패', 1)[0]
    status_match = re.search(r'HTTP ([0-9]{3})', reason)
    status = int(status_match.group(1)) if status_match else None
    if '설정 누락' in reason or 'Secret 누락' in reason:
        return ('config', '설정 확인', '설정 누락',
                'GitHub Secrets 설정을 확인하세요.')
    if ('디스코드' in reason or 'DISCORD' in reason
            or '웹훅 전송 실패' in reason or '웹훅 연결 테스트 실패' in reason):
        stage, guidance = '디스코드 알림 전송', '웹훅 설정과 디스코드 서비스 상태를 확인하세요.'
        cause = '디스코드 알림 전송 실패'
        if status in (400, 401, 403, 404):
            return 'discord_actionable', stage, cause, guidance
        return 'discord_transient', stage, cause, guidance
    if '파싱' in reason or '게시글' in reason or '목록' in reason:
        return ('parse', '게시판 목록 확인', '게시판 파싱 오류',
                '인벤 게시판의 점검 여부와 화면 변경을 확인하세요.')
    if '상태' in reason or 'ID' in reason or '파일' in reason:
        return ('state', '처리 상태 확인', '상태 파일 오류',
                '실행 상세에서 상태 파일과 저장 실패 여부를 확인하세요.')
    stage, guidance = '인벤 접속 또는 실행', '인벤 접속 상태와 실행 상세의 오류를 확인하세요.'
    if 'ConnectTimeout' in reason or 'ReadTimeout' in reason or 'Timeout' in reason:
        return 'network_timeout', stage, '인벤 접속 시간 초과', guidance
    if 'ConnectionError' in reason or '접속 실패' in reason or '연결 실패' in reason:
        return 'network_connection', stage, '인벤 연결 실패', guidance
    if status == 429:
        return 'rate_limit', stage, '인벤 요청 제한(HTTP 429)', guidance
    if status == 403:
        return 'http_client', stage, '인벤 접속 차단(HTTP 403)', guidance
    if status is not None and status >= 500:
        return 'http_server', stage, f'인벤 서버 오류(HTTP {status})', guidance
    if status is not None:
        return 'http_client', stage, f'HTTP 요청 오류({status})', guidance
    return 'unknown', stage, stage + ' 오류', guidance


def _now_kst():
    return datetime.now(KST)


def _sanitize_reason(reason):
    text = re.sub(r'https?://[^\s)]+', '[url]', str(reason))
    text = re.sub(r'(?i)(authorization|cookie|token|password)=?[^ ,;)]*', r'\1=[redacted]', text)
    return text[:500]


def load_failure_ledger():
    """실패 장부를 읽는다. 없거나 손상됐으면 빈 장부로 시작한다.

    장부는 진단용이므로 손상이 알림 본체를 막아서는 안 된다.
    """
    try:
        data = json.loads(Path(FAILURE_EVENTS_FILE).read_text(encoding='utf-8'))
        if not isinstance(data, dict) or not isinstance(data.get('events'), list):
            raise ValueError('장부 형식 오류')
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError):
        print('실패 장부 손상: 새 장부로 시작합니다')
        data = {}
    data.setdefault('version', 1)
    data.setdefault('events', [])
    data.setdefault('outage_started_at', None)
    data.setdefault('alert_sent_at', None)
    data.setdefault('last_surge_alert_at', None)
    return data


def save_failure_ledger(ledger):
    ledger['events'] = ledger.get('events', [])[-FAILURE_EVENTS_MAX:]
    temporary = Path(FAILURE_EVENTS_FILE + '.tmp')
    temporary.write_text(
        json.dumps(ledger, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(FAILURE_EVENTS_FILE)


def _parse_time(value):
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def record_failure(reason, fail_count, now=None):
    """실패를 장부에 기록하고 메일 발송 여부와 사유를 돌려준다.

    반환값: (ledger, alert_kind 또는 None)
    alert_kind는 'actionable' | 'prolonged' | 'surge' 중 하나다.
    같은 장애 구간에서는 메일을 한 번만 보낸다.
    """
    now = now or _now_kst()
    category, _stage, _cause, _guidance = classify_failure(reason)
    ledger = load_failure_ledger()
    if fail_count == 1 or not ledger.get('outage_started_at'):
        ledger['outage_started_at'] = now.isoformat()
    ledger['events'].append({
        'at': now.isoformat(),
        'kind': 'failure',
        'category': category,
        'fail_count': fail_count,
        'reason': _sanitize_reason(reason),
    })
    alert_kind = None
    if not ledger.get('alert_sent_at'):
        if category in ACTIONABLE_CATEGORIES:
            alert_kind = 'actionable'
        elif fail_count >= FAILURE_ALERT_THRESHOLD:
            alert_kind = 'prolonged'
        else:
            day_ago = now - timedelta(hours=24)
            recent = sum(
                1 for event in ledger['events']
                if event.get('kind') == 'failure'
                and (_parse_time(event.get('at')) or day_ago) > day_ago)
            last_surge = _parse_time(ledger.get('last_surge_alert_at'))
            if recent >= FAILURE_SURGE_THRESHOLD and (
                    last_surge is None or last_surge <= day_ago):
                alert_kind = 'surge'
    save_failure_ledger(ledger)
    return ledger, alert_kind


def mark_alert_sent(ledger, alert_kind, now=None):
    now = now or _now_kst()
    if alert_kind == 'surge':
        ledger['last_surge_alert_at'] = now.isoformat()
    else:
        ledger['alert_sent_at'] = now.isoformat()
    ledger['events'].append({
        'at': now.isoformat(), 'kind': 'alert', 'alert_kind': alert_kind})
    save_failure_ledger(ledger)


def record_recovery(now=None):
    """복구를 장부에 기록하고 (ledger, 장애 지속 초 또는 None)을 돌려준다."""
    now = now or _now_kst()
    ledger = load_failure_ledger()
    started = _parse_time(ledger.get('outage_started_at'))
    duration = int((now - started).total_seconds()) if started else None
    if started or ledger.get('alert_sent_at'):
        ledger['events'].append({
            'at': now.isoformat(),
            'kind': 'recovery',
            'outage_seconds': duration,
            'alert_was_sent': bool(ledger.get('alert_sent_at')),
        })
    ledger['outage_started_at'] = None
    ledger['alert_sent_at'] = None
    save_failure_ledger(ledger)
    return ledger, duration


def body_missing_streak(ledger=None):
    """본문을 못 찾은 글이 연속 몇 건인지 돌려준다. 손상된 값은 0으로 본다."""
    ledger = load_failure_ledger() if ledger is None else ledger
    value = ledger.get('body_missing_streak', 0)
    return value if type(value) is int and value > 0 else 0


def record_body_result(found):
    """본문 추출 결과를 사이클을 넘어 누적한다. 실패해도 알림을 막지 않는다."""
    try:
        ledger = load_failure_ledger()
        current = body_missing_streak(ledger)
        updated = 0 if found else current + 1
        if updated != current:
            ledger['body_missing_streak'] = updated
            save_failure_ledger(ledger)
    except OSError as exc:
        print(f'본문 추출 결과 기록 실패(무시): {type(exc).__name__}')


def send_fail_email(fail_count, reason, alert_kind=None):
    _category, stage, cause, guidance = classify_failure(reason)
    repo = os.environ.get('GITHUB_REPOSITORY', 'kdkim2810/wow-inven-notifier')
    run_id = os.environ.get('GITHUB_RUN_ID')
    url = f'https://github.com/{repo}/actions/runs/{run_id}' if run_id else f'https://github.com/{repo}/actions'
    prefix = '테스트 실패' if reason.startswith('[테스트]') else '실패'
    subject = f'[{prefix}] 인벤 스크래퍼 | {cause} | 연속 {fail_count}회'
    alert_reason = {
        'actionable': '스스로 복구되지 않는 유형이라 즉시 알립니다.',
        'prolonged': f'연속 {FAILURE_ALERT_THRESHOLD}사이클 이상 성공이 없어 알립니다.',
        'surge': '최근 24시간 실패가 급증해 요약해 알립니다.',
    }.get(alert_kind, '실패가 누적되어 알립니다.')
    body = (f'상태: 연속 {fail_count}회 실패\n알림 사유: {alert_reason}\n'
            f'중단 단계: {stage}\n확인된 오류: {reason}\n'
            f'확인할 사항: {guidance}\n다음 실행: 처리 지점을 유지하고 다시 확인합니다.\n실행 상세: {url}')
    sent = send_email(subject, body)
    if sent:
        print('실패 알림 메일 전송 완료')
    return sent


def send_recovery_email(fail_count, outage_seconds=None):
    if outage_seconds is not None:
        minutes = max(1, round(outage_seconds / 60))
        duration = f'약 {minutes}분'
    else:
        duration = '확인 불가'
    subject = '[복구] 인벤 스크래퍼 정상 작동'
    body = (f'상태: 정상 복구\n이전 장애: 연속 {fail_count}회 실패, 지속 {duration}\n'
            '다음 실행: 평소대로 새 글을 확인합니다.')
    sent = send_email(subject, body)
    if sent:
        print('복구 알림 메일 전송 완료')
    return sent

def main(dry_run=False):
    cycle_started = time.monotonic()
    try:
        if not dry_run:
            party_digest.test_webhook_once()
        last_id = read_counter(LAST_ID_FILE)
        new_posts = collect_new_posts(last_id)
        print(f'마지막 처리 ID: {last_id}, 새 글: {len(new_posts)}개, dry_run={dry_run}')
        if dry_run:
            print('접속/파싱 점검 완료. 알림 및 상태 저장 생략')
            return 0
        if not WEBHOOK_URL:
            raise RuntimeError('DISCORD_WEBHOOK 설정 누락')
        for post in new_posts:
            try:
                body = fetch_post_body(post)
            except PostNotFoundError:
                # 목록에는 있었지만 상세 진입 전에 삭제/비공개 처리된 글은
                # 해당 글만 건너뛰고 체크포인트를 전진시켜 나머지 글을 처리한다.
                print(f"::warning::게시글 상세 페이지가 HTTP 404로 사라져 건너뜀: {post['id']}", flush=True)
                write_counter(LAST_ID_FILE, post['id'])
                continue
            if body is None:
                # 본문이 없으면 파티 분류는 할 수 없지만, 새 글이 조용히
                # 사라지지 않도록 제목과 링크 알림은 그대로 보낸다.
                print(f"::warning::게시글 본문을 확인할 수 없어 제목만 알림: {post['id']}")
                send_discord_msg(post['title'], post['link'])
                write_counter(LAST_ID_FILE, post['id'])
                record_body_result(found=False)
                continue
            # 다이제스트 큐를 먼저 넣는다(중복은 ID로 걸러짐). 큐 추가가
            # 실패하면 알림도 체크포인트도 진행하지 않아 다음 사이클에
            # 처음부터 다시 처리하고, 알림이 실패해도 큐는 한 번만 쌓인다.
            party_digest.add_post(post, body)
            send_discord_msg(post['title'], post['link'])
            # 알림 성공한 글만 즉시 기록한다.
            write_counter(LAST_ID_FILE, post['id'])
            record_body_result(found=True)
        party_digest.tick_and_maybe_send()
        # 새 글 알림과 모음 발송을 마친 뒤 판정한다. 본문을 다시 읽을 때까지
        # 실패 상태를 유지해 실패/복구 메일이 번갈아 나가지 않게 한다.
        missing = body_missing_streak()
        if missing >= BODY_MISSING_ALERT_THRESHOLD:
            raise RuntimeError(
                f'게시글 본문 파싱 연속 {missing}건 실패: 본문 구조 변경 여부 확인 필요 '
                '(제목 알림은 정상 전송, 파티 상세 분류는 중단)')
        # 복구 메일은 실패 메일이 나간 장애의 짝으로만 보낸다.
        previous_fail_count = read_counter(FAIL_COUNT_FILE)
        previous_alert_sent = read_counter(FAIL_ALERT_SENT_FILE)
        if previous_fail_count > 0 or previous_alert_sent == 1:
            try:
                _ledger, outage_seconds = record_recovery()
            except Exception:
                outage_seconds = None
                print('실패 장부 복구 기록 실패: 본 작업은 정상 종료합니다')
            if previous_alert_sent == 1:
                try:
                    send_recovery_email(previous_fail_count, outage_seconds)
                except Exception:
                    print('복구 알림 메일 전송 실패: 본 작업은 정상 종료합니다')
        write_counter(FAIL_COUNT_FILE, 0)
        write_counter(FAIL_ALERT_SENT_FILE, 0)
        flush_adaptive_state('success', cycle_started)
        return 0
    except Exception as exc:
        if isinstance(exc, RuntimeError) and str(exc) == '인벤 서버 점검 중':
            print('::notice::인벤 서버 점검 중: 상태를 유지하고 다음 실행에서 재시도합니다')
            if not dry_run:
                flush_adaptive_state('maintenance', cycle_started)
            return 0
        reason = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else type(exc).__name__
        print(f'실행 실패: {reason}')
        if not dry_run:
            try:
                fail_count = read_counter(FAIL_COUNT_FILE) + 1
                write_counter(FAIL_COUNT_FILE, fail_count)
                ledger, alert_kind = record_failure(reason, fail_count)
                if alert_kind and read_counter(FAIL_ALERT_SENT_FILE) != 1:
                    if send_fail_email(fail_count, reason, alert_kind=alert_kind):
                        mark_alert_sent(ledger, alert_kind)
                        if alert_kind != 'surge':
                            write_counter(FAIL_ALERT_SENT_FILE, 1)
                else:
                    print(f'실패 장부에 기록만 합니다 (연속 {fail_count}회, 메일 조건 미달)')
            except (OSError, ValueError, RuntimeError):
                print('실패 횟수 저장 불가: 기존 상태 파일을 보존합니다')
            flush_adaptive_state('failure', cycle_started)
        return 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--dry-run', action='store_true', help='접속/파싱만 점검, 알림/상태 변경 없음')
    raise SystemExit(main(dry_run=parser.parse_args().dry_run))
