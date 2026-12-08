"""Best image of the week / month / year: ties, the yearly top 3, and the
live re-check against Discord before anything is crowned."""

import asyncio
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import discord

from controllers import scheduler as scheduler_module
from controllers.scheduler import SchedulerController, count_image_votes, message_image_url
from models.best_image_ranking import MAX_IMAGE_EMBEDS, best_image, build_podium, group_places, ordinal
from views.embeds import EmbedViews

BASE = datetime(2026, 3, 1, 12, 0)


def img(mid, up, down, author="a1", name=None, days=0):
    return {
        "message_id": str(mid),
        "channel_id": "100",
        "author_id": author,
        "author_name": name or f"user{author}",
        "image_url": f"https://cdn.example/{mid}.png",
        "jump_url": f"https://discord.com/channels/1/100/{mid}",
        "thumbs_up": up,
        "thumbs_down": down,
        "score": up - down,
        "created_at": BASE + timedelta(days=days),
    }


def ids(images):
    return [i["message_id"] for i in images]


class RankingTests(unittest.TestCase):
    def test_clear_winner(self):
        podium = build_podium([img(1, 5, 0), img(2, 9, 1), img(3, 3, 0)])
        self.assertEqual(ids(podium.winners), ["2"])
        self.assertFalse(podium.has_ties)

    def test_same_net_score_goes_to_fewer_downvotes(self):
        # 20-6 and 14-0 are both 14 net; the cleaner 14-0 wins outright.
        podium = build_podium([img(1, 20, 6), img(2, 14, 0)], size=3)
        self.assertEqual([p.place for p in podium.places], [1, 2])
        self.assertEqual(ids(podium.winners), ["2"])
        self.assertEqual(len(podium.tie_breaks), 1)
        self.assertEqual(podium.tie_breaks[0].score, 14)

    def test_full_tie_shares_the_place_instead_of_post_time(self):
        later, earlier = img(1, 14, 0, author="a", days=5), img(2, 14, 0, author="b", days=0)
        podium = build_podium([later, earlier])
        self.assertEqual(len(podium.places), 1)
        self.assertTrue(podium.places[0].shared)
        # Both are winners; the older is only listed first.
        self.assertEqual(ids(podium.winners), ["2", "1"])
        self.assertEqual(podium.winner_author_ids(), ["b", "a"])

    def test_three_way_tie_for_first(self):
        images = [img(1, 14, 0, "r"), img(2, 14, 0, "b"), img(3, 14, 0, "d"), img(4, 13, 0)]
        podium = build_podium(images, size=3)
        self.assertEqual([p.place for p in podium.places], [1])
        self.assertEqual(len(podium.winners), 3)

    def test_competition_ranking_skips_places_after_a_tie(self):
        images = [img(1, 10, 0), img(2, 10, 0), img(3, 8, 0), img(4, 7, 0)]
        podium = build_podium(images, size=3)
        self.assertEqual([p.place for p in podium.places], [1, 3])
        self.assertEqual(ids(podium.images()), ["1", "2", "3"])

    def test_tie_for_last_podium_spot_keeps_everyone(self):
        images = [img(1, 12, 0), img(2, 11, 0), img(3, 9, 0), img(4, 9, 0), img(5, 9, 0), img(6, 1, 0)]
        podium = build_podium(images, size=3)
        self.assertEqual([p.place for p in podium.places], [1, 2, 3])
        self.assertEqual(len(podium.places[2].images), 3)

    def test_same_author_twice_is_awarded_once(self):
        podium = build_podium([img(1, 14, 0, "u"), img(2, 14, 0, "u")])
        self.assertEqual(len(podium.winners), 2)
        self.assertEqual(podium.winner_author_ids(), ["u"])

    def test_zero_and_negative_never_win(self):
        self.assertTrue(build_podium([img(1, 0, 0), img(2, 1, 3)]).empty)
        podium = build_podium([img(1, 0, 0), img(2, 1, 0)], size=3)
        self.assertEqual(ids(podium.images()), ["2"])

    def test_off_podium_runner_up_on_same_score_is_explained(self):
        podium = build_podium([img(1, 14, 0), img(2, 16, 2)], size=1)
        self.assertEqual(ids(podium.winners), ["1"])
        self.assertEqual(len(podium.tie_breaks), 1)
        self.assertNotIn(podium.tie_breaks[0].lower, podium.places)

    def test_huge_tie_overflows_past_discords_embed_limit(self):
        podium = build_podium([img(i, 5, 0, author=str(i)) for i in range(15)])
        self.assertEqual(len(podium.winners), 15)
        self.assertEqual(len(podium.overflow), 15 - MAX_IMAGE_EMBEDS)

    def test_order_does_not_depend_on_input_order(self):
        images = [img(1, 14, 0, days=3), img(2, 14, 0, days=1), img(3, 14, 2), img(4, 9, 0)]
        first = [ids(p.images) for p in group_places(images)]
        second = [ids(p.images) for p in group_places(list(reversed(images)))]
        self.assertEqual(first, second)

    def test_best_image_helper_matches_the_podium(self):
        images = [img(1, 20, 6), img(2, 14, 0)]
        self.assertEqual(best_image(images)["message_id"], "2")
        self.assertIsNone(best_image([]))

    def test_ordinals(self):
        self.assertEqual([ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22, 101)],
                         ["1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd", "101st"])


