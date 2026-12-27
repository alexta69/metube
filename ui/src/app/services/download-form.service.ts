import { inject, Injectable } from '@angular/core';
import { AddDownloadPayload, DownloadsService } from './downloads.service';
import { SettingsStore } from './settings-store.service';
import { Choice, DownloadTypeOption, FormatCatalog, FormatOption, Option } from '../interfaces';

interface TypeSelection {
  codec: string;
  format: string;
  quality: string;
  subtitleLanguage: string;
  subtitleMode: string;
}

/**
 * The options of the download form: their values, the choices the server's
 * catalog offers for them, and the request they make.
 *
 * A value the user picks is remembered in SettingsStore, by the `...Changed`
 * method the form calls for its field. The form's component provides this, so
 * it lives and dies with the form, and reads the remembered values when it is
 * created.
 */
@Injectable()
export class DownloadForm {
  private settings = inject(SettingsStore);
  private downloads = inject(DownloadsService);

  // The server's catalog of download options (app/format_catalog.py); the
  // form is not shown until it arrives. The lists below are the parts of it
  // the form is currently showing.
  catalog: FormatCatalog | null = null;
  downloadTypes: DownloadTypeOption[] = [];
  codecOptions: Option[] = [];
  formatOptions: FormatOption[] = [];
  qualities: Option[] = [];
  audioTagsOptions: Option[] = [];
  subtitleLanguages: Option[] = [];
  subtitleModes: Option[] = [];
  downloadType: string;
  codec: string;
  quality: string;
  format: string;
  folder!: string;
  customNamePrefix!: string;
  customFilename = '';
  autoStart: boolean;
  playlistItemLimit!: number;
  splitByChapters: boolean;
  sponsorblock: boolean;
  audioTags: string;
  chapterTemplate: string;
  clipStart = '';
  clipEnd = '';
  videoPassword = '';
  subtitleLanguage: string;
  subtitleMode: string;
  ytdlOptionsPresets: string[] = [];
  ytdlOptionsOverrides: string;
  ytdlOptionPresetNames: string[] = [];
  checkIntervalMinutes = 60;
  private previousDownloadType = '';
  private selectionsByType: Record<string, TypeSelection> = {};
  private readonly selectionKeyPrefix = 'metube_selection_';

  constructor() {
    // Remembered choices are checked against the catalog when it arrives.
    this.downloadType = this.settings.get('metube_download_type');
    this.codec = this.settings.get('metube_codec');
    this.format = this.settings.get('metube_format');
    this.quality = this.settings.get('metube_quality');
    this.autoStart = this.settings.get('metube_auto_start') !== 'false';
    this.splitByChapters = this.settings.get('metube_split_chapters') === 'true';
    this.sponsorblock = this.settings.get('metube_sponsorblock') === 'true';
    this.audioTags = this.settings.get('metube_audio_tags');
    // Will be set from backend configuration, use empty string as placeholder
    this.chapterTemplate = this.settings.get('metube_chapter_template') || '';
    this.clipStart = this.settings.get('metube_clip_start') || '';
    this.clipEnd = this.settings.get('metube_clip_end') || '';
    this.subtitleLanguage = this.settings.get('metube_subtitle_language');
    this.subtitleMode = this.settings.get('metube_subtitle_mode');
    this.ytdlOptionsPresets = this.loadStoredYtdlOptionsPresets();
    this.ytdlOptionsOverrides = this.settings.get('metube_ytdl_options_overrides') || '';
    const ci = parseInt(this.settings.get('metube_check_interval') || '', 10);
    if (!Number.isNaN(ci) && ci >= 1) {
      this.checkIntervalMinutes = ci;
    }
    if (this.downloads.formats) {
      this.applyCatalog(this.downloads.formats);
    }
  }

  // The server's configuration fills the fields that have nothing in them yet.
  applyConfiguration(config: Record<string, unknown>) {
    const playlistItemLimit = parseInt(String(config['DEFAULT_OPTION_PLAYLIST_ITEM_LIMIT'] ?? '0'), 10);
    if (!Number.isNaN(playlistItemLimit) && playlistItemLimit > 0) {
      this.playlistItemLimit = playlistItemLimit;
    }
    // Pre-fill the download folder, unless the user has already typed one
    // this session. The server drops DEFAULT_FOLDER when CUSTOM_DIRS is
    // off, so there is nothing to guard against here.
    if (!this.folder) {
      this.folder = String(config['DEFAULT_FOLDER'] ?? '');
    }
    // Set chapter template from backend config if not already remembered
    if (!this.chapterTemplate) {
      this.chapterTemplate = config['OUTPUT_TEMPLATE_CHAPTER'] as string;
    }
    if (!this.settings.has('metube_check_interval')) {
      const dci = parseInt(String(config['SUBSCRIPTION_DEFAULT_CHECK_INTERVAL'] ?? 60), 10);
      if (!Number.isNaN(dci) && dci >= 1) {
        this.checkIntervalMinutes = dci;
      }
    }
  }

