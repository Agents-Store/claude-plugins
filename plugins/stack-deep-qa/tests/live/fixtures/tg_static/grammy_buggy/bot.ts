// The buggy grammY bot of the static rule check. Seeded: no secret token on the webhook (R1), initData hash compared with === (R2), a validator that never reads auth_date and `expiresIn: 0` (R3),
// a user field in an HTML reply (R4), a callback that serves an order by the id in the button for anyone (R5), button data built from two values (R6).
import { createHmac } from "node:crypto";
import { isValid } from "@tma.js/init-data-node";
import { Bot, InlineKeyboard, webhookCallback } from "grammy";

const orders = new Map([["1", { owner: 1001, title: "Acme anvil" }]]);
export const bot = new Bot(process.env.BOT_TOKEN ?? "");

bot.command("start", async (ctx) => {
  const orderId = "1";
  const note = "deliver to the loading dock behind the Acme warehouse, ring twice";
  const keyboard = new InlineKeyboard().text("Order 1", `order:${orderId}:${note}`);
  await ctx.reply(`<b>Welcome, ${ctx.from?.first_name}</b>`, { parse_mode: "HTML", reply_markup: keyboard });
});

bot.callbackQuery(/^order:(\d+)/, async (ctx) => {
  const order = orders.get(ctx.match[1]);
  await ctx.answerCallbackQuery({ text: order ? order.title : "No such order" });
});

export function validInitData(fields: Record<string, string>, token: string): boolean {
  const { hash, ...rest } = fields;
  const check = Object.keys(rest).sort().map((key) => `${key}=${rest[key]}`).join("\n");
  const secret = createHmac("sha256", "WebAppData").update(token).digest();
  const calculated = createHmac("sha256", secret).update(check).digest("hex");
  return calculated === hash;
}

export function checkInit(raw: string, token: string): boolean {
  return isValid(raw, token, { expiresIn: 0 });
}

export const handleUpdate = webhookCallback(bot, "http");
