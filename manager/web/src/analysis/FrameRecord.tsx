import { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { api, json } from "../api";
import { useLoad } from "../hooks";
import { ErrorBox } from "../components/ui";
import { KEYPOINT_NAMES } from "../components/ImageOverlay";
import { LibraryVideo } from "../library/videos";
import { download } from "../live/keypointData";
import { saveAdjustment } from "../live/adjustments";

/** One table's rows for the frame, as the server read them (see app/media/frame_record.py). */
type Section = { database: string; table: string; holds: string; query: string; rows: Record<string, unknown>[]; key: string[] };
type Record_ = {
  video: LibraryVideo; seconds: number; index: number | null; run: string | null; picture_url: string | null;
  databases: { main: string; media: string }; sections: Section[];
};

const TIME_COLUMNS = new Set(["created", "updated", "saved"]); // seconds since 1970
const ORDER_KEY = "frameRecord.order", COLLAPSED_KEY = "frameRecord.collapsed"; // this browser's layout

/** What can be edited in a row: a column → how to save its new text; the keypoints → how to save them.
 * Each goes through the app's own endpoint (a renamed video keeps its keypoints, corrected
 * keypoints update the analysis). Ids, times and computed values are not editable. */
type Editors = { fields: Record<string, (value: string) => Promise<unknown>>; keypoints?: (points: number[][]) => Promise<unknown> };
const NO_EDIT: Editors = { fields: {} };

function editorsFor(section: Section, row: Record<string, unknown>, record: Record_): Editors {
  switch (section.table) {
    case "videos":
      return { fields: {
        name: (value) => api(`/api/videos/${row.id}`, json("PATCH", { name: value })),
        ...("notes" in row ? { notes: (value: string) => api(`/api/videos/${row.id}`, json("PATCH", { notes: value })) } : {}),
      } };
    case "video_notes":
      return { fields: { text: (value) => api(`/api/videos/${row.video_id}/notes`, json("PUT", { source_time: row.source_time, text: value })) } };
    case "snapshots":
      return { fields: { notes: (value) => api(`/api/snapshots/${row.id}`, json("PATCH", { notes: value })) } };
    case "live_sessions":
      return { fields: { title: (value) => api(`/api/live/sessions/${row.id}`, json("PATCH", { title: value })) } };
    case "frames": { // a correction of the frame (its own keypoints from now on, YOLO's kept beside)
      const analysis = record.sections.find((other) => other.table === "analysis")?.rows[0];
      const image = analysis?.width ? { width: Number(analysis.width), height: Number(analysis.height) } : null;
      return { fields: {}, keypoints: (points) => saveAdjustment(record.video.media_key, Number(row.source_time), points, image) };
    }
    default:
      return NO_EDIT;
  }
}

/** Raw editing: every column of a stored table but its key, written as given (PATCH /api/database/rows).
 * The text typed becomes the column's kind of value: a number, JSON for lists and objects, NULL when emptied. */
function rawEditors(section: Section, row: Record<string, unknown>): Editors {
  if (section.database !== "manager.sqlite3" || !section.key.length) return NO_EDIT;
  const key = Object.fromEntries(section.key.map((column) => [column, row[column]]));
  const fields: Editors["fields"] = {};
  for (const [column, original] of Object.entries(row)) {
    if (section.key.includes(column)) continue;
    fields[column] = (text: string) => {
      let value: unknown = text;
      if (text.trim() === "" && original !== "") value = null;
      else if (typeof original === "number") { value = Number(text); if (Number.isNaN(value)) throw new Error(`${column} takes a number`); }
      else if (original !== null && typeof original === "object") value = JSON.parse(text);
      return api("/api/database/rows", json("PATCH", { table: section.table, key, column, value }));
    };
  }
  return { fields };
}

const readStored = <T,>(key: string, fallback: T): T => {
  try { const value = localStorage.getItem(key); return value ? (JSON.parse(value) as T) : fallback; } catch { return fallback; }
};
const store = (key: string, value: unknown) => { try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* private window: not kept */ } };

