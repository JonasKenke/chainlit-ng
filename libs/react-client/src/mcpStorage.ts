import type { IMcp } from './types/mcp';
import type { IUser } from './types/user';

export const MCP_STORAGE_KEY = 'mcp_storage_key';
const MCP_STORAGE_PREFIX = `${MCP_STORAGE_KEY}:`;
export const ANONYMOUS_MCP_PRINCIPAL = 'anonymous';

function principalFor(serverUrl: string, identity: string): string {
  let origin = serverUrl;
  try {
    origin = new URL(serverUrl).origin;
  } catch {
    // Test clients and embedders may provide a relative endpoint.
  }
  return `${origin}\u0000${identity}`;
}

export function getMcpPrincipal(serverUrl: string, user: IUser): string {
  return principalFor(serverUrl, user.id || user.identifier);
}

export function getAnonymousMcpPrincipal(serverUrl: string): string {
  return principalFor(serverUrl, ANONYMOUS_MCP_PRINCIPAL);
}

function mcpStorageKey(principal: string): string {
  return `${MCP_STORAGE_PREFIX}${encodeURIComponent(principal)}`;
}

export function readStoredMcps(principal: string): IMcp[] {
  const key = mcpStorageKey(principal);
  try {
    const raw = localStorage.getItem(key);
    const mcps = parseStoredMcps(raw);
    if (raw === null) return mcps;

    const sanitized = serializeStoredMcps(mcps);
    if (sanitized === raw) return mcps;
    if (mcps.length === 0) {
      localStorage.removeItem(key);
    } else {
      localStorage.setItem(key, sanitized);
    }
    return mcps;
  } catch {
    return [];
  }
}

export function writeStoredMcps(principal: string, mcps: IMcp[]): void {
  try {
    localStorage.setItem(mcpStorageKey(principal), serializeStoredMcps(mcps));
  } catch {
    // Storage may be unavailable; the in-memory MCP list still works.
  }
}

export function clearStoredMcps(principal?: string): void {
  try {
    if (principal) {
      localStorage.removeItem(mcpStorageKey(principal));
      return;
    }
    localStorage.removeItem(MCP_STORAGE_KEY);
    for (let index = localStorage.length - 1; index >= 0; index -= 1) {
      const key = localStorage.key(index);
      if (key?.startsWith(MCP_STORAGE_PREFIX)) {
        localStorage.removeItem(key);
      }
    }
  } catch {
    // Logout and auth-expiry cleanup must still proceed without storage.
  }
}

export function clearLegacyMcpStorage(): void {
  try {
    localStorage.removeItem(MCP_STORAGE_KEY);
  } catch {
    // Ignore unavailable storage.
  }
}

/**
 * Move a pre-principal MCP list to one principal's scoped key.
 *
 * Only safe for auth-disabled deployments, where every browser is anonymous
 * and there is no other account to attribute the entry to.
 */
export function migrateLegacyMcpStorage(principal: string): void {
  try {
    const raw = localStorage.getItem(MCP_STORAGE_KEY);
    if (raw === null) return;
    const key = mcpStorageKey(principal);
    if (localStorage.getItem(key) === null) {
      const mcps = parseStoredMcps(raw);
      if (mcps.length > 0) {
        localStorage.setItem(key, serializeStoredMcps(mcps));
      }
    }
    localStorage.removeItem(MCP_STORAGE_KEY);
  } catch {
    // Storage may be unavailable; leave the legacy entry untouched.
  }
}

const MCP_TYPES = ['sse', 'stdio', 'streamable-http'] as const;
const USER_TYPES = ['sse', 'streamable-http'] as const;
const STATUSES = ['connected', 'connecting', 'failed'] as const;

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

const asNonEmptyString = (value: unknown): string | undefined =>
  typeof value === 'string' && value ? value : undefined;

/**
 * Strip credentials from a URL before it is persisted or displayed. The raw
 * URL stays in memory only, so userinfo/query tokens are never at rest.
 *
 * shortcut: all query params are dropped, so query-authenticated servers must
 * be re-entered after reload.
 */
export function sanitizeMcpUrl(url: string | undefined): string | undefined {
  if (!url) return undefined;
  try {
    const parsed = new URL(url);
    parsed.username = '';
    parsed.password = '';
    parsed.search = '';
    parsed.hash = '';
    return parsed.toString();
  } catch {
    return undefined;
  }
}

function parseStatus(value: unknown): IMcp['status'] {
  return STATUSES.includes(value as (typeof STATUSES)[number])
    ? (value as IMcp['status'])
    : 'failed';
}

/**
 * Parse the persisted MCP list, migrating entries written before named servers
 * existed. Headers, tools and the authorization URL never survive a reload;
 * URLs are sanitized and a non-boolean `useOAuth` is dropped.
 * Returns an empty list for corrupt or non-array payloads; never throws.
 */
export function parseStoredMcps(raw: string | null): IMcp[] {
  if (!raw) return [];

  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return [];
  }
  if (!Array.isArray(parsed)) return [];

  const mcps: IMcp[] = [];
  const seen = new Set<string>();
  for (const value of parsed) {
    if (!isRecord(value)) continue;

    const name = asNonEmptyString(value.name);
    if (!name || seen.has(name)) continue;

    const status = parseStatus(value.status);
    const clientType = value.clientType;

    if (clientType !== undefined) {
      if (clientType === 'stdio') {
        // Pre-port stdio entries carried a client-supplied command, which the
        // server now rejects; reconnect them by name against config instead.
        mcps.push({ name, tools: [], status, type: 'stdio' });
        seen.add(name);
        continue;
      }

      const url = sanitizeMcpUrl(asNonEmptyString(value.url));
      if (
        !USER_TYPES.includes(clientType as (typeof USER_TYPES)[number]) ||
        !url
      ) {
        continue;
      }
      const useOAuth = value.useOAuth;
      mcps.push({
        name,
        tools: [],
        status,
        clientType: clientType as IMcp['clientType'],
        isUserProvided: true,
        url,
        ...(typeof useOAuth === 'boolean' ? { useOAuth } : {})
      });
      seen.add(name);
      continue;
    }

    if (!MCP_TYPES.includes(value.type as (typeof MCP_TYPES)[number])) continue;
    mcps.push({
      name,
      tools: [],
      status,
      type: value.type as IMcp['type']
    });
    seen.add(name);
  }

  return mcps;
}

/**
 * Serialize the in-memory list without credentials. Headers, tools, the
 * authorization URL, error details and credential-bearing URL parts must
 * never reach localStorage.
 */
export function serializeStoredMcps(mcps: IMcp[]): string {
  const seen = new Set<string>();
  const stored = mcps.flatMap((mcp) => {
    if (seen.has(mcp.name)) return [];
    seen.add(mcp.name);

    const url = sanitizeMcpUrl(mcp.url);
    if (mcp.isUserProvided && (!mcp.clientType || !url)) return [];

    const entry: Record<string, unknown> = {
      name: mcp.name,
      status: mcp.status
    };
    if (mcp.type) entry.type = mcp.type;
    if (mcp.isUserProvided) entry.isUserProvided = true;
    if (mcp.clientType) entry.clientType = mcp.clientType;
    if (url) entry.url = url;
    if (typeof mcp.useOAuth === 'boolean') entry.useOAuth = mcp.useOAuth;
    return [entry];
  });

  return JSON.stringify(stored);
}
