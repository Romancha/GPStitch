/**
 * UnifiedApp - Main application controller
 * Orchestrates all components and handles the main user flow
 */

class UnifiedApp {
    constructor() {
        this.state = window.unifiedState;

        // Components
        this.fileUploader = null;
        this.timeline = null;
        this.modeToggle = null;
        this.previewDebouncer = new PreviewDebouncer(500);
        this._timeSyncAbortController = null;
        this._fontsLoading = null; // In-flight font list request
        this._autoLayoutPending = false;
        this._layoutsByName = new Map();

        // DOM elements
        this.fileContextEl = document.getElementById('file-context');
        this.previewEmptyEl = document.getElementById('preview-empty');
        this.previewLoadingEl = document.getElementById('preview-loading');
        this.refreshBtn = document.getElementById('btn-refresh-preview');
        this.previewContainerEl = document.getElementById('preview-container');
        this.previewImageEl = document.getElementById('preview-image');
        this.statusMessageEl = document.getElementById('status-message');
        this.statusFrameEl = document.getElementById('status-frame');

        // Config selects
        this.layoutSelect = document.getElementById('layout-select');
        this.unitsSpeedSelect = document.getElementById('units-speed');
        this.unitsAltitudeSelect = document.getElementById('units-altitude');
        this.unitsDistanceSelect = document.getElementById('units-distance');
        this.unitsTemperatureSelect = document.getElementById('units-temperature');
        this.mapStyleSelect = document.getElementById('map-style');
        this.fontPicker = new FontPicker(document.getElementById('font-picker'), {
            onChange: (font) => this._handleFontChange(font),
            // Refetch on open so fonts installed while the app is open show up
            onOpen: () => this._loadFonts(),
        });
        const excludePickerEl = document.getElementById('exclude-widgets-picker');
        this.widgetExcludePicker = excludePickerEl && window.WidgetExcludePicker
            ? new WidgetExcludePicker(excludePickerEl, {
                onChange: (excluded) => this._handleExcludeWidgetsChange(excluded),
            })
            : null;
        this.ffmpegProfileSelect = document.getElementById('ffmpeg-profile');
        this.ffmpegProfileHint = document.getElementById('ffmpeg-profile-hint');
        this.smoothAnimationCheckbox = document.getElementById('smooth-animation');

        // GPS filter inputs
        this.gpsDopMaxInput = document.getElementById('gps-dop-max');
        this.gpsSpeedMaxInput = document.getElementById('gps-speed-max');

        // Auto preview checkbox
        this.autoPreviewCheckbox = document.getElementById('auto-preview');
    }

    /**
     * Initialize the application
     */
    async init() {
        try {
            this.showStatus('Loading...');

            // Load options
            await this._loadOptions();

            // Initialize components
            this._initComponents();

            // Set up event listeners
            this._attachEventListeners();

            // Try to restore session
            await this._restoreSession();

            // Apply initial mode (modeToggle handles this in constructor, but ensure it's ready)
            if (this.modeToggle) {
                this.modeToggle._applyMode(this.state.mode);
            }

            this.showStatus('Ready');

        } catch (error) {
            console.error('Failed to initialize app:', error);
            window.toast.error(error.message, { title: 'Initialization Failed', duration: 0 });
        }
    }

    /**
     * Load options from API
     */
    async _loadOptions() {
        // Load layouts
        const layoutsResponse = await fetch('/api/layouts');
        const layoutsData = await layoutsResponse.json();
        const cairoAvailable = layoutsData.cairo_available || false;
        this._layoutsByName = new Map(layoutsData.layouts.map(layout => [layout.name, layout]));
        this._builtinLayoutNames = new Set(layoutsData.layouts.map(layout => layout.name));
        this._availableLayouts = layoutsData.layouts.filter(layout => !layout.requires_cairo || cairoAvailable);
        this._populateSelect(this.layoutSelect, layoutsData.layouts.map(l => ({
            value: l.name,
            label: l.requires_cairo && !cairoAvailable
                ? `${l.display_name} (${l.width}x${l.height}) [requires pycairo]`
                : `${l.display_name} (${l.width}x${l.height})`,
            disabled: l.requires_cairo && !cairoAvailable,
        })), this.state.quickConfig.layout);
        this._syncWidgetExcludePicker();

        // Load units
        const unitsResponse = await fetch('/api/options/units');
        const unitsData = await unitsResponse.json();

        for (const category of unitsData.categories) {
            const select = document.getElementById(`units-${category.name}`);
            if (select) {
                this._populateSelect(select, category.options.map(o => ({
                    value: o.value,
                    label: o.label
                })), this.state.quickConfig[`units${this._capitalize(category.name)}`] || category.default);
            }
        }

        // Load map styles
        const stylesResponse = await fetch('/api/options/map-styles');
        const stylesData = await stylesResponse.json();

        // Store map styles data for later use
        this._mapStyles = stylesData.styles;

        this._populateSelect(this.mapStyleSelect, stylesData.styles.map(s => ({
            value: s.name,
            label: s.requires_api_key ? `${s.display_name} (API key)` : s.display_name
        })), this.state.quickConfig.mapStyle);

        // Load fonts in the background: the first system font scan can take a moment
        this.fontPicker.setValue(this.state.quickConfig.font, this.state.quickConfig.fontIndex);
        this._loadFonts();

        // Load FFmpeg profiles
        const profilesResponse = await fetch('/api/options/ffmpeg-profiles');
        const profilesData = await profilesResponse.json();

        // Store profiles data for hint display
        this._ffmpegProfiles = profilesData.profiles;

        this._populateFfmpegProfileSelect(profilesData.profiles, this.state.quickConfig.ffmpegProfile);

        // Show initial hint
        this._updateFfmpegProfileHint(this.state.quickConfig.ffmpegProfile);
    }

