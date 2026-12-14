const { Telegraf } = require("telegraf");

const bot = new Telegraf(process.env.BOT_TOKEN);
bot.action(/order:(\d+)/, async (ctx) => {
  const order = await orders.get(ctx.match[1]);
  await ctx.editMessageText(order.summary);
});
