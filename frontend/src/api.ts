import type { ActiveRun, AssetFaces, DetectionState, DuplicateChoice, DuplicatePair, DuplicateResult, DuplicatesDocument, FixedAsset, FixedPage, FoundBy, GroupingResult, GroupingStatus, JobRequest, PhotoAnalysisState, RotationScanState, Session, StoredTurn, StoreState, Suspect, SuspectQuery, Turn } from "./types";

// Gets past the face crops 0.1 served as immutable, and is never raised again.
// A later crop-rule change raises the server's CROP_RULES_VERSION instead.
export const FACE_CROP_VERSION = 2;

export const faceUrl = (faceId: string, size: 160 | 320): string =>
  `/img/face/${encodeURIComponent(faceId)}?s=${size}&v=${FACE_CROP_VERSION}`;

const imageUrl = (assetId: string, size: "preview" | "fullsize", edited: boolean, key: string | null): string =>
  `/img/asset/${encodeURIComponent(assetId)}?size=${size}${edited ? "&edited=true" : ""}${key === null ? "" : `&${key}`}`;

const previewUrl = (assetId: string, edited: boolean, key: string | null): string => imageUrl(assetId, "preview", edited, key);

type Edit = Pick<AssetFaces, "edited" | "edits_key">;

const sizedAssetUrl = (size: "preview" | "fullsize", assetId: string, edit?: Edit): string =>
  edit?.edited ? imageUrl(assetId, size, true, `e=${encodeURIComponent(edit.edits_key)}`) : imageUrl(assetId, size, false, null);

export const assetUrl = (assetId: string, edit?: Edit): string => sizedAssetUrl("preview", assetId, edit);

export const fullAssetUrl = (assetId: string, edit?: Edit): string => sizedAssetUrl("fullsize", assetId, edit);

// A suspect's edited preview, keyed by its edit fingerprint, so a change to the edits asks for a new URL.
// Immich redraws the edited preview after an edit, so a URL read before that redraw can still hold the old picture.
// An asset with no edits has no edited preview of its own, so it asks for the unedited one.
export const suspectImageUrl = (suspect: Pick<Suspect, "asset_id" | "edits" | "edits_fingerprint">): string =>
  previewUrl(suspect.asset_id, suspect.edits.length > 0, `f=${encodeURIComponent(suspect.edits_fingerprint)}`);

export const EVERY_SUSPECT = { source: null, status: null, faces: "any" } as const;

export function suspectsUrl(query: SuspectQuery, offset: number, limit: number): string {
  const params = new URLSearchParams({ faces: query.faces, limit: String(limit), offset: String(offset) });
  if (query.source !== null) params.set("source", query.source);
  if (query.status !== null) params.set("status", query.status);
  return `/api/orientation/suspects?${params.toString()}`;
}

export interface TurnEntry {
  suspect: Pick<Suspect, "asset_id" | "edits_fingerprint">;
  turn: Turn;
}

// A turn as the accept and apply routes take it, with the edits its card showed.
export const turnItem = ({ suspect, turn }: TurnEntry) => ({ asset_id: suspect.asset_id, turn, edits_fingerprint: suspect.edits_fingerprint });

const TURNS_URL = "/api/orientation/turns";

export const readTurns = (signal?: AbortSignal): Promise<{ turns: StoredTurn[] }> => getJson<{ turns: StoredTurn[] }>(TURNS_URL, signal);

export const acceptTurn = (entry: TurnEntry): Promise<unknown> => postJson<unknown>(TURNS_URL, turnItem(entry));

export const removeTurns = (assetIds: readonly string[]): Promise<unknown> => postJson<unknown>(`${TURNS_URL}/remove`, { asset_ids: assetIds });

export const FIXED_PAGE = 100;

export const fixedImageUrl = (asset: Pick<FixedAsset, "asset_id" | "edited" | "edits_fingerprint">): string =>
  previewUrl(asset.asset_id, asset.edited, `f=${encodeURIComponent(asset.edits_fingerprint)}`);

// A non-2xx answer with the server's own words, since a merge refusal explains itself in `detail`.
export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;
  readonly storeState: StoreState | null;
  constructor(status: number, detail: string, storeState: StoreState | null = null) {
    super(detail);
    this.status = status;
    this.detail = detail;
    this.storeState = storeState;
  }
}

const storeStateOf = (body: unknown): StoreState | null => {
  const detail = typeof body === "object" && body !== null && "detail" in body ? (body as { detail: unknown }).detail : null;
  return typeof detail === "object" && detail !== null && "state" in detail && typeof (detail as { state: unknown }).state === "string" ? (detail as { state: StoreState }).state : null;
};