  // The names of the presets the server has. A selected preset it no longer
  // has is dropped from the selection.
  setYtdlOptionPresetNames(names: string[]) {
    this.ytdlOptionPresetNames = names;
    if (this.ytdlOptionsPresets?.length) {
      const valid = new Set(names);
      const filtered = this.ytdlOptionsPresets.filter((p) => valid.has(p));
      if (filtered.length !== this.ytdlOptionsPresets.length) {
        this.ytdlOptionsPresets = filtered;
        this.ytdlOptionsPresetsChanged();
      }
    }
  }

  private loadStoredYtdlOptionsPresets(): string[] {
    const stored = this.settings.get('metube_ytdl_options_presets');
    if (stored) {
      try {
        const parsed = JSON.parse(stored) as unknown;
        if (Array.isArray(parsed)) {
          return parsed.filter((p): p is string => typeof p === 'string' && p.length > 0);
        }
      } catch {
        // fall through to the legacy single-preset value
      }
    }
    const legacy = this.settings.get('metube_ytdl_options_preset')?.trim();
    return legacy ? [legacy] : [];
  }

  allowYtdlOptionsOverrides() {
    return this.downloads.configuration['ALLOW_YTDL_OPTIONS_OVERRIDES'] === true;
  }

  isAudioType() {
    return this.downloadType === 'audio';
  }

  qualityChanged() {
    this.settings.set('metube_quality', this.quality);
    this.saveSelection(this.downloadType);
  }

  downloadTypeChanged() {
    this.saveSelection(this.previousDownloadType);
    this.restoreSelection(this.downloadType);
    this.settings.set('metube_download_type', this.downloadType);
    this.normalizeSelectionsForType();
    this.setQualities();
    this.refreshFormatOptions();
    this.saveSelection(this.downloadType);
    this.previousDownloadType = this.downloadType;
  }

  codecChanged() {
    this.settings.set('metube_codec', this.codec);
    this.saveSelection(this.downloadType);
  }

  formatChanged() {
    this.settings.set('metube_format', this.format);
    this.setQualities();
    this.saveSelection(this.downloadType);
  }

  checkIntervalChanged() {
    this.settings.set('metube_check_interval', String(this.checkIntervalMinutes));
  }

  autoStartChanged() {
    this.settings.set('metube_auto_start', this.autoStart ? 'true' : 'false');
  }

  audioTagsChanged(value: string) {
    this.audioTags = value;
    this.settings.set('metube_audio_tags', this.audioTags);
  }

  // Whether the selected audio format can carry tags (the catalog's flag).
  tagsSupported(): boolean {
    return this.selectedFormat()?.tags !== false;
  }

  // A format that cannot carry tags shows None (disabled) without overwriting
  // the saved choice for the other formats.
  displayedAudioTags(): string {
    return this.tagsSupported() ? this.audioTags : 'none';
  }

  sponsorblockChanged() {
    this.settings.set('metube_sponsorblock', this.sponsorblock ? 'true' : 'false');
  }

  splitByChaptersChanged() {
    this.settings.set('metube_split_chapters', this.splitByChapters ? 'true' : 'false');
  }

  chapterTemplateChanged() {
    // Restore default if template is cleared - get from configuration
    if (!this.chapterTemplate || this.chapterTemplate.trim() === '') {
      const configuredTemplate = this.downloads.configuration['OUTPUT_TEMPLATE_CHAPTER'];
      this.chapterTemplate = typeof configuredTemplate === 'string' ? configuredTemplate : '';
    }
    this.settings.set('metube_chapter_template', this.chapterTemplate);
  }

  clipStartChanged() {
    this.settings.set('metube_clip_start', this.clipStart);
  }

  clipEndChanged() {
    this.settings.set('metube_clip_end', this.clipEnd);
  }

