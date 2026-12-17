import { Bot } from "grammy";

const bot = new Bot(process.env.BOT_TOKEN ?? "");
bot.callbackQuery(/order:(\d+)/, async (ctx) => {
  const order = await orders.findById(Number(ctx.match[1]));
  await ctx.editMessageText(order.summary);
});