    /**
     * Load installed fonts into the font picker. A saved font that is no longer
     * installed falls back to Auto, matching what the backend does on render.
     * Concurrent calls share one request.
     */
    _loadFonts() {
        this._fontsLoading ??= this._fetchFonts().finally(() => {
            this._fontsLoading = null;
        });
        return this._fontsLoading;
    }

    async _fetchFonts() {
        try {
            const response = await fetch('/api/options/fonts');
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            const data = await response.json();
            this.fontPicker.setFonts(data.fonts);
            const { font, fontIndex } = this.state.quickConfig;
            if (!this.fontPicker.setValue(font, fontIndex)) {
                console.warn(`Saved font ${font} (face ${fontIndex}) is not installed, using Auto`);
                this.state.updateQuickConfig({ font: null, fontIndex: 0 });
            }
        } catch (error) {
            // Keep the saved choice: renders still use it, and the backend falls back to Auto if it's gone
            console.error('Failed to load fonts:', error);
            this.fontPicker.setLoadFailed();
        }
    }

    _handleFontChange(font) {
        this.state.updateQuickConfig({ font: font ? font.path : null, fontIndex: font ? font.index : 0 });
        // Font applies to both modes; each request is a no-op outside its own mode
        this._requestPreview();
        this._requestPreviewForAdvanced();
    }

    _getActiveQuickLayoutInfo() {
        return this._layoutsByName.get(this.state.quickConfig.layout)
            || this._layoutsByName.get(this.layoutSelect?.value)
            || null;
    }

    _syncWidgetExcludePicker() {
        if (!this.widgetExcludePicker) return;
        const components = this._getActiveQuickLayoutInfo()?.components || [];
        this.widgetExcludePicker.setLayoutComponents(components, this.state.quickConfig.exclude);
    }

    _handleExcludeWidgetsChange(excluded) {
        this.state.updateQuickConfig({ exclude: excluded });
        this._requestPreview();
    }

    /**
     * Return excluded widget names applicable to the active Quick Mode layout
     * (in layout XML order). Always returns [] outside Quick Mode.
     */
    getEffectiveExcludedWidgets() {
        if (this.state.mode !== 'quick') return [];
        const saved = this.state.quickConfig.exclude || [];
        if (saved.length === 0) return [];
        const components = this._getActiveQuickLayoutInfo()?.components || [];
        if (components.length === 0) return [];
        const excludedSet = new Set(saved);
        return components
            .filter(component => excludedSet.has(component.name))
            .map(component => component.name);
    }

    /**
     * Populate the FFmpeg profile <select>.
     *
     * Built-in and user-defined profiles are split into <optgroup>s, but only
     * when at least one user-defined profile exists — otherwise the list stays
     * flat, preserving the original look for users without custom profiles.
     */
    _populateFfmpegProfileSelect(profiles, selectedValue) {
        const select = this.ffmpegProfileSelect;
        select.innerHTML = '';

        const addOption = (parent, profile) => {
            parent.appendChild(this._makeOption(profile.name, profile.display_name, {
                selected: Boolean(selectedValue) && profile.name === selectedValue,
                disabled: Boolean(profile.disabled),
            }));
        };

        const addGroup = (label, items) => {
            if (items.length === 0) return;
            const group = document.createElement('optgroup');
            group.label = label;
            for (const profile of items) addOption(group, profile);
            select.appendChild(group);
        };

        const hasCustom = profiles.some(p => p.is_builtin === false);
        if (!hasCustom) {
            for (const profile of profiles) addOption(select, profile);
        } else {
            // "Default" (empty name) stays as a leading top-level option.
            const defaultProfile = profiles.find(p => p.name === '');
            if (defaultProfile) addOption(select, defaultProfile);

            addGroup('Built-in', profiles.filter(p => p.is_builtin && p.name !== ''));
            addGroup('Custom', profiles.filter(p => p.is_builtin === false));
        }

        // If the previously-selected profile is no longer offered (e.g. a custom
        // profile was removed from ffmpeg-profiles.json), reconcile state to the
        // option the <select> actually shows, so render won't submit a missing
        // profile that gopro-dashboard would reject.
        if (selectedValue && !profiles.some(p => p.name === selectedValue)) {
            this.state.updateQuickConfig({ ffmpegProfile: select.value });
            this._updateFfmpegProfileHint(select.value);
        }
    }

    /**
     * Update FFmpeg profile hint text
     */
    _updateFfmpegProfileHint(profileName) {
        if (!this._ffmpegProfiles || !this.ffmpegProfileHint) return;

        const profile = this._ffmpegProfiles.find(p => p.name === profileName);
        if (profile) {
            this.ffmpegProfileHint.textContent = profile.description;
        } else {
            this.ffmpegProfileHint.textContent = '';
        }
    }

    /**
     * Check if selected map style requires API key and show warning
     */
    _checkMapStyleApiKey(styleName) {
        if (!this._mapStyles) return;

        const style = this._mapStyles.find(s => s.name === styleName);
        if (style && style.requires_api_key) {
            if (window.toast) {
                window.toast.warning(
                    `Map style "${style.display_name}" requires an API key. Preview may fail without it.`,
                    {
                        title: 'API Key Required',
                        duration: 6000,
                        action: 'Use OSM',
                        onAction: () => {
                            this.state.updateQuickConfig({ mapStyle: 'osm' });
                            this.mapStyleSelect.value = 'osm';
                        }
                    }
                );
            }
        }
    }

    _makeOption(value, label, { selected = false, disabled = false } = {}) {
        const opt = document.createElement('option');
        opt.value = value;
        opt.textContent = label;
        if (disabled) opt.disabled = true;
        if (selected) opt.selected = true;
        return opt;
    }

    _populateSelect(select, options, defaultValue) {
        select.innerHTML = '';
        for (const option of options) {
            select.appendChild(this._makeOption(option.value, option.label, {
                selected: Boolean(defaultValue) && option.value === defaultValue,
                disabled: Boolean(option.disabled),
            }));
        }
    }

