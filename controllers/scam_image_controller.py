import asyncio
import dataclasses
import hashlib
import io
import ipaddress
import logging
import socket
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import aiohttp
import discord
from discord import app_commands

from config import Config
from models.message_media import message_attachments
from views.mod_action_view import alert_is_closed
from views.scam_image_view import (
    ScamImageAddUrlModal,
    ScamImageStatusView,
    detection_timeline_line,
    image_burst_alert_embed,
    image_burst_timeline_line,
    merged_alert_embed,
    scam_burst_timeline_line,
    scam_cross_channel_alert_embed,
    scam_detection_embed,
    signature_embed,
)

logger = logging.getLogger(__name__)

# How an alert ranks when several are folded into one message: the highest
# decides which of them heads it. Ties go to the latest.
DETECTION_SEVERITY = 1
BURST_SEVERITY = 2


@dataclass
class AlertEvent:
    """One alert for the moderation log, before it is posted or merged."""

    context: str
    severity: int
    embed: discord.Embed
    line: str
    content: Optional[str] = None
    files: list = field(default_factory=list)


@dataclass
class AlertIncident:
    """The one alert message standing for a user's recent scam activity."""

    channel_id: int
    message_id: int
    started_at: datetime
    pinged: bool
    events: list = field(default_factory=list)
    image_digests: set = field(default_factory=set)


