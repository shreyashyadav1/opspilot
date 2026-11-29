import { act, render } from "@testing-library/react";
import type { ReactElement } from "react";
import { SWRConfig } from "swr";
import { vi } from "vitest";

/** Render with a fresh SWR cache, so tests never share fetched data. */
export function renderWithSWR(ui: ReactElement) {
  return render(
    <SWRConfig
      value={{ provider: () => new Map(), dedupingInterval: 0, shouldRetryOnError: false }}
    >
      {ui}
    </SWRConfig>,
  );
}

type Handler = (init: RequestInit | undefined) => [number, unknown];

/** Stub fetch for `/api/...` paths. Unknown paths answer 404. Returns the mock for assertions. */
export function mockApi(routes: Record<string, Handler | [number, unknown]>) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const key = `${init?.method ?? "GET"} ${url}`;
    const route = routes[key] ?? routes[url];
    const [status, body] =
      route === undefined
        ? [404, { detail: `no mock for ${key}` }]
        : typeof route === "function"
          ? route(init)
          : route;
    return new Response(JSON.stringify(body), {
      status,
      headers: { "content-type": "application/json" },
    });
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/**
 * Stand in for IntersectionObserver, which jsdom lacks: tests say when the watched elements are
 * on screen. Undo with vi.unstubAllGlobals().
 */
export function stubIntersectionObserver() {
  const observers: FakeIntersectionObserver[] = [];

  class FakeIntersectionObserver {
    readonly callback: IntersectionObserverCallback;
    readonly targets = new Set<Element>();
    disconnected = false;

    constructor(callback: IntersectionObserverCallback) {
      this.callback = callback;
      observers.push(this);
    }

    observe(target: Element) {
      this.targets.add(target);
    }

    unobserve(target: Element) {
      this.targets.delete(target);
    }

    disconnect() {
      this.disconnected = true;
      this.targets.clear();
    }

    takeRecords(): IntersectionObserverEntry[] {
      return [];
    }
  }

  vi.stubGlobal("IntersectionObserver", FakeIntersectionObserver);
  return {
    observers,
    /** Report every watched element as on screen, or off it. */
    report(onScreen: boolean) {
      act(() => {
        for (const observer of observers) {
          const entries = [...observer.targets].map(
            (target) => ({ target, isIntersecting: onScreen }) as IntersectionObserverEntry,
          );
          if (entries.length > 0) {
            observer.callback(entries, observer as unknown as IntersectionObserver);
          }
        }
      });
    },
  };
}
