import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import party_digest as p

class PartyDigestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        Path(p.CONTROL_FILE).write_text('{"enabled": true}', encoding='utf-8')
        Path(p.STATE_FILE).write_text('{"posts": [], "runs": 0}', encoding='utf-8')

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def test_ulatek_trial_requires_fee(self):
        self.assertIsNone(p.classify("울라텍 트라이 법사 구인", "원딜 구함"))
        self.assertEqual(p.classify("울라텍 트라이 법사 구인", "대타비 있음")["kind"], "울라텍")
        self.assertIsNone(p.classify("울라텍 트라이 법사 구인", "대타비 없음"))

    def test_ulatek_known_clear_does_not_need_fee(self):
        self.assertEqual(p.classify("울라텍 올신화 법사 구인", "")["kind"], "울라텍")
        self.assertIsNone(p.classify("울라텍 파티 법사 구인", ""))

    def test_keysix_requires_actual_role_and_recruitment(self):
        self.assertEqual(p.classify("키식스 법사 구인", "")["kind"], "키식스")
        self.assertIsNone(p.classify("키식스 손님 모집", ""))
        self.assertIsNone(p.classify("키식스 공략과 법사 후기", ""))

    def test_customer_only_excluded_but_customer_plus_role_included(self):
        self.assertIsNone(p.classify("울라텍 손님 모집합니다", ""))
        self.assertIsNotNone(p.classify("울라텍 올신화 손님 2명 포함, 법사 한 자리 구함", ""))

    def test_completed_is_separate_bottom_group(self):
        result = p.classify("키식스 법사 구인완료", "")
        self.assertEqual(result["status"], "completed")

    def test_role_vocabulary(self):
        for role in ("법사", "마법사", "비법", "비전법사", "원딜", "근딜", "딜러", "특임딜"):
            self.assertIsNotNone(p.classify(f"키식스 {role} 구인", ""))

    def test_contextual_short_role_law(self):
        self.assertIsNotNone(p.classify("키식스 법 한 자리 구함", ""))
        self.assertIsNone(p.classify("키식스 법률 정보", "구인 공고를 찾습니다"))

    def test_paused_queue_is_preserved(self):
        Path(p.STATE_FILE).write_text(json.dumps({"posts":[{"id":1}], "runs":2}), encoding="utf-8")
        Path(p.CONTROL_FILE).write_text('{"enabled": false}', encoding="utf-8")
        p.tick_and_maybe_send()
        self.assertEqual(json.loads(Path(p.STATE_FILE).read_text())["posts"], [{"id":1}])

    def test_four_runs_trigger_batch(self):
        with patch.dict(os.environ, {"DISCORD_PARTY_WEBHOOK":"https://example.invalid/webhook"}), \
             patch("requests.post") as post:
            post.return_value.status_code = 204
            state = {"runs":3, "posts":[{"id":1,"title":"키식스 법사 구인","link":"https://x","kind":"키식스","status":"open","added_at":p.datetime.now(p.timezone.utc).isoformat()}]}
            Path(p.STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
            p.tick_and_maybe_send()
            post.assert_called_once()
            self.assertEqual(json.loads(Path(p.STATE_FILE).read_text())["posts"], [])

if __name__ == "__main__":
    unittest.main()
