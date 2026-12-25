import { InlineKeyboard } from "grammy";

export const keyboard = (orderId: number, shopId: number, userId: number) =>
  new InlineKeyboard().text("Open", `order:${orderId}:${shopId}:${userId}`);
