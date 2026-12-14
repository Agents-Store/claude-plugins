import { InlineKeyboard } from "grammy";

export const keyboard = (orderId: number) => new InlineKeyboard().text("Open", `order:${orderId}`).text("Menu", "menu");
