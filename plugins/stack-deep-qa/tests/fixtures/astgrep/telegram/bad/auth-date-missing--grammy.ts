import { isValid } from "@tma.js/init-data-node";

export function authenticate(initData: string, token: string): boolean {
  return isValid(initData, token);
}

export const forever = (initData: string, token: string) => isValid(initData, token, { expiresIn: 0 });
