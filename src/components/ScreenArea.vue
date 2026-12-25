<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { post, subscribe, type ScreenBlock, type Settings } from "../api";

const REPORT_DELAY_MS = 150;
const BORDER = 3;
const GAP = 12;
const EDGE = 4;
// Narrower than this, a label beside the text would wrap into a tall sliver.
const MIN_LABEL_WIDTH = 150;

type Label = {
  key: string;
  text: string;
  left: number;
  top: number;
  /** Estimated drawn size, used to keep labels off each other. */
  width: number;
  height: number;
  size: number;
  available: number;
};

const arranging = ref(false);
const moving = ref(false);
const settings = shallowRef<Settings | null>(null);
const blocks = shallowRef<ScreenBlock[]>([]);
const width = ref(window.innerWidth - 2 * BORDER);
let reportTimer = 0;
let unsubscribe = () => {};
let unlisten: UnlistenFn[] = [];

function place(block: ScreenBlock, scale: number, room: number): Label {
  const matched = Math.min(18, Math.max(12, block.line_height * scale * 1.05));
  const size = Math.round(matched * (settings.value?.screen_text_scale ?? 1));
  const besideBlock = block.right * scale + GAP;
  const besideLastLine = block.last_right * scale + GAP;
  let left = block.left * scale;
  let top = block.bottom * scale + 2;
  if (room - besideBlock >= MIN_LABEL_WIDTH) {
    left = besideBlock;
    top = block.top * scale - 2;
  } else if (room - besideLastLine >= MIN_LABEL_WIDTH) {
    // A wrapped paragraph fills the width, but its last line usually stops short.
    left = besideLastLine;
    top = block.last_top * scale - 2;
  }
  const available = Math.max(MIN_LABEL_WIDTH, room - left - EDGE);
  // Sizes are estimated from the text, which avoids measuring the page on every update.
  const textWidth = block.text.length * size * 0.56 + 18;
  const labelWidth = Math.min(available, textWidth);
  const lines = Math.ceil(textWidth / available);
  const height = lines * size * 1.3 + 6;
  return { key: `${block.left}-${block.top}`, text: block.text, left, top, width: labelWidth, height, size, available };
}

const labels = computed(() => {
  const scale = 1 / window.devicePixelRatio;
  const placed: Label[] = [];
  for (const block of blocks.value) {
    if (!block.text) continue;
    const label = place(block, scale, width.value);
    // A label that would cover an earlier one slides down below it.
    for (const other of placed) {
      const overlapsAcross = label.left < other.left + other.width && other.left < label.left + label.width;
      const overlapsDown = label.top < other.top + other.height && other.top < label.top + label.height;
      if (overlapsAcross && overlapsDown) label.top = other.top + other.height + 2;
    }
    placed.push(label);
  }
  return placed;
});

const showLabels = computed(() => settings.value?.screen_display === "beside" && !moving.value && !arranging.value);

async function reportArea() {
  width.value = window.innerWidth - 2 * BORDER;
  const area = await invoke<[number, number, number, number] | null>("screen_area");
  if (!area) return;
  const [left, top, areaWidth, height] = area;
  // The engine may still be starting; it asks again through its first status event.
  await post("/screen/area", { left, top, width: areaWidth, height }).catch(() => {});
}

// Dragging fires many move events; only where the frame comes to rest matters.
function reportSoon() {
  window.clearTimeout(reportTimer);
  reportTimer = window.setTimeout(reportArea, REPORT_DELAY_MS);
}

onMounted(async () => {
  unlisten = [
    await listen<boolean>("area-arranging", event => (arranging.value = event.payload)),
    await listen("area-moved", reportSoon),
  ];
  arranging.value = await invoke<boolean>("is_area_arranging");
  unsubscribe = subscribe("area", {
    settings: value => (settings.value = value),
    screen: value => (blocks.value = value.blocks),
    screen_moving: value => (moving.value = value.moving),
    // A restarted engine has forgotten the area, and every new connection starts with a status event.
    screen_status: reportSoon,
  });
});

onBeforeUnmount(() => {
  window.clearTimeout(reportTimer);
  unsubscribe();
  unlisten.forEach(stop => stop());
});
</script>

<template>
  <div class="area" :class="{ arranging }" data-tauri-drag-region>
    <p v-if="arranging" class="hint">Drag to move, pull an edge to resize</p>
    <template v-if="showLabels">
      <p
        v-for="label in labels" :key="label.key" class="label"
        :style="{
          left: `${label.left}px`, top: `${label.top}px`, maxWidth: `${label.available}px`, fontSize: `${label.size}px`,
        }"
      >
        {{ label.text }}
      </p>
    </template>
  </div>
</template>

<style scoped>
/* No transitions here: labels only repaint when the text under them changes. */
.area {
  position: relative;
  width: 100vw;
  height: 100vh;
  box-sizing: border-box;
  border: 3px solid rgba(255, 200, 60, 0.3);
  overflow: hidden;
  user-select: none;
}
.area.arranging {
  border-style: dashed;
  border-color: rgba(255, 200, 60, 0.95);
  background: rgba(36, 36, 36, 0.35);
  cursor: move;
}
.hint,
.label {
  position: absolute;
  margin: 0;
  border-radius: 6px;
  pointer-events: none;
}
.hint {
  top: 10px;
  left: 50%;
  transform: translateX(-50%);
  padding: 4px 10px;
  background: rgba(0, 0, 0, 0.75);
  color: #ffc83c;
  font-weight: 600;
  white-space: nowrap;
}
.label {
  box-sizing: border-box;
  padding: 2px 8px;
  background: rgba(22, 22, 24, 0.9);
  border: 1px solid rgba(255, 200, 60, 0.35);
  color: #f2f2f2;
  line-height: 1.3;
  overflow-wrap: anywhere;
}
</style>
