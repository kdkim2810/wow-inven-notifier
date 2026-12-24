import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock

import requests
import scraper as s


def listing(*ids):
    return '<table class="board-list"><tbody>' + ''.join(
        f'<tr><td class="num">{i}</td><td><a class="subject-link" href="/board/wow/2972/{i}">글 {i}</a></td></tr>'
        for i in ids) + '</tbody></table>'


class ScraperTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.directory.name)
        Path(s.LAST_ID_FILE).write_text('100')
        Path(s.FAIL_COUNT_FILE).write_text('0')
        self.webhook = patch.object(s, 'WEBHOOK_URL', 'https://example.invalid/webhook')
        self.webhook.start()

    def tearDown(self):
        self.webhook.stop()
        os.chdir(self.cwd)
        self.directory.cleanup()
    def test_party_alert_control_enabled_and_disabled(self):
        Path(s.PARTY_ALERT_CONTROL_FILE).write_text('{"enabled": true}', encoding='utf-8')
        self.assertTrue(s.party_alert_enabled())
        Path(s.PARTY_ALERT_CONTROL_FILE).write_text('{"enabled": false}', encoding='utf-8')
        self.assertFalse(s.party_alert_enabled())

    def test_party_alert_control_fails_closed_when_missing_or_invalid(self):
        Path(s.PARTY_ALERT_CONTROL_FILE).unlink(missing_ok=True)
        self.assertFalse(s.party_alert_enabled())
        Path(s.PARTY_ALERT_CONTROL_FILE).write_text('{broken', encoding='utf-8')
        self.assertFalse(s.party_alert_enabled())

    def test_paused_party_digest_does_not_affect_regular_notifications(self):
        Path(s.PARTY_ALERT_CONTROL_FILE).write_text('{"enabled": false}', encoding='utf-8')
        post = {'id': 101, 'title': '키식스 법사 구인', 'link': 'https://www.inven.co.kr/board/wow/2972/101'}
        with patch.object(s, 'collect_new_posts', return_value=[post]), \
             patch.object(s, 'fetch_post_body', return_value='키식스 법사 구인'), \
             patch.object(s, 'send_discord_msg') as send:
            self.assertEqual(s.main(), 0)
        send.assert_called_once_with(post['title'], post['link'])

    def test_recovery_sends_one_email_only_when_alert_was_sent(self):
        Path(s.FAIL_COUNT_FILE).write_text('4')
        Path(s.FAIL_ALERT_SENT_FILE).write_text('1')
        with patch.object(s, 'collect_new_posts', return_value=[]), patch.object(s, 'send_email', return_value=True) as mail:
            self.assertEqual(s.main(), 0)
            self.assertEqual(s.main(), 0)
            self.assertEqual(mail.call_count, 1)
            self.assertIn('[복구]', mail.call_args.args[0])
        self.assertEqual(s.read_counter(s.FAIL_COUNT_FILE), 0)
        self.assertEqual(s.read_counter(s.FAIL_ALERT_SENT_FILE), 0)

    def test_recovery_without_alert_sends_no_email(self):
        Path(s.FAIL_COUNT_FILE).write_text('2')
        Path(s.FAIL_ALERT_SENT_FILE).write_text('0')
        with patch.object(s, 'collect_new_posts', return_value=[]), patch.object(s, 'send_email') as mail:
            self.assertEqual(s.main(), 0)
            mail.assert_not_called()
        self.assertEqual(s.read_counter(s.FAIL_COUNT_FILE), 0)

    def test_html_email_escapes_input_and_has_plain_alternative(self):
        with patch.object(s, 'GMAIL_USER', 'test@example.com'), patch.object(s, 'GMAIL_APP_PASSWORD', 'test'), patch.object(s.smtplib, 'SMTP_SSL') as smtp:
            self.assertTrue(s.send_email('제목', '오류: <script>'))
            message = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
            self.assertEqual(message.get_content_type(), 'multipart/alternative')
            html = message.get_payload()[1].get_payload(decode=True).decode('utf-8')
            self.assertIn('<table', html)
            self.assertIn('&lt;script&gt;', html)
            self.assertNotIn('<script>', html)

    def test_maintenance_preserves_state_and_sends_no_alert(self):
        html = '<html><title>인벤 - 서버 점검 중입니다.</title><div id="maintenancePage">서버점검 중</div></html>'
        with patch.object(s, 'fetch_with_retry', return_value=SimpleNamespace(text=html)), patch.object(s, 'send_discord_msg') as send, patch.object(s, 'send_fail_email') as email:
            self.assertEqual(s.main(), 0)
            send.assert_not_called()
            email.assert_not_called()
        self.assertEqual(s.read_counter(s.LAST_ID_FILE), 100)
        self.assertEqual(s.read_counter(s.FAIL_COUNT_FILE), 0)

    def test_parse_orders_deduplicates_and_excludes_notice(self):
        html = listing(102, 101, 102).replace('</tbody>', '<tr><td class="num">공지</td><td><a class="subject-link" href="/board/wow/2972/9999">공지</a></td></tr></tbody>')
        self.assertEqual([p['id'] for p in s.parse_posts(html)], [101, 102])

    def test_empty_or_block_page_fails(self):
        for html in ['<html>점검 중</html>', '<table class="board-list"><tbody></tbody></table>']:
            with self.assertRaises(RuntimeError):
                s.parse_posts(html)

    def test_backlog_fetches_more_than_one_page(self):
        with patch.object(s, 'fetch_with_retry', side_effect=[SimpleNamespace(text=listing(104, 103)), SimpleNamespace(text=listing(102, 101, 100))]) as fetch:
            self.assertEqual([p['id'] for p in s.collect_new_posts(100)], [101, 102, 103, 104])
            self.assertEqual(fetch.call_count, 2)

    def test_repeated_page_fails_without_advancing(self):
        with patch.object(s, 'fetch_with_retry', return_value=SimpleNamespace(text=listing(104, 103))):
            with self.assertRaises(RuntimeError):
                s.collect_new_posts(100)
        self.assertEqual(s.read_counter(s.LAST_ID_FILE), 100)

    def test_first_run_uses_highest_id(self):
        with patch.object(s, 'fetch_with_retry', return_value=SimpleNamespace(text=listing(104, 102, 103))):
            self.assertEqual([p['id'] for p in s.collect_new_posts(0)], [104])

    def test_missing_or_empty_post_body_is_skipped(self):
        post = {'id': 101, 'title': '글 101', 'link': 'https://www.inven.co.kr/board/wow/2972/101'}
        with patch.object(s, 'fetch_with_retry', return_value=SimpleNamespace(text='<html><body><div id="powerbbsContent"></div></body></html>')):
            self.assertIsNone(s.fetch_post_body(post))
        with patch.object(s, 'fetch_with_retry', return_value=SimpleNamespace(text='<html><body>본문 선택자 없음</body></html>')):
            self.assertIsNone(s.fetch_post_body(post))

    def test_post_detail_http_404_is_typed_as_single_post_missing(self):
        response = Mock(status_code=404)
        response.raise_for_status.side_effect = requests.HTTPError(response=response)
        post = {'id': 101, 'title': '삭제된 글', 'link': 'https://www.inven.co.kr/board/wow/2972/101'}
        with patch.object(s.requests, 'get', return_value=response) as get:
            with self.assertRaises(s.PostNotFoundError):
                s.fetch_post_body(post)
            self.assertEqual(get.call_count, 1)

    def test_post_detail_404_skips_only_that_post_and_continues(self):
        posts = [
            {'id': 101, 'title': '삭제된 글', 'link': 'link101'},
            {'id': 102, 'title': '정상 글', 'link': 'link102'},
        ]
        with (
            patch.object(s, 'collect_new_posts', return_value=posts),
            patch.object(s, 'fetch_post_body', side_effect=[s.PostNotFoundError('HTTP 404'), '정상 본문']),
            patch.object(s, 'send_discord_msg') as send,
        ):
            self.assertEqual(s.main(), 0)
        send.assert_called_once_with('정상 글', 'link102')
        self.assertEqual(s.read_counter(s.LAST_ID_FILE), 102)
        self.assertEqual(s.read_counter(s.FAIL_COUNT_FILE), 0)

    def test_board_list_http_404_remains_a_real_failure(self):
        response = Mock(status_code=404)
        response.raise_for_status.side_effect = requests.HTTPError(response=response)
        with patch.object(s.requests, 'get', return_value=response):
            with self.assertRaisesRegex(RuntimeError, 'HTTP 404'):
                s.fetch_with_retry(s.BOARD_URL)

    def test_empty_body_post_is_alerted_by_title_and_next_post_is_processed(self):
        posts = [
            {'id': 101, 'title': '본문 없는 글', 'link': 'link101'},
            {'id': 102, 'title': '정상 글', 'link': 'link102'},
        ]
        with patch.object(s, 'collect_new_posts', return_value=posts), \
             patch.object(s, 'fetch_post_body', side_effect=[None, '정상 본문']), \
             patch.object(s, 'send_discord_msg') as send:
            self.assertEqual(s.main(), 0)
        self.assertEqual([call.args for call in send.call_args_list],
                         [('본문 없는 글', 'link101'), ('정상 글', 'link102')])
        self.assertEqual(s.read_counter(s.LAST_ID_FILE), 102)
        self.assertEqual(s.read_counter(s.FAIL_COUNT_FILE), 0)
        self.assertEqual(s.body_missing_streak(), 0)

    def test_delivery_failure_retries_unsent_posts_next_run(self):
        posts = [{'id': i, 'title': str(i), 'link': 'link'} for i in [101, 102, 103]]
        with patch.object(s, 'collect_new_posts', return_value=posts), patch.object(s, 'fetch_post_body', return_value='일반 본문'), patch.object(s, 'send_discord_msg', side_effect=[None, RuntimeError('HTTP 500')]), patch.object(s, 'send_fail_email', return_value=True):
            self.assertEqual(s.main(), 1)
        self.assertEqual(s.read_counter(s.LAST_ID_FILE), 101)
        self.assertEqual(s.read_counter(s.FAIL_COUNT_FILE), 1)
        with patch.object(s, 'collect_new_posts', return_value=posts[1:]) as collect, patch.object(s, 'fetch_post_body', return_value='일반 본문'), patch.object(s, 'send_discord_msg') as send:
            self.assertEqual(s.main(), 0)
            collect.assert_called_once_with(101)
            self.assertEqual(send.call_count, 2)
        self.assertEqual(s.read_counter(s.LAST_ID_FILE), 103)
        self.assertEqual(s.read_counter(s.FAIL_COUNT_FILE), 0)

    def test_transient_failure_emails_only_at_threshold_once(self):
        with patch.object(s, 'collect_new_posts', side_effect=RuntimeError('인벤 접속 실패: 4회 재시도 소진, 최종 원인 ConnectTimeout')), patch.object(s, 'send_email', return_value=True) as email:
            for _ in range(s.FAILURE_ALERT_THRESHOLD - 1):
                self.assertEqual(s.main(), 1)
            email.assert_not_called()
            for _ in range(3):
                self.assertEqual(s.main(), 1)
            self.assertEqual(email.call_count, 1)
            self.assertIn('인벤 접속 시간 초과', email.call_args.args[0])
        self.assertEqual(s.read_counter(s.LAST_ID_FILE), 100)
        ledger = s.load_failure_ledger()
        failures = [e for e in ledger['events'] if e['kind'] == 'failure']
        self.assertEqual(len(failures), s.FAILURE_ALERT_THRESHOLD + 2)
        self.assertTrue(all(e['category'] == 'network_timeout' for e in failures))

    def test_actionable_failure_emails_immediately(self):
        with patch.object(s, 'collect_new_posts', side_effect=RuntimeError('게시글 파싱 실패: 빈 목록')), patch.object(s, 'send_email', return_value=True) as email:
            self.assertEqual(s.main(), 1)
            self.assertEqual(email.call_count, 1)
            self.assertEqual(s.main(), 1)
            self.assertEqual(email.call_count, 1)

    def test_isolated_failures_are_recorded_without_email(self):
        outcomes = [RuntimeError('인벤 연결 실패'), [], RuntimeError('인벤 연결 실패'), []]
        def collect(_last_id):
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        with patch.object(s, 'collect_new_posts', side_effect=collect), patch.object(s, 'send_email') as email:
            for _ in range(4):
                s.main()
            email.assert_not_called()
        ledger = s.load_failure_ledger()
        kinds = [e['kind'] for e in ledger['events']]
        self.assertEqual(kinds, ['failure', 'recovery', 'failure', 'recovery'])

    def test_surge_of_isolated_failures_emails_once_per_day(self):
        from datetime import timedelta
        now = s._now_kst()
        ledger = s.load_failure_ledger()
        ledger['events'] = [{
            'at': (now - timedelta(hours=1, minutes=i)).isoformat(),
            'kind': 'failure', 'category': 'network_connection',
            'fail_count': 1, 'reason': '인벤 연결 실패',
        } for i in range(s.FAILURE_SURGE_THRESHOLD - 1)]
        s.save_failure_ledger(ledger)
        _ledger, alert_kind = s.record_failure('인벤 연결 실패', 1, now=now)
        self.assertEqual(alert_kind, 'surge')
        s.mark_alert_sent(_ledger, 'surge', now=now)
        _ledger, alert_kind = s.record_failure('인벤 연결 실패', 1, now=now)
        self.assertIsNone(alert_kind)

    def test_corrupt_failure_ledger_does_not_block_recording(self):
        Path(s.FAILURE_EVENTS_FILE).write_text('{broken', encoding='utf-8')
        ledger, alert_kind = s.record_failure('인벤 연결 실패', 1)
        self.assertIsNone(alert_kind)
        self.assertEqual(len(ledger['events']), 1)

    def test_failure_ledger_sanitizes_reason(self):
        ledger, _kind = s.record_failure(
            '실패 https://example.com/hook?token=secret token=abc', 1)
        reason = ledger['events'][0]['reason']
        self.assertNotIn('secret', reason)
        self.assertNotIn('abc', reason)

    def test_failure_email_subject_contains_specific_timeout_cause(self):
        with patch.object(s, 'send_email', return_value=True) as send:
            s.send_fail_email(1, '인벤 접속 실패: 4회 재시도 소진, 최종 원인 ConnectTimeout')
        self.assertIn('인벤 접속 시간 초과', send.call_args.args[0])

    def test_failure_email_subject_classifies_http_server_error(self):
        with patch.object(s, 'send_email', return_value=True) as send:
            s.send_fail_email(1, 'HTTP 503')
        self.assertIn('인벤 서버 오류(HTTP 503)', send.call_args.args[0])

    def test_failure_email_subject_classifies_discord_error(self):
        with patch.object(s, 'send_email', return_value=True) as send:
            s.send_fail_email(1, '디스코드 전송 실패: HTTP 500')
        self.assertIn('디스코드 알림 전송 실패', send.call_args.args[0])

    def test_dry_run_does_not_send_or_write(self):
        with patch.object(s, 'collect_new_posts', return_value=[{'id': 101}]), patch.object(s, 'send_discord_msg') as send:
            self.assertEqual(s.main(dry_run=True), 0)
            send.assert_not_called()
        self.assertEqual(s.read_counter(s.LAST_ID_FILE), 100)
        self.assertEqual(s.read_counter(s.FAIL_COUNT_FILE), 0)

    def test_webhook_failure_is_not_success(self):
        with patch.object(s.requests, 'post', return_value=SimpleNamespace(status_code=403)):
            with self.assertRaisesRegex(RuntimeError, 'HTTP 403'):
                s.send_discord_msg('title', 'link')

    def test_webhook_rate_limit_retries(self):
        limited = Mock(status_code=429)
        limited.json.return_value = {'retry_after': 1}
        with patch.object(s.requests, 'post', side_effect=[limited, SimpleNamespace(status_code=204)]) as send, patch.object(s.time, 'sleep'):
            s.send_discord_msg('title', 'link')
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args.kwargs['json']['allowed_mentions'], {'parse': []})

    def test_network_exception_does_not_expose_webhook(self):
        with patch.object(s.requests, 'post', side_effect=requests.ConnectionError('secret-url')):
            with self.assertRaises(RuntimeError) as result:
                s.send_discord_msg('title', 'link')
        self.assertNotIn('secret-url', str(result.exception))

    def test_fetch_retries_and_signals_exhaustion(self):
        with patch.object(s.requests, 'get', side_effect=requests.ConnectionError('reset')) as get, patch.object(s.time, 'sleep'), patch.object(s, 'diagnose_network_path', return_value={'dns': 'failed', 'tcp': 'not_run', 'tls': 'not_run'}):
            with self.assertRaises(RuntimeError):
                s.fetch_with_retry(s.BOARD_URL)
            self.assertEqual(get.call_count, 4)


    def test_non_finite_rate_limit_uses_safe_delay(self):
        limited = Mock(status_code=429)
        limited.json.return_value = {'retry_after': float('nan')}
        with patch.object(s.requests, 'post', side_effect=[limited, SimpleNamespace(status_code=204)]), patch.object(s.time, 'sleep') as sleep:
            s.send_discord_msg('title', 'link')
            sleep.assert_called_once_with(5)

    def test_long_rate_limit_preserves_checkpoint(self):
        limited = Mock(status_code=429)
        limited.json.return_value = {'retry_after': 120}
        with patch.object(s.requests, 'post', return_value=limited) as post, patch.object(s.time, 'sleep') as sleep:
            with self.assertRaises(RuntimeError):
                s.send_discord_msg('title', 'link')
            self.assertEqual(post.call_count, 1)
            sleep.assert_not_called()
        self.assertEqual(s.read_counter(s.LAST_ID_FILE), 100)

    def test_missing_checkpoint_stops_before_fetch(self):
        Path(s.LAST_ID_FILE).unlink()
        with patch.object(s, 'collect_new_posts') as collect:
            self.assertEqual(s.main(), 1)
            collect.assert_not_called()

    def test_broken_failure_counter_does_not_crash_error_handler(self):
        Path(s.FAIL_COUNT_FILE).write_text('broken')
        with patch.object(s, 'collect_new_posts', side_effect=RuntimeError('failure')):
            self.assertEqual(s.main(), 1)
        self.assertEqual(Path(s.FAIL_COUNT_FILE).read_text(), 'broken')

    def test_webhook_redirect_is_rejected(self):
        with patch.object(s.requests, 'post', return_value=SimpleNamespace(status_code=302)) as post:
            with self.assertRaises(RuntimeError):
                s.send_discord_msg('title', 'link')
            self.assertFalse(post.call_args.kwargs['allow_redirects'])

    def test_connect_timeout_recovers_on_fourth_attempt(self):
        response = Mock(status_code=200, content=b'ok')
        response.raise_for_status.return_value = None
        with patch.object(s.requests, 'get', side_effect=[requests.ConnectTimeout(), requests.ConnectTimeout(), requests.ConnectTimeout(), response]) as get, patch.object(s.time, 'sleep') as sleep, patch.object(s.random, 'uniform', return_value=0):
            self.assertIs(s.fetch_with_retry(s.BOARD_URL), response)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [4, 8, 16])
            self.assertEqual(get.call_args.kwargs['timeout'], (8, 40))  # 마지막 시도만 읽기 timeout 연장

    def test_permanent_http_failure_is_not_retried(self):
        response = Mock(status_code=403)
        response.raise_for_status.side_effect = requests.HTTPError(response=response)
        with patch.object(s.requests, 'get', return_value=response) as get, patch.object(s.time, 'sleep') as sleep:
            with self.assertRaisesRegex(RuntimeError, 'HTTP 403'):
                s.fetch_with_retry(s.BOARD_URL)
            self.assertEqual(get.call_count, 1)
            sleep.assert_not_called()

    def test_transient_server_error_recovers(self):
        failed = Mock(status_code=503)
        failed.raise_for_status.side_effect = requests.HTTPError(response=failed)
        success = Mock(status_code=200, content=b'ok')
        success.raise_for_status.return_value = None
        with patch.object(s.requests, 'get', side_effect=[failed, success]), patch.object(s.time, 'sleep'):
            self.assertIs(s.fetch_with_retry(s.BOARD_URL), success)

    def test_exhausted_timeout_keeps_specific_reason_and_state(self):
        with patch.object(s.requests, 'get', side_effect=requests.ConnectTimeout('private-url')), patch.object(s.time, 'sleep'), patch.object(s, 'diagnose_network_path', return_value={'dns': 'failed', 'tcp': 'not_run', 'tls': 'not_run'}):
            with self.assertRaisesRegex(RuntimeError, '4회.*ConnectTimeout') as caught:
                s.fetch_with_retry(s.BOARD_URL)
            self.assertNotIn('private-url', str(caught.exception))
        self.assertEqual(s.read_counter(s.LAST_ID_FILE), 100)

    def test_server_long_retry_after_defers_until_next_schedule(self):
        response = Mock(status_code=429, headers={'Retry-After': '120'})
        response.raise_for_status.side_effect = requests.HTTPError(response=response)
        with patch.object(s.requests, 'get', return_value=response) as get, patch.object(s.time, 'sleep') as sleep:
            with self.assertRaisesRegex(RuntimeError, '다음 정기 실행'):
                s.fetch_with_retry(s.BOARD_URL)
            self.assertEqual(get.call_count, 1)
            sleep.assert_not_called()

    def test_partial_row_failure_does_not_skip_missing_post(self):
        html = listing(101, 102).replace('class="subject-link" href="/board/wow/2972/101"', 'class="unrecognized" href="/board/wow/2972/101"')
        with self.assertRaisesRegex(RuntimeError, '일부 게시글'):
            s.parse_posts(html)
        self.assertEqual(s.read_counter(s.LAST_ID_FILE), 100)

    def test_post_number_and_link_mismatch_fails(self):
        html = listing(101).replace('/2972/101', '/2972/999')
        with self.assertRaisesRegex(RuntimeError, '일치하지'):
            s.parse_posts(html)

    def test_invalid_board_link_does_not_skip_numeric_post(self):
        html = listing(101, 102).replace('/2972/101', '/2081/101')
        with self.assertRaisesRegex(RuntimeError, '일부 게시글'):
            s.parse_posts(html)

    def test_proxy_fallback_tries_independent_providers_after_direct_timeout(self):
        success = Mock(status_code=200, content=b'<' + b'h' * 800)
        success.headers = {'Content-Type': 'text/html; charset=utf-8'}
        success.raise_for_status.return_value = None
        with patch.object(
            s.requests, 'get',
            side_effect=[requests.ConnectTimeout(), requests.ConnectTimeout(), success],
        ) as get, patch.object(s.time, 'sleep'), patch.object(s.random, 'uniform', return_value=0), patch.object(s, 'diagnose_network_path', return_value={'dns': 'failed', 'tcp': 'not_run', 'tls': 'not_run'}):
            result = s.fetch_with_retry(s.BOARD_URL, retries=2, delay=0, proxy_fallback=True)
        self.assertIs(result, success)
        self.assertEqual(get.call_count, 3)
        self.assertIn('api.allorigins.win/raw', get.call_args.args[0])
        self.assertEqual(get.call_args.kwargs['timeout'], (8, 18))

    def test_proxy_fallback_reports_each_provider_http_status(self):
        failed = Mock(status_code=502, headers={'Content-Type': 'text/plain'})
        failed.raise_for_status.side_effect = requests.HTTPError(response=failed)
        with patch.object(
            s.requests, 'get',
            side_effect=[requests.ConnectTimeout(), requests.ConnectTimeout(), failed, failed, failed],
        ) as get, patch.object(s.time, 'sleep'), patch.object(s.random, 'uniform', return_value=0), patch.object(s, 'diagnose_network_path', return_value={'dns': 'failed', 'tcp': 'not_run', 'tls': 'not_run'}):
            with self.assertRaisesRegex(RuntimeError, 'AllOrigins=HTTP 502.*CorsProxy=HTTP 502.*CodeTabs=HTTP 502'):
                s.fetch_with_retry(s.BOARD_URL, retries=2, delay=0, proxy_fallback=True)
        self.assertEqual(get.call_count, 5)

    def test_proxy_fallback_is_not_used_for_missing_post(self):
        response = Mock(status_code=404)
        response.raise_for_status.side_effect = requests.HTTPError(response=response)
        with patch.object(s.requests, 'get', return_value=response) as get:
            with self.assertRaises(s.PostNotFoundError):
                s.fetch_with_retry(s.BOARD_URL, retries=3, proxy_fallback=True)
        get.assert_called_once()


    def test_exception_reason_keeps_nested_transport_detail_without_url_secrets(self):
        exc = requests.ConnectionError("Failed to establish a new connection: [Errno 101] Network is unreachable")
        reason = s._http_failure_reason(exc)
        self.assertIn("Network is unreachable", reason)
        self.assertIn("ConnectionError", reason)

    def test_network_diagnostic_reports_dns_failure(self):
        with patch.object(s.socket, 'getaddrinfo', side_effect=OSError("Temporary failure in name resolution")):
            result = s.diagnose_network_path("www.inven.co.kr", timeout=0.1)
        self.assertEqual(result, {'dns': 'failed', 'tcp': 'not_run', 'tls': 'not_run'})



    def test_direct_request_retries_once_after_network_path_recovers(self):
        failed = requests.ConnectTimeout()
        success = Mock(status_code=200, content=b'html')
        success.raise_for_status.return_value = None
        with patch.object(
            s.requests, 'get',
            side_effect=[failed, failed, success],
        ) as get, patch.object(s.time, 'sleep'), patch.object(
            s, 'diagnose_network_path',
            return_value={'dns': 'ok', 'tcp': 'ok', 'tls': 'ok'},
        ):
            result = s.fetch_with_retry(s.BOARD_URL, retries=2, delay=0, proxy_fallback=True)
        self.assertIs(result, success)
        self.assertEqual(get.call_count, 3)

class BodyMissingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.directory.name)
        Path(s.LAST_ID_FILE).write_text('100')

    def tearDown(self):
        os.chdir(self.cwd)
        self.directory.cleanup()

    def run_cycle(self, bodies, first_id=101, send_error=None):
        posts = [{'id': first_id + i, 'title': f'글{i}', 'link': f'link{i}'} for i in range(len(bodies))]
        with patch.object(s, 'collect_new_posts', return_value=posts), \
             patch.object(s, 'fetch_post_body', side_effect=bodies), \
             patch.object(s, 'send_discord_msg', side_effect=send_error) as send, \
             patch.object(s.party_digest, 'add_post') as add, \
             patch.object(s.party_digest, 'tick_and_maybe_send') as tick, \
             patch.object(s, 'WEBHOOK_URL', 'https://discord.example/hook'), \
             patch.object(s, 'send_email', return_value=True) as mail:
            result = s.main()
        return result, send.call_count, add.call_count, tick.call_count, [c.args[0] for c in mail.call_args_list]

    def test_streak_across_cycles_alerts_once_and_recovers_once(self):
        # 실제 사이클에는 새 글이 0~1건인 경우가 많아 사이클을 넘어 누적돼야 한다.
        self.assertEqual(self.run_cycle([None], 101), (0, 1, 0, 1, []))
        self.assertEqual(self.run_cycle([None], 102), (0, 1, 0, 1, []))
        result, sent, _, ticked, mails = self.run_cycle([None], 103)
        self.assertEqual((result, sent, ticked), (1, 1, 1))
        self.assertEqual(len(mails), 1)
        self.assertIn('게시판 파싱 오류', mails[0])
        self.assertEqual(s.read_counter(s.LAST_ID_FILE), 103)
        # 새 글이 없거나 계속 실패해도 복구/실패 메일이 반복되지 않는다.
        self.assertEqual(self.run_cycle([])[4], [])
        self.assertEqual(self.run_cycle([None], 104)[4], [])
        result, _, added, _, mails = self.run_cycle(['정상 본문'], 105)
        self.assertEqual((result, added), (0, 1))
        self.assertEqual(len(mails), 1)
        self.assertIn('[복구]', mails[0])
        self.assertEqual(s.body_missing_streak(), 0)

    def test_deleted_post_neither_counts_nor_resets_streak(self):
        self.run_cycle([None, s.PostNotFoundError('HTTP 404'), None])
        self.assertEqual(s.body_missing_streak(), 2)

    def test_failed_delivery_keeps_checkpoint_and_streak(self):
        result, *_ = self.run_cycle([None], send_error=RuntimeError('디스코드 전송 실패: HTTP 500'))
        self.assertEqual(result, 1)
        self.assertEqual(s.read_counter(s.LAST_ID_FILE), 100)
        self.assertEqual(s.body_missing_streak(), 0)

    def test_corrupt_streak_is_treated_as_zero(self):
        for value in ('3', None, -1, True, [3]):
            self.assertEqual(s.body_missing_streak({'body_missing_streak': value}), 0)


