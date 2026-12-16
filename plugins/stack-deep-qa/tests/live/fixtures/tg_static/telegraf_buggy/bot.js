// The buggy Telegraf bot of the static rule check. Seeded: webhook with no secret token (R1), a user field in an HTML reply (R4), a callback served by id for anyone (R5), button data built from two
// values (R6).
const { Telegraf, Markup } = require("telegraf");

const orders = new Map([["1", { owner: 1001, title: "Acme anvil" }]]);
const bot = new Telegraf(process.env.BOT_TOKEN || "");

bot.start((ctx) => {
  const orderId = "1";
  const note = "deliver to the loading dock behind the Acme warehouse, ring twice";
  return ctx.reply(`<b>Welcome, ${ctx.from.first_name}</b>`, { parse_mode: "HTML", ...Markup.inlineKeyboard([Markup.button.callback("Order 1", `order:${orderId}:${note}`)]) });
});

bot.action(/^order:(\d+)/, async (ctx) => {
  const order = orders.get(ctx.match[1]);
  return ctx.answerCbQuery(order ? order.title : "No such order");
});

bot.launch({ webhook: { domain: "bot.example.test", port: 8080 } });
module.exports = { bot, handler: bot.webhookCallback("/webhook") };
