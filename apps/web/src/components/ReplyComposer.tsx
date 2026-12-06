import {
  FileText,
  Image as ImageIcon,
  Maximize2,
  Mic,
  Minimize2,
  RefreshCw,
  Send,
  SlidersHorizontal,
  Square,
  X,
} from 'lucide-react';
import {
  forwardRef,
  memo,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type ClipboardEvent,
  type FocusEvent,
  type FormEvent,
  type KeyboardEvent,
} from 'react';
import type { AgentSession, ProviderSnapshot } from '@agenthub/protocol';
import { apiPost } from '../api';
import { JobProgress } from '../features/assistant/JobProgress';
import { pickLocale, type LocaleCode } from '../i18n';
import { startStreamingVoice, type StreamingVoiceController, type VoiceStreamAuthPayload } from '../voiceStreaming';

export type ReplyMode = 'direct' | 'plan';
export type FastModeState = 'enabled' | 'disabled' | 'unknown' | 'unavailable';
export type VoiceInputMode = 'standard' | 'streaming';
export type VoiceInteractionMode = 'dictation' | 'assistant';
type NativeMicrophoneState = 'granted' | 'denied' | 'unavailable';

export interface ReplyAttachment {
  filename: string;
  content_type: string;
  data_base64: string;
  size_bytes: number;
  preview_url?: string;
}

export interface SlashCommandOption {
  command: string;
  title: string;
  description: string;
  insertText: string;
  backends?: string[];
  action?: 'insert' | 'open-start' | 'open-fork';
  featureKey?: string;
}

export interface ReplyComposerSubmitControls {
  clearAndCollapse: () => void;
  clearTextOnly: () => void;
  restore: (text: string, attachments: ReplyAttachment[]) => void;
}

export interface ReplyComposerSubmitInput {
  text: string;
  attachments: ReplyAttachment[];
  controls: ReplyComposerSubmitControls;
}

export interface ReplyComposerHandle {
  getValue: () => string;
  setValue: (nextValue: string) => void;
  clear: () => void;
  clearDraft: (sessionId?: string | null) => void;
  clearAllDrafts: () => void;
  focus: () => void;
  blur: () => void;
  collapseIfIdle: () => void;
  getAttachments: () => ReplyAttachment[];
  setAttachments: (nextAttachments: ReplyAttachment[]) => void;
}

const MAX_VOICE_AUDIO_BYTES = 12 * 1024 * 1024;
const MAX_REPLY_ATTACHMENTS = 5;
const MAX_REPLY_ATTACHMENT_BYTES = 8 * 1024 * 1024;

const RAW_NATIVE_AUDIO_CONSTRAINTS: MediaTrackConstraints = {
  channelCount: 1,
  echoCancellation: false,
  noiseSuppression: false,
  autoGainControl: false,
};

const PROCESSED_BROWSER_AUDIO_CONSTRAINTS: MediaTrackConstraints = {
  channelCount: 1,
  echoCancellation: true,
  noiseSuppression: true,
  autoGainControl: true,
};

const attachmentContentTypeByExtension: Record<string, string> = {
  png: 'image/png',
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  webp: 'image/webp',
  gif: 'image/gif',
  txt: 'text/plain',
  log: 'text/plain',
  md: 'text/markdown',
  csv: 'text/csv',
  json: 'application/json',
  pdf: 'application/pdf',
};

const imageExtensionByContentType: Record<string, string> = {
  'image/png': 'png',
  'image/jpeg': 'jpg',
  'image/webp': 'webp',
  'image/gif': 'gif',
};

export const slashCommandOptions: SlashCommandOption[] = [
  {
    command: '/goal',
    title: '目标模式',
    description: '原生支持则透传 /goal，其余 CLI 走 AgentHub 兼容目标提示。',
    insertText: '/goal ',
    featureKey: 'goal',
  },
  {
    command: '/btw',
    title: '旁路提问',
    description: '基于当前 session 提问，但不写入原后端 session。',
    insertText: '/btw ',
  },
  {
    command: '/stop',
    title: '停止当前任务',
    description: '停止当前会话里正在运行或排队的输入作业。',
    insertText: '/stop',
  },
  {
    command: '/new',
    title: '新建会话',
    description: '打开当前 worker/backend 的新会话面板。',
    insertText: '/new',
    action: 'open-start',
  },
  {
    command: '/fork',
    title: 'Fork 会话',
    description: '从当前 session 派生一个新任务。',
    insertText: '/fork',
    action: 'open-fork',
  },
  {
    command: '/login',
    title: 'Provider 登录',
    description: '给当前 session 的 worker/backend 创建登录任务。',
    insertText: '/login',
  },
  {
    command: '/logout',
    title: 'Provider 退出',
    description: '给当前 session 的 worker/backend 创建退出任务。',
    insertText: '/logout',
  },
];

function errorName(error: unknown) {
  return error instanceof Error ? error.name : '';
}

function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : String(error ?? '未知错误');
}

function errorDetail(error: unknown) {
  const name = errorName(error);
  const message = errorMessage(error);
  return name ? `${name}: ${message}` : message;
}

function isMicrophonePermissionError(error: unknown) {
  const name = errorName(error);
  const message = errorMessage(error).toLowerCase();
  return (
    name === 'NotAllowedError' ||
    name === 'PermissionDeniedError' ||
    name === 'SecurityError' ||
    message.includes('permission') ||
    message.includes('denied') ||
    message.includes('not allowed') ||
    message.includes('权限')
  );
}

function nativeMicrophonePermissionState(): NativeMicrophoneState {
  try {
    const state = window.AgentHubAndroid?.microphonePermissionState?.();
    return state === 'granted' || state === 'denied' ? state : 'unavailable';
  } catch {
    return 'unavailable';
  }
}

function requestNativeMicrophonePermission() {
  try {
    return window.AgentHubAndroid?.requestMicrophonePermission?.() === true;
  } catch {
    return false;
  }
}

function hasNativeAndroidAudioBridge() {
  try {
    return typeof window.AgentHubAndroid?.microphonePermissionState === 'function';
  } catch {
    return false;
  }
}

function voiceMediaConstraints(): MediaStreamConstraints {
  return {
    audio: {
      ...(hasNativeAndroidAudioBridge() ? RAW_NATIVE_AUDIO_CONSTRAINTS : PROCESSED_BROWSER_AUDIO_CONSTRAINTS),
    },
  };
}

function recordingFailureNotice(error: unknown, nativeState: NativeMicrophoneState = 'unavailable') {
  if (isMicrophonePermissionError(error)) {
    if (nativeState === 'granted') {
      return `麦克风 App 权限已开启，但 Android WebView 仍拒绝录音：${errorDetail(error)}。请重启 AgentHub 或更新 Android System WebView 后再试。`;
    }
    return `麦克风权限未开启。请在安卓系统设置 > 应用 > AgentHub > 权限里允许麦克风，然后回到会话再点语音。错误：${errorDetail(error)}`;
  }
  return `录音失败：${errorMessage(error)}`;
}

