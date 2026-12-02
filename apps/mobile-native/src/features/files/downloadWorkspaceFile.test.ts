import * as FileSystem from 'expo-file-system/legacy';
import * as Sharing from 'expo-sharing';
import { downloadWorkspaceFile } from './downloadWorkspaceFile';

jest.mock('expo-file-system/legacy', () => ({
  cacheDirectory: 'file:///cache/',
  downloadAsync: jest.fn(async () => ({ uri: 'file:///cache/result.pdf', status: 200, headers: {} })),
  deleteAsync: jest.fn(async () => undefined),
}));
jest.mock('expo-sharing', () => ({
  isAvailableAsync: jest.fn(async () => true),
  shareAsync: jest.fn(async () => undefined),
}));

beforeEach(() => {
  jest.clearAllMocks();
});

it('streams a ready workspace transfer to a temporary file, opens the system share sheet, and deletes the temp file afterward', async () => {
  const api = {
    createWorkspaceFileTransfer: jest.fn(async () => ({
      transfer: { transfer_id: 'xfr-1', status: 'queued' },
      job: { job_id: 'job-1' },
    })),
    getWorkspaceFileTransfer: jest.fn(async () => ({
      transfer: {
        transfer_id: 'xfr-1',
        status: 'ready',
        filename: 'result.pdf',
        content_type: 'application/pdf',
        size_bytes: 4096,
      },
    })),
    createWorkspaceFileDownloadTicket: jest.fn(async () => ({
      download_url: 'https://agenthub.example.com/api/download?signed=1',
      expires_at: 1,
    })),
  };

  const result = await downloadWorkspaceFile({
    api: api as never,
    csrfToken: 'csrf',
    workerId: 'worker-1',
    workspaceRoot: 'E:/Work',
    path: 'reports/result.pdf',
  });

  expect(api.createWorkspaceFileTransfer).toHaveBeenCalledWith(
    { worker_id: 'worker-1', workspace_root: 'E:/Work', path: 'reports/result.pdf' },
    'csrf',
  );
  expect(FileSystem.downloadAsync).toHaveBeenCalledWith(
    'https://agenthub.example.com/api/download?signed=1',
    expect.stringMatching(/^file:\/\/\/cache\/agenthub-/),
  );
  expect(Sharing.shareAsync).toHaveBeenCalledWith(
    'file:///cache/result.pdf',
    expect.objectContaining({ mimeType: 'application/pdf' }),
  );
  expect(FileSystem.deleteAsync).toHaveBeenCalledWith('file:///cache/result.pdf', { idempotent: true });
  expect(result.filename).toBe('result.pdf');
});

it('deletes the temporary cache file even when the share sheet throws', async () => {
  jest.mocked(Sharing.shareAsync).mockRejectedValueOnce(new Error('share dismissed'));
  const api = {
    createWorkspaceFileTransfer: jest.fn(async () => ({
      transfer: { transfer_id: 'xfr-2', status: 'queued' },
      job: { job_id: 'job-2' },
    })),
    getWorkspaceFileTransfer: jest.fn(async () => ({
      transfer: {
        transfer_id: 'xfr-2',
        status: 'ready',
        filename: 'secret.txt',
        content_type: 'text/plain',
        size_bytes: 16,
      },
    })),
    createWorkspaceFileDownloadTicket: jest.fn(async () => ({
      download_url: 'https://agenthub.example.com/api/download?signed=2',
      expires_at: 1,
    })),
  };

  await expect(
    downloadWorkspaceFile({
      api: api as never,
      csrfToken: 'csrf',
      workerId: 'worker-1',
      workspaceRoot: 'E:/Work',
      path: 'secret.txt',
    }),
  ).rejects.toThrow('share dismissed');

  expect(FileSystem.deleteAsync).toHaveBeenCalledWith('file:///cache/result.pdf', { idempotent: true });
});