// FastAPI answers a string, a list of validation items, or the store's {state, error} object.
export function detailText(body: unknown, status: number): string {
  const detail = typeof body === "object" && body !== null && "detail" in body ? (body as { detail: unknown }).detail : null;
  if (typeof detail === "string" && detail !== "") return detail;
  if (Array.isArray(detail)) {
    const messages = detail.map((item) => (typeof item === "object" && item !== null && "msg" in item ? String((item as { msg: unknown }).msg) : String(item)));
    if (messages.length > 0) return messages.join("; ");
  }
  if (typeof detail === "object" && detail !== null && "error" in detail && typeof (detail as { error: unknown }).error === "string") {
    return (detail as { error: string }).error;
  }
  return `The server answered HTTP ${status}`;
}

const signedOutHandlers = new Set<() => void>();

export function onSignedOut(handler: () => void): () => void {
  signedOutHandlers.add(handler);
  return () => {
    signedOutHandlers.delete(handler);
  };
}

// The app puts this on every response, so a reply without it comes from a proxy in front of it.
export const APP_HEADER = "ImmichMerge-Answer";

// A reply that did not come from the app, so it says nothing of what the app stored.
export class ProxyError extends Error {
  constructor(readonly status: number) {
    super(`Something between this page and the tool answered HTTP ${status}`);
  }
}

// A JSON answer, or an ApiError carrying the server's own words for a non-2xx one.
async function readAnswer<T>(response: Response): Promise<T> {
  // A proxy's own page, such as its sign-in, can come with a 200 and as JSON.
  if (!response.headers.has(APP_HEADER)) throw new ProxyError(response.status);
  if (response.ok) return (await response.json()) as T;
  if (response.status === 401) signedOutHandlers.forEach((handler) => handler());
  const text = await response.text();
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    parsed = null;
  }
  throw new ApiError(response.status, detailText(parsed, response.status), storeStateOf(parsed));
}

// The server's decision record says who sent each decision, and takes a request without this for a script's.
const SEND_HEADERS = { "Content-Type": "application/json", "ImmichMerge-Client": "page" };

async function sendJson<T>(method: "POST" | "PUT", url: string, body: unknown, signal?: AbortSignal): Promise<T> {
  return readAnswer<T>(await fetch(url, { method, headers: SEND_HEADERS, body: JSON.stringify(body), signal }));
}

export const postJson = <T>(url: string, body: unknown, signal?: AbortSignal): Promise<T> => sendJson<T>("POST", url, body, signal);

export const putJson = <T>(url: string, body: unknown, signal?: AbortSignal): Promise<T> => sendJson<T>("PUT", url, body, signal);

export interface DismissalPair {
  anchor_id: string;
  kind: "person" | "face";
  id: string;
}

export const dismissCandidate = (pair: DismissalPair, foundBy: FoundBy, signal?: AbortSignal): Promise<DismissalPair> =>
  postJson<DismissalPair>("/api/dismissals", { ...pair, found_by: foundBy }, signal);

export const restoreCandidate = (pair: DismissalPair, signal?: AbortSignal): Promise<unknown> => postJson<unknown>("/api/dismissals/clear", pair, signal);

export const clearDismissals = (anchorId: string, signal?: AbortSignal): Promise<{ cleared: number }> =>
  postJson<{ cleared: number }>("/api/dismissals/clear-all", { anchor_id: anchorId }, signal);

// The flags route's answer: `added` is false for an asset already queued, which the flag returns to pending.
export interface FlagAnswer {
  asset_id: string;
  added: boolean;
}

// Queues a photo as sideways.
// An asset the owner-scoped read rejects answers 422 with the reasons, as an ApiError.
export const flagSideways = (assetId: string, signal?: AbortSignal): Promise<FlagAnswer> =>
  postJson<FlagAnswer>("/api/orientation/flags", { asset_id: assetId }, signal);

export const getJson = async <T>(url: string, signal?: AbortSignal): Promise<T> => readAnswer<T>(await fetch(url, { signal }));

const SESSION_URL = "/api/session";

export const readSession = (signal?: AbortSignal): Promise<Session> => getJson<Session>(SESSION_URL, signal);

export const signIn = (email: string, password: string): Promise<Session> => postJson<Session>(SESSION_URL, { email, password });

export const endSession = (): Promise<Session> => postJson<Session>(`${SESSION_URL}/end`, {});

export const grantKeyPermissions = (email: string, password: string, permissions: string[]): Promise<{ permissions: string[] }> =>
  postJson<{ permissions: string[] }>("/api/key/permissions", { email, password, permissions });

export const isNotFound = (error: unknown): boolean => error instanceof ApiError && error.status === 404;

export const readCurrentRun = (signal?: AbortSignal): Promise<ActiveRun | null> =>
  getJson<ActiveRun>("/api/merge/current", signal).catch((error: unknown) => {
    if (isNotFound(error)) return null;
    throw error;
  });

export function isAbort(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}

export function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

// The app's reply is shown in its own words, which need not mean that nothing was stored.
// An abort is the user's own.
export const isLostAnswer = (error: unknown): boolean => !(error instanceof ApiError) && !isAbort(error);

function lostReason(error: unknown): string {
  if (error instanceof ProxyError) return `something between this page and the tool answered HTTP ${error.status}`;
  return error instanceof SyntaxError ? "its answer could not be read" : "the server did not answer";
}

