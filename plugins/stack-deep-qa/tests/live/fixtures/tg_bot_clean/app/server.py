"""The web side of Acme Orders: a webhook route and one initData-protected endpoint, on port 8080 inside the container (nothing publishes it).

The Bot API root comes from the one variable `TG_API_ROOT`, which the plugin's relay override sets (`tg_relay.py up --service bot --env-name TG_API_ROOT`); with none set the bot
uses aiogram's own TEST environment. The bot token and the webhook secret come from the environment (`BOT_TOKEN`, `WEBHOOK_SECRET`). Demo data only.
"""
import asyncio
import os
import sys

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TEST, TelegramAPIServer
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

from app.bot import dp
from app.checks import user_of

PORT = 8080
POLL = os.environ.get("TG_POLL") == "1"          # a live run on the Telegram test environment has no public HTTPS port: the bot asks for its updates instead


def make_bot() -> Bot:
    root = os.environ.get("TG_API_ROOT", "").rstrip("/")
    server = TelegramAPIServer(base=root + "/bot{token}/test/{method}", file=root + "/file/bot{token}/test/{path}") if root else TEST
    return Bot(os.environ["BOT_TOKEN"], AiohttpSession(api=server))


async def me(request: web.Request) -> web.Response:
    header = request.headers.get("Authorization", "")
    user = user_of(header[4:], os.environ["BOT_TOKEN"]) if header.startswith("tma ") else None
    if user is None:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    return web.json_response({"ok": True, "user_id": user.get("id")})


async def orders(request: web.Request) -> web.Response:
    header = request.headers.get("Authorization", "")
    user = user_of(header[4:], os.environ["BOT_TOKEN"]) if header.startswith("tma ") else None
    if user is None:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    return web.json_response({"ok": True, "orders": ["Acme anvil"]})


async def announce(bot: Bot) -> None:
    """Ask the Bot API who we are, once, patiently: the relay joins this service's network a moment after it starts."""
    for _ in range(60):
        try:
            await bot.get_me()
            return
        except Exception as error:
            print("get_me failed: %s" % type(error).__name__, file=sys.stderr, flush=True)
            await asyncio.sleep(2)


async def poll(bot: Bot) -> None:
    await announce(bot)
    await dp.start_polling(bot, handle_signals=False, allowed_updates=["message", "callback_query"])


def main() -> None:
    bot = make_bot()
    app = web.Application()
    SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=os.environ["WEBHOOK_SECRET"]).register(app, path="/webhook")
    app.router.add_post("/api/me", me)
    app.router.add_post("/api/orders", orders)
    if not POLL:
        setup_application(app, dp, bot=bot)

    async def start(_app: web.Application) -> None:
        _app["announce"] = asyncio.ensure_future(poll(bot) if POLL else announce(bot))

    app.on_startup.append(start)
    web.run_app(app, host="0.0.0.0", port=PORT, print=None)


if __name__ == "__main__":
    main()
