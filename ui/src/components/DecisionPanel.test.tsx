import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import {
  executed,
  executedWithRecord,
  investigation,
  rejected,
  withDeployHistory,
} from "@/test/fixtures";
import { mockApi, renderWithSWR } from "@/test/utils";

import { DecisionPanel } from "./DecisionPanel";

describe("DecisionPanel", () => {
  it("asks for a decision with prominent approve and reject buttons", () => {
    render(<DecisionPanel investigation={investigation()} onDecided={() => {}} />);
    expect(
      screen.getByRole("heading", { name: "Approve the rollback of orders?" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Revert the deploy that introduced the failures.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Approve rollback" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeEnabled();
  });

  it("sends the reviewer, the note and the decision", async () => {
    const user = userEvent.setup();
    const fetchMock = mockApi({
      "POST /api/investigations/inv-0007/decision": [200, executed()],
    });
    const onDecided = vi.fn();
    render(<DecisionPanel investigation={investigation()} onDecided={onDecided} />);
    const name = screen.getByLabelText("Your name");
    await user.clear(name);
    await user.type(name, "alice");
    await user.type(screen.getByLabelText(/Note/), "Matches the deploy diff");
    await user.click(screen.getByRole("button", { name: "Approve rollback" }));

    const decisions = fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/decision"));
    expect(decisions).toHaveLength(1);
    const [, init] = decisions[0]!;
    expect(JSON.parse(String(init?.body))).toEqual({
      decision: "approve",
      reviewer: "alice",
      comment: "Matches the deploy diff",
    });
    expect(onDecided).toHaveBeenCalledWith(expect.objectContaining({ status: "executed" }));
  });

  it("reports a refused decision without changing anything", async () => {
    const user = userEvent.setup();
    mockApi({
      "POST /api/investigations/inv-0007/decision": [
        409,
        { detail: "inv-0007 is not waiting for a decision (rejected)" },
      ],
    });
    const onDecided = vi.fn();
    render(<DecisionPanel investigation={investigation()} onDecided={onDecided} />);
    await user.click(screen.getByRole("button", { name: "Reject" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("not waiting for a decision");
    expect(onDecided).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Approve rollback" })).toBeEnabled();
  });

  it("reports the outcome once decided", () => {
    const { rerender } = render(<DecisionPanel investigation={rejected()} onDecided={() => {}} />);
    expect(screen.getByRole("heading", { name: "Rollback rejected" })).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Rejected by bob");
    expect(screen.getByRole("status")).toHaveTextContent("Nothing was executed.");
    expect(screen.queryByRole("button", { name: "Approve rollback" })).not.toBeInTheDocument();

    rerender(<DecisionPanel investigation={executed()} onDecided={() => {}} />);
    expect(screen.getByRole("status")).toHaveTextContent("orders rolled back from 1.8.4 to 1.8.3.");
  });

  it("marks a reviewer name the API did not check from a key", () => {
    const { rerender } = render(<DecisionPanel investigation={rejected()} onDecided={() => {}} />);
    expect(screen.getByRole("status")).toHaveTextContent("Rejected by bob (name not verified) at");

    const signed = executed();
    signed.approval = { ...signed.approval!, authenticated: true };
    rerender(<DecisionPanel investigation={signed} onDecided={() => {}} />);
    expect(screen.getByRole("status")).toHaveTextContent("Approved by alice at");
    expect(screen.queryByText(/name not verified/)).not.toBeInTheDocument();
  });

  it("says exactly what the rollback changes, from the agent's own evidence", () => {
    render(<DecisionPanel investigation={withDeployHistory()} onDecided={() => {}} />);
    expect(
      screen.getByRole("heading", { name: "Roll orders back from 1.8.4 to 1.8.3?" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/Undoes the deploy s\.patel shipped at/)).toBeInTheDocument();
    expect(
      screen.getByText("Route payment calls through the new payments endpoint"),
    ).toBeInTheDocument();
    const config = screen.getByText("payments.base-url").closest("dl");
    expect(config).toHaveTextContent("payments.base-url");
    expect(config).toHaveTextContent("Nowhttp://payments-v2:8080");
    expect(config).toHaveTextContent("Afterhttp://payments:8080");
    expect(
      screen.getByRole("link", { name: /^Versions read at [\d:]+ in call 2 of the timeline$/ }),
    ).toHaveAttribute("href", "#call-4");
    expect(screen.getByText("Rolls orders back to 1.8.3 now.")).toBeInTheDocument();
  });

  it("says so when no tool call reported the versions", () => {
    render(<DecisionPanel investigation={investigation()} onDecided={() => {}} />);
    expect(
      screen.getByRole("heading", { name: "Approve the rollback of orders?" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/did not report the versions/)).toBeInTheDocument();
    expect(screen.getByText("Rolls orders back now.")).toBeInTheDocument();
  });

  it("describes an executed rollback from the tool's own record", () => {
    render(<DecisionPanel investigation={executedWithRecord()} onDecided={() => {}} />);
    expect(screen.getByRole("heading", { name: "Rollback approved" })).toBeInTheDocument();
    expect(screen.getByText("orders was rolled back from 1.8.4 to 1.8.3.")).toBeInTheDocument();
    expect(screen.getByText("reported by the tool")).toBeInTheDocument();
  });

  it("says when a decision would be recorded without a name", async () => {
    // An earlier test remembered "alice" as the reviewer.
    window.localStorage.removeItem("opspilot.reviewer");
    const user = userEvent.setup();
    render(<DecisionPanel investigation={investigation()} onDecided={() => {}} />);
    expect(screen.getByLabelText("Your name")).toHaveAccessibleDescription(
      "Recorded as “operator” unless you add your name.",
    );
    await user.clear(screen.getByLabelText("Your name"));
    await user.type(screen.getByLabelText("Your name"), "alice");
    expect(screen.queryByText(/unless you add your name/)).not.toBeInTheDocument();
  });

  it("asks before a reload throws away an unsent note", async () => {
    const user = userEvent.setup();
    render(<DecisionPanel investigation={investigation()} onDecided={() => {}} />);
    const reload = () => {
      const event = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(event);
      return event.defaultPrevented;
    };
    expect(reload()).toBe(false);
    await user.type(screen.getByLabelText(/Note/), "Matches the deploy diff");
    expect(reload()).toBe(true);
  });

  it("renders nothing when no action needs approval", () => {
    const { container } = render(
      <DecisionPanel
        investigation={investigation({ approval_request: null })}
        onDecided={() => {}}
      />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("puts the question first for anyone who jumps to it", () => {
    render(<DecisionPanel investigation={withDeployHistory()} onDecided={() => {}} />);
    const heading = screen.getByRole("heading", { name: "Roll orders back from 1.8.4 to 1.8.3?" });
    expect(heading).toHaveAttribute("id", "decision-title");
    expect(heading).toHaveAttribute("tabindex", "-1");
    expect(screen.getByRole("region", { name: "Roll orders back from 1.8.4 to 1.8.3?" })).toBe(
      heading.closest("section"),
    );
    expect(screen.getByRole("button", { name: "Approve rollback" })).toHaveAccessibleDescription(
      "Roll orders back from 1.8.4 to 1.8.3? Rolls orders back to 1.8.3 now.",
    );
  });
});

describe("DecisionPanel with API keys", () => {
  it("takes the reviewer from the signed-in key and does not send a name", async () => {
    const user = userEvent.setup();
    const fetchMock = mockApi({
      "/api/me": [200, { name: "alice", role: "approver", authenticated: true }],
      "POST /api/investigations/inv-0007/decision": [200, executed()],
    });
    renderWithSWR(<DecisionPanel investigation={investigation()} onDecided={() => {}} />);
    expect(await screen.findByText(/from your API key/)).toBeInTheDocument();
    expect(screen.queryByLabelText("Your name")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Approve rollback" }));

    const call = fetchMock.mock.calls.find(([url]) => String(url).endsWith("/decision"));
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ decision: "approve", comment: null });
  });

  it("does not offer the decision to a key without the approver role", async () => {
    mockApi({ "/api/me": [200, { name: "olly", role: "operator", authenticated: true }] });
    renderWithSWR(<DecisionPanel investigation={investigation()} onDecided={() => {}} />);
    expect(await screen.findByText(/needs an approver key/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Approve rollback" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeDisabled();
  });

  it("lets a visitor without a key watch but not decide when the API allows viewers", async () => {
    mockApi({
      "/api/me": [200, { name: null, role: "viewer", authenticated: false, keys_enabled: true }],
    });
    renderWithSWR(<DecisionPanel investigation={investigation()} onDecided={() => {}} />);
    expect(await screen.findByText(/Without an API key you can follow/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Approve rollback" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeDisabled();
    expect(screen.queryByText(/Recorded as “operator”/)).not.toBeInTheDocument();
  });
});
