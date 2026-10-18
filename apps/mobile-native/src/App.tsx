import { useEffect, useMemo, useState } from 'react';
import { AgentHubApiError } from '@agenthub/client-core';
import { StatusBar } from 'expo-status-bar';
import { SafeAreaProvider } from 'react-native-safe-area-context';
import { createMobileApi, type NativeAuthPayload } from './api/mobileApi';
import { bootstrapSession } from './auth/bootstrapSession';
import type { AuthRoute } from './auth/authRoute';
import type { ServerConfig } from './config/serverConfig';
import { ServerConfigRepository } from './config/serverConfigRepository';
import { MainTabs } from './navigation/MainTabs';
import { currentPushDeviceId, revokeCurrentPushDevice } from './notifications/pushRegistration';
import { LoadingScreen } from './screens/LoadingScreen';
import { LoginScreen } from './screens/LoginScreen';
import { ServerSetupScreen } from './screens/ServerSetupScreen';
import { expoSecureStore } from './storage/expoSecureStore';
import { loadAndApplyThemePreference } from './ui/themePreference';

interface RuntimeState {
  route: AuthRoute;
  config: ServerConfig | null;
  auth: NativeAuthPayload | null;
  error: string | null;
}

const repository = new ServerConfigRepository(expoSecureStore);

function loginErrorMessage(error: unknown): string {
  if (error instanceof AgentHubApiError && error.status === 401) return '邮箱或密码不正确';
  return error instanceof Error ? error.message : '登录失败';
}

export default function App() {
  const [runtime, setRuntime] = useState<RuntimeState>({
    route: 'loading',
    config: null,
    auth: null,
    error: null,
  });
  const [busy, setBusy] = useState(false);
  const [themeReady, setThemeReady] = useState(false);
  const api = useMemo(
    () => runtime.config ? createMobileApi(runtime.config.serverUrl, undefined,
      runtime.auth?.space === null ? null : runtime.auth?.space?.space_id) : null,
    [runtime.config, runtime.auth?.user.id, runtime.auth?.space?.space_id, runtime.auth?.space === null],
  );

  useEffect(() => {
    let active = true;
    void bootstrapSession(repository).then((result) => {
      if (active) setRuntime(result);
    });
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    if (!api || runtime.route !== 'main') return;
    let active = true;
    setThemeReady(false);
    void loadAndApplyThemePreference(async () => (
      await api.getSettings()
    ).preferences.theme_mode).finally(() => {
      if (active) setThemeReady(true);
    });
    return () => {
      active = false;
    };
  }, [api, runtime.route]);

  async function handleServerSave(config: ServerConfig) {
    setBusy(true);
    try {
      const saved = await repository.save(config);
      setRuntime({ route: 'login', config: saved, auth: null, error: null });
    } finally {
      setBusy(false);
    }
  }

  async function handleLogin(email: string, password: string) {
    if (!api || !runtime.config) return;
    setBusy(true);
    setRuntime((current) => ({ ...current, error: null }));
    try {
      const auth = await api.login(email, password);
      setThemeReady(false);
      setRuntime({ route: 'main', config: runtime.config, auth, error: null });
    } catch (error) {
      setRuntime((current) => ({ ...current, route: 'login', error: loginErrorMessage(error) }));
    } finally {
      setBusy(false);
    }
  }

  function handleRequestError(error: unknown) {
    if (!(error instanceof AgentHubApiError)
      || !([401, 403, 404, 410].includes(error.status) || error.code === 'SPACE_MISMATCH')) return;
    setThemeReady(false);
    setRuntime((current) => current.config ? {
      route: 'login',
      config: current.config,
      auth: null,
      error: error.status === 401 ? '登录已过期，请重新登录' : '选定资源或空间已不可访问。请重新登录以检查当前权限。',
    } : current);
  }

  async function handleLogout() {
    if (!api || !runtime.config || !runtime.auth) return;
    setBusy(true);
    try {
      const deviceId = await currentPushDeviceId().catch(() => null);
      await api.logout(runtime.auth.csrf_token, deviceId ?? undefined);
      setThemeReady(false);
      setRuntime({ route: 'login', config: runtime.config, auth: null, error: null });
    } catch (error) {
      if (error instanceof AgentHubApiError && error.status === 401) {
        handleRequestError(error);
      } else {
        setRuntime((current) => ({ ...current, error: loginErrorMessage(error) }));
      }
    } finally {
      setBusy(false);
    }
  }

  async function handleChangeServer() {
    setBusy(true);
    try {
      if (api && runtime.auth) {
        await revokeCurrentPushDevice(api, runtime.auth.csrf_token).catch(() => false);
      }
      await repository.clear();
      setThemeReady(false);
      setRuntime({ route: 'server-setup', config: null, auth: null, error: null });
    } catch (error) {
      setRuntime((current) => ({ ...current, error: loginErrorMessage(error) }));
    } finally {
      setBusy(false);
    }
  }

  let content;
  if (runtime.route === 'server-setup') {
    content = <ServerSetupScreen busy={busy} initialError={runtime.error} onSave={handleServerSave} />;
  } else if (runtime.route === 'login' && runtime.config) {
    content = (
      <LoginScreen
        busy={busy}
        error={runtime.error}
        onChangeServer={handleChangeServer}
        onLogin={handleLogin}
        serverUrl={runtime.config.serverUrl}
      />
    );
  } else if (runtime.route === 'main' && runtime.config && runtime.auth && api) {
    content = themeReady ? (
      <MainTabs
        api={api}
        busy={busy}
        csrfToken={runtime.auth.csrf_token}
        error={runtime.error}
        onChangeServer={handleChangeServer}
        onLogout={handleLogout}
        onRequestError={handleRequestError}
        serverUrl={runtime.config.serverUrl}
        user={runtime.auth.user}
      />
    ) : <LoadingScreen />;
  } else {
    content = <LoadingScreen />;
  }

  return (
    <SafeAreaProvider>
      <StatusBar style="auto" />
      {content}
    </SafeAreaProvider>
  );
}
