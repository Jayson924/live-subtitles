const ENGINE_URL = "http://127.0.0.1:48731";
/** Number of .group-N color classes in styles.css. */
export const PALETTE_SIZE = 6;

export type Settings = {
  audio_source: "system" | "mic" | "app";
  device: string;
  source_lang: string;
  only_spoken_language: boolean;
  screen_lang: string;
  screen_display: "beside" | "panel";
  /** Multiplies the size of screen translations; 1 matches the text being translated. */
  screen_text_scale: number;
  target_lang: string;
  whisper_model: string;
  live_partials: boolean;
  show_source: boolean;
  show_romanized: boolean;
  color_words: boolean;
  font_size: number;
  background_opacity: number;
  linger_seconds: number;
  max_lines: number;
  effort: string;
};

export type EngineStatus = {
  state: "stopped" | "loading" | "listening" | "error";
  message: string;
  device: string;
};

export type LanguageOption = { code: string; name: string };

export type EngineState = {
  settings: Settings;
  status: EngineStatus;
  /** Speakers, microphones, and for "app" the program files of apps with a window open. */
  devices: { system: string[]; mic: string[]; app: string[] };
  languages: { targets: LanguageOption[]; sources: LanguageOption[] };
  efforts: string[];
  whisper_models: string[];
  has_api_key: boolean;
  /** Why the last key check failed; empty when Claude accepted the key. */
  key_problem: string;
  locked_target: string;
  screen: ScreenStatus;
  /** Languages Windows can read from the screen on this PC. */
  screen_languages: LanguageOption[];
};

export type ScreenStatus = { running: boolean; message: string };

/** A paragraph read from the screen; an empty text with pending false needs no translation. */
export type ScreenBlock = {
  source: string;
  text: string;
  pending: boolean;
  /** The paragraph's box inside the area, in screen pixels; last_* describe its final line. */
  left: number;
  top: number;
  right: number;
  bottom: number;
  last_right: number;
  last_top: number;
  line_height: number;
};

/** Chunks sharing a non-zero group express the same meaning in both sentences. */
export type Chunk = { text: string; group: number; roman?: string };

export type Subtitle = {
  id: number;
  final: boolean;
  text: string;
  source: string;
  lang: string;
  parts: { translation: Chunk[]; source: Chunk[] } | null;
  /** True for the early event that carries the original words before their translation exists. */
  pending: boolean;
  ms?: { speech: number; total: number };
};

export type EngineEvents = {
  settings?: (settings: Settings) => void;
  status?: (status: EngineStatus) => void;
  subtitle?: (subtitle: Subtitle) => void;
  clear?: () => void;
  notice?: (notice: { message: string }) => void;
  screen?: (screen: { blocks: ScreenBlock[] }) => void;
  screen_status?: (status: ScreenStatus) => void;
  screen_moving?: (state: { moving: boolean }) => void;
};

export async function fetchState(): Promise<EngineState> {
  const response = await fetch(`${ENGINE_URL}/state`);
  return response.json();
}

export async function post(path: string, body: object = {}): Promise<EngineState> {
  const response = await fetch(`${ENGINE_URL}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return response.json();
}

/** EventSource reconnects by itself, which also covers the engine still starting up. */
export function subscribe(view: "main" | "overlay" | "screen" | "area", handlers: EngineEvents): () => void {
  const source = new EventSource(`${ENGINE_URL}/events?view=${view}`);
  for (const [topic, handler] of Object.entries(handlers)) {
    source.addEventListener(topic, event => {
      (handler as (data: unknown) => void)(JSON.parse((event as MessageEvent).data));
    });
  }
  return () => source.close();
}