function recorderSetupFailureNotice(error: unknown) {
  const name = errorName(error);
  const message = errorMessage(error);
  return `录音初始化失败：${name ? `${name}: ` : ''}${message}`;
}

function voiceTranscribeFailureNotice(error: unknown) {
  const message = errorMessage(error);
  const normalized = message.toLowerCase();
  if (normalized.includes('normal silence audio') || normalized.includes('no valid speech in audio')) {
    return '这次录到的是静音、音量太小，或浏览器选错了麦克风输入设备。请对着麦克风重试；如果还是不行，先检查浏览器站点麦克风权限和系统默认输入设备。';
  }
  if (
    message === '413' ||
    normalized.includes('too large') ||
    normalized.includes('failed to fetch') ||
    normalized.includes('networkerror') ||
    normalized.includes('load failed')
  ) {
    return '语音上传失败：录音太长、网络切换或反代限制导致请求中断。请重试；如果仍失败，先分段录音。';
  }
  return `语音识别失败：${message}`;
}

function supportedAudioMimeTypes() {
  if (typeof MediaRecorder.isTypeSupported !== 'function') return [];
  return ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/aac'].filter((type) =>
    MediaRecorder.isTypeSupported(type),
  );
}

function createAudioRecorder(stream: MediaStream) {
  const failures: string[] = [];
  for (const mimeType of supportedAudioMimeTypes()) {
    try {
      return new MediaRecorder(stream, { mimeType });
    } catch (error) {
      failures.push(`${mimeType}: ${errorName(error) || 'Error'} ${errorMessage(error)}`);
    }
  }
  try {
    return new MediaRecorder(stream);
  } catch (error) {
    failures.push(`default: ${errorName(error) || 'Error'} ${errorMessage(error)}`);
  }
  throw new Error(failures.join('; ') || 'MediaRecorder unavailable');
}

function arrayBufferToBase64(buffer: ArrayBuffer) {
  const bytes = new Uint8Array(buffer);
  const chunkSize = 0x8000;
  let binary = '';
  for (let offset = 0; offset < bytes.length; offset += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + chunkSize));
  }
  return btoa(binary);
}

export function inferReplyAttachmentContentType(file: File) {
  const declared = file.type.split(';', 1)[0].trim().toLowerCase();
  if (declared && declared !== 'application/octet-stream') return declared;
  const extension = file.name.split('.').pop()?.trim().toLowerCase() ?? '';
  return attachmentContentTypeByExtension[extension] ?? (declared || 'application/octet-stream');
}

async function fileToReplyAttachment(file: File): Promise<ReplyAttachment> {
  const contentType = inferReplyAttachmentContentType(file);
  if (file.size > MAX_REPLY_ATTACHMENT_BYTES) {
    throw new Error('附件不能超过 8MB');
  }
  const normalizedType = contentType || 'application/octet-stream';
  return {
    filename: file.name || 'attachment.bin',
    content_type: normalizedType,
    data_base64: arrayBufferToBase64(await file.arrayBuffer()),
    size_bytes: file.size,
    preview_url: normalizedType.startsWith('image/') ? URL.createObjectURL(file) : undefined,
  };
}

function fileWithFallbackName(file: File, fallbackName: string, contentType: string) {
  if (file.name.trim()) return file;
  return new File([file], fallbackName, { type: contentType || file.type || 'application/octet-stream', lastModified: file.lastModified });
}

function pastedImageFiles(clipboardData: DataTransfer | null) {
  if (!clipboardData) return [];
  const itemFiles = Array.from(clipboardData.items ?? [])
    .filter((item) => item.kind === 'file' && item.type.toLowerCase().startsWith('image/'))
    .map((item) => item.getAsFile())
    .filter((file): file is File => file !== null);
  const seen = new Set<string>();
  return [...Array.from(clipboardData.files ?? []), ...itemFiles]
    .filter((file) => inferReplyAttachmentContentType(file).startsWith('image/'))
    .filter((file) => {
      const key = [file.name, file.type, file.size, file.lastModified].join(':');
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    })
    .map((image, index) => {
      const contentType = inferReplyAttachmentContentType(image);
      const extension = imageExtensionByContentType[contentType] ?? 'png';
      return fileWithFallbackName(image, `pasted-image-${index + 1}.${extension}`, contentType);
    });
}

function replyAttachmentContentKey(attachment: ReplyAttachment) {
  return `${attachment.content_type}:${attachment.size_bytes}:${attachment.data_base64}`;
}

function slashQuery(value: string) {
  const trimmed = value.trimStart();
  if (!/^\/[a-zA-Z]*$/.test(trimmed)) return null;
  return trimmed.slice(1).toLowerCase();
}

function providerFeatureEnabled(provider: ProviderSnapshot | undefined, key: string) {
  const value = provider?.features?.[key];
  return typeof value === 'boolean' ? value : null;
}

function slashCommandDescription(option: SlashCommandOption, provider: ProviderSnapshot | undefined, locale: LocaleCode = 'zh-CN') {
  if (option.command === '/goal') {
    const nativeGoal = providerFeatureEnabled(provider, 'native_goal_command');
    const goalEnabled = providerFeatureEnabled(provider, 'goal');
    if (nativeGoal === true) {
      return pickLocale(locale, '当前 provider 原生支持 /goal。', 'This provider supports /goal natively.');
    }
    if (goalEnabled === false) {
      return pickLocale(locale, '当前 provider 未上报 /goal 能力。', 'This provider does not report /goal support.');
    }
    return pickLocale(
      locale,
      '当前 provider 走 AgentHub 兼容目标提示，不直接透传原生命令。',
      'This provider uses the AgentHub goal compatibility prompt instead of a native slash command.',
    );
  }
  return option.description;
}

function availableSlashCommands(value: string, session: AgentSession | null | undefined, provider: ProviderSnapshot | undefined) {
  const query = slashQuery(value);
  if (query === null) return [];
  const backend = session?.backend.toLowerCase();
  return slashCommandOptions.filter((option) => {
    if (option.backends && backend && !option.backends.includes(backend)) return false;
    if (option.featureKey && providerFeatureEnabled(provider, option.featureKey) === false) return false;
    const normalized = option.command.slice(1).toLowerCase();
    return normalized.startsWith(query);
  });
}

