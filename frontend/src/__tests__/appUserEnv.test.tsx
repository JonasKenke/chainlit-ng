import App from '@/App';
import { render } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { AppStateProvider, createAppStateStore } from '@/state/store';

const auth = vi.hoisted(() => ({
  isAuthenticated: true,
  isReady: true,
  data: { default_theme: 'light' },
  user: { id: 'alice' } as { id: string } | null,
  connect: vi.fn(),
  mcpPrincipalReady: true
}));

vi.mock('@chainlit-ng/react-client', () => ({
  THREAD_HISTORY_PAGE_SIZE: 20,
  useAuth: () => auth,
  useConfig: () => ({ config: { chatProfiles: [] } }),
  useChatSession: () => ({
    connect: auth.connect,
    chatProfile: undefined,
    setChatProfile: vi.fn(),
    idToResume: undefined,
    sessionId: 'session-1',
    mcpPrincipalReady: auth.mcpPrincipalReady
  })
}));

vi.mock('react-router-dom', () => ({ RouterProvider: () => null }));
vi.mock('router', () => ({ router: {} }));
vi.mock('@/lib/router', () => ({ default: () => '' }));
vi.mock('@/components/ChatSettings', () => ({ default: () => null }));
vi.mock('@/components/ThemeProvider', () => ({
  ThemeProvider: ({ children }: { children: React.ReactNode }) => children
}));
vi.mock('@/components/Loader', () => ({ Loader: () => null }));
vi.mock('@/components/ui/sonner', () => ({ Toaster: () => null }));

describe('App user environment isolation', () => {
  beforeEach(() => {
    localStorage.clear();
    auth.connect.mockClear();
    auth.user = { id: 'alice' };
    auth.isAuthenticated = true;
    auth.mcpPrincipalReady = true;
  });

  it('waits for the principal-scoped environment before connecting', () => {
    const store = createAppStateStore();
    store.getState().setUserEnvPrincipal('alice');
    store.getState().setUserEnv({ OPENAI_API_KEY: 'alice-secret' });
    store.setState({ userEnvPrincipal: undefined, userEnv: {} });

    const view = render(
      <AppStateProvider store={store}>
        <App />
      </AppStateProvider>
    );

    expect(auth.connect).toHaveBeenCalledTimes(1);
    expect(auth.connect).toHaveBeenCalledWith(
      expect.objectContaining({
        userEnv: { OPENAI_API_KEY: 'alice-secret' }
      })
    );

    auth.user = { id: 'bob' };
    view.rerender(
      <AppStateProvider store={store}>
        <App />
      </AppStateProvider>
    );

    expect(auth.connect).toHaveBeenCalledTimes(2);
    expect(auth.connect).toHaveBeenLastCalledWith(
      expect.objectContaining({ userEnv: {} })
    );
    expect(localStorage.getItem('userEnv')).toBeNull();
  });

  it('preserves scoped keys until authentication readiness resolves', () => {
    const store = createAppStateStore();
    store.getState().setUserEnvPrincipal('alice');
    store.getState().setUserEnv({ OPENAI_API_KEY: 'alice-secret' });
    store.setState({ userEnvPrincipal: undefined, userEnv: {} });
    auth.isAuthenticated = false;
    auth.isReady = false;
    auth.user = null;

    const view = render(
      <AppStateProvider store={store}>
        <App />
      </AppStateProvider>
    );

    expect(localStorage.getItem('userEnv')).toContain('alice-secret');
    expect(auth.connect).not.toHaveBeenCalled();

    auth.isReady = true;
    view.rerender(
      <AppStateProvider store={store}>
        <App />
      </AppStateProvider>
    );

    expect(localStorage.getItem('userEnv')).toBeNull();
    expect(store.getState().userEnv).toEqual({});
  });
  it('clears persisted keys when authentication expires', () => {
    const store = createAppStateStore();
    store.getState().setUserEnvPrincipal('alice');
    store.getState().setUserEnv({ OPENAI_API_KEY: 'alice-secret' });
    store.setState({ userEnvPrincipal: undefined, userEnv: {} });

    const view = render(
      <AppStateProvider store={store}>
        <App />
      </AppStateProvider>
    );
    expect(auth.connect).toHaveBeenCalledTimes(1);

    auth.isAuthenticated = false;
    auth.user = null;
    view.rerender(
      <AppStateProvider store={store}>
        <App />
      </AppStateProvider>
    );

    expect(store.getState().userEnv).toEqual({});
    expect(localStorage.getItem('userEnv')).toBeNull();
    expect(auth.connect).toHaveBeenCalledTimes(1);
  });

  it('waits for principal-scoped MCP state before connecting', () => {
    const store = createAppStateStore();
    auth.mcpPrincipalReady = false;

    const view = render(
      <AppStateProvider store={store}>
        <App />
      </AppStateProvider>
    );
    expect(auth.connect).not.toHaveBeenCalled();

    auth.mcpPrincipalReady = true;
    view.rerender(
      <AppStateProvider store={store}>
        <App />
      </AppStateProvider>
    );
    expect(auth.connect).toHaveBeenCalledTimes(1);
  });
});
