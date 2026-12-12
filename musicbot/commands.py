"""Commands. Each one works as a slash command (/play) and with the ! prefix (!play)."""

from __future__ import annotations

import asyncio
import logging
import math
import random
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands

from musicbot import config, playlists, ytdl
from musicbot.player import GuildPlayer, Track, format_duration

log = logging.getLogger(__name__)

PLAY_QUERY_HELP = "A YouTube URL or search text"
PLAY_GHOST_HELP = "Only you see what was queued, and the channel gets no Now playing message (default: False)"

HELP_TEXT = """\
**Music bot commands** (every command also works with `!`, e.g. `!play`, `!skip`)
`/play <query>` - play a YouTube link, playlist link, or search
`/play <query> ghost:True` - queue it without telling the channel (slash command only)
`/p`, `!p` - short for play
`/playlist load <name> [shuffle]` - queue a playlist file
`/playlist list` - list playlist files
`/playlist add <name> <url>` - add a link to a playlist file
`/join` - join your voice channel
`/pause` / `/resume` - pause or resume
`/skip` - skip the current track
`/stop` - stop and clear the queue
`/leave` - stop and leave the voice channel
`/queue [page]` - show the queue
`/nowplaying` - show the current track
`/remove <position>` - remove a track from the queue
`/clear` - clear the queue (keeps the current track)
`/shuffle` - shuffle the queue
`/loop <off|track|queue>` - set the loop mode
`/volume <0-100>` - set the volume
`/help` - this list
"""


def esc(text: str) -> str:
    return discord.utils.escape_markdown(text)


def short(text: str, limit: int = 80) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def queue_entry(track: Track) -> str:
    """One /queue line: title and duration, or the link if the title isn't known."""
    if track.title:
        return f"{esc(short(track.title))} [{format_duration(track.duration)}]"
    # <...> stops Discord from turning the link into a preview.
    note = " (couldn't load info)" if track.lookup == "failed" else ""
    return f"<{track.page_url}>{note}"


async def reply(ctx: commands.Context, message: str, *, ephemeral: bool = False) -> None:
    """Reply to a slash or ! command. ephemeral only applies to slash commands."""
    await ctx.send(message, ephemeral=ephemeral)


def unwrap_error(error: Exception) -> Exception:
    """Dig the real exception out of discord.py's wrappers."""
    wrappers = (commands.HybridCommandError, commands.CommandInvokeError, app_commands.CommandInvokeError)
    while isinstance(error, wrappers) and getattr(error, "original", None) is not None:
        error = error.original
    return error


def usage(command: commands.Command) -> str:
    text = f"!{command.qualified_name} {command.signature}".strip()
    return f"Usage: `{text}`"


