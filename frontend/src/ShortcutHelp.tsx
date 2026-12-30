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
  ["D", "Keep as is, dismissing the suspect, or restore a dismissed one. With a turn picked or accepted, D records nothing"],
  ["X", "Can't tell, dismissing a photo with no clear way up, a queued one too, or restore a dismissed one"],
  ["Space", "Toggle the focused card's selection, for Apply N selected"],
  ["Shift + arrows or click", "Select a range of cards. A click on a card's body toggles it, and Shift click selects a range"],
  ["Esc", "Close this help or a dialog, else clear the selection"],
  ["?", "Show this help"],
];

const orientationSingleKeys: [string, string][] = [
  ["2, 3, 4", "Pick a turn of 90°, 180°, or 270° clockwise"],
  ["1", "Pick the current picture, which says the photo is upright, dropping any acceptance"],
  ["Enter", "Accept the pick and go on: keep the photo as is, or queue the picked turn. Un-accept a queued one. On a dismissed suspect, record a new pick, or with none restore it"],
  ["D", "1 is already upright: keep as is, dismissing the suspect. With a turn picked or accepted, D records nothing. In one turn alone, only while it shows 1"],
  ["X", "Can't tell, dismissing a photo with no clear way up. D and X also replace a dismissed photo's answer"],
  ["F", "Switch between the four turns and one turn alone"],
  ["Z", "Toggle between the whole photo and zoomed"],
  ["Arrows", "While zoomed, move the photo"],
  ["B, Left", "Previous photo"],
  ["Right", "Next photo. A picked picture not yet accepted is recorded first, as Enter does"],
  ["Double click", "On a picture, pick it and go on, as Next photo does. A double tap does the same"],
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
  ["Esc", "Return to the grid, where the pair was opened from a card"],
  ["?", "Show this help"],
];

const duplicatesGridKeys: [string, string][] = [
  ["Arrows", "Move focus between cards"],
  ["S", "The focused card's two photos are the same photo, and the focus goes to the next unanswered card"],
  ["D", "They are different photos, and the focus goes on"],
  ["K", "Skip the pair, and the focus goes on"],
  ["Z", "Open the focused card's pair in One at a time"],
  ["?", "Show this help"],
];

const howToAnswer: [string, string][] = [
  ["Same", "One press of the shutter, whatever was done to the file later. That covers a change of color, brightness, or contrast, a filter, black and white, a crop, a resize, and a turn."],
  ["Different", "Two presses of the shutter, however alike the photos look. Burst shots and exposure brackets are the usual cases."],
  ["To tell them apart", "Zoom and compare small details, such as hands, eyes, hair, leaves, water, and people in the background. If all of them line up, it is the same shot. If one moved, or the angle shifted, it is not."],
  ["Skip", "When you cannot tell. A still scene may show no movement between two shots, and a wrong answer does more harm than a skip."],
];

function KeyTable({ title, rows, keyColumn }: { title: string; rows: [string, string][]; keyColumn: string }) {
  return (
    <table className="w-full text-sm" aria-label={title}>
      <tbody>
        {rows.map(([key, action]) => (
          <tr key={key} className="border-t border-line">
            <th scope="row" className={`${keyColumn} py-1.5 pr-3 text-left align-top font-medium`}>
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
  // With `duplicates`, the keys of its grid.
  grid?: boolean;
  // The keys of the workbench's view of a person's own faces.
  faces?: boolean;
}

export default function ShortcutHelp({ onClose, browser = false, orientation = false, single = false, duplicates = false, grid = false, faces = false }: Props) {
  const [title, rows] = faces
    ? ["This person's faces", faceKeys]
    : duplicates
    ? ["Duplicates", grid ? duplicatesGridKeys : duplicatesKeys]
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
        className="max-h-full w-full max-w-lg overflow-y-auto rounded-lg border border-line bg-panel p-5 shadow-2xl outline-none"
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
        <KeyTable title={title} rows={rows} keyColumn={duplicates ? "w-24 sm:w-56" : "w-56"} />
        {duplicates && (
          <>
            <h3 className="mt-4 font-semibold">How to answer</h3>
            <dl className="mt-1 space-y-2 text-sm">
              {howToAnswer.map(([term, meaning]) => (
                <div key={term}>
                  <dt className="font-medium">{term}</dt>
                  <dd className="text-muted">{meaning}</dd>
                </div>
              ))}
            </dl>
          </>
        )}
        {orientation && <p className="mt-3 text-muted">Enter accepts one card, and Accept all proposed turns takes many CLIP turns. Nothing is sent until you apply, and the confirmation shows each preview first.</p>}
        {orientation && (
          <>
            <h3 className="mt-4 font-semibold">How to answer</h3>
            <p className="mt-1 text-sm text-muted">
              A slightly tilted photo is upright, so keep it as it is. One with no clear way up, such as a floor or the sky, is Can&apos;t tell.
            </p>
            <p className="mt-2 text-sm text-muted">D means upright here, and different on the Duplicates page.</p>
          </>
        )}
        {browser && !orientation && <p className="mt-3 text-muted">Change person in the workbench header comes back here, to the same place.</p>}
      </div>
    </div>
  );
}