class ClassifyFailureTests(unittest.TestCase):
    def category(self, reason):
        return s.classify_failure(reason)[0]

    def test_missing_secrets_are_actionable_config(self):
        for reason in ('DISCORD_WEBHOOK 설정 누락',
                       'DISCORD_PARTY_WEBHOOK Secret 누락 또는 Actions 환경변수 미설정',
                       'DISCORD_PARTY_WEBHOOK Secret 누락: 연결 테스트 보류'):
            self.assertEqual(self.category(reason), 'config')
        self.assertIn('config', s.ACTIONABLE_CATEGORIES)

    def test_party_webhook_errors_are_discord_errors(self):
        self.assertEqual(self.category('파티 상세 웹훅 전송 실패: HTTP 404'), 'discord_actionable')
        self.assertEqual(self.category('파티 웹훅 연결 테스트 실패: HTTP 401'), 'discord_actionable')
        self.assertEqual(self.category('파티 상세 웹훅 전송 실패: HTTP 503'), 'discord_transient')
        self.assertEqual(self.category('파티 웹훅 테스트 설정 파일 손상'), 'state')

    def test_proxy_errors_do_not_mask_direct_cause(self):
        tail = '; 보조 경로 전체 실패: AllOrigins=ReadTimeout: Read timed out; CorsProxy=HTTP 401'
        self.assertEqual(self.category('인벤 직접 접속 3회 실패(ConnectionError: reset)' + tail), 'network_connection')
        self.assertEqual(self.category('인벤 직접 접속 3회 실패(ConnectTimeout: timed out)' + tail), 'network_timeout')
        self.assertEqual(self.category('인벤 직접 접속 3회 실패(HTTP 503)' + tail), 'http_server')


