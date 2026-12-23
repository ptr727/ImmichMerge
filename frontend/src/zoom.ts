export const MAX_SCALE = 12;

export interface View {
  scale: number;
  x: number;
  y: number;
}

export const FIT: View = { scale: 1, x: 0.5, y: 0.5 };

export interface Box {
  width: number;
  height: number;
}

export interface Point {
  x: number;
  y: number;
}

const between = (value: number, low: number, high: number) => Math.min(high, Math.max(low, value));

export function clampView({ scale, x, y }: View): View {
  const held = between(scale, 1, MAX_SCALE);
  const edge = 0.5 / held;
  return { scale: held, x: between(x, edge, 1 - edge), y: between(y, edge, 1 - edge) };
}

export function clampToFrame(view: View, frame: Box, shown: Box): View {
  const scale = between(view.scale, 1, MAX_SCALE);
  const axis = (middle: number, space: number, length: number) => {
    const scaled = length * scale;
    if (scaled <= space) return 0.5;
    const edge = space / 2 / scaled;
    return between(middle, edge, 1 - edge);
  };
  return { scale, x: axis(view.x, frame.width, shown.width), y: axis(view.y, frame.height, shown.height) };
}

export function zoomAt(view: View, frame: Box, shown: Box, pointer: Point, factor: number): View {
  if (shown.width <= 0 || shown.height <= 0) return view;
  const scale = between(view.scale * factor, 1, MAX_SCALE);
  const dx = pointer.x - frame.width / 2;
  const dy = pointer.y - frame.height / 2;
  const u = view.x + dx / (shown.width * view.scale);
  const v = view.y + dy / (shown.height * view.scale);
  return clampView({ scale, x: u - dx / (shown.width * scale), y: v - dy / (shown.height * scale) });
}

export function panBy(view: View, shown: Box, dx: number, dy: number): View {
  if (shown.width <= 0 || shown.height <= 0) return view;
  return clampView({ ...view, x: view.x - dx / (shown.width * view.scale), y: view.y - dy / (shown.height * view.scale) });
}

export function placement(view: View, frame: Box, shown: Box): { left: number; top: number; width: number; height: number } {
  const width = shown.width * view.scale;
  const height = shown.height * view.scale;
  return { left: frame.width / 2 - view.x * width, top: frame.height / 2 - view.y * height, width, height };
}
