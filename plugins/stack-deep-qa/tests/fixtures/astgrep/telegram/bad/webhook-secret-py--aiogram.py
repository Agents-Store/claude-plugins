import os

from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application


def mount(app, dp, bot):
    SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path="/hook")
    setup_application(app, dp, bot=bot)
