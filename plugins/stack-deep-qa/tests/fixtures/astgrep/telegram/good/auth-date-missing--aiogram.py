import time

from aiogram.utils.web_app import safe_parse_webapp_init_data


async def me(request):
    data = safe_parse_webapp_init_data(token=request.app["token"], init_data=request.headers["X-Init-Data"])
    if time.time() - data.auth_date.timestamp() > 3600:
        raise ValueError("stale")
    return data.user
