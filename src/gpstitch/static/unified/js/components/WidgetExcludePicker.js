/**
 * WidgetExcludePicker - Popover checklist for showing/hiding named layout widgets
 * in Quick Mode. Styled consistently with FontPicker.
 *
 * Checkbox semantics: checked = visible, unchecked = excluded.
 * The excluded set is stored globally across layouts so preferences survive
 * layout switches; the trigger and "Show all" operate on the active layout's
 * components while preserving saved exclusions for other layouts.
 */

class WidgetExcludePicker {
    /**
     * @param {HTMLElement} container - Element to render the trigger button into
     * @param {Object} options
     * @param {function(string[])} options.onChange - Called with the updated global excluded names array
     */
    constructor(container, { onChange }) {
        this.container = container;
        this.onChange = onChange;
        this.components = [];
        this.excluded = new Set();
        this._parentByName = new Map();
        this._rowMap = new Map();

        this._render();
        this._attachListeners();
    }

    static _el(tag, className, text) {
        const element = document.createElement(tag);
        if (className) element.className = className;
        if (text !== undefined) element.textContent = text;
        return element;
    }

    static _shouldShowXmlName(component) {
        const normalizedName = component.name.toLowerCase();
        const normalizedLabel = component.label.toLowerCase().replace(/\s+/g, '');
        return normalizedName !== normalizedLabel;
    }

    _render() {
        this.trigger = WidgetExcludePicker._el('button', 'widget-exclude-trigger');
        this.trigger.type = 'button';
        this.trigger.id = 'exclude-widgets-trigger';
        this.trigger.setAttribute('aria-haspopup', 'dialog');
        this.trigger.setAttribute('aria-expanded', 'false');
        this.container.appendChild(this.trigger);

        this.summaryEl = WidgetExcludePicker._el('span', 'widget-exclude-summary');
        this.resetBtn = WidgetExcludePicker._el('button', 'widget-exclude-reset', 'Show all');
        this.resetBtn.type = 'button';
        this.resetBtn.id = 'exclude-widgets-reset';

        this.header = WidgetExcludePicker._el('div', 'widget-exclude-header');
        this.header.append(this.summaryEl, this.resetBtn);

        this.list = WidgetExcludePicker._el('div', 'widget-exclude-list');
        this.list.id = 'exclude-widgets-list';

        this.popover = WidgetExcludePicker._el('div', 'widget-exclude-popover hidden');
        this.popover.id = 'exclude-widgets-popover';
        this.popover.setAttribute('role', 'dialog');
        this.popover.setAttribute('aria-label', 'Overlay widgets');
        this.popover.append(this.header, this.list);
        document.body.appendChild(this.popover);

        this._renderTrigger();
    }

