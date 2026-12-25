import { createApp } from "vue";
import ControlPanel from "./components/ControlPanel.vue";
import ScreenArea from "./components/ScreenArea.vue";
import ScreenPanel from "./components/ScreenPanel.vue";
import SubtitleOverlay from "./components/SubtitleOverlay.vue";
import "./styles.css";

const view = new URLSearchParams(window.location.search).get("view");
const views = { overlay: SubtitleOverlay, area: ScreenArea, screen: ScreenPanel };
// These two windows are see-through, so the page behind them must be too.
if (view === "overlay" || view === "area") document.documentElement.classList.add("overlay-mode");

createApp(views[view as keyof typeof views] ?? ControlPanel).mount("#app");
