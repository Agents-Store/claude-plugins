import { Bot } from "grammy";
import { escape } from "he";

const bot = new Bot(process.env.BOT_TOKEN ?? "");
bot.command("hello", (ctx) => ctx.reply(`Hello <b>${escape(ctx.from?.first_name ?? "")}</b>`, { parse_mode: "HTML" }));
bot.command("fixed", (ctx) => ctx.reply("<b>Welcome</b>", { parse_mode: "HTML" }));
bot.on("message:text", (ctx) => ctx.reply(`You said ${ctx.message.text}`));
