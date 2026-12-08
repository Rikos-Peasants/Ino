import discord
from discord.ext import commands, tasks
import asyncio
import logging
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Optional, Tuple, List, Union, Any
from config import Config
from models.notification_preferences import should_dm
from views.embeds import EmbedViews

_JUST_AFTER_MIDNIGHT = dtime(hour=0, minute=1, tzinfo=timezone.utc)


def _utcnow_naive() -> datetime:
    """Naive UTC, to compare against the naive UTC datetimes pymongo returns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

logger = logging.getLogger(__name__)

_IMAGE_EXTENSIONS = ('.png', '.jpg', '.jpeg', '.gif', '.webp')


async def count_image_votes(message: discord.Message) -> Tuple[int, int]:
    """Human 👍 and 👎 on a message, counted the same way as the live
    reaction handler: the reaction count minus one if a bot is among them."""
    counts = {'👍': 0, '👎': 0}
    for reaction in message.reactions:
        emoji = str(reaction.emoji)
        if emoji not in counts:
            continue
        count = reaction.count
        if reaction.me:
            count -= 1
        else:
            async for user in reaction.users():
                if user.bot:
                    count -= 1
                    break
        counts[emoji] = max(0, count)
    return counts['👍'], counts['👎']


def message_image_url(message: discord.Message) -> Optional[str]:
    """The current URL of a message's image (attachment first, then embed)."""
    for attachment in message.attachments:
        content_type = getattr(attachment, "content_type", None) or ""
        if content_type.startswith("image/") or attachment.filename.lower().endswith(_IMAGE_EXTENSIONS):
            return attachment.url
    for embed in message.embeds:
        if embed.image and embed.image.url:
            return embed.image.url
        if embed.thumbnail and embed.thumbnail.url:
            return embed.thumbnail.url
    return None