class Music(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.players: dict[int, GuildPlayer] = bot.players

    # ---- helpers -------------------------------------------------------------

    def get_player(self, guild: discord.Guild) -> GuildPlayer | None:
        player = self.players.get(guild.id)
        if player and player.destroyed:
            return None
        return player

    def get_or_create_player(self, guild: discord.Guild) -> GuildPlayer:
        player = self.get_player(guild)
        if player is None:
            player = GuildPlayer(guild.id, self.bot.loop, on_destroy=self._forget_player)
            self.players[guild.id] = player
        return player

    def _forget_player(self, guild_id: int) -> None:
        self.players.pop(guild_id, None)

    def join_target(self, ctx: commands.Context) -> tuple[discord.VoiceChannel | None, str | None]:
        """Pick the voice channel to join for this user. Returns (channel, error)."""
        member = ctx.author
        if not isinstance(member, discord.Member) or member.voice is None or member.voice.channel is None:
            return None, "Join a voice channel first."
        channel = member.voice.channel
        voice = ctx.guild.voice_client
        if voice and voice.is_connected() and voice.channel != channel:
            player = self.get_player(ctx.guild)
            if player and player.queue.current is not None:
                return None, f"I'm already playing in {voice.channel.mention}. Join me there."
        if voice is None or voice.channel != channel:
            perms = channel.permissions_for(ctx.guild.me)
            missing = [name for name, ok in (("Connect", perms.connect), ("Speak", perms.speak)) if not ok]
            if missing:
                return None, f"I need the {' and '.join(missing)} permission in {channel.mention}."
            if channel.user_limit and len(channel.members) >= channel.user_limit and not perms.move_members:
                return None, f"{channel.mention} is full."
        return channel, None

    async def connect(
        self, ctx: commands.Context, channel: discord.VoiceChannel, *, ephemeral: bool = False
    ) -> GuildPlayer | None:
        """Connect (or move) to channel and return the guild's player.

        On failure, tells the user and returns None.
        """
        guild = ctx.guild
        voice = guild.voice_client
        try:
            if voice is None or not voice.is_connected():
                voice = await channel.connect(self_deaf=True)
            elif voice.channel != channel:
                await voice.move_to(channel)
        except (asyncio.TimeoutError, discord.ClientException) as e:
            log.warning("Could not connect to voice in guild %s: %s", guild.id, e)
            await reply(ctx, f"I couldn't connect to {channel.mention}. Try again in a moment.", ephemeral=ephemeral)
            return None
        player = self.get_or_create_player(guild)
        player.voice = voice
        player.text_channel = ctx.channel
        player.update_alone_timer()
        return player

    async def control_player(self, ctx: commands.Context) -> GuildPlayer | None:
        """For control commands: the user must be in the bot's voice channel."""
        voice = ctx.guild.voice_client
        player = self.get_player(ctx.guild)
        if voice is None or player is None:
            await reply(ctx, "I'm not in a voice channel.", ephemeral=True)
            return None
        member = ctx.author
        if not isinstance(member, discord.Member) or member.voice is None or member.voice.channel != voice.channel:
            await reply(ctx, f"You need to be in {voice.channel.mention} to do that.", ephemeral=True)
            return None
        player.text_channel = ctx.channel
        return player

    # ---- commands -------------------------------------------------------------

    @commands.hybrid_command(description="Show the list of commands")
    async def help(self, ctx: commands.Context):
        await reply(ctx, HELP_TEXT, ephemeral=True)

    @commands.hybrid_command(description="Join your voice channel")
    @commands.guild_only()
    async def join(self, ctx: commands.Context):
        channel, error = self.join_target(ctx)
        if error:
            await reply(ctx, error, ephemeral=True)
            return
        await ctx.typing()
        player = await self.connect(ctx, channel)
        if player is None:
            return
        if player.queue.current is None:
            player.start_idle_timer()
        await reply(ctx, f"Joined {channel.mention}.")

    @commands.hybrid_command(description="Play a YouTube link or search YouTube", usage="<query>")
    @app_commands.describe(query=PLAY_QUERY_HELP, ghost=PLAY_GHOST_HELP)
    @commands.guild_only()
    async def play(self, ctx: commands.Context, *, query: str, ghost: bool = False):
        await self.play_query(ctx, query, ghost)

    @commands.hybrid_command(description="Short for /play", usage="<query>")
    @app_commands.describe(query=PLAY_QUERY_HELP, ghost=PLAY_GHOST_HELP)
    @commands.guild_only()
    async def p(self, ctx: commands.Context, *, query: str, ghost: bool = False):
        await self.play_query(ctx, query, ghost)

    async def play_query(self, ctx: commands.Context, query: str, ghost: bool) -> None:
        """/play and /p. With ! the query takes the whole line, so ghost is always False there."""
        query = query.strip()
        if not query:
            await reply(ctx, "Tell me what to play: a YouTube link or search text.", ephemeral=True)
            return
        channel, error = self.join_target(ctx)
        if error:
            await reply(ctx, error, ephemeral=True)
            return
        if query.startswith(("http://", "https://")) and not playlists.is_youtube_url(query):
            await reply(ctx, "I can only play YouTube links (or search text).", ephemeral=True)
            return
        await ctx.typing(ephemeral=ghost)
        requested_by = ctx.author.display_name

        if playlists.is_playlist_url(query):
            try:
                tracks = await asyncio.to_thread(ytdl.expand_playlist, query, requested_by)
            except ytdl.YTDLError as e:
                await reply(ctx, f"Couldn't load that playlist: {e}", ephemeral=ghost)
                return
            capped = len(tracks) > config.MAX_PLAYLIST_ENTRIES
            tracks = tracks[: config.MAX_PLAYLIST_ENTRIES]
            for track in tracks:
                track.ghost = ghost
            player = await self.connect(ctx, channel, ephemeral=ghost)
            if player is None:
                return
            position = player.enqueue(tracks)
            message = f"Queued {len(tracks)} tracks from the playlist (starting at position {position})."
            if capped:
                message += f" The playlist was cut off at {config.MAX_PLAYLIST_ENTRIES} tracks."
            await reply(ctx, message, ephemeral=ghost)
            return

        try:
            track = await asyncio.to_thread(ytdl.search_or_resolve, query, requested_by)
        except ytdl.YTDLError as e:
            await reply(ctx, f"Couldn't play that: {e}", ephemeral=ghost)
            return
        track.ghost = ghost
        player = await self.connect(ctx, channel, ephemeral=ghost)
        if player is None:
            return
        was_idle = player.queue.current is None
        position = player.enqueue([track], announce=False)
        label = f"**{esc(track.label)}** [{format_duration(track.duration)}]"
        if was_idle and position == 1:
            await reply(ctx, f"Playing {label}", ephemeral=ghost)
        else:
            await reply(ctx, f"Queued {label} at position {position}.", ephemeral=ghost)

    @commands.hybrid_command(description="Skip the current track")
    @commands.guild_only()
    async def skip(self, ctx: commands.Context):
        player = await self.control_player(ctx)
        if player is None:
            return
        current = player.queue.current
        if player.skip():
            await reply(ctx, f"Skipped **{esc(current.label)}**." if current else "Skipped.")
        else:
            await reply(ctx, "Nothing is playing.", ephemeral=True)

    @commands.hybrid_command(description="Pause playback")
    @commands.guild_only()
    async def pause(self, ctx: commands.Context):
        player = await self.control_player(ctx)
        if player is None:
            return
        if player.pause():
            await reply(ctx, "Paused.")
        else:
            await reply(ctx, "Nothing is playing.", ephemeral=True)

    @commands.hybrid_command(description="Resume playback")
    @commands.guild_only()
    async def resume(self, ctx: commands.Context):
        player = await self.control_player(ctx)
        if player is None:
            return
        if player.resume():
            await reply(ctx, "Resumed.")
        else:
            await reply(ctx, "Nothing is paused.", ephemeral=True)

    @commands.hybrid_command(description="Stop playback and clear the queue")
    @commands.guild_only()
    async def stop(self, ctx: commands.Context):
        player = await self.control_player(ctx)
        if player is None:
            return
        player.stop()
        await reply(ctx, "Stopped and cleared the queue.")

    @commands.hybrid_command(description="Stop, clear the queue and leave the voice channel")
    @commands.guild_only()
    async def leave(self, ctx: commands.Context):
        player = await self.control_player(ctx)
        if player is None:
            return
        await player.destroy()
        await reply(ctx, "Bye!")

    @commands.hybrid_command(name="queue", description="Show the queue")
    @app_commands.describe(page="Page number (10 tracks per page)")
    @commands.guild_only()
    async def queue_(self, ctx: commands.Context, page: commands.Range[int, 1] = 1):
        player = self.get_player(ctx.guild)
        if player is None or (player.queue.current is None and not player.queue.upcoming):
            await reply(ctx, "The queue is empty.", ephemeral=True)
            return
        queue = player.queue
        upcoming = list(queue.upcoming)
        pages = max(1, math.ceil(len(upcoming) / config.QUEUE_PAGE_SIZE))
        page = min(page, pages)
        start = (page - 1) * config.QUEUE_PAGE_SIZE
        page_tracks = upcoming[start : start + config.QUEUE_PAGE_SIZE]

        if any(t.needs_metadata for t in page_tracks):
            await ctx.typing()
            await player.ensure_metadata(page_tracks, timeout=config.QUEUE_METADATA_TIMEOUT)

        lines = []
        if queue.current:
            state = "Paused" if player.is_paused else "Now playing"
            lines.append(f"**{state}:** {esc(short(queue.current.label))} [{format_duration(queue.current.duration)}]")
        if upcoming:
            lines.append("")
            for i, track in enumerate(page_tracks, start=start + 1):
                lines.append(f"`{i}.` {queue_entry(track)}")
            known = [t.duration for t in upcoming if t.duration is not None]
            total = format_duration(sum(known)) + ("+" if len(known) < len(upcoming) else "")
            lines.append("")
            lines.append(f"{len(upcoming)} tracks in queue, {total} total. Page {page}/{pages}.")
        else:
            lines.append("Nothing else is queued.")
        if queue.loop_mode != "off":
            lines.append(f"Loop: {queue.loop_mode}")
        await reply(ctx, "\n".join(lines))

    @commands.hybrid_command(description="Show the current track")
    @commands.guild_only()
    async def nowplaying(self, ctx: commands.Context):
        player = self.get_player(ctx.guild)
        track = player.queue.current if player else None
        if track is None:
            await reply(ctx, "Nothing is playing.", ephemeral=True)
            return
        state = " (paused)" if player.is_paused else ""
        await reply(
            ctx,
            f"**{esc(track.label)}**{state}\n"
            f"<{track.page_url}>\n"
            f"Duration: {format_duration(track.duration)} · Requested by {esc(track.requested_by)}",
        )

    @commands.hybrid_command(description="Remove a track from the queue")
    @app_commands.describe(position="Position in the queue (see /queue)")
    @commands.guild_only()
    async def remove(self, ctx: commands.Context, position: commands.Range[int, 1]):
        player = await self.control_player(ctx)
        if player is None:
            return
        try:
            track = player.queue.remove(position)
        except IndexError:
            await reply(ctx, f"There is no track at position {position}.", ephemeral=True)
            return
        player.warm_up_queue()
        await reply(ctx, f"Removed **{esc(track.label)}**.")

    @commands.hybrid_command(description="Clear the queue but keep the current track playing")
    @commands.guild_only()
    async def clear(self, ctx: commands.Context):
        player = await self.control_player(ctx)
        if player is None:
            return
        count = player.queue.clear()
        await reply(ctx, f"Cleared {count} track{'s' if count != 1 else ''} from the queue.")

    @commands.hybrid_command(description="Shuffle the queue")
    @commands.guild_only()
    async def shuffle(self, ctx: commands.Context):
        player = await self.control_player(ctx)
        if player is None:
            return
        if len(player.queue.upcoming) < 2:
            await reply(ctx, "Not enough tracks in the queue to shuffle.", ephemeral=True)
            return
        player.queue.shuffle()
        player.warm_up_queue()
        await reply(ctx, f"Shuffled {len(player.queue.upcoming)} tracks.")

    @commands.hybrid_command(description="Set the loop mode")
    @app_commands.describe(mode="off, track (repeat current) or queue (repeat everything)")
    @commands.guild_only()
    async def loop(self, ctx: commands.Context, mode: Literal["off", "track", "queue"]):
        player = await self.control_player(ctx)
        if player is None:
            return
        player.queue.loop_mode = mode
        messages = {
            "off": "Loop is off.",
            "track": "Looping the current track.",
            "queue": "Looping the queue.",
        }
        await reply(ctx, messages[mode])

    @commands.hybrid_command(description="Set the volume")
    @app_commands.describe(level="Volume from 0 to 100")
    @commands.guild_only()
    async def volume(self, ctx: commands.Context, level: commands.Range[int, 0, 100]):
        player = await self.control_player(ctx)
        if player is None:
            return
        player.set_volume(level / 100)
        await reply(ctx, f"Volume set to {level}%.")

    # ---- playlist files ---------------------------------------------------------

    @commands.hybrid_group(
        name="playlist", description="Playlist files in the playlists folder", invoke_without_command=True
    )
    @commands.guild_only()
    async def playlist(self, ctx: commands.Context):
        # Only reachable as a bare `!playlist`; Discord doesn't offer /playlist without a subcommand.
        await reply(ctx, "Usage: `!playlist load <name> [shuffle]`, `!playlist list` or `!playlist add <name> <url>`")

    @playlist.command(name="load", description="Queue all tracks from a playlist file")
    @app_commands.describe(name="Playlist name (file playlists/<name>.txt)", shuffle="Shuffle the tracks before queueing")
    async def playlist_load(self, ctx: commands.Context, name: str, shuffle: bool = False):
        channel, error = self.join_target(ctx)
        if error:
            await reply(ctx, error, ephemeral=True)
            return
        try:
            playlists.playlist_path(name)
        except playlists.PlaylistError as e:
            await reply(ctx, str(e), ephemeral=True)
            return
        await ctx.typing()
        try:
            parsed = await asyncio.to_thread(playlists.read_playlist, name)
        except playlists.PlaylistError as e:
            await reply(ctx, str(e))
            return

        requested_by = ctx.author.display_name
        tracks: list[Track] = []
        failed_playlists = 0
        for url in parsed.urls:
            if playlists.is_playlist_url(url):
                try:
                    tracks.extend(await asyncio.to_thread(ytdl.expand_playlist, url, requested_by))
                except ytdl.YTDLError:
                    failed_playlists += 1
            else:
                tracks.append(Track(page_url=url, title=None, duration=None, requested_by=requested_by))
        capped = parsed.capped or len(tracks) > config.MAX_PLAYLIST_ENTRIES
        tracks = tracks[: config.MAX_PLAYLIST_ENTRIES]

        notes = []
        if parsed.skipped_lines:
            shown = ", ".join(str(n) for n in parsed.skipped_lines[:20])
            more = "…" if len(parsed.skipped_lines) > 20 else ""
            count = len(parsed.skipped_lines)
            notes.append(f"Skipped {count} invalid line{'s' if count != 1 else ''} (line {shown}{more}).")
        if failed_playlists:
            notes.append(f"Couldn't load {failed_playlists} YouTube playlist link{'s' if failed_playlists != 1 else ''}.")
        if capped:
            notes.append(f"Stopped at the limit of {config.MAX_PLAYLIST_ENTRIES} tracks.")

        if not tracks:
            await reply(ctx, " ".join([f"`{name}` has no playable entries."] + notes))
            return
        if shuffle:
            random.shuffle(tracks)
        player = await self.connect(ctx, channel)
        if player is None:
            return
        player.enqueue(tracks)
        shuffled = " (shuffled)" if shuffle else ""
        message = f"Queued {len(tracks)} track{'s' if len(tracks) != 1 else ''} from `{name}`{shuffled}."
        await reply(ctx, " ".join([message] + notes))

    @playlist_load.autocomplete("name")
    async def playlist_name_autocomplete(self, interaction: discord.Interaction, current: str):
        current = current.lower()
        names = [n for n in playlists.playlist_names() if current in n.lower()]
        return [app_commands.Choice(name=n, value=n) for n in names[:25]]

    @playlist.command(name="list", description="List the playlist files")
    async def playlist_list(self, ctx: commands.Context):
        found = await asyncio.to_thread(playlists.list_playlists)
        if not found:
            await reply(ctx, "No playlists yet. Put `.txt` files in the `playlists` folder.", ephemeral=True)
            return
        lines = [f"`{name}` - {count} entr{'ies' if count != 1 else 'y'}" for name, count in found]
        text = "**Playlists**\n" + "\n".join(lines)
        if len(text) > 1900:
            text = text[:1900] + "\n…"
        await reply(ctx, text)

    @playlist.command(name="add", description="Add a YouTube link to a playlist file (creates it if needed)")
    @app_commands.describe(name="Playlist name", url="YouTube video or playlist URL")
    async def playlist_add(self, ctx: commands.Context, name: str, url: str):
        try:
            created = await asyncio.to_thread(playlists.add_to_playlist, name, url)
        except playlists.PlaylistError as e:
            await reply(ctx, str(e), ephemeral=True)
            return
        if created:
            await reply(ctx, f"Created playlist `{name}` and added <{url.strip()}>.")
        else:
            await reply(ctx, f"Added <{url.strip()}> to `{name}`.")

    playlist_add.autocomplete("name")(playlist_name_autocomplete)

    # ---- voice events -------------------------------------------------------------

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        player = self.get_player(member.guild)
        if player is None:
            return
        if member.id == self.bot.user.id:
            if after.channel is None:
                # Disconnected by a user (or by us, in which case the player is already gone).
                log.info("Disconnected from voice in guild %s", member.guild.id)
                await player.destroy()
            else:
                player.update_alone_timer()  # moved to another channel
            return
        bot_channel = player.voice.channel if player.voice else None
        if bot_channel is not None and bot_channel in (before.channel, after.channel):
            player.update_alone_timer()

    # ---- errors ---------------------------------------------------------------

    async def cog_command_error(self, ctx: commands.Context, error: commands.CommandError):
        error = unwrap_error(error)
        if isinstance(error, (commands.NoPrivateMessage, app_commands.NoPrivateMessage)):
            message = "That command only works in a server."
        elif isinstance(error, commands.UserInputError) and ctx.command is not None:
            reason = str(error).rstrip(".")
            message = f"{reason}. {usage(ctx.command)}" if reason else usage(ctx.command)
        else:
            name = ctx.command.qualified_name if ctx.command else "?"
            log.error("Error in command %s", name, exc_info=error)
            message = "Something went wrong. Check the bot's console for details."
        try:
            await reply(ctx, message, ephemeral=True)
        except discord.HTTPException:
            pass


async def setup(bot: commands.Bot):
    await bot.add_cog(Music(bot))
