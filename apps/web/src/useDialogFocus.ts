import { useEffect } from 'react';

const DIALOG_SELECTOR = '[role="dialog"][aria-modal="true"]';
const FOCUSABLE_SELECTOR =
  'button:not([disabled]), input:not([disabled]), textarea:not([disabled]), select:not([disabled]), a[href], [tabindex="0"]';

function nodeContainsDialog(node: Node): boolean {
  if (node.nodeType !== 1) return false;
  const element = node as Element;
  return element.matches(DIALOG_SELECTOR) || Boolean(element.querySelector(DIALOG_SELECTOR));
}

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
    const focusable = (dialog: HTMLElement) =>
      [...dialog.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)].filter(visible);
    const update = () => {
      const candidates = document.querySelectorAll<HTMLElement>(DIALOG_SELECTOR);
      if (candidates.length === 0 && !current) return;
      const dialogs = [...candidates].filter(visible);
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
    const affectsDialog = (record: MutationRecord): boolean => {
      if (record.type === 'childList') {
        for (const node of record.addedNodes) {
          if (nodeContainsDialog(node)) return true;
        }
        for (const node of record.removedNodes) {
          if (node.nodeType === 1) {
            const element = node as Element;
            if (current && (element === current || element.contains(current))) return true;
            if (nodeContainsDialog(element)) return true;
          }
        }
        return false;
      }
      if (record.type === 'attributes') {
        if (record.target.nodeType !== 1) return false;
        const target = record.target as Element;
        if (current && (target === current || target.contains(current))) return true;
        return target.matches(DIALOG_SELECTOR) || Boolean(target.querySelector(DIALOG_SELECTOR));
      }
      return false;
    };
    const handleMutations = (records: MutationRecord[]) => {
      if (!records.some(affectsDialog)) return;
      update();
    };
    const keydown = (event: globalThis.KeyboardEvent) => {
      if (event.key !== 'Escape' && event.key !== 'Tab') return;
      if (event.defaultPrevented) return;
      // Read current visibility synchronously too: a key event may precede the observer.
      update();
      if (!current || current.dataset.dialogFocus === 'local') return;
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
        const instance = new MutationObserver(handleMutations);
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
