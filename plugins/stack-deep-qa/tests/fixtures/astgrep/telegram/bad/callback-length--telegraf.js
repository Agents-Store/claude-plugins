const { Markup } = require("telegraf");

const keyboard = (orderId, shopId) => Markup.inlineKeyboard([Markup.button.callback("Open", "order:" + orderId + ":" + shopId)]);
const raw = (a, b) => ({ text: "Open", callback_data: `o:${a}:${b}` });
