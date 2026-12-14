import os

from telegram.ext import Application


def main():
    application = Application.builder().token("placeholder").build()
    application.run_webhook(listen="0.0.0.0", port=8080, webhook_url=os.environ["WEBHOOK_URL"], secret_token=os.environ["HOOK_SECRET"])