def _embed_chars(embeds):
    return sum(len(e) for e in embeds)


class EmbedTests(unittest.TestCase):
    start, end = datetime(2026, 1, 1), datetime(2027, 1, 1)

    def test_single_winner_is_one_embed_with_the_picture(self):
        podium = build_podium([img(1, 9, 0)])
        embeds = EmbedViews.best_image_podium_embeds("week", podium, "art", self.start, self.end, 40)
        self.assertEqual(len(embeds), 1)
        self.assertEqual(embeds[0].image.url, "https://cdn.example/1.png")

    def test_year_top_three(self):
        podium = build_podium([img(1, 14, 0), img(2, 12, 0), img(3, 10, 1), img(4, 2, 0)], size=3)
        embeds = EmbedViews.best_image_podium_embeds("year", podium, "art", self.start, self.end, 3998)
        self.assertEqual(len(embeds), 4)
        self.assertIn("2026", embeds[0].title)
        for medal in ("🥇", "🥈", "🥉"):
            self.assertIn(medal, embeds[0].description)
        self.assertEqual([e.image.url for e in embeds[1:]],
                         [f"https://cdn.example/{i}.png" for i in (1, 2, 3)])
        self.assertIn("3,998", embeds[0].fields[-1].value)
        # The range end is exclusive, so the last day shown is 31 December.
        self.assertIn("December 31, 2026", embeds[0].fields[-1].value)

    def test_shared_first_place_says_so(self):
        # 16-2 is also 14 net, but with downvotes, so it drops to 3rd.
        podium = build_podium([img(1, 14, 0, "a"), img(2, 14, 0, "b"), img(3, 16, 2, "c")], size=3)
        self.assertEqual([p.place for p in podium.places], [1, 3])
        embeds = EmbedViews.best_image_podium_embeds("year", podium, "art", self.start, self.end, 10)
        self.assertIn("shared", embeds[0].description)
        settled = next(f.value for f in embeds[0].fields if "tie" in f.name.lower())
        self.assertIn("fewer 👎", settled)
        self.assertIn("shared", settled)
        self.assertTrue(all("(shared)" in e.title for e in embeds[1:3]))

    def test_tie_with_one_winner_shown_explains_the_runner_up(self):
        podium = build_podium([img(1, 14, 0), img(2, 16, 2)])
        embeds = EmbedViews.best_image_podium_embeds("month", podium, "art", datetime(2026, 11, 1), datetime(2026, 12, 1), 50)
        self.assertEqual(len(embeds), 1)
        self.assertTrue(any("Tie" in f.name for f in embeds[0].fields))
        self.assertIn("November 2026", embeds[0].title)

    def test_huge_tie_stays_inside_discord_limits(self):
        images = [img(i, 5, 0, author=str(i), name="n" * 32) for i in range(40)]
        podium = build_podium(images, size=3)
        embeds = EmbedViews.best_image_podium_embeds("year", podium, "art", self.start, self.end, 40)
        self.assertLessEqual(len(embeds), 10)
        self.assertLess(_embed_chars(embeds), 6000)

    def test_names_with_markdown_are_escaped(self):
        podium = build_podium([img(1, 5, 0, name="*star*"), img(2, 5, 0, author="b", name="__x__")])
        embeds = EmbedViews.best_image_podium_embeds("week", podium, "art", self.start, self.end, 2)
        self.assertIn("\\*star\\*", embeds[0].description)

    def test_no_votes_reason(self):
        self.assertIn("none finished", EmbedViews.no_winner_embed("year", reason="no_votes").description)
        self.assertIn("No images were posted", EmbedViews.no_winner_embed("year").description)