    _capitalize(str) {
        return str.charAt(0).toUpperCase() + str.slice(1);
    }

    /**
     * Initialize UI components
     */
    _initComponents() {
        // File uploader
        const uploaderContainer = document.getElementById('file-uploader-container');
        this.fileUploader = new FileUploader(uploaderContainer, null, this.state);

        // Timeline
        const timelineContainer = document.getElementById('timeline-container');
        this.timeline = new Timeline(timelineContainer, this.state);

        // Mode toggle
        this.modeToggle = new ModeToggle(this.state);

        // GPX Options Panel
        const gpxOptionsContainer = document.getElementById('gpx-options-container');
        if (gpxOptionsContainer) {
            this.gpxOptionsPanel = new GpxOptionsPanel(gpxOptionsContainer, this.state);
        }

        // GPS Quality Card (sidebar)
        const gpsQualityContainer = document.getElementById('gps-quality-container');
        if (gpsQualityContainer) {
            this.gpsQualityCard = new GPSQualityCard(gpsQualityContainer, this.state);
        }

        // GPS Quality Indicator (header)
        const gpsIndicatorContainer = document.getElementById('gps-indicator-container');
        if (gpsIndicatorContainer) {
            this.gpsQualityIndicator = new GPSQualityIndicator(gpsIndicatorContainer, this.state);
        }

        // Render Modal
        this.renderModal = new RenderModal(this.state);

        // Batch Render Modal
        this.batchRenderModal = new BatchRenderModal(this.state, this._builtinLayoutNames);
    }

