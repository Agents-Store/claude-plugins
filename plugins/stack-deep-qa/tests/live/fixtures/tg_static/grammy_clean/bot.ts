// The clean grammY bot of the static rule check: secret token set, callback owner checked, HTML escaped, short button data, initData hash compared in constant time with an age limit.
import { createHmac, timingSafeEqual } from "node:crypto";
import { Bot, InlineKeyboard, webhookCallback } from "grammy";

const orders = new Map([["1", { owner: 1001, title: "Acme anvil" }]]);
export const bot = new Bot(process.env.BOT_TOKEN ?? "");

const escapeHtml = (text: string) => text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

bot.command("start", async (ctx) => {
  const keyboard = new InlineKeyboard().text("Order 1", "order:1");
  await ctx.reply(`<b>Welcome, ${escapeHtml(ctx.from?.first_name ?? "friend")}</b>`, { parse_mode: "HTML", reply_markup: keyboard });
});

bot.callbackQuery(/^order:(\d+)$/, async (ctx) => {
  const order = orders.get(ctx.match[1]);
  if (!order || order.owner !== ctx.from["id"]) {
    await ctx.answerCallbackQuery({ text: "No such order" });
    return;
  }
  await ctx.answerCallbackQuery({ text: order.title });
});

export function validInitData(fields: Record<string, string>, token: string, now: number): boolean {
  const { hash, ...rest } = fields;
  const check = Object.keys(rest).sort().map((key) => `${key}=${rest[key]}`).join("\n");
  const secret = createHmac("sha256", "WebAppData").update(token).digest();
  const calculated = createHmac("sha256", secret).update(check).digest();
  const received = Buffer.from(hash, "hex");
  if (received.length !== calculated.length || !timingSafeEqual(received, calculated)) return false;
  return now - Number(rest.auth_date ?? 0) < 24 * 3600;
}

export const handleUpdate = webhookCallback(bot, "http", { secretToken: process.env.WEBHOOK_SECRET });
