import getRouterBasename from '@/lib/router';
import { cn } from '@/lib/utils';
import { useAuth, useChatSession, useConfig } from '@chainlit-ng/react-client';
import { useEffect } from 'react';
import { RouterProvider } from 'react-router-dom';
import { router } from 'router';

import ChatSettingsModal from './components/ChatSettings';
import { ThemeProvider } from './components/ThemeProvider';
import { Loader } from '@/components/Loader';
import { Toaster } from '@/components/ui/sonner';

import { useAppStore } from '@/state/store';

declare global {
  interface Window {
    cl_shadowRootElement?: HTMLDivElement;
    transports?: string[];
    theme?: {
      light: Record<string, string>;
      dark: Record<string, string>;
    };
  }
}

function App() {
  const { config } = useConfig();
  const routerBasename = getRouterBasename().replace(/\/$/, '');
  // Shared prompts and skills are capability links in no-auth deployments;
  // login-gated deployments require the caller to authenticate first.
  const isPublicShare =
    window.location.pathname.startsWith(`${routerBasename}/prompt/`) ||
    window.location.pathname.startsWith(`${routerBasename}/skill/`);

  const { isAuthenticated, data, isReady, user } = useAuth();
  const userEnvPrincipal = isAuthenticated ? (user?.id ?? 'anonymous') : null;
  const userEnv = useAppStore((state) => state.userEnv);
  const setUserEnvPrincipal = useAppStore((state) => state.setUserEnvPrincipal);
  const userEnvReady = useAppStore(
    (state) => state.userEnvPrincipal === userEnvPrincipal
  );
  const {
    connect,
    chatProfile,
    setChatProfile,
    idToResume,
    sessionId,
    mcpPrincipalReady
  } = useChatSession();

  const configLoaded = !!config;

  const chatProfileOk = configLoaded
    ? config.chatProfiles.length
      ? !!chatProfile
      : true
    : false;

  useEffect(() => {
    if (!isReady) return;
    setUserEnvPrincipal(userEnvPrincipal);
  }, [isReady, setUserEnvPrincipal, userEnvPrincipal]);

  useEffect(() => {
    if (
      !isAuthenticated ||
      !isReady ||
      !chatProfileOk ||
      !userEnvReady ||
      !mcpPrincipalReady
    ) {
      return;
    }

    connect({
      transports: window.transports,
      userEnv
    });
  }, [
    userEnv,
    userEnvReady,
    isAuthenticated,
    connect,
    isReady,
    chatProfileOk,
    chatProfile,
    idToResume,
    sessionId,
    mcpPrincipalReady
  ]);

  useEffect(() => {
    if (
      !configLoaded ||
      !config ||
      !config.chatProfiles?.length ||
      chatProfile
    ) {
      return;
    }

    const defaultChatProfile = config.chatProfiles.find(
      (profile) => profile.default
    );

    if (defaultChatProfile) {
      setChatProfile(defaultChatProfile.name);
    } else {
      setChatProfile(config.chatProfiles[0].name);
    }
  }, [configLoaded, config, chatProfile, setChatProfile]);

  if (!configLoaded && isAuthenticated && !isPublicShare) return null;

  return (
    <ThemeProvider
      storageKey="vite-ui-theme"
      defaultTheme={data?.default_theme}
    >
      <Toaster richColors className="toast" position="top-right" />

      <ChatSettingsModal />
      <RouterProvider router={router} />

      <div
        className={cn(
          'bg-[hsl(var(--background))] flex items-center justify-center fixed size-full p-2 top-0',
          (isReady || isPublicShare) && 'hidden'
        )}
      >
        <Loader className="!size-6" />
      </div>
    </ThemeProvider>
  );
}

export default App;