  subtitleLanguageChanged() {
    this.settings.set('metube_subtitle_language', this.subtitleLanguage);
    this.saveSelection(this.downloadType);
  }

  subtitleModeChanged() {
    this.settings.set('metube_subtitle_mode', this.subtitleMode);
    this.saveSelection(this.downloadType);
  }

  ytdlOptionsPresetsChanged() {
    this.settings.set('metube_ytdl_options_presets', JSON.stringify(this.ytdlOptionsPresets ?? []));
  }

  ytdlOptionsOverridesChanged() {
    this.settings.set('metube_ytdl_options_overrides', this.ytdlOptionsOverrides);
  }

  // Each choice list is the catalog's: the selected type's formats and codecs,
  // and the selected format's qualities (empty when it has none to pick).
  private setQualities() {
    const choice = this.selectedFormat()?.quality;
    this.qualities = choice?.options ?? [];
    if (choice) {
      this.quality = this.pick(choice, this.quality);
    }
  }

  private refreshFormatOptions() {
    const type = this.typeEntry(this.downloadType);
    this.formatOptions = type?.format.options ?? [];
    this.codecOptions = type?.codec?.options ?? [];
  }

  currentType(): DownloadTypeOption | undefined {
    return this.typeEntry(this.downloadType);
  }

  hasSubtitleSettings(): boolean {
    const type = this.currentType();
    return !!(type?.subtitle_mode || type?.subtitle_language);
  }

  // Four fields per row are too tight at ~768px for the longer values, so a
  // four-field type goes 2×2 from md to lg and one row from lg up.
  optionColumnClass(): string {
    const type = this.currentType();
    if (!type) {
      return 'col-md-6';
    }
    const fields = 2
      + (type.codec ? 1 : 0)
      + (this.qualities.length ? 1 : 0)
      + (type.audio_tags ? 1 : 0)
      + (type.subtitle_language ? 1 : 0)
      + (type.subtitle_mode ? 1 : 0);
    if (fields >= 4) {
      return 'col-12 col-md-6 col-lg-3';
    }
    return fields === 3 ? 'col-12 col-md-4' : 'col-md-6';
  }

  // A list with a single entry is shown, but there is nothing to pick.
  hasQualityChoice(): boolean {
    return this.qualities.length > 1;
  }

  hasFormatChoice(): boolean {
    return this.formatOptions.length > 1;
  }

  private typeEntry(type: string): DownloadTypeOption | undefined {
    return this.downloadTypes.find(t => t.id === type);
  }

  private selectedFormat(): FormatOption | undefined {
    return this.typeEntry(this.downloadType)?.format.options.find(f => f.id === this.format);
  }

  // The remembered value if the choice still offers it, else the default.
  private pick(choice: Choice, value: string): string {
    return choice.options.some(o => o.id === value) ? value : choice.default;
  }

  // Called whenever the server sends its catalog (on every connect). A changed
  // catalog, e.g. after a server upgrade, re-checks every remembered choice.
  applyCatalog(catalog: FormatCatalog) {
    if (this.catalog && JSON.stringify(this.catalog) === JSON.stringify(catalog)) {
      return;
    }
    this.catalog = catalog;
    this.downloadTypes = catalog.download_type.options;
    const audio = this.downloadTypes.find(t => t.audio_tags);
    const captions = this.downloadTypes.find(t => t.subtitle_mode || t.subtitle_language);
    this.audioTagsOptions = audio?.audio_tags?.options ?? [];
    this.subtitleLanguages = captions?.subtitle_language?.options ?? [];
    this.subtitleModes = captions?.subtitle_mode?.options ?? [];

    this.downloadType = this.pick(catalog.download_type, this.downloadType);
    this.loadSavedSelections();
    this.restoreSelection(this.downloadType);
    this.normalizeSelectionsForType();
    this.setQualities();
    this.refreshFormatOptions();
    this.previousDownloadType = this.downloadType;
    this.saveSelection(this.downloadType);
  }

