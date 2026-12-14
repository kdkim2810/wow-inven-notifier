import unittest
from types import SimpleNamespace
from unittest.mock import patch

import scraper


class DiscordTitleTests(unittest.TestCase):
    def test_brackets_are_escaped_in_link_label(self):
        with patch.object(scraper, 'WEBHOOK_URL', 'https://example.invalid'), patch.object(
            scraper.requests, 'post', return_value=SimpleNamespace(status_code=204)
        ) as post:
            scraper.send_discord_msg('[신화] 파티', 'https://www.inven.co.kr/board/wow/2972/123')
        expected = '[' + chr(92) + '[신화' + chr(92) + '] 파티](https://www.inven.co.kr/board/wow/2972/123)'
        self.assertIn(expected, post.call_args.kwargs['json']['content'])



    def test_keyword_match_in_title_or_body(self):
        self.assertEqual(scraper.matching_keywords('법 관련 질문', '본문 무관'), ['법'])
        self.assertEqual(scraper.matching_keywords('일반 제목', '키식스 모집합니다'), ['키식스'])
        self.assertEqual(scraper.matching_keywords('법', '키식스'), ['법', '키식스'])
        self.assertEqual(scraper.matching_keywords('일반 제목', '일반 본문'), [])

    def test_keyword_mention_is_allowlisted(self):
        with patch.object(scraper, 'WEBHOOK_URL', 'https://example.invalid'), patch.object(
            scraper.requests, 'post', return_value=SimpleNamespace(status_code=204)
        ) as post:
            scraper.send_discord_msg('키식스 파티', 'https://www.inven.co.kr/board/wow/2972/123', mention=True)
        payload = post.call_args.kwargs['json']
        self.assertIn('<@829217044645281813>', payload['content'])
        self.assertEqual(payload['allowed_mentions'], {'parse': [], 'users': ['829217044645281813']})

    def test_nonmatching_post_does_not_mention(self):
        with patch.object(scraper, 'WEBHOOK_URL', 'https://example.invalid'), patch.object(
            scraper.requests, 'post', return_value=SimpleNamespace(status_code=204)
        ) as post:
            scraper.send_discord_msg('일반 제목', 'https://www.inven.co.kr/board/wow/2972/123', mention=False)
        self.assertNotIn('<@829217044645281813>', post.call_args.kwargs['json']['content'])

if __name__ == '__main__':
    unittest.main()
