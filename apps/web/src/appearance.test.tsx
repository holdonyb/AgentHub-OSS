import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { readThemePreference, useAppearance } from './appearance';

let dark = false;
let change: (() => void) | undefined;
beforeEach(() => {
  localStorage.clear();
  dark = false;
  vi.stubGlobal('matchMedia', vi.fn(() => ({ get matches() { return dark; }, addEventListener: (_: string, callback: () => void) => { change = callback; }, removeEventListener: vi.fn() })));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it('follows OS theme changes while system is selected and applies them to portals', () => {
  const { result } = renderHook(useAppearance);
  expect(result.current.preference).toBe('system');
  act(() => { dark = true; change?.(); });
  expect(result.current.theme).toBe('dark');
  expect(document.documentElement.dataset.theme).toBe('dark');
  expect(localStorage.getItem('agenthub.theme')).toBe('system');
});

it('preserves an explicit appearance across system changes and reloads', () => {
  localStorage.setItem('agenthub.theme', 'light');
  const { result } = renderHook(useAppearance);
  act(() => { dark = true; change?.(); });
  expect(result.current.theme).toBe('light');
  act(() => result.current.setPreference('dark'));
  expect(readThemePreference()).toBe('dark');
});

it('recovers from invalid stored appearance using the system setting', () => {
  localStorage.setItem('agenthub.theme', 'invalid');
  expect(readThemePreference()).toBe('system');
});

it('adopts the account theme once on a new device without resetting later choices', () => {
  const { result } = renderHook(useAppearance);
  act(() => result.current.adoptAccountTheme('dark'));
  expect(result.current.theme).toBe('dark');
  act(() => result.current.setPreference('system'));
  act(() => result.current.adoptAccountTheme('dark'));
  expect(result.current.preference).toBe('system');
  expect(result.current.theme).toBe('light');
});

it('preserves a saved system preference when account settings arrive', () => {
  localStorage.setItem('agenthub.theme', 'system');
  const { result } = renderHook(useAppearance);
  act(() => result.current.adoptAccountTheme('dark'));
  expect(result.current.preference).toBe('system');
});
