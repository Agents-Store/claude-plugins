const { Telegraf } = require("telegraf");

const bot = new Telegraf(process.env.BOT_TOKEN);
bot.start((ctx) => ctx.replyWithHTML(`Hi ${ctx.from.first_name}`, { parse_mode: "HTML" }));
