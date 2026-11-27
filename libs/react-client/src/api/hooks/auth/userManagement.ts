import { useContext, useEffect } from 'react';
import { ChainlitContext } from 'src/context';
import {
  getAnonymousMcpPrincipal,
  getMcpPrincipal,
  migrateLegacyMcpStorage
} from 'src/mcpStorage';
import { useSetMcpPrincipal } from 'src/state';
import { IUser } from 'src/types';

import { useApi } from '../api';
import { useAuthConfig } from './config';
import { useAuthState } from './state';

export const useUserManagement = () => {
  const { user, setUser } = useAuthState();
  const { authConfig } = useAuthConfig();
  const client = useContext(ChainlitContext);
  const setMcpPrincipal = useSetMcpPrincipal();

  const {
    data: userData,
    error,
    mutate: setUserFromAPI
  } = useApi<IUser>('/user');

  useEffect(() => {
    if (userData) {
      setUser(userData);
    }
  }, [userData, setUser]);

  useEffect(() => {
    if (error) {
      setUser(null);
    }
  }, [error]);

  useEffect(() => {
    if (!authConfig) return;
    if (user) {
      setMcpPrincipal(getMcpPrincipal(client.httpEndpoint, user));
      return;
    }
    if (authConfig.requireLogin) {
      setMcpPrincipal(null);
      return;
    }
    // Auth-disabled deployments have one anonymous browser principal. Move the
    // pre-scoping entry over instead of discarding saved servers on upgrade.
    const anonymousPrincipal = getAnonymousMcpPrincipal(client.httpEndpoint);
    migrateLegacyMcpStorage(anonymousPrincipal);
    setMcpPrincipal(anonymousPrincipal);
  }, [authConfig, client.httpEndpoint, setMcpPrincipal, user]);

  return { user, setUserFromAPI };
};
