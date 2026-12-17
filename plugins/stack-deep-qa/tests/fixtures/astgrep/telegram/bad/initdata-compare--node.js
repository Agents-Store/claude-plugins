const crypto = require("crypto");

function isFromTelegram(fields, token) {
  const secret = crypto.createHmac("sha256", "WebAppData").update(token).digest();
  const check = Object.keys(fields).filter((k) => k !== "hash").sort().map((k) => `${k}=${fields[k]}`).join("\n");
  const calculated = crypto.createHmac("sha256", secret).update(check).digest("hex");
  return calculated === fields.hash;
}
module.exports = { isFromTelegram };
