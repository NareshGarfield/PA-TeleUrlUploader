"""Telegram bot: send it a direct download link and it uploads the file."""
import asyncio
import ipaddress
import logging
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from telethon import TelegramClient, events

BASE = Path(__file__).resolve().parent
DOWNLOAD_DIR = BASE / "downloads"
THUMB_DIR = BASE / "thumbs"
TELEGRAM_LIMIT_MB = 2000  # Telegram's upload limit for bots
DISK_RESERVE = 200 * 1024 * 1024
MAX_REDIRECTS = 6
URL_PATTERN = re.compile(r"https?://\S+", re.IGNORECASE)
NOT_ALLOWED = "🚫 You are not authorized to use this bot."
log = logging.getLogger("uploader")


class Cancelled(Exception):
    pass


class Problem(Exception):
    """A download error whose text is safe to show in the chat."""


class TooLarge(Problem):
    pass


class UnsafeURL(Problem):
    pass


def load_env(path):
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def safe_name(name):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .") or "file.bin"
    stem, ext = os.path.splitext(name)
    ext = ext.encode()[:20].decode(errors="ignore")
    stem = stem.encode()[:180].decode(errors="ignore")
    return stem + ext


def human_bytes(size):
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.2f} GB"


def human_time(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m {seconds}s" if minutes else f"{seconds}s"


def extract_url(text):
    match = URL_PATTERN.search(text)
    return match.group(0).rstrip(".,;)>]\"'") if match else None


def check_host(url):
    """Refuse links that point at this server or a private network."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise UnsafeURL("Only http and https links are supported.")
    try:
        found = socket.getaddrinfo(parts.hostname, None)
    except (OSError, UnicodeError):
        raise Problem("Could not find that website.") from None
    for item in found:
        if not ipaddress.ip_address(item[4][0].split("%")[0]).is_global:
            raise UnsafeURL("Links to private or local addresses are blocked.")


def download(url, folder, new_name, job, max_bytes, allow_private):
    """Blocking download, run in a thread. Returns the saved file path."""

    class Redirects(HTTPRedirectHandler):
        max_redirections = MAX_REDIRECTS

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not allow_private:
                check_host(newurl)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    url = quote(url, safe=":/?#[]@!$&'()*+,;=%~")
    if not allow_private:
        check_host(url)
    limit_text = f"File is larger than the {max_bytes // 1048576} MB limit."
    request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with build_opener(Redirects).open(request, timeout=60) as response:
        final = response.geturl()
        if urlsplit(final).scheme not in ("http", "https"):
            raise UnsafeURL("Only http and https links are supported.")
        header_name = response.headers.get_filename()
        if response.headers.get_content_type() == "text/html" and not header_name:
            raise Problem("This link opens a web page, not a file. Use the direct link.")
        total = int(response.headers.get("Content-Length") or 0)
        free = shutil.disk_usage(folder).free - DISK_RESERVE
        if total > max_bytes:
            raise TooLarge(limit_text)
        if total > free:
            raise Problem("Not enough disk space on the server.")
        name = safe_name(new_name or header_name or unquote(urlsplit(final).path.split("/")[-1]))
        path = Path(folder) / name
        done = 0
        job.total = total
        with open(path, "wb") as out:
            while chunk := response.read(256 * 1024):
                if job.cancel.is_set():
                    raise Cancelled
                done += len(chunk)
                if done > max_bytes:
                    raise TooLarge(limit_text)
                if done > free:
                    raise Problem("Not enough disk space on the server.")
                out.write(chunk)
                job.done = done
    if done == 0:
        raise Problem("The link returned an empty file.")
    if total and done != total:
        raise Problem("Download was incomplete. Try again.")
    return path


def make_thumbnail(source, target):
    """Save a Telegram-compatible thumbnail: JPEG, at most 320x320 and 200 KB."""
    from PIL import Image, ImageOps

    with Image.open(source) as original:
        image = ImageOps.exif_transpose(original).convert("RGBA")
    image.thumbnail((320, 320))
    flat = Image.new("RGB", image.size, "white")
    flat.paste(image, mask=image.getchannel("A"))
    temp = target.with_suffix(".tmp")
    for quality in (90, 80, 70, 55, 40, 25):
        flat.save(temp, "JPEG", quality=quality)
        if temp.stat().st_size <= 200 * 1024:
            break
    temp.replace(target)


def is_image(message):
    if message.photo:
        return True
    file = message.file
    return bool(file and (file.mime_type or "") in ("image/jpeg", "image/png", "image/webp")
                and (file.size or 0) <= 10 * 1024 * 1024)


class Job:
    def __init__(self):
        self.cancel = threading.Event()
        self.task = None
        self.status = None
        self.phase = "queued"
        self.done = self.total = 0
        self.started = self.phase_started = time.monotonic()

    def start_phase(self, phase, total=0):
        self.phase, self.done, self.total = phase, 0, total
        self.phase_started = time.monotonic()

    def progress_text(self):
        if self.phase not in ("downloading", "uploading"):
            return ""
        title = "⬇️ Downloading" if self.phase == "downloading" else "⬆️ Uploading to Telegram"
        speed = self.done / max(time.monotonic() - self.phase_started, 0.001)
        lines = [title]
        if self.total:
            percent = min(self.done * 100 // self.total, 100)
            lines.append("█" * (percent // 10) + "░" * (10 - percent // 10) + f" {percent}%")
            lines.append(f"{human_bytes(self.done)} of {human_bytes(self.total)}")
        else:
            lines.append(human_bytes(self.done))
        lines.append(f"Speed: {human_bytes(speed)}/s")
        if self.total and speed:
            lines.append(f"ETA: {human_time(max(self.total - self.done, 0) / speed)}")
        return "\n".join(lines)


class Uploader:
    def __init__(self, client, allowed_ids, target=None, max_mb=TELEGRAM_LIMIT_MB,
                 max_jobs=1, interval=5, allow_private=False):
        self.client, self.allowed_ids, self.target = client, set(allowed_ids), target
        self.max_mb, self.max_jobs = max_mb, max_jobs
        self.interval, self.allow_private = interval, allow_private
        self.slots = asyncio.Semaphore(max_jobs)
        self.jobs = {}  # user id -> Job
        self.waiting_thumb = set()  # users who sent /set_thumb without an image

    async def save_thumb(self, event, message):
        try:
            THUMB_DIR.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="job_", dir=THUMB_DIR) as folder:
                source = await message.download_media(file=str(Path(folder) / "source.img"))
                await asyncio.to_thread(
                    make_thumbnail, source, THUMB_DIR / f"{event.sender_id}.jpg")
        except Exception as e:
            log.error("Thumbnail failed: %s", type(e).__name__)
            await event.reply("❌ Could not save that image. Try another JPG or PNG photo.")
            return
        self.waiting_thumb.discard(event.sender_id)
        await event.reply("✅ Default thumbnail saved. It will be used for your next uploads.")

    async def set_thumb(self, event):
        message = event if is_image(event) else await event.get_reply_message()
        if message and is_image(message):
            await self.save_thumb(event, message)
        else:
            self.waiting_thumb.add(event.sender_id)
            await event.reply("🖼 Now send me the photo to use as the default thumbnail.")

    async def delete_thumb(self, event):
        self.waiting_thumb.discard(event.sender_id)
        path = THUMB_DIR / f"{event.sender_id}.jpg"
        if path.exists():
            path.unlink()
            await event.reply("🗑 Default thumbnail deleted.")
        else:
            await event.reply("No default thumbnail is set.")

    async def edit(self, job, text):
        """Status edits are optional; a failed edit never stops the job."""
        try:
            await job.status.edit(text)
        except Exception as e:
            log.debug("Could not edit status message: %s", type(e).__name__)

    async def report(self, job):
        last = ""
        while True:
            await asyncio.sleep(self.interval)
            text = job.progress_text()
            if text and text != last:
                await self.edit(job, text)
                last = text

    async def run_job(self, event, job, url, new_name):
        reporter = None
        try:
            async with self.slots:
                if job.cancel.is_set():
                    raise Cancelled
                job.start_phase("downloading")
                await self.edit(job, "⬇️ Starting download...")
                reporter = asyncio.create_task(self.report(job))
                with tempfile.TemporaryDirectory(prefix="job_", dir=DOWNLOAD_DIR) as folder:
                    path = await asyncio.to_thread(
                        download, url, folder, new_name, job,
                        self.max_mb * 1024 * 1024, self.allow_private)
                    if job.cancel.is_set():
                        raise Cancelled
                    size = path.stat().st_size
                    job.start_phase("uploading", size)
                    await self.edit(job, f"✅ Downloaded {human_bytes(size)}\n"
                                         "⬆️ Uploading to Telegram...")

                    def progress(done, total):
                        if job.cancel.is_set():
                            raise Cancelled
                        job.done, job.total = done, total

                    thumb = None
                    saved = THUMB_DIR / f"{event.sender_id}.jpg"
                    if saved.exists():  # copy, so deleting it cannot break this upload
                        thumb = str(Path(tempfile.mkdtemp(dir=folder)) / "thumb.jpg")
                        shutil.copyfile(saved, thumb)

                    await self.client.send_file(
                        self.target or event.chat_id, str(path),
                        caption=f"{path.name}\n{human_bytes(size)}"[:1024],
                        force_document=True, progress_callback=progress, thumb=thumb)
                    result = f"✅ Uploaded — {path.name} ({human_bytes(size)})"
        except (Cancelled, asyncio.CancelledError):
            result = "🛑 Cancelled."
        except UnsafeURL as e:
            result = f"🚫 {e}"
        except TooLarge as e:
            result = f"❌ {e}"
        except Problem as e:
            result = f"❌ Download failed.\n\n{e}"
        except Exception as e:  # do not echo links, they may contain access keys
            log.error("Job failed: %s", type(e).__name__)
            code = getattr(e, "code", "")
            if type(e).__module__.startswith("telethon"):
                title = "❌ Telegram rejected the upload."
            elif job.phase == "downloading":
                title = "❌ Download failed."
            else:
                title = "❌ Unexpected error."
            result = f"{title}\n\n{type(e).__name__} {code}".strip()
        finally:
            if reporter:
                reporter.cancel()
        job.phase = "finished"
        await self.edit(job, result)

    async def start_job(self, event, url, new_name):
        user = event.sender_id
        if user in self.jobs:
            await event.reply(f"⏳ You already have a job in progress ({self.jobs[user].phase}).\n"
                              "Wait for it to finish or send /cancel.")
            return
        job = self.jobs[user] = Job()
        try:
            job.status = await event.reply(
                "⏳ Queued — waiting for a free slot..." if self.slots.locked() else "⏳ Queued...")
            job.task = asyncio.create_task(self.run_job(event, job, url, new_name))
            await asyncio.wait([job.task])
        finally:
            self.jobs.pop(user, None)

    def start_text(self):
        return ("👋 Send me a <b>direct download link</b> and I'll download the file and "
                "upload it here.\n\n"
                "<b>How to use</b>\n"
                "1. Copy a direct file URL (it should start the download immediately).\n"
                "2. Paste it in this chat.\n"
                "3. Wait for the progress message to finish.\n\n"
                "To rename: <code>link | new name.ext</code>\n\n"
                "<b>Commands</b>\n"
                "/help — usage and limits\n"
                "/status — current job progress\n"
                "/cancel — stop the current job\n"
                "/set_thumb — set default thumbnail\n"
                "/delete_thumb — delete default thumbnail\n"
                "/id — your Telegram user ID\n\n"
                f"<b>Limit:</b> up to {self.max_mb} MB per file.")

    def help_text(self):
        return ("<b>Direct Link Uploader</b>\n\n"
                "Send an <code>http://</code> or <code>https://</code> link that points "
                "straight at a file. The bot downloads it to its own disk, then uploads it.\n\n"
                "<b>Supported</b>\n"
                "• Direct file URLs ending in .zip, .pdf, .mp4, .apk, etc.\n"
                "• CDN links with query strings or tokens\n"
                f"• Server redirects (bot follows up to {MAX_REDIRECTS})\n"
                "• Renaming: <code>link | new name.ext</code>\n"
                "• Thumbnail: to set /set_thumb | to delete /delete_thumb\n\n"
                "<b>Commands</b>\n"
                "• /start — Welcome message and instructions\n"
                "• /help — usage and limits\n"
                "• /status — check current job progress\n"
                "• /cancel — stop the current job\n"
                "• /id — get your Telegram user ID\n\n"
                "<b>Not supported</b>\n"
                "• Web pages, Google Drive/Dropbox share pages, YouTube, social media\n"
                "• Torrents and magnet links\n"
                "• Links that require a browser login/cookie\n\n"
                f"<b>Limits:</b> {self.max_mb} MB per file. One active job per user; "
                f"{self.max_jobs} job(s) run at once overall.\n\n"
                "Send /id to get your Telegram user ID, then ask the owner to add it to ")

    async def handle(self, event):
        if not event.is_private:
            return
        text = event.raw_text.strip()
        user = event.sender_id
        allowed = user in self.allowed_ids
        command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        if allowed and not command and user in self.waiting_thumb and is_image(event):
            await self.save_thumb(event, event)
            return
        if not text:
            return

        if command == "/id":
            await event.reply(
                f"Your Telegram user ID is:\n<code>{user}</code>\n\n"
                "Put it in <code>ALLOWED_USER_IDS</code> in the bot's .env file to "
                "authorize yourself.", parse_mode="html")
        elif command == "/start":
            if allowed:
                await event.reply(self.start_text(), parse_mode="html")
            else:
                await event.reply(
                    NOT_ALLOWED + "\n\nSend /id to get your Telegram user ID, then ask the "
                    "owner to add it to ALLOWED_USER_IDS.")
        elif command == "/help":
            if allowed:
                await event.reply(self.help_text(), parse_mode="html")
            else:
                await event.reply(NOT_ALLOWED + " Send /id to see your ID.")
        elif command in ("/set_thumb", "/delete_thumb"):
            if not allowed:
                await event.reply(NOT_ALLOWED)
            elif command == "/set_thumb":
                await self.set_thumb(event)
            else:
                await self.delete_thumb(event)
        elif command in ("/status", "/cancel"):
            if not allowed:
                await event.reply(NOT_ALLOWED)
                return
            job = self.jobs.get(user)
            if command == "/status":
                if not job:
                    await event.reply("No active job. Send a direct link to start one.")
                    return
                details = job.progress_text() or "Waiting for a free slot..."
                await event.reply(
                    f"<b>Current job:</b> {job.phase}\n"
                    f"<b>Elapsed:</b> {human_time(time.monotonic() - job.started)}\n\n"
                    f"{details}", parse_mode="html")
            elif not job:
                await event.reply("There is no active job to cancel.")
            else:
                job.cancel.set()
                waiting = job.phase == "queued"
                await self.edit(job, "🛑 Cancelling...")
                if waiting and job.task:
                    job.task.cancel()
                    await asyncio.wait([job.task])
                    await self.edit(job, "🛑 Cancelled.")
                await event.reply("🛑 Cancelling your job. Any temporary file will be deleted.")
        elif command:
            return
        elif not allowed:
            await event.reply(NOT_ALLOWED + "\nSend /id to get your Telegram user ID and "
                                            "ask the owner to allow it.")
        else:
            link, _, new_name = text.partition(" | ")
            url = extract_url(link)
            if url:
                await self.start_job(event, url, new_name.strip())
            elif any(t in text.lower() for t in ("http", "www.", ".com/", ".net/", ".org/")):
                await event.reply("That doesn't look like a complete direct link. "
                                  "Send a URL that starts with http:// or https://.")


def number(name, default, low, high):
    value = os.environ.get(name) or str(default)
    if not value.isdecimal() or not low <= int(value) <= high:
        sys.exit(f"{name} must be a number from {low} to {high}.")
    return int(value)


def cleanup_stale_jobs():
    """Remove partial downloads left behind by a crash or restart."""
    DOWNLOAD_DIR.mkdir(exist_ok=True)
    for path in [*DOWNLOAD_DIR.glob("job_*"), *THUMB_DIR.glob("job_*")]:
        shutil.rmtree(path, ignore_errors=True)


async def main():
    load_env(BASE / ".env")
    missing = [k for k in ("API_ID", "API_HASH", "BOT_TOKEN") if not os.environ.get(k)]
    if missing:
        sys.exit("Missing settings: " + ", ".join(missing))
    ids = f"{os.environ.get('OWNER_ID', '')},{os.environ.get('ALLOWED_USER_IDS', '')}"
    allowed = {int(i) for i in re.findall(r"\d+", ids)}
    target = os.environ.get("TARGET_CHAT") or None
    if target and target.lstrip("-").isdecimal():
        target = int(target)
    client = TelegramClient(str(BASE / "uploader"), int(os.environ["API_ID"]),
                            os.environ["API_HASH"], flood_sleep_threshold=30)
    client.parse_mode = None  # only messages marked "html" are formatted
    app = Uploader(
        client, allowed, target,
        max_mb=number("MAX_FILE_SIZE_MB", TELEGRAM_LIMIT_MB, 1, TELEGRAM_LIMIT_MB),
        max_jobs=number("MAX_CONCURRENT_JOBS", 1, 1, 5),
        interval=number("PROGRESS_INTERVAL", 5, 3, 60))
    client.add_event_handler(app.handle, events.NewMessage(incoming=True))
    await client.start(bot_token=os.environ["BOT_TOKEN"])
    cleanup_stale_jobs()
    if not allowed:
        log.warning("No allowed users yet. Send /id to the bot and set ALLOWED_USER_IDS.")
    log.info("Bot is running")
    await client.run_until_disconnected()


if __name__ == "__main__":
    os.umask(0o077)  # keep the session and downloads private
    # In the background on Windows (pythonw) there is no console, so log to a file.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        filename=None if sys.stderr else BASE / "bot.log")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except BaseException as e:
        log.error("Bot stopped: %s", e)
        raise