def _reaction(emoji, count, me=False, users=()):
    async def iterate():
        for u in users:
            yield u
    return SimpleNamespace(emoji=emoji, count=count, me=me, users=lambda: iterate())


def _message(mid, up, down, author_name="fresh", url=None):
    attachment = SimpleNamespace(content_type="image/png", filename="a.png",
                                 url=url or f"https://cdn.example/{mid}-fresh.png")
    return SimpleNamespace(
        id=int(mid),
        reactions=[_reaction("👍", up + 1, me=True), _reaction("👎", down + 1, me=True)],
        author=SimpleNamespace(display_name=author_name, display_avatar=SimpleNamespace(url="https://cdn.example/av.png")),
        jump_url=f"https://discord.com/channels/1/100/{mid}",
        attachments=[attachment],
        embeds=[],
    )


def _not_found():
    return discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")


class VoteHelperTests(unittest.TestCase):
    def test_bot_reaction_is_not_a_vote(self):
        message = SimpleNamespace(reactions=[
            _reaction("👍", 6, me=True),
            _reaction("👎", 3, users=[SimpleNamespace(bot=False), SimpleNamespace(bot=True)]),
            _reaction("🔥", 9),
        ])
        self.assertEqual(asyncio.run(count_image_votes(message)), (5, 2))

    def test_image_url_prefers_attachment_then_embed(self):
        self.assertEqual(message_image_url(_message(1, 0, 0, url="https://x/a.png")), "https://x/a.png")
        embed_only = SimpleNamespace(attachments=[], embeds=[SimpleNamespace(image=SimpleNamespace(url="https://x/e.png"), thumbnail=None)])
        self.assertEqual(message_image_url(embed_only), "https://x/e.png")


