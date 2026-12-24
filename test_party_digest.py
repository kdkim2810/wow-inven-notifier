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
        self.assertEqual(p.classify("울라텍 올신화 법사 구인", "")["category"], "울라텍 · 올신화")
        self.assertEqual(p.classify("울라텍 178 법사 구인", "")["category"], "울라텍 · 178")
        self.assertEqual(p.classify("울라텍 올킬 법사 구인", "")["category"], "울라텍 · 올킬")
        self.assertIsNone(p.classify("울라텍 파티 법사 구인", ""))

    def test_keysix_requires_actual_role_and_recruitment(self):
        self.assertEqual(p.classify("키식스 법사 구인", "")["kind"], "키식스")
        self.assertIsNone(p.classify("키식스 손님 모집", ""))
        self.assertIsNone(p.classify("키식스 공략과 법사 후기", ""))

    def test_customer_only_excluded_but_customer_plus_role_included(self):
        self.assertIsNone(p.classify("울라텍 손님 모집합니다", ""))
        self.assertIsNotNone(p.classify("울라텍 올신화 손님 2명 포함, 법사 한 자리 구함", ""))

    def test_next_season_recruitment_is_excluded(self):
        self.assertIsNone(p.classify("3시즌 키식스 법사 구인", ""))
        self.assertIsNone(p.classify("키식스 법사 구인", "3시즌부터 함께하실 분 모집"))
        self.assertIsNone(p.classify("울라텍 올신화 법사 구인", "다음 3 시즌 인원 충원"))
        self.assertIsNotNone(p.classify("키식스 법사 구인", "이번 시즌 고정 인원 모집"))

    def test_mage_eligibility_accepts_generic_roles_and_mage(self):
        self.assertEqual(p.mage_eligibility("울라텍 법1 모십니다", ""), "include")
        for title in ("키식스 딜러 구인", "울라텍 원딜1 모집", "키식스 전클 구함", "울라텍 법사 구인", "키식스 특임 구인", "키식스 알특임 모집"):
            self.assertEqual(p.mage_eligibility(title, ""), "include")

    def test_special_assignment_roles_are_mage_eligible(self):
        for role in ("특임", "알특임", "알 특임", "특임딜", "특임 딜러"):
            self.assertEqual(p.mage_eligibility(f"키식스 {role} 구인", ""), "include")
            self.assertEqual(p.classify(f"키식스 {role} 구인", "")["kind"], "키식스")

    def test_mage_eligibility_excludes_explicit_non_mage_class_roster(self):
        self.assertEqual(p.mage_eligibility("울라텍 딜러 구인", "딜러: 냥꾼1, 조드1"), "exclude")
        self.assertEqual(p.mage_eligibility("키식스 원딜 모집", "구인 클래스: 사냥꾼, 조드"), "exclude")
        self.assertEqual(p.mage_eligibility("울라텍 딜러 구인", "냥꾼 조드만 받습니다"), "exclude")
        self.assertEqual(p.mage_eligibility("키식스 법사 제외 딜러 구인", ""), "exclude")

    def test_mage_eligibility_keeps_any_class_and_mage_roster(self):
        self.assertEqual(p.mage_eligibility("울라텍 딜러 구인", "딜러: 냥꾼1, 전클1"), "include")
        self.assertEqual(p.mage_eligibility("울라텍 원딜 구인", "원딜: 조드1, 법사1"), "include")

    def test_ambiguous_class_mentions_are_archived_without_body(self):
        post = {"id": 123, "title": "키식스 딜러 모집", "link": "https://inven.example/123"}
        body = "냥꾼 조드도 가능 여부 확인 필요\n일정은 추후 공지"
        p.add_post(post, body)
        queue = json.loads(Path("party_review_queue.json").read_text(encoding="utf-8"))
        self.assertEqual(len(queue["posts"]), 1)
        self.assertEqual(queue["posts"][0]["title"], post["title"])
        self.assertNotIn("body", queue["posts"][0])
        self.assertEqual(queue["posts"][0]["id"], 123)

    def test_explicit_non_mage_roster_is_not_added_to_digest_or_review(self):
        post = {"id": 124, "title": "키식스 딜러 구인", "link": "https://inven.example/124"}
        p.add_post(post, "딜러: 냥꾼1, 조드1")
        self.assertEqual(json.loads(Path(p.STATE_FILE).read_text())["posts"], [])
        self.assertFalse(Path("party_review_queue.json").exists())

    def test_ambiguous_posts_are_deduplicated_in_review_queue(self):
        post = {"id": 125, "title": "키식스 딜러 구인", "link": "https://inven.example/125"}
        p.add_post(post, "냥꾼 조드도 가능 여부 확인 필요")
        p.add_post(post, "딜러 일정 안내")
        queue = json.loads(Path("party_review_queue.json").read_text(encoding="utf-8"))
        self.assertEqual(len(queue["posts"]), 1)

    def test_completed_is_separate_bottom_group(self):
        result = p.classify("키식스 법사 구인완료", "")
        self.assertEqual(result["status"], "completed")

    def test_role_vocabulary(self):
        for role in ("법사", "마법사", "비법", "비전법사", "원딜", "근딜", "딜러", "딜", "특임", "특임딜", "알특임", "알 특임", "탱커", "탱1", "죽탱", "냥꾼", "전클", "힐사제", "조드", "악딜"):
            self.assertIsNotNone(p.ROLE.search(role))

    def test_real_inven_post_523494_is_collected(self):
        title = "신화) 8시 4탐 1,7,8,2 가실 힐 or 원딜1(알특임) 모셔요"
        body = "안녕하세요, 혹한의빙룡-아즈샤라 입니다. ■ 모집 내용 콘텐츠: 맹독 심연 (신화) 목표: 울라텍 8넴 요구 아이템 레벨: 335+ 소속 공대: Team MSN 현재 인원: 19명 일정: 12/19(토) 오후 8:00 · 4시간 모집 자리: 힐러 / 딜러 (알특임) 파티 소개: 울라텍 이지보스 컷 1,7,8 하고 2상자 ㄱㄱ"
        result = p.classify(title, body)
        self.assertEqual(result["kind"], "울라텍")
        self.assertEqual(result["category"], "울라텍 · 기타(지정 넴드)")
        post = {"id": 523494, "title": title, "link": "https://www.inven.co.kr/board/wow/2972/523494"}
        p.add_post(post, body)
        state = json.loads(Path(p.STATE_FILE).read_text(encoding="utf-8"))
        self.assertEqual([item["id"] for item in state["posts"]], [523494])
        self.assertFalse(Path("party_review_queue.json").exists())

    def test_real_inven_post_523394_implicit_178_raid(self):
        title = "일월화 낮 올신파티모집"
        body = "12월 20일 14:00 178후 희망넴드/없으면 골렘잡고 마무리 : 법사\\n12월 21일 14:00 178후 희망넴드 : 조드\\n12월 22일 14:00 : 탱1 / 악딜"
        result = p.classify(title, body)
        self.assertEqual(result["kind"], "울라텍")
        self.assertEqual(result["category"], "울라텍 · 178")

    def test_real_inven_post_523375_ulatek_reclear(self):
        title = "신화) 토 8시 4탐 1,7,8,2 탱1, 법1 모십니다. 울라텍 리클팟"
        body = "콘텐츠: 맹독 심연 (신화)\\n목표: 울라텍 8넴\\n모집 자리: 탱커, 비전 마법사\\n울라텍 이지보스 컷 1,7,8 하고 2상자"
        result = p.classify(title, body)
        self.assertEqual(result["kind"], "울라텍")
        self.assertEqual(result["category"], "울라텍 · 리클")

    def test_real_inven_post_523335_178_class_roles(self):
        title = "일] 19시출 신화 178@(2상) 죽탱, 딜, 힐사제 구인합니다."
        body = "진행: 178 숏컷 + @로 2상(울라텍 킬 4주 차)\\n구인 클래스\\n탱커: 죽탱\\n딜러: 냥꾼1, 전클1\\n힐러: 힐사제"
        result = p.classify(title, body)
        self.assertEqual(result["kind"], "울라텍")
        self.assertEqual(result["category"], "울라텍 · 178")

    def test_contextual_short_role_law(self):
        self.assertIsNotNone(p.classify("키식스 법 한 자리 구함", ""))
        self.assertIsNone(p.classify("키식스 법률 정보", "구인 공고를 찾습니다"))

    def test_paused_queue_is_preserved(self):
        Path(p.STATE_FILE).write_text(json.dumps({"posts":[{"id":1}], "runs":2}), encoding="utf-8")
        Path(p.CONTROL_FILE).write_text('{"enabled": false}', encoding="utf-8")
        p.tick_and_maybe_send()
        self.assertEqual(json.loads(Path(p.STATE_FILE).read_text())["posts"], [{"id":1}])

    def test_digest_sends_every_three_hours_kst(self):
        state = {}
        base = p.datetime(2026, 12, 17, 15, 0, tzinfo=p.timezone.utc)  # KST 00:00
        for hour in (0, 3, 6, 9, 12, 15, 18, 21):
            current = base + p.timedelta(hours=hour)
            self.assertTrue(p.is_digest_send_time(state, current))
            local = current.astimezone(p.timezone(p.timedelta(hours=9)))
            state["last_sent_hour"] = local.strftime("%Y-%m-%d-%H")
            self.assertFalse(p.is_digest_send_time(state, current))
        self.assertFalse(p.is_digest_send_time({}, base + p.timedelta(hours=1)))
        self.assertFalse(p.is_digest_send_time({}, base + p.timedelta(minutes=15)))
        # 다음 날 00:00은 사용자 표기의 24:00과 동일하다.
        self.assertTrue(p.is_digest_send_time({}, base + p.timedelta(hours=24)))

    def test_message_counts_categories_and_includes_empty_heartbeat(self):
        now = p.datetime.now(p.timezone.utc).isoformat()
        posts = [
            {"id":1,"title":"울라텍 올신화 법사 구인","link":"https://x/1","kind":"울라텍","category":"울라텍 · 올신화","status":"open","added_at":now},
            {"id":2,"title":"울라텍 178 원딜 구인","link":"https://x/2","kind":"울라텍","category":"울라텍 · 178","status":"open","added_at":now},
            {"id":3,"title":"키식스 법사 구인","link":"https://x/3","kind":"키식스","category":"키식스","status":"completed","added_at":now},
        ]
        message, fresh = p.build_message(posts)
        self.assertEqual(len(fresh), 3)
        self.assertIn("울라텍 계열: **2건**", message)
        self.assertIn("키식스: **1건**", message)
        self.assertIn("올신화 1건", message)
        self.assertIn("178 1건", message)
        self.assertIn("구인 완료", message)
        empty, empty_posts = p.build_message([])
        self.assertEqual(empty_posts, [])
        self.assertIn("새로 수집된 조건에 맞는 구인 글이 없습니다", empty)

    def test_three_hour_batch_sends_once_and_records_hour(self):
        with patch.dict(os.environ, {"DISCORD_PARTY_WEBHOOK":"https://example.invalid/webhook"}):
            with patch("requests.post") as post:
                with patch.object(p, "current_kst_hour", return_value=(p.datetime(2026,12,18,3,0,tzinfo=p.timezone(p.timedelta(hours=9))), "2026-12-18-03")):
                    post.return_value.status_code = 204
                    state = {"posts":[{"id":1,"title":"키식스 법사 구인","link":"https://x","kind":"키식스","category":"키식스","status":"open","added_at":p.datetime.now(p.timezone.utc).isoformat()}]}
                    Path(p.STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
                    p.tick_and_maybe_send()
                    post.assert_called_once()
                    saved = json.loads(Path(p.STATE_FILE).read_text())
                    self.assertEqual(saved["posts"], [])
                    self.assertEqual(saved["last_sent_hour"], "2026-12-18-03")

if __name__ == "__main__":
    unittest.main()


class DigestRobustnessTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.directory.name)
        Path("party_alert_control.json").write_text('{"enabled": true}')

    def tearDown(self):
        os.chdir(self.cwd)
        self.directory.cleanup()

    def test_route_only_post_reaches_digest_queue(self):
        post = {"id": 201, "title": "신화 1,7,8 원딜 구인", "link": "https://x/201"}
        p.add_post(post, "")
        state = json.loads(Path("party_digest_state.json").read_text(encoding="utf-8"))
        self.assertEqual([item["id"] for item in state["posts"]], [201])

    def test_tank_only_post_is_excluded_not_reviewed(self):
        self.assertEqual(p.mage_eligibility("키식스 탱커 구인", ""), "exclude")
        post = {"id": 202, "title": "키식스 탱커 구인", "link": "https://x/202"}
        p.add_post(post, "")
        self.assertFalse(Path("party_review_queue.json").exists())

    def test_keysix_kind_matches_category_when_both_named(self):
        result = p.classify("울라텍 178 키식스 법사 구인", "")
        self.assertEqual(result["kind"], "키식스")
        self.assertEqual(result["category"], "키식스")

    def test_split_message_respects_limit(self):
        message = "\n".join(f"line {i} " + "x" * 100 for i in range(60))
        chunks = p.split_message(message, limit=500)
        self.assertTrue(all(len(c) <= 500 for c in chunks))
        self.assertEqual("\n".join(chunks), message)

    def test_review_queue_prunes_old_and_caps_size(self):
        now = p.datetime.now(p.timezone.utc)
        queue = {"posts": [
            {"id": i, "added_at": (now - p.timedelta(days=8)).isoformat()} for i in range(3)
        ] + [
            {"id": 100 + i, "added_at": now.isoformat()} for i in range(60)
        ]}
        p.prune_review_queue(queue, now=now)
        self.assertEqual(len(queue["posts"]), p.REVIEW_QUEUE_MAX)
        self.assertTrue(all(item["id"] >= 100 for item in queue["posts"]))

    def test_review_queue_drops_legacy_body(self):
        now = p.datetime.now(p.timezone.utc)
        queue = {"posts": [{"id": 1, "title": "제목", "link": "링크", "body": "연락처", "added_at": now.isoformat()}]}
        p.prune_review_queue(queue, now=now)
        self.assertEqual(queue["posts"], [{"id": 1, "title": "제목", "link": "링크", "added_at": now.isoformat()}])

    def test_digest_send_persists_legacy_body_removal(self):
        now = p.datetime.now(p.timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            cwd = os.getcwd()
            os.chdir(directory)
            try:
                Path("party_alert_control.json").write_text('{"enabled": true}', encoding="utf-8")
                p.save_review_queue({"posts": [{"id": 1, "body": "연락처", "added_at": now.isoformat()}]})
                with patch.object(p, "is_digest_send_time", return_value=True), \
                     patch.object(p, "_post_webhook"), \
                     patch.dict(os.environ, {p.WEBHOOK_ENV: "https://example.invalid/hook"}):
                    p.tick_and_maybe_send()
                self.assertEqual(p.load_review_queue()["posts"], [{"id": 1, "added_at": now.isoformat()}])
            finally:
                os.chdir(cwd)

    def test_missed_send_window_catches_up_for_queued_posts(self):
        kst = p.timezone(p.timedelta(hours=9))
        added = p.datetime(2026, 12, 24, 2, 30, tzinfo=kst)
        state = {"posts": [{"id": 1, "added_at": added.isoformat()}], "last_sent_hour": "2026-12-24-00"}
        missed = p.datetime(2026, 12, 24, 3, 16, tzinfo=kst)
        self.assertTrue(p.is_digest_send_time(state, now=missed))
        state["last_sent_hour"] = "2026-12-24-03"
        self.assertFalse(p.is_digest_send_time(state, now=missed))
        empty = {"posts": [], "last_sent_hour": "2026-12-24-00"}
        self.assertFalse(p.is_digest_send_time(empty, now=missed))
