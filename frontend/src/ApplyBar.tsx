// The grid's bar over its bottom edge: the selection, the accepted turns, and the buttons that apply them.
import { type Ref } from "react";
import { buttonClass, primaryClass } from "./Modal";
import { plural } from "./merge";

interface Props {
  ref?: Ref<HTMLDivElement>;
  shown: boolean;
  select: { disabled: boolean; title: string; run: () => void };
  selected: number;
  hiddenSelected: number;
  // Whether every suspect of the filter is read, so a card not among them is one the filter hides.
  wholeList: boolean;
  onClearSelection: () => void;
  accepted: number;
  selectedAccepted: number;
  onClearAccepted: () => void;
  onApplySelected: () => void;
  onApplyAccepted: () => void;
  // Why no apply can start while a run holds the slot, or null while it is free.
  runBlock: string | null;
}

export default function ApplyBar({ ref, ...props }: Props) {
  const { select, selected, hiddenSelected, accepted, selectedAccepted, runBlock } = props;
  return (
    <div ref={ref} hidden={!props.shown} className="border-t border-line bg-panel px-3 py-2 shadow-2xl" data-testid="accepted-bar">
      <div className="flex flex-wrap items-center justify-end gap-2 text-sm">
        <button type="button" className={buttonClass} disabled={select.disabled} title={select.title} onClick={select.run}>
          Select visible
        </button>
        <span data-testid="selected-count" className="tabular-nums text-muted">
          {selected} selected{hiddenSelected > 0 ? `, ${hiddenSelected} ${props.wholeList ? "hidden by the filter" : "not in the loaded list"}` : ""}
        </span>
        <button type="button" className={buttonClass} disabled={selected === 0} title={selected === 0 ? "No card is selected" : "Clear the selection (Esc)"} onClick={props.onClearSelection}>
          Clear selection
        </button>
        <span data-testid="accepted-count" className="font-semibold tabular-nums sm:ml-auto">
          {plural(accepted, "turn", "turns")} accepted
        </span>
        <button
          type="button"
          className={buttonClass}
          disabled={accepted === 0}
          title={accepted === 0 ? "No turn has been accepted yet" : "Take every accepted turn out of the queue"}
          onClick={props.onClearAccepted}
        >
          Clear
        </button>
        <button
          type="button"
          className={buttonClass}
          disabled={selectedAccepted === 0 || runBlock !== null}
          aria-describedby={runBlock !== null ? "apply-unavailable" : undefined}
          title={
            runBlock ??
            (selectedAccepted === 0
              ? "No selected card has an accepted turn"
              : "Apply the accepted turns on the selected cards in Immich, after a confirmation that says whether dry run applies. Selected cards with no accepted turn are left alone.")
          }
          onClick={props.onApplySelected}
        >
          Apply {selectedAccepted} selected
        </button>
        <button
          type="button"
          className={primaryClass}
          disabled={accepted === 0 || runBlock !== null}
          aria-describedby={runBlock !== null ? "apply-unavailable" : undefined}
          title={
            runBlock ??
            (accepted === 0 ? "No turn has been accepted yet" : "Apply every accepted turn from every filter in Immich, after a confirmation that says whether dry run applies")
          }
          onClick={props.onApplyAccepted}
        >
          Apply {accepted} accepted
        </button>
        {runBlock !== null && (
          <span id="apply-unavailable" className="text-sm text-muted">
            Wait until the run ends.
          </span>
        )}
      </div>
    </div>
  );
}
