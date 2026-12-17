# Static fixtures of the Telegram rules R1 to R7

Small bots of the other three frameworks (grammY, Telegraf, python-telegram-bot), a clean one and a buggy one each, written the way a project would write them. The rules only read them
(`tg_rules.py scan`, no process of the bot's runs); nothing here is built or started. The aiogram pair is the live pair `tg_bot_clean` and `tg_bot_buggy`. The seeded flaws of a buggy member are
listed in its first comment. The token rule (R7) has no committed fixture: the live test writes a token-shaped literal into a copy at run time, from fragments.
