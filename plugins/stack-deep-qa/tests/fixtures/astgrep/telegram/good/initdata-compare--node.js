const crypto = require("crypto");

function isFromTelegram(fields, token) {
  const secret = crypto.createHmac("sha256", "WebAppData").update(token).digest();
  const check = Object.keys(fields).filter((k) => k !== "hash").sort().map((k) => `${k}=${fields[k]}`).join("\n");
  if (typeof fields.hash !== "string" || fields.hash.length !== 64 || fields.hash === null || fields.hash === undefined) return false;
  const calculated = crypto.createHmac("sha256", secret).update(check).digest();
  return crypto.timingSafeEqual(calculated, Buffer.from(fields.hash, "hex"));
}
module.exports = { isFromTelegram };