    /**
     * Attach event listeners
     */
    _attachEventListeners() {
        // Config changes trigger preview update
        this.layoutSelect.addEventListener('change', () => {
            this.state.updateQuickConfig({ layout: this.layoutSelect.value });
            this._syncWidgetExcludePicker();
            this._requestPreview();
        });

        this.unitsSpeedSelect.addEventListener('change', () => {
            this.state.updateQuickConfig({ unitsSpeed: this.unitsSpeedSelect.value });
            this._requestPreview();
        });

        this.unitsAltitudeSelect.addEventListener('change', () => {
            this.state.updateQuickConfig({ unitsAltitude: this.unitsAltitudeSelect.value });
            this._requestPreview();
        });

        this.unitsDistanceSelect.addEventListener('change', () => {
            this.state.updateQuickConfig({ unitsDistance: this.unitsDistanceSelect.value });
            this._requestPreview();
        });

        this.unitsTemperatureSelect.addEventListener('change', () => {
            this.state.updateQuickConfig({ unitsTemperature: this.unitsTemperatureSelect.value });
            this._requestPreview();
        });

        this.mapStyleSelect.addEventListener('change', () => {
            const newStyle = this.mapStyleSelect.value;
            this._checkMapStyleApiKey(newStyle);
            this.state.updateQuickConfig({ mapStyle: newStyle });
            this._requestPreview();
        });

        // FFmpeg profile change (no preview needed, only affects render)
        this.ffmpegProfileSelect.addEventListener('change', () => {
            const newProfile = this.ffmpegProfileSelect.value;
            this.state.updateQuickConfig({ ffmpegProfile: newProfile });
            this._updateFfmpegProfileHint(newProfile);
        });

        // Smooth animation (no preview needed, only affects render)
        this.smoothAnimationCheckbox.checked = this.state.quickConfig.smoothAnimation === true;
        this.smoothAnimationCheckbox.addEventListener('change', () => {
            this.state.updateQuickConfig({ smoothAnimation: this.smoothAnimationCheckbox.checked });
        });

        // GPS DOP Max change
        if (this.gpsDopMaxInput) {
            // Initialize from state
            this.gpsDopMaxInput.value = this.state.quickConfig.gpsDopMax;

            this.gpsDopMaxInput.addEventListener('change', () => {
                const value = parseFloat(this.gpsDopMaxInput.value) || 20;
                this.state.updateQuickConfig({ gpsDopMax: value });
                this._requestPreview();
            });
        }

        // GPS Speed Max change
        if (this.gpsSpeedMaxInput) {
            // Initialize from state
            this.gpsSpeedMaxInput.value = this.state.quickConfig.gpsSpeedMax;

            this.gpsSpeedMaxInput.addEventListener('change', () => {
                const value = parseFloat(this.gpsSpeedMaxInput.value) || 200;
                this.state.updateQuickConfig({ gpsSpeedMax: value });
                this._requestPreview();
            });
        }

        // Auto preview checkbox
        if (this.autoPreviewCheckbox) {
            // Initialize from state
            this.autoPreviewCheckbox.checked = this.state.autoPreview;

            this.autoPreviewCheckbox.addEventListener('change', () => {
                this.state.setAutoPreview(this.autoPreviewCheckbox.checked);
            });
        }

        // Refresh preview button
        const refreshBtn = document.getElementById('btn-refresh-preview');
        if (refreshBtn) {
            refreshBtn.addEventListener('click', () => this._generatePreview());
        }

        // Session changes
        this.state.on('session:changed', ({ restored }) => {
            this._autoLayoutPending = !restored;
            this._autoSelectLayoutForVideo();
            this._updateFileContext();
            this._requestPreview();
            this._analyzeTimeSync();
            this._updateCanvasSizeWarning();
        });

        // Files changed (secondary added/removed)
        this.state.on('files:changed', () => {
            this._updateFileContext();
            this._requestPreview();
            this._analyzeTimeSync();
            this._updateCanvasSizeWarning();
        });

        // GPX options changed
        this.state.on('gpxOptions:changed', () => {
            this._requestPreview();
        });

        // Time offset changed — re-analyze and debounce preview
        this.state.on('timeOffset:changed', ({ offset }) => {
            this._analyzeTimeSync();
            this._requestPreview();
        });

        this.state.on('session:cleared', () => {
            this._autoLayoutPending = false;
            // Abort any in-flight time sync request so stale responses
            // don't overwrite the cleared timeSyncInfo
            if (this._timeSyncAbortController) {
                this._timeSyncAbortController.abort();
                this._timeSyncAbortController = null;
            }
            this._hideFileContext();
            this._showPreviewEmpty();
        });

        // Timeline seek triggers preview
        this.state.on('timeline:seek', ({ timeMs }) => {
            this.statusFrameEl.textContent = `Frame: ${this.state.formatTime(timeMs)}`;
            if (this.state.mode === 'quick') {
                this._requestPreview();
            } else {
                this._requestPreviewForAdvanced();
            }
        });

        // Mode changes
        this.state.on('mode:changed', () => {
            this._autoSelectLayoutForVideo();
            // When switching modes, request preview if we have a valid session
            if (this.state.hasValidSession()) {
                // Small delay to let the UI update first
                setTimeout(() => this._generatePreview(), 100);
            }
            this._updateCanvasSizeWarning();
        });

        // Editor state changes (for Advanced mode)
        if (window.editorState) {
            editorState.on('widget:added', () => this._requestPreviewForAdvanced());
            editorState.on('widget:removed', () => this._requestPreviewForAdvanced());
            editorState.on('widget:updated', () => this._requestPreviewForAdvanced());
            editorState.on('property:changed', () => this._requestPreviewForAdvanced());
            // Canvas size mismatch warning
            editorState.on('layout:changed', () => this._updateCanvasSizeWarning());
            editorState.on('canvas:changed', () => this._updateCanvasSizeWarning());
        }

        // Canvas size inputs (Advanced Mode toolbar). Mirror the legacy editor's controls
        // so users can type a custom canvas size, not just match-to-video via the warning.
        const canvasWidthInput = document.getElementById('canvas-width');
        const canvasHeightInput = document.getElementById('canvas-height');
        if (canvasWidthInput) {
            canvasWidthInput.addEventListener('change', (e) => {
                const width = parseInt(e.target.value, 10);
                if (Number.isFinite(width) && width > 0) {
                    editorState?.updateCanvas({ width });
                }
            });
        }
        if (canvasHeightInput) {
            canvasHeightInput.addEventListener('change', (e) => {
                const height = parseInt(e.target.value, 10);
                if (Number.isFinite(height) && height > 0) {
                    editorState?.updateCanvas({ height });
                }
            });
        }
        // Reflect external canvas changes (template load, "resize to video" button) back into the inputs.
        if (window.editorState) {
            const syncInputs = () => {
                const c = editorState.layout?.canvas;
                if (!c) return;
                if (canvasWidthInput && canvasWidthInput.value !== String(c.width)) {
                    canvasWidthInput.value = c.width;
                }
                if (canvasHeightInput && canvasHeightInput.value !== String(c.height)) {
                    canvasHeightInput.value = c.height;
                }
            };
            editorState.on('canvas:changed', syncInputs);
            editorState.on('layout:changed', syncInputs);
            syncInputs();
        }

        // "Resize canvas to video" button inside the mismatch warning banner.
        // Unified Advanced Mode has no canvas-size input of its own — this button is the
        // only way for users to act on the warning's advice.
        const resizeCanvasBtn = document.getElementById('btn-resize-canvas-to-video');
        if (resizeCanvasBtn) {
            resizeCanvasBtn.addEventListener('click', () => this._resizeCanvasToVideo());
        }

        // Export button
        const exportBtn = document.getElementById('btn-export');
        if (exportBtn) {
            exportBtn.addEventListener('click', () => this._exportXML());
        }

        // Generate command button
        const cmdBtn = document.getElementById('btn-generate-cmd');
        if (cmdBtn) {
            cmdBtn.addEventListener('click', () => this._showCommandModal());
        }

        // Render video button
        const renderBtn = document.getElementById('btn-render');
        if (renderBtn) {
            renderBtn.addEventListener('click', () => this._handleRenderClick());
        }

        // Batch render button
        const batchRenderBtn = document.getElementById('btn-batch-render');
        if (batchRenderBtn) {
            batchRenderBtn.addEventListener('click', () => this._handleBatchRenderClick());
        }

        // Copy command button
        const copyBtn = document.getElementById('btn-copy-command');
        if (copyBtn) {
            copyBtn.addEventListener('click', () => this._copyCommand());
        }

        // Modal close
        document.querySelectorAll('[data-close-modal]').forEach(btn => {
            btn.addEventListener('click', () => {
                btn.closest('.modal-overlay').classList.remove('visible');
            });
        });

        // Close modal on overlay click
        // Skip manage-templates-modal as it has its own handler in TemplateManager
        document.querySelectorAll('.modal-overlay').forEach(overlay => {
            if (overlay.id === 'manage-templates-modal') return;
            overlay.addEventListener('click', (e) => {
                if (e.target === overlay) {
                    overlay.classList.remove('visible');
                }
            });
        });
    }

    /**
     * Try to restore session from localStorage
     */
    async _restoreSession() {
        // Use session ID from state (already restored from localStorage)
        const savedSessionId = this.state.sessionId;
        if (!savedSessionId) return;

        try {
            const response = await fetch(`/api/session/${savedSessionId}`);
            if (response.ok) {
                const data = await response.json();
                this.state.setSession(savedSessionId, data, { restored: true });
                this.showStatus('Session restored');
            } else {
                // Session not found on server - clear completely
                console.warn('Session not found on server, clearing local state');
                this.state.clearSession();
            }
        } catch (error) {
            console.error('Failed to restore session:', error);
            this.state.clearSession();
        }
    }

