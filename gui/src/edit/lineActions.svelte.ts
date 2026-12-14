// What can be done to one subtitle line, shared by the Subtitles tab and the full-window
// subtitle view, so both save, split, merge and undo the same way.
import { tick } from "svelte";
import { api, type SubtitleOp } from "../lib/api";
import { reportError, toast } from "../lib/state.svelte";
import type { Cue, TimelineCue } from "../lib/subtitles";
import { edit, lookedOps, needsLook, subs } from "./subtitles.svelte";

export type Lang = "mixed" | "en" | "he";

export const cueOf = (it: TimelineCue): Cue | undefined => subs.docs[it.source]?.cues.find((c) => c.id === it.cue);

/** One set of pending text saves: typing is saved 0.8 s after the last key; what is still
 *  waiting is saved by flush() (a box losing focus, the view closing, the page left). */
export function lineActions() {
  const timers = new Map<string, { timer: ReturnType<typeof setTimeout>; save: () => void }>();

  function flush() {
    for (const { timer, save } of [...timers.values()]) { clearTimeout(timer); save(); }
  }

  function queueText(it: TimelineCue, lang: Lang, text: string, now = false) {
    const key = `${it.cue}:${lang}`;
    clearTimeout(timers.get(key)?.timer);
    timers.delete(key);
    const save = () => {
      timers.delete(key);
      const c = cueOf(it);
      if (!c) return;
      const cur = lang === "mixed" ? c.text : c.tr?.[lang]?.text ?? "";
      if (text.trim() === cur.trim()) return;
      if (lang === "mixed" && !text.trim()) {
        toast("A subtitle cannot be empty: use Delete to remove it", "error");
        return;
      }
      void edit(it.source, [lang === "mixed" ? { op: "text", id: it.cue, text } :
        text.trim() ? { op: "text", id: it.cue, lang, text } : { op: "clear_tr", id: it.cue, lang }], "a text edit");
    };
    if (now) save();
    else timers.set(key, { timer: setTimeout(save, 800), save });
  }

  async function split(it: TimelineCue, ta: HTMLTextAreaElement | null) {
    const at = ta ? ta.selectionStart : undefined;
    if (ta) queueText(it, "mixed", ta.value, true);
    await tick();
    await edit(it.source, [{ op: "split", id: it.cue, ...(at ? { at_char: at } : {}) }], "a split");
  }
  const merge = (it: TimelineCue) => edit(it.source, [{ op: "merge", id: it.cue }], "a merge");
  const remove = (it: TimelineCue) => edit(it.source, [{ op: "delete", id: it.cue }], "a delete");

  function lookedAt(it: TimelineCue) {
    const c = cueOf(it);
    if (c && needsLook(c)) void edit(it.source, lookedOps(c), "looked at");
  }

  function addAfter(it: TimelineCue) {
    const c = cueOf(it);
    const doc = subs.docs[it.source];
    if (!c || !doc) return;
    const next = doc.cues.find((x) => x.start > c.start && x.id !== c.id);
    const start = c.end + 0.1;
    const end = Math.min(start + 2, next ? next.start - 0.05 : start + 2);
    if (end - start < 0.3) return toast("No room after this line; shorten it or the next one first", "error");
    void edit(it.source, [{ op: "add", start, end, text: "…" }], "an added line");
  }

  function nudge(it: TimelineCue, which: "start" | "end", by: number) {
    const c = cueOf(it);
    if (!c) return;
    // the neighbours bound it (the server keeps a small gap): say so instead of doing nothing
    const sorted = [...(subs.docs[it.source]?.cues ?? [])].sort((a, b) => a.start - b.start);
    const i = sorted.findIndex((x) => x.id === c.id);
    const prev = sorted[i - 1], next = sorted[i + 1];
    if (which === "end" && by > 0 && next && c.end + 0.05 >= next.start)
      return toast("The next line starts right there: move its start later first", "error");
    if (which === "start" && by < 0 && prev && c.start - 0.05 <= prev.end)
      return toast("The line before ends right there: move its end earlier first", "error");
    if ((which === "end" && by < 0 || which === "start" && by > 0) && c.end - c.start + Math.min(0, -Math.abs(by)) < 0.3)
      return toast("A line must last at least 0.3 s", "error");
    const ops: SubtitleOp[] = [{ op: "time", id: c.id, start: which === "start" ? c.start + by : c.start, end: which === "end" ? c.end + by : c.end }];
    void edit(it.source, ops, "a timing change");
  }

  async function update(it: TimelineCue, lang: "en" | "he") {
    const c = cueOf(it);
    if (!c) return;
    try {
      await api.submit({ type: "subtitles_translate", source_id: it.source, to: lang, start_sec: c.start, duration_sec: Math.max(0.1, c.end - c.start), mode: "stale" });
      toast(`Updating the ${lang === "en" ? "English" : "Hebrew"} line`);
    } catch (e) {
      reportError(e);
    }
  }

  return { flush, queueText, split, merge, remove, lookedAt, addAfter, nudge, update };
}
