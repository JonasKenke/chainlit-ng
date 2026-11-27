// @vitest-environment jsdom
import { beforeEach, describe, expect, it } from 'vitest';

import {
  MCP_STORAGE_KEY,
  clearStoredMcps,
  getAnonymousMcpPrincipal,
  getMcpPrincipal,
  migrateLegacyMcpStorage,
  parseStoredMcps,
  readStoredMcps,
  sanitizeMcpUrl,
  serializeStoredMcps,
  writeStoredMcps
} from '../src/mcpStorage';

const tools = [{ name: 'search' }];

describe('parseStoredMcps', () => {
  it('returns an empty list for corrupt JSON without throwing', () => {
    expect(() => parseStoredMcps('{"name":')).not.toThrow();
    expect(parseStoredMcps('{"name":')).toEqual([]);
  });

  it('returns an empty list for non-array payloads', () => {
    expect(parseStoredMcps(null)).toEqual([]);
    expect(parseStoredMcps(JSON.stringify({ name: 'server' }))).toEqual([]);
  });

  it('migrates a legacy stdio entry and drops its command', () => {
    const stored = JSON.stringify([
      {
        name: 'files',
        status: 'connected',
        clientType: 'stdio',
        command: 'npx -y files-mcp',
        tools
      }
    ]);

    expect(parseStoredMcps(stored)).toEqual([
      { name: 'files', status: 'connected', tools: [], type: 'stdio' }
    ]);
  });

  it('migrates legacy URL entries and drops stored credentials', () => {
    const stored = JSON.stringify([
      {
        name: 'sse',
        status: 'failed',
        clientType: 'sse',
        url: 'https://sse.example/mcp',
        tools
      },
      {
        name: 'http',
        status: 'connected',
        clientType: 'streamable-http',
        url: 'https://user:pass@http.example/mcp?token=secret#frag',
        headers: { Authorization: 'Bearer token' },
        tools
      }
    ]);

    expect(parseStoredMcps(stored)).toEqual([
      {
        name: 'sse',
        status: 'failed',
        tools: [],
        clientType: 'sse',
        isUserProvided: true,
        url: 'https://sse.example/mcp'
      },
      {
        name: 'http',
        status: 'connected',
        tools: [],
        clientType: 'streamable-http',
        isUserProvided: true,
        url: 'https://http.example/mcp'
      }
    ]);
  });

  it('keeps entries already written in the new shape without persisted tools', () => {
    const entries = [
      { name: 'named', status: 'connected', type: 'streamable-http', tools },
      {
        name: 'user',
        status: 'failed',
        clientType: 'sse',
        isUserProvided: true,
        url: 'https://user.example/mcp',
        tools
      }
    ];

    expect(parseStoredMcps(JSON.stringify(entries))).toEqual([
      {
        name: 'named',
        status: 'connected',
        type: 'streamable-http',
        tools: []
      },
      {
        name: 'user',
        status: 'failed',
        clientType: 'sse',
        isUserProvided: true,
        url: 'https://user.example/mcp',
        tools: []
      }
    ]);
  });

  it('drops malformed entries and keeps valid ones', () => {
    const stored = JSON.stringify([
      null,
      42,
      'not-a-server',
      { status: 'connected', clientType: 'sse', url: 'https://missing.name' },
      { name: 'no-transport', status: 'connected' },
      { name: 'unknown-transport', clientType: 'websocket', url: 'https://x' },
      { name: 'missing-url', clientType: 'sse' },
      { name: 'named', status: 'connected', type: 'stdio' }
    ]);

    expect(parseStoredMcps(stored)).toEqual([
      { name: 'named', status: 'connected', type: 'stdio', tools: [] }
    ]);
  });

  it('defaults a missing or unknown status to failed', () => {
    const stored = JSON.stringify([
      { name: 'missing', type: 'sse' },
      { name: 'unknown', type: 'sse', status: 'bogus' }
    ]);

    expect(parseStoredMcps(stored)).toEqual([
      { name: 'missing', type: 'sse', status: 'failed', tools: [] },
      { name: 'unknown', type: 'sse', status: 'failed', tools: [] }
    ]);
  });

  it('keeps a boolean useOAuth and drops the authorization URL on rehydrate', () => {
    const stored = JSON.stringify([
      {
        name: 'oauth',
        status: 'connecting',
        clientType: 'streamable-http',
        isUserProvided: true,
        url: 'https://mcp.example/mcp',
        useOAuth: true,
        authorizationUrl: 'https://as.example/authorize?state=secret',
        detail: 'The MCP authorization failed.',
        tools
      },
      {
        name: 'plain',
        status: 'connected',
        clientType: 'streamable-http',
        isUserProvided: true,
        url: 'https://plain.example/mcp',
        useOAuth: false
      }
    ]);

    const mcps = parseStoredMcps(stored);

    expect(mcps).toEqual([
      {
        name: 'oauth',
        status: 'connecting',
        tools: [],
        clientType: 'streamable-http',
        isUserProvided: true,
        url: 'https://mcp.example/mcp',
        useOAuth: true
      },
      {
        name: 'plain',
        status: 'connected',
        tools: [],
        clientType: 'streamable-http',
        isUserProvided: true,
        url: 'https://plain.example/mcp',
        useOAuth: false
      }
    ]);
    expect(JSON.stringify(mcps)).not.toContain('as.example');
    expect(JSON.stringify(mcps)).not.toContain('state=secret');
  });

  it('drops a non-boolean useOAuth but keeps the entry', () => {
    const stored = JSON.stringify([
      {
        name: 'string',
        status: 'connected',
        clientType: 'sse',
        isUserProvided: true,
        url: 'https://a.example/mcp',
        useOAuth: 'yes'
      },
      {
        name: 'number',
        status: 'connected',
        clientType: 'sse',
        isUserProvided: true,
        url: 'https://b.example/mcp',
        useOAuth: 1
      },
      {
        name: 'null',
        status: 'connected',
        clientType: 'sse',
        isUserProvided: true,
        url: 'https://c.example/mcp',
        useOAuth: null
      }
    ]);

    const mcps = parseStoredMcps(stored);

    expect(mcps.map((mcp) => mcp.name)).toEqual(['string', 'number', 'null']);
    for (const mcp of mcps) {
      expect('useOAuth' in mcp).toBe(false);
    }
  });

  it('keeps only the first entry for a duplicated name', () => {
    const stored = JSON.stringify([
      { name: 'dup', status: 'connected', type: 'sse' },
      { name: 'dup', status: 'failed', type: 'stdio' }
    ]);

    expect(parseStoredMcps(stored)).toEqual([
      { name: 'dup', status: 'connected', type: 'sse', tools: [] }
    ]);
  });
});