    /**
     * Update file context display in header
     */
    _updateFileContext() {
        const primaryFile = this.state.getPrimaryFile();
        if (!primaryFile) {
            this._hideFileContext();
            return;
        }

        const iconEl = this.fileContextEl.querySelector('.file-context-icon');
        const nameEl = this.fileContextEl.querySelector('.file-context-name');
        const resEl = this.fileContextEl.querySelector('.file-resolution');
        const fpsEl = this.fileContextEl.querySelector('.file-fps');
        const durEl = this.fileContextEl.querySelector('.file-duration');
        const gpsEl = this.fileContextEl.querySelector('.file-gps');

        iconEl.textContent = this.state.getFileTypeIcon(primaryFile.file_type);

        // Show primary filename, and secondary if present
        const secondaryFile = this.state.getSecondaryFile();
        if (secondaryFile) {
            nameEl.textContent = `${primaryFile.filename} + ${secondaryFile.filename}`;
        } else {
            nameEl.textContent = primaryFile.filename;
        }

        if (primaryFile.video_metadata) {
            const vm = primaryFile.video_metadata;
            resEl.textContent = vm.width && vm.height ? `${vm.width}x${vm.height}` : '';
            fpsEl.textContent = vm.frame_rate ? `${vm.frame_rate.toFixed(0)} FPS` : '';
            durEl.textContent = vm.duration_seconds ? this.state.formatTime(vm.duration_seconds * 1000) : '';
            // Show GPS badge if video has GPS (GoPro embedded, DJI meta or Novatek freeGPS) or if secondary GPX/FIT is attached
            const hasGps = vm.has_gps || vm.has_dji_meta || vm.has_novatek_gps || secondaryFile;
            gpsEl.textContent = hasGps ? 'GPS' : '';
            gpsEl.style.display = hasGps ? '' : 'none';
        } else if (primaryFile.gpx_fit_metadata) {
            const gm = primaryFile.gpx_fit_metadata;
            resEl.textContent = gm.gps_point_count ? `${gm.gps_point_count} points` : '';
            fpsEl.textContent = '';
            durEl.textContent = gm.duration_seconds ? this.state.formatTime(gm.duration_seconds * 1000) : '';
            gpsEl.textContent = 'GPS';
            gpsEl.style.display = '';
        } else {
            // Clear metadata display if no metadata available
            resEl.textContent = '';
            fpsEl.textContent = '';
            durEl.textContent = '';
            gpsEl.textContent = '';
            gpsEl.style.display = 'none';
        }

        this.fileContextEl.classList.remove('hidden');
    }

    _hideFileContext() {
        this.fileContextEl.classList.add('hidden');
    }

    /**
     * Match Quick Mode's pixel-based layout once per video load, without
     * changing a restored or manually selected layout on later UI events.
     */
    _autoSelectLayoutForVideo() {
        if (!this._autoLayoutPending || this.state.mode !== 'quick') return;
        this._autoLayoutPending = false;

        const video = this.state.getPrimaryFile()?.video_metadata;
        if (!video?.width || !video?.height) return;

        const matches = this._availableLayouts.filter(layout => layout.width === video.width && layout.height === video.height);
        const current = this.state.quickConfig.layout;
        if (matches.length === 0 || matches.some(layout => layout.name === current)) return;

        // Keep the layout family and variant (e.g. moto_1080_2bars → moto_2160_2bars).
        const family = name => name.replace(/\d{3,4}(x\d{3,4})?/, '');
        const isSrt = this.state.getSecondaryFile()?.file_type === 'srt';
        const pick = matches.find(layout => family(layout.name) === family(current))
            || (isSrt && matches.find(layout => layout.name.startsWith('dji-drone-')))
            || matches.find(layout => layout.name.startsWith('default-'))
            || matches[0];

        this.layoutSelect.value = pick.name;
        this.state.updateQuickConfig({ layout: pick.name });
        this._syncWidgetExcludePicker();
    }

    /**
     * Update the canvas-size mismatch warning banner in Advanced Mode.
     *
     * Shows when:
     * - Current mode is Advanced
     * - A primary video file is loaded with known width/height metadata
     * - An editor layout is loaded with known canvas width/height
     * - Canvas dimensions differ from video dimensions
     *
     * In any other case the banner is hidden. No automatic fix is applied —
     * this is purely informational so users understand why widgets may appear
     * misplaced on the rendered video (ffmpeg overlay compositing does not
     * scale the overlay to match the source video resolution).
     */
    _updateCanvasSizeWarning() {
        const banner = document.getElementById('canvas-size-warning');
        if (!banner) return;

        // Only show in Advanced Mode
        if (this.state.mode !== 'advanced') {
            banner.classList.add('hidden');
            return;
        }

        // Need video dims from primary file metadata
        const primary = this.state.getPrimaryFile?.();
        const videoMeta = primary?.video_metadata;
        const videoW = videoMeta?.width;
        const videoH = videoMeta?.height;

        // Need canvas dims from editor state
        const canvas = window.editorState?.layout?.canvas;
        const canvasW = canvas?.width;
        const canvasH = canvas?.height;

        if (!videoW || !videoH || !canvasW || !canvasH) {
            banner.classList.add('hidden');
            return;
        }

        // Same size — no mismatch
        if (canvasW === videoW && canvasH === videoH) {
            banner.classList.add('hidden');
            return;
        }

        // Mismatch — populate dims and show
        const canvasDimsEl = banner.querySelector('.canvas-dims');
        const videoDimsEl = banner.querySelector('.video-dims');
        if (canvasDimsEl) canvasDimsEl.textContent = `${canvasW}\u00D7${canvasH}`;
        if (videoDimsEl) videoDimsEl.textContent = `${videoW}\u00D7${videoH}`;
        // Also fill the .video-dims span embedded in the resize button (querySelector picks the
        // first match; iterate to cover both label + button).
        banner.querySelectorAll('.video-dims').forEach((el) => {
            el.textContent = `${videoW}\u00D7${videoH}`;
        });
        banner.classList.remove('hidden');
    }