if __name__ == '__main__':
    unittest.main()

# Discord title regression tests are in test_discord_titles.py.


class AdaptiveInstrumentationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.directory.name)
        Path(s.LAST_ID_FILE).write_text('100')
        Path(s.FAIL_COUNT_FILE).write_text('0')
        s._ATTEMPT_LOG.clear()
        self.webhook = patch.object(s, 'WEBHOOK_URL', 'https://example.invalid/webhook')
        self.webhook.start()

    def tearDown(self):
        self.webhook.stop()
        s._ATTEMPT_LOG.clear()
        os.chdir(self.cwd)
        self.directory.cleanup()

    def test_success_cycle_records_route_stats(self):
        response = SimpleNamespace(status_code=200, content=b'x' * 600, text=listing(100), raise_for_status=lambda: None)
        with patch.object(s.requests, 'get', return_value=response):
            self.assertEqual(s.main(), 0)
        state = s.load_adaptive_state()
        self.assertEqual(state['cycles'], {'total': 1, 'success': 1, 'failure': 0, 'maintenance': 0})
        direct = state['routes']['direct']
        self.assertEqual(direct['attempts'], 1)
        self.assertEqual(direct['successes'], 1)
        self.assertEqual(direct['ewma_success'], 1.0)
        self.assertEqual(state['recent_cycles'][0]['outcome'], 'success')

    def test_failed_cycle_records_attempt_outcomes_without_email(self):
        with patch.object(s.requests, 'get', side_effect=requests.ConnectTimeout('slow')), \
             patch.object(s.time, 'sleep'), \
             patch.object(s, 'diagnose_network_path', return_value={'dns': 'failed', 'tcp': 'not_run', 'tls': 'not_run'}), \
             patch.object(s, 'send_email') as email:
            self.assertEqual(s.main(), 1)
            email.assert_not_called()
        state = s.load_adaptive_state()
        self.assertEqual(state['cycles']['failure'], 1)
        direct = state['routes']['direct']
        self.assertGreaterEqual(direct['attempts'], 3)
        self.assertEqual(direct['outcomes'].get('ConnectTimeout'), direct['attempts'])
        self.assertEqual(direct['ewma_success'], 0.0)

    def test_proxy_success_is_recorded_by_provider(self):
        ok = SimpleNamespace(status_code=200, content=b'x' * 600, text=listing(100), headers={}, raise_for_status=lambda: None)
        with patch.object(s.requests, 'get', side_effect=[requests.ConnectionError('down')] * 3 + [ok]), \
             patch.object(s.time, 'sleep'), \
             patch.object(s, 'diagnose_network_path', return_value={'dns': 'failed', 'tcp': 'not_run', 'tls': 'not_run'}):
            self.assertEqual(s.main(), 0)
        state = s.load_adaptive_state()
        self.assertEqual(state['routes']['AllOrigins']['successes'], 1)
        self.assertEqual(state['routes']['direct']['failures'], 3)

    def test_dry_run_writes_no_adaptive_state(self):
        with patch.object(s, 'collect_new_posts', return_value=[]):
            self.assertEqual(s.main(dry_run=True), 0)
        self.assertFalse(Path(s.ADAPTIVE_STATE_FILE).exists())

    def test_corrupt_adaptive_state_does_not_block_flush(self):
        Path(s.ADAPTIVE_STATE_FILE).write_text('{broken', encoding='utf-8')
        state = s.flush_adaptive_state('success')
        self.assertEqual(state['cycles']['total'], 1)


class FinalAttemptTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.directory.name)
        Path(s.LAST_ID_FILE).write_text('100')

    def tearDown(self):
        os.chdir(self.cwd)
        self.directory.cleanup()

    def test_only_final_attempts_get_longer_read_timeout(self):
        with patch.object(s.requests, 'get', side_effect=requests.ReadTimeout()) as get, patch.object(s.time, 'sleep'), patch.object(s.random, 'uniform', return_value=0), patch.object(s, 'diagnose_network_path', return_value={'dns': 'failed', 'tcp': 'not_run', 'tls': 'not_run'}):
            with self.assertRaises(RuntimeError):
                s.fetch_with_retry(s.BOARD_URL, retries=2, delay=0, proxy_fallback=True)
        timeouts = [call.kwargs['timeout'] for call in get.call_args_list]
        self.assertEqual(timeouts, [(8, 20), (8, 40), (8, 18), (8, 18), (8, 36)])

    def test_slow_success_is_recorded_separately(self):
        self.assertEqual(s._success_outcome(s.time.monotonic() - 25, 20), 'success_slow')
        self.assertEqual(s._success_outcome(s.time.monotonic(), 20), 'success')


class RouteCooldownTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.directory.name)
        Path(s.LAST_ID_FILE).write_text('100')

    def tearDown(self):
        os.chdir(self.cwd)
        self.directory.cleanup()

    def _write_state(self, last_failure_at):
        state = {'version': 1, 'routes': {
            'AllOrigins': {'attempts': 17, 'successes': 1, 'failures': 16,
                           'last_failure_at': last_failure_at},
            'CorsProxy': {'attempts': 16, 'successes': 0, 'failures': 16,
                          'last_failure_at': last_failure_at},
            'CodeTabs': {'attempts': 16, 'successes': 0, 'failures': 16,
                         'last_failure_at': last_failure_at},
        }, 'cycles': {'total': 0, 'success': 0, 'failure': 0, 'maintenance': 0},
            'recent_cycles': [], 'updated_at': None}
        Path(s.ADAPTIVE_STATE_FILE).write_text(json.dumps(state), encoding='utf-8')

    def test_dead_proxies_are_skipped_during_cooldown(self):
        now = s.datetime.now(s.KST)
        self._write_state(now.isoformat())
        with patch.object(s.requests, 'get', side_effect=requests.ReadTimeout()) as get, patch.object(s.time, 'sleep'), patch.object(s.random, 'uniform', return_value=0), patch.object(s, 'diagnose_network_path', return_value={'dns': 'failed', 'tcp': 'not_run', 'tls': 'not_run'}):
            with self.assertRaisesRegex(RuntimeError, 'CorsProxy=쿨다운.*CodeTabs=쿨다운'):
                s.fetch_with_retry(s.BOARD_URL, retries=1, delay=0, proxy_fallback=True)
        urls = [call.args[0] for call in get.call_args_list]
        self.assertEqual(len(urls), 2)  # 직접 1회 + AllOrigins만
        self.assertIn('api.allorigins.win', urls[1])

    def test_dead_proxies_are_probed_after_cooldown(self):
        old = s.datetime.now(s.KST) - s.timedelta(hours=25)
        self._write_state(old.isoformat())
        with patch.object(s.requests, 'get', side_effect=requests.ReadTimeout()) as get, patch.object(s.time, 'sleep'), patch.object(s.random, 'uniform', return_value=0), patch.object(s, 'diagnose_network_path', return_value={'dns': 'failed', 'tcp': 'not_run', 'tls': 'not_run'}):
            with self.assertRaises(RuntimeError):
                s.fetch_with_retry(s.BOARD_URL, retries=1, delay=0, proxy_fallback=True)
        self.assertEqual(get.call_count, 4)  # 직접 1회 + 프록시 3곳 프로브

    def test_consecutive_failures_tracked_and_reset(self):
        s._ATTEMPT_LOG = [
            {'route': 'CorsProxy', 'outcome': 'http_401', 'target': 'list', 'latency_ms': 90},
        ]
        state = s.flush_adaptive_state('failure')
        self.assertEqual(state['routes']['CorsProxy']['consecutive_failures'], 1)
        s._ATTEMPT_LOG = [
            {'route': 'CorsProxy', 'outcome': 'success', 'target': 'list', 'latency_ms': 90},
        ]
        state = s.flush_adaptive_state('success')
        self.assertEqual(state['routes']['CorsProxy']['consecutive_failures'], 0)


class DeliveryAtomicityTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.directory.name)
        Path(s.LAST_ID_FILE).write_text('100')

    def tearDown(self):
        os.chdir(self.cwd)
        self.directory.cleanup()

    def test_queue_failure_blocks_alert_and_checkpoint(self):
        post = {'id': 101, 'title': '키식스 법사 구인', 'link': 'https://x/101'}
        with patch.object(s, 'collect_new_posts', return_value=[post]), \
             patch.object(s, 'fetch_post_body', return_value='본문'), \
             patch.object(s.party_digest, 'add_post', side_effect=RuntimeError('파티 알림 대기열 상태 파일 손상')), \
             patch.object(s, 'send_discord_msg') as send, \
             patch.object(s, 'WEBHOOK_URL', 'https://discord.example/hook'):
            result = s.main()
        self.assertEqual(result, 1)
        send.assert_not_called()
        self.assertEqual(Path(s.LAST_ID_FILE).read_text(), '100')
