"use client";

import { decisionQuestion } from "@/lib/change";
import { useMe } from "@/lib/hooks";
import { DECISION_ANCHOR } from "@/lib/timeline";
import type { InvestigationDetail } from "@/lib/types";

import { GateMark } from "./GateMark";
import styles from "./DecisionBar.module.css";

/**
 * On narrow screens the decision panel comes after the diagnosis and its evidence, a few screens
 * down. While an action is held at the gate and the panel is off screen, this bar stays at the
 * bottom of the viewport, says what is waiting and jumps to the panel's heading. It only
 * navigates: approving stays a deliberate press of the panel's own button.
 */
export function DecisionBar({
  investigation,
  shown,
}: {
  investigation: InvestigationDetail;
  /** False while the panel itself is on screen. */
  shown: boolean;
}) {
  const { data: me } = useMe();
  // The decision panel's rule: a caller without a key is an approver when the API has no keys.
  const mayDecide = (me?.role ?? "approver") === "approver";
  const question = decisionQuestion(investigation);
  if (!question) return null;
  return (
    <a href={`#${DECISION_ANCHOR}`} className={styles.bar} data-shown={shown || undefined}>
      <GateMark className={styles.mark} />
      <span className={styles.text}>
        <span className={styles.label}>
          {mayDecide ? "Waiting for your decision" : "Waiting for a decision"}
          <span className="visually-hidden">:</span>
        </span>{" "}
        <span className={styles.question}>{question}</span>
      </span>
    </a>
  );
}
