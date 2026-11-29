import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { investigation, withDeployHistory } from "@/test/fixtures";
import { mockApi, renderWithSWR } from "@/test/utils";

import { DecisionBar } from "./DecisionBar";

const caller = (role: string) => ({ name: null, role, authenticated: false });

describe("DecisionBar", () => {
  it("names the held decision as the panel asks it, and jumps to the panel's heading", async () => {
    mockApi({ "/api/me": [200, caller("approver")] });
    renderWithSWR(<DecisionBar investigation={withDeployHistory()} shown />);
    const link = await screen.findByRole("link", {
      name: "Waiting for your decision: Roll orders back from 1.8.4 to 1.8.3?",
    });
    expect(link).toHaveAttribute("href", "#decision-title");
    expect(link).toHaveAttribute("data-shown");
  });

  it("only navigates: approving stays a press of the panel's own button", () => {
    mockApi({ "/api/me": [200, caller("approver")] });
    renderWithSWR(<DecisionBar investigation={investigation()} shown />);
    const link = screen.getByRole("link", { name: /^Waiting for your decision/ });
    expect(within(link).queryAllByRole("button")).toHaveLength(0);
    expect(document.querySelector("[accesskey]")).toBeNull();
  });

  it("does not ask a caller who may not decide", async () => {
    mockApi({ "/api/me": [200, caller("viewer")] });
    renderWithSWR(<DecisionBar investigation={investigation()} shown />);
    expect(
      await screen.findByRole("link", {
        name: "Waiting for a decision: Approve the rollback of orders?",
      }),
    ).toBeInTheDocument();
  });

  it("steps aside while the panel is on screen", () => {
    mockApi({ "/api/me": [200, caller("approver")] });
    const { container } = renderWithSWR(
      <DecisionBar investigation={investigation()} shown={false} />,
    );
    expect(container.querySelector("a")).not.toHaveAttribute("data-shown");
  });
});
