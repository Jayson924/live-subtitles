<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import {
  PALETTE_SIZE,
  fetchState,
  post,
  subscribe,
  type Chunk,
  type EngineState,
  type Settings,
  type Subtitle,
} from "../api";

const TRANSCRIPT_LIMIT = 60;
const ENGINE_RETRY_MS = 1000;
const AREA_PLACED_KEY = "screen-area-placed";

const state = shallowRef<EngineState | null>(null);
const transcript = ref<(Subtitle & { key: string })[]>([]);
const overlayVisible = ref(false);
const arranging = ref(false);
const apiKey = ref("");
const failure = ref("");
const setupMessage = ref("");
const tab = ref<"settings" | "screen" | "transcript">("settings");
const areaArranging = ref(false);
const screenPaused = ref(false);

function colorClass(chunk: Chunk) {
  if (!settings.value?.color_words || chunk.group <= 0) return "";
  return `group-${((chunk.group - 1) % PALETTE_SIZE) + 1}`;
}

let unsubscribe = () => {};
let retryTimer = 0;
let listeningSession = 0;

const settings = computed(() => state.value?.settings);
const status = computed(() => state.value?.status);
const running = computed(() => status.value?.state === "loading" || status.value?.state === "listening");
const devices = computed(() => state.value?.devices[settings.value?.audio_source === "mic" ? "mic" : "system"] ?? []);
const apps = computed(() => {
  const open = state.value?.devices.app ?? [];
  const chosen = settings.value?.audio_source === "app" ? settings.value.device : "";
  // A chosen app that is closed right now still has to show as the selection.
  return chosen && !open.includes(chosen) ? [chosen, ...open] : open;
});

// PC audio is either everything the PC plays or one app; an empty name means everything.
function listenTo(app: string) {
  if (!app && settings.value?.audio_source === "system") return;
  return run(() => post("/settings", app ? { audio_source: "app", device: app } : { audio_source: "system" }));
}

const statusText = computed(() => {
  if (!status.value) return "Starting engine...";
  const labels = { stopped: "Stopped", loading: "Loading", listening: "Listening", error: "Error" };
  const device = status.value.state === "listening" && status.value.device === "cpu" ? " (CPU, no GPU found)" : "";
  return labels[status.value.state] + device;
});

async function run(action: () => Promise<EngineState | void>) {
  try {
    const next = await action();
    if (next) state.value = next;
    failure.value = "";
  } catch (error) {
    failure.value = String(error);
  }
}

function change<K extends keyof Settings>(key: K, value: Settings[K]) {
  return run(() => post("/settings", { [key]: value }));
}

async function setOverlayVisible(visible: boolean) {
  await run(() => invoke("set_overlay_visible", { visible }));
  overlayVisible.value = visible;
  if (!visible && arranging.value) await setArranging(false);
}

async function setArranging(next: boolean) {
  if (next && !overlayVisible.value) await setOverlayVisible(true);
  await run(() => invoke("set_overlay_arranging", { arranging: next }));
  arranging.value = next;
}

async function toggleListening() {
  if (running.value) return run(() => post("/stop"));
  if (!overlayVisible.value) await setOverlayVisible(true);
  return run(() => post("/start"));
}

async function setAreaArranging(next: boolean) {
  await run(() => invoke("set_area_arranging", { arranging: next }));
  areaArranging.value = next;
}

// Paused, the translations stay as they are and screenshots can see them.
async function setScreenPaused(paused: boolean) {
  await run(() => post("/screen/pause", { paused }));
  await run(() => invoke("set_screen_capturable", { capturable: paused }));
  screenPaused.value = paused;
}

async function setScreenTranslating(on: boolean) {
  if (screenPaused.value) await setScreenPaused(false);
  if (on) {
    await showScreenWindows(settings.value?.screen_display === "panel");
    // The frame opens ready to be placed the first time; after that it remembers its spot.
    if (!localStorage.getItem(AREA_PLACED_KEY)) await setAreaArranging(true);
    localStorage.setItem(AREA_PLACED_KEY, "yes");
    return run(() => post("/screen/start"));
  }
  if (areaArranging.value) await setAreaArranging(false);
  await run(() => post("/screen/stop"));
  return run(() => invoke("set_screen_visible", { visible: false, panel: false }));
}