    /**
     * Resize the editor canvas to match the loaded video's resolution.
     * Wired to the button inside the canvas-size mismatch warning banner; it's the
     * only canvas-size control in unified Advanced Mode.
     */
    _resizeCanvasToVideo() {
        if (!window.editorState) return;
        const primary = this.state.getPrimaryFile?.();
        const videoMeta = primary?.video_metadata;
        const width = videoMeta?.width;
        const height = videoMeta?.height;
        if (!width || !height) return;
        editorState.updateCanvas({ width, height });
        // updateCanvas emits 'canvas:changed', which retriggers _updateCanvasSizeWarning.
    }

    /**
     * Request debounced preview
     */
    _requestPreview() {
        if (!this.state.hasValidSession()) return;
        if (this.state.mode !== 'quick') return;
        if (!this.state.autoPreview) return;  // Skip if auto-preview disabled

        this.previewDebouncer.request(async (signal) => {
            await this._generatePreview(signal);
        });
    }

    /**
     * Request preview for Advanced mode
     */
    _requestPreviewForAdvanced() {
        if (!this.state.hasValidSession()) return;
        if (this.state.mode !== 'advanced') return;
        if (!this.state.autoPreview) return;  // Skip if auto-preview disabled

        // Auto-preview in advanced mode too
        this.previewDebouncer.request(async (signal) => {
            await this._generatePreview(signal);
        });
    }