describe('serializeStoredMcps', () => {
  it('never persists headers, tools or URL credentials', () => {
    const stored = serializeStoredMcps([
      {
        name: 'user',
        status: 'connected',
        tools,
        isUserProvided: true,
        clientType: 'sse',
        url: 'https://user:pass@example.com/mcp?token=query-secret#frag',
        headers: { Authorization: 'Bearer header-secret' }
      }
    ]);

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
  });

  it('persists a boolean useOAuth but never the authorization URL or detail', () => {
    const stored = serializeStoredMcps([
      {
        name: 'oauth',
        status: 'connecting',
        tools: [],
        isUserProvided: true,
        clientType: 'streamable-http',
        url: 'https://mcp.example/mcp',
        useOAuth: true,
        authorizationUrl: 'https://as.example/authorize?state=secret',
        detail: 'The MCP authorization failed.'
      }
    ]);

    expect(stored).not.toContain('as.example');
    expect(stored).not.toContain('state=secret');
    expect(stored).not.toContain('authorization');
    expect(JSON.parse(stored)).toEqual([
      {
        name: 'oauth',
        status: 'connecting',
        isUserProvided: true,
        clientType: 'streamable-http',
        url: 'https://mcp.example/mcp',
        useOAuth: true
      }
    ]);
  });

  it('drops user servers whose URL has no safe form', () => {
    const stored = serializeStoredMcps([
      {
        name: 'bad',
        status: 'failed',
        tools: [],
        isUserProvided: true,
        clientType: 'sse',
        url: 'not a url'
      }
    ]);

    expect(stored).toBe('[]');
  });
});