class ScamImageController:
    """Discord commands and message hooks for scam image detection."""

    def __init__(self, bot, manager):
        self.bot = bot
        self.manager = manager
        self.enabled = getattr(Config, "SCAM_IMAGE_DETECTION_ENABLED", True)
        self.delete_matches = getattr(Config, "SCAM_IMAGE_DELETE_MATCHES", False)
        self.dhash_distance = getattr(Config, "SCAM_IMAGE_DHASH_DISTANCE", 4)
        self.max_attachment_bytes = getattr(Config, "SCAM_IMAGE_MAX_ATTACHMENT_BYTES", 8 * 1024 * 1024)
        self.cross_channel_threshold = getattr(Config, "SCAM_IMAGE_CROSS_CHANNEL_THRESHOLD", 3)
        self.cross_channel_window_seconds = getattr(Config, "SCAM_IMAGE_CROSS_CHANNEL_WINDOW_SECONDS", 15)
        self.cross_channel_alert_cooldown_minutes = getattr(
            Config,
            "SCAM_IMAGE_CROSS_CHANNEL_ALERT_COOLDOWN_MINUTES",
            10,
        )
        self.image_burst_scan_enabled = getattr(Config, "SCAM_IMAGE_BURST_SCAN_ENABLED", True)
        self.image_burst_window_seconds = getattr(
            Config,
            "SCAM_IMAGE_BURST_WINDOW_SECONDS",
            max(self.cross_channel_window_seconds, 70),
        )
        self.image_burst_ignored_channel_ids = set(getattr(Config, "IMAGE_REACTION_CHANNELS", []))
        self.image_burst_ignored_channel_ids.update(getattr(Config, "ART_CHALLENGE_CHANNELS", []))
        self.image_burst_delete_messages = getattr(Config, "SCAM_IMAGE_BURST_DELETE_MESSAGES", True)
        self.image_burst_timeout_enabled = getattr(Config, "SCAM_IMAGE_BURST_TIMEOUT_ENABLED", True)
        self.image_burst_timeout_seconds = getattr(Config, "SCAM_IMAGE_BURST_TIMEOUT_SECONDS", 180)
        self.image_burst_dm_security_notice = getattr(Config, "SCAM_IMAGE_BURST_DM_SECURITY_NOTICE", True)
        # Upper bounds on one download or blocklist lookup, and on one burst
        # check (which can delete, time out and DM), so a stalled call is
        # logged instead of silently swallowing the scan.
        self.scan_step_timeout_seconds = getattr(Config, "SCAM_IMAGE_SCAN_STEP_TIMEOUT_SECONDS", 20)
        self.burst_check_timeout_seconds = getattr(Config, "SCAM_IMAGE_BURST_CHECK_TIMEOUT_SECONDS", 60)
        self._image_burst_entries = []
        self._image_burst_confirmation_keys = set()
        self._image_burst_suppressed_until = {}
        self._image_burst_settings_loaded_guilds = set()
        self.allowed_url_content_types = {"image/jpeg", "image/png", "image/webp", "image/bmp", "image/x-ms-bmp"}
        # A media gallery holds ten; four is what fits a spam message in
        # practice without turning the mod log into a wall of pictures.
        self.max_alert_images = 4
        # Everything about one user inside this window lands on one alert
        # message, edited as more arrives, instead of a fresh post and ping
        # each time. A merged alert can carry up to a full gallery.
        self.alert_merge_minutes = getattr(Config, "SCAM_IMAGE_ALERT_MERGE_MINUTES", 30)
        self.max_merged_alert_images = 10
        self._alert_incidents = {}
        self._alert_locks = {}

    def register_commands(self):
        group = app_commands.Group(
            name="scamimage",
            description="Manage scam image signatures and detections",
        )

        @group.command(name="status", description="Show scam image detector status")
        async def status(interaction: discord.Interaction):
            if not await self.can_manage_scam_images(interaction):
                await interaction.response.send_message("You need moderation permissions.", ephemeral=True)
                return

            await self._load_image_burst_settings(interaction.guild, force=True)
            counts = await asyncio.to_thread(self.manager.counts)
            embed = discord.Embed(title="Scam Image Detection", color=discord.Color.blurple())
            embed.add_field(name="Enabled", value=str(self.enabled), inline=True)
            embed.add_field(name="Delete Matches", value=str(self.delete_matches), inline=True)
            embed.add_field(name="dHash Distance", value=str(self.dhash_distance), inline=True)
            embed.add_field(
                name="Signatures",
                value=f"{counts['active']} active / {counts['total']} total",
                inline=True,
            )
            embed.add_field(name="Detections", value=str(counts["detections"]), inline=True)
            embed.add_field(
                name="Repeated Burst Actions",
                value=(
                    f"scan={self.image_burst_scan_enabled}, "
                    f"window={self.image_burst_window_seconds}s, "
                    f"timeout={self.image_burst_timeout_enabled} "
                    f"({self.image_burst_timeout_seconds}s), "
                    f"delete={self.image_burst_delete_messages}, "
                    f"dm={self.image_burst_dm_security_notice}"
                ),
                inline=False,
            )
            await interaction.response.send_message(
                embed=embed,
                view=ScamImageStatusView(self),
                ephemeral=True,
            )

        @group.command(name="scan", description="Scan an image without adding it")
        @app_commands.describe(image="Image attachment to scan")
        async def scan(interaction: discord.Interaction, image: discord.Attachment):
            if not await self.can_manage_scam_images(interaction):
                await interaction.response.send_message("You need moderation permissions.", ephemeral=True)
                return

            if image.size > self.max_attachment_bytes:
                await interaction.response.send_message(
                    "That attachment is larger than the configured limit.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=True)
            body = await image.read(use_cached=True)
            match = await asyncio.to_thread(self.manager.find_match, image.filename, body, self.dhash_distance)
            try:
                signature = await asyncio.to_thread(self.manager.build_signature, body, "scan only")
            except Exception:
                await interaction.followup.send("That attachment is not a readable image.", ephemeral=True)
                return

            embed = signature_embed("Scan Result", signature)
            if match:
                embed.color = discord.Color.red()
                embed.add_field(
                    name="Matched",
                    value=f"`{match.kind}` {match.label}\n{match.detail}",
                    inline=False,
                )
            else:
                embed.color = discord.Color.orange()
                embed.add_field(name="Matched", value="No", inline=False)
            await interaction.followup.send(embed=embed, ephemeral=True)

        @group.command(name="add", description="Add an image attachment to scam signatures")
        @app_commands.describe(image="Image attachment to add", label="Short label for this signature")
        async def add(interaction: discord.Interaction, image: discord.Attachment, label: str):
            if not await self.can_manage_scam_images(interaction):
                await interaction.response.send_message("You need moderation permissions.", ephemeral=True)
                return

            await interaction.response.defer(ephemeral=True)
            if image.size > self.max_attachment_bytes:
                await interaction.followup.send("That attachment is larger than the configured limit.", ephemeral=True)
                return

            body = await image.read(use_cached=True)
            try:
                signature = await asyncio.to_thread(self.manager.build_signature, body, label)
            except Exception:
                await interaction.followup.send("That attachment is not a readable image.", ephemeral=True)
                return

            created, action = await asyncio.to_thread(
                self.manager.add_signature,
                signature,
                source=f"discord attachment:{image.filename}",
                added_by_id=interaction.user.id,
                added_by_name=str(interaction.user),
            )
            embed = signature_embed(f"Signature {action.title()}", signature)
            await interaction.followup.send(embed=embed, ephemeral=True)

        @group.command(name="add_url", description="Open a modal to add an image by URL")
        async def add_url(interaction: discord.Interaction):
            if not await self.can_manage_scam_images(interaction):
                await interaction.response.send_message("You need moderation permissions.", ephemeral=True)
                return
            await interaction.response.send_modal(ScamImageAddUrlModal(self))

        @group.command(name="bulk_recent", description="Add image attachments from recent channel history")
        @app_commands.describe(
            label="Label to apply to added signatures",
            limit="Messages to inspect, max 100",
            channel="Channel to scan; defaults to current channel",
        )
        async def bulk_recent(
            interaction: discord.Interaction,
            label: str,
            limit: app_commands.Range[int, 1, 100] = 25,
            channel: Optional[discord.TextChannel] = None,
        ):
            if not await self.can_manage_scam_images(interaction):
                await interaction.response.send_message("You need moderation permissions.", ephemeral=True)
                return

            await interaction.response.defer(ephemeral=True)
            target = channel or interaction.channel
            if not isinstance(target, discord.TextChannel):
                await interaction.followup.send("Pick a text channel.", ephemeral=True)
                return

            added = 0
            skipped = 0
            async for message in target.history(limit=limit):
                for attachment in message_attachments(message):
                    if attachment.size > self.max_attachment_bytes:
                        skipped += 1
                        continue
                    try:
                        body = await attachment.read(use_cached=True)
                        signature = await asyncio.to_thread(self.manager.build_signature, body, label)
                        await asyncio.to_thread(
                            self.manager.add_signature,
                            signature,
                            source=f"discord message:{message.id}/{attachment.filename}",
                            added_by_id=interaction.user.id,
                            added_by_name=str(interaction.user),
                        )
                        added += 1
                    except Exception:
                        skipped += 1

            await interaction.followup.send(
                f"Bulk add complete. Added/updated `{added}` signatures; skipped `{skipped}`.",
                ephemeral=True,
            )

        @group.command(name="scan_recent", description="Scan recent channel images against known scam signatures")
        @app_commands.describe(
            limit="Messages to inspect, max 100",
            channel="Channel to scan; defaults to current channel",
            delete_matches="Delete matched messages during this scan",
        )
        async def scan_recent(
            interaction: discord.Interaction,
            limit: app_commands.Range[int, 1, 100] = 25,
            channel: Optional[discord.TextChannel] = None,
            delete_matches: bool = False,
        ):
            if not await self.can_manage_scam_images(interaction):
                await interaction.response.send_message("You need moderation permissions.", ephemeral=True)
                return

            await interaction.response.defer(ephemeral=True)
            target = channel or interaction.channel
            if not isinstance(target, discord.TextChannel):
                await interaction.followup.send("Pick a text channel.", ephemeral=True)
                return

            scanned = 0
            matched = 0
            skipped = 0
            try:
                async for message in target.history(limit=limit):
                    if message.author.bot or not message_attachments(message):
                        continue
                    scanned += 1
                    try:
                        if await self.scan_message(
                            message,
                            force_delete=delete_matches,
                            alert_on_burst=False,
                            burst_eligible=False,
                        ):
                            matched += 1
                    except (discord.Forbidden, discord.HTTPException):
                        skipped += 1
                    except Exception:
                        logger.exception("Error scanning historical scam image message %s", message.id)
                        skipped += 1
            except discord.Forbidden:
                await interaction.followup.send(
                    f"I can't read message history in {target.mention}.",
                    ephemeral=True,
                )
                return
            except discord.HTTPException as e:
                await interaction.followup.send(
                    f"Could not scan {target.mention}: `{e}`",
                    ephemeral=True,
                )
                return

            await interaction.followup.send(
                (
                    f"Scan complete in {target.mention}. "
                    f"Scanned `{scanned}` messages, matched `{matched}`, skipped `{skipped}`."
                ),
                ephemeral=True,
            )

        @group.command(name="image_timeline", description="Inspect recent image timing across server channels")
        @app_commands.describe(
            user="User to inspect; leave empty for all users",
            minutes="How far back to inspect, max 120",
            per_channel_limit="Messages to inspect per channel, max 100",
            include_ignored="Include configured image/art channels",
            post_to_modlog="Post the report to the configured moderation log channel",
        )
        async def image_timeline(
            interaction: discord.Interaction,
            user: Optional[discord.Member] = None,
            minutes: app_commands.Range[int, 1, 120] = 10,
            per_channel_limit: app_commands.Range[int, 1, 100] = 50,
            include_ignored: bool = False,
            post_to_modlog: bool = False,
        ):
            if not await self.can_manage_scam_images(interaction):
                await interaction.response.send_message("You need moderation permissions.", ephemeral=True)
                return
            if not interaction.guild:
                await interaction.response.send_message("Run this in a server.", ephemeral=True)
                return

            await interaction.response.defer(ephemeral=True)
            await self._load_image_burst_settings(interaction.guild)
            report = await self._build_image_timeline_report(
                interaction.guild,
                requester=interaction.user,
                user=user,
                minutes=minutes,
                per_channel_limit=per_channel_limit,
                include_ignored=include_ignored,
            )
            if post_to_modlog:
                log_channel = await self._get_moderation_log_channel(interaction.guild)
                if not log_channel:
                    await interaction.followup.send(
                        "No moderation log channel is configured.",
                        ephemeral=True,
                    )
                    return
                try:
                    await log_channel.send(embed=report)
                except discord.Forbidden:
                    await interaction.followup.send(
                        f"I can't post to {log_channel.mention}.",
                        ephemeral=True,
                    )
                    return
                except discord.HTTPException as e:
                    await interaction.followup.send(
                        f"Could not post the image timeline report: `{e}`",
                        ephemeral=True,
                    )
                    return
                await interaction.followup.send(
                    f"Image timeline report posted to {log_channel.mention}.",
                    ephemeral=True,
                )
                return
            await interaction.followup.send(embed=report, ephemeral=True)

        @group.command(name="burst_config", description="View or update repeated-image burst actions")
        @app_commands.describe(
            scan_enabled="Enable repeated-image burst scanning",
            window_seconds="Repeated-image burst window in seconds",
            delete_messages="Delete burst messages after an alert",
            timeout_enabled="Timeout users after a burst alert",
            timeout_seconds="Timeout duration in seconds",
            dm_security_notice="DM account-security guidance after a burst alert",
        )
        async def burst_config(
            interaction: discord.Interaction,
            scan_enabled: Optional[bool] = None,
            window_seconds: Optional[app_commands.Range[int, 5, 600]] = None,
            delete_messages: Optional[bool] = None,
            timeout_enabled: Optional[bool] = None,
            timeout_seconds: Optional[app_commands.Range[int, 1, 86400]] = None,
            dm_security_notice: Optional[bool] = None,
        ):
            if not await self.can_manage_scam_images(interaction):
                await interaction.response.send_message("You need moderation permissions.", ephemeral=True)
                return
            if not interaction.guild:
                await interaction.response.send_message("Run this in a server.", ephemeral=True)
                return

            await interaction.response.defer(ephemeral=True)
            updates = {
                "scam_image_burst_scan_enabled": scan_enabled,
                "scam_image_burst_window_seconds": window_seconds,
                "scam_image_burst_delete_messages": delete_messages,
                "scam_image_burst_timeout_enabled": timeout_enabled,
                "scam_image_burst_timeout_seconds": timeout_seconds,
                "scam_image_burst_dm_security_notice": dm_security_notice,
            }
            try:
                changed = await self._save_image_burst_settings(interaction.guild, updates)
            except RuntimeError as e:
                await interaction.followup.send(str(e), ephemeral=True)
                return
            embed = await self._image_burst_settings_embed(interaction.guild, changed=changed)
            await interaction.followup.send(embed=embed, ephemeral=True)

        @group.command(name="list", description="List scam image signatures")
        async def list_signatures(
            interaction: discord.Interaction,
            query: Optional[str] = None,
            active_only: bool = True,
        ):
            if not await self.can_manage_scam_images(interaction):
                await interaction.response.send_message("You need moderation permissions.", ephemeral=True)
                return
            await self.send_signature_list(interaction, query=query, active_only=active_only)

        @group.command(name="disable", description="Disable a scam image signature by SHA-256 prefix")
        async def disable(interaction: discord.Interaction, sha256_prefix: str):
            await self._set_signature_active(interaction, sha256_prefix, False)

        @group.command(name="enable", description="Enable a scam image signature by SHA-256 prefix")
        async def enable(interaction: discord.Interaction, sha256_prefix: str):
            await self._set_signature_active(interaction, sha256_prefix, True)

        @group.command(name="recent", description="Show recent scam image detections")
        async def recent(interaction: discord.Interaction, limit: app_commands.Range[int, 1, 15] = 5):
            if not await self.can_manage_scam_images(interaction):
                await interaction.response.send_message("You need moderation permissions.", ephemeral=True)
                return
            await self.send_recent_detections(interaction, limit=limit)

        @group.command(name="seed_defaults", description="Import bundled default scam image signatures")
        async def seed_defaults(interaction: discord.Interaction):
            if not await self.can_manage_scam_images(interaction):
                await interaction.response.send_message("You need moderation permissions.", ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True)
            result = await asyncio.to_thread(self.manager.seed_default_signatures)
            await interaction.followup.send(
                (
                    "Default scam signatures imported. "
                    f"Created `{result['created']}`, updated `{result['updated']}`, total `{result['total']}`."
                ),
                ephemeral=True,
            )

        self.bot.tree.add_command(group, guild=discord.Object(id=Config.GUILD_ID))

    async def can_manage_scam_images(self, interaction: discord.Interaction) -> bool:
        if (
            not interaction.guild
            or interaction.guild.id != Config.GUILD_ID
            or not isinstance(interaction.user, discord.Member)
        ):
            return False

        if await self.bot.is_owner(interaction.user):
            return True
        if interaction.user.guild_permissions.administrator or interaction.user.guild_permissions.manage_guild:
            return True

        role_ids = {
            getattr(Config, "DEFAULT_MODERATION_REVIEW_ROLE_ID", None),
            getattr(Config, "DEFAULT_MODERATION_ADMIN_ROLE_ID", None),
            getattr(Config, "NSFWBAN_MODERATOR_ROLE_ID", None),
        }
        moderation_manager = self._get_moderation_manager()
        if moderation_manager:
            guild_id = str(interaction.guild.id)
            try:
                role_ids.add(await moderation_manager.get_review_role_id(guild_id))
                role_ids.add(await moderation_manager.get_admin_role_id(guild_id))
            except Exception as e:
                logger.warning("Could not read moderation role settings for scam image permissions: %s", e)

        if any(role_id and discord.utils.get(interaction.user.roles, id=role_id) for role_id in role_ids):
            return True
        return False

    async def _load_image_burst_settings(self, guild: Optional[discord.Guild], *, force: bool = False):
        if not guild:
            return
        guild_id = str(guild.id)
        if not force and guild_id in self._image_burst_settings_loaded_guilds:
            return
        moderation_manager = self._get_moderation_manager()
        if not moderation_manager:
            return

        self.image_burst_scan_enabled = self._coerce_bool(
            await moderation_manager.get_moderation_setting(
                guild_id,
                "scam_image_burst_scan_enabled",
                self.image_burst_scan_enabled,
            ),
            self.image_burst_scan_enabled,
        )
        self.image_burst_window_seconds = self._coerce_int(
            await moderation_manager.get_moderation_setting(
                guild_id,
                "scam_image_burst_window_seconds",
                self.image_burst_window_seconds,
            ),
            self.image_burst_window_seconds,
        )
        self.image_burst_delete_messages = self._coerce_bool(
            await moderation_manager.get_moderation_setting(
                guild_id,
                "scam_image_burst_delete_messages",
                self.image_burst_delete_messages,
            ),
            self.image_burst_delete_messages,
        )
        self.image_burst_timeout_enabled = self._coerce_bool(
            await moderation_manager.get_moderation_setting(
                guild_id,
                "scam_image_burst_timeout_enabled",
                self.image_burst_timeout_enabled,
            ),
            self.image_burst_timeout_enabled,
        )
        self.image_burst_timeout_seconds = self._coerce_int(
            await moderation_manager.get_moderation_setting(
                guild_id,
                "scam_image_burst_timeout_seconds",
                self.image_burst_timeout_seconds,
            ),
            self.image_burst_timeout_seconds,
        )
        self.image_burst_dm_security_notice = self._coerce_bool(
            await moderation_manager.get_moderation_setting(
                guild_id,
                "scam_image_burst_dm_security_notice",
                self.image_burst_dm_security_notice,
            ),
            self.image_burst_dm_security_notice,
        )
        self._image_burst_settings_loaded_guilds.add(guild_id)

    async def _save_image_burst_settings(self, guild: discord.Guild, updates: dict) -> list[str]:
        moderation_manager = self._get_moderation_manager()
        has_updates = any(value is not None for value in updates.values())
        if has_updates and not moderation_manager:
            raise RuntimeError("Could not update repeated-image burst config: moderation settings are unavailable.")
        changed = []
        for setting_name, value in updates.items():
            if value is None:
                continue
            saved = await moderation_manager.set_moderation_setting(str(guild.id), setting_name, value)
            if not saved:
                logger.warning("Could not save scam image burst setting %s for guild %s", setting_name, guild.id)
                continue
            setattr(self, self._image_burst_setting_attribute(setting_name), value)
            changed.append(setting_name)
        self._image_burst_settings_loaded_guilds.discard(str(guild.id))
        await self._load_image_burst_settings(guild, force=True)
        return changed

    async def _image_burst_settings_embed(self, guild: discord.Guild, *, changed: list[str]) -> discord.Embed:
        await self._load_image_burst_settings(guild, force=True)
        embed = discord.Embed(title="Repeated Image Burst Config", color=discord.Color.blurple())
        embed.add_field(name="Scan Enabled", value=str(self.image_burst_scan_enabled), inline=True)
        embed.add_field(name="Window", value=f"{self.image_burst_window_seconds}s", inline=True)
        embed.add_field(name="Delete Messages", value=str(self.image_burst_delete_messages), inline=True)
        embed.add_field(name="Timeout Enabled", value=str(self.image_burst_timeout_enabled), inline=True)
        embed.add_field(name="Timeout Duration", value=f"{self.image_burst_timeout_seconds}s", inline=True)
        embed.add_field(name="Security DM", value=str(self.image_burst_dm_security_notice), inline=True)
        if changed:
            labels = [name.replace("scam_image_burst_", "").replace("_", " ") for name in changed]
            embed.add_field(name="Updated", value=", ".join(labels), inline=False)
        else:
            embed.add_field(name="Updated", value="No changes; showing current config.", inline=False)
        return embed

    def _image_burst_setting_attribute(self, setting_name: str) -> str:
        return {
            "scam_image_burst_scan_enabled": "image_burst_scan_enabled",
            "scam_image_burst_window_seconds": "image_burst_window_seconds",
            "scam_image_burst_delete_messages": "image_burst_delete_messages",
            "scam_image_burst_timeout_enabled": "image_burst_timeout_enabled",
            "scam_image_burst_timeout_seconds": "image_burst_timeout_seconds",
            "scam_image_burst_dm_security_notice": "image_burst_dm_security_notice",
        }[setting_name]

    def _coerce_bool(self, value, default: bool) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.lower() == "true"
        return default

    def _coerce_int(self, value, default: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    async def _build_image_timeline_report(
        self,
        guild: discord.Guild,
        *,
        requester: discord.Member,
        user: Optional[discord.Member],
        minutes: int,
        per_channel_limit: int,
        include_ignored: bool,
    ) -> discord.Embed:
        now = datetime.now(timezone.utc)
        since = now - timedelta(minutes=minutes)
        bot_member = guild.me
        entries = []
        scanned_channels = 0
        skipped_channels = 0

        for channel in guild.text_channels:
            if not include_ignored and channel.id in self.image_burst_ignored_channel_ids:
                continue
            if bot_member:
                permissions = channel.permissions_for(bot_member)
                if not permissions.view_channel or not permissions.read_message_history:
                    skipped_channels += 1
                    continue
            requester_permissions = channel.permissions_for(requester)
            if not requester_permissions.view_channel or not requester_permissions.read_message_history:
                skipped_channels += 1
                continue
            try:
                async for message in channel.history(limit=per_channel_limit, after=since, oldest_first=False):
                    if user and message.author.id != user.id:
                        continue
                    for attachment in message_attachments(message):
                        content_type = (getattr(attachment, "content_type", None) or "").lower()
                        if not self.manager.is_supported_image(attachment.filename) and not content_type.startswith("image/"):
                            continue
                        entries.append(
                            {
                                "created_at": message.created_at,
                                "author_id": str(message.author.id),
                                "author": message.author,
                                "channel_id": str(channel.id),
                                "channel": channel,
                                "message": message,
                                "filename": attachment.filename,
                                "size": int(getattr(attachment, "size", 0) or 0),
                                "width": getattr(attachment, "width", None),
                                "height": getattr(attachment, "height", None),
                                "content_type": content_type or "unknown",
                            }
                        )
                scanned_channels += 1
            except discord.Forbidden:
                skipped_channels += 1
            except discord.HTTPException as e:
                skipped_channels += 1
                logger.warning("Could not inspect image timeline history for %s: %s", channel, e)

        entries.sort(key=lambda item: item["created_at"])
        previous_entry = None
        for entry in entries:
            entry["delta_seconds"] = None
            if previous_entry:
                entry["delta_seconds"] = max(
                    (entry["created_at"] - previous_entry["created_at"]).total_seconds(),
                    0,
                )
            previous_entry = entry
        title = "Image Timeline"
        description = f"{minutes} minutes across server channels"
        if user:
            description = f"{user.mention} image posts in the last {minutes} minutes"
        embed = discord.Embed(title=title, description=description, color=discord.Color.blurple())
        embed.add_field(
            name="Scope",
            value=(
                f"Images: `{len(entries)}`\n"
                f"Channels scanned: `{scanned_channels}`\n"
                f"Channels skipped: `{skipped_channels}`\n"
                f"Ignored channels: `{'included' if include_ignored else 'excluded'}`"
            ),
            inline=True,
        )
        embed.add_field(
            name="Unique",
            value=(
                f"Users: `{len({entry['author_id'] for entry in entries})}`\n"
                f"Channels: `{len({entry['channel_id'] for entry in entries})}`\n"
                f"Files: `{len({entry['filename'] for entry in entries})}`"
            ),
            inline=True,
        )

        if not entries:
            embed.add_field(name="Timeline", value="No image attachments found.", inline=False)
            return embed

        timeline_lines = []
        for entry in entries[-12:]:
            delta = "first" if entry["delta_seconds"] is None else f"+{entry['delta_seconds']:.1f}s"
            dimensions = self._format_image_dimensions(entry)
            timeline_lines.append(
                (
                    f"`{delta}` {entry['author'].mention} in {entry['channel'].mention} - "
                    f"`{entry['filename']}` {entry['size']} bytes {dimensions}"
                )
            )
        embed.add_field(name="Timeline", value=self._truncate_embed_value("\n".join(timeline_lines)), inline=False)

        metadata_lines = self._image_timeline_metadata_groups(entries)
        if metadata_lines:
            embed.add_field(
                name="Repeated Metadata",
                value=self._truncate_embed_value("\n".join(metadata_lines)),
                inline=False,
            )

        burst_lines = self._image_timeline_burst_candidates(entries)
        if burst_lines:
            embed.add_field(
                name="Burst Candidates",
                value=self._truncate_embed_value("\n".join(burst_lines)),
                inline=False,
            )

        latest = entries[-1]["message"]
        embed.add_field(name="Latest Image", value=f"[Open message]({latest.jump_url})", inline=True)
        return embed

    def _format_image_dimensions(self, entry: dict) -> str:
        if entry.get("width") and entry.get("height"):
            return f"{entry['width']}x{entry['height']}"
        return "unknown-size"

    def _image_timeline_metadata_groups(self, entries: list[dict]) -> list[str]:
        groups = {}
        for entry in entries:
            key = (
                entry.get("size"),
                entry.get("width"),
                entry.get("height"),
                entry.get("content_type"),
            )
            groups.setdefault(key, []).append(entry)

        lines = []
        for key, group in sorted(groups.items(), key=lambda item: len(item[1]), reverse=True):
            if len(group) < 2:
                continue
            channel_count = len({entry["channel_id"] for entry in group})
            if channel_count < 2:
                continue
            size, width, height, content_type = key
            dimensions = f"{width}x{height}" if width and height else "unknown-size"
            lines.append(
                f"`{len(group)}` images in `{channel_count}` channels - {size} bytes {dimensions} `{content_type}`"
            )
            if len(lines) >= 5:
                break
        return lines

    def _image_timeline_burst_candidates(self, entries: list[dict]) -> list[str]:
        lines = []
        by_user = {}
        for entry in entries:
            by_user.setdefault(entry["author_id"], []).append(entry)

        for user_entries in by_user.values():
            user_entries.sort(key=lambda item: item["created_at"])
            for start_index, start in enumerate(user_entries):
                window = [
                    entry
                    for entry in user_entries[start_index:]
                    if (entry["created_at"] - start["created_at"]).total_seconds() <= self.image_burst_window_seconds
                ]
                channel_count = len({entry["channel_id"] for entry in window})
                if len(window) >= self.cross_channel_threshold and channel_count >= self.cross_channel_threshold:
                    span = (window[-1]["created_at"] - window[0]["created_at"]).total_seconds()
                    lines.append(
                        (
                            f"{start['author'].mention}: `{len(window)}` images across "
                            f"`{channel_count}` channels in `{span:.1f}s`"
                        )
                    )
                    break
            if len(lines) >= 5:
                break
        return lines

    def _truncate_embed_value(self, value: str, limit: int = 1024) -> str:
        if len(value) <= limit:
            return value
        return value[: limit - 3] + "..."

    async def scan_message(
        self,
        message: discord.Message,
        force_delete: Optional[bool] = None,
        alert_on_burst: bool = True,
        burst_eligible: bool = True,
    ) -> bool:
        attachments = message_attachments(message)
        if not self.enabled or not attachments:
            return False

        images = [
            attachment
            for attachment in attachments
            if attachment.size <= self.max_attachment_bytes
            and self.manager.is_supported_image(attachment.filename)
        ]
        if not images:
            return False
        # One line per scanned message. Without it a scan that never finished
        # looked exactly like a scan that found nothing.
        logger.info(
            "Scam scan: %d image(s) from %s (%s) in #%s, message %s",
            len(images),
            message.author,
            message.author.id,
            getattr(message.channel, "name", message.channel.id),
            message.id,
        )

        # Every image is checked against the blocklist before any burst
        # bookkeeping, so a known scam image is acted on even when it is not
        # the first one in the message and the burst check is slow.
        unmatched = []
        for attachment in images:
            body, match = await self._read_and_match(message, attachment)
            if body is None:
                continue
            if match:
                return await self._handle_signature_match(
                    message, attachment, body, match, force_delete, alert_on_burst, burst_eligible
                )
            unmatched.append(attachment)

        if alert_on_burst and burst_eligible:
            for attachment in unmatched:
                try:
                    await asyncio.wait_for(
                        self._maybe_send_repeated_image_burst_alert(message, attachment),
                        self.burst_check_timeout_seconds,
                    )
                except asyncio.TimeoutError:
                    logger.error(
                        "Scam scan: burst check for %s in message %s timed out after %ss",
                        attachment.filename,
                        message.id,
                        self.burst_check_timeout_seconds,
                    )
        return False

    async def _read_and_match(self, message: discord.Message, attachment):
        """``(body, match)`` for one attachment; ``body`` is None if it could not be read.

        Both steps are bounded: a download or database call that never returns
        used to hold the whole scan open forever without a word in the log.
        """
        try:
            body = await asyncio.wait_for(attachment.read(use_cached=True), self.scan_step_timeout_seconds)
        except (discord.HTTPException, asyncio.TimeoutError) as e:
            logger.warning(
                "Scam scan: could not read %s from message %s: %s",
                attachment.filename,
                message.id,
                type(e).__name__ if isinstance(e, asyncio.TimeoutError) else e,
            )
            return None, None
        try:
            match = await asyncio.wait_for(
                asyncio.to_thread(self.manager.find_match, attachment.filename, body, self.dhash_distance),
                self.scan_step_timeout_seconds,
            )
        except asyncio.TimeoutError:
            logger.error(
                "Scam scan: blocklist lookup for %s in message %s timed out after %ss",
                attachment.filename,
                message.id,
                self.scan_step_timeout_seconds,
            )
            match = None
        return body, match

    async def _handle_signature_match(
        self,
        message: discord.Message,
        attachment,
        body: bytes,
        match,
        force_delete: Optional[bool],
        alert_on_burst: bool,
        burst_eligible: bool,
    ) -> bool:
        logger.warning(
            "Scam image match kind=%s label=%s user=%s (%s) channel=%s attachment=%s",
            match.kind,
            match.label,
            message.author,
            message.author.id,
            getattr(message.channel, "name", message.channel.id),
            attachment.filename,
        )
        detection_id = await asyncio.to_thread(
            self.manager.record_detection,
            message,
            attachment,
            match,
            burst_eligible=burst_eligible,
        )
        should_delete = self.delete_matches if force_delete is None else force_delete
        deleted = False
        delete_error = None
        # Copied from the bytes already in hand, before the delete below
        # takes the original out of reach.
        image_files, image_url = await self._build_alert_image_files(message, attachment, body)

        if should_delete:
            try:
                await message.delete()
                deleted = True
                await asyncio.to_thread(
                    self.manager.update_detection_delete_result,
                    detection_id,
                    deleted=True,
                    delete_error=None,
                )
            except discord.Forbidden:
                delete_error = "missing Manage Messages permission"
                await asyncio.to_thread(
                    self.manager.update_detection_delete_result,
                    detection_id,
                    deleted=False,
                    delete_error=delete_error,
                )
            except discord.HTTPException as e:
                delete_error = str(e)
                await asyncio.to_thread(
                    self.manager.update_detection_delete_result,
                    detection_id,
                    deleted=False,
                    delete_error=delete_error,
                )
        else:
            delete_error = "auto-delete disabled"

        await self._send_detection_log(
            message,
            attachment,
            match,
            deleted=deleted,
            delete_error=delete_error,
            image_files=image_files,
            image_url=image_url,
        )
        if alert_on_burst:
            await self._maybe_send_cross_channel_alert(message, attachment, body)
        return True

    def _image_burst_metadata_key(self, attachment) -> tuple:
        filename = getattr(attachment, "filename", "") or ""
        extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        return (
            extension,
            int(getattr(attachment, "size", 0) or 0),
            getattr(attachment, "width", None),
            getattr(attachment, "height", None),
            getattr(attachment, "content_type", None),
        )

    async def _maybe_send_repeated_image_burst_alert(self, message: discord.Message, attachment):
        if not message.guild:
            return
        await self._load_image_burst_settings(message.guild)
        if (
            not self.image_burst_scan_enabled
            or not self.manager.is_supported_image(attachment.filename)
            or message.channel.id in self.image_burst_ignored_channel_ids
            or self.cross_channel_threshold <= 1
            or self.image_burst_window_seconds <= 0
        ):
            return

        now = datetime.utcnow()
        window_start = now - timedelta(seconds=self.image_burst_window_seconds)
        self._image_burst_entries = [
            entry for entry in self._image_burst_entries if entry["created_at"] >= window_start
        ]

        confirmation_key = (str(message.guild.id), str(message.author.id))
        metadata_key = self._image_burst_metadata_key(attachment)
        # Suppression is per image, not per user. Keyed on the user alone it
        # muted every later burst from that account for ten minutes, including
        # the deletion and the timeout, so someone who simply switched images
        # got a free run.
        suppression_key = confirmation_key + (metadata_key,)
        if self._is_image_burst_suppressed(suppression_key, now):
            logger.info(
                "Skipping repeated image burst check for %s: this image was already handled recently",
                message.author,
            )
            return
        if confirmation_key in self._image_burst_confirmation_keys:
            return

        attachment_id = str(getattr(attachment, "id", attachment.filename))
        message_id = str(message.id)
        if any(
            cached["guild_id"] == confirmation_key[0]
            and cached["user_id"] == confirmation_key[1]
            and cached.get("message_id") == message_id
            and cached.get("attachment_id") == attachment_id
            for cached in self._image_burst_entries
        ):
            return

        entry = {
            "created_at": now,
            "guild_id": confirmation_key[0],
            "user_id": confirmation_key[1],
            "user_name": str(message.author),
            "channel_id": str(message.channel.id),
            "message_id": message_id,
            "attachment_id": attachment_id,
            "attachment_name": attachment.filename,
            "attachment_size": attachment.size,
            "metadata_key": metadata_key,
            "message": message,
            "attachment": attachment,
        }
        self._image_burst_entries.append(entry)

        candidates = [
            cached
            for cached in self._image_burst_entries
            if cached["guild_id"] == entry["guild_id"]
            and cached["user_id"] == entry["user_id"]
        ]
        channel_ids = {cached["channel_id"] for cached in candidates}
        if len(channel_ids) < self.cross_channel_threshold:
            return

        self._image_burst_confirmation_keys.add(confirmation_key)
        try:
            confirmed_entries, match_kind = await self._confirm_repeated_image_entries(
                self._prioritize_image_burst_candidates(candidates, metadata_key)
            )
            confirmed_channel_ids = []
            for confirmed in confirmed_entries:
                channel_id = confirmed.get("channel_id")
                if channel_id and channel_id not in confirmed_channel_ids:
                    confirmed_channel_ids.append(channel_id)
            if len(confirmed_channel_ids) < self.cross_channel_threshold:
                return

            # Copy the image before the response deletes the originals, then act
            # on the burst. Enforcement deliberately runs before, and regardless
            # of, the alert: an unset log channel, a send failure, or the alert
            # cooldown used to abort the whole thing, so a burst raised while a
            # previous alert was still cooling down was neither deleted nor
            # timed out and nothing said so.
            image_files, image_url = await self._build_alert_image_files(message, attachment)
            action_results = await self._apply_repeated_image_burst_actions(message, confirmed_entries)
            logger.warning(
                "Repeated image burst by %s (%s) across %d channels [%s]: %s",
                message.author,
                message.author.id,
                len(confirmed_channel_ids),
                match_kind,
                "; ".join(action_results),
            )

            try:
                await self._send_image_burst_alert(
                    message,
                    confirmed_entries,
                    confirmed_channel_ids,
                    match_kind=match_kind,
                    action_results=action_results,
                    image_files=image_files,
                    image_url=image_url,
                    subject=self._burst_subject(confirmed_entries),
                )
            finally:
                self._suppress_image_burst_user(suppression_key)
                self._clear_image_burst_entries(confirmation_key)
        finally:
            self._image_burst_confirmation_keys.discard(confirmation_key)

    async def _send_image_burst_alert(
        self,
        message: discord.Message,
        confirmed_entries: list[dict],
        confirmed_channel_ids: list[str],
        *,
        match_kind: str,
        action_results: list[str],
        image_files: list,
        image_url: Optional[str],
        subject: Optional[str] = None,
    ) -> None:
        """Post the burst alert for moderators.

        Best effort by design. The burst has already been acted on by the time
        this runs, so every early return here costs a notification and nothing
        more.
        """
        log_channel = await self._get_moderation_log_channel(message.guild)
        if not log_channel:
            logger.warning(
                "No moderation log channel set, so the repeated image burst alert for %s was not posted",
                message.author,
            )
            return

        reservation_token = await asyncio.to_thread(
            self.manager.reserve_cross_channel_alert,
            guild_id=str(message.guild.id),
            user_id=str(message.author.id),
            user_name=str(message.author),
            channel_ids=confirmed_channel_ids,
            message_ids=[
                str(confirmed.get("message_id"))
                for confirmed in confirmed_entries
                if confirmed.get("message_id")
            ],
            threshold=self.cross_channel_threshold,
            window_seconds=self.image_burst_window_seconds,
            cooldown_minutes=self.cross_channel_alert_cooldown_minutes,
            alert_kind="repeated_image_burst",
            subject=subject,
        )
        if not reservation_token:
            logger.info(
                "Repeated image burst alert for %s suppressed: this image already alerted "
                "within the %s minute cooldown",
                message.author,
                self.cross_channel_alert_cooldown_minutes,
            )
            return

        embed = image_burst_alert_embed(
            message,
            confirmed_entries,
            threshold=self.cross_channel_threshold,
            window_seconds=self.image_burst_window_seconds,
            match_kind=match_kind,
            actions=action_results,
            image_url=image_url,
        )
        review_role_id = await self._get_review_role_id(message.guild)
        content = f"<@&{review_role_id}> Repeated image burst detected" if review_role_id else None
        event = AlertEvent(
            context="repeated image burst",
            severity=BURST_SEVERITY,
            embed=embed,
            line=image_burst_timeline_line(
                len(confirmed_channel_ids),
                match_kind,
                action_results,
                when=datetime.now(timezone.utc),
            ),
            content=content,
            files=image_files,
        )
        if not await self._publish_alert(message, log_channel, event):
            await self._release_alert_reservation(message, reservation_token)
            return

        await asyncio.to_thread(
            self.manager.mark_cross_channel_alert_sent,
            str(message.guild.id),
            str(message.author.id),
            reservation_token,
            alert_kind="repeated_image_burst",
        )

    async def _release_alert_reservation(self, message: discord.Message, reservation_token) -> None:
        await asyncio.to_thread(
            self.manager.release_cross_channel_alert_reservation,
            str(message.guild.id),
            str(message.author.id),
            reservation_token,
            alert_kind="repeated_image_burst",
        )

    async def _apply_repeated_image_burst_actions(self, message: discord.Message, entries: list[dict]) -> list[str]:
        results = []
        # The owner is spared the timeout, never the cleanup. Muting the person
        # who administers the bot is how you lose the ability to fix it, but a
        # compromised owner account is the scam vector, not an exception to it,
        # so its images still get deleted.
        author_is_owner = await self.bot.is_owner(message.author)
        if self.image_burst_timeout_enabled:
            if not isinstance(message.author, discord.Member):
                results.append("Timeout skipped: author is not a guild member")
            elif author_is_owner:
                results.append("Timeout skipped: bot owner")
            else:
                timeout_seconds = max(int(self.image_burst_timeout_seconds or 0), 1)
                timeout_until = datetime.now(timezone.utc) + timedelta(seconds=timeout_seconds)
                try:
                    await message.author.edit(
                        timed_out_until=timeout_until,
                        reason="Repeated image burst detected",
                    )
                    results.append(f"Timed out for {timeout_seconds} seconds")
                except discord.Forbidden:
                    results.append("Timeout failed: missing permission or role hierarchy")
                except discord.HTTPException as e:
                    results.append(f"Timeout failed: {e}")
        else:
            results.append("Timeout disabled")

        if self.image_burst_delete_messages:
            deleted = 0
            failed = 0
            seen_message_ids = set()
            for entry in entries:
                entry_message = entry.get("message")
                message_id = entry.get("message_id")
                if not entry_message or message_id in seen_message_ids:
                    continue
                seen_message_ids.add(message_id)
                try:
                    await entry_message.delete()
                    deleted += 1
                except discord.NotFound:
                    deleted += 1
                except (discord.Forbidden, discord.HTTPException):
                    failed += 1
            results.append(f"Deleted {deleted} burst messages" if failed == 0 else f"Deleted {deleted} burst messages; failed {failed}")
        else:
            results.append("Message deletion disabled")

        if self.image_burst_dm_security_notice:
            try:
                action_text = "temporarily restricted"
                if not self.image_burst_timeout_enabled:
                    action_text = "flagged for moderator review"
                embed = discord.Embed(
                    title="Account Security Notice",
                    description=(
                        f"Your account was {action_text} in **{message.guild.name}** because it posted "
                        "the same or visually similar image across multiple channels in a short period."
                    ),
                    color=discord.Color.orange(),
                    timestamp=datetime.utcnow(),
                )
                embed.add_field(
                    name="If this was not you",
                    value=(
                        "Change your Discord password, enable 2FA, review authorized apps, "
                        "and contact the server moderators after your account is secure."
                    ),
                    inline=False,
                )
                if self.image_burst_timeout_enabled:
                    embed.add_field(name="Timeout", value=f"{self.image_burst_timeout_seconds}s", inline=True)
                embed.set_footer(text="This is an automated anti-scam safety action.")
                await message.author.send(embed=embed)
                results.append("Security DM sent")
            except discord.Forbidden:
                results.append("Security DM skipped: DMs disabled")
            except discord.HTTPException as e:
                results.append(f"Security DM failed: {e}")
        else:
            results.append("Security DM disabled")

        return results

    def _burst_subject(self, confirmed_entries: list[dict]) -> Optional[str]:
        """What this burst was about, for the per-image alert cooldown.

        The signature hash of the offending image, so a scammer who rotates
        images raises one alert per image instead of one per ten minutes.
        """
        for entry in confirmed_entries:
            signature = entry.get("signature")
            if signature is not None:
                return signature.sha256
        return None

    def _prioritize_image_burst_candidates(self, candidates: list[dict], metadata_key: tuple) -> list[dict]:
        same_metadata = [entry for entry in candidates if entry.get("metadata_key") == metadata_key]
        other_metadata = [entry for entry in candidates if entry.get("metadata_key") != metadata_key]
        selected = same_metadata[-25:]
        remaining = 25 - len(selected)
        if remaining > 0:
            selected.extend(other_metadata[-remaining:])
        return selected

    def _is_image_burst_suppressed(self, confirmation_key: tuple, now: datetime) -> bool:
        for key, suppressed_until in list(self._image_burst_suppressed_until.items()):
            if suppressed_until <= now:
                self._image_burst_suppressed_until.pop(key, None)
        suppressed_until = self._image_burst_suppressed_until.get(confirmation_key)
        if not suppressed_until:
            return False
        return True

    def _suppress_image_burst_user(self, confirmation_key: tuple):
        seconds = max(self.cross_channel_alert_cooldown_minutes, 1) * 60
        self._image_burst_suppressed_until[confirmation_key] = datetime.utcnow() + timedelta(seconds=seconds)

    def _clear_image_burst_entries(self, confirmation_key: tuple):
        guild_id, user_id = confirmation_key
        self._image_burst_entries = [
            entry
            for entry in self._image_burst_entries
            if entry.get("guild_id") != guild_id or entry.get("user_id") != user_id
        ]

    async def _confirm_repeated_image_entries(self, candidates: list[dict]) -> tuple[list[dict], str]:
        readable = []
        for entry in candidates:
            if "signature" not in entry:
                try:
                    body = await entry["attachment"].read(use_cached=True)
                    entry["signature"] = await asyncio.to_thread(
                        self.manager.build_signature,
                        body,
                        "repeated image burst",
                    )
                except Exception as e:
                    # Broad on purpose: PIL signals a malformed PNG chunk with
                    # a bare SyntaxError. One unreadable image should cost that
                    # image, not the confirmation of the whole burst.
                    logger.warning(
                        "Skipping %s while confirming a burst: %s: %s",
                        entry.get("attachment_name"),
                        type(e).__name__,
                        e,
                    )
                    continue
            readable.append(entry)

        exact_groups = {}
        for entry in readable:
            exact_groups.setdefault(entry["signature"].sha256, []).append(entry)
        for group in exact_groups.values():
            if len({entry["channel_id"] for entry in group}) >= self.cross_channel_threshold:
                return group, "Exact SHA-256"

        for seed in readable:
            similar = []
            for entry in readable:
                distance = self.manager.hamming_distance(seed["signature"].dhash, entry["signature"].dhash)
                if distance <= self.dhash_distance:
                    similar.append(entry)
            if len({entry["channel_id"] for entry in similar}) >= self.cross_channel_threshold:
                return similar, f"dHash distance <= {self.dhash_distance}"

        return [], ""

    def _get_moderation_manager(self):
        leaderboard_manager = getattr(self.bot, "leaderboard_manager", None)
        return getattr(leaderboard_manager, "moderation_manager", None) if leaderboard_manager else None

    async def _build_alert_image_files(self, message, attachment, body: Optional[bytes] = None):
        """Copies of every image the flagged message carried.

        A spam message often holds several images at once, and the alert is
        only useful if it shows what was actually posted, so all of them are
        copied — the one that tripped detection first, since that is the one
        the embed displays.

        Returns ``(files, url)``: the files to upload, and the embed image URL
        for the first of them.
        """
        attachments = [attachment] if attachment is not None else []
        for other in message_attachments(message):
            if other is not attachment and getattr(other, "id", None) != getattr(attachment, "id", None):
                attachments.append(other)

        files = []
        primary_url = None
        for index, candidate in enumerate(attachments[: self.max_alert_images]):
            # Only the triggering attachment has its bytes already read.
            image_file, image_url = await self._build_alert_image_file(
                candidate,
                body if candidate is attachment else None,
                index=index,
            )
            if image_file is not None:
                files.append(image_file)
            if index == 0:
                primary_url = image_url
        return files, primary_url

    async def _build_alert_image_file(self, attachment, body: Optional[bytes] = None, *, index: int = 0):
        """A copy of the flagged image to hang off the alert itself.

        The original is deleted moments later, so the alert keeps its own copy.
        That copy is what the alert's Image button shows, and what "Add to scam
        list" hashes into a signature.

        Pass ``body`` when the bytes are already in hand — the scan path has
        just read them to hash the image, and re-downloading risks racing the
        deletion.

        Returns ``(file, url)`` where the URL is what the embed should show:
        ``attachment://`` pointing at the copy when there is one, otherwise the
        original CDN link, which keeps working for as long as the original
        message does. Every failure to copy is logged with its reason, because
        a silently pictureless alert cannot be told apart from a broken one.
        """
        if attachment is None:
            logger.warning("No attachment to copy onto the alert")
            return None, None

        fallback_url = getattr(attachment, "url", None)
        if getattr(attachment, "size", 0) > self.max_attachment_bytes:
            logger.warning(
                "Flagged image %s is %s bytes, over the %s byte copy limit",
                attachment.filename,
                attachment.size,
                self.max_attachment_bytes,
            )
            return None, fallback_url
        if not self.manager.is_supported_image(attachment.filename):
            logger.warning("Flagged image %s is not a supported image type", attachment.filename)
            return None, fallback_url

        if body is None:
            # The direct URL is signed and can expire; proxy_url (use_cached)
            # survives that, so try both before giving up on the picture.
            for use_cached in (False, True):
                try:
                    body = await attachment.read(use_cached=use_cached)
                    break
                except Exception as e:
                    logger.warning(
                        "Could not download the flagged image %s (use_cached=%s): %s: %s",
                        attachment.filename,
                        use_cached,
                        type(e).__name__,
                        e,
                    )
            if body is None:
                return None, fallback_url

        suffix = Path(attachment.filename).suffix.lower()
        filename = f"flagged-image{suffix}" if index == 0 else f"flagged-image-{index + 1}{suffix}"
        return discord.File(io.BytesIO(body), filename=filename), f"attachment://{filename}"

    def _build_alert_view(self, target_id: int, context: str):
        """Ban / kick / timeout / dismiss buttons for an alert.

        Returns None when the moderation layer is unavailable, so an alert is
        still posted (without buttons) rather than being lost entirely.
        """
        if getattr(self.bot, "mod_actions", None) is None:
            return None
        try:
            from views.mod_action_view import AlertActionView
            return AlertActionView(self.bot, target_id, context)
        except Exception as e:
            logger.warning("Could not build alert action view: %s", e)
            return None

    def alert_lock(self, guild_id: int, user_id: int) -> asyncio.Lock:
        """Serializes every write to one user's alert message.

        A spam run posts to several channels within a second or two, and each
        message is scanned concurrently; without this they would all find no
        open alert and post one each. The alert buttons take it too, so a
        moderator closing the alert and a merge cannot overwrite each other.
        """
        return self._alert_locks.setdefault((int(guild_id), int(user_id)), asyncio.Lock())

    async def _publish_alert(self, message: discord.Message, log_channel, event: AlertEvent) -> bool:
        """Post an alert, or fold it into the one already open for this user.

        Within ``alert_merge_minutes`` of a user's first alert, everything
        else about them edits that message instead of posting a new one, and
        edits ping nobody. The exception is the first alert that pings: if the
        open one went up quietly (a lone scam match does), it is sent again
        with the ping, because an edit cannot notify anyone, and the quiet
        copy is deleted. Once a moderator resolves or dismisses the alert, or
        it is deleted, the next one starts afresh.

        Returns whether the alert reached the channel in either form.
        """
        key = (message.guild.id, message.author.id)
        self._prune_alert_incidents()
        async with self.alert_lock(*key):
            incident, alert_message = await self._open_alert_incident(key, log_channel)
            if incident is not None:
                if event.content and not incident.pinged:
                    merged = await self._repost_alert(incident, alert_message, event, log_channel, message.author.id)
                else:
                    merged = await self._merge_alert(incident, alert_message, event)
                if merged:
                    return True
            return await self._send_new_alert(key, log_channel, event, message.author.id)

    def _prune_alert_incidents(self) -> None:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=self.alert_merge_minutes)
        for key, incident in list(self._alert_incidents.items()):
            if incident.started_at < cutoff:
                del self._alert_incidents[key]
        # A held lock is never dropped, so nobody ends up holding a lock
        # that a later caller no longer shares.
        for key, lock in list(self._alert_locks.items()):
            if key not in self._alert_incidents and not lock.locked():
                del self._alert_locks[key]

    async def _open_alert_incident(self, key: tuple, log_channel):
        """The user's alert if it can still take more, fetched fresh, else (None, None)."""
        incident = self._alert_incidents.get(key)
        if incident is None:
            return None, None
        expired = datetime.now(timezone.utc) - incident.started_at > timedelta(minutes=self.alert_merge_minutes)
        if expired or incident.channel_id != log_channel.id:
            self._alert_incidents.pop(key, None)
            return None, None
        try:
            alert_message = await log_channel.fetch_message(incident.message_id)
        except discord.HTTPException as e:
            # Deleted by a moderator, most likely. Either way there is nothing
            # left to edit.
            logger.info("Open scam alert %s is gone (%s); posting a new one", incident.message_id, e)
            self._alert_incidents.pop(key, None)
            return None, None
        if alert_is_closed(alert_message):
            self._alert_incidents.pop(key, None)
            return None, None
        return incident, alert_message

    async def _send_new_alert(self, key: tuple, log_channel, event: AlertEvent, user_id: int) -> bool:
        # This is also the fallback after a failed merge or repost, whose
        # upload already read the files to the end. Rewind them, or the hashes
        # below are all of b"" and the alert goes out with empty images.
        for image_file in event.files:
            image_file.reset()
        # Hashed before sending, which leaves the file read to the end.
        digests = {self._file_digest(image_file) for image_file in event.files}
        # Ban / kick / timeout buttons so a moderator can act straight from
        # the alert instead of copying the ID into a command.
        send_kwargs = {
            "content": event.content,
            "embed": event.embed,
            "view": self._build_alert_view(user_id, event.context),
        }
        if event.files:
            send_kwargs["files"] = event.files
        try:
            alert_message = await log_channel.send(**send_kwargs)
        except discord.Forbidden:
            logger.warning("Missing permission to send %s alert in %s", event.context, log_channel)
            return False
        except discord.HTTPException as e:
            logger.warning("Could not send %s alert: %s", event.context, e)
            return False

        self._alert_incidents[key] = AlertIncident(
            channel_id=log_channel.id,
            message_id=alert_message.id,
            started_at=datetime.now(timezone.utc),
            pinged=bool(event.content),
            events=[dataclasses.replace(event, files=[])],
            image_digests=digests,
        )
        return True

    async def _merge_alert(self, incident: AlertIncident, alert_message, event: AlertEvent) -> bool:
        """Edit ``event`` into the open alert, adding any images it lacks."""
        events = incident.events + [event]
        existing_image = self._embed_image_url(alert_message.embeds[0] if alert_message.embeds else None)
        new_images = self._fresh_alert_images(
            incident, event.files, [attachment.filename for attachment in alert_message.attachments]
        )
        # With the new images first; if the upload is refused (too large,
        # most likely), the timeline still gets its line without them.
        for images in ([new_images, []] if new_images else [[]]):
            image_url = existing_image or (images[0][1].uri if images else None)
            edit_kwargs = {"embed": self._incident_embed(events, image_url)}
            if images:
                edit_kwargs["attachments"] = [*alert_message.attachments, *(f for _, f in images)]
            try:
                await alert_message.edit(**edit_kwargs)
            except discord.HTTPException as e:
                logger.warning("Could not merge %s into scam alert %s: %s", event.context, alert_message.id, e)
                continue
            incident.events.append(dataclasses.replace(event, files=[]))
            incident.image_digests.update(digest for digest, _ in images)
            return True
        return False

    async def _repost_alert(
        self,
        incident: AlertIncident,
        alert_message,
        event: AlertEvent,
        log_channel,
        user_id: int,
    ) -> bool:
        """Send the open alert again, merged and with a ping, then drop the old one."""
        carried = []
        for attachment in alert_message.attachments:
            try:
                carried.append(await attachment.to_file())
            except discord.HTTPException as e:
                logger.warning("Could not carry %s over to the reposted alert: %s", attachment.filename, e)
        new_images = self._fresh_alert_images(incident, event.files, [image_file.filename for image_file in carried])
        files = carried + [image_file for _, image_file in new_images]

        send_kwargs = {
            "content": event.content,
            "embed": self._incident_embed(incident.events + [event], files[0].uri if files else None),
            "view": self._build_alert_view(user_id, event.context),
        }
        if files:
            send_kwargs["files"] = files
        try:
            reposted = await log_channel.send(**send_kwargs)
        except discord.HTTPException as e:
            logger.warning("Could not repost scam alert %s with its ping: %s", alert_message.id, e)
            return False
        try:
            await alert_message.delete()
        except discord.HTTPException as e:
            logger.warning("Could not delete superseded scam alert %s: %s", alert_message.id, e)

        incident.message_id = reposted.id
        incident.pinged = True
        incident.events.append(dataclasses.replace(event, files=[]))
        incident.image_digests.update(digest for digest, _ in new_images)
        return True

    def _incident_embed(self, events: list[AlertEvent], image_url: Optional[str]) -> discord.Embed:
        headline = max(reversed(events), key=lambda event: event.severity)
        if image_url is None:
            # No copy survived anywhere; an original CDN link is better than nothing.
            image_url = next(
                (url for url in (self._embed_image_url(event.embed) for event in events) if url),
                None,
            )
        return merged_alert_embed(
            headline.embed,
            [event.line for event in events],
            image_url=image_url,
            updated_at=datetime.now(timezone.utc),
        )

    @staticmethod
    def _embed_image_url(embed: Optional[discord.Embed]) -> Optional[str]:
        """The embed's image if it is a real link, not an attachment:// reference."""
        url = embed.image.url if embed is not None and embed.image else None
        return url if url and url.startswith("https://") else None

    def _fresh_alert_images(self, incident: AlertIncident, files: list, existing_names: list[str]) -> list[tuple]:
        """``(digest, file)`` for each image not already on the alert.

        Renamed clear of the alert's own copies, since every alert names its
        first image flagged-image and two of those on one message would be
        ambiguous.
        """
        fresh = []
        seen = set(incident.image_digests)
        names = set(existing_names)
        for image_file in files:
            if len(names) >= self.max_merged_alert_images:
                break
            digest = self._file_digest(image_file)
            if digest in seen:
                continue
            seen.add(digest)
            suffix = Path(image_file.filename).suffix
            number = len(names) + 1
            while f"flagged-image-{number}{suffix}" in names:
                number += 1
            image_file.filename = f"flagged-image-{number}{suffix}"
            names.add(image_file.filename)
            fresh.append((digest, image_file))
        return fresh

    @staticmethod
    def _file_digest(image_file: discord.File) -> str:
        position = image_file.fp.tell()
        digest = hashlib.sha256(image_file.fp.read()).hexdigest()
        image_file.fp.seek(position)
        return digest

    async def _get_moderation_log_channel(self, guild: discord.Guild):
        moderation_manager = self._get_moderation_manager()
        if not moderation_manager:
            return None
        try:
            log_channel_id = await moderation_manager.get_moderation_log_channel_id(str(guild.id))
        except Exception as e:
            logger.warning("Could not read moderation log channel for scam image detection: %s", e)
            return None
        return guild.get_channel(log_channel_id) if log_channel_id else None

    async def _get_review_role_id(self, guild: discord.Guild):
        moderation_manager = self._get_moderation_manager()
        if moderation_manager:
            try:
                role_id = await moderation_manager.get_review_role_id(str(guild.id))
                if role_id:
                    return role_id
            except Exception as e:
                logger.warning("Could not read moderation review role for scam image alert: %s", e)
        return getattr(Config, "DEFAULT_MODERATION_REVIEW_ROLE_ID", None)

    async def _send_detection_log(
        self,
        message,
        attachment,
        match,
        *,
        deleted: bool,
        delete_error: Optional[str],
        image_files: Optional[list] = None,
        image_url: Optional[str] = None,
    ):
        if not message.guild:
            return
        log_channel = await self._get_moderation_log_channel(message.guild)
        if not log_channel:
            return
        embed = scam_detection_embed(
            message,
            attachment,
            match,
            deleted=deleted,
            delete_error=delete_error,
            image_url=image_url,
        )
        event = AlertEvent(
            context="scam image detection",
            severity=DETECTION_SEVERITY,
            embed=embed,
            line=detection_timeline_line(message, match, deleted=deleted, when=datetime.now(timezone.utc)),
            files=image_files or [],
        )
        await self._publish_alert(message, log_channel, event)

    async def _maybe_send_cross_channel_alert(
        self,
        message: discord.Message,
        attachment=None,
        body: Optional[bytes] = None,
    ):
        if (
            not message.guild
            or self.cross_channel_threshold <= 1
            or self.cross_channel_window_seconds <= 0
        ):
            return

        now = datetime.utcnow()
        window_start = now - timedelta(seconds=self.cross_channel_window_seconds)
        detections = await asyncio.to_thread(
            self.manager.recent_user_channel_detections,
            str(message.guild.id),
            str(message.author.id),
            window_start,
        )
        channel_ids = []
        for detection in detections:
            channel_id = detection.get("channel_id")
            if channel_id and channel_id not in channel_ids:
                channel_ids.append(channel_id)

        if len(channel_ids) < self.cross_channel_threshold:
            return

        log_channel = await self._get_moderation_log_channel(message.guild)
        if not log_channel:
            return
        image_files, image_url = await self._build_alert_image_files(message, attachment, body)
        embed = scam_cross_channel_alert_embed(
            message,
            detections,
            threshold=self.cross_channel_threshold,
            window_seconds=self.cross_channel_window_seconds,
            image_url=image_url,
        )
        review_role_id = await self._get_review_role_id(message.guild)
        content = f"<@&{review_role_id}> Scam image burst detected" if review_role_id else None
        reservation_token = await asyncio.to_thread(
            self.manager.reserve_cross_channel_alert,
            guild_id=str(message.guild.id),
            user_id=str(message.author.id),
            user_name=str(message.author),
            channel_ids=channel_ids,
            message_ids=[str(detection.get("message_id")) for detection in detections if detection.get("message_id")],
            threshold=self.cross_channel_threshold,
            window_seconds=self.cross_channel_window_seconds,
            cooldown_minutes=self.cross_channel_alert_cooldown_minutes,
        )
        if not reservation_token:
            return

        event = AlertEvent(
            context="scam image burst",
            severity=BURST_SEVERITY,
            embed=embed,
            line=scam_burst_timeline_line(
                len(channel_ids),
                self.cross_channel_window_seconds,
                when=datetime.now(timezone.utc),
            ),
            content=content,
            files=image_files,
        )
        if await self._publish_alert(message, log_channel, event):
            await asyncio.to_thread(
                self.manager.mark_cross_channel_alert_sent,
                str(message.guild.id),
                str(message.author.id),
                reservation_token,
            )
        else:
            await asyncio.to_thread(
                self.manager.release_cross_channel_alert_reservation,
                str(message.guild.id),
                str(message.author.id),
                reservation_token,
            )

    async def add_url_from_modal(self, interaction: discord.Interaction, url: str, label: str):
        await self.add_urls_from_modal(interaction, [url], label)

    async def add_urls_from_modal(self, interaction: discord.Interaction, urls: list[str], label: str):
        """Blocklist every image behind ``urls`` under one label.

        A spam message usually carries several images, and a moderator wants
        the whole set gone, not one of them. One failure does not sink the
        rest — each URL is reported on its own line.
        """
        if not await self.can_manage_scam_images(interaction):
            await interaction.response.send_message("You need moderation permissions.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        added = []
        problems = []
        for index, url in enumerate(urls, start=1):
            body, error = await self._fetch_image_for_signature(url)
            if body is None:
                problems.append(f"Image {index}: {error}")
                continue

            image_label = label if len(urls) == 1 else f"{label} ({index}/{len(urls)})"
            try:
                signature = await asyncio.to_thread(self.manager.build_signature, body, image_label)
            except Exception:
                problems.append(f"Image {index}: not a readable image")
                continue

            await asyncio.to_thread(
                self.manager.add_signature,
                signature,
                source=url,
                added_by_id=interaction.user.id,
                added_by_name=str(interaction.user),
            )
            added.append(signature)

        if len(added) == 1 and not problems:
            await interaction.followup.send(
                embed=signature_embed("Signature Added", added[0]), ephemeral=True
            )
            return

        summary = [f"Added {len(added)} of {len(urls)} images to the scam list."]
        summary.extend(f"`{signature.sha256[:16]}` {signature.label}" for signature in added)
        summary.extend(problems)
        await interaction.followup.send("\n".join(summary), ephemeral=True)

    async def _fetch_image_for_signature(self, url: str) -> tuple[Optional[bytes], Optional[str]]:
        """Download one image for hashing, or explain why it could not be."""
        try:
            await self._validate_fetch_url(url)
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, allow_redirects=False) as response:
                    if response.status != 200:
                        return None, f"could not fetch URL: HTTP {response.status}"

                    content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                    if content_type not in self.allowed_url_content_types:
                        return None, "that URL did not return a supported image type"

                    if response.content_length and response.content_length > self.max_attachment_bytes:
                        return None, "larger than the configured limit"

                    body = await self._read_limited(response)
                    if body is None:
                        return None, "larger than the configured limit"
                    return body, None
        except Exception as e:
            return None, f"could not fetch URL: {e}"

    async def _read_limited(self, response) -> Optional[bytes]:
        """The whole response body, or None if it exceeds the size limit.

        Not ``content.read(limit)``: aiohttp returns *up to* that many bytes,
        which in practice is the first chunk off the socket. Anything bigger
        than one chunk came back truncated, and a truncated image is one PIL
        refuses to open — reported as "that URL did not return a readable
        image" no matter how valid the image actually was.
        """
        body = bytearray()
        async for chunk in response.content.iter_chunked(64 * 1024):
            body.extend(chunk)
            if len(body) > self.max_attachment_bytes:
                return None
        return bytes(body)

    async def _validate_fetch_url(self, url: str):
        parsed = urlparse(url.strip())
        if parsed.scheme.lower() != "https":
            raise ValueError("Only https:// image URLs are allowed.")
        if not parsed.hostname:
            raise ValueError("URL must include a hostname.")

        hostname = parsed.hostname.strip().lower()
        if hostname in {"localhost", "127.0.0.1", "::1"} or hostname.endswith(".localhost") or hostname.endswith(".local"):
            raise ValueError("Local URLs are not allowed.")

        try:
            addresses = [ipaddress.ip_address(hostname)]
        except ValueError:
            loop = asyncio.get_running_loop()
            resolved = await loop.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
            addresses = [ipaddress.ip_address(item[4][0]) for item in resolved]

        for address in addresses:
            if (
                address.is_private
                or address.is_loopback
                or address.is_link_local
                or address.is_multicast
                or address.is_reserved
                or address.is_unspecified
            ):
                raise ValueError("Private or local network URLs are not allowed.")

    async def send_signature_list(
        self,
        interaction: discord.Interaction,
        query: Optional[str] = None,
        active_only: bool = True,
    ):
        rows = await asyncio.to_thread(self.manager.list_signatures, query=query, active_only=active_only, limit=10)
        if not rows:
            responder = interaction.response.send_message if not interaction.response.is_done() else interaction.followup.send
            await responder("No scam image signatures found.", ephemeral=True)
            return

        embed = discord.Embed(title="Scam Image Signatures", color=discord.Color.blurple())
        for row in rows:
            status = "active" if row.get("active") else "disabled"
            embed.add_field(
                name=f"{row.get('label', 'unlabeled')} ({status})",
                value=(
                    f"`{row['sha256'][:16]}...`\n"
                    f"{row.get('bytes', 0)} bytes, {row.get('width', 0)}x{row.get('height', 0)}, "
                    f"dHash `{row.get('dhash', '')}`"
                ),
                inline=False,
            )
        responder = interaction.response.send_message if not interaction.response.is_done() else interaction.followup.send
        await responder(embed=embed, ephemeral=True)

    async def send_recent_detections(self, interaction: discord.Interaction, limit: int = 5):
        rows = await asyncio.to_thread(self.manager.recent_detections, limit=limit)
        if not rows:
            responder = interaction.response.send_message if not interaction.response.is_done() else interaction.followup.send
            await responder("No scam image detections recorded yet.", ephemeral=True)
            return

        embed = discord.Embed(title="Recent Scam Image Detections", color=discord.Color.red())
        for row in rows:
            status = "deleted" if row.get("deleted") else f"not deleted ({row.get('delete_error') or 'unknown'})"
            embed.add_field(
                name=f"{row.get('match_label')} via {row.get('match_kind')}",
                value=f"{row.get('user_name')} in #{row.get('channel_name')} - {status}",
                inline=False,
            )
        responder = interaction.response.send_message if not interaction.response.is_done() else interaction.followup.send
        await responder(embed=embed, ephemeral=True)

    async def _set_signature_active(self, interaction: discord.Interaction, sha256_prefix: str, active: bool):
        if not await self.can_manage_scam_images(interaction):
            await interaction.response.send_message("You need moderation permissions.", ephemeral=True)
            return
        ok, message = await asyncio.to_thread(self.manager.set_signature_active, sha256_prefix, active)
        await interaction.response.send_message(("✅ " if ok else "❌ ") + message, ephemeral=True)