  // Brings the form's values in line with what the catalog offers for the
  // selected type. Fields a type doesn't have are left as they are; the
  // server ignores them for that type.
  private normalizeSelectionsForType() {
    const type = this.typeEntry(this.downloadType);
    if (!type) {
      return;
    }
    this.format = this.pick(type.format, this.format);
    if (type.codec) {
      this.codec = this.pick(type.codec, this.codec);
    }
    // Audio tags and the subtitle settings are kept across types, so they are
    // checked against the types that define them.
    const audio = this.downloadTypes.find(t => t.audio_tags);
    if (audio?.audio_tags) {
      this.audioTags = this.pick(audio.audio_tags, this.audioTags);
    }
    const captions = this.downloadTypes.find(t => t.subtitle_mode || t.subtitle_language);
    if (captions?.subtitle_mode) {
      this.subtitleMode = this.pick(captions.subtitle_mode, this.subtitleMode);
    }
    if (captions?.subtitle_language && !this.subtitleLanguage?.trim()) {
      // Any language tag is accepted; only an empty one takes the default.
      this.subtitleLanguage = captions.subtitle_language.default;
    }
    this.settings.set('metube_format', this.format);
    this.settings.set('metube_codec', this.codec);
  }

  private saveSelection(type: string) {
    if (!type) return;
    const selection = {
      codec: this.codec,
      format: this.format,
      quality: this.quality,
      subtitleLanguage: this.subtitleLanguage,
      subtitleMode: this.subtitleMode,
    };
    this.selectionsByType[type] = selection;
    this.settings.set(this.selectionKeyPrefix + type, JSON.stringify(selection));
  }

  private restoreSelection(type: string) {
    const saved = this.selectionsByType[type];
    if (!saved) return;
    this.codec = saved.codec;
    this.format = saved.format;
    this.quality = saved.quality;
    this.subtitleLanguage = saved.subtitleLanguage;
    this.subtitleMode = saved.subtitleMode;
  }

  private loadSavedSelections() {
    for (const type of this.downloadTypes.map(t => t.id)) {
      const key = this.selectionKeyPrefix + type;
      if (!this.settings.has(key)) continue;
      try {
        const raw = this.settings.get(key);
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === 'object') {
          this.selectionsByType[type] = {
            codec: String(parsed.codec ?? ''),
            format: String(parsed.format ?? ''),
            quality: String(parsed.quality ?? ''),
            subtitleLanguage: String(parsed.subtitleLanguage ?? ''),
            subtitleMode: String(parsed.subtitleMode ?? ''),
          };
        }
      } catch {
        // Ignore malformed stored values.
      }
    }
  }

  // The request that downloads `url` with the form's current options.
  payload(url: string): AddDownloadPayload {
    // The clip fields are shown for these types only, and keep what was typed
    // in them while another type is selected. The server refuses clip times
    // sent with any other type.
    const takesClip = this.downloadType === 'video' || this.downloadType === 'audio';
    return {
      url,
      downloadType: this.downloadType,
      codec: this.codec,
      quality: this.quality,
      format: this.format,
      // Without CUSTOM_DIRS there is no folder field, and the server refuses
      // a download that names a folder.
      folder: this.downloads.configuration['CUSTOM_DIRS'] ? this.folder : '',
      customNamePrefix: this.customNamePrefix,
      customFilename: this.customFilename,
      playlistItemLimit: this.playlistItemLimit,
      autoStart: this.autoStart,
      splitByChapters: this.splitByChapters,
      sponsorblock: this.sponsorblock,
      audioTags: this.audioTags,
      chapterTemplate: this.chapterTemplate,
      subtitleLanguage: this.subtitleLanguage,
      subtitleMode: this.subtitleMode,
      ytdlOptionsPresets: [...this.ytdlOptionsPresets],
      ytdlOptionsOverrides: this.allowYtdlOptionsOverrides() ? this.ytdlOptionsOverrides : '',
      clipStart: takesClip ? this.clipStart : '',
      clipEnd: takesClip ? this.clipEnd : '',
      videoPassword: this.videoPassword,
    };
  }

  // What is wrong with the options of a request, in words for the user, or
  // null. Checked by every path that queues downloads from the form.
  problemWith(payload: AddDownloadPayload): string | null {
    if (payload.splitByChapters && !payload.chapterTemplate.includes('%(section_number)')) {
      return 'Chapter template must include %(section_number)';
    }
    if (!this.allowYtdlOptionsOverrides()) {
      return null;
    }
    const trimmed = payload.ytdlOptionsOverrides?.trim() || '';
    if (!trimmed) {
      return null;
    }
    try {
      const parsed = JSON.parse(trimmed);
      if (!parsed || Array.isArray(parsed) || typeof parsed !== 'object') {
        return 'Custom yt-dlp options must be a JSON object';
      }
    } catch {
      return 'Custom yt-dlp options must be valid JSON';
    }
    return null;
  }
}