export interface ReplyComposerProps {
  sessionId: string | null;
  selectedSession: AgentSession | undefined;
  selectedProvider: ProviderSnapshot | undefined;
  activeSpaceId: string | null;
  latestCommandJobId: string | null;
  locale: LocaleCode;
  csrfToken: string;
  voiceLanguage: string;
  voiceInputMode: VoiceInputMode;
  onVoiceInputModeChange: (mode: VoiceInputMode) => void;
  voiceInteractionMode: VoiceInteractionMode;
  onVoiceInteractionModeChange: (mode: VoiceInteractionMode) => void;
  quickReplies: string[];
  replyMode: ReplyMode;
  onReplyModeChange: (mode: ReplyMode) => void;
  replyModeLabelFn: (locale: LocaleCode, mode: ReplyMode) => string;
  selectedFastModeState: FastModeState;
  fastModeHintText: string | null;
  replyModeHintText: string;
  isFastModePending: boolean;
  onToggleFastMode: (enabled: boolean) => void;
  canReply: boolean;
  isSubagentLocked: boolean;
  replyBlockedReason: string;
  parentVisibleNotice: string;
  parentNoticeSeq: number;
  onOpenStartSession: () => void;
  onOpenForkSession: () => void;
  onAttachmentsChange?: (attachments: ReplyAttachment[]) => void;
  onSubmitVoiceAssistantTurn: (utterance: string) => Promise<void>;
  onSubmitReply: (input: ReplyComposerSubmitInput) => Promise<void>;
}

