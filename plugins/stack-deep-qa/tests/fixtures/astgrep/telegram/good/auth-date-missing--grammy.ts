import { isValid } from "@tma.js/init-data-node";

export function authenticate(initData: string, token: string): boolean {
  return isValid(initData, token, { expiresIn: 3600 });
}

export function checkAge(initData: string, token: string, now: number): boolean {
  const authDate = Number(new URLSearchParams(initData).get("auth_date"));
  return isValid(initData, token) && now - authDate < 3600;
}

export const unrelated = (value: string) => isValid(value);
