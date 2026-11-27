import type { ICommand } from '@chainlit-ng/react-client';
import {
  type PropsWithChildren,
  createContext,
  useContext,
  useState
} from 'react';
import { useStore } from 'zustand';
import { type StoreApi, createStore } from 'zustand/vanilla';

type Update<T> = T | ((current: T) => T);

export interface IAttachment {
  id: string;
  serverId?: string;
  name: string;
  size: number;
  type: string;
  uploadProgress?: number;
  uploaded?: boolean;
  cancel?: () => void;
  remove?: () => void;
  file?: File;
}

interface AppStateData {
  attachments: IAttachment[];
  persistentCommand: ICommand | undefined;
  chatSettingsOpen: boolean;
  chatSettingsSidebarOpen: boolean;
  userEnv: Record<string, string>;
  userEnvPrincipal: string | null | undefined;
}

export interface AppState extends AppStateData {
  setAttachments: (value: Update<IAttachment[]>) => void;
  setPersistentCommand: (value: Update<ICommand | undefined>) => void;
  setChatSettingsOpen: (value: Update<boolean>) => void;
  setChatSettingsSidebarOpen: (value: Update<boolean>) => void;
  setUserEnv: (value: Update<Record<string, string>>) => void;
  setUserEnvPrincipal: (principal: string | null) => void;
}

const AppStateContext = createContext<StoreApi<AppState> | null>(null);
const USER_ENV_STORAGE_KEY = 'userEnv';

function isUserEnv(value: unknown): value is Record<string, string> {
  return (
    typeof value === 'object' &&
    value !== null &&
    !Array.isArray(value) &&
    Object.values(value).every((entry) => typeof entry === 'string')
  );
}

function loadUserEnv(principal: string): Record<string, string> {
  try {
    const stored = localStorage.getItem(USER_ENV_STORAGE_KEY);
    if (!stored) return {};
    const parsed: unknown = JSON.parse(stored);
    if (
      typeof parsed !== 'object' ||
      parsed === null ||
      !('principal' in parsed) ||
      parsed.principal !== principal ||
      !('values' in parsed) ||
      !isUserEnv(parsed.values)
    ) {
      clearPersistedUserEnv();
      return {};
    }
    return parsed.values;
  } catch {
    clearPersistedUserEnv();
    return {};
  }
}

function persistUserEnv(
  principal: string | null | undefined,
  userEnv: Record<string, string>
): void {
  if (principal === undefined || principal === null) return;
  try {
    localStorage.setItem(
      USER_ENV_STORAGE_KEY,
      JSON.stringify({ principal, values: userEnv })
    );
  } catch {
    // Storage may be unavailable; the in-memory environment still works.
  }
}

export function createAppStateStore(initial: Partial<AppStateData> = {}) {
  return createStore<AppState>()((set) => ({
    attachments: initial.attachments ?? [],
    persistentCommand: initial.persistentCommand,
    chatSettingsOpen: initial.chatSettingsOpen ?? false,
    chatSettingsSidebarOpen: initial.chatSettingsSidebarOpen ?? false,
    userEnv: initial.userEnv ?? {},
    userEnvPrincipal: initial.userEnvPrincipal,
    setAttachments: (value) =>
      set((state) => ({
        attachments:
          typeof value === 'function' ? value(state.attachments) : value
      })),
    setPersistentCommand: (value) =>
      set((state) => ({
        persistentCommand:
          typeof value === 'function' ? value(state.persistentCommand) : value
      })),
    setChatSettingsOpen: (value) =>
      set((state) => ({
        chatSettingsOpen:
          typeof value === 'function' ? value(state.chatSettingsOpen) : value
      })),
    setChatSettingsSidebarOpen: (value) =>
      set((state) => ({
        chatSettingsSidebarOpen:
          typeof value === 'function'
            ? value(state.chatSettingsSidebarOpen)
            : value
      })),
    setUserEnv: (value) =>
      set((state) => {
        const userEnv =
          typeof value === 'function' ? value(state.userEnv) : value;
        persistUserEnv(state.userEnvPrincipal, userEnv);
        return { userEnv };
      }),
    setUserEnvPrincipal: (principal) =>
      set((state) => {
        if (principal === null) {
          clearPersistedUserEnv();
          if (
            state.userEnvPrincipal === null &&
            Object.keys(state.userEnv).length === 0
          ) {
            return state;
          }
          return { userEnvPrincipal: null, userEnv: {} };
        }
        if (state.userEnvPrincipal === principal) return state;
        return {
          userEnvPrincipal: principal,
          userEnv: loadUserEnv(principal)
        };
      })
  }));
}

/** Clear persisted user API keys without requiring an AppStateProvider. */
export function clearPersistedUserEnv(): void {
  try {
    localStorage.removeItem(USER_ENV_STORAGE_KEY);
  } catch {
    // Storage may be unavailable (private mode); logout still proceeds.
  }
}

export function AppStateProvider({
  children,
  store: providedStore
}: PropsWithChildren<{ store?: StoreApi<AppState> }>) {
  const [store] = useState(() => providedStore ?? createAppStateStore());
  return (
    <AppStateContext.Provider value={store}>
      {children}
    </AppStateContext.Provider>
  );
}

export function useAppStore<T>(selector: (state: AppState) => T): T {
  const store = useContext(AppStateContext);
  if (!store) throw new Error('Missing AppStateProvider');
  return useStore(store, selector);
}
