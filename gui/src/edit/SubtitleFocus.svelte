<script lang="ts">
  // The line playing now, under the full-window Resulting video: its spoken text and its
  // English and Hebrew versions, editable, with the lines before and after it. Clicking
  // into a box pauses the video; Esc leaves the box (then Space plays on), ⌘⏎ saves and
  // plays on. The line stays put while you type in it.
  import { onDestroy } from "svelte";
  import type { Clip } from "../lib/edit";
  import { FLAG_TEXT, isStale, timelineCues, type TimelineCue } from "../lib/subtitles";
  import { formatClock } from "../lib/time";
  import { cueOf, lineActions, type Lang } from "./lineActions.svelte";
  import { needsLook, subs } from "./subtitles.svelte";

  let { clips, time, onseek, onplay, onpause, onresume }: {
    clips: Clip[];
    time: number;
    onseek: (t: number) => void;
    onplay: (from: number, to: number) => void; // play from the line's start (and on)
    onpause: () => void;
    onresume: () => void;
  } = $props();

  const { flush, queueText, split, merge, remove, lookedAt, addAfter, nudge, update } = lineActions();
  onDestroy(flush);

  const items = $derived(timelineCues(clips, subs.docs, "mixed"));
  const key = (it: TimelineCue) => it.cue + it.clip;
  // the line under the playhead, or the last one before it (between lines)
  const nowIndex = $derived.by(() => {
    let k = -1;
    for (let i = 0; i < items.length; i++) if (items[i].start <= time + 1e-3) k = i; else break;
    return k;
  });
  // while a box has focus, its line stays the current one whatever the playhead does
  let pinned = $state<string | null>(null);
  const index = $derived.by(() => {
    if (pinned) {
      const k = items.findIndex((it) => key(it) === pinned);
      if (k >= 0) return k;
    }
    return nowIndex;
  });
  const cur = $derived(index >= 0 ? items[index] : null);
  const prev = $derived(index > 0 ? items[index - 1] : null);
  const next = $derived(index + 1 < items.length ? items[index + 1] : items.length && index < 0 ? items[0] : null);
  const inLine = $derived(!!cur && time >= cur.start && time < cur.end);

  /** The start of the line before / after the current one (↑ / ↓ in the editor). */
  export function neighbour(dir: -1 | 1): number | null {
    const it = dir < 0 ? prev : next;
    return it ? it.start : null;
  }
  /** Back to the current line's start, playing on (R). */
  export function replay() {
    if (cur) onplay(cur.start, cur.end);
  }
  /** Mark the current line as looked at (⌘K outside a box). */
  export function looked() {
    if (cur) lookedAt(cur);
  }

  let box: HTMLDivElement | null = $state(null);
  function focusIn(it: TimelineCue) {
    pinned = key(it);
    onpause();
  }
  function focusOut() {
    // the pin goes when focus leaves the line's boxes altogether
    queueMicrotask(() => { if (!box?.contains(document.activeElement)) { flush(); pinned = null; } });
  }
  function keys(ev: KeyboardEvent, it: TimelineCue, saveAs: Lang) {
    const ta = ev.currentTarget as HTMLTextAreaElement;
    const mod = ev.metaKey || ev.ctrlKey;
    const save = () => queueText(it, saveAs, ta.value, true);
    if (ev.key === "Escape") { ev.preventDefault(); ev.stopPropagation(); save(); ta.blur(); }
    else if (mod && ev.key === "Enter" && !ev.shiftKey) { ev.preventDefault(); save(); ta.blur(); onresume(); }
    else if (mod && ev.shiftKey && ev.key === "Enter") { ev.preventDefault(); save(); addAfter(it); }
    else if (mod && ev.key.toLowerCase() === "j") { ev.preventDefault(); save(); void merge(it); }
    else if (mod && ev.key.toLowerCase() === "k") { ev.preventDefault(); save(); lookedAt(it); }
    else if (mod && ev.key.toLowerCase() === "p") { ev.preventDefault(); save(); onplay(it.start, it.end); }
    else if (mod && ev.key.toLowerCase() === "s") { ev.preventDefault(); void split(it, ta); }
    else if (ev.key === "Enter" && !ev.shiftKey && !mod) { ev.preventDefault(); save(); ta.blur(); }
  }
  const flagText = (f: string) => FLAG_TEXT[f] ?? f;
  const LANGS = [["mixed", "Mixed (spoken)"], ["en", "English"], ["he", "Hebrew"]] as const;
</script>