    _attachListeners() {
        this.trigger.addEventListener('click', () => {
            if (this.trigger.disabled) return;
            if (this.isOpen()) {
                this.close();
            } else {
                this.open();
            }
        });

        this.resetBtn.addEventListener('click', () => this._showAllForCurrentLayout());

        // Close on Escape while open
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && this.isOpen()) {
                e.preventDefault();
                this.close({ restoreFocus: true });
            }
        });

        // Close on outside click, scroll outside popover, and window resize
        document.addEventListener('mousedown', (e) => {
            if (this.isOpen() && !this.popover.contains(e.target) && !this.trigger.contains(e.target)) {
                this.close();
            }
        });
        document.addEventListener('scroll', (e) => {
            if (this.isOpen() && !this.popover.contains(e.target)) this.close();
        }, true);
        window.addEventListener('resize', () => this.isOpen() && this.close());
    }

    /**
     * Update the components list for the active layout and optionally sync excluded names.
     * @param {Array<{name: string, label: string, parent: string|null}>} components
     * @param {string[]|null} [excluded]
     */
    setLayoutComponents(components, excluded = null) {
        this.components = Array.isArray(components) ? components : [];
        this._parentByName = new Map(this.components.map(c => [c.name, c.parent || null]));
        if (excluded !== null) {
            this.excluded = new Set(excluded);
        }
        if (this.components.length === 0 && this.isOpen()) {
            this.close();
        }
        this._renderTrigger();
        if (this.isOpen()) {
            this._renderList();
            this._position();
        }
    }

    /**
     * Update the global excluded widget names.
     * @param {string[]} excluded
     */
    setExcluded(excluded) {
        this.excluded = new Set(Array.isArray(excluded) ? excluded : []);
        this._renderTrigger();
        if (this.isOpen()) {
            this._syncRowsState();
        }
    }

    isOpen() {
        return !this.popover.classList.contains('hidden');
    }

    open() {
        if (this.components.length === 0) return;
        this.popover.classList.remove('hidden');
        this.trigger.setAttribute('aria-expanded', 'true');
        this._renderList();
        this._position();
        this.list.querySelector('input')?.focus();
    }

    close({ restoreFocus = false } = {}) {
        if (!this.isOpen()) return;
        this.popover.classList.add('hidden');
        this.trigger.setAttribute('aria-expanded', 'false');
        if (restoreFocus) this.trigger.focus();
    }

    _position() {
        const rect = this.trigger.getBoundingClientRect();
        const width = Math.max(rect.width, 280);
        const margin = 8;
        // Right-align with trigger since #config-panel sits at the right edge
        const left = Math.max(margin, Math.min(rect.right - width, window.innerWidth - width - margin));
        const spaceBelow = window.innerHeight - rect.bottom - margin;
        const spaceAbove = rect.top - margin;
        const openUp = spaceBelow < 240 && spaceAbove > spaceBelow;
        const maxHeight = Math.min(400, openUp ? spaceAbove : spaceBelow);

        this.popover.style.left = `${left}px`;
        this.popover.style.width = `${width}px`;
        this.popover.style.maxHeight = `${maxHeight}px`;
        this.popover.style.top = openUp ? '' : `${rect.bottom + 4}px`;
        this.popover.style.bottom = openUp ? `${window.innerHeight - rect.top + 4}px` : '';
    }

    _getActiveExcludedComponents() {
        return this.components.filter(c => this.excluded.has(c.name));
    }

    _findExcludedAncestor(name) {
        const visited = new Set([name]);
        let parent = this._parentByName.get(name) || null;
        while (parent && !visited.has(parent)) {
            if (this.excluded.has(parent)) return parent;
            visited.add(parent);
            parent = this._parentByName.get(parent) || null;
        }
        return null;
    }

    _getDepth(name) {
        const visited = new Set([name]);
        let depth = 0;
        let parent = this._parentByName.get(name) || null;
        while (parent && !visited.has(parent)) {
            depth += 1;
            visited.add(parent);
            parent = this._parentByName.get(parent) || null;
        }
        return depth;
    }

    _renderTrigger() {
        if (this.components.length === 0) {
            this.trigger.disabled = true;
            this.trigger.replaceChildren(
                WidgetExcludePicker._el('span', 'widget-exclude-trigger-label is-empty', 'No selectable widgets')
            );
            this.trigger.title = 'This layout has no named widgets to exclude';
            return;
        }

        this.trigger.disabled = false;
        const activeExcluded = this._getActiveExcludedComponents();
        if (activeExcluded.length === 0) {
            this.trigger.replaceChildren(
                WidgetExcludePicker._el('span', 'widget-exclude-trigger-label', 'All shown')
            );
            this.trigger.title = 'All overlay widgets are visible';
        } else {
            this.trigger.replaceChildren(
                WidgetExcludePicker._el('span', 'widget-exclude-trigger-label has-excluded', `${activeExcluded.length} hidden`)
            );
            this.trigger.title = `Hidden: ${activeExcluded.map(c => c.label).join(', ')}`;
        }
    }

    _updateHeader() {
        const total = this.components.length;
        const hiddenCount = this._getActiveExcludedComponents().length;
        const shownCount = total - hiddenCount;
        this.summaryEl.textContent = `${shownCount} of ${total} shown`;
        this.resetBtn.disabled = hiddenCount === 0;
    }

    _renderList() {
        this._rowMap.clear();
        this.list.replaceChildren();
        this._updateHeader();

        for (const component of this.components) {
            const depth = this._getDepth(component.name);
            const row = WidgetExcludePicker._el('label', 'widget-exclude-option');
            row.dataset.widgetName = component.name;
            if (component.parent) {
                row.dataset.parent = component.parent;
                row.classList.add('is-child');
                row.style.setProperty('--widget-depth', String(depth));
            }

            const checkbox = WidgetExcludePicker._el('input', 'widget-exclude-checkbox');
            checkbox.type = 'checkbox';
            checkbox.checked = !this.excluded.has(component.name);
            checkbox.addEventListener('change', () => this._toggleWidget(component.name, checkbox.checked));

            const textWrap = WidgetExcludePicker._el('span', 'widget-exclude-text');
            textWrap.appendChild(WidgetExcludePicker._el('span', 'widget-exclude-label', component.label));
            if (WidgetExcludePicker._shouldShowXmlName(component)) {
                textWrap.appendChild(WidgetExcludePicker._el('span', 'widget-exclude-name', component.name));
            }

            row.append(checkbox, textWrap);
            this._rowMap.set(component.name, { row, checkbox });
            this.list.appendChild(row);
        }

        this._syncRowsState();
    }

    _syncRowsState() {
        this._updateHeader();
        for (const component of this.components) {
            const entry = this._rowMap.get(component.name);
            if (!entry) continue;
            const isExcluded = this.excluded.has(component.name);
            const excludedAncestor = this._findExcludedAncestor(component.name);
            entry.checkbox.checked = !isExcluded;
            entry.row.classList.toggle('is-excluded', isExcluded);
            entry.row.classList.toggle('hidden-by-parent', Boolean(excludedAncestor));
            entry.row.title = excludedAncestor
                ? `Hidden because parent "${excludedAncestor}" is hidden`
                : '';
        }
    }

    _toggleWidget(name, isVisible) {
        if (isVisible) {
            this.excluded.delete(name);
        } else {
            this.excluded.add(name);
        }
        this._renderTrigger();
        this._syncRowsState();
        this.onChange(Array.from(this.excluded));
    }

    _showAllForCurrentLayout() {
        let changed = false;
        for (const component of this.components) {
            if (this.excluded.delete(component.name)) {
                changed = true;
            }
        }
        if (!changed) return;
        this._renderTrigger();
        this._syncRowsState();
        this.onChange(Array.from(this.excluded));
    }
}

// Export
window.WidgetExcludePicker = WidgetExcludePicker;
