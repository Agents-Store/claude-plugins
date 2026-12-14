const { Telegraf } = require("telegraf");

const bot = new Telegraf(process.env.BOT_TOKEN);
app.use(bot.webhookCallback("/hook"));
bot.launch({ webhook: { domain: "app.example.test", port: 3000 } });
