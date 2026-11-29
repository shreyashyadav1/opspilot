import { screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { TRACE_ID, executed, investigation, withDeployHistory } from "@/test/fixtures";
import { mockApi, renderWithSWR, stubIntersectionObserver } from "@/test/utils";

import { InvestigationView } from "./InvestigationView";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("InvestigationView", () => {
  it("shows the trace id, so the run can be looked up in the trace backend", async () => {
    mockApi({ "/api/investigations/inv-0007": [200, investigation()] });
    renderWithSWR(<InvestigationView investigationId="inv-0007" />);
    expect(await screen.findByText(TRACE_ID)).toBeInTheDocument();
    expect(screen.getByText("Trace")).toBeInTheDocument();
  });

  it("leaves the trace line out when the run has no trace id", async () => {
    mockApi({ "/api/investigations/inv-0007": [200, investigation({ trace_id: null })] });
    renderWithSWR(<InvestigationView investigationId="inv-0007" />);
    expect(await screen.findByText("inv-0007")).toBeInTheDocument();
    expect(screen.queryByText("Trace")).not.toBeInTheDocument();
  });

  it("points at a held decision while its panel is off screen", async () => {
    const io = stubIntersectionObserver();
    mockApi({ "/api/investigations/inv-0007": [200, withDeployHistory()] });
    renderWithSWR(<InvestigationView investigationId="inv-0007" />);
    const bar = await screen.findByRole("link", {
      name: "Waiting for your decision: Roll orders back from 1.8.4 to 1.8.3?",
    });
    // Not known yet: the bar waits for the observer rather than covering the panel.
    expect(bar).not.toHaveAttribute("data-shown");

    io.report(false);
    expect(bar).toHaveAttribute("data-shown");
    io.report(true);
    expect(bar).not.toHaveAttribute("data-shown");
  });

  it("drops the bar once the decision is made", async () => {
    stubIntersectionObserver();
    mockApi({ "/api/investigations/inv-0007": [200, executed()] });
    renderWithSWR(<InvestigationView investigationId="inv-0007" />);
    expect(await screen.findByRole("heading", { name: "Rollback approved" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /^Waiting for/ })).not.toBeInTheDocument();
  });

  it("lands every link to the decision on the panel's heading", async () => {
    stubIntersectionObserver();
    mockApi({ "/api/investigations/inv-0007": [200, withDeployHistory()] });
    renderWithSWR(<InvestigationView investigationId="inv-0007" />);
    const heading = await screen.findByRole("heading", {
      name: "Roll orders back from 1.8.4 to 1.8.3?",
    });
    expect(heading).toHaveAttribute("id", "decision-title");
    expect(heading).toHaveAttribute("tabindex", "-1");

    const links = [
      screen.getByRole("link", { name: "Needs approval: go to the decision" }),
      screen.getByRole("link", { name: "Review the proposal and decide" }),
      screen.getByRole("link", { name: /^Waiting for your decision/ }),
    ];
    for (const link of links) expect(link).toHaveAttribute("href", "#decision-title");
  });
});
