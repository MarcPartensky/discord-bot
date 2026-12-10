#!/usr/bin/env python
"""Monitor voice channels with automatic join/leave for Hermes role members.

The bot joins a voice channel when a member with the configured voice role
enters, and leaves when no such members remain. While it sits in the channel,
``voice_bridge.VoiceBridge`` records what is said, sends each utterance to the
Hermes voice app (STT -> Hermes -> TTS) and plays the answer back.
"""

import asyncio
import os
import logging

import discord
from discord.ext import commands, tasks

from config.config import masters
from voice_bridge import VoiceBridge

logger = logging.getLogger(__name__)


class VoiceChannel(commands.Cog):
    """Monitor voice channels."""

    def __init__(self, bot: commands.Bot):
        super().__init__()
        self.bot = bot
        # Role that triggers the bot to join/leave voice channel
        self.role = os.environ.get("VOICE_ROLE", "hermes").lower()
        self.color = discord.Color.teal()
        self.notify_channel_id = int(os.environ.get("CHNOTIF", "0")) if os.environ.get("CHNOTIF") else 0
        self.tmp_channel_name = "Temporary"
        # One voice bridge per guild, alive while the bot sits in a channel.
        self.bridges = {}

    def cog_unload(self):
        for bridge in list(self.bridges.values()):
            self.bot.loop.create_task(bridge.stop())
        self.bridges = {}

    # --- role helpers -----------------------------------------------------

    def _member_has_role(self, member: discord.Member) -> bool:
        """Return True if member has the configured voice role (case-insensitive)."""
        return any(r.name.lower() == self.role for r in member.roles)

    # --- voice state events ----------------------------------------------

    @commands.Cog.listener()
    async def on_ready(self):
        """Re-attach after a restart to whoever is already in a channel.

        ``on_voice_state_update`` only fires when someone moves, so a bot
        restart used to leave a lone role holder in a channel with no bridge
        until they left and came back.
        """
        for guild in self.bot.guilds:
            for channel in guild.voice_channels:
                members = [
                    m for m in channel.members
                    if not m.bot and self._member_has_role(m)
                ]
                if len(members) != 1:
                    continue
                logger.info("Rejoin voice channel after start: %s", channel.name)
                await self._connect_to_voice(channel)
                await self._start_bridge(channel, self._default_text_channel(channel))
                break

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ):
        """Detect any changes on voice channels."""
        await self._create_role_if_missing(member.guild)
        if member.bot:
            return

        # Member left a voice channel
        if not after.channel:
            await self._leave_if_alone(member, before)
            return

        # Member joined a voice channel
        if not before.channel:
            await self._join_if_single(member, after)
            return

        # Member moved between channels
        if before.channel != after.channel:
            await self._move_if_single(member, before, after)

    # --- join / leave logic ----------------------------------------------

    async def _create_role_if_missing(self, guild: discord.Guild):
        """Create the voice role if it doesn't already exist."""
        if any(r.name.lower() == self.role for r in guild.roles):
            return
        role = await guild.create_role(name=self.role, colour=self.color)
        for master in masters:
            if member := await guild.fetch_member(master):
                if self._member_has_role(member):
                    await member.add_roles(role)

    async def _join_if_single(self, member: discord.Member, after: discord.VoiceState):
        """If the member is the only non-bot with the voice role, join their channel."""
        channel = after.channel
        # Count non-bot members with the voice role in the channel
        members_with_role = [
            m for m in channel.members
            if not m.bot and self._member_has_role(m)
        ]
        if len(members_with_role) == 1 and members_with_role[0].id == member.id:
            logger.info("Join voice channel: %s (user %s)", channel.name, member.name)
            await self._connect_to_voice(channel)
            await self._start_bridge(channel, self._default_text_channel(channel))

    async def _leave_if_alone(self, member: discord.Member, before: discord.VoiceState):
        """Leave the voice channel if no non-bot member with the voice role remains."""
        channel = before.channel
        # Count non-bot members with the voice role still present
        members_with_role = [
            m for m in channel.members
            if not m.bot and self._member_has_role(m)
        ]
        if len(members_with_role) == 0:
            logger.info("Leave voice channel: %s (no %s role members)", channel.name, self.role)
            await self._stop_bridge(channel.guild)
            await self._disconnect_from_voice()

    async def _move_if_single(self, member: discord.Member,
                              before: discord.VoiceState, after: discord.VoiceState):
        """Handle member moving between channels."""
        vc = discord.utils.get(self.bot.voice_clients, guild=member.guild)
        if vc is not None and vc.channel == before.channel and self._member_has_role(member):
            # Follow the speaker instead of dropping the pipeline.
            await self._stop_bridge(member.guild)
            await vc.move_to(after.channel)
            await self._start_bridge(after.channel, self._default_text_channel(after.channel))
            return
        await self._leave_if_alone(member, before)
        await self._join_if_single(member, after)

    # --- voice connection helpers -----------------------------------------

    async def _connect_to_voice(self, channel: discord.VoiceChannel):
        """Connect the bot to the given voice channel."""
        if self.bot.voice_clients:
            for vc in self.bot.voice_clients:
                if vc.guild == channel.guild:
                    await vc.move_to(channel)
                    return
        await channel.connect()

    async def _disconnect_from_voice(self):
        """Disconnect the bot from any voice channel."""
        for vc in self.bot.voice_clients:
            await vc.disconnect()

    # --- voice bridge ------------------------------------------------------

    def _default_text_channel(self, channel: discord.VoiceChannel):
        """Where transcripts go: the channel's own chat, else the guild's system one."""
        if getattr(channel, "type", None) == discord.ChannelType.voice:
            return channel  # text-in-voice: transcripts land where people are
        guild = getattr(channel, "guild", None)
        return guild.system_channel if guild else None

    def _allowed(self, guild, user_id: int) -> bool:
        """Only members holding the voice role feed the bridge.

        The member cache is empty for a user who was already sitting in the
        channel before the bot started (the members intent is off), so an
        unresolvable id is allowed: the channel is the trust boundary here.
        """
        member = guild.get_member(user_id) if guild else None
        if member is None:
            return True
        return self._member_has_role(member)

    async def _start_bridge(self, channel: discord.VoiceChannel, text_channel):
        """Open the audio pipeline on the current voice connection."""
        guild = channel.guild
        if guild is None:
            return
        existing = self.bridges.get(guild.id)
        if existing is not None:
            await existing.stop()
        vc = discord.utils.get(self.bot.voice_clients, guild=guild)
        if vc is None or not vc.is_connected():
            logger.warning("Voice bridge: no connection in %s", guild)
            return
        bridge = VoiceBridge(
            self.bot,
            vc,
            text_channel,
            allowed=lambda user_id: self._allowed(guild, user_id),
        )
        self.bridges[guild.id] = bridge
        try:
            await bridge.start()
        except Exception as exc:
            logger.exception("Voice bridge could not start: %s", exc)
            self.bridges.pop(guild.id, None)
            if text_channel is not None:
                await text_channel.send(f"> Voice bridge failed to start: `{exc}`")

    async def _stop_bridge(self, guild):
        bridge = self.bridges.pop(guild.id, None) if guild else None
        if bridge is not None:
            await bridge.stop()

    # --- existing notification (kept for compatibility) -------------------

    async def notify_on_join(self, member: discord.Member):
        """Notify me if a member joins (legacy)."""
        logger.info("notify on join: %s", member)
        if member.id in masters:
            return
        if member.bot:
            return
        if self.notify_channel_id:
            try:
                channel = await self.bot.fetch_channel(self.notify_channel_id)
                await channel.send(
                    f"> **{member}** joined **{channel.name}**.",
                    delete_after=60
                )
            except Exception as exc:  # pragma: no cover
                logger.exception("Failed to send voice join notification: %s", exc)

    # --- commands (optional manual overrides) -----------------------------

    @commands.command(name="hermes-voice", aliases=["voice-join"])
    async def hermes_voice(self, ctx: commands.Context):
        """Manually join the voice channel of the command invoker."""
        if not self._member_has_role(ctx.author):
            return await ctx.send(f"> Access denied: reserved for the `{self.role}` role.")
        if not ctx.author.voice or not ctx.author.voice.channel:
            return await ctx.send("> You must be in a voice channel.")
        channel = ctx.author.voice.channel
        await self._connect_to_voice(channel)
        await ctx.send(
            f"> Connected to the voice channel `{channel.name}`. "
            "Talk, I answer in text here and in voice."
        )
        await self._start_bridge(channel, ctx.channel)

    @commands.command(name="hermes-voice-leave", aliases=["voice-leave"])
    async def hermes_voice_leave(self, ctx: commands.Context):
        """Manually leave the current voice channel."""
        if not self._member_has_role(ctx.author):
            return await ctx.send(f"> Access denied: reserved for the `{self.role}` role.")
        if self.bot.voice_clients:
            await self._stop_bridge(ctx.guild)
            await self._disconnect_from_voice()
            await ctx.send("> Disconnected from the voice channel.")
        else:
            await ctx.send("> Not connected to a voice channel.")


def setup(bot):
    """Setup the VoiceChannel cog."""
    bot.add_cog(VoiceChannel(bot))
