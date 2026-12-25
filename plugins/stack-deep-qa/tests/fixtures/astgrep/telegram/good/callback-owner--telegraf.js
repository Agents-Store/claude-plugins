const { Telegraf } = require("telegraf");

const bot = new Telegraf(process.env.BOT_TOKEN);
bot.action(/order:(\d+)/, async (ctx) => {
  const order = await orders.get(ctx.match[1]);
  const { id } = ctx.from;
  if (order.owner !== id) return;
  await ctx.editMessageText(order.summary);
});