function showScreenWindows(panel: boolean) {
  return run(() => invoke("set_screen_visible", { visible: true, panel }));
}

async function setScreenDisplay(display: Settings["screen_display"]) {
  await change("screen_display", display);
  if (state.value?.screen.running) await showScreenWindows(display === "panel");
}

async function saveApiKey() {
  await run(() => post("/api-key", { key: apiKey.value }));
  // A refused key stays in the box so a typo can be fixed without pasting it again.
  if (!state.value?.key_problem) apiKey.value = "";
}

async function connect() {
  try {
    state.value = await fetchState();
  } catch {
    setupMessage.value = await invoke<string>("engine_setup_message").catch(() => "");
    retryTimer = window.setTimeout(connect, ENGINE_RETRY_MS);
    return;
  }
  setupMessage.value = "";
  unsubscribe = subscribe("main", {
    settings: value => state.value && (state.value = { ...state.value, settings: value }),
    status: value => state.value && (state.value = { ...state.value, status: value }),
    screen_status: value => state.value && (state.value = { ...state.value, screen: value }),
    // Partials would redraw this list several times a second for no benefit.
    subtitle: subtitle => {
      if (!subtitle.final || subtitle.pending) return;
      // A sentence reports several times as its translation streams in and gains colors.
      const key = `${listeningSession}-${subtitle.id}`;
      const others = transcript.value.filter(line => line.key !== key);
      transcript.value = [{ ...subtitle, key }, ...others].slice(0, TRANSCRIPT_LIMIT);
    },
    // Sentence numbers start over each time listening restarts.
    clear: () => {
      listeningSession += 1;
    },
  });
}

let unlistenPanelClosed: UnlistenFn = () => {};

onMounted(async () => {
  connect();  unlistenPanelClosed = await listen("screen-panel-closed", () => setScreenTranslating(false));
});
onBeforeUnmount(() => {
  window.clearTimeout(retryTimer);
  unsubscribe();
  unlistenPanelClosed();
});
</script>

