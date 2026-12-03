/**
 * Keyboard shortcuts for the dashboard.
 *
 * They only move around: open a page, move between rows, put focus in a field or on the
 * decision's question. None of them approves, rejects or submits anything; a decision stays a
 * deliberate press of the decision panel's own button.
 */

/** Marks the links that j and k move between (incident rows, benchmark runs). */
export const ROW_ATTRIBUTE = "data-shortcut-row";
/** Marks the field that n puts focus in (the start form's alert). */
export const NEW_INVESTIGATION_ATTRIBUTE = "data-shortcut-new-investigation";

/** How long g waits for its second key. */
export const PREFIX_TIMEOUT_MS = 1500;

export type ShortcutAction =
  | { kind: "help" }
  | { kind: "go"; href: string }
  | { kind: "move"; step: 1 | -1 }
  | { kind: "new-investigation" }
  | { kind: "decision" };

export type Shortcut = { keys: string[]; description: string; action: ShortcutAction };

export const SHORTCUTS: Shortcut[] = [
  { keys: ["g", "i"], description: "Go to incidents", action: { kind: "go", href: "/" } },
  {
    keys: ["g", "b"],
    description: "Go to the benchmark",
    action: { kind: "go", href: "/benchmarks" },
  },
  { keys: ["j"], description: "Next incident or run", action: { kind: "move", step: 1 } },
  { keys: ["k"], description: "Previous incident or run", action: { kind: "move", step: -1 } },
  {
    keys: ["n"],
    description: "Start an investigation (incidents page)",
    action: { kind: "new-investigation" },
  },
  {
    keys: ["d"],
    description: "Go to the decision (investigation page). It does not decide.",
    action: { kind: "decision" },
  },
  { keys: ["?"], description: "Show these shortcuts", action: { kind: "help" } },
];

export type KeyState = { prefix: string | null };

/**
 * The action a key press asks for, given the pending prefix. Returns the next state too: g starts
 * a two-key sequence, and any other key ends it.
 */
export function resolveKey(
  key: string,
  state: KeyState,
): { action: ShortcutAction | null; state: KeyState } {
  const sequence = state.prefix ? [state.prefix, key] : [key];
  const match = SHORTCUTS.find(
    (shortcut) =>
      shortcut.keys.length === sequence.length &&
      shortcut.keys.every((part, index) => part === sequence[index]),
  );
  if (match) return { action: match.action, state: { prefix: null } };
  const starts = !state.prefix && SHORTCUTS.some((s) => s.keys.length > 1 && s.keys[0] === key);
  return { action: null, state: { prefix: starts ? key : null } };
}

type KeyLike = Pick<KeyboardEvent, "key" | "ctrlKey" | "metaKey" | "altKey" | "isComposing">;

/** Key presses that belong to the browser, the OS or an input method, not to the dashboard. */
export function isModified(event: KeyLike): boolean {
  return event.ctrlKey || event.metaKey || event.altKey || event.isComposing;
}

/** True while the person is typing: letters there are text, not shortcuts. */
export function isTypingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof Element)) return false;
  if (target.closest("input, textarea, select, [contenteditable=''], [contenteditable='true']")) {
    return true;
  }
  return target instanceof HTMLElement && target.isContentEditable === true;
}

/**
 * The element j or k should focus next among `rows`. From outside the rows, j starts at the
 * first and k at the last; at either end focus stays put.
 */
export function nextRow<T>(rows: readonly T[], current: T | null, step: 1 | -1): T | null {
  if (rows.length === 0) return null;
  const index = current === null ? -1 : rows.indexOf(current);
  const target = index === -1 ? (step === 1 ? 0 : rows.length - 1) : index + step;
  return rows[Math.min(rows.length - 1, Math.max(0, target))] ?? null;
}
