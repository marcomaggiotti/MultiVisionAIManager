// Saving a camera session (Sessions tab), by itself when the camera stops. A library video's
// frames are its analysis' (stored once by the manager): nothing is saved from here for them.
import { api, json } from "../api";
import { LiveSessionControls } from "./useLive";

const round = (value: number, decimals: number) => Math.round(value * 10 ** decimals) / 10 ** decimals;

/** Save the session; returns a sentence for the comments log. Each frame's angles, body parts,
 * pose and step held are not sent: the manager computes them (from the keypoints, the events)
 * when the session is read. */
export async function saveSession(live: LiveSessionControls, dancer: string): Promise<string> {
  const frames = live.frames;
  const latest = frames.length ? frames[frames.length - 1] : null;
  const series = frames.map((f) => ({
    t: f.result.t, motion: f.result.motion, video_time: f.sourceTime, adjusted: !!f.result.adjusted,
    keypoints: f.result.dancer?.keypoints.map(([x, y, v]) => [round(x, 1), round(y, 1), round(v, 3)]) ?? null,
  }));
  const body = {
    id: live.session, title: `${dancer || "Dancer"} · ${new Date().toLocaleString()}`, dancer,
    duration_s: latest ? latest.result.t : 0, frames: frames.length,
    events: live.events, comments: live.comments, series,
  };
  const saved = await api<{ id: string }>("/api/live/sessions", json("POST", body));
  return `Session saved (${saved.id}): open it in the Sessions tab.`;
}
