import { contextBridge, ipcRenderer } from 'electron';

contextBridge.exposeInMainWorld('agentHubDesktop', {
  showMain: () => ipcRenderer.invoke('agenthub:showMain') as Promise<void>,
  showIsland: () => ipcRenderer.invoke('agenthub:showIsland') as Promise<void>,
  openExternalConsole: () => ipcRenderer.invoke('agenthub:openExternalConsole') as Promise<void>,
  openServerSetup: () => ipcRenderer.invoke('agenthub:openServerSetup') as Promise<boolean>,
});
