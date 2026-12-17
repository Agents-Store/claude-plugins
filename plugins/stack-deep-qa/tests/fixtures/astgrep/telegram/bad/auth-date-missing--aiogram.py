from aiogram.utils.web_app import safe_parse_webapp_init_data


async def me(request):
    data = safe_parse_webapp_init_data(token=request.app["token"], init_data=request.headers["X-Init-Data"])
    return data.user