export const ReplyComposer = memo(
  forwardRef<ReplyComposerHandle, ReplyComposerProps>(function ReplyComposer(
    {
      sessionId,
      selectedSession,
      selectedProvider,
      activeSpaceId,
      latestCommandJobId,
      locale,
      csrfToken,
      voiceLanguage,
      voiceInputMode,
      onVoiceInputModeChange,
      voiceInteractionMode,
      onVoiceInteractionModeChange,
      quickReplies,
      replyMode,
      onReplyModeChange,
      replyModeLabelFn,
      selectedFastModeState,
      fastModeHintText,
      replyModeHintText,
      isFastModePending,
      onToggleFastMode,
      canReply,
      isSubagentLocked,
      replyBlockedReason,
      parentVisibleNotice,
      parentNoticeSeq,
      onOpenStartSession,
      onOpenForkSession,
      onAttachmentsChange,
      onSubmitVoiceAssistantTurn,
      onSubmitReply,
    },
    ref,
  ) {
    const [reply, setReplyState] = useState('');
    const [replyAttachments, setReplyAttachments] = useState<ReplyAttachment[]>([]);
    const [isPreparingAttachment, setIsPreparingAttachment] = useState(false);
    const [isRecording, setIsRecording] = useState(false);
    const [isTranscribing, setIsTranscribing] = useState(false);
    const [composerExpanded, setComposerExpanded] = useState(false);
    const [composerFocused, setComposerFocused] = useState(false);
    const [composerOptionsOpen, setComposerOptionsOpen] = useState(false);
    const [localNotice, setLocalNotice] = useState('');

    const replyRef = useRef('');
    const activeSessionIdRef = useRef<string | null>(sessionId);
    const draftsBySessionRef = useRef<Map<string, string>>(new Map());
    const replyAttachmentsRef = useRef<ReplyAttachment[]>([]);
    const replyTextareaRef = useRef<HTMLTextAreaElement | null>(null);

    const mediaRecorderRef = useRef<MediaRecorder | null>(null);
    const mediaStreamRef = useRef<MediaStream | null>(null);
    const audioChunksRef = useRef<Blob[]>([]);
    const recordingStartedAtRef = useRef<number | null>(null);
    const streamingVoiceControllerRef = useRef<StreamingVoiceController | null>(null);
    const streamingVoiceLastTextRef = useRef('');
    const streamingVoiceShouldCommitRef = useRef(false);
    const streamingVoiceStopHandledRef = useRef(false);
    const streamingVoiceManualEditRef = useRef(false);
    const streamingVoiceBaseReplyRef = useRef('');
    const streamingVoiceAppliedTextRef = useRef('');
    const streamingVoiceAudioChunksRef = useRef<Blob[]>([]);
    const streamingVoiceStartedAtRef = useRef<number | null>(null);
    const streamingVoiceStopWaitersRef = useRef<Array<() => void>>([]);

    const updateReply = (next: string | ((current: string) => string)) => {
      const resolved = typeof next === 'function' ? next(replyRef.current) : next;
      replyRef.current = resolved;
      const sid = activeSessionIdRef.current;
      if (sid) {
        if (resolved) draftsBySessionRef.current.set(sid, resolved);
        else draftsBySessionRef.current.delete(sid);
      }
      setReplyState(resolved);
    };

    // Hydrate per-session draft when switching sessions without re-rendering AppSession
    useEffect(() => {
      if (activeSessionIdRef.current === sessionId) return;
      const prevSessionId = activeSessionIdRef.current;
      if (prevSessionId) {
        if (replyRef.current) draftsBySessionRef.current.set(prevSessionId, replyRef.current);
        else draftsBySessionRef.current.delete(prevSessionId);
      }
      activeSessionIdRef.current = sessionId;
      const hydrated = sessionId ? (draftsBySessionRef.current.get(sessionId) ?? '') : '';
      replyRef.current = hydrated;
      setReplyState(hydrated);
      setComposerExpanded(false);
      setComposerOptionsOpen(false);
    }, [sessionId]);

    // Clear stale local notice whenever parent emits a new notice
    const seenParentNoticeSeqRef = useRef(parentNoticeSeq);
    useEffect(() => {
      if (seenParentNoticeSeqRef.current !== parentNoticeSeq) {
        seenParentNoticeSeqRef.current = parentNoticeSeq;
        setLocalNotice('');
      }
    }, [parentNoticeSeq]);

    function setReplyAttachmentsSafely(nextAttachments: ReplyAttachment[]) {
      const nextSet = new Set(nextAttachments);
      replyAttachmentsRef.current.forEach((attachment) => {
        if (!nextSet.has(attachment) && attachment.preview_url) URL.revokeObjectURL(attachment.preview_url);
      });
      replyAttachmentsRef.current = nextAttachments;
      setReplyAttachments(nextAttachments);
      onAttachmentsChange?.(nextAttachments);
    }

    useEffect(
      () => () => {
        replyAttachmentsRef.current.forEach((attachment) => {
          if (attachment.preview_url) URL.revokeObjectURL(attachment.preview_url);
        });
        replyAttachmentsRef.current = [];
        draftsBySessionRef.current.clear();
        streamingVoiceShouldCommitRef.current = false;
        streamingVoiceControllerRef.current?.stop();
        streamingVoiceControllerRef.current = null;
        const recorder = mediaRecorderRef.current;
        if (recorder) {
          recorder.ondataavailable = null;
          recorder.onstop = null;
          if (recorder.state === 'recording') recorder.stop();
        }
        audioChunksRef.current = [];
        window.speechSynthesis?.cancel();
        mediaRecorderRef.current = null;
        recordingStartedAtRef.current = null;
        mediaStreamRef.current?.getTracks().forEach((track) => track.stop());
        mediaStreamRef.current = null;
      },
      [],
    );

    const visibleSlashCommands = useMemo(
      () => (canReply && replyAttachments.length === 0 ? availableSlashCommands(reply, selectedSession, selectedProvider) : []),
      [canReply, reply, replyAttachments.length, selectedProvider, selectedSession],
    );

    const canSendReply = canReply && !isSubagentLocked && !isTranscribing && !isPreparingAttachment;
    const composerHasDraft = reply.trim().length > 0 || replyAttachments.length > 0 || visibleSlashCommands.length > 0;
    const composerCompact =
      !composerExpanded &&
      !composerFocused &&
      !composerHasDraft &&
      !isRecording &&
      !isTranscribing &&
      !isPreparingAttachment;
    const composerFocusedState = !composerExpanded && !composerCompact;

    const visibleReplyStatus = replyBlockedReason || localNotice || parentVisibleNotice;

    useImperativeHandle(
      ref,
      () => ({
        getValue: () => replyTextareaRef.current?.value ?? replyRef.current,
        setValue: (nextValue: string) => updateReply(nextValue),
        clear: () => {
          updateReply('');
          setReplyAttachmentsSafely([]);
        },
        clearDraft: (targetSessionId?: string | null) => {
          const sid = targetSessionId === undefined ? activeSessionIdRef.current : targetSessionId;
          if (sid) draftsBySessionRef.current.delete(sid);
          if (!sid || sid === activeSessionIdRef.current) {
            replyRef.current = '';
            setReplyState('');
          }
        },
        clearAllDrafts: () => {
          draftsBySessionRef.current.clear();
          replyRef.current = '';
          setReplyState('');
          setReplyAttachmentsSafely([]);
        },
        focus: () => {
          replyTextareaRef.current?.focus();
        },
        blur: () => {
          setComposerFocused(false);
          replyTextareaRef.current?.blur();
        },
        collapseIfIdle: () => {
          const hasDraftNow =
            replyRef.current.trim().length > 0 ||
            replyAttachmentsRef.current.length > 0 ||
            (canReply && replyAttachmentsRef.current.length === 0 && availableSlashCommands(replyRef.current, selectedSession, selectedProvider).length > 0);
          if (
            composerFocused &&
            !composerExpanded &&
            !hasDraftNow &&
            !isRecording &&
            !isTranscribing &&
            !isPreparingAttachment
          ) {
            setComposerFocused(false);
            replyTextareaRef.current?.blur();
          }
        },
        getAttachments: () => replyAttachmentsRef.current,
        setAttachments: (nextAttachments: ReplyAttachment[]) => setReplyAttachmentsSafely(nextAttachments),
      }),
      [canReply, composerExpanded, composerFocused, isPreparingAttachment, isRecording, isTranscribing, selectedProvider, selectedSession],
    );

    function removeReplyAttachment(index: number) {
      setReplyAttachmentsSafely(replyAttachmentsRef.current.filter((_, attachmentIndex) => attachmentIndex !== index));
    }

    async function prepareReplyAttachments(files: File[], options?: { pasted?: boolean }) {
      const current = replyAttachmentsRef.current;
      const availableSlots = MAX_REPLY_ATTACHMENTS - current.length;
      if (availableSlots <= 0) {
        setLocalNotice(`最多同时发送 ${MAX_REPLY_ATTACHMENTS} 个附件`);
        return;
      }
      const selectedFiles = files.slice(0, availableSlots);
      if (files.length > selectedFiles.length) {
        setLocalNotice(`最多同时发送 ${MAX_REPLY_ATTACHMENTS} 个附件，已保留前 ${MAX_REPLY_ATTACHMENTS} 个`);
      }
      const hasOnlyImages = selectedFiles.every((file) => inferReplyAttachmentContentType(file).startsWith('image/'));
      setIsPreparingAttachment(true);
      setLocalNotice(options?.pasted ? '正在处理粘贴图片…' : hasOnlyImages ? '正在处理图片…' : '正在处理附件…');
      try {
        const nextAttachments = await Promise.all(selectedFiles.map((file) => fileToReplyAttachment(file)));
        const seenContent = new Set(current.map(replyAttachmentContentKey));
        const uniqueNextAttachments = nextAttachments.filter((attachment) => {
          const key = replyAttachmentContentKey(attachment);
          if (seenContent.has(key)) {
            if (attachment.preview_url) URL.revokeObjectURL(attachment.preview_url);
            return false;
          }
          seenContent.add(key);
          return true;
        });
        if (uniqueNextAttachments.length === 0) {
          setLocalNotice(options?.pasted ? '这张图片已经在待发送附件里' : '这些附件已经在待发送列表里');
          return;
        }
        setReplyAttachmentsSafely([...current, ...uniqueNextAttachments]);
        setLocalNotice(
          options?.pasted
            ? `已粘贴 ${uniqueNextAttachments.length} 张图片`
            : `已附加 ${uniqueNextAttachments.length} 个文件`,
        );
      } catch (error) {
        setLocalNotice(`附件上传失败：${error instanceof Error ? error.message : '未知错误'}`);
      } finally {
        setIsPreparingAttachment(false);
      }
    }

    async function handleReplyAttachment(event: ChangeEvent<HTMLInputElement>) {
      const input = event.currentTarget;
      const files = Array.from(input.files ?? []);
      if (files.length === 0) return;
      try {
        await prepareReplyAttachments(files);
      } finally {
        input.value = '';
      }
    }

    async function handleReplyPaste(event: ClipboardEvent<HTMLTextAreaElement>) {
      const images = pastedImageFiles(event.clipboardData);
      if (images.length === 0) return;
      if (!event.clipboardData.getData('text')) {
        event.preventDefault();
      }
      await prepareReplyAttachments(images, { pasted: true });
    }

    function appendVoiceTranscript(text: string) {
      const normalized = text.trim();
      if (!normalized) return false;
      updateReply((current) => (current.trim() ? `${current.trimEnd()}\n${normalized}` : normalized));
      return true;
    }

    function applyStreamingVoicePartial(text: string) {
      const normalized = text.trim();
      const previous = streamingVoiceLastTextRef.current;
      streamingVoiceLastTextRef.current = normalized;
      if (streamingVoiceManualEditRef.current) {
        if (!normalized) return;
        const suffix = normalized.startsWith(previous) ? normalized.slice(previous.length) : '';
        if (!suffix) return;
        updateReply((current) => `${current}${suffix}`);
        return;
      }
      streamingVoiceAppliedTextRef.current = normalized;
      updateReply(normalized ? `${streamingVoiceBaseReplyRef.current}${normalized}` : streamingVoiceBaseReplyRef.current);
    }

    function resetStreamingVoiceComposerState() {
      streamingVoiceLastTextRef.current = '';
      streamingVoiceBaseReplyRef.current = '';
      streamingVoiceAppliedTextRef.current = '';
      streamingVoiceManualEditRef.current = false;
    }

    function resetStreamingVoiceAudioState() {
      streamingVoiceAudioChunksRef.current = [];
      streamingVoiceStartedAtRef.current = null;
    }

    function resolveStreamingVoiceStopWaiters() {
      const waiters = streamingVoiceStopWaitersRef.current.splice(0);
      waiters.forEach((resolve) => resolve());
    }

    async function stopStreamingVoiceRecording(options?: { commit?: boolean; notice?: string }) {
      if (!isRecording || voiceInputMode !== 'streaming') return;
      const controller = streamingVoiceControllerRef.current;
      streamingVoiceShouldCommitRef.current = options?.commit ?? true;
      if (!controller) {
        await finalizeStreamingVoice();
        return;
      }
      if (options?.notice) setLocalNotice(options.notice);
      await new Promise<void>((resolve) => {
        let settled = false;
        const finish = () => {
          if (settled) return;
          settled = true;
          resolve();
        };
        streamingVoiceStopWaitersRef.current.push(finish);
        controller.stop();
        window.setTimeout(() => {
          const index = streamingVoiceStopWaitersRef.current.indexOf(finish);
          if (index >= 0) streamingVoiceStopWaitersRef.current.splice(index, 1);
          finish();
        }, 2500);
      });
    }

    async function transcribeRecordedAudio(contentType: string) {
      const chunks = audioChunksRef.current;
      audioChunksRef.current = [];
      const startedAt = recordingStartedAtRef.current;
      recordingStartedAtRef.current = null;
      mediaStreamRef.current?.getTracks().forEach((track) => track.stop());
      mediaStreamRef.current = null;
      mediaRecorderRef.current = null;
      setIsRecording(false);
      if (chunks.length === 0) {
        setLocalNotice('没有录到声音');
        return;
      }
      const audioBlob = new Blob(chunks, { type: contentType || 'audio/webm' });
      const durationMs = startedAt === null ? null : Math.max(0, Math.round(Date.now() - startedAt));
      if (audioBlob.size > MAX_VOICE_AUDIO_BYTES) {
        setLocalNotice('录音太长：当前语音超过 12MB，请分段录音后再识别。');
        return;
      }
      setIsTranscribing(true);
      try {
        setLocalNotice(
          voiceInteractionMode === 'assistant'
            ? '正在识别语音，稍后交给语音助手处理'
            : '正在识别语音；你可以继续输入，结果会追加到当前输入末尾',
        );
        const payload = await apiPost<{ text: string }>(
          '/api/voice/transcribe',
          {
            filename: contentType.includes('mp4') ? 'voice.m4a' : 'voice.webm',
            content_type: audioBlob.type || 'audio/webm',
            data_base64: arrayBufferToBase64(await audioBlob.arrayBuffer()),
            duration_ms: durationMs,
            chunk_count: chunks.length,
            language: voiceLanguage || 'zh-CN',
          },
          csrfToken,
        );
        const text = payload.text.trim();
        if (!text) {
          setLocalNotice('没有识别到文字');
          return;
        }
        if (voiceInteractionMode === 'assistant') {
          try {
            await onSubmitVoiceAssistantTurn(text);
          } catch (error) {
            setLocalNotice(`语音助手处理失败：${errorMessage(error)}`);
          }
          return;
        }
        appendVoiceTranscript(text);
        setLocalNotice('语音已转文字');
      } catch (error) {
        setLocalNotice(voiceTranscribeFailureNotice(error));
      } finally {
        setIsTranscribing(false);
      }
    }

    async function transcribeStreamingFallbackAudio() {
      const chunks = streamingVoiceAudioChunksRef.current;
      if (chunks.length === 0) return false;
      const contentType = chunks.find((chunk) => chunk.type)?.type || 'audio/webm';
      const audioBlob = new Blob(chunks, { type: contentType });
      const startedAt = streamingVoiceStartedAtRef.current;
      const durationMs = startedAt === null ? null : Math.max(0, Math.round(Date.now() - startedAt));
      if (audioBlob.size > MAX_VOICE_AUDIO_BYTES) {
        setLocalNotice('录音太长：当前语音超过 12MB，请切到标准模式分段录音。');
        return true;
      }
      setIsTranscribing(true);
      try {
        setLocalNotice('流式识别没有拿到文字，正在用标准识别补救');
        const payload = await apiPost<{ text: string }>(
          '/api/voice/transcribe',
          {
            filename: contentType.includes('mp4') ? 'voice.m4a' : 'voice.webm',
            content_type: audioBlob.type || 'audio/webm',
            data_base64: arrayBufferToBase64(await audioBlob.arrayBuffer()),
            duration_ms: durationMs,
            chunk_count: chunks.length,
            language: voiceLanguage || 'zh-CN',
          },
          csrfToken,
        );
        const text = payload.text.trim();
        if (!text) {
          setLocalNotice('没有识别到文字');
          return true;
        }
        appendVoiceTranscript(text);
        setLocalNotice('语音已转文字');
        return true;
      } catch (error) {
        setLocalNotice(voiceTranscribeFailureNotice(error));
        return true;
      } finally {
        setIsTranscribing(false);
      }
    }

    async function finalizeStreamingVoice() {
      if (streamingVoiceStopHandledRef.current) return;
      streamingVoiceStopHandledRef.current = true;
      setIsRecording(false);
      streamingVoiceControllerRef.current = null;
      const text = streamingVoiceLastTextRef.current.trim();
      const shouldCommit = streamingVoiceShouldCommitRef.current;
      streamingVoiceShouldCommitRef.current = false;
      resetStreamingVoiceComposerState();
      if (!shouldCommit) {
        resetStreamingVoiceAudioState();
        resolveStreamingVoiceStopWaiters();
        return;
      }
      if (!text) {
        const fallbackAttempted = await transcribeStreamingFallbackAudio();
        resetStreamingVoiceAudioState();
        resolveStreamingVoiceStopWaiters();
        if (fallbackAttempted) return;
        setLocalNotice('没有识别到文字');
        return;
      }
      resetStreamingVoiceAudioState();
      resolveStreamingVoiceStopWaiters();
      setLocalNotice('流式语音已转文字');
    }

    async function startStandardVoiceRecording() {
      if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined') {
        setLocalNotice('当前环境不支持录音');
        return;
      }
      const nativeStateBeforeRequest = nativeMicrophonePermissionState();
      if (nativeStateBeforeRequest === 'denied') {
        const alreadyGranted = requestNativeMicrophonePermission();
        if (!alreadyGranted) {
          setLocalNotice('已向安卓请求麦克风权限。允许后再点一次语音。');
          return;
        }
      }
      let stream: MediaStream;
      try {
        stream = await navigator.mediaDevices.getUserMedia(voiceMediaConstraints());
      } catch (error) {
        setIsRecording(false);
        setLocalNotice(recordingFailureNotice(error, nativeMicrophonePermissionState()));
        return;
      }

      try {
        const recorder = createAudioRecorder(stream);
        audioChunksRef.current = [];
        mediaStreamRef.current = stream;
        recorder.ondataavailable = (event) => {
          if (event.data.size > 0) audioChunksRef.current.push(event.data);
        };
        recorder.onstop = () => void transcribeRecordedAudio(recorder.mimeType || 'audio/webm');
        mediaRecorderRef.current = recorder;
        recordingStartedAtRef.current = Date.now();
        recorder.start(250);
        setIsRecording(true);
        setLocalNotice('正在录音');
      } catch (error) {
        stream.getTracks().forEach((track) => track.stop());
        mediaStreamRef.current = null;
        mediaRecorderRef.current = null;
        recordingStartedAtRef.current = null;
        setIsRecording(false);
        setLocalNotice(recorderSetupFailureNotice(error));
      }
    }

    async function startStreamingVoiceRecording() {
      const nativeStateBeforeRequest = nativeMicrophonePermissionState();
      if (nativeStateBeforeRequest === 'denied') {
        const alreadyGranted = requestNativeMicrophonePermission();
        if (!alreadyGranted) {
          setLocalNotice('已向安卓请求麦克风权限。允许后再点一次语音。');
          return;
        }
      }
      setIsTranscribing(true);
      resetStreamingVoiceComposerState();
      resetStreamingVoiceAudioState();
      const currentValue = replyRef.current;
      streamingVoiceBaseReplyRef.current = currentValue.trim() ? `${currentValue.trimEnd()}\n` : '';
      streamingVoiceShouldCommitRef.current = false;
      streamingVoiceStopHandledRef.current = false;
      try {
        const auth = await apiPost<VoiceStreamAuthPayload>('/api/voice/stream-auth', {}, csrfToken);
        const controller = await startStreamingVoice({
          auth,
          mediaConstraints: voiceMediaConstraints(),
          onStart: () => {
            if (streamingVoiceStartedAtRef.current === null) streamingVoiceStartedAtRef.current = Date.now();
            setIsRecording(true);
            setLocalNotice((prev) => (prev === '正在流式识别语音' ? prev : '正在流式识别语音'));
          },
          onAudioChunk: (chunk) => {
            if (chunk.size > 0) streamingVoiceAudioChunksRef.current.push(chunk);
          },
          onPartialText: (text) => {
            const normalized = String(text || '').trim();
            applyStreamingVoicePartial(normalized);
            if (normalized) {
              setLocalNotice((prev) => (prev === '正在流式识别语音' ? prev : '正在流式识别语音'));
            }
          },
          onRecovering: (attempt) => {
            setLocalNotice(`流式语音连接中断，正在第 ${attempt} 次重连…`);
          },
          onClose: () => {
            void finalizeStreamingVoice();
          },
          onError: () => {
            setIsRecording(false);
            streamingVoiceControllerRef.current = null;
            streamingVoiceShouldCommitRef.current = false;
            resetStreamingVoiceComposerState();
            resetStreamingVoiceAudioState();
            resolveStreamingVoiceStopWaiters();
            setLocalNotice('流式语音连接中断，请重试；如仍失败可切到标准模式。');
          },
        });
        streamingVoiceControllerRef.current = controller;
        setLocalNotice((prev) => (prev === '正在流式识别语音' ? prev : '正在流式识别语音'));
      } catch (error) {
        streamingVoiceControllerRef.current = null;
        resetStreamingVoiceComposerState();
        resetStreamingVoiceAudioState();
        resolveStreamingVoiceStopWaiters();
        const message = errorMessage(error);
        if (message.includes('not configured')) {
          setLocalNotice('流式语音未配置完成，请先切到标准模式，或补齐服务端 Doubao streaming 凭据。');
        } else {
          setLocalNotice(`流式语音启动失败：${message}`);
        }
      } finally {
        setIsTranscribing(false);
      }
    }

    async function handleVoiceToggle() {
      if (isRecording) {
        if (voiceInteractionMode === 'dictation' && voiceInputMode === 'streaming') {
          await stopStreamingVoiceRecording({ commit: true, notice: '正在结束流式录音' });
          return;
        }
        const recorder = mediaRecorderRef.current;
        if (recorder && typeof recorder.requestData === 'function') {
          try {
            recorder.requestData();
          } catch {
            // Ignore race when recorder is already stopping.
          }
        }
        recorder?.stop();
        return;
      }
      if (voiceInteractionMode === 'assistant') {
        await startStandardVoiceRecording();
        return;
      }
      if (voiceInputMode === 'streaming') {
        await startStreamingVoiceRecording();
        return;
      }
      await startStandardVoiceRecording();
    }

    function handleReplyChange(nextValue: string) {
      if (isRecording && voiceInputMode === 'streaming') {
        const applied = streamingVoiceAppliedTextRef.current;
        const expected = `${streamingVoiceBaseReplyRef.current}${applied}`;
        if (!streamingVoiceManualEditRef.current && nextValue === expected) {
          updateReply(nextValue);
          return;
        }
        if (!streamingVoiceManualEditRef.current && applied && nextValue.endsWith(applied)) {
          streamingVoiceBaseReplyRef.current = nextValue.slice(0, nextValue.length - applied.length);
        } else {
          streamingVoiceManualEditRef.current = true;
          streamingVoiceBaseReplyRef.current = nextValue;
          streamingVoiceAppliedTextRef.current = '';
        }
      }
      updateReply(nextValue);
    }

    function insertSlashCommand(option: SlashCommandOption) {
      if (option.action === 'open-start') {
        updateReply('');
        onOpenStartSession();
        return;
      }
      if (option.action === 'open-fork') {
        updateReply('');
        onOpenForkSession();
        return;
      }
      updateReply(option.insertText);
      setLocalNotice(`${option.command} 已插入`);
      window.setTimeout(() => replyTextareaRef.current?.focus(), 0);
    }

    function insertQuickReply(value: string) {
      const text = value.trim();
      if (!text || !canReply) return;
      const current = replyRef.current;
      handleReplyChange(current.trim() ? `${current.replace(/\s+$/, '')}\n${text}` : text);
      window.setTimeout(() => replyTextareaRef.current?.focus(), 0);
    }

    function handleComposerBlur(event: FocusEvent<HTMLFormElement>) {
      const nextTarget = event.relatedTarget as Node | null;
      if (nextTarget && event.currentTarget.contains(nextTarget)) return;
      setComposerFocused(false);
    }

    async function runSubmit() {
      if (!selectedSession || !canReply && !replyBlockedReason) {
        // Let parent handle permission/locked notices if needed
      }
      if (isPreparingAttachment) {
        setLocalNotice('附件还在处理，完成后再发送');
        return;
      }
      if (isTranscribing) {
        setLocalNotice('语音识别还在进行，完成后会追加到输入框再发送');
        return;
      }
      if (isRecording && voiceInputMode === 'streaming') {
        await stopStreamingVoiceRecording({ commit: true, notice: '正在结束流式录音并发送' });
        await new Promise((resolve) => window.setTimeout(resolve, 0));
      }
      const currentText = replyTextareaRef.current?.value ?? replyRef.current;
      const currentAttachments = replyAttachmentsRef.current;
      if (!currentText.trim() && currentAttachments.length === 0) return;

      await onSubmitReply({
        text: currentText,
        attachments: currentAttachments,
        controls: {
          clearAndCollapse: () => {
            setLocalNotice('');
            updateReply('');
            setReplyAttachmentsSafely([]);
            setComposerFocused(false);
            setComposerOptionsOpen(false);
            replyTextareaRef.current?.blur();
          },
          clearTextOnly: () => {
            setLocalNotice('');
            updateReply('');
          },
          restore: (restoredText, restoredAttachments) => {
            updateReply(restoredText);
            setReplyAttachmentsSafely(restoredAttachments);
          },
        },
      });
    }

    async function handleFormSubmit(event: FormEvent<HTMLFormElement>) {
      event.preventDefault();
      await runSubmit();
    }

    function handleReplyKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
      if (event.key !== 'Enter' || event.nativeEvent.isComposing) return;
      if (visibleSlashCommands.length > 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
        event.preventDefault();
        insertSlashCommand(visibleSlashCommands[0]);
        return;
      }
      if (!event.ctrlKey && !event.metaKey) return;
      event.preventDefault();
      void runSubmit();
    }

    return (
      <form
        className={`reply-box ${isTranscribing ? 'is-transcribing' : ''} ${composerExpanded ? 'is-expanded' : ''} ${composerCompact ? 'is-compact' : ''} ${composerFocusedState ? 'is-focused' : ''}`}
        onSubmit={handleFormSubmit}
        onFocus={() => setComposerFocused(true)}
        onBlur={handleComposerBlur}
        onKeyDown={(event) => {
          if (event.key === 'Escape' && composerOptionsOpen) {
            event.stopPropagation();
            setComposerOptionsOpen(false);
          }
        }}
      >
        <label className="reply-title" htmlFor="reply">{pickLocale(locale, '回复当前会话', 'Reply to this session')}</label>
        <div className="reply-mode-tabs" role="group" aria-label={pickLocale(locale, '回复模式', 'Reply mode')}>
          {(['direct', 'plan'] as ReplyMode[]).map((mode) => (
            <button
              key={mode}
              type="button"
              className={replyMode === mode ? 'selected' : ''}
              aria-pressed={replyMode === mode}
              onClick={() => onReplyModeChange(mode)}
            >
              {replyModeLabelFn(locale, mode)}
            </button>
          ))}
          <button
            type="button"
            className={selectedFastModeState === 'enabled' ? 'selected' : ''}
            aria-pressed={selectedFastModeState === 'enabled'}
            onClick={() => onToggleFastMode(selectedFastModeState !== 'enabled')}
            disabled={!canReply || selectedFastModeState === 'unavailable' || isFastModePending}
            title={fastModeHintText ?? undefined}
          >
            {isFastModePending ? pickLocale(locale, '快速处理中', 'Fast...') : pickLocale(locale, '快速', 'Fast')}
          </button>
          <span className="reply-mode-hint">{replyModeHintText}</span>
        </div>
        {isSubagentLocked ? (
          <p className="subagent-composer-hint" role="status">
            {pickLocale(
              locale,
              '当前为只读观察子代理模式；如需直接发送指令请点击上方「直接介入子代理」或返回主会话统筹',
              'Observing subagent in read-only mode. Click "Intervene in Subagent" above to send instructions directly, or return to the primary session.',
              '目前為唯讀觀察子代理模式；如需直接傳送指令請點擊上方「直接介入子代理」或返回主會話統籌',
            )}
          </p>
        ) : null}
        <textarea
          id="reply"
          ref={replyTextareaRef}
          aria-label={pickLocale(locale, '回复当前会话', 'Reply to this session')}
          value={reply}
          onChange={(event) => handleReplyChange(event.target.value)}
          onKeyDown={handleReplyKeyDown}
          onPaste={handleReplyPaste}
          rows={2}
          placeholder="输入你的消息..."
          enterKeyHint="enter"
          disabled={!canReply || isSubagentLocked}
        />
        {visibleSlashCommands.length > 0 && (
          <div className="slash-command-palette" role="listbox" aria-label="Slash commands">
            {visibleSlashCommands.map((option) => (
              <button
                key={option.command}
                type="button"
                role="option"
                aria-selected="false"
                onMouseDown={(event) => event.preventDefault()}
                onClick={() => insertSlashCommand(option)}
              >
                <code>{option.command}</code>
                <span>
                  <strong>{option.title}</strong>
                  <small>{slashCommandDescription(option, selectedProvider, locale)}</small>
                </span>
              </button>
            ))}
          </div>
        )}
        {replyAttachments.length > 0 && (
          <div className="reply-attachments" aria-label="待发送附件">
            {replyAttachments.map((attachment, index) => (
              <div className="reply-attachment" key={`${attachment.filename}-${index}`}>
                {attachment.preview_url ? (
                  <img src={attachment.preview_url} alt="" />
                ) : (
                  <span className="reply-attachment-file" aria-hidden="true">
                    <FileText size={18} />
                  </span>
                )}
                <span>
                  <strong>{attachment.filename}</strong>
                  <small>{Math.max(1, Math.round(attachment.size_bytes / 1024))} KB</small>
                </span>
                <button type="button" aria-label={`移除附件 ${attachment.filename}`} onClick={() => removeReplyAttachment(index)}>
                  <X size={15} />
                </button>
              </div>
            ))}
          </div>
        )}
        {visibleReplyStatus && <div className="reply-status">{visibleReplyStatus}</div>}
        {activeSpaceId && latestCommandJobId && sessionId ? (
          <JobProgress
            key={`${activeSpaceId}:${sessionId}`}
            spaceId={activeSpaceId}
            locale={locale}
            jobId={latestCommandJobId}
          />
        ) : null}
        <div
          id="composer-options"
          className={`composer-options ${composerOptionsOpen ? 'is-open' : ''}`}
        >
          <div className="voice-mode-bar">
            <div className="voice-mode-toggle voice-interaction-toggle" role="group" aria-label="语音交互模式">
              <button
                type="button"
                className={voiceInteractionMode === 'dictation' ? 'selected' : ''}
                aria-pressed={voiceInteractionMode === 'dictation'}
                onClick={() => onVoiceInteractionModeChange('dictation')}
                disabled={isRecording}
              >
                听写
              </button>
              <button
                type="button"
                className={voiceInteractionMode === 'assistant' ? 'selected' : ''}
                aria-pressed={voiceInteractionMode === 'assistant'}
                onClick={() => onVoiceInteractionModeChange('assistant')}
                disabled={isRecording}
              >
                助手
              </button>
            </div>
            <div className="voice-mode-toggle" role="group" aria-label="语音输入模式">
              <button
                type="button"
                className={voiceInputMode === 'streaming' ? 'selected' : ''}
                aria-pressed={voiceInputMode === 'streaming'}
                onClick={() => onVoiceInputModeChange('streaming')}
                disabled={isRecording || voiceInteractionMode === 'assistant'}
              >
                流式
              </button>
              <button
                type="button"
                className={voiceInputMode === 'standard' ? 'selected' : ''}
                aria-pressed={voiceInputMode === 'standard'}
                onClick={() => onVoiceInputModeChange('standard')}
                disabled={isRecording || voiceInteractionMode === 'assistant'}
              >
                标准
              </button>
            </div>
          </div>
          {quickReplies.length > 0 && (
            <div className="quick-reply-strip" aria-label="快捷回复">
              {quickReplies.map((quickReply) => (
                <button
                  key={quickReply}
                  type="button"
                  className="quick-reply-chip"
                  onClick={() => insertQuickReply(quickReply)}
                  disabled={!canReply}
                >
                  {quickReply}
                </button>
              ))}
            </div>
          )}
        </div>
        <div className="reply-footer">
          <div className="reply-actions">
            <input
              id="reply-attachment"
              className="reply-file-input"
              type="file"
              aria-label="上传附件"
              multiple
              onChange={handleReplyAttachment}
              disabled={!canReply}
            />
            <label className="sr-only" htmlFor="reply-attachment">上传图片</label>
            <label
              className="reply-icon-button reply-tool-button"
              htmlFor="reply-attachment"
              title="添加图片或文件"
            >
              <ImageIcon size={16} />
            </label>
            <button
              type="button"
              className={`reply-icon-button voice-action ${isRecording ? 'recording' : ''} ${isTranscribing ? 'transcribing' : ''}`}
              aria-label={isRecording ? '停止' : '语音'}
              title={
                isRecording
                  ? '停止录音'
                  : isTranscribing
                    ? '正在识别语音'
                    : voiceInteractionMode === 'assistant'
                      ? '语音助手'
                      : voiceInputMode === 'streaming'
                        ? '流式语音输入'
                        : '标准语音输入'
              }
              aria-busy={isTranscribing}
              onClick={() => void handleVoiceToggle()}
              disabled={!canReply || isTranscribing}
            >
              {isRecording ? (
                <Square size={16} />
              ) : isTranscribing ? (
                <RefreshCw className="spin-icon" size={16} />
              ) : (
                <Mic size={16} />
              )}
              {isRecording && <span className="recording-pulse" aria-hidden="true" />}
            </button>
            <button
              type="button"
              className={`reply-icon-button composer-options-button ${composerOptionsOpen ? 'selected' : ''}`}
              aria-label="输入选项"
              title="语音模式与快捷回复"
              aria-controls="composer-options"
              aria-expanded={composerOptionsOpen}
              onClick={() => setComposerOptionsOpen((open) => !open)}
            >
              <SlidersHorizontal size={16} />
            </button>
            <button
              type="button"
              className="reply-icon-button composer-expand-button"
              aria-label={composerExpanded ? '收起输入框' : '展开输入框'}
              title={composerExpanded ? '收起输入框' : '展开输入框'}
              onClick={() => setComposerExpanded((expanded) => !expanded)}
            >
              {composerExpanded ? <Minimize2 size={16} /> : <Maximize2 size={16} />}
            </button>
            <button className="reply-send-button" type="submit" aria-label="发送" title="发送" disabled={!canSendReply}>
              <Send size={17} />
            </button>
          </div>
        </div>
      </form>
    );
  }),
);

