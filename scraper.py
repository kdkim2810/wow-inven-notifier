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


def fetch_with_retry(url, retries=4, delay=4, proxy_fallback=False):
    """Fetch Inven with bounded retries and independently diagnosed read-only fallbacks."""
    if retries < 1:
        raise ValueError('인벤 요청 횟수는 1 이상이어야 합니다')
    last_reason = '원인 미확인'
    fallback_allowed = False

    for attempt in range(1, retries + 1):
        print(f'인벤 직접 요청 시작 [{attempt}/{retries}]', flush=True)
        try:
            response = requests.get(url, headers=HEADERS, timeout=(8, 20))
            response.raise_for_status()
            if not response.content:
                raise RuntimeError('인벤 직접 응답 본문이 비어 있습니다')
            print(f'인벤 직접 응답: HTTP {response.status_code}, {len(response.content)} bytes', flush=True)
            return response
        except requests.RequestException as exc:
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
            try:
                response = requests.get(url, headers=HEADERS, timeout=(8, 20))
                response.raise_for_status()
                if not response.content:
                    raise RuntimeError('인벤 직접 재응답 본문이 비어 있습니다')
                print(f'인벤 직접 복구 성공: HTTP {response.status_code}, {len(response.content)} bytes', flush=True)
                return response
            except requests.RequestException as exc:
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
        print(f'인벤 직접 접속 실패({last_reason}): 보조 경로 {len(providers)}곳 순차 확인', flush=True)
        for provider, proxy_url in providers:
            try:
                response = requests.get(
                    proxy_url,
                    headers={'User-Agent': HEADERS['User-Agent'], 'Accept': 'text/html,*/*'},
                    timeout=(8, 18),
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
                response.url = url
                return response
            except requests.RequestException as exc:
                reason = _http_failure_reason(exc)
                headers = getattr(getattr(exc, 'response', None), 'headers', {}) or {}
                content_type = headers.get('Content-Type', 'unknown')
                server = headers.get('Server', 'unknown')
                reason = f'{reason}, Content-Type={content_type}, Server={server}'
                fallback_errors.append(f'{provider}={reason}')
                print(f'인벤 보조 경로 실패: {provider}, {reason}', flush=True)
            except RuntimeError as exc:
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


def send_fail_email(fail_count, reason):
    if '디스코드' in reason or 'DISCORD' in reason:
        stage, guidance = '디스코드 알림 전송', '웹훅 설정과 디스코드 서비스 상태를 확인하세요.'
    elif '파싱' in reason or '게시글' in reason or '목록' in reason:
        stage, guidance = '게시판 목록 확인', '인벤 게시판의 점검 여부와 화면 변경을 확인하세요.'
    elif '상태' in reason or 'ID' in reason or '파일' in reason:
        stage, guidance = '처리 상태 확인', '실행 상세에서 상태 파일과 저장 실패 여부를 확인하세요.'
    else:
        stage, guidance = '인벤 접속 또는 실행', '인벤 접속 상태와 실행 상세의 오류를 확인하세요.'
    repo = os.environ.get('GITHUB_REPOSITORY', 'kdkim2810/wow-inven-notifier')
    run_id = os.environ.get('GITHUB_RUN_ID')
    url = f'https://github.com/{repo}/actions/runs/{run_id}' if run_id else f'https://github.com/{repo}/actions'
    if '디스코드' in reason or 'DISCORD' in reason:
        cause = '디스코드 알림 전송 실패'
    elif '파싱' in reason or '게시글' in reason or '목록' in reason:
        cause = '게시판 파싱 오류'
    elif '상태' in reason or 'ID' in reason or '파일' in reason:
        cause = '상태 파일 오류'
    elif 'ConnectTimeout' in reason or 'ReadTimeout' in reason or 'Timeout' in reason:
        cause = '인벤 접속 시간 초과'
    elif 'ConnectionError' in reason or '접속 실패' in reason:
        cause = '인벤 연결 실패'
    elif 'HTTP 403' in reason:
        cause = '인벤 접속 차단(HTTP 403)'
    elif 'HTTP 429' in reason:
        cause = '인벤 요청 제한(HTTP 429)'
    elif (status := re.search('HTTP ([0-9]{3})', reason)):
        code = int(status.group(1))
        cause = f'인벤 서버 오류(HTTP {code})' if code >= 500 else f'HTTP 요청 오류({code})'
    else:
        cause = stage + ' 오류'
    prefix = '테스트 실패' if reason.startswith('[테스트]') else '실패'
    subject = f'[{prefix}] 인벤 스크래퍼 | {cause} | 연속 {fail_count}회'
    body = (f'상태: 연속 {fail_count}회 실패\n중단 단계: {stage}\n확인된 오류: {reason}\n'
            f'확인할 사항: {guidance}\n다음 실행: 처리 지점을 유지하고 다시 확인합니다.\n실행 상세: {url}')
    sent = send_email(subject, body)
    if sent:
        print('실패 알림 메일 전송 완료')
    return sent


def send_recovery_email(fail_count, new_count):
    repo = os.environ.get('GITHUB_REPOSITORY', 'kdkim2810/wow-inven-notifier')
    run_id = os.environ.get('GITHUB_RUN_ID')
    url = f'https://github.com/{repo}/actions/runs/{run_id}' if run_id else f'https://github.com/{repo}/actions'
    body = (f'상태: 정상 복구\n이전 장애: 연속 {fail_count}회 실패\n'
            f'이번 실행: 게시판 확인 및 알림 처리 완료\n새 게시글: {new_count}개\n실행 상세: {url}')
    return send_email('[복구] 인벤 스크래퍼 정상 작동', body)


def main(dry_run=False):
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
                # 삭제/비공개/본문 구조 변경 등으로 내용을 읽을 수 없는 글은
                # 해당 글만 건너뛰고 다음 글을 계속 처리한다.
                print(f"::warning::게시글 본문을 확인할 수 없어 건너뜀: {post['id']}")
                write_counter(LAST_ID_FILE, post['id'])
                continue
            send_discord_msg(post['title'], post['link'])
            party_digest.add_post(post, body)
            # 알림 성공한 글만 즉시 기록한다.
            write_counter(LAST_ID_FILE, post['id'])
        party_digest.tick_and_maybe_send()
        previous_failures = read_counter(FAIL_COUNT_FILE)
        alert_was_sent = read_counter(FAIL_ALERT_SENT_FILE) == 1
        if previous_failures >= 1 and alert_was_sent and not send_recovery_email(previous_failures, len(new_posts)):
            print('복구 메일 발송 실패: 다음 실행에서 다시 시도합니다')
            return 0
        write_counter(FAIL_COUNT_FILE, 0)
        write_counter(FAIL_ALERT_SENT_FILE, 0)
        return 0
    except Exception as exc:
        if isinstance(exc, RuntimeError) and str(exc) == '인벤 서버 점검 중':
            print('::notice::인벤 서버 점검 중: 상태를 유지하고 다음 실행에서 재시도합니다')
            return 0
        reason = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else type(exc).__name__
        print(f'실행 실패: {reason}')
        if not dry_run:
            try:
                fail_count = read_counter(FAIL_COUNT_FILE) + 1
                write_counter(FAIL_COUNT_FILE, fail_count)
                if read_counter(FAIL_ALERT_SENT_FILE) != 1:
                    if send_fail_email(fail_count, reason):
                        write_counter(FAIL_ALERT_SENT_FILE, 1)
            except (OSError, ValueError, RuntimeError):
                print('실패 횟수 저장 불가: 기존 상태 파일을 보존합니다')
        return 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--dry-run', action='store_true', help='접속/파싱만 점검, 알림/상태 변경 없음')
    raise SystemExit(main(dry_run=parser.parse_args().dry_run))
