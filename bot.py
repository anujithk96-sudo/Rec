#!/usr/bin/env python3
# Recording-only Telegram bot. Uses only streams the operator is authorized to record.

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import time
import urllib.request
from urllib.parse import urljoin, urlparse

from telethon import Button, TelegramClient, events
from telethon.tl.types import DocumentAttributeVideo

API_ID = int(os.environ.get("API_ID", "0"))
API_HASH = os.environ.get("API_HASH", "")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
OWNER_ID = int(os.environ.get("OWNER_ID", "0"))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(BASE_DIR, "recordings")
DB_PATH = os.path.join(BASE_DIR, "recordings.sqlite3")
SEGMENT_SECONDS = 40 * 60
MAX_RECORD_SECONDS = 24 * 60 * 60
MAX_PLAYLIST_BYTES = 30 * 1024 * 1024

os.makedirs(OUTPUT_DIR, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("recording-boot")

if not API_ID or not API_HASH or not BOT_TOKEN or not OWNER_ID:
    raise RuntimeError("Set API_ID, API_HASH, BOT_TOKEN and OWNER_ID environment variables.")


def db_connect():
    return sqlite3.connect(DB_PATH, timeout=30)


def init_db():
    with db_connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS playlists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                url TEXT NOT NULL UNIQUE,
                added_by INTEGER NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                playlist_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                stream_url TEXT NOT NULL,
                headers TEXT DEFAULT '',
                group_title TEXT DEFAULT '',
                UNIQUE(playlist_id, name, stream_url),
                FOREIGN KEY(playlist_id) REFERENCES playlists(id)
            )
        """)
        conn.commit()


init_db()
bot = TelegramClient(os.path.join(BASE_DIR, "recording_bot_session"), API_ID, API_HASH)


def save_playlist(title, url, added_by):
    with db_connect() as conn:
        conn.execute(
            "INSERT INTO playlists(title,url,added_by) VALUES(?,?,?) "
            "ON CONFLICT(url) DO UPDATE SET title=excluded.title, added_by=excluded.added_by",
            (title, url, int(added_by)),
        )
        row = conn.execute("SELECT id FROM playlists WHERE url=?", (url,)).fetchone()
        conn.commit()
        return int(row[0])


def replace_channels(playlist_id, channels):
    with db_connect() as conn:
        conn.execute("DELETE FROM channels WHERE playlist_id=?", (playlist_id,))
        conn.executemany(
            "INSERT OR IGNORE INTO channels(playlist_id,name,stream_url,headers,group_title) "
            "VALUES(?,?,?,?,?)",
            [(playlist_id, n, u, h, g) for n, u, h, g in channels],
        )
        count = conn.execute(
            "SELECT COUNT(*) FROM channels WHERE playlist_id=?", (playlist_id,)
        ).fetchone()[0]
        conn.commit()
        return count


def search_channels(query):
    with db_connect() as conn:
        return conn.execute(
            "SELECT c.id,c.name,c.group_title,p.title FROM channels c "
            "JOIN playlists p ON p.id=c.playlist_id "
            "WHERE c.name LIKE ? OR c.group_title LIKE ? "
            "ORDER BY c.name COLLATE NOCASE",
            (f"%{query}%", f"%{query}%"),
        ).fetchall()


def get_channel(channel_id):
    with db_connect() as conn:
        return conn.execute(
            "SELECT c.id,c.name,c.stream_url,c.headers,c.group_title,p.title "
            "FROM channels c JOIN playlists p ON p.id=c.playlist_id WHERE c.id=?",
            (channel_id,),
        ).fetchone()


def parse_m3u(content, base_url):
    result = []
    pending_name = None
    group = ""
    headers = {}
    for raw in content.replace("\r", "").split("\n"):
        line = raw.strip().lstrip("\ufeff")
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            meta = line[len("#EXTINF:"):]
            parts = meta.split(",", 1)
            pending_name = parts[-1].strip().strip('"') if len(parts) > 1 else "Unnamed channel"
            match = re.search(r'group-title="([^"]*)"', meta, re.I)
            group = match.group(1).strip() if match else ""
            headers = {}
        elif line.startswith("#EXTVLCOPT:"):
            option = line.split(":", 1)[1]
            if "=" in option:
                key, value = option.split("=", 1)
                key, value = key.strip().lower(), value.strip()
                if key in ("http-user-agent", "http-referrer", "http-referer"):
                    headers["User-Agent" if key == "http-user-agent" else "Referer"] = value
        elif line.startswith("#EXTHTTP:"):
            try:
                extra = json.loads(line.split(":", 1)[1])
                if isinstance(extra, dict):
                    headers.update({str(k): str(v) for k, v in extra.items()})
            except Exception:
                pass
        elif not line.startswith("#") and pending_name is not None:
            header_text = "\r\n".join(f"{k}: {v}" for k, v in headers.items())
            result.append((
                pending_name[:250] or "Unnamed channel",
                urljoin(base_url, line),
                header_text,
                group[:120],
            ))
            pending_name, group, headers = None, "", {}
    return result


def fetch_playlist(url):
    request = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (compatible; PlaylistReader/1.0)"}
    )
    with urllib.request.urlopen(request, timeout=35) as response:
        raw = response.read(MAX_PLAYLIST_BYTES + 1)
    if len(raw) > MAX_PLAYLIST_BYTES:
        raise RuntimeError("Playlist exceeds the 30 MB import limit.")
    return raw.decode("utf-8-sig", errors="replace")


def parse_duration(value):
    parts = [int(x) for x in value.split(":")]
    if len(parts) == 3:
        h, m, s = parts
        if m > 59 or s > 59:
            raise ValueError("Use valid HH:MM:SS.")
        total = h * 3600 + m * 60 + s
    elif len(parts) == 2:
        m, s = parts
        if s > 59:
            raise ValueError("Use valid MM:SS.")
        total = m * 60 + s
    elif len(parts) == 1:
        total = parts[0]
    else:
        raise ValueError("Use HH:MM:SS, MM:SS or seconds.")
    if total <= 0 or total > MAX_RECORD_SECONDS:
        raise ValueError("Duration must be between 1 second and 24 hours.")
    return total


def split_recording(path):
    if not shutil.which("ffmpeg"):
        return [path]
    stem, _ = os.path.splitext(path)
    pattern = stem + ".part%03d.mp4"
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", path, "-map", "0:v?", "-map", "0:a?", "-c", "copy",
        "-f", "segment", "-segment_time", str(SEGMENT_SECONDS),
        "-reset_timestamps", "1", "-segment_format", "mp4", pattern,
    ]
    try:
        completed = subprocess.run(cmd, capture_output=True, timeout=1800)
        parent = os.path.dirname(path) or "."
        parts = sorted(
            os.path.join(parent, n)
            for n in os.listdir(parent)
            if n.startswith(os.path.basename(stem) + ".part") and n.endswith(".mp4")
        )
        parts = [p for p in parts if os.path.isfile(p) and os.path.getsize(p) > 1024]
        if completed.returncode == 0 and parts:
            return parts
        log.error("Segmenting failed: %s", completed.stderr.decode("utf-8", "replace")[-1000:])
    except Exception:
        log.exception("Could not split recording")
    return [path]


async def record_channel(event, channel_id, duration_text, title):
    channel = get_channel(channel_id)
    if not channel:
        await event.reply(f"❌ Channel ID `{channel_id}` not found. Use /Channel_list NAME.", parse_mode="md")
        return
    if not shutil.which("ffmpeg"):
        await event.reply("❌ FFmpeg is not installed on the server.")
        return

    _, channel_name, stream_url, headers, _, playlist_title = channel
    seconds = parse_duration(duration_text)
    safe_title = re.sub(r"[^A-Za-z0-9._-]+", ".", title).strip("._")[:100] or f"channel_{channel_id}"
    path = os.path.join(OUTPUT_DIR, f"{safe_title}.{int(time.time())}.mp4")
    parts = []

    status = await event.reply(
        f"🔴 **Recording started**\n📺 `{channel_name}`\n🆔 `{channel_id}`\n⏱ `{duration_text}`",
        parse_mode="md",
    )
    try:
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
        ]
        if headers:
            cmd += ["-headers", headers.rstrip("\r\n") + "\r\n"]
        cmd += [
            "-i", stream_url, "-t", str(seconds),
            "-map", "0:v:0?", "-map", "0:a?",
            "-c", "copy", "-movflags", "+faststart", path,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
        try:
            _, err = await asyncio.wait_for(proc.communicate(), timeout=seconds + 90)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            raise RuntimeError("Recording timed out.")

        if proc.returncode != 0 or not os.path.isfile(path) or os.path.getsize(path) < 1024:
            detail = (err or b"").decode("utf-8", "replace")[-450:]
            raise RuntimeError("FFmpeg could not record this stream. " + detail)

        parts = await asyncio.to_thread(split_recording, path)
        total = len(parts)
        for index, part in enumerate(parts, 1):
            caption = f"{title} — Part {index}/{total}" if total > 1 else title
            await status.edit(f"📤 **Uploading part {index}/{total}...**\n🎬 `{caption}`", parse_mode="md")
            await bot.send_file(
                event.chat_id,
                part,
                caption=caption,
                supports_streaming=True,
                attributes=[DocumentAttributeVideo(
                    duration=max(1, seconds // total),
                    w=1920,
                    h=1080,
                    supports_streaming=True,
                )],
            )
        await status.edit(
            f"✅ **Recording completed**\n📚 `{playlist_title}`\n📺 `{channel_name}`\n"
            f"🆔 `{channel_id}`\n🎬 `{title}`\n⏱ `{duration_text}`\n🧩 Parts: `{total}`",
            parse_mode="md",
        )
    except Exception as exc:
        log.exception("Recording failed for channel %s", channel_id)
        await status.edit(f"❌ Recording failed: `{str(exc)[:300]}`", parse_mode="md")
    finally:
        for item in parts:
            if item != path:
                try:
                    os.remove(item)
                except OSError:
                    pass
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass


@bot.on(events.NewMessage(pattern=r"(?is)^/addplaylist(?:@\w+)?\s+(https?://\S+)\s*$"))
async def add_playlist(event):
    if event.sender_id != OWNER_ID:
        await event.reply("⛔ Only the bot owner can import a playlist.")
        return
    url = event.pattern_match.group(1).strip()
    if urlparse(url).scheme not in ("http", "https"):
        await event.reply("❌ Enter a valid HTTP/HTTPS M3U or M3U8 URL.")
        return
    status = await event.reply("🔎 Importing M3U/M3U8 channel list...")
    try:
        content = await asyncio.to_thread(fetch_playlist, url)
        channels = parse_m3u(content, url)
        if not channels:
            raise RuntimeError("No channel entries found in the playlist.")
        title = urlparse(url).hostname or "M3U Playlist"
        playlist_id = save_playlist(title, url, event.sender_id)
        count = replace_channels(playlist_id, channels)
        await status.edit(
            f"✅ **Playlist imported**\n📚 `{title}`\n🆔 Playlist ID: `{playlist_id}`\n"
            f"📺 Channels: `{count}`\n\nUse `/Channel_list NAME` to search.",
            parse_mode="md",
        )
    except Exception as exc:
        log.exception("Playlist import failed")
        await status.edit(f"❌ Import failed: `{str(exc)[:250]}`", parse_mode="md")


# In-memory pagination state for /Channel_list button menus.
CHANNEL_LIST_SESSIONS = {}
CHANNELS_PER_PAGE = 8


def channel_list_buttons(token, rows, page):
    start = page * CHANNELS_PER_PAGE
    visible = rows[start:start + CHANNELS_PER_PAGE]
    buttons = []
    for channel_id, name, group, _ in visible:
        label = f"{channel_id} — {name}"
        if group:
            label += f" [{group}]"
        buttons.append([Button.inline(label[:60], data=f"cl|s|{token}|{channel_id}".encode())])

    total_pages = max(1, (len(rows) + CHANNELS_PER_PAGE - 1) // CHANNELS_PER_PAGE)
    nav = [Button.inline("PAGE", data=b"cl|noop"),
           Button.inline(f"{page + 1}/{total_pages}", data=b"cl|noop")]
    if page > 0:
        nav.insert(0, Button.inline("❮ BACK", data=f"cl|p|{token}|{page - 1}".encode()))
    if page + 1 < total_pages:
        nav.append(Button.inline("NEXT ❯", data=f"cl|p|{token}|{page + 1}".encode()))
    buttons.append(nav)
    return buttons


@bot.on(events.NewMessage(pattern=r"(?is)^/Channel_list(?:@\w+)?\s+(.+?)\s*$"))
async def channel_list(event):
    query = event.pattern_match.group(1).strip()
    rows = search_channels(query)
    if not rows:
        await event.reply("🔎 No matching channels. Owner can import a list with /addplaylist URL.")
        return

    token = secrets.token_hex(4)
    CHANNEL_LIST_SESSIONS[token] = {
        "user_id": event.sender_id,
        "query": query,
        "rows": rows,
        "created": time.time(),
    }
    total_pages = max(1, (len(rows) + CHANNELS_PER_PAGE - 1) // CHANNELS_PER_PAGE)
    await event.reply(
        f"🔎 Channels matching: {query}\n📺 Found: {len(rows)}\n"
        f"Select a channel below. Page 1/{total_pages}\n\n"
        "After selecting, use the shown /rec command to start recording.",
        buttons=channel_list_buttons(token, rows, 0),
        link_preview=False,
    )


@bot.on(events.CallbackQuery(data=re.compile(rb"^cl\|")))
async def channel_list_callback(event):
    data = event.data.decode("utf-8", errors="ignore").split("|")
    if len(data) == 2 and data[1] == "noop":
        await event.answer()
        return
    if len(data) != 4:
        await event.answer("Invalid menu. Run /Channel_list again.", alert=True)
        return

    action, token, value = data[1], data[2], data[3]
    session = CHANNEL_LIST_SESSIONS.get(token)
    if not session or time.time() - session["created"] > 1800:
        CHANNEL_LIST_SESSIONS.pop(token, None)
        await event.answer("This channel list expired. Run /Channel_list again.", alert=True)
        return
    if event.sender_id != session["user_id"]:
        await event.answer("Please run /Channel_list yourself to use these buttons.", alert=True)
        return

    rows = session["rows"]
    if action == "p":
        try:
            page = int(value)
        except ValueError:
            await event.answer("Invalid page.", alert=True)
            return
        total_pages = max(1, (len(rows) + CHANNELS_PER_PAGE - 1) // CHANNELS_PER_PAGE)
        if not 0 <= page < total_pages:
            await event.answer("That page does not exist.", alert=True)
            return
        await event.edit(
            f"🔎 Channels matching: {session['query']}\n📺 Found: {len(rows)}\n"
            f"Select a channel below. Page {page + 1}/{total_pages}\n\n"
            "After selecting, use the shown /rec command to start recording.",
            buttons=channel_list_buttons(token, rows, page),
            link_preview=False,
        )
        await event.answer()
        return

    if action == "s":
        try:
            channel_id = int(value)
        except ValueError:
            await event.answer("Invalid channel.", alert=True)
            return
        selected = next((row for row in rows if int(row[0]) == channel_id), None)
        if not selected:
            await event.answer("Channel not found in this result.", alert=True)
            return
        _, name, group, playlist_title = selected
        safe_title = re.sub(r"\s+", " ", name).strip()[:100]
        await event.edit(
            f"✅ Selected channel\n📺 {name}\n🆔 {channel_id}\n"
            f"📂 {group or playlist_title}\n\n"
            f"To record, send:\n/rec {channel_id} 00:10:00 {safe_title}\n\n"
            "Change 00:10:00 to your required duration and edit the title if needed.",
            buttons=[[Button.inline("🔙 Back to channel list", data=f"cl|p|{token}|0".encode())]],
            link_preview=False,
        )
        await event.answer("Channel selected")
        return

    await event.answer("Unknown action.", alert=True)


async def handle_record_command(event):
    match = event.pattern_match
    channel_id = int(match.group(1))
    duration = match.group(2)
    title = re.sub(r"\s+", " ", match.group(3).strip())[:180]
    try:
        await record_channel(event, channel_id, duration, title)
    except ValueError as exc:
        await event.reply(f"❌ {exc}\nExample: `/rec 123 00:10:00 News`", parse_mode="md")


for command in ("rec", "record", "recording"):
    pattern = rf"(?is)^/{command}(?:@\w+)?\s+(\d+)\s+(\d{{1,6}}:\d{{2}}:\d{{2}}|\d{{1,6}}:\d{{2}}|\d+)\s+(.+?)\s*$"
    bot.add_event_handler(handle_record_command, events.NewMessage(pattern=pattern))


@bot.on(events.NewMessage(pattern=r"(?i)^/start(?:@\w+)?$"))
async def start(event):
    await event.reply(
        "**Recording Bot**\n\n"
        "`/addplaylist M3U_URL` — owner imports an authorized M3U/M3U8 list\n"
        "`/Channel_list NAME` — search channels and show IDs\n"
        "`/rec ID HH:MM:SS Title` — record a channel\n"
        "`/record ID HH:MM:SS Title`\n"
        "`/recording ID HH:MM:SS Title`\n\n"
        "Only record streams you own or are authorized to record."
    )


async def main():
    await bot.start(bot_token=BOT_TOKEN)
    log.info("Recording-boot bot is running.")
    await bot.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
