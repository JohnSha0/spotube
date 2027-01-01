"""Local HTTP-to-Telegram bridge for Spotube's Step 3 audio fallback.

When Spotube cannot find a track in its primary or YouTube fallback plugins,
it calls GET http://127.0.0.1:8765/resolve?trackId=...&spotifyUrl=...
This server checks a local cache first, and otherwise messages @MakPlayMusicBot
via Telethon, downloads the returned audio file, and serves it over HTTP.
"""

from __future__ import annotations

import asyncio
import mimetypes
import os
import re
from pathlib import Path
from typing import Optional

from aiohttp import web
from telethon import TelegramClient, events


BASE_DIR = Path(__file__).resolve().parent
CACHE_DIR = Path(os.environ.get("TG_CACHE_DIR", BASE_DIR / "cache"))
SESSION_PATH = Path(os.environ.get("TG_SESSION_PATH", BASE_DIR / "spotube_tg_session"))
BOT_USERNAME = os.environ.get("TG_BOT_USERNAME", "MakPlayMusicBot").lstrip("@")
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8765"))
BOT_TIMEOUT_SECONDS = float(os.environ.get("TG_BOT_TIMEOUT", "55"))

SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]")


def load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def sanitize_id(track_id: str) -> str:
    return SAFE_ID_RE.sub("_", track_id) or "unknown"


def find_cached_file(safe_id: str) -> Optional[Path]:
    if not CACHE_DIR.exists():
        return None
    for candidate in sorted(CACHE_DIR.iterdir()):
        if candidate.is_file() and candidate.stem == safe_id and not candidate.name.endswith(".part"):
            return candidate
    return None


def infer_extension(message) -> str:
    file_obj = getattr(message, "file", None)
    if file_obj and getattr(file_obj, "ext", None):
        ext = file_obj.ext.lstrip(".").lower()
        if ext:
            return ext
    mime = getattr(file_obj, "mime_type", None) if file_obj else None
    if mime:
        guessed = mimetypes.guess_extension(mime)
        if guessed:
            return guessed.lstrip(".").lower()
    return "mp3"


def codec_for_ext(ext: str) -> tuple[str, str]:
    ext = ext.lower()
    mapping = {
        "mp3": ("mp3", "mp3"),
        "m4a": ("aac", "m4a"),
        "aac": ("aac", "aac"),
        "ogg": ("vorbis", "ogg"),
        "opus": ("opus", "ogg"),
        "flac": ("flac", "flac"),
        "wav": ("pcm", "wav"),
    }
    return mapping.get(ext, (ext, ext))


class TelegramBridge:
    def __init__(self, client: TelegramClient, bot_username: str) -> None:
        self.client = client
        self.bot_username = bot_username
        self._bot_lock = asyncio.Lock()
        self._inflight: dict[str, asyncio.Task[Optional[Path]]] = {}

    async def resolve_track(self, track_id: str, spotify_url: str) -> Optional[Path]:
        safe_id = sanitize_id(track_id)
        cached = find_cached_file(safe_id)
        if cached is not None:
            return cached

        task = self._inflight.get(safe_id)
        if task is None:
            task = asyncio.create_task(self._fetch_from_bot(safe_id, spotify_url))
            self._inflight[safe_id] = task
        try:
            return await asyncio.shield(task)
        finally:
            if task.done() and self._inflight.get(safe_id) is task:
                self._inflight.pop(safe_id, None)

    async def _fetch_from_bot(self, safe_id: str, spotify_url: str) -> Optional[Path]:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        # Serialize bot conversations so concurrent track requests don't mix replies.
        async with self._bot_lock:
            cached = find_cached_file(safe_id)
            if cached is not None:
                return cached

            loop = asyncio.get_running_loop()
            result_future: asyncio.Future[Optional[object]] = loop.create_future()

            @self.client.on(events.NewMessage(from_users=self.bot_username))
            async def on_reply(event) -> None:
                if result_future.done():
                    return
                msg = event.message
                if msg.file or msg.audio or msg.document:
                    result_future.set_result(msg)
                elif msg.raw_text:
                    lowered = msg.raw_text.lower()
                    if any(w in lowered for w in ("not found", "error", "failed", "sorry", "unable")):
                        result_future.set_result(None)

            try:
                await self.client.send_message(self.bot_username, spotify_url)
                msg = await asyncio.wait_for(result_future, timeout=BOT_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                print(f"[tg_fallback] Timeout waiting for @{self.bot_username} for {safe_id}")
                return None
            finally:
                self.client.remove_event_handler(on_reply)

            if msg is None:
                print(f"[tg_fallback] @{self.bot_username} could not find {safe_id}")
                return None

            ext = infer_extension(msg)
            part_path = CACHE_DIR / f"{safe_id}.{ext}.part"
            final_path = CACHE_DIR / f"{safe_id}.{ext}"
            downloaded = await msg.download_media(file=str(part_path))
            if not downloaded:
                return None
            Path(downloaded).replace(final_path)
            print(f"[tg_fallback] Saved {final_path}")
            return final_path


async def create_app() -> web.Application:
    load_dotenv(BASE_DIR / ".env")
    api_id_raw = os.environ.get("TG_API_ID", "").strip()
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    if not api_id_raw or not api_hash:
        raise RuntimeError("TG_API_ID and TG_API_HASH must be set in environment or .env")

    client = TelegramClient(str(SESSION_PATH), int(api_id_raw), api_hash)
    await client.start()
    me = await client.get_me()
    print(f"[tg_fallback] Connected to Telegram as {getattr(me, 'username', None) or me.id}")
    print(f"[tg_fallback] Listening on http://{HOST}:{PORT} -> @{BOT_USERNAME}")

    bridge = TelegramBridge(client, BOT_USERNAME)
    app = web.Application()

    async def handle_health(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "bot": BOT_USERNAME})

    async def handle_resolve(request: web.Request) -> web.Response:
        track_id = request.query.get("trackId", "").strip()
        spotify_url = request.query.get("spotifyUrl", "").strip()
        if not track_id:
            return web.json_response({"error": "missing trackId"}, status=400)
        if not spotify_url:
            spotify_url = f"https://open.spotify.com/track/{track_id}"

        path = await bridge.resolve_track(track_id, spotify_url)
        if path is None or not path.is_file():
            return web.json_response({"error": "not found"}, status=404)

        ext = path.suffix.lstrip(".").lower()
        codec, container = codec_for_ext(ext)
        return web.json_response(
            {
                "url": f"http://{HOST}:{PORT}/file/{path.name}",
                "codec": codec,
                "container": container,
            }
        )

    async def handle_file(request: web.Request) -> web.StreamResponse:
        filename = Path(request.match_info["filename"]).name
        file_path = CACHE_DIR / filename
        if not file_path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path=file_path)

    async def on_cleanup(_app: web.Application) -> None:
        await client.disconnect()

    app.router.add_get("/health", handle_health)
    app.router.add_get("/resolve", handle_resolve)
    app.router.add_get("/file/{filename}", handle_file)
    app.on_cleanup.append(on_cleanup)
    return app


def main() -> None:
    web.run_app(create_app(), host=HOST, port=PORT, print=None)


if __name__ == "__main__":
    main()