<template>
  <main class="panel">
    <header class="top">
      <button class="primary" :class="{ stop: running }" :disabled="!state" @click="toggleListening">
        {{ running ? "Stop" : "Start listening" }}
      </button>
      <div class="status">
        <span class="dot" :class="status?.state ?? 'loading'"></span>
        <span>{{ statusText }}</span>
      </div>
    </header>
    <p
      v-if="status?.message || failure || setupMessage"
      class="message"
      :class="{ error: status?.state === 'error' || failure }"
    >
      {{ failure || setupMessage || status?.message }}
    </p>

    <nav class="tabs">
      <button :class="{ on: tab === 'settings' }" @click="tab = 'settings'">Settings</button>
      <button :class="{ on: tab === 'screen' }" @click="tab = 'screen'">Screen</button>
      <button :class="{ on: tab === 'transcript' }" @click="tab = 'transcript'">Transcript</button>
    </nav>

    <section v-if="settings && state && tab === 'screen'">
      <h2>Screen translation</h2>
      <div class="row">
        <button :class="{ on: state.screen.running }" @click="setScreenTranslating(!state.screen.running)">
          {{ state.screen.running ? "Stop translating" : "Translate a screen area" }}
        </button>
        <button
          :class="{ on: areaArranging }" :disabled="!state.screen.running"
          @click="setAreaArranging(!areaArranging)"
        >
          {{ areaArranging ? "Done arranging" : "Move / resize area" }}
        </button>
      </div>
      <button :class="{ on: screenPaused }" :disabled="!state.screen.running" @click="setScreenPaused(!screenPaused)">
        {{ screenPaused ? "Resume translating" : "Pause for a screenshot" }}
      </button>
      <p class="hint">
        Screenshots normally leave the translations out. Pausing freezes them and lets screenshots see them.
      </p>
      <p v-if="state.screen.message" class="hint problem">{{ state.screen.message }}</p>
      <label>
        <span>Show translations</span>
        <select
          :value="settings.screen_display"
          @change="setScreenDisplay(($event.target as HTMLSelectElement).value as Settings['screen_display'])"
        >
          <option value="beside">Next to the text</option>
          <option value="panel">In a separate panel</option>
        </select>
      </label>
      <label>
        <span>Text size {{ Math.round(settings.screen_text_scale * 100) }}%</span>
        <input
          type="range" min="0.7" max="2" step="0.05" :value="settings.screen_text_scale"
          @change="change('screen_text_scale', Number(($event.target as HTMLInputElement).value))"
        />
      </label>
      <label>
        <span>Language on screen</span>
        <select
          :value="settings.screen_lang"
          @change="change('screen_lang', ($event.target as HTMLSelectElement).value)"
        >
          <option value="">Auto-detect</option>
          <option v-for="language in state.screen_languages" :key="language.code" :value="language.code">
            {{ language.name }}
          </option>
        </select>
      </label>
      <p class="hint">
        Text inside the frame is read on this PC and only the text is sent to Claude Sonnet 5.6, translated into the
        subtitle language. Translations are not saved.
      </p>
      <p class="hint">
        A language missing from the list needs its Windows language pack: Settings, Time &amp; language,
        Language &amp; region.
      </p>
    </section>

    <template v-if="settings && state && tab === 'settings'">
      <section>
        <h2>Audio source</h2>
        <div class="segmented">
          <button :class="{ on: settings.audio_source !== 'mic' }" @click="settings.audio_source === 'mic' && listenTo('')">
            PC audio
          </button>
          <button :class="{ on: settings.audio_source === 'mic' }" @click="change('audio_source', 'mic')">
            Microphone
          </button>
        </div>
        <label v-if="settings.audio_source !== 'mic'">
          <span>Listen to</span>
          <select
            :value="settings.audio_source === 'app' ? settings.device : ''"
            @change="listenTo(($event.target as HTMLSelectElement).value)"
          >
            <option value="">All audio</option>
            <option v-for="name in apps" :key="name" :value="name">{{ name.replace(/\.exe$/i, "") }}</option>
          </select>
        </label>
        <p v-if="settings.audio_source === 'app'" class="hint">
          Only this app's sound is heard, so games, music and browser tabs are ignored. The app must be open.
        </p>
        <label v-else>
          <span>Device</span>
          <select :value="settings.device" @change="change('device', ($event.target as HTMLSelectElement).value)">
            <option value="">Windows default</option>
            <option v-for="name in devices" :key="name" :value="name">{{ name }}</option>
          </select>
        </label>
        <label>
          <span>Spoken language</span>
          <select
            :value="settings.source_lang"
            @change="change('source_lang', ($event.target as HTMLSelectElement).value)"
          >
            <option value="auto">Auto-detect</option>
            <option v-for="language in state.languages.sources" :key="language.code" :value="language.code">
              {{ language.name }}
            </option>
          </select>
        </label>
        <label class="check">
          <input
            type="checkbox" :checked="settings.only_spoken_language" :disabled="settings.source_lang === 'auto'"
            @change="change('only_spoken_language', ($event.target as HTMLInputElement).checked)"
          />
          <span>Ignore speech in other languages</span>
        </label>
        <p class="hint">Only the selected spoken language will be translated, others will be ignored.</p>
      </section>

      <section>
        <h2>Translation</h2>
        <label>
          <span>Subtitle language</span>
          <select
            :value="settings.target_lang"
            :disabled="!!state.locked_target"
            @change="change('target_lang', ($event.target as HTMLSelectElement).value)"
          >
            <option v-for="language in state.languages.targets" :key="language.code" :value="language.code">
              {{ language.name }}
            </option>
          </select>
        </label>
        <label>
          <span>Claude API key</span>
          <div class="key-row">
            <input
              v-model="apiKey"
              type="password"
              autocomplete="off"
              :placeholder="state.has_api_key ? 'Saved in Windows Credential Manager' : 'sk-ant-...'"
            />
            <button :disabled="!apiKey && !state.has_api_key" @click="saveApiKey">
              {{ apiKey || !state.has_api_key ? "Save" : "Remove" }}
            </button>
          </div>
        </label>
        <p v-if="state.key_problem" class="hint problem">{{ state.key_problem }}</p>
        <label>
          <span>Translation effort</span>
          <select :value="settings.effort" @change="change('effort', ($event.target as HTMLSelectElement).value)">
            <option v-for="effort in state.efforts" :key="effort" :value="effort">{{ effort }}</option>
          </select>
        </label>
        <p class="hint">Higher effort thinks longer about each finished sentence. Updates while someone speaks stay quick.</p>
        <p class="hint">
          Speech is recognized on this PC. Only the text is sent to Claude Opus 5.5, in fast mode.
        </p>
      </section>

      <section>
        <h2>Overlay</h2>
        <div class="row">
          <button :class="{ on: overlayVisible }" @click="setOverlayVisible(!overlayVisible)">
            {{ overlayVisible ? "Hide overlay" : "Show overlay" }}
          </button>
          <button :class="{ on: arranging }" @click="setArranging(!arranging)">
            {{ arranging ? "Done arranging" : "Move / resize" }}
          </button>
        </div>
        <label>
          <span>Text size {{ settings.font_size }}px</span>
          <input
            type="range" min="16" max="64" step="1" :value="settings.font_size"
            @change="change('font_size', Number(($event.target as HTMLInputElement).value))"
          />
        </label>
        <label>
          <span>Background {{ Math.round(settings.background_opacity * 100) }}%</span>
          <input
            type="range" min="0" max="1" step="0.05" :value="settings.background_opacity"
            @change="change('background_opacity', Number(($event.target as HTMLInputElement).value))"
          />
        </label>
        <label>
          <span>Lines on screen {{ settings.max_lines }}</span>
          <input
            type="range" min="1" max="5" step="1" :value="settings.max_lines"
            @change="change('max_lines', Number(($event.target as HTMLInputElement).value))"
          />
        </label>
        <label>
          <span>Clear after {{ settings.linger_seconds }}s of silence</span>
          <input
            type="range" min="2" max="20" step="1" :value="settings.linger_seconds"
            @change="change('linger_seconds', Number(($event.target as HTMLInputElement).value))"
          />
        </label>
      </section>

      <section>
        <h2>Language learning</h2>
        <label class="check">
          <input
            type="checkbox" :checked="settings.show_source"
            @change="change('show_source', ($event.target as HTMLInputElement).checked)"
          />
          <span>Show the original line under the translation</span>
        </label>
        <label class="check">
          <input
            type="checkbox" :checked="settings.show_romanized" :disabled="!settings.show_source"
            @change="change('show_romanized', ($event.target as HTMLInputElement).checked)"
          />
          <span>Add romanization under non-Latin scripts</span>
        </label>
        <label class="check">
          <input
            type="checkbox" :checked="settings.color_words"
            @change="change('color_words', ($event.target as HTMLInputElement).checked)"
          />
          <span>Color matching words in the transcript</span>
        </label>
      </section>

      <section>
        <h2>Performance</h2>
        <label>
          <span>Speech model</span>
          <select
            :value="settings.whisper_model"
            @change="change('whisper_model', ($event.target as HTMLSelectElement).value)"
          >
            <option v-for="model in state.whisper_models" :key="model" :value="model">{{ model }}</option>
          </select>
        </label>
        <label class="check">
          <input
            type="checkbox" :checked="settings.live_partials"
            @change="change('live_partials', ($event.target as HTMLInputElement).checked)"
          />
          <span>Update subtitles while someone is still speaking</span>
        </label>
        <p class="hint">When off, the speech model runs once per sentence instead of about once a second.</p>
        <p class="hint">
          large-v3 hears noisy or mumbled speech more accurately than large-v3-turbo, about half a second slower.
        </p>
      </section>

    </template>

    <section v-if="tab === 'transcript'" class="transcript">
      <label class="check">
        <input
          type="checkbox" :checked="settings?.color_words"
          @change="change('color_words', ($event.target as HTMLInputElement).checked)"
        />
        <span>Color matching words</span>
      </label>
      <p v-if="!transcript.length" class="hint">Translated lines will be listed here.</p>
      <article v-for="line in transcript" :key="line.key">
        <p class="translated">
          <template v-if="line.parts">
            <span v-for="(chunk, i) in line.parts.translation" :key="i" :class="colorClass(chunk)">{{ chunk.text }}</span>
          </template>
          <template v-else>{{ line.text }}</template>
        </p>
        <p v-if="line.source !== line.text" class="heard">
          <template v-if="line.parts">
            <span v-for="(chunk, i) in line.parts.source" :key="i" :class="colorClass(chunk)">{{ chunk.text }}</span>
          </template>
          <template v-else>{{ line.source }}</template>
        </p>
        <p v-if="line.parts?.source.some(chunk => chunk.roman)" class="heard romanized">
          <span v-for="(chunk, i) in line.parts.source" :key="i" :class="colorClass(chunk)">{{ chunk.roman }}</span>
        </p>
      </article>
    </section>
  </main>
