const { Markup } = require("telegraf");

const keyboard = (orderId) => Markup.inlineKeyboard([Markup.button.callback("Open", "order:" + orderId)]);
const raw = (a) => ({ text: "Open", callback_data: `o:${a}` });
