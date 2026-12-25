<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, shallowRef } from "vue";
import { subscribe, type ScreenBlock, type ScreenStatus, type Settings } from "../api";

const settings = shallowRef<Settings | null>(null);
const blocks = shallowRef<ScreenBlock[]>([]);
const status = shallowRef<ScreenStatus>({ running: false, message: "" });
let unsubscribe = () => {};

// Text already in the subtitle language is left out; the screen itself shows it.
const shown = computed(() => blocks.value.filter(block => block.pending || block.text));

onMounted(() => {
  unsubscribe = subscribe("screen", {
    settings: value => (settings.value = value),
    screen: value => (blocks.value = value.blocks),
    screen_status: value => (status.value = value),
  });
});
onBeforeUnmount(() => unsubscribe());
</script>

<template>
  <main class="panel" :style="{ '--scale': settings?.screen_text_scale ?? 1 }">
    <p v-if="status.message" class="problem">{{ status.message }}</p>
    <p v-if="!shown.length" class="hint">
      {{ blocks.length ? "Nothing in the area needs translating." : "No text found in the area yet." }}
    </p>
    <article v-for="(block, index) in shown" :key="index">
      <p v-if="block.text" class="translated">{{ block.text }}</p>
      <p v-if="block.pending || settings?.show_source" class="original" :class="{ waiting: block.pending }">
        {{ block.source }}
      </p>
    </article>
  </main>
</template>

<style scoped>
.panel {
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-height: 100%;
  padding: 12px 14px;
  box-sizing: border-box;
}
p {
  margin: 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
article + article {
  padding-top: 10px;
  border-top: 1px solid var(--line);
}
.translated {
  font-size: calc(15px * var(--scale));
  line-height: 1.4;
}
.original,
.hint {
  color: var(--muted);
  font-size: calc(12px * var(--scale));
}
.original.waiting {
  font-style: italic;
}
.problem {
  color: var(--red);
}
</style>
