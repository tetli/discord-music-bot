import asyncio
import types

from musicbot import commands as music_commands
from musicbot.commands import Music, queue_entry
from musicbot.player import Track


def test_queue_entry_with_metadata():
    track = Track(page_url="https://www.youtube.com/watch?v=a", title="Song *bold*", duration=185, requested_by="x")
    assert queue_entry(track) == "Song \\*bold\\* [3:05]"


def test_queue_entry_without_title_suppresses_link_preview():
    track = Track(page_url="https://www.youtube.com/watch?v=a", title=None, duration=None, requested_by="x")
    assert queue_entry(track) == "<https://www.youtube.com/watch?v=a>"
    track.lookup = "failed"
    assert queue_entry(track) == "<https://www.youtube.com/watch?v=a> (couldn't load info)"


# ---- /play and the ghost option ------------------------------------------------------------


class FakeCtx:
    def __init__(self, *, slash: bool):
        self.interaction = object() if slash else None
        self.author = types.SimpleNamespace(display_name="tester")
        self.sent = []  # (message, ephemeral)
        self.deferred_ephemeral = None

    async def send(self, message, *, ephemeral=False):
        self.sent.append((message, ephemeral))

    async def typing(self, *, ephemeral=False):
        self.deferred_ephemeral = ephemeral


class FakePlayer:
    def __init__(self):
        self.queue = types.SimpleNamespace(current=None)
        self.enqueued = []

    def enqueue(self, tracks, *, announce=True):
        self.enqueued.extend(tracks)
        return 1


def run_play(monkeypatch, query, *, ghost=False, slash=True, command=Music.play):
    def fake_resolve(q, requested_by):
        return Track(page_url="https://www.youtube.com/watch?v=a", title=q, duration=60, requested_by=requested_by)

    monkeypatch.setattr(music_commands.ytdl, "search_or_resolve", fake_resolve)
    cog = Music.__new__(Music)
    player = FakePlayer()
    cog.join_target = lambda ctx: ("channel", None)

    async def fake_connect(ctx, channel, *, ephemeral=False):
        return player

    cog.connect = fake_connect
    ctx = FakeCtx(slash=slash)
    asyncio.run(command.callback(cog, ctx, query=query, ghost=ghost))
    return ctx, player


def test_ghost_play_replies_privately_and_marks_track(monkeypatch):
    ctx, player = run_play(monkeypatch, "some song", ghost=True)
    assert ctx.deferred_ephemeral is True
    assert ctx.sent == [("Playing **some song** [1:00]", True)]
    assert [t.ghost for t in player.enqueued] == [True]


def test_normal_play_replies_publicly(monkeypatch):
    ctx, player = run_play(monkeypatch, "some song")
    assert ctx.deferred_ephemeral is False
    assert ctx.sent == [("Playing **some song** [1:00]", False)]
    assert [t.ghost for t in player.enqueued] == [False]


def test_p_is_a_shortcut_for_play(monkeypatch):
    ctx, player = run_play(monkeypatch, "some song", ghost=True, command=Music.p)
    assert ctx.sent == [("Playing **some song** [1:00]", True)]
    assert [t.ghost for t in player.enqueued] == [True]


def test_blank_query_asks_for_one(monkeypatch):
    ctx, player = run_play(monkeypatch, "   ")
    assert ctx.sent == [("Tell me what to play: a YouTube link or search text.", True)]
    assert player.enqueued == []
