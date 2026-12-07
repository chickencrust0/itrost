import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from alfacrm_client import AlfaCRMClient, AlfaCRMError
from database import Database
from bot.fsm import FSMContext
from main import build_dispatcher


class JournalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Database(str(Path(temp.name) / "test.db"))
        self.db.link_user(1, 5, "teacher", "79000000001", "Учитель")
        self.db.link_user(2, 10, "parent", "79000000002", "Ученик")
        await FSMContext(1).clear()
        self.bot = AsyncMock()
        self.bot.send_message.return_value = {}
        self.crm = AlfaCRMClient("https://example.invalid", "", "", "2")
        self.crm.branch_id = "2"
        self.raw = dict(id=7, branch_id=2, lesson_type_id=1, teacher_ids=[5], group_ids=[4],
                        subject_id=3, status=1, date="2026-12-05", time_from="2026-12-05 12:30:00",
                        time_to="13:30", details=[
                            dict(id=c+1, customer_id=c, branch_id=2, lesson_id=7, ctt_id=c+2,
                                 commission=20, is_attend=0) for c in (10, 20)])
        self.crm.get_lesson = AsyncMock(side_effect=lambda lid: self.crm._normalize_lesson(self.raw))
        self.crm._request = AsyncMock(side_effect=self.request)
        self.cache = Mock()
        self.cache.get_lesson.return_value = None
        self.cache.get_lessons.return_value = []
        self.cache.patch_lesson = AsyncMock()
        self.dp = build_dispatcher(self.bot, self.db, self.crm, self.cache, None)
        self.names = patch("bot.handlers.teacher.load_customer_map", AsyncMock(return_value={10:"А",20:"Б"}))
        self.names.start()
        self.addCleanup(self.names.stop)

    def request(self, method, endpoint, **kwargs):
        if endpoint.endswith("/reasons"):
            return {"items": [{"id": 8, "name": "Пропуск"}]}
        self.assertEqual(endpoint, "/v2api/2/lesson/teach")
        self.assertEqual(kwargs["params"], {"id": 7})
        body = kwargs["json"]
        self.assertEqual((body["lesson_date"], body["time_from"], body["time_to"]),
                         ("2026-12-05", "12:30:00", "13:30:00"))
        self.assertEqual([d["ctt_id"] for d in body["details"]], [12, 22])
        self.raw.update(body)
        return {"success": True}

    async def click(self, action, uid=1):
        await self.dp.feed_update({"update_type":"message_callback",
            "callback":{"user":{"user_id":uid}, "payload":action}, "message":{"body":{"mid":"card"}}})

    async def test_group_and_duplicate_click(self):
        await self.click("att:7:10")
        await self.click("conduct:7")
        self.crm._request.assert_not_called()
        await self.click("abs:7:20")
        await self.click("reason:7:20:8")
        await self.click("conduct:7")
        self.assertEqual(self.raw["status"], 3)
        self.assertEqual(self.raw["details"][0]["is_attend"], 1)
        self.assertEqual(self.raw["details"][1]["reason_id"], 8)
        self.assertEqual({}, self.db.attendance_draft(7))
        await self.click("conduct:7")
        self.assertEqual(2, self.crm._request.await_count)

    async def test_failed_verification_retains_draft(self):
        self.crm._request = AsyncMock(return_value={"success": True})
        for action in ("att:7:10", "att:7:20", "conduct:7"):
            await self.click(action)
        self.assertEqual(len(self.db.attendance_draft(7)), 2)
        self.assertIn("не подтвердила", self.bot.send_message.call_args.kwargs["text"])

    async def test_calendar_and_homework(self):
        await self.click("schedule:custom")
        await self.click("date:teacher:from:pick:2026-12-05")
        self.assertEqual((await FSMContext(1).get_data())["date_from"], "2026-12-05")
        await self.click("hw_all:7")
        await self.dp.feed_update({"update_type":"message_created","message":{
            "sender":{"user_id":1}, "body":{"text":"Разбор","mid":"clip",
                "attachments":[{"type":"video","payload":{"token":"movie"}}]}}})
        draft = (await FSMContext(1).get_data())["draft"]
        await self.click("hw_publish:" + draft)
        await self.click("menu:parent:homework", 2)
        sent = self.bot.send_message.await_args.kwargs
        self.assertIn("Разбор", sent["text"])
        self.assertEqual(sent["attachments"][0]["type"], "video")

    async def test_reasons_404_uses_branch_history_and_conducts(self):
        def fallback(method, endpoint, **kwargs):
            if endpoint.endswith("/reasons"):
                raise AlfaCRMError("HTML", status=404)
            if endpoint.endswith("/index"):
                return {"total_pages": 1, "items": [{"details": [
                    {"reason_id": 8, "is_attend": 0, "reason_name": "Пропуск"}]}]}
            return self.request(method, endpoint, **kwargs)
        self.crm._request.side_effect = fallback
        for action in ("att:7:10", "abs:7:20", "reason:7:20:8", "conduct:7"):
            await self.click(action)
        self.assertEqual(self.raw["status"], 3)
        self.assertEqual(self.raw["details"][1]["reason_id"], 8)
        self.assertEqual(self.crm._request.await_count, 3)

    async def test_missing_reasons_keeps_draft(self):
        self.crm._request.side_effect = [AlfaCRMError("HTML", status=404), {"items": []}]
        await self.click("att:7:10")
        await self.click("abs:7:20")
        self.assertIn("ALFACRM_ABSENCE_REASONS", self.bot.send_message.await_args.kwargs["text"])
        self.assertEqual(self.db.attendance_draft(7), {"10": (1, None)})

    async def test_configured_reasons_skip_missing_endpoint(self):
        with patch("settings.ALFACRM_ABSENCE_REASONS", '{"8":"Пропуск"}'):
            await self.click("abs:7:20")
            await self.click("reason:7:20:8")
        self.assertEqual(self.db.attendance_draft(7)["20"], (0, "8"))
        self.crm._request.assert_not_awaited()