<div class="focus col">
  <button class="ctx link" disabled={!prev} onclick={() => prev && onseek(prev.start)} title="Go to the line before (↑)">
    {#if prev}<span class="mono faint">{formatClock(prev.start)}</span> <span dir="auto">{prev.text}</span>{:else}<span class="faint">—</span>{/if}
  </button>

  {#if cur}
    {@const c = cueOf(cur)}
    {#if c}
      {#key key(cur)}
        <div class="cur col" class:between={!inLine} bind:this={box}>
          <div class="row head">
            <button class="link mono" onclick={() => onseek(cur.start)} title="Go to its start">{formatClock(cur.start)}</button>
            <span class="faint small">{(cur.end - cur.start).toFixed(1)} s{inLine ? "" : " · between lines: the last one"}</span>
            <span class="nudges">
              <button class="tiny-btn" title="Start 0.1 s earlier" onclick={() => nudge(cur, "start", -0.1)}>⇤</button>
              <button class="tiny-btn" title="Start 0.1 s later" onclick={() => nudge(cur, "start", 0.1)}>⇥</button>
              <button class="tiny-btn" title="End 0.1 s earlier" onclick={() => nudge(cur, "end", -0.1)}>⇤</button>
              <button class="tiny-btn" title="End 0.1 s later" onclick={() => nudge(cur, "end", 0.1)}>⇥</button>
            </span>
            {#if c.flags?.length}<span class="flags">{#each c.flags as f (f)}<span class="flag" title={flagText(f)}>{f.replace("_", " ")}</span>{/each}</span>{/if}
            <span class="spacer"></span>
            <button class="tiny-btn" title="Back to the start of this line, playing on (R)" onclick={() => onplay(cur.start, cur.end)}>▶ Again</button>
            {#if needsLook(c)}
              <button class="tiny-btn ok" title="Looked at: clear its marks and accept its translations (⌘K)" onclick={() => lookedAt(cur)}>✓ Looked at</button>
            {/if}
            <button class="tiny-btn" title="Split at the cursor in the spoken text (⌘S in it)"
                    onclick={() => split(cur, box?.querySelector('textarea[data-lang="mixed"]') ?? null)}>✂ Split</button>
            <button class="tiny-btn" title="Merge with the next line (⌘J)" onclick={() => merge(cur)}>⤓ Merge</button>
            <button class="tiny-btn" title="Add a line after this one (⌘⇧⏎)" onclick={() => addAfter(cur)}>＋ Add</button>
            <button class="tiny-btn danger" title="Delete this line" onclick={() => remove(cur)}>✕</button>
          </div>
          <div class="boxes">
            {#each LANGS as [lang, label] (lang)}
              {@const same = lang !== "mixed" && c.lang === lang}
              {@const tr = lang === "mixed" ? null : c.tr?.[lang]}
              <label class="cell col" class:stale={lang !== "mixed" && isStale(c, lang)}>
                <span class="small dim">{label}{same ? " · same as spoken" : ""}</span>
                <textarea dir="auto" rows="2" data-lang={lang}
                          value={lang === "mixed" || same ? c.text : tr?.text ?? ""}
                          placeholder={lang === "mixed" ? "" : "not translated"}
                          onfocus={() => focusIn(cur)} onblur={focusOut}
                          oninput={(e) => queueText(cur, same ? "mixed" : lang, (e.target as HTMLTextAreaElement).value)}
                          onkeydown={(e) => keys(e, cur, same ? "mixed" : lang)}></textarea>
                {#if lang !== "mixed" && !same && isStale(c, lang)}
                  <span class="flags"><span class="flag" title="The spoken line changed after this was translated">out of date</span>
                    <button class="link tiny" onclick={() => update(cur, lang)}>Update</button></span>
                {:else if tr?.flags?.length}
                  <span class="flags">{#each tr.flags as f (f)}<span class="flag" title={flagText(f)}>{f.replace("_", " ")}</span>{/each}</span>
                {/if}
              </label>
            {/each}
          </div>
        </div>
      {/key}
    {/if}
  {:else}
    <div class="cur faint pad">{items.length ? "Before the first line" : "No subtitles on the timeline yet"}</div>
  {/if}

  <button class="ctx link" disabled={!next} onclick={() => next && onseek(next.start)} title="Go to the line after (↓)">
    {#if next}<span class="mono faint">{formatClock(next.start)}</span> <span dir="auto">{next.text}</span>{:else}<span class="faint">—</span>{/if}
  </button>
  <div class="faint tiny keys">Space play/pause · ↑ ↓ line before/after · ← → step · R the line again ·
    click a box to pause and edit · Esc or ⏎ leave the box · ⌘⏎ save and play on · ⇧⏎ line break · ⌘K looked at · F or Esc close</div>
</div>

<style>
  .focus { gap: 4px; }
  .ctx { text-align: start; justify-content: flex-start; padding: 2px 6px; color: var(--text-dim); font-size: 13px;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; display: block; width: 100%; text-decoration: none; }
  .ctx:hover:not(:disabled) { color: var(--text); background: var(--bg-hover); }
  .ctx span[dir] { unicode-bidi: plaintext; }
  .cur { gap: 6px; padding: 8px 10px; border-radius: var(--radius); background: var(--bg-sunken);
    box-shadow: inset 3px 0 0 var(--accent); }
  .cur.between { box-shadow: inset 3px 0 0 var(--border); }
  .head { gap: 8px; align-items: center; flex-wrap: wrap; }
  .nudges { display: flex; gap: 2px; }
  .boxes { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
  .cell { gap: 3px; min-width: 0; }
  .cell.stale textarea { border-color: var(--warn); }
  textarea { width: 100%; resize: vertical; font-size: 16px; line-height: 1.4; padding: 6px 8px; unicode-bidi: plaintext; min-height: 3.4em; }
  .flags { display: flex; gap: 4px; flex-wrap: wrap; align-items: center; }
  .flag { font-size: 10.5px; padding: 0 5px; border-radius: 3px; background: var(--bg); color: var(--warn); cursor: help; }
  .tiny-btn { padding: 1px 6px; font-size: 12px; line-height: 1.5; }
  .tiny-btn.danger { color: var(--danger, #e5534b); }
  .tiny-btn.ok { color: var(--ok, #57ab5a); }
  .small { font-size: 12px; }
  .tiny { font-size: 11px; }
  .pad { padding: 14px 10px; }
  .keys { padding: 2px 6px; }
</style>