    /**
     * Analyze time sync between video and GPX
     */
    async _analyzeTimeSync() {
        // Cancel any in-flight request before checking conditions,
        // so stale responses never overwrite state after context changes
        if (this._timeSyncAbortController) {
            this._timeSyncAbortController.abort();
            this._timeSyncAbortController = null;
        }

        if (!this.state.hasValidSession() || !this.state.isMergeMode()) {
            this.state.timeSyncInfo = null;
            this.state.emit('timeSyncInfo:changed', null);
            return;
        }
        this._timeSyncAbortController = new AbortController();
        const { signal } = this._timeSyncAbortController;

        try {
            const response = await fetch('/api/time-sync/analyze', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    session_id: this.state.sessionId,
                    time_offset_seconds: this.state.quickConfig.timeOffsetSeconds || 0
                }),
                signal
            });

            if (response.ok) {
                const data = await response.json();
                this.state.timeSyncInfo = data;
                this.state.emit('timeSyncInfo:changed', data);
            } else {
                this.state.timeSyncInfo = null;
                this.state.emit('timeSyncInfo:changed', null);
            }
        } catch (error) {
            if (error.name === 'AbortError') return;
            console.warn('Time sync analysis failed:', error);
            this.state.timeSyncInfo = null;
            this.state.emit('timeSyncInfo:changed', null);
        }
    }

    /**
     * Generate preview
     */
    async _generatePreview(signal) {
        if (!this.state.hasValidSession()) {
            this._showPreviewEmpty();
            return;
        }

        this._showPreviewLoading();

        try {
            const config = this.state.getPreviewConfig();

            let response;
            if (this.state.mode === 'quick') {
                // Use main preview API
                response = await fetch('/api/preview', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        session_id: config.sessionId,
                        layout: config.layout,
                        frame_time_ms: Math.round(config.frameTimeMs),
                        units_speed: config.unitsSpeed,
                        units_altitude: config.unitsAltitude,
                        units_distance: config.unitsDistance,
                        units_temperature: config.unitsTemperature,
                        map_style: config.mapStyle,
                        font: config.font,
                        font_index: config.fontIndex,
                        gps_dop_max: config.gpsDopMax,
                        gps_speed_max: config.gpsSpeedMax,
                        video_time_alignment: config.videoTimeAlignment || 'auto',
                        time_offset_seconds: config.timeOffsetSeconds || 0,
                        exclude: this.getEffectiveExcludedWidgets()
                    }),
                    signal
                });
            } else {
                // Use editor preview API
                const frameTimeMs = Math.round(config.frameTimeMs);
                console.log('Advanced preview config:', {
                    session_id: config.sessionId,
                    layout_id: config.layout?.id,
                    layout_widgets: config.layout?.widgets?.length,
                    frame_time_ms: frameTimeMs,
                    units_speed: config.unitsSpeed,
                    units_altitude: config.unitsAltitude,
                    units_distance: config.unitsDistance,
                    units_temperature: config.unitsTemperature,
                    map_style: config.mapStyle,
                    gps_dop_max: config.gpsDopMax,
                    gps_speed_max: config.gpsSpeedMax
                });
                response = await fetch('/api/editor/preview', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        session_id: config.sessionId,
                        layout: config.layout,
                        frame_time_ms: frameTimeMs,
                        units_speed: config.unitsSpeed,
                        units_altitude: config.unitsAltitude,
                        units_distance: config.unitsDistance,
                        units_temperature: config.unitsTemperature,
                        map_style: config.mapStyle,
                        font: config.font,
                        font_index: config.fontIndex,
                        gps_dop_max: config.gpsDopMax,
                        gps_speed_max: config.gpsSpeedMax,
                        video_time_alignment: config.videoTimeAlignment || 'auto',
                        time_offset_seconds: config.timeOffsetSeconds || 0
                    }),
                    signal
                });
            }

            if (!response.ok) {
                const error = await response.json();
                // Check if session/file not found - need to clear session
                if (response.status === 404) {
                    console.warn('Session file not found, clearing session');
                    this.state.clearSession();
                    throw new Error('File not found. Please re-upload your file.');
                }
                throw new Error(error.detail || 'Preview failed');
            }

            const data = await response.json();

            this._showPreview(data.image_base64);
            this.showStatus(`Preview at ${this.state.formatTime(data.frame_time_ms)}`);

        } catch (error) {
            if (error.name === 'AbortError') return;
            console.error('Preview failed:', error);

            // Handle specific error types with toast notifications
            this._handlePreviewError(error);

            // Hide preview image on error in advanced mode
            if (this.state.mode === 'advanced') {
                const canvasPreviewImg = document.getElementById('canvas-preview-image');
                if (canvasPreviewImg) {
                    canvasPreviewImg.classList.remove('visible');
                }
            }
            this._showPreviewEmpty();
        }
    }

    _showPreviewEmpty() {
        // Only show empty state in Quick mode
        if (this.state.mode === 'quick') {
            this.previewEmptyEl.classList.remove('force-hidden');
            this.previewEmptyEl.style.display = 'flex';
        }
        this._hidePreviewLoading();
        this.previewContainerEl.classList.add('hidden');
    }

    _showPreviewLoading() {
        this.previewEmptyEl.style.display = 'none';
        // Show spinner on refresh button
        if (this.refreshBtn) {
            this.refreshBtn.classList.add('loading');
        }
    }

    _hidePreviewLoading() {
        if (this.refreshBtn) {
            this.refreshBtn.classList.remove('loading');
        }
    }

    _showPreview(imageBase64) {
        console.log('_showPreview called, mode:', this.state.mode);

        // Always hide empty and loading states
        if (this.previewEmptyEl) {
            this.previewEmptyEl.classList.add('force-hidden');
            this.previewEmptyEl.style.display = 'none';
            console.log('previewEmptyEl hidden');
        }
        this._hidePreviewLoading();

        if (this.state.mode === 'quick') {
            // Quick mode: show in preview container
            this.previewContainerEl.classList.remove('hidden');
            const imgSrc = `data:image/png;base64,${imageBase64}`;
            console.log('Quick mode: setting preview image, base64 length:', imageBase64?.length);

            // Add load/error handlers for debugging
            this.previewImageEl.onload = () => {
                console.log('Quick mode: image loaded, natural size:',
                    this.previewImageEl.naturalWidth, 'x', this.previewImageEl.naturalHeight);
            };
            this.previewImageEl.onerror = (e) => {
                console.error('Quick mode: image failed to load:', e);
            };

            this.previewImageEl.src = imgSrc;
        } else {
            // Advanced mode: show preview image behind canvas
            const canvasPreviewImg = document.getElementById('canvas-preview-image');
            const canvasEl = document.getElementById('canvas');
            const canvasSpacer = document.getElementById('canvas-spacer');
            if (canvasPreviewImg && canvasEl) {
                // Add load/error handlers for debugging
                canvasPreviewImg.onload = () => {
                    console.log('Advanced mode: image loaded, natural size:',
                        canvasPreviewImg.naturalWidth, 'x', canvasPreviewImg.naturalHeight);
                    console.log('Advanced mode: display size:',
                        canvasPreviewImg.offsetWidth, 'x', canvasPreviewImg.offsetHeight);
                };
                canvasPreviewImg.onerror = (e) => {
                    console.error('Advanced mode: image failed to load:', e);
                };

                canvasPreviewImg.src = `data:image/png;base64,${imageBase64}`;
                // Match the canvas transform scale
                const scale = parseFloat(canvasEl.style.transform?.match(/scale\(([\d.]+)\)/)?.[1] || 1);
                canvasPreviewImg.style.transform = `scale(${scale})`;
                canvasPreviewImg.style.transformOrigin = '0 0';
                // Sync width/height with canvas
                const canvasWidth = parseInt(canvasEl.style.width) || 1920;
                const canvasHeight = parseInt(canvasEl.style.height) || 1080;
                canvasPreviewImg.style.width = `${canvasWidth}px`;
                canvasPreviewImg.style.height = `${canvasHeight}px`;
                canvasPreviewImg.classList.add('visible');

                // Update spacer to enable proper scrolling
                // (Absolutely positioned elements don't contribute to overflow)
                if (canvasSpacer) {
                    const padding = 40; // 20px padding on each side
                    canvasSpacer.style.width = `${canvasWidth * scale + padding}px`;
                    canvasSpacer.style.height = `${canvasHeight * scale + padding}px`;
                }

                console.log('Canvas preview image set, scale:', scale, 'size:', canvasWidth, 'x', canvasHeight);
            }
        }
    }

    /**
     * Export layout to XML
     */
    async _exportXML() {
        try {
            this.showStatus('Exporting...');

            let response;
            if (this.state.mode === 'advanced' && window.editorState?.layout) {
                response = await apiClient.exportToXML(editorState.layout);
            } else {
                // For quick mode, we can't export (it uses predefined layouts)
                window.toast.error('Export is only available in Advanced mode. Switch to Advanced mode to create and export custom layouts.', { title: 'Export Not Available' });
                return;
            }

            // Download file
            const blob = new Blob([response.xml], { type: 'application/xml' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = response.filename;
            a.click();
            URL.revokeObjectURL(url);

            this.showStatus('XML exported');

        } catch (error) {
            console.error('Export failed:', error);
            window.toast.error(error.message, { title: 'Export Failed' });
        }
    }

    /**
     * Show command modal
     */
    async _showCommandModal() {
        if (!this.state.hasValidSession()) {
            window.toast.error('Please upload a video file first', { title: 'No File Uploaded' });
            return;
        }

        try {
            const config = this.state.getPreviewConfig();

            // Build request payload (output_filename auto-generated from input file if not specified)
            // Defaults must match backend constants.py
            const requestPayload = {
                session_id: config.sessionId,
                units_speed: config.unitsSpeed || 'kph',
                units_altitude: config.unitsAltitude || 'metre',
                units_distance: config.unitsDistance || 'km',
                units_temperature: config.unitsTemperature || 'degC',
                map_style: config.mapStyle || 'osm',
                font: config.font,
                font_index: config.fontIndex,
                ffmpeg_profile: this.state.quickConfig.ffmpegProfile || null,
                smooth_animation: this.state.quickConfig.smoothAnimation === true
            };

            // Add GPX/FIT options if applicable
            const gpxFitOptions = this.state.getGpxFitOptions();
            if (gpxFitOptions) {
                requestPayload.gpx_fit_options = gpxFitOptions;
            }

            // Handle layout based on mode
            if (this.state.mode === 'quick') {
                // Quick mode: use predefined layout name
                requestPayload.layout = config.layout;
                requestPayload.exclude = this.getEffectiveExcludedWidgets();
            } else {
                // Advanced mode: check for selected template
                const templateManager = this.modeToggle?.templateManager;
                const selectedTemplate = templateManager?.getSelectedTemplate();

                if (selectedTemplate && selectedTemplate.type === 'custom') {
                    // Custom template: get file path from backend
                    const templateService = new TemplateService();
                    try {
                        const pathResponse = await templateService.getTemplatePath(selectedTemplate.name);
                        requestPayload.layout = 'xml';
                        requestPayload.layout_xml_path = pathResponse.file_path;
                    } catch (err) {
                        throw new Error(`Template "${selectedTemplate.name}" not found. Please save your layout first.`);
                    }
                } else if (selectedTemplate && selectedTemplate.type === 'predefined') {
                    // Predefined template: use layout name
                    requestPayload.layout = selectedTemplate.name;
                } else {
                    // No template selected
                    throw new Error('Please save your layout as a template first, or select a template.');
                }
            }

            const response = await fetch('/api/command', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(requestPayload)
            });

            if (!response.ok) {
                const error = await response.json();
                throw new Error(error.detail || 'Failed to generate command');
            }

            const data = await response.json();

            document.getElementById('command-output').textContent = data.command;
            document.getElementById('command-modal').classList.add('visible');

        } catch (error) {
            console.error('Command generation failed:', error);
            window.toast.error(error.message, { title: 'Command Generation Failed' });
        }
    }

    /**
     * Handle render button click
     */
    async _handleRenderClick() {
        if (!this.state.hasValidSession()) {
            window.toast.error('Please upload a video file first', { title: 'No File Uploaded' });
            return;
        }

        // Build render config based on current mode
        const config = {};

        if (this.state.mode === 'quick') {
            // Quick mode: use predefined layout
            config.layout = this.state.quickConfig.layout;
        } else {
            // Advanced mode: check for selected template
            const templateManager = this.modeToggle?.templateManager;
            const selectedTemplate = templateManager?.getSelectedTemplate();

            if (selectedTemplate && selectedTemplate.type === 'custom') {
                // Custom template: get file path from backend
                const templateService = new TemplateService();
                try {
                    const pathResponse = await templateService.getTemplatePath(selectedTemplate.name);
                    config.layout = 'xml';
                    config.layout_xml_path = pathResponse.file_path;
                } catch (err) {
                    window.toast.error(`Template "${selectedTemplate.name}" not found. Please save your layout first.`, { title: 'Template Not Found' });
                    return;
                }
            } else if (selectedTemplate && selectedTemplate.type === 'predefined') {
                // Predefined template: use layout name
                config.layout = selectedTemplate.name;
            } else {
                window.toast.error('Please save your layout as a template first, or select a template.', { title: 'No Template Selected' });
                return;
            }
        }

        // Start render
        this.renderModal.startRender(config);
    }

    /**
     * Handle batch render button click
     */
    _handleBatchRenderClick() {
        this.batchRenderModal.open();
    }

    /**
     * Copy command to clipboard
     */
    async _copyCommand() {
        const command = document.getElementById('command-output').textContent;
        try {
            await navigator.clipboard.writeText(command);
            this.showStatus('Command copied to clipboard', 'success');
        } catch (error) {
            console.error('Copy failed:', error);
            window.toast.error('Failed to copy command to clipboard', { title: 'Copy Failed' });
        }
    }

    /**
     * Handle preview errors with smart detection and user-friendly messages
     */
    _handlePreviewError(error) {
        const message = error.message || 'Unknown error';

        // Detect API key errors
        if (message.includes("API key") || message.includes("API keys") || message.includes("can't give key")) {
            // Extract map style name from error if possible
            const mapMatch = message.match(/API '(\w+)'/);
            const mapStyle = mapMatch ? mapMatch[1] : this.state.quickConfig.mapStyle;

            if (window.toast) {
                window.toast.showApiKeyError(mapStyle);
            }
            this.showStatus(`Map "${mapStyle}" requires API key`, 'error');
            return;
        }

        // Detect GPS data errors
        if (message.includes("GPS data") || message.includes("No GPS")) {
            if (window.toast) {
                window.toast.error(message, {
                    title: 'GPS Data Missing',
                    duration: 8000
                });
            }
            this.showStatus('No GPS data found', 'error');
            return;
        }

        // Detect file not found errors
        if (message.includes("File not found") || message.includes("not found")) {
            if (window.toast) {
                window.toast.error(message, {
                    title: 'File Not Found',
                    action: 'Re-upload',
                    onAction: () => {
                        // Clear session and show upload
                        this.state.clearSession();
                    }
                });
            }
            this.showStatus('File not found', 'error');
            return;
        }

        // Generic error - show toast for visibility
        if (window.toast) {
            window.toast.error(message, {
                title: 'Preview Failed',
                duration: 6000
            });
        }
        this.showStatus('Preview failed', 'error');
    }

    /**
     * Show status message
     */
    showStatus(message, type = 'info') {
        this.statusMessageEl.textContent = message;
        this.statusMessageEl.className = 'status-message';
        if (type === 'error') {
            this.statusMessageEl.classList.add('error');
        } else if (type === 'success') {
            this.statusMessageEl.classList.add('success');
        }
    }
}

// Initialize app when DOM is ready
document.addEventListener('DOMContentLoaded', async () => {
    window.app = new UnifiedApp();
    await window.app.init();
});