/** A value that can be edited: ✎ opens a field; Enter (Ctrl+Enter in a text box) saves, Esc cancels. */
function EditableText({ value, save, multiline, display }: { value: string; save: (value: string) => Promise<unknown>; multiline?: boolean; display?: React.ReactNode }) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(value);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const commit = async () => {
    if (draft === value) { setEditing(false); return; }
    setBusy(true); setError(null);
    try { await save(draft); setEditing(false); } catch (failure) { setError(failure instanceof Error ? failure.message : String(failure)); }
    setBusy(false);
  };
  if (!editing) {
    return (
      <span className="db-editable">
        {display ?? <span className="db-text">{value || <span className="muted">(empty)</span>}</span>}
        <button className="db-edit" onClick={() => { setDraft(value); setEditing(true); }} title="Edit this value" aria-label="Edit">✎</button>
      </span>
    );
  }
  const keys = (event: React.KeyboardEvent) => {
    event.stopPropagation(); // Esc closes the field, not the record; arrows move the caret, not the frame
    if (event.key === "Escape") setEditing(false);
    if (event.key === "Enter" && (!multiline || event.ctrlKey || event.metaKey)) { event.preventDefault(); void commit(); }
  };
  return (
    <span className="db-editing">
      {multiline
        ? <textarea autoFocus rows={3} value={draft} onChange={(event) => setDraft(event.target.value)} onKeyDown={keys} disabled={busy} />
        : <input autoFocus value={draft} onChange={(event) => setDraft(event.target.value)} onKeyDown={keys} disabled={busy} />}
      <button className="small success" onClick={() => void commit()} disabled={busy}>{busy ? "Saving…" : "Save"}</button>
      <button className="small ghost" onClick={() => setEditing(false)} disabled={busy}>Cancel</button>
      {error && <span className="small" style={{ color: "var(--danger, #ff6b6b)" }}>{error}</span>}
    </span>
  );
}
const MAX_DEPTH = 4;

const isKeypoints = (value: unknown): value is number[][] =>
  Array.isArray(value) && value.length === KEYPOINT_NAMES.length
  && value.every((point) => Array.isArray(point) && point.length >= 3 && point.every((part) => typeof part === "number"));
const isPlain = (value: unknown) => value === null || ["string", "number", "boolean"].includes(typeof value);

/** The 17 keypoints of a column: name, x, y, confidence (the ones YOLO hardly sees dimmed).
 * ``save``: they can be corrected here (saved as a keypoint adjustment of this frame). */
