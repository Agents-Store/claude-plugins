import { Bot } from "grammy";

const bot = new Bot(process.env.BOT_TOKEN ?? "");
bot.command("hello", (ctx) => ctx.reply(`Hello <b>${ctx.from?.first_name}</b>`, { parse_mode: "HTML" }));
bot.on("message:text", (ctx) => ctx.reply("<i>" + ctx.message.text + "</i>", { parse_mode: "HTML" }));
