// JOSFER PRO — Application Reactive State Store (Hydrated from SQLite)
export const state = {
    destination: "",
    folderName: "Videos Grabados",
    folderParent: "",
    downloadMode: "video",      // video, audio, transcript
    selectedQuality: "best",
    isPlaylist: false,
    isSubtitles: false,
    isEmbedMetadata: true,
    transcriptLang: "auto",     // auto, es, en
    transcriptTimestamps: false,
    lastTranscriptPath: "",
    pollInterval: null,
    isDownloading: false,
    isStarting: false,
    statusEpoch: 0,
    progressDismissed: false,
    cancelResetTimer: null,
    lastLogSeq: -1,
    lastItemsSignature: "",
    offlineFailures: 0,
    themeMode: "auto",          // auto, light, dark
    cookieSource: "file"        // file, firefox, edge, chrome, none
};

const VALID_THEMES = new Set(["auto", "light", "dark"]);
const VALID_COOKIES = new Set(["file", "firefox", "edge", "chrome", "none"]);
const VALID_MODES = new Set(["video", "audio", "transcript"]);
const VALID_QUALITIES = new Set(["best", "1080", "720"]);
const VALID_LANGS = new Set(["auto", "es", "en"]);

export function hydrateState(settings) {
    if (!settings || typeof settings !== "object") return;
    if (typeof settings.theme_mode === "string" && VALID_THEMES.has(settings.theme_mode)) {
        state.themeMode = settings.theme_mode;
    }
    if (typeof settings.cookie_source === "string" && VALID_COOKIES.has(settings.cookie_source)) {
        state.cookieSource = settings.cookie_source;
    }
    if (typeof settings.destination === "string") state.destination = settings.destination;
    if (typeof settings.download_mode === "string" && VALID_MODES.has(settings.download_mode)) {
        state.downloadMode = settings.download_mode;
    } else if (settings.audio_only === true) {
        state.downloadMode = "audio";
    }
    if (typeof settings.quality === "string" && VALID_QUALITIES.has(settings.quality)) {
        state.selectedQuality = settings.quality;
    }
    if (typeof settings.playlist === "boolean") state.isPlaylist = settings.playlist;
    if (typeof settings.subtitles === "boolean") state.isSubtitles = settings.subtitles;
    if (typeof settings.embed_metadata === "boolean") state.isEmbedMetadata = settings.embed_metadata;
    if (typeof settings.transcript_lang === "string" && VALID_LANGS.has(settings.transcript_lang)) {
        state.transcriptLang = settings.transcript_lang;
    }
    if (typeof settings.transcript_timestamps === "boolean") {
        state.transcriptTimestamps = settings.transcript_timestamps;
    }
}