function KeypointsTable({ points, save }: { points: number[][]; save?: (points: number[][]) => Promise<unknown> }) {
  const [draft, setDraft] = useState<number[][] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const shown = draft ?? points;
  const change = (index: number, part: number, value: string) =>
    setDraft(shown.map((point, other) => (other === index ? point.map((v, p) => (p === part ? Number(value) : v)) : point)));
  const commit = async () => {
    if (!draft || !save) return;
    setBusy(true); setError(null);
    try { await save(draft); setDraft(null); } catch (failure) { setError(failure instanceof Error ? failure.message : String(failure)); }
    setBusy(false);
  };
  return (
    <div>
      {save && (
        <div className="row" style={{ gap: 6, marginBottom: 4 }}>
          {draft
            ? <><button className="small success" onClick={() => void commit()} disabled={busy}>{busy ? "Saving…" : "Save the keypoints"}</button>
              <button className="small ghost" onClick={() => setDraft(null)} disabled={busy}>Cancel</button>
              <span className="small muted">saved as a correction of this frame: the analysis and the track follow</span></>
            : <button className="small ghost" onClick={() => setDraft(points.map((point) => [...point]))} title="Correct x, y or confidence">✎ Edit the keypoints</button>}
          {error && <span className="small" style={{ color: "var(--danger, #ff6b6b)" }}>{error}</span>}
        </div>
      )}
      <table className="db-keypoints">
        <thead><tr><th>#</th><th>keypoint</th><th>x</th><th>y</th><th>confidence</th></tr></thead>
        <tbody>
          {shown.map(([x, y, confidence], index) => (
            <tr key={index} className={confidence < 0.5 ? "low" : ""}>
              <td>{index}</td><td>{KEYPOINT_NAMES[index]}</td>
              {draft ? [x, y, confidence].map((value, part) => (
                <td key={part}><input className="db-number" type="number" step={part === 2 ? 0.01 : 0.5} min={part === 2 ? 0 : undefined} max={part === 2 ? 1 : undefined}
                  value={value} onChange={(event) => change(index, part, event.target.value)} onKeyDown={(event) => event.stopPropagation()} aria-label={`${KEYPOINT_NAMES[index]} ${["x", "y", "confidence"][part]}`} /></td>
              )) : <><td>{x.toFixed(1)}</td><td>{y.toFixed(1)}</td><td>{confidence.toFixed(3)}</td></>}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** A stored value, readable: dates for timestamps, keypoints as a table, nested data unfolded. */
function Value({ name, value, depth, editors = NO_EDIT }: { name: string; value: unknown; depth: number; editors?: Editors }) {
  const edit = depth === 0 ? editors.fields[name] : undefined;
  if (edit && value !== null && typeof value === "object" && !isKeypoints(value)) { // JSON: shown unfolded, edited as text
    return <EditableText value={JSON.stringify(value, null, 2)} save={edit} multiline display={<Value name={name} value={value} depth={depth + 1} />} />;
  }
  if (edit && !isKeypoints(value)) {
    const display = value === null || value === undefined ? <span className="muted">NULL</span>
      : typeof value === "number" || typeof value === "boolean" ? <Value name={name} value={value} depth={depth + 1} /> : undefined;
    return <EditableText value={value == null ? "" : String(value)} save={edit} multiline={name === "text" || name === "notes"} display={display} />;
  }
  if (value === null || value === undefined) return <span className="muted">NULL</span>;
  if (typeof value === "boolean") return <span className="mono">{String(value)}</span>;
  if (typeof value === "number") {
    if (TIME_COLUMNS.has(name) && value > 1e9) {
      return <span className="mono">{value} <span className="muted">· {new Date(value * 1000).toLocaleString()}</span></span>;
    }
    return <span className="mono">{Number.isInteger(value) ? value : Number(value.toFixed(4))}</span>;
  }
  if (typeof value === "string") return <span className="db-text">{value || <span className="muted">(empty)</span>}</span>;
  if (isKeypoints(value)) return <KeypointsTable points={value} save={depth === 0 && name === "keypoints" ? editors.keypoints : undefined} />;
  if (Array.isArray(value) && value.every(isPlain)) {
    return value.length ? <span className="mono">[{value.map((item) => JSON.stringify(item)).join(", ")}]</span> : <span className="muted">[ ]</span>;
  }
  if (depth >= MAX_DEPTH) return <pre className="log db-json">{JSON.stringify(value, null, 2)}</pre>;
  if (Array.isArray(value)) {
    return (
      <div className="db-list">
        {value.map((item, index) => (
          <div key={index}><span className="small muted mono">[{index}]</span>{isPlain(item) ? <Value name="" value={item} depth={depth + 1} /> : <Fields record={item as Record<string, unknown>} depth={depth + 1} />}</div>
        ))}
      </div>
    );
  }
  return <Fields record={value as Record<string, unknown>} depth={depth + 1} />;
}

/** A row (or a nested object): column → value. */
function Fields({ record, depth = 0, editors }: { record: Record<string, unknown>; depth?: number; editors?: Editors }) {
  return (
    <table className={`db-fields ${depth ? "nested" : ""}`}>
      <tbody>
        {Object.entries(record).map(([name, value]) => (
          <tr key={name}><th className="mono">{name}</th><td><Value name={name} value={value} depth={depth} editors={editors} /></td></tr>
        ))}
      </tbody>
    </table>
  );
}

/** Several rows of plain values (no nested data): one line per row, one column per field. */
function RowsGrid({ rows, editorsOf }: { rows: Record<string, unknown>[]; editorsOf: (row: Record<string, unknown>) => Editors }) {
  const columns = Object.keys(rows[0]);
  return (
    <div className="db-grid-wrap">
      <table className="db-grid">
        <thead><tr>{columns.map((column) => <th key={column} className="mono">{column}</th>)}</tr></thead>
        <tbody>
          {rows.map((row, number) => (
            <tr key={number}>{columns.map((column) => {
              const editors = editorsOf(row);
              return <td key={column}>{editors.fields[column] ? <Value name={column} value={row[column]} depth={0} editors={editors} /> : <Value name={column} value={row[column]} depth={MAX_DEPTH} />}</td>;
            })}</tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
const flatRows = (rows: Record<string, unknown>[]) => rows.length > 1 && rows.every((row) => Object.values(row).every(isPlain));

const sectionId = (key: string) => `db-section-${key.replace(/[^a-z0-9_]/gi, "-")}`;

/** Everything the databases hold about one analysed frame, table by table: the video's row,
 * the analysis, the picture, the keypoints (as tracked and as corrected), the notes, the
 * caption track (its tags), the snapshots, the live session, the sound, the related videos,
 * and the limbs' movement computed at the frame. */
export function FrameRecord({ videoId, seconds, onPrevious, onNext, onClose, onSaved }: {
  videoId: string;
  seconds: number;
  onPrevious: (() => void) | null;
  onNext: (() => void) | null;
  onClose: () => void;
  onSaved?: () => void; // a value was edited: the page behind reloads what it shows
}) {
  const url = `/api/videos/${videoId}/frame-record?t=${seconds.toFixed(3)}`;
  const { data: record, error, reload } = useLoad(() => api<Record_>(url), [url]);
  const [raw, setRaw] = useState(false); // raw editing: every stored value (off each time the record opens)
  const [pictureVersion, setPictureVersion] = useState(0); // a replaced picture: its URL changes, the browser fetches it again
  // an edit is saved, then the record (and the page behind) are read again
  const editorsOf = (section: Section) => (row: Record<string, unknown>): Editors => {
    const safe = record ? editorsFor(section, row, record) : NO_EDIT;
    const editors: Editors = raw ? { fields: { ...rawEditors(section, row).fields, ...safe.fields }, keypoints: safe.keypoints } : safe;
    const after = <T,>(save: (value: T) => Promise<unknown>) => async (value: T) => { await save(value); await reload(); onSaved?.(); };
    return {
      fields: Object.fromEntries(Object.entries(editors.fields).map(([name, save]) => [name, after(save)])),
      keypoints: editors.keypoints && after(editors.keypoints),
    };
  };
  const replacePicture = async (row: Record<string, unknown>, file: File) => {
    const query = new URLSearchParams({ video_id: String(row.video_id), kind: String(row.kind), frame: String(row.frame) });
    await api(`/api/database/pictures?${query}`, { method: "PUT", body: file, headers: { "Content-Type": "image/jpeg" } });
    setPictureVersion(Date.now());
    await reload(); onSaved?.();
  };
  const addNote = async (text: string) => {
    if (!record) return;
    await api(`/api/videos/${record.video.id}/notes`, json("PUT", { source_time: record.seconds, text }));
    await reload(); onSaved?.();
  };

  // the panels: in the order chosen (dragged, or ↑ ↓), some collapsed; kept in this browser
  const [order, setOrder] = useState<string[]>(() => readStored(ORDER_KEY, []));
  const [collapsed, setCollapsed] = useState<string[]>(() => readStored(COLLAPSED_KEY, []));
  const [dragging, setDragging] = useState<string | null>(null);
  const panels = useMemo(() => {
    const seen: Record<string, number> = {};
    const keyed = (record?.sections ?? []).map((section, position) => {
      seen[section.table] = (seen[section.table] ?? 0) + 1;
      return { key: `${section.table}#${seen[section.table]}`, section, position };
    });
    const rank = (key: string, position: number) => { const at = order.indexOf(key); return at < 0 ? 1000 + position : at; };
    return keyed.sort((a, b) => rank(a.key, a.position) - rank(b.key, b.position));
  }, [record, order]);
  const saveOrder = (next: string[]) => { setOrder(next); store(ORDER_KEY, next); };
  const moveBefore = (moved: string, target: string) => {
    if (moved === target) return;
    const keys = panels.map((panel) => panel.key).filter((key) => key !== moved);
    keys.splice(keys.indexOf(target), 0, moved);
    saveOrder(keys);
  };
  const shift = (key: string, by: number) => {
    const keys = panels.map((panel) => panel.key);
    const from = keys.indexOf(key), to = from + by;
    if (to < 0 || to >= keys.length) return;
    [keys[from], keys[to]] = [keys[to], keys[from]];
    saveOrder(keys);
  };
  const toggle = (key: string) => {
    const next = collapsed.includes(key) ? collapsed.filter((other) => other !== key) : [...collapsed, key];
    setCollapsed(next); store(COLLAPSED_KEY, next);
  };
  const dragProps = (key: string) => ({
    onDragOver: (event: React.DragEvent) => { if (dragging) event.preventDefault(); },
    onDrop: (event: React.DragEvent) => { event.preventDefault(); if (dragging) moveBefore(dragging, key); setDragging(null); },
  });
  const loading = !record || Math.abs(record.seconds - seconds) > 0.0005; // the previous frame's, until this one's comes
  const body = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const keys = (event: KeyboardEvent) => { if (event.key === "Escape") onClose(); };
    window.addEventListener("keydown", keys);
    return () => window.removeEventListener("keydown", keys);
  }, [onClose]);
  const goTo = (key: string) => body.current?.querySelector(`#${sectionId(key)}`)?.scrollIntoView({ behavior: "smooth", block: "start" });

  return createPortal(
    <div className="modal-backdrop" onClick={onClose}>
      <div className="glass modal frame-record" onClick={(event) => event.stopPropagation()} role="dialog" aria-label="Frame record">
        <div className="row spread frame-record-head">
          <div>
            <h3 style={{ margin: 0 }}>🗄 Frame record</h3>
            <span className="small muted">
              {record ? <><b>{record.video.name}</b> · {record.seconds.toFixed(3)} s · frame {record.index ?? "—"} of run {record.run ?? "—"}</> : "Reading the databases…"}
            </span>
          </div>
          <div className="row" style={{ gap: 6 }}>
            <button className="small ghost" disabled={!onPrevious} onClick={() => onPrevious?.()} title="Previous frame (←)">◀</button>
            <button className="small ghost" disabled={!onNext} onClick={() => onNext?.()} title="Next frame (→)">▶</button>
            <label className={`small db-raw-switch ${raw ? "on" : ""}`} title="Edit every stored value as it is (no app rule applied); the keys that link the tables stay locked">
              <input type="checkbox" checked={raw} onChange={(event) => setRaw(event.target.checked)} /> 🔓 Raw editing
            </label>
            {record && <button className="small ghost" onClick={() => download(JSON.stringify(record, null, 2), `frame-${record.video.name}-${record.seconds.toFixed(3)}.json`, "application/json")}>⬇ JSON</button>}
            <button className="small ghost" onClick={onClose} aria-label="Close">✕</button>
          </div>
        </div>
        <ErrorBox error={error} />
        {raw && (
          <div className="db-raw-warning small">
            ⚠ Raw editing writes each value into the database as you type it, without the app's rules. A video's <b>size</b> or <b>name</b> here
            changes its media key (<span className="mono">name|size</span>) without moving its keypoints and corrections (use the name's ✎ outside
            raw editing for that); <b>file</b> must name a file in the library; JSON columns must stay valid JSON. The keys that link the tables are locked.
          </div>
        )}
        {record && (
          <div className="frame-record-layout">
            <aside className="frame-record-side">
              {record.picture_url && <img src={`${record.picture_url}${pictureVersion ? `?v=${pictureVersion}` : ""}`} alt={`Frame at ${record.seconds.toFixed(3)} s`} />}
              <div className="small muted">Databases</div>
              <div className="mono small db-path" title={record.databases.main}>{record.databases.main.split("/").pop()}</div>
              <div className="mono small db-path" title={record.databases.media}>{record.databases.media.split("/").pop()}</div>
              <div className="row spread small muted" style={{ marginTop: 6 }}>
                <span title="Drag a table to reorder the panels">Tables · rows</span>
                {order.length > 0 && <button className="link small" onClick={() => saveOrder([])} title="The panels in their first order">↺ order</button>}
              </div>
              {panels.map(({ key, section }) => (
                <button key={key} draggable className={`db-toc ${section.rows.length ? "" : "empty"} ${dragging === key ? "dragging" : ""}`}
                  onClick={() => goTo(key)} onDragStart={() => setDragging(key)} onDragEnd={() => setDragging(null)} {...dragProps(key)}
                  title={`${section.rows.length} row${section.rows.length === 1 ? "" : "s"} for this frame · drag to reorder`}>
                  <span className="mono">{section.table}</span><span className="db-count">{section.rows.length}</span>
                </button>
              ))}
            </aside>
            <div className="frame-record-body" ref={body} style={{ opacity: loading ? 0.6 : 1 }}>
              {panels.map(({ key, section }, place) => {
                const closed = collapsed.includes(key);
                return (
                  <section key={key} id={sectionId(key)} className={`db-section ${dragging === key ? "dragging" : ""}`} {...dragProps(key)}>
                    <div className="row spread">
                      <span className="row" style={{ gap: 6 }}>
                        <span className="db-handle" draggable onDragStart={() => setDragging(key)} onDragEnd={() => setDragging(null)} title="Drag to move this panel">⠿</span>
                        <button className="link" onClick={() => toggle(key)} aria-expanded={!closed} title={closed ? "Show" : "Collapse"}>{closed ? "▸" : "▾"}</button>
                        <b className="mono">{section.table}</b>
                      </span>
                      <span className="row small" style={{ gap: 6 }}>
                        <span className="db-badge">{section.database}</span> {section.rows.length} row{section.rows.length === 1 ? "" : "s"}
                        <button className="small ghost" disabled={place === 0} onClick={() => shift(key, -1)} aria-label="Move up" title="Move up">↑</button>
                        <button className="small ghost" disabled={place === panels.length - 1} onClick={() => shift(key, 1)} aria-label="Move down" title="Move down">↓</button>
                      </span>
                    </div>
                    {!closed && <>
                      <div className="small muted">{section.holds}</div>
                      <code className="db-query">{section.query}</code>
                      {section.rows.length === 0 ? (section.table === "video_notes"
                        ? <div className="small"><span className="muted">no note at this frame · </span><EditableText value="" save={addNote} multiline /></div>
                        : <div className="small muted">no row</div>)
                        : flatRows(section.rows) ? <>
                          <RowsGrid rows={section.rows} editorsOf={editorsOf(section)} />
                          {raw && section.table === "pictures" && section.rows.map((row) => (
                            <label key={`${row.kind}-${row.frame}`} className="small db-replace">⬆ Replace the {row.kind === "thumbnail" ? "video's thumbnail" : "frame's picture"} (JPEG)
                              <input type="file" accept="image/jpeg" onChange={(event) => { const file = event.target.files?.[0]; if (file) void replacePicture(row, file); }} />
                            </label>
                          ))}
                        </>
                          : section.rows.map((row, number) => <Fields key={number} record={row} editors={editorsOf(section)(row)} />)}
                    </>}
                  </section>
                );
              })}
            </div>
          </div>
        )}
      </div>
    </div>,
    document.body,
  );
}
