import { useRef } from "react";
import { useFocusTrap } from "./hooks";

const browserKeys: [string, string][] = [
  ["Arrows", "Move focus between people"],
  ["Enter", "Add faces: open the workbench with every candidate"],
  ["U", "Tag unknown faces: open it with Unnamed only on"],
  ["/", "Focus the search box"],
  ["?", "Show this help"],
];

const keys: [string, string][] = [
  ["Arrows", "Move focus"],
  ["Space", "Toggle selection"],
  ["Shift + arrows or click", "Select a range"],
  ["A", "Select the focused band"],
  ["X", "Dismiss a candidate for this person for good, or clear a dismissal"],
  ["Enter", "Open the photo viewer"],
  ["Z", "In the viewer, toggle between face and whole photo"],
  ["Left, Right", "In the viewer, step through candidates"],
  ["M", "Merge the selected candidates, after a confirmation"],
  ["Esc", "Close the viewer, this help, or a dialog, else clear the selection, else return to the people browser"],
  ["?", "Show this help"],
];

const faceKeys: [string, string][] = [
  ["Arrows", "Move focus"],
  ["Space", "Toggle selection"],
  ["Shift + arrows or click", "Select a range"],
  ["C", "This is them: confirm the selected or focused faces, or take the answer back"],
  ["M", "Move the selected faces to another person or to no person, after a confirmation"],
  ["Enter", "Open the photo viewer"],
  ["Z", "In the viewer, toggle between face and whole photo"],
  ["Left, Right", "In the viewer, step through faces"],
  ["Esc", "Close the viewer, this help, or a dialog, else clear the selection, else return to the people browser"],
  ["?", "Show this help"],
];

const orientationKeys: [string, string][] = [
  ["Arrows", "Move focus between cards"],
  ["2, 3, 4", "Pick a turn of 90°, 180°, or 270° clockwise"],
  ["1", "Pick the current picture, which says the photo is upright, dropping any acceptance"],
  ["Enter", "Accept the pick: keep the current picture as is, which dismisses the suspect, or queue the picked turn, or un-accept a queued one, or restore a dismissed suspect"],
  ["D", "Keep as is, dismissing the suspect whatever the pick, or restore a dismissed one"],
  ["X", "Can't tell, dismissing a photo with no clear way up, a queued one too, or restore a dismissed one"],
  ["Space", "Toggle the focused card's selection, for Apply N selected"],
  ["Shift + arrows or click", "Select a range of cards. A click on a card's body toggles it, and Shift click selects a range"],
  ["Esc", "Close this help or a dialog, else clear the selection"],
  ["?", "Show this help"],
];

const orientationSingleKeys: [string, string][] = [
  ["2, 3, 4", "Pick a turn of 90°, 180°, or 270° clockwise"],
  ["1", "Pick the current picture, which says the photo is upright, dropping any acceptance"],
  ["Enter", "Accept the pick and go on: keep the photo as is, or queue the picked turn. Un-accept a queued one, or restore a dismissed suspect"],
  ["D", "Already upright: keep as is, dismissing the suspect, or restore a dismissed one. In one turn alone, only while it shows 1"],
  ["X", "Can't tell, dismissing a photo with no clear way up, or restore a dismissed one"],
  ["F", "Switch between the four turns and one turn alone"],
  ["Z", "Toggle between the whole photo and zoomed"],
  ["Arrows", "While zoomed, move the photo"],
  ["B, Left", "Previous photo"],
  ["Right", "Next photo, recording nothing"],
  ["Esc", "Close this help or a dialog"],
  ["?", "Show this help"],
];

const duplicatesKeys: [string, string][] = [
  ["S", "The two photos are the same photo"],
  ["D", "They are different photos"],
  ["K", "Skip the pair"],
  ["B, Left", "Previous pair"],
  ["Right", "Next pair, leaving an unanswered one waiting"],
  ["Z", "Toggle between the whole photos and zoomed"],
  ["Arrows", "While zoomed, move both photos instead"],
  ["?", "Show this help"],
];

function KeyTable({ title, rows }: { title: string; rows: [string, string][] }) {
  return (
    <table className="w-full text-sm" aria-label={title}>
      <tbody>
        {rows.map(([key, action]) => (
          <tr key={key} className="border-t border-line">
            <th scope="row" className="w-56 py-1.5 pr-3 text-left align-top font-medium">
              <kbd className="rounded border border-line bg-surface px-1.5 py-0.5 font-mono text-xs">{key}</kbd>
            </th>
            <td className="py-1.5 text-muted">{action}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

interface Props {
  onClose: () => void;
  // The people browser's keys rather than the workbench's.
  browser?: boolean;
  // The Orientation tab's keys, which win over `browser`.
  orientation?: boolean;
  // With `orientation`, the keys of its one-at-a-time view.
  single?: boolean;
  // The Duplicates page's keys, which win over `browser`.
  duplicates?: boolean;
  // The keys of the workbench's view of a person's own faces.
  faces?: boolean;
}

export default function ShortcutHelp({ onClose, browser = false, orientation = false, single = false, duplicates = false, faces = false }: Props) {
  const [title, rows] = faces
    ? ["This person's faces", faceKeys]
    : duplicates
    ? ["Duplicates", duplicatesKeys]
    : orientation
      ? ["Orientation", single ? orientationSingleKeys : orientationKeys]
      : browser
        ? ["People browser", browserKeys]
        : ["Workbench", keys];
  const dialog = useRef<HTMLDivElement>(null);
  useFocusTrap(dialog);
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-6" onClick={onClose}>
      <div
        ref={dialog}
        role="dialog"
        aria-modal="true"
        aria-labelledby="shortcut-title"
        tabIndex={-1}
        onClick={(event) => event.stopPropagation()}
        className="w-full max-w-lg rounded-lg border border-line bg-panel p-5 shadow-2xl outline-none"
      >
        <div className="mb-3 flex items-center justify-between">
          <h2 id="shortcut-title" className="text-lg font-semibold">
            Keyboard shortcuts
          </h2>
          <button
            type="button"
            onClick={onClose}
            title="Close the shortcut list (Esc)"
            className="rounded bg-raised px-2.5 py-1 text-sm font-medium hover:bg-line focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none"
          >
            Close
          </button>
        </div>
        <KeyTable title={title} rows={rows} />
        {orientation && <p className="mt-3 text-muted">Enter accepts one card, and Accept all proposed turns takes many CLIP turns. Nothing is sent until you apply, and the confirmation shows each preview first.</p>}
        {orientation && (
          <p className="mt-2 text-muted">
            A slightly tilted photo is upright, so keep it as it is. One with no clear way up, such as a floor or the sky, is Can&apos;t tell.
          </p>
        )}
        {orientation && <p className="mt-2 text-muted">D means upright here, and different on the Duplicates page.</p>}
        {browser && !orientation && <p className="mt-3 text-muted">Change person in the workbench header comes back here, to the same place.</p>}
      </div>
    </div>
  );
}
