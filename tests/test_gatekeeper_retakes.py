import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from cogs import gatekeeper
from cogs.gatekeeper import (
    ADD_PASSED_QUIZ,
    ADD_QUIZ_ATTEMPT,
    ADD_USER_THREAD,
    CREATE_PASSED_QUIZZES_TABLE,
    CREATE_QUIZ_ATTEMPTS_TABLE,
    CREATE_USER_THREADS_TABLE,
    GET_LAST_QUIZ_ATTEMPT,
    GET_PASSED_QUIZZES,
    KOTOBA_BOT_ID,
    LevelUp,
    find_rank_by_name,
    gatekeeper_settings,
)


class GatekeeperRetakeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = datetime(2026, 10, 19, 12, tzinfo=timezone.utc)
        clock = patch.object(gatekeeper, "utcnow", return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)

        async def run(query, params=()):
            params = tuple(
                value.isoformat() if isinstance(value, datetime) else value
                for value in params
            )
            self.db.execute(query, params)
            self.db.commit()

        async def get(query, params=()):
            return self.db.execute(query, params).fetchall()

        async def get_one(query, params=()):
            return self.db.execute(query, params).fetchone()

        self.bot = SimpleNamespace(
            user=SimpleNamespace(id=999),
            RUN=AsyncMock(side_effect=run),
            GET=AsyncMock(side_effect=get),
            GET_ONE=AsyncMock(side_effect=get_one),
        )
        for query in (
            CREATE_PASSED_QUIZZES_TABLE,
            CREATE_QUIZ_ATTEMPTS_TABLE,
            CREATE_USER_THREADS_TABLE,
        ):
            await self.bot.RUN(query)
        self.cog = LevelUp(self.bot)
        self.guild_id = 617136488840429598
        self.rank_structure = gatekeeper_settings["rank_structure"][self.guild_id]
        self.roles = {
            rank["rank_to_get"]: SimpleNamespace(
                id=rank["rank_to_get"],
                name=rank["name"],
                mention=f"<@&{rank['rank_to_get']}>",
                position=index,
            )
            for index, rank in enumerate(self.rank_structure)
            if rank["rank_to_get"]
        }
        self.announcements = SimpleNamespace(send=AsyncMock())
        self.guild = SimpleNamespace(
            id=self.guild_id,
            get_role=self.roles.get,
            get_channel=lambda channel_id: self.announcements,
        )
        self.member = SimpleNamespace(
            id=100,
            mention="<@100>",
            guild=self.guild,
            bot=False,
            roles=[],
            send=AsyncMock(),
            timeout=AsyncMock(),
        )
        self.guild.get_member = lambda user_id: (
            self.member if user_id == self.member.id else None
        )

        async def remove_roles(*roles):
            self.member.roles = [
                role for role in self.member.roles if role not in roles
            ]

        async def add_roles(*roles):
            self.member.roles.extend(
                role for role in roles if role not in self.member.roles
            )

        self.member.remove_roles = AsyncMock(side_effect=remove_roles)
        self.member.add_roles = AsyncMock(side_effect=add_roles)
        self.set_rank("Eternal Idol")
        self.channel = SimpleNamespace(id=50, send=AsyncMock())
        self.message = SimpleNamespace(
            author=SimpleNamespace(id=KOTOBA_BOT_ID, bot=True),
            guild=self.guild,
            content="",
            channel=self.channel,
            embeds=[
                SimpleNamespace(
                    title="Quiz Ended",
                    fields=[
                        SimpleNamespace(
                            value="https://kotobaweb.com/game_reports/abc123"
                        )
                    ],
                )
            ],
        )
        await self.bot.RUN(ADD_USER_THREAD, (self.member.id, self.channel.id))

    def rank(self, name):
        return find_rank_by_name(self.rank_structure, name)

    def set_rank(self, name):
        self.member.roles = [self.roles[self.rank(name)["rank_to_get"]]]

    async def record_pass(self, name):
        await self.bot.RUN(ADD_PASSED_QUIZ, (self.guild_id, self.member.id, name))

    async def finish_quiz(self, name="Immortal Idol", *, passed=True):
        rank = self.rank(name)
        result = {
            "participants": [{"discordUser": {"id": str(self.member.id)}}],
            "decks": [{"shortName": deck, "mc": False} for deck in rank["decks"]],
            "isLoaded": False,
            "settings": {
                "shuffle": True,
                "fontColor": rank["foreground"],
                "effect": rank["effect"],
                "scoreLimit": rank["score_limit"],
                "answerTimeLimitInMs": rank["time_limit"],
                "font": rank["font"],
                "fontSize": rank["font_size"],
            },
            "questions": [{}] * rank["score_limit"],
            "scores": [
                {"score": rank["score_limit"] if passed else rank["score_limit"] - 1}
            ],
        }
        with patch.object(
            gatekeeper, "extract_quiz_result_from_id", AsyncMock(return_value=result)
        ):
            await self.cog.level_up_routine(self.message)

    async def test_demoted_previous_passer_fails_and_gets_dm_cooldown_and_command_timeout(
        self,
    ):
        await self.record_pass("Immortal Idol")
        await self.finish_quiz(passed=False)
        attempt = await self.bot.GET_ONE(
            GET_LAST_QUIZ_ATTEMPT, (self.guild_id, self.member.id, "Immortal Idol")
        )
        self.assertIsNotNone(attempt)
        self.assertIn("unsuccessful", self.member.send.await_args.args[0])
        self.assertIn("Immortal Idol", self.member.send.await_args.args[0])
        self.assertEqual(
            (await self.cog.is_on_cooldown_create(self.member, "Immortal Idol", True))[
                0
            ],
            True,
        )
        command = SimpleNamespace(
            author=self.member,
            guild=self.guild,
            channel=self.channel,
            content=self.rank("Immortal Idol")["command"],
        )
        self.assertFalse(await self.cog.is_command_input_valid(command))
        self.member.timeout.assert_awaited_once_with(
            self.now + timedelta(minutes=2), reason="Quiz on cooldown."
        )
        self.announcements.send.assert_not_awaited()

    async def test_successful_retake_restores_role_and_dms_without_public_announcement(
        self,
    ):
        await self.record_pass("Immortal Idol")
        await self.finish_quiz()
        self.assertEqual(
            self.member.roles, [self.roles[self.rank("Immortal Idol")["rank_to_get"]]]
        )
        self.member.send.assert_awaited_once_with(
            "Congratulations! You passed the Immortal Idol quiz!"
        )
        self.announcements.send.assert_not_awaited()
        self.assertEqual(
            await self.bot.GET(GET_PASSED_QUIZZES, (self.guild_id, self.member.id)),
            [("Immortal Idol",)],
        )

    async def test_previous_pass_does_not_bypass_prerequisite_role(self):
        await self.record_pass("Immortal Idol")
        self.member.roles = []
        await self.finish_quiz()
        self.assertIn("You need the", self.channel.send.await_args.args[0])
        self.member.add_roles.assert_not_awaited()
        self.member.send.assert_not_awaited()

    async def test_first_pass_still_announces_and_dms(self):
        await self.finish_quiz()
        self.announcements.send.assert_awaited_once_with(
            "<@100> has passed the Immortal Idol quiz!"
        )
        self.member.send.assert_awaited_once()

    async def test_kotoba_result_checks_participants_cooldown_not_bot_account(self):
        await self.bot.RUN(
            ADD_QUIZ_ATTEMPT, (self.guild_id, self.member.id, "Immortal Idol", self.now)
        )
        for passed in (True, False):
            with self.subTest(passed=passed):
                await self.finish_quiz(passed=passed)
        self.member.add_roles.assert_not_awaited()
        self.member.send.assert_not_awaited()
        self.announcements.send.assert_not_awaited()
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM quiz_attempts").fetchone()[0], 1
        )

    async def test_repeated_component_pass_suppresses_only_announcement(self):
        self.set_rank("Student")
        await self.record_pass("Prima Idol Vocab")
        await self.finish_quiz("Prima Idol Vocab")
        self.member.send.assert_awaited_once_with(
            "Congratulations! You passed the Prima Idol Vocab quiz!"
        )
        self.announcements.send.assert_not_awaited()

    async def test_failed_component_retake_still_registers_attempt_and_dms(self):
        self.set_rank("Student")
        await self.record_pass("Prima Idol Vocab")
        await self.finish_quiz("Prima Idol Vocab", passed=False)
        self.assertIsNotNone(
            await self.bot.GET_ONE(
                GET_LAST_QUIZ_ATTEMPT,
                (self.guild_id, self.member.id, "Prima Idol Vocab"),
            )
        )
        self.member.send.assert_awaited_once()
        self.assertIn("unsuccessful", self.member.send.await_args.args[0])

    async def test_historical_combination_rank_is_restored_without_reannouncement(self):
        self.set_rank("Student")
        for name in ("GN2", "Prima Idol Vocab", "Prima Idol"):
            await self.record_pass(name)
        await self.finish_quiz("Prima Idol Vocab")
        self.member.add_roles.assert_awaited_once_with(
            self.roles[self.rank("Prima Idol")["rank_to_get"]]
        )
        self.member.send.assert_awaited_once()
        self.announcements.send.assert_not_awaited()

    async def test_new_combination_rank_still_announces_when_component_was_passed_before(
        self,
    ):
        self.set_rank("Student")
        for name in ("GN2", "Prima Idol Vocab"):
            await self.record_pass(name)
        await self.finish_quiz("Prima Idol Vocab")
        self.member.add_roles.assert_awaited_once_with(
            self.roles[self.rank("Prima Idol")["rank_to_get"]]
        )
        self.announcements.send.assert_awaited_once_with("<@100> is now a Prima Idol!")
        self.member.send.assert_awaited_once()

    async def test_current_role_holders_still_ignore_unneeded_retakes(self):
        for name in ("Immortal Idol", "Mythic Idol"):
            with self.subTest(rank=name):
                self.set_rank(name)
                await self.finish_quiz(passed=False)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM quiz_attempts").fetchone()[0], 0
        )
        self.member.send.assert_not_awaited()
        self.member.add_roles.assert_not_awaited()
        self.announcements.send.assert_not_awaited()

    async def test_first_component_pass_still_announces(self):
        self.set_rank("Student")
        await self.finish_quiz("Prima Idol Vocab")
        self.announcements.send.assert_awaited_once_with(
            "<@100> has passed the Prima Idol Vocab quiz!"
        )
        self.member.send.assert_awaited_once()

    async def test_component_pass_for_higher_rank_announces_for_lower_combination_holder(
        self,
    ):
        self.set_rank("Prima Idol")
        await self.finish_quiz("Divine Idol Vocab")
        self.announcements.send.assert_awaited_once_with(
            "<@100> has passed the Divine Idol Vocab quiz!"
        )

    async def test_completing_higher_combination_rank_from_lower_one_announces(self):
        self.set_rank("Prima Idol")
        await self.record_pass("GN1")
        await self.finish_quiz("Divine Idol Vocab")
        self.assertEqual(
            [call.args[0] for call in self.announcements.send.await_args_list],
            [
                "<@100> is now a Divine Idol!",
                "<@100> has passed the Divine Idol Vocab quiz!",
            ],
        )
        self.assertIn(
            self.roles[self.rank("Divine Idol")["rank_to_get"]], self.member.roles
        )

    async def test_component_pass_below_current_combination_rank_stays_quiet(self):
        self.set_rank("Divine Idol")
        await self.finish_quiz("GN2")
        self.announcements.send.assert_not_awaited()

    async def test_failed_attempt_keeps_cooldown_if_user_has_dms_disabled(self):
        await self.record_pass("Immortal Idol")
        self.member.send.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "Cannot send messages"
        )
        await self.finish_quiz(passed=False)
        self.assertIsNotNone(
            await self.bot.GET_ONE(
                GET_LAST_QUIZ_ATTEMPT, (self.guild_id, self.member.id, "Immortal Idol")
            )
        )
        self.assertTrue(
            (await self.cog.is_on_cooldown_create(self.member, "Immortal Idol", True))[
                0
            ]
        )

    async def test_no_timeout_quizzes_keep_their_existing_failure_policy(self):
        await self.record_pass("Immortal Idol")
        rank = dict(self.rank("Immortal Idol"), no_timeout=True)
        settings = {"rank_structure": {self.guild_id: [rank]}}
        with patch.object(gatekeeper, "gatekeeper_settings", settings):
            await self.finish_quiz(passed=False)
        self.assertIsNone(
            await self.bot.GET_ONE(
                GET_LAST_QUIZ_ATTEMPT, (self.guild_id, self.member.id, "Immortal Idol")
            )
        )
        self.member.send.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
