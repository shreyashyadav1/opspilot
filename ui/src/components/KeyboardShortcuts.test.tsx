import Link from "next/link";
import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { PREFIX_TIMEOUT_MS } from "@/lib/shortcuts";
import { DECISION_ANCHOR } from "@/lib/timeline";

import { KeyboardShortcuts } from "./KeyboardShortcuts";

const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

function Page({ withDecision = false }: { withDecision?: boolean }) {
  return (
    <>
      <KeyboardShortcuts />
      <ul>
        <li>
          <Link href="/investigations/inv-1" data-shortcut-row="">
            First incident
          </Link>
        </li>
        <li>
          <Link href="/investigations/inv-2" data-shortcut-row="">
            Second incident
          </Link>
        </li>
      </ul>
      <label>
        Alert <input data-shortcut-new-investigation="" />
      </label>
      <label>
        Comment <textarea />
      </label>
      {withDecision ? (
        <section>
          <h2 id={DECISION_ANCHOR} tabIndex={-1}>
            Roll orders back from 1.8.4 to 1.8.3?
          </h2>
          <button type="button" onClick={approve}>
            Approve rollback
          </button>
        </section>
      ) : null}
    </>
  );
}

const approve = vi.fn();

beforeEach(() => {
  push.mockReset();
  approve.mockReset();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("KeyboardShortcuts", () => {
  it("moves between rows with j and k", async () => {
    const user = userEvent.setup();
    render(<Page />);
    await user.keyboard("j");
    expect(screen.getByRole("link", { name: "First incident" })).toHaveFocus();
    await user.keyboard("j");
    expect(screen.getByRole("link", { name: "Second incident" })).toHaveFocus();
    await user.keyboard("j");
    expect(screen.getByRole("link", { name: "Second incident" })).toHaveFocus();
    await user.keyboard("k");
    expect(screen.getByRole("link", { name: "First incident" })).toHaveFocus();
  });

  it("opens pages with g sequences", async () => {
    const user = userEvent.setup();
    render(<Page />);
    await user.keyboard("gb");
    expect(push).toHaveBeenCalledWith("/benchmarks");
    await user.keyboard("gi");
    expect(push).toHaveBeenLastCalledWith("/");
  });

  it("forgets a lone g after a pause", () => {
    vi.useFakeTimers();
    render(<Page />);
    fireEvent.keyDown(document.body, { key: "g" });
    act(() => vi.advanceTimersByTime(PREFIX_TIMEOUT_MS + 1));
    fireEvent.keyDown(document.body, { key: "b" });
    expect(push).not.toHaveBeenCalled();
  });

  it("puts focus in the alert field with n, without typing the n", async () => {
    const user = userEvent.setup();
    render(<Page />);
    await user.keyboard("n");
    const field = screen.getByLabelText("Alert");
    expect(field).toHaveFocus();
    expect(field).toHaveValue("");
  });

  it("is off while typing in a field", async () => {
    const user = userEvent.setup();
    render(<Page />);
    await user.click(screen.getByLabelText("Comment"));
    await user.keyboard("gbj?");
    expect(screen.getByLabelText("Comment")).toHaveValue("gbj?");
    expect(push).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("ignores keys held with a modifier", () => {
    render(<Page />);
    fireEvent.keyDown(document.body, { key: "j", metaKey: true });
    fireEvent.keyDown(document.body, { key: "j", ctrlKey: true });
    expect(document.body).toHaveFocus();
  });

  it("takes d to the decision's question and never presses approve", async () => {
    const user = userEvent.setup();
    render(<Page withDecision />);
    await user.keyboard("d");
    expect(
      screen.getByRole("heading", { name: "Roll orders back from 1.8.4 to 1.8.3?" }),
    ).toHaveFocus();
    // Enter on a focused heading does nothing; the approve button needs its own press.
    await user.keyboard("{Enter}d ");
    expect(approve).not.toHaveBeenCalled();
  });

  it("lists the shortcuts in a dialog and returns focus when it closes", async () => {
    const user = userEvent.setup();
    render(<Page />);
    await user.keyboard("j");
    const row = screen.getByRole("link", { name: "First incident" });
    await user.keyboard("?");

    const dialog = screen.getByRole("dialog", { name: "Keyboard shortcuts" });
    expect(dialog).toHaveTextContent("never approve or reject anything");
    expect(dialog).toHaveTextContent("Go to the benchmark");
    expect(screen.getByRole("button", { name: "Close" })).toHaveFocus();

    // Shortcuts are paused while it is open.
    await user.keyboard("gb");
    expect(push).not.toHaveBeenCalled();
    await user.tab();
    expect(screen.getByRole("button", { name: "Close" })).toHaveFocus();

    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(row).toHaveFocus();
  });

  it("opens from the header button and closes on the backdrop", async () => {
    const user = userEvent.setup();
    render(<Page />);
    await user.click(screen.getByRole("button", { name: "Keyboard shortcuts" }));
    const dialog = screen.getByRole("dialog");
    await user.click(dialog);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    await user.click(dialog.parentElement as HTMLElement);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Keyboard shortcuts" })).toHaveFocus();
  });
});