class PostingTests(unittest.TestCase):
    """The full per-channel flow with Discord and Mongo stubbed out."""

    def _setup(self, stored, live):
        channel = MagicMock()
        channel.id = 100
        channel.name = "art"
        channel.send = AsyncMock()

        async def fetch_message(mid):
            if mid not in live:
                raise _not_found()
            return live[mid]
        channel.fetch_message = fetch_message

        lm = MagicMock()
        lm.get_best_image_candidates = AsyncMock(return_value=(stored, 1000))
        lm.update_image_message_score = AsyncMock()

        quest_manager = MagicMock()
        quest_manager.award_competition_achievement = AsyncMock(return_value=None)
        bot = SimpleNamespace(events_controller=SimpleNamespace(quest_manager=quest_manager))

        controller = SchedulerController.__new__(SchedulerController)
        controller.bot = bot
        return controller, channel, lm, quest_manager

    def _run(self, controller, channel, lm, period="year"):
        asyncio.run(controller._post_best_image_in_channel(
            channel, lm, period, datetime(2026, 1, 1), datetime(2027, 1, 1)))
        return channel.send.await_args.kwargs

    def test_deleted_winner_is_skipped_and_live_votes_decide(self):
        stored = [img(1, 14, 0, "11"), img(2, 14, 0, "22"), img(3, 14, 0, "33"), img(4, 13, 0, "44")]
        # 1 was deleted; 3 picked up a downvote while the bot was offline.
        live = {2: _message(2, 14, 0), 3: _message(3, 14, 1), 4: _message(4, 13, 0)}
        controller, channel, lm, qm = self._setup(stored, live)

        sent = self._run(controller, channel, lm)

        embeds = sent["embeds"]
        # Header, then 1st: 2 (14 net). 3 and 4 are both on 13 net now, and 4
        # has no 👎, so 4 is 2nd and 3 is 3rd.
        self.assertEqual(len(embeds), 4)
        self.assertEqual([e.url.rsplit("/", 1)[-1] for e in embeds[1:]], ["2", "4", "3"])
        self.assertEqual(embeds[1].image.url, "https://cdn.example/2-fresh.png")
        self.assertTrue(embeds[1].title.startswith("🥇"))
        self.assertTrue(embeds[2].title.startswith("🥈"))
        self.assertTrue(embeds[3].title.startswith("🥉"))
        self.assertIsInstance(sent["allowed_mentions"], discord.AllowedMentions)
        lm.update_image_message_score.assert_awaited_once_with("3", 14, 1)
        qm.award_competition_achievement.assert_awaited_once()
        self.assertEqual(qm.award_competition_achievement.await_args.kwargs["user_id"], 22)

    def test_every_co_winner_gets_the_achievement_once(self):
        stored = [img(1, 14, 0, "11"), img(2, 14, 0, "22"), img(3, 14, 0, "22")]
        live = {i: _message(i, 14, 0) for i in (1, 2, 3)}
        controller, channel, lm, qm = self._setup(stored, live)

        self._run(controller, channel, lm, period="month")

        awarded = sorted(c.kwargs["user_id"] for c in qm.award_competition_achievement.await_args_list)
        self.assertEqual(awarded, [11, 22])
        self.assertTrue(all(c.kwargs["competition_type"] == "month" for c in qm.award_competition_achievement.await_args_list))

    def test_discord_errors_fall_back_to_stored_data(self):
        stored = [img(1, 9, 0)]
        controller, channel, lm, qm = self._setup(stored, {})

        async def boom(mid):
            raise discord.HTTPException(SimpleNamespace(status=500, reason="err"), "down")
        channel.fetch_message = boom

        sent = self._run(controller, channel, lm, period="week")
        self.assertEqual(sent["embeds"][0].image.url, "https://cdn.example/1.png")

    def test_only_unvoted_images_posts_no_winner(self):
        controller, channel, lm, qm = self._setup([img(1, 0, 0)], {1: _message(1, 0, 0)})
        asyncio.run(controller._post_best_image_in_channel(
            channel, lm, "week", datetime(2026, 1, 1), datetime(2026, 1, 8)))
        embed = channel.send.await_args.kwargs["embed"]
        self.assertIn("none finished", embed.description)
        qm.award_competition_achievement.assert_not_awaited()

    def test_one_channel_failing_does_not_stop_the_other(self):
        controller = SchedulerController.__new__(SchedulerController)
        good, bad = MagicMock(spec=discord.TextChannel), MagicMock(spec=discord.TextChannel)
        good.name, bad.name = "good", "bad"
        guild = SimpleNamespace(get_channel=lambda cid: {1: bad, 2: good}[cid])
        controller.bot = SimpleNamespace(get_guild=lambda _: guild, leaderboard_manager=MagicMock())
        calls = []

        async def per_channel(channel, *args):
            calls.append(channel.name)
            if channel is bad:
                raise RuntimeError("boom")
        controller._post_best_image_in_channel = per_channel

        with patch.object(scheduler_module.Config, "IMAGE_REACTION_CHANNELS", [1, 2]):
            asyncio.run(controller._post_best_image("year", datetime(2026, 1, 1), datetime(2027, 1, 1)))
        self.assertEqual(calls, ["bad", "good"])


if __name__ == "__main__":
    unittest.main()
