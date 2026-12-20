import { contextBridge, ipcRenderer } from 'electron';

contextBridge.exposeInMainWorld('agentHubDesktop', {
  getConfig: () =>
    ipcRenderer.invoke('agenthub:getConfig') as Promise<{
      consoleUrl: string | null;
      platform: string;
      configSource: string;
      configLocked: boolean;
      requiresSetup: boolean;
      hostedAvailable: boolean;
    }>,
  saveServerUrl: (value: string) =>
    ipcRenderer.invoke('agenthub:saveServerUrl', value) as Promise<{ ok: boolean; error?: string }>,
  clearServerUrl: () => ipcRenderer.invoke('agenthub:clearServerUrl') as Promise<boolean>,
});
