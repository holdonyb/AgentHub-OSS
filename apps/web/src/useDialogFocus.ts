import { useEffect } from 'react';

/** Focus containment and restoration for console dialogs, including portals. */
export function useDialogFocus() {
  useEffect(() => {
    let current: HTMLElement | null = null;
    let returnTo: HTMLElement | null = null;
    const visible = (element: HTMLElement | null) => {
      if (!element || !element.isConnected) return false;
      if (element.closest('[hidden], [inert], [aria-hidden="true"]')) return false;
      for (let node: HTMLElement | null = element; node; node = node.parentElement) {
        const view = node.ownerDocument?.defaultView ?? (typeof window !== 'undefined' ? window : null);
        if (!view || typeof view.getComputedStyle !== 'function') continue;
        try {
          const style = view.getComputedStyle(node);
          if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse') return false;
        } catch {
          return false;
        }
      }
      return true;
    };
    const focusable = (dialog: HTMLElement) => [...dialog.querySelectorAll<HTMLElement>('button:not([disabled]), input:not([disabled]), textarea:not([disabled]), select:not([disabled]), a[href], [tabindex="0"]')]
      .filter(visible);
    const update = () => {
      const dialogs = [...document.querySelectorAll<HTMLElement>('[role="dialog"][aria-modal="true"]')].filter(visible);
      const next = dialogs[dialogs.length - 1] ?? null;
      if (next === current) return;
      const previous = current;
      current = next;
      // These dialogs own their focus lifecycle and keyboard handling locally.
      if (next?.dataset.dialogFocus === 'local') return;
      if (next) {
        if (!previous) returnTo = document.activeElement as HTMLElement | null;
        const elements = focusable(next);
        (elements.find(element => element.matches('input:not([type="hidden"]), textarea')) ?? elements[0])?.focus();
      } else {
        if (previous?.dataset.dialogFocus !== 'local' && returnTo?.isConnected && visible(returnTo)) returnTo.focus();
        returnTo = null;
      }
    };
    const keydown = (event: globalThis.KeyboardEvent) => {
      // Read current visibility synchronously too: a key event may precede the observer.
      update();
      if (!current || current.dataset.dialogFocus === 'local' || event.defaultPrevented) return;
      if (event.key === 'Escape') {
        const close = [...current.querySelectorAll<HTMLButtonElement>('button:not(:disabled)')].find(button => visible(button) && /关闭|Close|取消|Cancel/i.test(button.getAttribute('aria-label') || button.textContent || ''));
        if (close) { event.preventDefault(); close.click(); }
      }
      if (event.key === 'Tab') {
        const elements = focusable(current);
        const first = elements[0];
        const last = elements[elements.length - 1];
        if (event.shiftKey && (document.activeElement === first || !current.contains(document.activeElement))) {
          event.preventDefault(); last?.focus();
        } else if (!event.shiftKey && (document.activeElement === last || !current.contains(document.activeElement))) {
          event.preventDefault(); first?.focus();
        }
      }
    };
    let observer: MutationObserver | null = null;
    const observeOptions: MutationObserverInit = {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ['hidden', 'inert', 'aria-hidden', 'class', 'style', 'aria-modal'],
    };
    const attachObserver = () => {
      if (observer || typeof MutationObserver === 'undefined') return;
      const target = document.body ?? document.documentElement;
      if (!target || typeof target.nodeType !== 'number') return;
      try {
        const instance = new MutationObserver(update);
        instance.observe(target, observeOptions);
        observer = instance;
      } catch {
        observer = null;
      }
    };
    attachObserver();
    if (!observer && document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', attachObserver, { once: true });
    }
    update();
    document.addEventListener('keydown', keydown);
    return () => {
      observer?.disconnect();
      document.removeEventListener('DOMContentLoaded', attachObserver);
      document.removeEventListener('keydown', keydown);
    };
  }, []);
}