class SchedulerController:
    """Controller for handling scheduled tasks like best image posts"""
    
    def __init__(self, bot: commands.Bot):
        self.bot = bot
    
    def start_tasks(self):
        """Start all scheduled tasks"""
        logger.info("Starting scheduled tasks...")
        
        # Start all tasks (only if not already running)
        if not self.weekly_best_image.is_running():
            self.weekly_best_image.start()
        
        if not self.monthly_best_image.is_running():
            self.monthly_best_image.start()
        
        if not self.yearly_best_image.is_running():
            self.yearly_best_image.start()
        
        if not self.check_expired_events.is_running():
            self.check_expired_events.start()
        
        if not self.check_streaks.is_running():
            self.check_streaks.start()
        
        if not self.check_youtube_videos.is_running():
            self.check_youtube_videos.start()
            
        if not self.check_twitch_streams.is_running():
            self.check_twitch_streams.start()

        if not self.store_youtube_subscriber_count.is_running():
            self.store_youtube_subscriber_count.start()
        
        if not self.check_historical_reactions.is_running():
            self.check_historical_reactions.start()
        
        # if not self.check_art_challenges.is_running():
        #     self.check_art_challenges.start()
        
        if not self.check_duel_challenges.is_running():
            self.check_duel_challenges.start()
        
        if not self.check_custom_roles.is_running():
            self.check_custom_roles.start()
        
        if not self.check_debuffs.is_running():
            self.check_debuffs.start()
    
    def stop_tasks(self):
        """Stop all scheduled tasks"""
        logger.info("Stopping scheduled tasks...")
        
        # Stop all tasks
        if self.weekly_best_image.is_running():
            self.weekly_best_image.cancel()
        
        if self.monthly_best_image.is_running():
            self.monthly_best_image.cancel()
        
        if self.yearly_best_image.is_running():
            self.yearly_best_image.cancel()
        
        if self.check_expired_events.is_running():
            self.check_expired_events.cancel()
        
        if self.check_streaks.is_running():
            self.check_streaks.cancel()
        
        if self.check_youtube_videos.is_running():
            self.check_youtube_videos.cancel()
            
        if self.check_twitch_streams.is_running():
            self.check_twitch_streams.cancel()

        if self.store_youtube_subscriber_count.is_running():
            self.store_youtube_subscriber_count.cancel()
        
        if self.check_historical_reactions.is_running():
            self.check_historical_reactions.cancel()
        
        # if self.check_art_challenges.is_running():
        #     self.check_art_challenges.cancel()
        
        if self.check_duel_challenges.is_running():
            self.check_duel_challenges.cancel()
        
        if self.check_custom_roles.is_running():
            self.check_custom_roles.cancel()
        
        if self.check_debuffs.is_running():
            self.check_debuffs.cancel()
    
    # A plain 24h loop ticks at whatever hour the bot happened to start, so the
    # midnight checks below almost never passed. Pin the runs to just after
    # midnight UTC instead.
    @tasks.loop(time=_JUST_AFTER_MIDNIGHT)
    async def weekly_best_image(self):
        """Post the best image of the week every Sunday"""
        try:
            now = _utcnow_naive()
            logger.debug(f"Weekly best image task check: {now.strftime('%A %Y-%m-%d %H:%M')} (weekday: {now.weekday()}, hour: {now.hour})")
            
            # Check if it's Sunday (weekday 6) AND it's around midnight to avoid running multiple times
            if now.weekday() == 6 and now.hour == 0:  # Sunday at midnight
                logger.info("✅ Starting weekly best image selection...")
                
                # The seven full days before today: last Sunday through yesterday
                end_date = now.replace(hour=0, minute=0, second=0, microsecond=0)  # Start of today (Sunday)
                start_date = end_date - timedelta(days=7)  # Last Sunday; the query's end is exclusive
                
                logger.info(f"Looking for best images from {start_date.strftime('%Y-%m-%d')} to {end_date.strftime('%Y-%m-%d')}")
                
                await self._post_best_image("week", start_date, end_date)
            else:
                logger.debug(f"⏭️ Skipping weekly best image - not Sunday at midnight (current: {now.strftime('%A %H:%M')})")
                
        except Exception as e:
            logger.error(f"Error in weekly best image task: {e}")
    
    @tasks.loop(time=_JUST_AFTER_MIDNIGHT)
    async def monthly_best_image(self):
        """Post the best image of the month on the first day of each month"""
        try:
            now = _utcnow_naive()
            # Check if it's the first day of the month AND it's around midnight
            if now.day == 1 and now.hour == 0:
                logger.info("Starting monthly best image selection...")
                
                # Get the date range for the PREVIOUS complete month
                end_date = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)  # Start of current month
                
                # Go back to the first day of last month
                if now.month == 1:
                    start_date = now.replace(year=now.year-1, month=12, day=1, hour=0, minute=0, second=0, microsecond=0)
                else:
                    start_date = now.replace(month=now.month-1, day=1, hour=0, minute=0, second=0, microsecond=0)
                
                logger.info(f"Looking for best images from {start_date.strftime('%Y-%m-%d')} to {end_date.strftime('%Y-%m-%d')}")
                
                await self._post_best_image("month", start_date, end_date)
                
        except Exception as e:
            logger.error(f"Error in monthly best image task: {e}")
    
    @tasks.loop(time=_JUST_AFTER_MIDNIGHT)
    async def yearly_best_image(self):
        """Post the best image of the year on the first day of January"""
        try:
            now = _utcnow_naive()
            # Check if it's the first day of January AND it's around midnight
            if now.month == 1 and now.day == 1 and now.hour == 0:
                logger.info("Starting yearly best image selection...")
                
                # Get the date range for the PREVIOUS complete year
                end_date = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)  # Start of current year
                start_date = now.replace(year=now.year-1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)  # Start of previous year
                
                logger.info(f"Looking for best images from {start_date.strftime('%Y-%m-%d')} to {end_date.strftime('%Y-%m-%d')}")
                
                await self._post_best_image("year", start_date, end_date)
                
        except Exception as e:
            logger.error(f"Error in yearly best image task: {e}")
    
    async def _post_best_image(self, period: str, start_date: datetime, end_date: datetime):
        """Find and post the best image(s) for the period in each image channel.

        Week and month crown a winner; the year gets a top-3 podium (see
        ``Config.BEST_IMAGE_PODIUM_SIZE``). Ties are settled by
        ``models.best_image_ranking``: net score, then fewer 👎, and anything
        still level shares the place. Each channel is handled on its own, so
        one failing channel never stops the other from getting its post.
        """
        guild = self.bot.get_guild(Config.GUILD_ID)
        if not guild:
            logger.error(f"Could not find guild {Config.GUILD_ID}")
            return

        leaderboard_manager = getattr(self.bot, 'leaderboard_manager', None)
        if not leaderboard_manager or not hasattr(leaderboard_manager, 'get_best_image_candidates'):
            logger.error("Leaderboard manager not available")
            return

        logger.info(f"Finding best {period} image from {start_date.strftime('%Y-%m-%d %H:%M')} to {end_date.strftime('%Y-%m-%d %H:%M')}")

        for channel_id in Config.IMAGE_REACTION_CHANNELS:
            channel = guild.get_channel(channel_id)
            if not channel:
                logger.warning(f"Could not find channel {channel_id}")
                continue
            if not isinstance(channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel, discord.StageChannel)):
                logger.warning(f"Channel {channel_id} is not a messageable channel")
                continue
            try:
                await self._post_best_image_in_channel(channel, leaderboard_manager, period, start_date, end_date)
            except Exception as e:
                logger.error(f"Error posting {period}ly best image in #{channel.name}: {e}", exc_info=True)

    async def _post_best_image_in_channel(self, channel, leaderboard_manager, period: str,
                                          start_date: datetime, end_date: datetime):
        podium, total = await self._build_best_image_podium(channel, leaderboard_manager, period, start_date, end_date)

        if podium.empty:
            reason = "no_images" if total == 0 else "no_votes"
            logger.info(f"No {period}ly winner in #{channel.name} ({reason}, {total} images)")
            embed = EmbedViews.no_winner_embed(period, reason=reason)
            embed.add_field(name="📍 Channel", value=f"#{channel.name}", inline=False)
            embed.add_field(
                name="🔍 Search Period",
                value=f"From {start_date.strftime('%B %d, %Y')} to {end_date.strftime('%B %d, %Y')}",
                inline=False,
            )
            await channel.send(embed=embed)
            return

        embeds = EmbedViews.best_image_podium_embeds(
            period, podium, channel.name, start_date, end_date, total
        )
        await channel.send(embeds=embeds, allowed_mentions=discord.AllowedMentions.none())

        summary = "; ".join(
            f"{p.place}: " + ", ".join(f"{img.get('author_name')} ({img.get('score')})" for img in p.images)
            for p in podium.places
        )
        logger.info(f"Posted {period}ly best image in #{channel.name}: {summary}")

        await self._award_best_image_winners(podium, period)

    async def _build_best_image_podium(self, channel, leaderboard_manager, period: str,
                                       start_date: datetime, end_date: datetime):
        """Rank the period's images, after re-checking the contenders against
        Discord. Returns ``(podium, total_images_in_period)``."""
        from models.best_image_ranking import build_podium

        candidates, total = await leaderboard_manager.get_best_image_candidates(
            channel_id=str(channel.id), start_date=start_date, end_date=end_date
        )
        if not candidates:
            return build_podium([]), total

        refreshed = await self._refresh_best_image_candidates(channel, leaderboard_manager, candidates)
        podium = build_podium(
            refreshed,
            size=Config.BEST_IMAGE_PODIUM_SIZE.get(period, 1),
            min_score=Config.BEST_IMAGE_MIN_SCORE,
        )
        return podium, total

    async def _refresh_best_image_candidates(self, channel, leaderboard_manager, candidates: List[dict]) -> List[dict]:
        """Re-read each contender from Discord before it can win.

        * Live 👍/👎 counts, in case votes changed while the bot was offline
          (the stored score is corrected too).
        * A fresh image link: Discord attachment links expire, so a picture
          from January would otherwise show as broken in a yearly post.
        * Deleted posts are dropped instead of being crowned.
        If Discord can't be reached for a message, the stored data is used.
        """
        semaphore = asyncio.Semaphore(5)

        async def refresh(doc: dict) -> Optional[dict]:
            async with semaphore:
                return await self._refresh_best_image_candidate(channel, leaderboard_manager, doc)

        results = await asyncio.gather(*(refresh(doc) for doc in candidates))
        return [doc for doc in results if doc is not None]

    async def _refresh_best_image_candidate(self, channel, leaderboard_manager, doc: dict) -> Optional[dict]:
        try:
            message = await channel.fetch_message(int(doc["message_id"]))
        except discord.NotFound:
            logger.info(f"Best image candidate {doc.get('message_id')} was deleted; skipping it")
            return None
        except (discord.Forbidden, discord.HTTPException, ValueError, KeyError) as e:
            logger.warning(f"Could not re-check best image candidate {doc.get('message_id')}: {e}")
            return doc

        fresh = dict(doc)
        try:
            thumbs_up, thumbs_down = await count_image_votes(message)
        except discord.HTTPException as e:
            logger.warning(f"Could not recount votes on {doc.get('message_id')}: {e}")
            thumbs_up, thumbs_down = int(doc.get("thumbs_up") or 0), int(doc.get("thumbs_down") or 0)

        fresh.update(
            thumbs_up=thumbs_up,
            thumbs_down=thumbs_down,
            score=thumbs_up - thumbs_down,
            author_name=message.author.display_name,
            jump_url=message.jump_url,
        )
        avatar = getattr(message.author, "display_avatar", None)
        if avatar is not None:
            fresh["author_avatar_url"] = str(avatar.url)
        image_url = message_image_url(message)
        if image_url:
            fresh["image_url"] = image_url

        if (thumbs_up, thumbs_down) != (int(doc.get("thumbs_up") or 0), int(doc.get("thumbs_down") or 0)):
            logger.info(
                f"Best image candidate {doc.get('message_id')} had a stale score "
                f"({doc.get('thumbs_up')}/{doc.get('thumbs_down')} -> {thumbs_up}/{thumbs_down}); corrected"
            )
            try:
                await leaderboard_manager.update_image_message_score(str(doc["message_id"]), thumbs_up, thumbs_down)
            except Exception as e:
                logger.warning(f"Could not save corrected score for {doc.get('message_id')}: {e}")
        return fresh

    async def _award_best_image_winners(self, podium, period: str):
        """Give the winner achievement to every author sharing 1st place
        (once each, even with several winning images)."""
        events_controller = getattr(self.bot, 'events_controller', None)
        quest_manager = getattr(events_controller, 'quest_manager', None) if events_controller else None
        if not quest_manager:
            return

        names = {str(img.get("author_id")): img.get("author_name") for img in podium.winners}
        for author_id in podium.winner_author_ids():
            try:
                achievement = await quest_manager.award_competition_achievement(
                    user_id=int(author_id),
                    user_name=names.get(author_id) or "Unknown",
                    competition_type=period,
                )
            except Exception as e:
                logger.error(f"Error awarding {period} achievement to {author_id}: {e}")
                continue
            if achievement and await should_dm(self.bot, int(author_id), "achievements"):
                try:
                    author = await self.bot.fetch_user(int(author_id))
                    await author.send(embed=EmbedViews.achievement_earned_embed(achievement))
                except discord.Forbidden:
                    pass
                except Exception as e:
                    logger.error(f"Error sending achievement DM: {e}")

    @weekly_best_image.before_loop
    async def before_weekly_task(self):
        """Wait until the bot is ready before starting weekly task"""
        await self.bot.wait_until_ready()
    
    @monthly_best_image.before_loop
    async def before_monthly_task(self):
        """Wait until the bot is ready before starting monthly task"""
        await self.bot.wait_until_ready()
    
    @tasks.loop(hours=1)  # Check every hour
    async def check_expired_events(self):
        """Check for expired events and automatically end them"""
        try:
            # Check if quest manager is available
            events_controller = getattr(self.bot, 'events_controller', None)
            if not events_controller or not hasattr(events_controller, 'quest_manager') or not events_controller.quest_manager:
                return
            
            quest_manager = events_controller.quest_manager
            now = datetime.now()
            
            # Find events that have expired but are still active
            expired_events = list(quest_manager.events_collection.find({
                "is_active": True,
                "end_date": {"$lt": now}
            }))
            
            for event in expired_events:
                logger.info(f"Auto-ending expired event: {event['name']}")
                
                # End the event
                leaderboard_manager = getattr(self.bot, 'leaderboard_manager', None)
                if leaderboard_manager:
                    result = await quest_manager.end_event(
                        event_id=str(event['_id']),
                        leaderboard_manager=leaderboard_manager
                    )
                
                    if result:
                        # Find a channel to announce the winner
                        guild = self.bot.get_guild(Config.GUILD_ID)
                        if guild:
                            # Try to use the first image channel for announcements
                            for channel_id in Config.IMAGE_REACTION_CHANNELS:
                                channel = guild.get_channel(channel_id)
                                if channel and isinstance(channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel, discord.StageChannel)):
                                    embed = EmbedViews.event_winner_embed(result['event'], result['winner'])
                                    await channel.send(embed=embed)
                                    break
                        
                        logger.info(f"Successfully ended expired event: {event['name']}")
                    else:
                        logger.error(f"Failed to end expired event: {event['name']}")
                    
        except Exception as e:
            logger.error(f"Error checking expired events: {e}")

    @yearly_best_image.before_loop
    async def before_yearly_task(self):
        """Wait until the bot is ready before starting yearly task"""
        await self.bot.wait_until_ready()
    
    @check_expired_events.before_loop
    async def before_expired_events_task(self):
        """Wait until the bot is ready before starting expired events task"""
        await self.bot.wait_until_ready()
    
    @tasks.loop(hours=24)  # Check daily at midnight
    async def check_streaks(self):
        """Check and update user streaks daily"""
        try:
            now = datetime.now()
            
            # Only run at midnight (between 00:00 and 01:00) to avoid running on startup
            if not (0 <= now.hour < 1):
                logger.debug(f"Skipping streak check - not midnight (current hour: {now.hour})")
                return
            
            # Check if quest manager is available
            events_controller = getattr(self.bot, 'events_controller', None)
            if not events_controller or not hasattr(events_controller, 'quest_manager') or not events_controller.quest_manager:
                return
            
            quest_manager = events_controller.quest_manager
            
            # Check for broken streaks
            await quest_manager.check_and_break_streaks()
            logger.info("Daily streak check completed at midnight")
            
        except Exception as e:
            logger.error(f"Error in daily streak check: {e}")
    
    @check_streaks.before_loop
    async def before_streaks_task(self):
        """Wait until the bot is ready and then wait until midnight before starting streaks task"""
        await self.bot.wait_until_ready()
        
        # Wait until the next midnight to start the streak checking
        now = datetime.now()
        next_midnight = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        wait_seconds = (next_midnight - now).total_seconds()
        
        logger.info(f"Streak checker will start at next midnight ({next_midnight.strftime('%Y-%m-%d %H:%M:%S')})")
        logger.info(f"Waiting {wait_seconds/3600:.1f} hours until midnight...")
        
        await asyncio.sleep(wait_seconds)
    
    @tasks.loop(minutes=1)  # Check every minute for new videos
    async def check_youtube_videos(self):
        """Check for new YouTube videos and announce them"""
        logger.info("Checking for new YouTube videos...")
        
        try:
            # Use the bot's YouTube monitor instance
            youtube_monitor = getattr(self.bot, 'youtube_monitor', None)
            if not youtube_monitor:
                logger.warning("YouTube monitor not available on bot instance")
                return
            
            # Load monitored channels (this is safe to call repeatedly)
            await youtube_monitor.load_monitored_channels()
            
            # Log how many channels we're monitoring
            channel_count = len(youtube_monitor.monitored_channels)
            logger.info(f"Monitoring {channel_count} YouTube channels")
            
            if channel_count == 0:
                logger.debug("No channels to monitor")
                return
            
            new_videos = await youtube_monitor.check_for_new_videos()
            
            if new_videos:
                logger.info(f"🎬 Found {len(new_videos)} new videos to announce")
                for video in new_videos:
                    try:
                        await youtube_monitor.announce_video(video)
                        # Mark video as processed only after successful announcement
                        await youtube_monitor.mark_video_processed(video['id'])
                        logger.info(f"✅ Announced video: {video.get('title', 'Unknown')}")
                    except Exception as e:
                        logger.error(f"❌ Failed to announce video {video.get('title', 'Unknown')}: {e}")
                        # Don't mark as processed if announcement failed, so it will be retried
            else:
                logger.debug("No new videos found")
                
        except Exception as e:
            logger.error(f"Error in YouTube video checking task: {e}")
    
    @check_youtube_videos.before_loop
    async def before_youtube_videos_task(self):
        """Wait for bot to be ready before starting YouTube monitoring"""
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=1)
    async def check_twitch_streams(self):
        """Check for new Twitch streams and announce them"""
        logger.info("Checking for live Twitch streams...")
        
        try:
            twitch_monitor = getattr(self.bot, 'twitch_monitor', None)
            if not twitch_monitor:
                logger.warning("Twitch monitor not available on bot instance")
                return
            
            await twitch_monitor.load_monitored_channels()
            
            channel_count = len(twitch_monitor.monitored_channels)
            logger.debug(f"Monitoring {channel_count} Twitch channels")
            
            if channel_count == 0:
                return
            
            new_streams = await twitch_monitor.check_streams()
            
            if new_streams:
                logger.info(f"🎮 Found {len(new_streams)} new Twitch streams to announce")
                for stream in new_streams:
                    try:
                        await twitch_monitor.announce_stream(stream)
                    except Exception as e:
                        logger.error(f"❌ Failed to announce Twitch stream {stream.get('title', 'Unknown')}: {e}")
            else:
                logger.debug("No new Twitch streams found")
                
        except Exception as e:
            logger.error(f"Error in Twitch stream checking task: {e}")

    @check_twitch_streams.before_loop
    async def before_twitch_streams_task(self):
        """Wait for bot to be ready before starting Twitch monitoring"""
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=10)
    async def store_youtube_subscriber_count(self):
        """Store Rayen's live YouTube subscriber count for future historical lookups."""
        try:
            youtube_monitor = getattr(self.bot, 'youtube_monitor', None)
            if not youtube_monitor:
                logger.warning("YouTube monitor not available for subscriber count snapshot")
                return

            await youtube_monitor.store_rayen_subscriber_snapshot()
        except Exception as e:
            logger.error(f"Error storing YouTube subscriber count snapshot: {e}")

    @store_youtube_subscriber_count.before_loop
    async def before_store_youtube_subscriber_count(self):
        """Wait for the bot to be ready before storing subscriber count snapshots."""
        await self.bot.wait_until_ready()
    
    @tasks.loop(minutes=30)  # Check every 30 minutes for historical reactions
    async def check_historical_reactions(self):
        """Check for new reactions on posts up to 4 hours old"""
        try:
            logger.debug("🔍 Starting historical reaction check...")
            
            # Get current time and 4 hours ago
            now = datetime.now()
            four_hours_ago = now - timedelta(hours=4)
            
            # Track statistics
            total_messages_checked = 0
            total_reactions_found = 0
            total_reactions_added = 0
            
            # Check each configured image reaction channel
            for channel_id in Config.IMAGE_REACTION_CHANNELS:
                try:
                    channel = self.bot.get_channel(channel_id)
                    if not channel:
                        logger.warning(f"⚠️ Could not find channel {channel_id}")
                        continue
                    
                    logger.debug(f"🔍 Checking channel #{channel.name} for historical reactions...")
                    
                    # Get messages from the last 4 hours
                    async for message in channel.history(limit=None, after=four_hours_ago):
                        total_messages_checked += 1
                        
                        # Skip messages without images
                        if not await self._message_has_images(message):
                            continue
                        
                        # Check reactions on this message
                        reactions_added = await self._process_message_reactions(message)
                        total_reactions_found += len(message.reactions)
                        total_reactions_added += reactions_added
                        
                        # Small delay to avoid rate limits
                        await asyncio.sleep(0.1)
                
                except Exception as e:
                    logger.error(f"❌ Error checking channel {channel_id}: {e}")
                    continue
            
            if total_reactions_added > 0:
                logger.info(f"✅ Historical reaction check complete: {total_messages_checked} messages checked, {total_reactions_found} reactions found, {total_reactions_added} new reactions added")
            else:
                logger.debug(f"✅ Historical reaction check complete: {total_messages_checked} messages checked, no new reactions found")
                
        except Exception as e:
            logger.error(f"❌ Error in historical reaction check: {e}")
    
    async def _message_has_images(self, message: discord.Message) -> bool:
        """Check if a message contains images"""
        # Check for attachments (uploaded images)
        for attachment in message.attachments:
            if any(attachment.filename.lower().endswith(ext) for ext in ['.png', '.jpg', '.jpeg', '.gif', '.webp']):
                return True
        
        # Check for embedded images (links)
        for embed in message.embeds:
            if embed.image or embed.thumbnail:
                return True
        
        return False
    
    async def _process_message_reactions(self, message: discord.Message) -> int:
        """Process all reactions on a message and track any missing ones"""
        reactions_added = 0
        
        try:
            # First, audit the message for discrepancies
            thumbs_up_count = 0
            thumbs_down_count = 0
            
            for reaction in message.reactions:
                emoji_str = str(reaction.emoji)
                if emoji_str == '👍':
                    thumbs_up_count = reaction.count
                    # Subtract bot reactions
                    async for u in reaction.users():
                        if u.bot:
                            thumbs_up_count = max(0, thumbs_up_count - 1)
                            break
                elif emoji_str == '👎':
                    thumbs_down_count = reaction.count
                    # Subtract bot reactions
                    async for u in reaction.users():
                        if u.bot:
                            thumbs_down_count = max(0, thumbs_down_count - 1)
                            break
            
            # Audit for discrepancies
            if hasattr(self.bot.leaderboard_manager, 'audit_reaction_discrepancies'):
                audit_result = await self.bot.leaderboard_manager.audit_reaction_discrepancies(
                    str(message.id), thumbs_up_count, thumbs_down_count
                )
            
            # Only process thumbs up and thumbs down reactions for scoring
            for reaction in message.reactions:
                if str(reaction.emoji) not in ['👍', '👎']:
                    continue
                
                # Get all users who reacted (excluding bots)
                async for user in reaction.users():
                    if user.bot:
                        continue
                    
                    # Check if this reaction is already tracked in our database
                    # PyMongo's find_one is synchronous; do not await it
                    existing_reaction = self.bot.leaderboard_manager.user_reactions_collection.find_one({
                        "user_id": str(user.id),
                        "message_id": str(message.id),
                        "emoji": str(reaction.emoji)
                    })
                    
                    if not existing_reaction:
                        # This reaction is not tracked, add it
                        await self.bot.leaderboard_manager.track_user_reaction(
                            user_id=user.id,
                            message_id=str(message.id),
                            emoji=str(reaction.emoji),
                            added=True
                        )
                        
                        # Update scores and quest progress
                        await self._update_scores_and_quests(message, user, str(reaction.emoji))
                        
                        reactions_added += 1
                        logger.info(f"📝 Added missing reaction: {user.display_name} {reaction.emoji} on message {message.id}")
            
            # Update the message score in database to match Discord
            await self.bot.leaderboard_manager.update_image_message_score(
                str(message.id), thumbs_up_count, thumbs_down_count
            )
        
        except Exception as e:
            logger.error(f"❌ Error processing reactions for message {message.id}: {e}")
        
        return reactions_added
    
    async def _update_scores_and_quests(self, message: discord.Message, user: discord.User, emoji: str):
        """Update leaderboard scores and quest progress for a reaction"""
        try:
            # Calculate score change
            score_change = 0
            if emoji == '👍':
                score_change = 1
            elif emoji == '👎':
                score_change = -1
            
            if score_change != 0:
                # Update the leaderboard for the image author
                self.bot.leaderboard_manager.update_image_score(
                    user_id=message.author.id,
                    user_name=message.author.display_name,
                    score_change=score_change
                )
                
                # Update the image message score in MongoDB
                thumbs_up = 0
                thumbs_down = 0
                
                for r in message.reactions:
                    if str(r.emoji) == '👍':
                        thumbs_up = r.count
                        # Subtract 1 if bot reacted
                        async for u in r.users():
                            if u.bot:
                                thumbs_up = max(0, thumbs_up - 1)
                                break
                    elif str(r.emoji) == '👎':
                        thumbs_down = r.count
                        # Subtract 1 if bot reacted
                        async for u in r.users():
                            if u.bot:
                                thumbs_down = max(0, thumbs_down - 1)
                                break
                
                await self.bot.leaderboard_manager.update_image_message_score(
                    message_id=str(message.id),
                    thumbs_up=thumbs_up,
                    thumbs_down=thumbs_down
                )
                
                # Update quest progress for earning likes (for image author)
                if emoji == '👍':
                    if hasattr(self.bot, 'events_controller') and self.bot.events_controller:
                        await self.bot.events_controller._update_quest_progress_likes(message.author, message, thumbs_up)
                
                # Update quest progress for rating images (for the person who reacted)
                if hasattr(self.bot, 'events_controller') and self.bot.events_controller:
                    await self.bot.events_controller._update_quest_progress_rating(user, message)
                    
                    # Update quest progress for giving likes (for thumbs up reactions)
                    if emoji == '👍':
                        await self.bot.events_controller._update_quest_progress_giving_likes(user, message)
        
        except Exception as e:
            logger.error(f"❌ Error updating scores and quests: {e}")
    
    # ==================== ART CHALLENGE TASKS ====================
    # DISABLED - Commented out to temporarily disable image challenges
    # @tasks.loop(minutes=1)  # Check every minute for precise timing
    # async def check_art_challenges(self):
    #     """Check for art challenge drops at specific times and handle expired challenges"""
    #     try:
    #         # Get the art challenge manager
    #         art_manager = getattr(self.bot, 'art_challenge_manager', None)
    #         art_view_manager = getattr(self.bot, 'art_challenge_view_manager', None)
    #         
    #         if not art_manager or not art_view_manager:
    #             return
    #         
    #         # Get the guild
    #         guild = self.bot.get_guild(Config.GUILD_ID)
    #         if not guild:
    #             return
    #         
    #         # 1. First, handle any expired challenges
    #         expired_challenges = art_manager.get_expired_challenges()
    #         for challenge in expired_challenges:
    #             try:
    #                 channel_id = challenge.get("channel_id")
    #                 channel = guild.get_channel(channel_id)
    #                 
    #                 if channel:
    #                     await art_view_manager.end_challenge(channel, challenge)
    #                     logger.info(f"🏁 Ended art challenge in #{channel.name}")
    #                 
    #                 art_manager.end_challenge(challenge.get("challenge_id"))
    #                 
    #             except Exception as e:
    #                 logger.error(f"Error ending challenge {challenge.get('challenge_id')}: {e}")
    #         
    #         # 2. Check if it's time to start a NEW challenge
    #         if not art_manager.is_challenge_start_time():
    #             return  # Not a start time, skip
    #         
    #         logger.info("🎨 Challenge start time detected! Checking for new challenge drops...")
    #         
    #         # Get the current window info
    #         window_info = art_manager.get_current_challenge_window()
    #         
    #         if not window_info:
    #             logger.warning("No challenge window active at start time (this shouldn't happen)")
    #             return
    #         
    #         start_hour, end_hour, channel_type, rating, channel_id = window_info
    #         
    #         channel = guild.get_channel(channel_id)
    #         if not channel:
    #             logger.error(f"Challenge channel {channel_id} not found")
    #             return
    #         
    #         # Check if there's already an active challenge in THIS channel
    #         active = art_manager.get_active_challenge(channel_id)
    #         if active:
    #             logger.info(f"⏭️ Already active challenge in #{channel.name}, skipping")
    #             return
    #         
    #         # Create and post new challenge
    #         logger.info(f"🎨 Creating new {channel_type.upper()} challenge (rating: {rating})")
    #         challenge_data = await art_manager.create_challenge(
    #             channel_id=channel_id,
    #             guild_id=guild.id,
    #             rating=rating
    #         )
    #         
    #         if challenge_data:
    #             message = await art_view_manager.post_challenge(channel, challenge_data)
    #             if message:
    #                 logger.info(f"✅ Started {channel_type.upper()} challenge in #{channel.name} at {start_hour:02d}:00 UTC (ends at {end_hour:02d}:00 UTC)")
    #             else:
    #                 logger.error(f"Failed to post challenge message in #{channel.name}")
    #         else:
    #             logger.error(f"Failed to create challenge for #{channel.name}")
    #     
    #     except Exception as e:
    #         logger.error(f"Error in art challenge task: {e}")
    # 
    # @check_art_challenges.before_loop
    # async def before_check_art_challenges(self):
    #     """Wait for bot to be ready before checking art challenges"""
    #     await self.bot.wait_until_ready()
    #     # Add a small delay to ensure all managers are initialized
    #     await asyncio.sleep(10)
    
    @check_historical_reactions.before_loop
    async def before_historical_reactions_task(self):
        """Wait for bot to be ready before starting historical reaction checking"""
        await self.bot.wait_until_ready()

    # ==================== DUEL CHALLENGE TASKS ====================

    @tasks.loop(minutes=1)  # Check every minute for precise timing
    async def check_duel_challenges(self):
        """Check for expired duel voting periods and resolve them"""
        try:
            challenge_manager = getattr(self.bot, 'challenge_mode_manager', None)
            if not challenge_manager:
                return

            guild = self.bot.get_guild(Config.GUILD_ID)
            if not guild:
                return

            # Get expired voting challenges
            expired_duels = challenge_manager.get_expired_voting_challenges()
            for duel in expired_duels:
                try:
                    # Resolve the duel
                    resolved = challenge_manager.resolve_challenge(duel["challenge_id"])
                    if not resolved:
                        continue

                    # Get the channel
                    channel = guild.get_channel(duel.get("channel_id"))
                    if not channel:
                        continue

                    # Announce the result
                    from views.challenge_mode_view import ChallengeModeEmbed
                    embed = ChallengeModeEmbed.create_result_embed(resolved)
                    await channel.send(embed=embed)

                    # Award points to winner
                    winner_id = resolved.get("winner_id")
                    if winner_id:
                        wager = resolved.get("wager", 0)
                        leaderboard_manager = getattr(self.bot, 'leaderboard_manager', None)
                        if leaderboard_manager:
                            try:
                                # Check for debuff
                                events_manager = getattr(self.bot, 'art_random_events_manager', None)
                                multiplier = 1.0
                                if events_manager:
                                    multiplier = events_manager.get_earnings_multiplier(winner_id)
                                
                                final_winnings = int(wager * 2 * multiplier)
                                winner_member = guild.get_member(winner_id)
                                if winner_member:
                                    await leaderboard_manager.add_points(
                                        user_id=winner_id,
                                        user_name=winner_member.display_name,
                                        points=final_winnings,
                                        point_type="duel_win",
                                        reason=f"Won 1v1 duel (wager: {wager} pts)"
                                    )
                                    logger.info(f"✅ Awarded {final_winnings} points to {winner_member.display_name} for winning duel")
                                    if multiplier < 1.0:
                                        await channel.send(f"⚠️ <@{winner_id}> earned {final_winnings} pts instead of {wager*2} due to debuff.")
                            except Exception as e:
                                logger.error(f"Error awarding duel winner points: {e}")

                    logger.info(f"⚔️ Resolved duel between <@{duel.get('challenger_id')}> and <@{duel.get('opponent_id')}>")

                except Exception as e:
                    logger.error(f"Error resolving duel {duel.get('challenge_id')}: {e}")

        except Exception as e:
            logger.error(f"Error in duel challenge task: {e}")

    @check_duel_challenges.before_loop
    async def before_duel_challenges_task(self):
        """Wait for bot to be ready before checking duels"""
        await self.bot.wait_until_ready()
        await asyncio.sleep(10)

    # ==================== CUSTOM ROLES TASKS ====================

    @tasks.loop(minutes=10)
    async def check_custom_roles(self):
        """Update custom roles for all users with art/duel stats"""
        try:
            roles_manager = getattr(self.bot, 'custom_roles_manager', None)
            art_manager = getattr(self.bot, 'art_challenge_manager', None)
            challenge_manager = getattr(self.bot, 'challenge_mode_manager', None)
            if not roles_manager or not art_manager or not challenge_manager:
                return

            guild = self.bot.get_guild(Config.GUILD_ID)
            if not guild:
                return

            all_tier_role_ids = set(roles_manager.get_all_tier_role_ids())

            # Collect all user IDs that have any stats (DB-driven, not role-driven)
            art_user_ids = set(art_manager.get_all_stats_user_ids())
            duel_user_ids = set(challenge_manager.get_all_participant_user_ids())
            all_user_ids = art_user_ids | duel_user_ids

            if not all_user_ids:
                return

            logger.info(f"🔄 Syncing custom roles for {len(all_user_ids)} users...")
            updated = 0

            for user_id in all_user_ids:
                member = guild.get_member(user_id)
                if not member:
                    continue

                try:
                    art_stats = art_manager.get_user_challenge_stats(member.id) or {}
                    duel_stats = challenge_manager.get_user_challenge_stats(member.id)

                    total_art_points = art_stats.get("total_points", 0)
                    total_duel_wins = duel_stats.get("wins", 0)

                    artist_tier = roles_manager.get_artist_role(total_art_points)
                    duelist_tier = roles_manager.get_duelist_role(total_duel_wins)

                    desired_role_ids = set()
                    if artist_tier:
                        desired_role_ids.add(artist_tier["role_id"])
                    if duelist_tier:
                        desired_role_ids.add(duelist_tier["role_id"])

                    current_tier_roles = {r.id for r in member.roles if r.id in all_tier_role_ids}

                    if current_tier_roles == desired_role_ids:
                        continue  # Already correct, skip

                    # Remove stale tier roles
                    to_remove = [guild.get_role(rid) for rid in (current_tier_roles - desired_role_ids) if guild.get_role(rid)]
                    if to_remove:
                        await member.remove_roles(*to_remove, reason="Custom role tier update")

                    # Add missing tier roles
                    to_add = [guild.get_role(rid) for rid in (desired_role_ids - current_tier_roles) if guild.get_role(rid)]
                    if to_add:
                        await member.add_roles(*to_add, reason="Custom role tier update")

                    updated += 1

                except Exception as e:
                    logger.error(f"Error updating roles for {member.display_name}: {e}")

            if updated:
                logger.info(f"✅ Custom roles updated for {updated} members")

            # ---- Top-rank roles (Most Messages / VC / Liked / Points) ----
            leaderboard_manager = getattr(self.bot, 'leaderboard_manager', None)
            if not leaderboard_manager:
                return

            guild_id_str = str(guild.id)
            top_rank_categories = {
                "most_messages": leaderboard_manager.get_top_user_by_messages(),
                "most_vc":       leaderboard_manager.get_top_user_by_voice(),
                "most_liked":    leaderboard_manager.get_top_inorep_user(
                                     guild_id_str,
                                     exclude_user_names=roles_manager.MOST_LIKED_EXCLUDED_NAMES),
                "most_points":   leaderboard_manager.get_top_user_by_score(),
            }

            for category, top_user in top_rank_categories.items():
                try:
                    role_def = roles_manager.TOP_RANK_ROLES[category]
                    role = guild.get_role(role_def["role_id"])
                    if not role:
                        continue

                    new_holder_id = top_user["user_id"] if top_user else None
                    old_holder_id = roles_manager.get_top_rank_holder(category)

                    if old_holder_id == new_holder_id:
                        continue  # No change

                    # Remove from old holder
                    if old_holder_id:
                        old_member = guild.get_member(old_holder_id)
                        if old_member and role in old_member.roles:
                            await old_member.remove_roles(role, reason=f"Top rank '{role_def['name']}' transferred")

                    # Add to new holder
                    if new_holder_id:
                        new_member = guild.get_member(new_holder_id)
                        if new_member and role not in new_member.roles:
                            await new_member.add_roles(role, reason=f"Top rank: {role_def['name']}")
                            logger.info(f"👑 {role_def['name']} → {new_member.display_name}")

                    roles_manager.set_top_rank_holder(category, new_holder_id)

                except Exception as e:
                    logger.error(f"Error updating top-rank role '{category}': {e}")

        except Exception as e:
            logger.error(f"Error in custom roles task: {e}")

    @check_custom_roles.before_loop
    async def before_custom_roles_task(self):
        """Wait for bot to be ready before checking custom roles"""
        await self.bot.wait_until_ready()
        await asyncio.sleep(10)

    # ==================== DEBUFF TASKS ====================

    @tasks.loop(hours=1)
    async def check_debuffs(self):
        """Clear expired debuffs and buffs"""
        try:
            events_manager = getattr(self.bot, 'art_random_events_manager', None)
            if not events_manager:
                return
            events_manager.clear_expired_debuffs()
            events_manager.clear_expired_buffs()
        except Exception as e:
            logger.error(f"Error in debuff task: {e}")

    @check_debuffs.before_loop
    async def before_debuffs_task(self):
        """Wait for bot to be ready before checking debuffs"""
        await self.bot.wait_until_ready()
        await asyncio.sleep(10)
