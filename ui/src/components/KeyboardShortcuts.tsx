"use client";

import { Keyboard, X } from "lucide-react";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useId, useRef, useState } from "react";

import {
  NEW_INVESTIGATION_ATTRIBUTE,
  PREFIX_TIMEOUT_MS,
  ROW_ATTRIBUTE,
  SHORTCUTS,
  isModified,
  isTypingTarget,
  nextRow,
  resolveKey,
  type KeyState,
  type ShortcutAction,
} from "@/lib/shortcuts";
import { DECISION_ANCHOR } from "@/lib/timeline";

import styles from "./KeyboardShortcuts.module.css";

function focusAndReveal(element: HTMLElement) {
  element.focus();
  // jsdom has no scrollIntoView; real browsers already scroll focused elements into view, this
  // only keeps a moved-to row from sitting under the fixed decision bar.
  element.scrollIntoView?.({ block: "nearest" });
}

/**
 * Listens for the dashboard's shortcuts (see `SHORTCUTS`) and shows them in a dialog, opened
 * with ? or the header button. Shortcuts only navigate and move focus; none of them decides.
 */
export function KeyboardShortcuts() {
  const router = useRouter();
  const ids = useId();
  const [open, setOpen] = useState(false);
  const state = useRef<KeyState>({ prefix: null });
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const opener = useRef<HTMLElement | null>(null);
  const close = useRef<HTMLButtonElement>(null);

  const show = useCallback(() => {
    opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setOpen(true);
  }, []);

  const hide = useCallback(() => {
    setOpen(false);
    opener.current?.focus();
    opener.current = null;
  }, []);

  const run = useCallback(
    (action: ShortcutAction) => {
      switch (action.kind) {
        case "help":
          show();
          return;
        case "go":
          router.push(action.href);
          return;
        case "move": {
          const rows = [...document.querySelectorAll<HTMLElement>(`[${ROW_ATTRIBUTE}]`)];
          const current = rows.find((row) => row === document.activeElement) ?? null;
          const target = nextRow(rows, current, action.step);
          if (target) focusAndReveal(target);
          return;
        }
        case "new-investigation": {
          const field = document.querySelector<HTMLElement>(`[${NEW_INVESTIGATION_ATTRIBUTE}]`);
          if (field) focusAndReveal(field);
          return;
        }
        case "decision": {
          // The question's heading, never a button: the decision itself stays a deliberate press.
          const heading = document.getElementById(DECISION_ANCHOR);
          if (heading) focusAndReveal(heading);
          return;
        }
      }
    },
    [router, show],
  );

  useEffect(() => {
    if (open) return;
    function onKeyDown(event: KeyboardEvent) {
      if (event.defaultPrevented || event.repeat || isModified(event)) return;
      if (isTypingTarget(event.target)) return;
      const { action, state: next } = resolveKey(event.key, state.current);
      state.current = next;
      if (timer.current) clearTimeout(timer.current);
      timer.current = next.prefix
        ? setTimeout(() => {
            state.current = { prefix: null };
          }, PREFIX_TIMEOUT_MS)
        : null;
      if (!action) return;
      event.preventDefault();
      run(action);
    }
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      if (timer.current) clearTimeout(timer.current);
      state.current = { prefix: null };
    };
  }, [open, run]);

  useEffect(() => {
    if (!open) return;
    close.current?.focus();
    function onKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape" || event.key === "?") {
        event.preventDefault();
        hide();
      } else if (event.key === "Tab") {
        // The close button is the dialog's only control, so focus stays on it.
        event.preventDefault();
        close.current?.focus();
      }
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [open, hide]);

  return (
    <>
      <button
        type="button"
        className={styles.trigger}
        onClick={show}
        aria-haspopup="dialog"
        aria-keyshortcuts="?"
      >
        <Keyboard size={18} aria-hidden="true" />
        <span className="visually-hidden">Keyboard shortcuts</span>
      </button>
      {open ? (
        <div className={styles.backdrop} onClick={hide}>
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby={`${ids}-title`}
            aria-describedby={`${ids}-intro`}
            className={styles.dialog}
            onClick={(event) => event.stopPropagation()}
          >
            <div className={styles.header}>
              <h2 id={`${ids}-title`} className={styles.title}>
                Keyboard shortcuts
              </h2>
              <button ref={close} type="button" className={styles.close} onClick={hide}>
                <X size={18} aria-hidden="true" />
                <span className="visually-hidden">Close</span>
              </button>
            </div>
            <p id={`${ids}-intro`} className={styles.intro}>
              They move around the dashboard and never approve or reject anything. They are off
              while you type in a field.
            </p>
            <dl className={styles.list}>
              {SHORTCUTS.map((shortcut) => (
                <div key={shortcut.keys.join(" ")} className={styles.item}>
                  <dt className={styles.keys}>
                    {shortcut.keys.map((key, index) => (
                      <span key={key}>
                        {index > 0 ? <span className={styles.then}> then </span> : null}
                        <kbd className={styles.key}>{key}</kbd>
                      </span>
                    ))}
                  </dt>
                  <dd className={styles.description}>{shortcut.description}</dd>
                </div>
              ))}
            </dl>
          </div>
        </div>
      ) : null}
    </>
  );
}
