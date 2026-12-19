// JOSFER PRO — Application Reactive State Store (Hydrated from SQLite)
export const state = {
    destination: "",
    folderName: "Videos Grabados",
    folderParent: "",
    selectedQuality: "best",
    isAudioOnly: false,
    isPlaylist: false,
    isSubtitles: false,
    isEmbedMetadata: true,
    pollInterval: null,
    isDownloading: false,
    isStarting: false,
    cancelResetTimer: null,
    lastLogSeq: -1,
    lastItemsSignature: "",
    offlineFailures: 0,
    themeMode: "auto",      // auto, light, dark
    cookieSource: "file"    // file, firefox, edge, chrome, none
};

export function hydrateState(settings) {
    if (!settings || typeof settings !== "object") return;
    if (typeof settings.theme_mode === "string") state.themeMode = settings.theme_mode;
    if (typeof settings.cookie_source === "string") state.cookieSource = settings.cookie_source;
    if (typeof settings.destination === "string") state.destination = settings.destination;
    if (typeof settings.quality === "string") state.selectedQuality = settings.quality;
    if (typeof settings.audio_only === "boolean") state.isAudioOnly = settings.audio_only;
    if (typeof settings.playlist === "boolean") state.isPlaylist = settings.playlist;
    if (typeof settings.subtitles === "boolean") state.isSubtitles = settings.subtitles;
    if (typeof settings.embed_metadata === "boolean") state.isEmbedMetadata = settings.embed_metadata;
}
