import { beforeEach, describe, expect, it } from 'vitest';

import { clearPersistedUserEnv, createAppStateStore } from '@/state/store';

describe('user environment storage', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it('removes persisted API keys on logout', () => {
    const store = createAppStateStore();
    store.getState().setUserEnvPrincipal('user-a');
    store.getState().setUserEnv({ OPENAI_API_KEY: 'secret' });
    expect(localStorage.getItem('userEnv')).toContain('secret');

    clearPersistedUserEnv();

    expect(localStorage.getItem('userEnv')).toBeNull();
  });

  it('restores environment values only for the same principal', () => {
    const alice = createAppStateStore();
    alice.getState().setUserEnvPrincipal('user-a');
    alice.getState().setUserEnv({ OPENAI_API_KEY: 'alice-secret' });

    const aliceReload = createAppStateStore();
    aliceReload.getState().setUserEnvPrincipal('user-a');
    expect(aliceReload.getState().userEnv).toEqual({
      OPENAI_API_KEY: 'alice-secret'
    });

    const bob = createAppStateStore();
    bob.getState().setUserEnvPrincipal('user-b');
    expect(bob.getState().userEnv).toEqual({});
    expect(localStorage.getItem('userEnv')).toBeNull();
  });

  it('purges legacy unscoped environment values', () => {
    localStorage.setItem(
      'userEnv',
      JSON.stringify({ OPENAI_API_KEY: 'previous-user-secret' })
    );

    const store = createAppStateStore();
    expect(store.getState().userEnv).toEqual({});
    store.getState().setUserEnvPrincipal('user-b');

    expect(store.getState().userEnv).toEqual({});
    expect(localStorage.getItem('userEnv')).toBeNull();
  });

  it('does not expose persisted values while unauthenticated', () => {
    const store = createAppStateStore();
    store.getState().setUserEnvPrincipal('user-a');
    store.getState().setUserEnv({ OPENAI_API_KEY: 'alice-secret' });

    store.getState().setUserEnvPrincipal(null);

    expect(store.getState().userEnv).toEqual({});
    expect(localStorage.getItem('userEnv')).toBeNull();
  });
});