</template>

<style scoped>
.panel {
  display: flex;
  flex-direction: column;
  gap: 14px;
  min-height: 100%;
  padding: 16px;
  box-sizing: border-box;
}
.top {
  display: flex;
  align-items: center;
  gap: 14px;
}
.status {
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--muted);
}
.dot {
  width: 10px;
  height: 10px;
  border-radius: 50%;
  background: var(--muted);
}
.dot.listening { background: var(--green); }
.dot.loading { background: var(--accent); }
.dot.error { background: var(--red); }
.message {
  margin: 0;
  padding: 8px 10px;
  border-radius: 6px;
  background: var(--surface-raised);
  color: var(--muted);
}
.message.error { color: var(--red); }
section {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px;
  border: 1px solid var(--line);
  border-radius: 8px;
}
h2 {
  margin: 0;
  color: var(--muted);
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.06em;
  text-transform: uppercase;
}
label {
  display: flex;
  flex-direction: column;
  gap: 4px;
  color: var(--muted);
}
label.check {
  flex-direction: row;
  align-items: center;
  gap: 8px;
  color: var(--ink);
}
select,
input[type="password"] {
  height: 32px;
  padding: 0 8px;
  border: 1px solid var(--line);
  border-radius: 6px;
  background: var(--surface-raised);
  color: var(--ink);
  min-width: 0;
}
input[type="range"],
input[type="checkbox"] {
  accent-color: var(--accent);
}
button {
  height: 32px;
  padding: 0 14px;
  border: 1px solid var(--line);
  border-radius: 6px;
  background: var(--surface-raised);
  cursor: pointer;
}
button:disabled {
  opacity: 0.5;
  cursor: default;
}
button.on {
  border-color: var(--accent);
  color: var(--accent);
}
button.primary {
  height: 40px;
  padding: 0 22px;
  border: 0;
  background: var(--accent);
  color: var(--accent-ink);
  font-weight: 700;
}
button.primary.stop {
  background: var(--red);
}
.segmented,
.row,
.key-row {
  display: flex;
  gap: 8px;
}
.segmented button,
.row button,
.key-row input {
  flex: 1;
}
.hint {
  margin: 0;
  color: var(--muted);
  font-size: 12px;
}
.transcript article {
  padding-top: 8px;
  border-top: 1px solid var(--line);
}
.hint.problem {
  color: var(--red);
}
.translated {
  font-weight: 700;
}
.romanized {
  font-style: italic;
}
/* Vue drops the space between adjacent spans, so the gap between words is drawn here. */
.romanized span:not(:empty) {
  margin-right: 0.35em;
}
.tabs {
  display: flex;
  border-bottom: 1px solid var(--line);
}
.tabs button {
  flex: 1;
  height: 36px;
  border: 0;
  border-bottom: 3px solid transparent;
  border-radius: 0;
  background: transparent;
  color: var(--muted);
}
.tabs button.on {
  border-bottom-color: var(--accent);
  color: var(--ink);
}
.transcript p {
  margin: 0;
  white-space: pre-wrap;
}
.heard {
  color: var(--muted);
  font-size: 12px;
}
</style>
