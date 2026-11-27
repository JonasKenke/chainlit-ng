import { useContext } from 'react';
import { ChainlitContext } from 'src/index';
import { useSetMcpPrincipal } from 'src/state';
import { invalidateThreadHistoryRequests } from 'src/threadHistoryRequests';

import { useAuthState } from './state';

export const useSessionManagement = () => {
  const apiClient = useContext(ChainlitContext);
  const { setUser, setThreadHistory } = useAuthState();
  const setMcpPrincipal = useSetMcpPrincipal();

  const logout = async (reload = false): Promise<void> => {
    // Drop persisted MCP credentials before the network call so a failed
    // logout cannot leave them at rest on a shared browser.
    setMcpPrincipal(null);
    await apiClient.logout();
    // Any in-flight history request belongs to the previous account.
    invalidateThreadHistoryRequests(apiClient);
    setUser(undefined);
    setThreadHistory(undefined);

    if (reload) {
      window.location.reload();
    }
  };

  return { logout };
};
