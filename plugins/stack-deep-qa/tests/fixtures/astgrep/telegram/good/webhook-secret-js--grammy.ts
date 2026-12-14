import express from "express";
import { Bot, webhookCallback } from "grammy";

const bot = new Bot(process.env.BOT_TOKEN ?? "");
const app = express();
app.use(express.json());
app.post("/hook", webhookCallback(bot, "express", { secretToken: process.env.HOOK_SECRET }));
