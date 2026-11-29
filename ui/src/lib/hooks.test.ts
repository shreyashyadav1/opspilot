import { renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { stubIntersectionObserver } from "@/test/utils";

import { useOnScreen } from "./hooks";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("useOnScreen", () => {
  it("is unknown until the observer reports, then follows it", () => {
    const io = stubIntersectionObserver();
    const element = document.createElement("div");
    const { result } = renderHook(() => useOnScreen(element));
    expect(result.current).toBeNull();

    io.report(false);
    expect(result.current).toBe(false);
    io.report(true);
    expect(result.current).toBe(true);
  });

  it("watches nothing while it is off, or before there is an element", () => {
    const io = stubIntersectionObserver();
    const element = document.createElement("div");
    const { result, rerender } = renderHook(({ el, on }) => useOnScreen(el, on), {
      initialProps: { el: null as Element | null, on: true },
    });
    expect(io.observers).toHaveLength(0);

    rerender({ el: element, on: false });
    expect(io.observers).toHaveLength(0);
    expect(result.current).toBeNull();
  });

  it("forgets a report once it stops watching", () => {
    const io = stubIntersectionObserver();
    const element = document.createElement("div");
    const { result, rerender, unmount } = renderHook(({ on }) => useOnScreen(element, on), {
      initialProps: { on: true },
    });
    io.report(false);
    expect(result.current).toBe(false);

    rerender({ on: false });
    expect(result.current).toBeNull();
    expect(io.observers[0]?.disconnected).toBe(true);

    // Watching again starts from "not known", not from the old report.
    rerender({ on: true });
    expect(result.current).toBeNull();
    io.report(true);
    expect(result.current).toBe(true);

    unmount();
    expect(io.observers.every((observer) => observer.disconnected)).toBe(true);
  });

  it("is unknown where IntersectionObserver is unavailable", () => {
    vi.stubGlobal("IntersectionObserver", undefined);
    const { result } = renderHook(() => useOnScreen(document.createElement("div")));
    expect(result.current).toBeNull();
  });
});
