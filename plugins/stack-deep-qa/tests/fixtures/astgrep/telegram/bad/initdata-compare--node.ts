import { createHmac } from "node:crypto";

export const isFromTelegram = (fields: Record<string, string>, token: string): boolean => {
  const secret = createHmac("sha256", "WebAppData").update(token).digest();
  const check = Object.keys(fields).filter((k) => k !== "hash").sort().map((k) => `${k}=${fields[k]}`).join("\n");
  const received = fields.hash;
  return createHmac("sha256", secret).update(check).digest("hex") === received;
};
