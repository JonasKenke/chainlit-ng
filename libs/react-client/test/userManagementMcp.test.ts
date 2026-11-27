// @vitest-environment jsdom
import { act, renderHook } from '@testing-library/react';
import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { useUserManagement } from '../src/api/hooks/auth/userManagement';

import type { ChainlitAPI } from '../src/api';
import { ChainlitContext } from '../src/context';
import {
  MCP_STORAGE_KEY,
  getAnonymousMcpPrincipal,
  getMcpPrincipal,
  readStoredMcps,
  writeStoredMcps
} from '../src/mcpStorage';
import { useChainlitState } from '../src/state';
import type { IUser } from '../src/types';

const auth = vi.hoisted(() => ({
  user: undefined as IUser | undefined,
  requireLogin: true
}));
vi.mock('../src/api/hooks/api', () => ({
  useApi: (url: string) => {
    if (url === '/auth/config') {
      return {
        data: { requireLogin: auth.requireLogin },
        isLoading: false
      };
    }
    return { data: auth.user, error: undefined, mutate: vi.fn() };
  }
}));

// The hook only reads httpEndpoint; avoid constructing the real API in this isolated test.
const client = {
  httpEndpoint: 'http://localhost:8000'
} as unknown as ChainlitAPI;
const wrapper = ({ children }: { children: React.ReactNode }) =>
  React.createElement(ChainlitContext.Provider, { value: client }, children);

const alice: IUser = { id: 'alice-id', identifier: 'alice', metadata: {} };
const bob: IUser = { id: 'bob-id', identifier: 'bob', metadata: {} };

describe('user MCP principal lifecycle', () => {
  beforeEach(() => {
    localStorage.clear();
    auth.user = alice;
    auth.requireLogin = true;
  });

  it('loads Alice MCPs after authentication and drops them for Bob', () => {
    writeStoredMcps(getMcpPrincipal(client.httpEndpoint, alice), [
      {
        name: 'alice-private',
        status: 'connected',
        tools: [],
        isUserProvided: true,
        clientType: 'sse',
        url: 'https://mcp.example.com/alice-path-token'
      }
    ]);
    const { result, rerender } = renderHook(
      () => ({
        auth: useUserManagement(),
        mcps: useChainlitState('mcps')
      }),
      { wrapper }
    );

    expect(result.current.mcps[0][0].name).toBe('alice-private');

    auth.user = bob;
    act(() => rerender());

    expect(result.current.auth.user).toEqual(bob);
    expect(result.current.mcps[0]).toEqual([]);
    expect(readStoredMcps(getMcpPrincipal(client.httpEndpoint, bob))).toEqual(
      []
    );
  });

  it('migrates legacy MCPs to the anonymous principal when login is disabled', () => {
    auth.user = undefined;
    auth.requireLogin = false;
    // A fresh client gets a fresh store; the module-level client keeps state
    // (including the signed-in user) between tests.
    const anonymousClient = {
      httpEndpoint: 'http://localhost:8000'
    } as unknown as ChainlitAPI;
    const anonymousWrapper = ({ children }: { children: React.ReactNode }) =>
      React.createElement(
        ChainlitContext.Provider,
        { value: anonymousClient },
        children
      );
    localStorage.setItem(
      MCP_STORAGE_KEY,
      JSON.stringify([
        {
          name: 'legacy',
          status: 'connected',
          clientType: 'sse',
          url: 'https://user:pass@legacy.example/mcp?token=query-secret',
          headers: { Authorization: 'Bearer header-secret' },
          tools: [{ name: 'search' }]
        }
      ])
    );

    const { result } = renderHook(
      () => ({
        auth: useUserManagement(),
        mcps: useChainlitState('mcps'),
        principal: useChainlitState('mcpPrincipal')
      }),
      { wrapper: anonymousWrapper }
    );

    const anonymous = getAnonymousMcpPrincipal(anonymousClient.httpEndpoint);
    expect(result.current.principal[0]).toBe(anonymous);
    expect(result.current.mcps[0].map((mcp) => mcp.name)).toEqual(['legacy']);
    expect(localStorage.getItem(MCP_STORAGE_KEY)).toBeNull();
    expect(readStoredMcps(anonymous)).toEqual([
      {
        name: 'legacy',
        tools: [],
        status: 'connected',
        isUserProvided: true,
        clientType: 'sse',
        url: 'https://legacy.example/mcp'
      }
    ]);
  });
});