export interface IslandReplyComposerProps {
  sessionId: string | null;
  locale: LocaleCode;
  canReply: boolean;
  replyBlockedReason: string;
  notice: string;
  onSubmitReply: (input: ReplyComposerSubmitInput) => Promise<void>;
}

export const IslandReplyComposer = memo(
  forwardRef<ReplyComposerHandle, IslandReplyComposerProps>(function IslandReplyComposer(
    { sessionId, locale, canReply, replyBlockedReason, notice, onSubmitReply },
    ref,
  ) {
    const [reply, setReplyState] = useState('');
    const replyRef = useRef('');
    const activeSessionIdRef = useRef<string | null>(sessionId);
    const draftsBySessionRef = useRef<Map<string, string>>(new Map());
    const textareaRef = useRef<HTMLTextAreaElement | null>(null);

    const updateReply = (next: string) => {
      replyRef.current = next;
      const sid = activeSessionIdRef.current;
      if (sid) {
        if (next) draftsBySessionRef.current.set(sid, next);
        else draftsBySessionRef.current.delete(sid);
      }
      setReplyState(next);
    };

    useEffect(() => {
      if (activeSessionIdRef.current === sessionId) return;
      const prev = activeSessionIdRef.current;
      if (prev) {
        if (replyRef.current) draftsBySessionRef.current.set(prev, replyRef.current);
        else draftsBySessionRef.current.delete(prev);
      }
      activeSessionIdRef.current = sessionId;
      const hydrated = sessionId ? (draftsBySessionRef.current.get(sessionId) ?? '') : '';
      replyRef.current = hydrated;
      setReplyState(hydrated);
    }, [sessionId]);

    useEffect(() => () => {
      draftsBySessionRef.current.clear();
    }, []);

    useImperativeHandle(
      ref,
      () => ({
        getValue: () => textareaRef.current?.value ?? replyRef.current,
        setValue: (nextValue: string) => updateReply(nextValue),
        clear: () => updateReply(''),
        clearDraft: (targetSessionId?: string | null) => {
          const sid = targetSessionId === undefined ? activeSessionIdRef.current : targetSessionId;
          if (sid) draftsBySessionRef.current.delete(sid);
          if (!sid || sid === activeSessionIdRef.current) {
            replyRef.current = '';
            setReplyState('');
          }
        },
        clearAllDrafts: () => {
          draftsBySessionRef.current.clear();
          replyRef.current = '';
          setReplyState('');
        },
        focus: () => textareaRef.current?.focus(),
        blur: () => textareaRef.current?.blur(),
        collapseIfIdle: () => undefined,
        getAttachments: () => [],
        setAttachments: () => undefined,
      }),
      [],
    );

    const submit = async () => {
      const currentText = textareaRef.current?.value ?? replyRef.current;
      if (!currentText.trim()) return;
      await onSubmitReply({
        text: currentText,
        attachments: [],
        controls: {
          clearAndCollapse: () => updateReply(''),
          clearTextOnly: () => updateReply(''),
          restore: (restoredText) => updateReply(restoredText),
        },
      });
    };

    return (
      <form
        className="island-reply"
        onSubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        <label htmlFor="island-reply">{pickLocale(locale, '快捷回复', 'Quick reply')}</label>
        <textarea
          id="island-reply"
          ref={textareaRef}
          aria-label={pickLocale(locale, '快捷回复', 'Quick reply')}
          value={reply}
          onChange={(event) => updateReply(event.target.value)}
          onKeyDown={(event) => {
            if (event.key !== 'Enter' || event.nativeEvent.isComposing) return;
            if (!event.ctrlKey && !event.metaKey) return;
            event.preventDefault();
            void submit();
          }}
          rows={3}
          enterKeyHint="enter"
          disabled={!canReply}
        />
        {(replyBlockedReason || notice) && <div className="reply-status">{replyBlockedReason || notice}</div>}
        <div className="reply-actions">
          <button type="submit" disabled={!canReply}>
            <Send size={16} />
            {pickLocale(locale, '发送', 'Send')}
          </button>
        </div>
      </form>
    );
  }),
);
