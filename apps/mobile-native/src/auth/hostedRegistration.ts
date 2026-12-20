import { AgentHubApiError } from '@agenthub/client-core';

export const HOSTED_PASSWORD_MIN_LENGTH = 12;
export const REGISTRATION_CODE_COOLDOWN_SECONDS = 60;
const REGISTRATION_CODE_COOLDOWN_LIMIT_SECONDS = 3600;

const EMAIL_PATTERN = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
const READABLE_MESSAGE_PATTERN = /[\u4e00-\u9fff]/;

export function isLikelyEmail(value: string): boolean {
  return EMAIL_PATTERN.test(value.trim());
}

export function resendCooldownSeconds(value: unknown): number {
  if (typeof value !== 'number' || !Number.isFinite(value) || value <= 0) return REGISTRATION_CODE_COOLDOWN_SECONDS;
  return Math.min(Math.ceil(value), REGISTRATION_CODE_COOLDOWN_LIMIT_SECONDS);
}

function readableMessage(error: unknown): string | null {
  const message = error instanceof Error ? error.message.trim() : '';
  return message && READABLE_MESSAGE_PATTERN.test(message) ? message : null;
}

export function registrationErrorMessage(error: unknown, fallback: string): string {
  const readable = readableMessage(error);
  if (readable) return readable;
  if (!(error instanceof AgentHubApiError)) return fallback;
  const code = (error.code ?? '').toUpperCase();
  if (error.status === 429 || /(^|_)RATE(_|$)|LIMIT|TOO_MANY|THROTTL/.test(code)) return '操作过于频繁，请稍后再试';
  if (/(^|_)(CODE|OTP)(_|$)|VERIF/.test(code)) return '验证码不正确或已过期，请重新获取';
  if (code === 'HOSTED_USERNAME_TAKEN') return '该用户名已被使用，请换一个或直接登录';
  if (code === 'HOSTED_REGISTRATION_FULL') return '当前注册名额已满，请稍后再试';
  if (error.status === 409 || /EXIST|REGISTERED|TAKEN|DUPLICATE/.test(code)) return '该邮箱已注册，请直接登录';
  if (code.includes('PASSWORD')) return `密码不符合要求，请使用至少 ${HOSTED_PASSWORD_MIN_LENGTH} 位密码`;
  if (/DISABLED|CLOSED|UNAVAILABLE/.test(code) || error.status === 403 || error.status === 404) {
    return '当前暂未开放注册，已有账号可直接登录';
  }
  if (error.status === 400 || error.status === 422) return '请检查邮箱、验证码和密码后重试';
  return fallback;
}