export const notKnown = (question: string, error: unknown, lead = "Not known"): string => `${lead} ${question}: ${lostReason(error)}.`;

// Puts what failed before a failure's text, but not before a lost answer's, which the lead would deny.
export const afterLead = (lead: string, text: string, lost: boolean): string => (lost ? text : `${lead}: ${text}`);

export const failureText = (error: unknown, question: string, refused: string = messageOf(error), lead?: string): string =>
  isLostAnswer(error) ? notKnown(question, error, lead) : refused;

export function immichLink(base: string | null, path: string): string | null {
  if (base === null || base === "") return null;
  return `${base.replace(/\/+$/, "")}${path}`;
}

export const readFixed = (offset: number, signal?: AbortSignal): Promise<FixedPage> => getJson<FixedPage>(`/api/orientation/fixed?limit=${FIXED_PAGE}&offset=${offset}`, signal);

export const requestFaceDetection = (assetIds: readonly string[], signal?: AbortSignal): Promise<JobRequest[]> =>
  postJson<JobRequest[]>("/api/orientation/refresh-faces", { asset_ids: assetIds }, signal);

export const readDetection = (signal?: AbortSignal): Promise<DetectionState> => getJson<DetectionState>("/api/orientation/detection", signal);

const GROUPS_URL = "/api/groups";

export const readGroupingStatus = (signal?: AbortSignal): Promise<GroupingStatus> => getJson<GroupingStatus>(`${GROUPS_URL}/status`, signal);

export const startGrouping = (cap: number, signal?: AbortSignal): Promise<GroupingStatus> => postJson<GroupingStatus>(GROUPS_URL, { cap }, signal);

export const stopGrouping = (signal?: AbortSignal): Promise<GroupingStatus> => postJson<GroupingStatus>(`${GROUPS_URL}/stop`, {}, signal);

// The finished result for a cap, which answers 404 once the library has changed since the job.
export const readGroups = (cap: number, signal?: AbortSignal): Promise<GroupingResult> => getJson<GroupingResult>(`${GROUPS_URL}?cap=${encodeURIComponent(String(cap))}`, signal);

const ROTATION_URL = "/api/orientation/rotation";

export const readRotationScan = (signal?: AbortSignal): Promise<RotationScanState> => getJson<RotationScanState>(ROTATION_URL, signal);

export const startRotationScan = (signal?: AbortSignal): Promise<RotationScanState> => postJson<RotationScanState>(ROTATION_URL, {}, signal);

export const stopRotationScan = (signal?: AbortSignal, run?: string): Promise<RotationScanState> => postJson<RotationScanState>(`${ROTATION_URL}/stop`, { run }, signal);

const ANALYSIS_URL = "/api/analysis";

export const readAnalysis = (signal?: AbortSignal): Promise<PhotoAnalysisState> => getJson<PhotoAnalysisState>(ANALYSIS_URL, signal);

export const startAnalysis = (signal?: AbortSignal): Promise<PhotoAnalysisState> => postJson<PhotoAnalysisState>(ANALYSIS_URL, {}, signal);

export const stopAnalysis = (signal?: AbortSignal, run?: string): Promise<PhotoAnalysisState> => postJson<PhotoAnalysisState>(`${ANALYSIS_URL}/stop`, { run }, signal);

const DUPLICATES_URL = "/api/duplicates";
export const DUPLICATES_EXPORT_URL = `${DUPLICATES_URL}/export`;

export const readDuplicates = (signal?: AbortSignal): Promise<DuplicatesDocument> => getJson<DuplicatesDocument>(DUPLICATES_URL, signal);

export const findDuplicates = (signal?: AbortSignal): Promise<DuplicatesDocument> => postJson<DuplicatesDocument>(`${DUPLICATES_URL}/find`, {}, signal);

export const stopDuplicates = (signal?: AbortSignal, run?: string): Promise<DuplicatesDocument> => postJson<DuplicatesDocument>(`${DUPLICATES_URL}/stop`, { run }, signal);

export const readDuplicateQueue = (limit: number, signal?: AbortSignal): Promise<{ pairs: DuplicatePair[] }> =>
  getJson<{ pairs: DuplicatePair[] }>(`${DUPLICATES_URL}/queue?limit=${limit}`, signal);

// Names this load of the page, within which the server keeps the answers in the order of their presses.
// `randomUUID` is missing over plain HTTP.
const PAGE_ID = crypto.getRandomValues(new Uint32Array(4)).join("-");

// Fails with an ApiError only where the app itself refused the answer, which then stored nothing.
export const answerDuplicate = (pair: DuplicatePair, answer: DuplicateChoice, press: number, signal?: AbortSignal): Promise<DuplicateResult> =>
  postJson<DuplicateResult>(`${DUPLICATES_URL}/answers`, { first: pair.first, second: pair.second, answer, page: PAGE_ID, press }, signal);
