import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { useDialogFocus } from './useDialogFocus';

afterEach(() => { cleanup(); document.body.replaceChildren(); });

async function mutate(action: () => void) {
  await act(async () => { action(); await Promise.resolve(); });
}

function fixture(local = false) {
  const host = document.createElement('div');
  host.innerHTML = `<button id="opener">Open</button><div hidden id="backdrop"><section role="dialog" aria-modal="true" ${local ? 'data-dialog-focus="local"' : ''}><input id="draft" /><button id="close">Close</button></section></div>`;
  document.body.append(host);
  const opener = host.querySelector<HTMLButtonElement>('#opener')!;
  const backdrop = host.querySelector<HTMLElement>('#backdrop')!;
  const draft = host.querySelector<HTMLInputElement>('#draft')!;
  const close = host.querySelector<HTMLButtonElement>('#close')!;
  opener.focus();
  return { host, opener, backdrop, draft, close };
}

it('ignores a mounted hidden dialog and releases Tab after closing', async () => {
  const { opener, backdrop, draft } = fixture();
  renderHook(useDialogFocus);
  const firstTab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
  opener.dispatchEvent(firstTab);
  expect(firstTab.defaultPrevented).toBe(false);
  expect(document.activeElement).toBe(opener);
  await mutate(() => { backdrop.hidden = false; });
  expect(document.activeElement).toBe(draft);
  await mutate(() => { backdrop.hidden = true; });
  expect(document.activeElement).toBe(opener);
  const nextTab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
  opener.dispatchEvent(nextTab);
  expect(nextTab.defaultPrevented).toBe(false);
});

it('reacts to visibility toggles on the same mounted dialog and restores focus on each close', async () => {
  const { opener, backdrop, draft, close } = fixture();
  renderHook(useDialogFocus);
  for (let round = 0; round < 2; round += 1) {
    await mutate(() => { backdrop.hidden = false; });
    expect(document.activeElement).toBe(draft);
    close.focus();
    const tab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
    close.dispatchEvent(tab);
    expect(tab.defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(draft);
    await mutate(() => { backdrop.hidden = true; });
    expect(document.activeElement).toBe(opener);
  }
});

it('leaves a locally managed dialog keyboard and focus lifecycle to its owner', async () => {
  const { opener, backdrop, draft, close } = fixture(true);
  let localEscapes = 0;
  const onLocalKey = (event: KeyboardEvent) => {
    if (event.key === 'Escape') localEscapes += 1;
  };
  document.addEventListener('keydown', onLocalKey);
  const hook = renderHook(useDialogFocus);
  await mutate(() => { backdrop.hidden = false; draft.focus(); });
  expect(document.activeElement).toBe(draft);
  close.focus();
  const tab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
  close.dispatchEvent(tab);
  expect(tab.defaultPrevented).toBe(false);
  const escape = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true });
  close.dispatchEvent(escape);
  expect(localEscapes).toBe(1);
  expect(escape.defaultPrevented).toBe(false);
  await mutate(() => { backdrop.hidden = true; opener.focus(); });
  expect(document.activeElement).toBe(opener);
  hook.unmount();
  document.removeEventListener('keydown', onLocalKey);
});

it('does not choose hidden dialogs above a visible modal and handles immediate close before observer delivery', async () => {
  const { host, backdrop, draft, opener } = fixture();
  host.insertAdjacentHTML('beforeend', '<div style="display:none"><section role="dialog" aria-modal="true"><input id="invisible" /></section></div>');
  renderHook(useDialogFocus);
  await mutate(() => { backdrop.hidden = false; });
  expect(document.activeElement).toBe(draft);
  backdrop.hidden = true;
  const tab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
  draft.dispatchEvent(tab);
  expect(tab.defaultPrevented).toBe(false);
  expect(document.activeElement).toBe(opener);
});

it('degrades safely without throwing when MutationObserver observe fails in an iframe or body is unavailable', () => {
  const originalObserver = globalThis.MutationObserver;
  class ThrowingObserver {
    observe() {
      throw new TypeError("Failed to execute 'observe' on 'MutationObserver': parameter 1 is not of type 'Node'.");
    }
    disconnect() {}
    takeRecords() { return []; }
  }
  globalThis.MutationObserver = ThrowingObserver as unknown as typeof MutationObserver;
  try {
    const { opener, backdrop, draft } = fixture();
    const hook = renderHook(useDialogFocus);
    backdrop.hidden = false;
    const tab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
    opener.dispatchEvent(tab);
    expect(document.activeElement).toBe(draft);
    hook.unmount();
  } finally {
    globalThis.MutationObserver = originalObserver;
  }
});

it('avoids getComputedStyle reflows on unrelated DOM mutations and typing keystrokes', async () => {
  const { host, opener } = fixture();
  const unrelated = document.createElement('div');
  unrelated.className = 'session-row';
  host.append(unrelated);
  renderHook(useDialogFocus);
  const styleSpy = vi.spyOn(window, 'getComputedStyle');
  try {
    for (let i = 0; i < 50; i += 1) {
      await mutate(() => {
        unrelated.className = `session-row step-${i}`;
        unrelated.style.opacity = String((i % 10) / 10);
      });
      opener.dispatchEvent(new KeyboardEvent('keydown', { key: 'a', bubbles: true, cancelable: true }));
    }
    expect(styleSpy).not.toHaveBeenCalled();
  } finally {
    styleSpy.mockRestore();
  }
});

it('restores focus when aria-modal changes from true to false on an active dialog', async () => {
  const { host, opener, backdrop, draft } = fixture();
  const dialog = host.querySelector<HTMLElement>('[role="dialog"]')!;
  renderHook(useDialogFocus);
  await mutate(() => { backdrop.hidden = false; });
  expect(document.activeElement).toBe(draft);
  await mutate(() => { dialog.setAttribute('aria-modal', 'false'); });
  expect(document.activeElement).toBe(opener);
});
