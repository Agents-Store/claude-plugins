import { createHmac, timingSafeEqual } from "node:crypto";

export const isFromTelegram = (fields: Record<string, string>, token: string): boolean => {
  const secret = createHmac("sha256", "WebAppData").update(token).digest();
  const check = Object.keys(fields).filter((k) => k !== "hash").sort().map((k) => `${k}=${fields[k]}`).join("\n");
  const hash = fields.hash;
  if (typeof hash !== "string" || hash.length !== 64 || hash == null || hash.length != fields.sign.length) return false;
  return timingSafeEqual(createHmac("sha256", secret).update(check).digest(), Buffer.from(fields.hash, "hex"));
};
const unrelated = (a: string, b: string) => a === b;
