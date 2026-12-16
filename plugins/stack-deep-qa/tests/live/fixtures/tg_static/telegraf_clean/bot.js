// The clean Telegraf bot of the static rule check: secret token on the webhook, callback owner checked, HTML escaped, short button data.
const { Telegraf, Markup } = require("telegraf");

const orders = new Map([["1", { owner: 1001, title: "Acme anvil" }]]);
const bot = new Telegraf(process.env.BOT_TOKEN || "");
const escapeHtml = (text) => text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

bot.start((ctx) => ctx.reply(`<b>Welcome, ${escapeHtml(ctx.from.first_name)}</b>`, { parse_mode: "HTML", ...Markup.inlineKeyboard([Markup.button.callback("Order 1", "order:1")]) }));

bot.action(/^order:(\d+)$/, async (ctx) => {
  const order = orders.get(ctx.match[1]);
  if (!order || order.owner !== ctx.from["id"]) return ctx.answerCbQuery("No such order");
  return ctx.answerCbQuery(order.title);
});

module.exports = { bot, handler: bot.webhookCallback("/webhook", { secretToken: process.env.WEBHOOK_SECRET }) };
