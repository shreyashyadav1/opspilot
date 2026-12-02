import { describe, expect, it } from "vitest";

import { SHORTCUTS, isModified, isTypingTarget, nextRow, resolveKey } from "./shortcuts";

describe("resolveKey", () => {
  it("maps single keys to their action", () => {
    expect(resolveKey("j", { prefix: null }).action).toEqual({ kind: "move", step: 1 });
    expect(resolveKey("k", { prefix: null }).action).toEqual({ kind: "move", step: -1 });
    expect(resolveKey("?", { prefix: null }).action).toEqual({ kind: "help" });
    expect(resolveKey("d", { prefix: null }).action).toEqual({ kind: "decision" });
  });

  it("waits for the second key of a g sequence", () => {
    const first = resolveKey("g", { prefix: null });
    expect(first).toEqual({ action: null, state: { prefix: "g" } });
    expect(resolveKey("b", first.state)).toEqual({
      action: { kind: "go", href: "/benchmarks" },
      state: { prefix: null },
    });
    expect(resolveKey("i", first.state).action).toEqual({ kind: "go", href: "/" });
  });

  it("drops the prefix on a key that does not finish a sequence", () => {
    expect(resolveKey("j", { prefix: "g" })).toEqual({ action: null, state: { prefix: null } });
    expect(resolveKey("g", { prefix: "g" })).toEqual({ action: null, state: { prefix: null } });
  });

  it("ignores keys that are not shortcuts", () => {
    expect(resolveKey("x", { prefix: null })).toEqual({ action: null, state: { prefix: null } });
    expect(resolveKey("Enter", { prefix: null }).action).toBeNull();
  });

  it("has no shortcut that approves, rejects or submits", () => {
    const kinds = SHORTCUTS.map((shortcut) => shortcut.action.kind);
    expect(new Set(kinds)).toEqual(
      new Set(["go", "move", "new-investigation", "decision", "help"]),
    );
    expect(SHORTCUTS.flatMap((s) => s.keys)).not.toContain("a");
  });
});

describe("isModified", () => {
  const plain = { key: "j", ctrlKey: false, metaKey: false, altKey: false, isComposing: false };

  it("leaves browser and OS combinations alone", () => {
    expect(isModified(plain)).toBe(false);
    expect(isModified({ ...plain, metaKey: true })).toBe(true);
    expect(isModified({ ...plain, ctrlKey: true })).toBe(true);
    expect(isModified({ ...plain, altKey: true })).toBe(true);
    expect(isModified({ ...plain, isComposing: true })).toBe(true);
  });
});

describe("isTypingTarget", () => {
  it("is true inside fields and editable text", () => {
    for (const tag of ["input", "textarea", "select"]) {
      expect(isTypingTarget(document.createElement(tag))).toBe(true);
    }
    const editable = document.createElement("div");
    editable.setAttribute("contenteditable", "true");
    const inner = document.createElement("span");
    editable.append(inner);
    expect(isTypingTarget(inner)).toBe(true);
  });

  it("is false on links, buttons and the page", () => {
    expect(isTypingTarget(document.createElement("a"))).toBe(false);
    expect(isTypingTarget(document.createElement("button"))).toBe(false);
    expect(isTypingTarget(document.body)).toBe(false);
    expect(isTypingTarget(null)).toBe(false);
  });
});

describe("nextRow", () => {
  const rows = ["a", "b", "c"];

  it("starts at the first row going down and the last going up", () => {
    expect(nextRow(rows, null, 1)).toBe("a");
    expect(nextRow(rows, null, -1)).toBe("c");
    expect(nextRow(rows, "elsewhere", 1)).toBe("a");
  });

  it("moves one row and stops at either end", () => {
    expect(nextRow(rows, "a", 1)).toBe("b");
    expect(nextRow(rows, "b", -1)).toBe("a");
    expect(nextRow(rows, "c", 1)).toBe("c");
    expect(nextRow(rows, "a", -1)).toBe("a");
  });

  it("returns nothing without rows", () => {
    expect(nextRow([], null, 1)).toBeNull();
  });
});
