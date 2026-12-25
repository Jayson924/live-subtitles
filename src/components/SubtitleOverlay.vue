<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { subscribe, type Settings, type Subtitle } from "../api";

type Line = Pick<Subtitle, "id" | "final" | "text" | "source" | "parts">;

const SAMPLE_LINE: Line = {
  id: 0,
  final: true,
  text: "Subtitles appear here. Drag to move, pull an edge to resize.",
  source: "",
  parts: null,
};

const settings = shallowRef<Settings | null>(null);
const history = shallowRef<Line[]>([]);
const arranging = ref(false);
// Why translation is failing; shown until it works again, since the cause needs the user's action.
const notice = ref("");

let lingerTimer = 0;
let unsubscribe = () => {};
let unlistenArranging: UnlistenFn = () => {};

const lines = computed(() => (history.value.length || !arranging.value ? history.value : [SAMPLE_LINE]));

const style = computed(() => ({
  "--font-size": `${settings.value?.font_size ?? 30}px`,
  "--background": `rgba(0, 0, 0, ${settings.value?.background_opacity ?? 0.55})`,
}));

function showsSource(line: Line) {
  return Boolean(settings.value?.show_source && line.source && line.source !== line.text);
}

function clear() {
  window.clearTimeout(lingerTimer);
  history.value = [];
}

// One timer, armed only while text is on screen: an idle overlay does no work at all.
// Lines stay while the conversation continues and clear together once it has gone quiet.
function restartLinger() {
  window.clearTimeout(lingerTimer);
  lingerTimer = window.setTimeout(clear, (settings.value?.linger_seconds ?? 6) * 1000);
}

function showSubtitle(subtitle: Subtitle) {
  const shown = history.value;
  const existing = shown.find(line => line.id === subtitle.id);
  // A slow answer for an in-progress line can arrive after its sentence was finished.
  if (existing?.final && !subtitle.final) return;
  // A sentence that already scrolled away must not come back on top of newer ones.
  if (!existing && shown.length && subtitle.id < shown[shown.length - 1].id) return;
  const line: Line = {
    id: subtitle.id,
    final: subtitle.final,
    // Until the translation arrives, the last one shown for this sentence stays up.
    text: subtitle.pending ? existing?.text ?? "" : subtitle.text,
    source: subtitle.source,
    parts: subtitle.parts,
  };
  const next = existing ? shown.map(other => (other === existing ? line : other)) : [...shown, line];
  history.value = next.slice(-(settings.value?.max_lines ?? 3));
  restartLinger();
}

onMounted(async () => {
  unsubscribe = subscribe("overlay", {
    settings: value => (settings.value = value),
    subtitle: showSubtitle,
    notice: value => (notice.value = value.message),
    // The engine sends this when listening stops, which also ends any warning.
    clear: () => {
      clear();
      notice.value = "";
    },
  });
  unlistenArranging = await listen<boolean>("arranging", event => (arranging.value = event.payload));
  arranging.value = await invoke<boolean>("is_overlay_arranging");
});

onBeforeUnmount(() => {
  window.clearTimeout(lingerTimer);
  unsubscribe();
  unlistenArranging();
});
</script>

<template>
  <div class="overlay" :class="{ arranging }" :style="style" data-tauri-drag-region>
    <div v-for="(line, index) in lines" :key="line.id" class="line" :class="{ older: index < lines.length - 1 }">
      <p v-if="line.text" class="translation">{{ line.text }}</p>
      <p v-if="showsSource(line)" class="source">
        <template v-if="line.parts">
          <span v-for="(chunk, i) in line.parts.source" :key="i" class="unit">
            <span>{{ chunk.text.trim() }}</span>
            <span v-if="settings?.show_romanized && chunk.roman" class="roman">{{ chunk.roman }}</span>
          </span>
        </template>
        <template v-else>{{ line.source }}</template>
      </p>
    </div>
    <p v-if="notice" class="notice">Not translating: {{ notice }}</p>
  </div>
</template>

<style scoped>
/* No transitions, blur or animation here: the overlay only repaints when its text changes. */
.overlay {
  display: flex;
  flex-direction: column;
  justify-content: flex-end;
  align-items: center;
  gap: 6px;
  width: 100vw;
  height: 100vh;
  padding: 8px 12px;
  box-sizing: border-box;
  overflow: hidden;
  user-select: none;
}
.overlay.arranging {
  outline: 2px dashed rgba(255, 200, 60, 0.9);
  outline-offset: -2px;
  background: rgba(36, 36, 36, 0.45);
  cursor: move;
}
.line {
  display: flex;
  flex-direction: column;
  align-items: center;
  max-width: 100%;
  padding: 4px 14px;
  border-radius: 6px;
  background: var(--background);
  text-align: center;
  pointer-events: none;
}
/* The stroke is centered on the glyph edge, so painting it under the fill leaves a clean outline. */
.notice {
  margin: 0;
  color: #ffc83c;
  font-size: calc(var(--font-size) * 0.55);
  font-weight: 600;
  text-align: center;
  pointer-events: none;
}
.translation,
.source,
.roman,
.notice {
  -webkit-text-stroke: 0.16em #000;
  paint-order: stroke fill;
}
.line.older {
  opacity: 0.78;
}
.line p {
  margin: 0;
}
.translation {
  color: #fff;
  font-size: var(--font-size);
  font-weight: 600;
  line-height: 1.25;
  white-space: pre-wrap;
}
.source {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  align-items: flex-start;
  column-gap: 0.35em;
  color: #e4e4e4;
  font-size: calc(var(--font-size) * 0.66);
  line-height: 1.25;
}
.unit {
  display: inline-flex;
  flex-direction: column;
  align-items: center;
}
.roman {
  font-size: 0.72em;
  opacity: 0.85;
}
</style>
