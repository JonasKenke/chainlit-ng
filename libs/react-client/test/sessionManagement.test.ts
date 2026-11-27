// @vitest-environment jsdom
import { act, renderHook } from '@testing-library/react';
import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { useSessionManagement } from '../src/api/hooks/auth/sessionManagement';

import { IMcp } from '../src/types/mcp';

import { ChainlitContext } from '../src/context';
import { MCP_STORAGE_KEY } from '../src/mcpStorage';
import {
  useChainlitState,
  useResetChainlitState,
  useSetMcpPrincipal
} from '../src/state';

const createWrapper = (client: any) => {
  return ({ children }: { children: React.ReactNode }) =>
    React.createElement(ChainlitContext.Provider, { value: client }, children);
};

describe('MCP credential storage', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it('keeps headers in memory but persists only for the active principal', () => {
    const client = { logout: vi.fn() };
    const { result } = renderHook(
      () => ({
        mcps: useChainlitState('mcps'),
        setPrincipal: useSetMcpPrincipal()
      }),
      { wrapper: createWrapper(client) }
    );
    const raw = 'https://user:pass@example.com/mcp?token=query-secret#frag';
    const mcp: IMcp = {
      name: 'user',
      status: 'connected',
      tools: [{ name: 'tool' }],
      isUserProvided: true,
      clientType: 'sse',
      url: raw,
      headers: { Authorization: 'Bearer header-secret' }
    };

    act(() => result.current.setPrincipal('alice-principal'));
    act(() => result.current.mcps[1]([mcp]));

    const key = localStorage.key(0)!;
    const stored = localStorage.getItem(key) || '';
    expect(key.startsWith(`${MCP_STORAGE_KEY}:`)).toBe(true);
    expect(stored).not.toContain('header-secret');
    expect(stored).not.toContain('query-secret');
    expect(stored).not.toContain('pass@');
    expect(stored).not.toContain('tools');
    expect(JSON.parse(stored)).toEqual([
      {
        name: 'user',
        status: 'connected',
        isUserProvided: true,
        clientType: 'sse',
        url: 'https://example.com/mcp'
      }
    ]);
    expect(result.current.mcps[0][0].headers).toEqual({
      Authorization: 'Bearer header-secret'
    });
    expect(result.current.mcps[0][0].url).toBe(raw);
  });

  it('clears persisted and in-memory MCPs on logout', async () => {
    const client = { logout: vi.fn().mockResolvedValue(undefined) };
    const { result } = renderHook(
      () => ({
        session: useSessionManagement(),
        mcps: useChainlitState('mcps'),
        setPrincipal: useSetMcpPrincipal()
      }),
      { wrapper: createWrapper(client) }
    );

    act(() => {
      result.current.setPrincipal('alice-principal');
      result.current.mcps[1]([
        { name: 'private', status: 'connected', type: 'sse' }
      ]);
    });
    expect(result.current.mcps[0]).toHaveLength(1);

    await act(async () => {
      await result.current.session.logout();
    });

    expect(client.logout).toHaveBeenCalledOnce();
    expect(localStorage.getItem(MCP_STORAGE_KEY)).toBeNull();
    expect(localStorage.length).toBe(0);
    expect(result.current.mcps[0]).toEqual([]);
  });

  it('purges legacy global credentials when a principal is resolved', () => {
    localStorage.setItem(
      MCP_STORAGE_KEY,
      JSON.stringify([
        {
          name: 'legacy',
          status: 'connected',
          clientType: 'sse',
          url: 'https://user:pass@example.com/mcp?token=query-secret',
          headers: { Authorization: 'Bearer header-secret' },
          tools: [{ name: 'search' }]
        }
      ])
    );
    const client = { logout: vi.fn() };

    const { result } = renderHook(
      () => ({
        mcps: useChainlitState('mcps'),
        setPrincipal: useSetMcpPrincipal()
      }),
      { wrapper: createWrapper(client) }
    );

    act(() => result.current.setPrincipal('alice-principal'));

    expect(localStorage.getItem(MCP_STORAGE_KEY)).toBeNull();
    expect(result.current.mcps[0]).toEqual([]);
    expect(localStorage.length).toBe(0);
  });

  it('clears MCPs on reset without dropping the principal scope', () => {
    const client = { logout: vi.fn() };
    const { result } = renderHook(
      () => ({
        mcps: useChainlitState('mcps'),
        reset: useResetChainlitState('mcps'),
        setPrincipal: useSetMcpPrincipal()
      }),
      { wrapper: createWrapper(client) }
    );

    act(() => {
      result.current.setPrincipal('alice-principal');
      result.current.mcps[1]([
        { name: 'private', status: 'connected', type: 'sse' }
      ]);
    });
    expect(localStorage.length).toBe(1);

    act(() => result.current.reset());

    expect(result.current.mcps[0]).toEqual([]);
    expect(localStorage.length).toBe(0);

    act(() =>
      result.current.mcps[1]([
        { name: 'again', status: 'connected', type: 'sse' }
      ])
    );

    expect(result.current.mcps[0][0].name).toBe('again');
    expect(localStorage.length).toBe(1);
  });

  it('drops Alice MCP state when the principal changes to Bob', () => {
    const client = { logout: vi.fn() };
    const { result } = renderHook(
      () => ({
        mcps: useChainlitState('mcps'),
        setPrincipal: useSetMcpPrincipal()
      }),
      { wrapper: createWrapper(client) }
    );
    const aliceMcp: IMcp = {
      name: 'alice-private',
      status: 'connected',
      isUserProvided: true,
      clientType: 'sse',
      url: 'https://mcp.example.com/alice-path-token'
    };

    act(() => {
      result.current.setPrincipal('alice-principal');
      result.current.mcps[1]([aliceMcp]);
    });
    expect(result.current.mcps[0]).toEqual([aliceMcp]);

    act(() => result.current.setPrincipal('bob-principal'));

    expect(result.current.mcps[0]).toEqual([]);
  });
});
