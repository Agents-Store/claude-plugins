const { validate } = require("@tma.js/init-data-node");

function handler(req, res) {
  validate(req.headers.initData, process.env.BOT_TOKEN, { expiresIn: 600 });
  res.end("ok");
}

const schema = { validate: (value) => value.length > 0 };
function other(req) {
  return schema.validate(req.body.name);
}