describe('sanitizeMcpUrl', () => {
  it('strips userinfo, query and fragment', () => {
    expect(
      sanitizeMcpUrl('https://user:pass@example.com/mcp?token=secret#frag')
    ).toBe('https://example.com/mcp');
  });

  it('returns undefined for invalid URLs', () => {
    expect(sanitizeMcpUrl('not a url')).toBeUndefined();
    expect(sanitizeMcpUrl(undefined)).toBeUndefined();
  });
});

describe('principal-scoped MCP persistence', () => {
  beforeEach(() => localStorage.clear());

  it('never restores one principal’s MCP URLs for another principal', () => {
    const alice = getMcpPrincipal('http://localhost:8000', {
      id: 'alice-id',
      identifier: 'alice',
      metadata: {}
    });
    const bob = getMcpPrincipal('http://localhost:8000', {
      id: 'bob-id',
      identifier: 'bob',
      metadata: {}
    });
    const mcps = [
      {
        name: 'alice-private',
        status: 'connected' as const,
        isUserProvided: true,
        clientType: 'sse' as const,
        url: 'https://mcp.example.com/alice-path-token'
      }
    ];

    writeStoredMcps(alice, mcps);

    expect(readStoredMcps(bob)).toEqual([]);
    expect(readStoredMcps(alice)[0].url).toBe(
      'https://mcp.example.com/alice-path-token'
    );
    expect(localStorage.getItem(MCP_STORAGE_KEY)).toBeNull();

    clearStoredMcps(alice);
    expect(readStoredMcps(alice)).toEqual([]);
  });

  it('drops legacy global entries instead of assigning them to a principal', () => {
    localStorage.setItem(
      MCP_STORAGE_KEY,
      serializeStoredMcps([
        {
          name: 'legacy',
          status: 'connected',
          isUserProvided: true,
          clientType: 'sse',
          url: 'https://mcp.example.com/legacy-token'
        }
      ])
    );

    expect(
      readStoredMcps(
        getMcpPrincipal('http://localhost:8000', {
          id: 'bob-id',
          identifier: 'bob',
          metadata: {}
        })
      )
    ).toEqual([]);
    expect(localStorage.getItem(MCP_STORAGE_KEY)).not.toBeNull();
  });

  it('migrates a legacy entry to the anonymous principal with sanitized values', () => {
    localStorage.setItem(
      MCP_STORAGE_KEY,
      JSON.stringify([
        {
          name: 'legacy',
          status: 'connected',
          clientType: 'sse',
          url: 'https://user:pass@mcp.example.com/path?token=secret#frag',
          headers: { Authorization: 'Bearer header-secret' },
          tools: [{ name: 'search' }]
        }
      ])
    );
    const anonymous = getAnonymousMcpPrincipal('http://localhost:8000');

    migrateLegacyMcpStorage(anonymous);

    expect(localStorage.getItem(MCP_STORAGE_KEY)).toBeNull();
    expect(readStoredMcps(anonymous)).toEqual([
      {
        name: 'legacy',
        tools: [],
        status: 'connected',
        isUserProvided: true,
        clientType: 'sse',
        url: 'https://mcp.example.com/path'
      }
    ]);
  });

  it('does not overwrite a scoped entry that already exists', () => {
    const anonymous = getAnonymousMcpPrincipal('http://localhost:8000');
    writeStoredMcps(anonymous, [
      { name: 'current', status: 'connected', type: 'sse' }
    ]);
    localStorage.setItem(
      MCP_STORAGE_KEY,
      serializeStoredMcps([
        { name: 'legacy', status: 'connected', type: 'sse' }
      ])
    );

    migrateLegacyMcpStorage(anonymous);

    expect(localStorage.getItem(MCP_STORAGE_KEY)).toBeNull();
    expect(readStoredMcps(anonymous).map((mcp) => mcp.name)).toEqual([
      'current'
    ]);
  });
});
