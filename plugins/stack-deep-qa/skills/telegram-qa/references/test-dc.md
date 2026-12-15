# The Telegram test environment for user accounts

Every Telegram test step of the public core runs against Telegram's TEST environment, never production. Facts below are from Telegram's own pages (read 2026-12-13); what is not verified is marked.

## What Telegram says

- Reserved phone numbers for testing: `99966XYYYY`, with `X` the data centre (1 to 3) and `YYYY` random digits. Such a number always gets the login code `XXXXX` (the data-centre digit, repeated five times).
  When a number meets a flood limit, choose another number (change `YYYY`). A number has a small number of login attempts a day.
- The test environment is completely separate from production: a new account and a new bot are needed there (`@BotFather` of the test environment). Flood limits are not raised and may be stricter.
- Do not keep anything private in a test account: the information is wiped periodically and anyone can sign in to such a number.
- The test data centres' addresses are published in one data file of the plugin with their sources (`assets/telegram/test-dcs.json`); nothing else is a route for the driver.

## The flow of the plugin

1. `tg_relay.py up --mode forward`: the relay (the one container with a route out) and the networks `qa-<run>_tg_in` and `qa-<run>_tg_out`.
2. `tg_accounts.py provision --role a` (and `b` for the checks that need two accounts): the driver (`qa-<run>-tguser`) signs a fresh number up through the relay's SOCKS5 port. The code is the digit five
   times, six when the first is rejected; a flood wait on the number picks a new number. The session is written to a private file, mode 0600, outside any `.deep-qa` folder, removed at `down`.
3. `tg_accounts.py bot`: a scripted dialogue with the test BotFather (`/newbot`, a name, a username made from the run's nonce ending in `bot`) and the token parsed from the reply into a private file. When it
   fails, the human-supplied `TG_TEST_BOT_TOKEN` is the fallback; with neither, ask the owner once.
4. `tg_user.py op ...` for each step, through the guard as `mutate` for the one bot.
5. `tg_purge.py purge` after the report, then `tg_accounts.py down`.

The application's own `api_id` and `api_hash` (`TG_TEST_API_ID`, `TG_TEST_API_HASH`, from the Telegram developer tools of the operator) reach the container by name only.

## UNVERIFIED (settled by the live check, with the fallback used until then)

- Whether the login on the test data centre works on port 443 or only on port 80 (Telethon's own documentation says to try 80): the driver uses the first port of the pinned table. Fallback: the operator
  reorders the ports of the data file.
- Whether the code has five or six digits today: the plugin tries five, then six.
- Whether `sign_up` works for a fresh test number with an operator's own `api_id`, and the FloodWait values for sends and BotFather on the test environment.
- Whether Telethon connects through the relay's SOCKS5 port with `rdns` off (the relay accepts an IPv4 address only). Fallback: a plain TCP forward on the relay, which changes the relay's rule and needs the
  owner's agreement.
- Whether the test BotFather answers the scripted dialogue with the wording the parser expects: the parser looks for the token shape only, and falls back to the supplied token.
- The wipe period of the test environment.
