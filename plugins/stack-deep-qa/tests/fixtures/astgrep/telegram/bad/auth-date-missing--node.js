const { validate } = require("@tma.js/init-data-node");

function handler(req, res) {
  validate(req.headers.initData, process.env.BOT_TOKEN);
  res.end("ok");
}

function forever(req) {
  return validate(req.headers.initData, process.env.BOT_TOKEN, { expiresIn: 0 });
}
