import { AgentHubApiError } from '@agenthub/client-core';
import {
  HOSTED_PASSWORD_MIN_LENGTH,
  isLikelyEmail,
  registrationErrorMessage,
  resendCooldownSeconds,
} from './hostedRegistration';

function apiError(status: number, code: string | null, message = String(status)): AgentHubApiError {
  return new AgentHubApiError({ status, code, message });
}

describe('hosted registration presentation', () => {
  it('accepts plausible email addresses and rejects incomplete ones', () => {
    expect(isLikelyEmail(' owner@example.com ')).toBe(true);
    expect(isLikelyEmail('owner@example')).toBe(false);
    expect(isLikelyEmail('owner example.com')).toBe(false);
    expect(isLikelyEmail('')).toBe(false);
  });

  it('keeps the password hint aligned with the server account policy', () => {
    expect(HOSTED_PASSWORD_MIN_LENGTH).toBe(12);
  });

  it.each([
    [apiError(429, null), '操作过于频繁，请稍后再试'],
    [apiError(400, 'REGISTRATION_RATE_LIMITED'), '操作过于频繁，请稍后再试'],
    [apiError(400, 'INVALID_VERIFICATION_CODE'), '验证码不正确或已过期，请重新获取'],
    [apiError(410, 'CODE_EXPIRED'), '验证码不正确或已过期，请重新获取'],
    [apiError(409, null), '该邮箱已注册，请直接登录'],
    [apiError(400, 'EMAIL_ALREADY_REGISTERED'), '该邮箱已注册，请直接登录'],
    [apiError(400, 'WEAK_PASSWORD'), '密码不符合要求，请使用至少 12 位密码'],
    [apiError(403, 'REGISTRATION_DISABLED'), '当前暂未开放注册，已有账号可直接登录'],
    [apiError(404, null), '当前暂未开放注册，已有账号可直接登录'],
    [apiError(422, null), '请检查邮箱、验证码和密码后重试'],
  ])('explains %o as %s', (error, expected) => {
    expect(registrationErrorMessage(error, '注册未完成，请稍后重试')).toBe(expected);
  });

  it('follows the resend interval announced by the server within sane bounds', () => {
    expect(resendCooldownSeconds(60)).toBe(60);
    expect(resendCooldownSeconds(12.2)).toBe(13);
    expect(resendCooldownSeconds(86400)).toBe(3600);
    for (const value of [undefined, null, 0, -5, Number.NaN, '30']) {
      expect(resendCooldownSeconds(value)).toBe(60);
    }
  });

  it.each([
    [apiError(400, 'HOSTED_VERIFICATION_INVALID', '验证码不正确或已失效，请重新获取。')],
    [apiError(503, 'HOSTED_VERIFICATION_UNAVAILABLE', '今天的验证邮件已达发送上限，请明天再试。')],
    [apiError(503, 'HOSTED_REGISTRATION_FULL', '注册名额已满，暂时无法创建新账号。')],
    [apiError(403, 'HOSTED_EMAIL_DOMAIN_NOT_ALLOWED', '暂不支持使用这个邮箱注册，请换一个受支持的邮箱。')],
    [apiError(429, 'HOSTED_VERIFICATION_RATE_LIMITED', '请求过于频繁，请稍后再试。')],
  ])('prefers the guidance written by the hosted service: %o', (error) => {
    expect(registrationErrorMessage(error, '注册未完成，请稍后重试')).toBe(error.message);
  });

  it('shows readable server guidance and hides raw diagnostics', () => {
    expect(
      registrationErrorMessage(apiError(400, 'QUOTA_REACHED', '本月注册名额已满，请下月再试。'), '注册未完成，请稍后重试'),
    ).toBe('本月注册名额已满，请下月再试。');
    expect(
      registrationErrorMessage(apiError(500, 'INTERNAL', 'Traceback (most recent call last)'), '注册未完成，请稍后重试'),
    ).toBe('注册未完成，请稍后重试');
    expect(
      registrationErrorMessage(new Error('无法连接服务器，请检查网络或服务器地址后重试。'), '注册未完成，请稍后重试'),
    ).toBe('无法连接服务器，请检查网络或服务器地址后重试。');
    expect(registrationErrorMessage(new TypeError('fetch failed: ECONNREFUSED'), '注册未完成，请稍后重试')).toBe(
      '注册未完成，请稍后重试',
    );
    expect(registrationErrorMessage('unexpected', '注册未完成，请稍后重试')).toBe('注册未完成，请稍后重试');
  });
});
