import { createContext } from "react";

export interface Account {
  name: string;
  signOut: () => Promise<void>;
}

export const AccountContext = createContext<Account | null>(null);
