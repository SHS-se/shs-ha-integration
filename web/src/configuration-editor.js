const TABS = [["energy", "Energy & planning"], ["devices", "Devices"], ["rooms", "Rooms"], ["notifications", "Notifications"]];
const DEVICE_SETTINGS = [["category", "Category"], ["control_type", "Control method"], ["load_type", "Load characteristic"]];
const DEVICE_MODES = [["control_verification", "Verification"], ["controlling", "Controlling"]];
const SCHEDULE_ACTIONS = {
  heating: { label: "Heating", colour: "#f5a38a" },
  cooling: { label: "Cooling", colour: "#a8cfe8" },
  charging: { label: "Charging", colour: "#9dc4ad" },
  discharging: { label: "Discharging", colour: "#f6c573" },
  general: { label: "On / automatic", colour: "#4a90c5" },
  idle: { label: "Idle / no request", colour: "var(--secondary-background-color)" },
};
const MAPPINGS_KEY = "device_control_mappings";
function projectDeviceFields(catalog, {category, control_type, load_type}) {
  const row = catalog.rows[`${category}:${control_type || ""}`];
  return row.fields.map(index => {
    const field = catalog.fields[index];
    return { ...field, promoted: field.show_for_load === load_type && Boolean(load_type) };
  });
}

function activeDeviceMapping(fields, controlType, draft) {
  if (!controlType || !draft) return null;
  return Object.fromEntries([
    ["control_type", controlType],
    ...fields.filter(field => Object.hasOwn(draft, field.key)).map(field => [field.key, draft[field.key]]),
  ]);
}

const FRONTEND_VERSION = "app-configuration-v1";
const PANEL_ELEMENT = "shs-configuration-editor";

function newRequestId() {
  // getRandomValues is also available to Home Assistant served over local HTTP.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

class ShsEnergyConfigPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._backend = undefined;
    this._panel = undefined;
    this._data = undefined;
    this._draft = undefined;
    this._savedDraft = undefined;
    this._tab = "energy";
    this._search = "";
    this._room = "";
    this._category = "";
    this._scheduleSearch = this._scheduleRoom = this._scheduleCategory = this._scheduleMode = "";
    this._showExcluded = false;
    this._expanded = new Set(["room-connections"]);
    this._added = new Set();
    this._fullHorizon = false;
    this._selectedSlot = null;
    this._loading = false;
    this._refreshing = false;
    this._saving = false;
    this._savingDeviceKey = "";
    this._deviceErrors = {};
    this._roomDrafts = new Map();
    this._doorwayDraft = null;
    this._error = "";
    this._notice = "";
    this._entryId = new URLSearchParams(window.location.search).get("config_entry");
    this._linkedField = new URLSearchParams(window.location.hash.split("?")[1] || window.location.search);
    this._boundClick = (event) => this._onClick(event);
    this._boundChange = (event) => this._onChange(event);
    this._boundInput = (event) => this._onChange(event);
    this._boundBeforeUnload = (event) => {
      if (!this._dirty) return;
      event.preventDefault();
      event.returnValue = "";
    };
  }

  set dark(value) { this._dark = Boolean(value); if (this._data) this._renderBackground(); }

  async _request(message) {
    const result = await this._backend.request({ ...message,
      expected_revision: message.expected_revision ?? this._data?.revision,
      request_id: message.request_id ?? newRequestId() });
    if (result?.revision && ["save", "save_device"].includes(message.action) && this._data) {
      this._data.revision = result.revision;
    }
    return result;
  }

  set backend(value) {
    this._backend = value;
    // A failed load waits for
    // Try again instead of retrying behind the spinner and hiding its error.
    if (this.isConnected && !this._data && !this._loading && !this._error) {
      this._load(true);
    }
  }

  set panel(value) {
    this._panel = value;
  }

  connectedCallback() {
    this.shadowRoot.addEventListener("click", this._boundClick);
    this.shadowRoot.addEventListener("change", this._boundChange);
    this.shadowRoot.addEventListener("input", this._boundInput);
    window.addEventListener("beforeunload", this._boundBeforeUnload);
    this._poller = setInterval(() => {
      if (this._refreshing || Date.now() - (this._lastPollAt || 0) >= 30000) this._poll();
    }, 1000);
    this._render();
    if (this._backend && !this._data && !this._loading) {
      this._load(true);
    }
  }

  disconnectedCallback() {
    this.shadowRoot.removeEventListener("click", this._boundClick);
    this.shadowRoot.removeEventListener("change", this._boundChange);
    this.shadowRoot.removeEventListener("input", this._boundInput);
    window.removeEventListener("beforeunload", this._boundBeforeUnload);
    clearInterval(this._poller);
    clearTimeout(this._refreshWarningTimer);
    clearTimeout(this._loadRetryTimer);
  }

  _clone(value) {
    return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
  }

  _escape(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }

  _label(value) { return this._data?.labels?.[value] || "Not available"; }

  _time(value) {
    return value ? new Date(value).toLocaleString(this._data?.locale?.language || undefined, { timeZone: this._data?.locale?.timezone, dateStyle: "medium", timeStyle: "short" }) : "Not yet";
  }

  _generalFields() {
    const owned = new Set((this._data.devices || []).flatMap(d => d.system_fields || []).map(f => f.key));
    return this._data.sections.flatMap(section => [...(section.toggle ? [section.toggle] : []), ...section.fields])
      .filter(f => !owned.has(f.key) && !f.key.endsWith("_control_enabled"));
  }

  _deviceMeterIds() {
    return new Set((this._data.devices || []).filter(device => device.meter_room).map(device => device.statistic_id));
  }

  _isIndividualMeterField(key) {
    return (this._data.device_categories || []).some(category => key === `entities_${category}`);
  }

  _energyValue(key, value, deviceMeters) {
    return this._isIndividualMeterField(key) && Array.isArray(value)
      ? value.filter(id => !deviceMeters.has(id)) : value;
  }

  _energySourceSections() {
    return this._data.sections.filter(section => section.tab === "energy" && section.id !== "sharing");
  }

  _energySections(deviceMeters) {
    const deviceCategories = new Set((this._data.devices || []).filter(device => device.meter_room).map(device => `entities_${device.category}`));
    return this._energySourceSections().map(section => {
      if (section.id !== "metering") return section;
      const fields = section.fields.filter(({key}) => {
        if (!this._isIndividualMeterField(key)) return true;
        const meters = [this._savedDraft[key], this._draft[key]].flatMap(value => Array.isArray(value) ? value : []);
        return meters.some(id => !deviceMeters.has(id)) || (!meters.length && !deviceCategories.has(key));
      });
      return {...section, fields, description: "Whole-home and standalone energy meters. Individual Energy Dashboard meters are listed under Devices."};
    });
  }

  _patch(fields) {
    return Object.fromEntries(fields.filter(f => JSON.stringify(this._draft[f.key]) !== JSON.stringify(this._savedDraft[f.key]))
      .map(f => [f.key, this._draft[f.key] ?? null]));
  }

  get _dirty() {
    return JSON.stringify(this._draft) !== JSON.stringify(this._savedDraft)
      || Boolean(this._doorwayDraft)
      || this._roomDrafts?.size > 0
      || [...(this._deviceDrafts?.keys() || [])].some(key => this._deviceDirty(key));
  }

  get _configurationDirty() { return Object.keys(this._patch(this._generalFields())).length > 0; }

  _systemFields(device, section) {
    const planning = new Set((device?.planning_fields || []).map(f => f.key));
    return (device?.system_fields || []).filter(f => !section || (section === "planning" ? planning.has(f.key) : !planning.has(f.key)));
  }

  _deviceDirty(deviceKey, section) {
    const device = this._data?.devices?.find(d => d.key === deviceKey);
    return (section !== "planning" && Object.keys(this._deviceDrafts?.get(deviceKey)?.settings || {}).length > 0)
      || (section !== "planning" && JSON.stringify(this._draft?.[MAPPINGS_KEY]?.[deviceKey]) !== JSON.stringify(this._savedDraft?.[MAPPINGS_KEY]?.[deviceKey]))
      || Object.keys(this._patch(this._systemFields(device, section))).length > 0;
  }

  _deviceFormDirty(key, section) {
    return this._deviceDirty(key, section) || (section !== "planning" && this._roomDrafts?.has(key));
  }

  _entityLabel(entityId) {
    const entity = this._data?.entities?.find((item) => item.entity_id === entityId);
    const label = entity && entity.name !== entityId
      ? `${entity.name} · ${entityId}`
      : entityId;
    return entity ? `${label} · ${entity.area_name || "No area"}` : label;
  }

  _clearDeviceError(deviceKey) {
    this._deviceFieldErrors?.delete(deviceKey);
    if (deviceKey && this._deviceErrors[deviceKey]) {
      delete this._deviceErrors[deviceKey];
    }
  }

  _refreshWarning() {
    return this._refreshError && (this._refreshFailedAt == null || performance.now()-this._refreshFailedAt >= 3600000);
  }

  _connectionFailure(error) {
    console.warn("SHS settings connection failed", error);
    this._refreshError = this._errorMessage(error);
    if (error?.code === "connection_unavailable" && this._refreshFailedAt == null) {
      this._refreshFailedAt = performance.now();
      this._refreshWarningTimer = setTimeout(() => {
        if (!this._data) this._error = this._refreshError;
        this._renderBackground();
      }, 3600000);
    }
  }

  _errorMessage(error) {
    if (typeof error === "string" && error.trim()) return error;
    for (const value of [error?.message, error?.error?.message, error?.error, error?.code]) {
      if (typeof value === "string" && value.trim()) return value;
    }
    return "The SHS app could not complete the request. Please retry; if it continues, check the app logs.";
  }

  async _load(refreshRoles) {
    if (!this._backend || this._loading) return;
    if (refreshRoles && !this._data) {
      // Paint the local configuration before waiting for website requests or
      // the planning lock. Reuse polling's editor and stale-response guards.
      await this._load(false);
      if (this._data && !this._data.requires_entry_selection) await this._poll(true);
      return;
    }
    this._loading = true;
    this._error = "";
    this._render();
    const message = {
      action: "get",
      refresh_roles: refreshRoles,
    };
    if (this._entryId) message.config_entry = this._entryId;
    try {
      const data = await this._request(message);
      if (this._acceptRefresh(data)) return;
      this._mergePanel(data);
      this._refreshError = "";
      this._refreshFailedAt = null;
      this._loadRetryCeiling = 5;
      clearTimeout(this._refreshWarningTimer);
      clearTimeout(this._loadRetryTimer);
      this._deviceErrors = {};
      if (!data.requires_entry_selection) {
        this._entryId = data.entry.entry_id;
      }
    } catch (error) {
      if (error?.code === "refresh_in_progress") this._refreshing = true;
      else if (error?.code === "connection_unavailable") {
        this._connectionFailure(error);
        if (this._refreshWarning()) this._error = this._refreshError;
        const ceiling = this._loadRetryCeiling || 5;
        this._loadRetryCeiling = Math.min(60, ceiling * 2);
        this._loadRetryTimer = setTimeout(() => { if (this.isConnected) this._load(false); }, ceiling * (.8 + Math.random() * .2) * 1000);
      } else { this._refreshing = false; this._error = this._errorMessage(error); }
    } finally {
      this._loading = false;
      this._renderBackground();
      this._openLinkedField();
    }
  }

  openCorrection(query) {
    this._linkedField = new URLSearchParams(query);
    this._linkedFieldOpened = false;
    this._openLinkedField();
  }

  _openLinkedField() {
    if (!this._linkedField || this._linkedFieldOpened || !this._data || this._data.requires_entry_selection) return;
    const query = this._linkedField;
    if (query.has("entity")) {
      this._linkedFieldOpened = true;
      this._inspectedEntity = query.get("entity");
      this._render();
      this.shadowRoot.querySelector("dialog")?.showModal();
      return;
    }
    if (query.get("tab") === "status") {
      this._linkedFieldOpened = true;
      this._tab = "status";
      this._render();
      return;
    }
    if (!query.has("field")) {
      if (query.get("tab") === "devices" && query.has("device")) {
        this._linkedFieldOpened = true;
        this._openDevice(query.get("device"));
      }
      return;
    }
    const target = this._fieldLocations().find(location => location.field.key === query.get("field")
      && location.scope === (query.get("scope") || "configuration")
      && (!query.get("device") || location.deviceKey === query.get("device")));
    if (!target) return;
    this._linkedFieldOpened = true;
    this._openField(target.token);
  }

  _acceptRefresh(data) {
    this._refreshing = Boolean(data?.refreshing);
    if (data?.entry_id) this._entryId = data.entry_id;
    if (this._refreshing) this._refreshError = "";
    return this._refreshing;
  }

  _refreshBanner() {
    return this._refreshing && !this._replanning ? `<div class="alert notice refresh-progress" role="status" aria-live="polite"><span class="spinner" aria-hidden="true"></span><span>Refresh in progress. Showing the previous plan and status. Saving is available when the refresh finishes.</span></div>` : "";
  }

  _recordSavedFields(configuration) {
    for (const [key, value] of Object.entries(configuration)) {
      this._savedDraft[key] = this._clone(value);
    }
  }

  _editing() {
    const active = this.shadowRoot?.activeElement;
    return active?.tagName === "INPUT" || active?.tagName === "SELECT";
  }

  _renderBackground() {
    // Async completions must not replace an editor mid-keystroke (including
    // incomplete numbers and entity searches that have not been added yet).
    if (this._editing()) this._updateSaveState();
    else this._render();
  }

  _updateSaveState() {
    if (!this.shadowRoot) return;
    const progress = this.shadowRoot.querySelector("[data-refresh-progress]");
    if (progress) progress.innerHTML = this._refreshBanner();
    for (const button of this.shadowRoot.querySelectorAll("button[data-action]")) {
      const { action, deviceKey, section } = button.dataset;
      if (action === "save" || action === "discard") button.hidden = this._tab !== "energy" && !this._configurationDirty;
      if (action === "save") button.disabled = !this._configurationDirty || this._refreshing || this._saving || Boolean(this._savingDeviceKey);
      else if (action === "discard") button.disabled = !this._dirty || this._saving || Boolean(this._savingDeviceKey);
      else if (action === "refresh" || action === "discover") button.disabled = this._loading || this._refreshing || this._saving || Boolean(this._savingDeviceKey);
      else if (action === "save-device" || action === "cancel-device") {
        const dirty = this._deviceFormDirty(deviceKey, section);
        button.disabled = !dirty || this._saving || Boolean(this._savingDeviceKey)
          || (action === "save-device" ? this._loading || this._refreshing : Boolean(this._deviceSaveRequests?.has(deviceKey)));
        button.closest(".device-save-row").querySelector("span").textContent = dirty ? "Unsaved changes" : "Saved";
      }
    }
    for (const input of this.shadowRoot.querySelectorAll("[data-permission], [data-share]")) {
      input.disabled = Boolean(this._refreshing || this._saving || this._savingDeviceKey);
    }
    for (const input of this.shadowRoot.querySelectorAll("[data-room-editor] select, [data-room-editor] button")) {
      input.disabled = this._roomEditBusy(input.dataset.deviceKey);
    }
    const status = this.shadowRoot.querySelector("footer span");
    if (status) status.textContent = this._dirty ? "Unsaved changes" : "All changes saved";
  }

  async _save() {
    if (
      !this._configurationDirty || this._refreshing || this._saving || this._savingDeviceKey ||
      !this._entryId
    ) return;
    this._pollRevision = (this._pollRevision || 0) + 1;
    this._saving = true;
    this._error = "";
    this._notice = "";
    this._render();
    const configuration = this._clone(this._patch(this._generalFields()));
    try {
      const result = await this._request({
        action: "save",
        config_entry: this._entryId,
        configuration,
      });
      this._acceptRefresh(result);
      const savedMappings = this._clone(this._savedDraft?.[MAPPINGS_KEY] || {});
      this._recordSavedFields(configuration);
      this._savedDraft[MAPPINGS_KEY] = savedMappings;
      this._discovery = null;
      this._notice =
        "Energy and planning settings saved. Device edits have their own Save button.";
    } catch (error) {
      if (error?.code === "refresh_in_progress") this._refreshing = true;
      else { this._refreshing = false; this._error = this._errorMessage(error); }
    } finally {
      this._saving = false;
      this._renderBackground();
    }
  }

  async _saveDevice(deviceKey, section) {
    const roomDraft = section !== "planning" && this._roomDrafts?.get(deviceKey);
    const controlsDirty = this._deviceDirty(deviceKey, section);
    if (
      (!controlsDirty && !roomDraft) || this._loading ||
      this._savingDeviceKey ||
      this._refreshing || this._saving ||
      !this._entryId
    ) return;
    this._pollRevision = (this._pollRevision || 0) + 1;
    this._savingDeviceKey = deviceKey;
    this._clearDeviceError(deviceKey);
    this._error = "";
    this._notice = "";
    this._render();
    try {
      if (controlsDirty && !(await this._saveDeviceConfiguration(deviceKey, section))) return;
      if (roomDraft && !this._refreshing) await this._commitDeviceRoom(deviceKey, roomDraft, controlsDirty);
    } finally {
      this._savingDeviceKey = "";
      this._render();
      const first = this._deviceErrorTargets(deviceKey)[0];
      if (first && first.scope !== "configuration") this._openField(first.token);
      else if (roomDraft?.error) this._focusRoomSetting(deviceKey);
    }
  }

  async _saveDeviceConfiguration(deviceKey, section) {
    const device = this._data.devices.find(d => d.key === deviceKey);
    const fields = this._systemFields(device, section);
    const draft = this._deviceDrafts?.get(deviceKey);
    const submittedMapping = this._clone(this._draft[MAPPINGS_KEY]?.[deviceKey]);
    const configuration = this._clone(this._patch(fields));
    const proposed = this._proposedDevice(device);
    const rawMapping = this._mapping(deviceKey);
    const mapping = draft && Object.keys(draft.settings).length
      ? activeDeviceMapping(this._mappingFields(device), proposed.control_type, rawMapping || (draft.settings.control_type ? {} : null))
      : this._clone(rawMapping || null);
    if (mapping && (device.planning_system === "pool" || device.system === "pool")
        && !this._mappingFields(device).some(field => field.key === "temperature_entity_id")) {
      delete mapping.temperature_entity_id;
    }
    const request = this._deviceSaveRequests?.get(deviceKey) || {
      action: "save_device",
      config_entry: this._entryId,
      device_key: deviceKey,
      expected_revision: draft?.revision ?? this._data.revision,
      request_id: newRequestId(),
      configuration,
      ...(section === "planning" ? {} : {
        ...(draft && {settings: draft.settings}),
        ...((rawMapping || draft?.settings.control_type || this._savedDraft[MAPPINGS_KEY]?.[deviceKey]) && {mapping}),
        room_key: device.mapping?.room_area_id,
      }),
    };
    try {
      const result = await this._request(request);
      this._deviceSaveRequests?.delete(deviceKey);
      if (section !== "planning") this._deviceDrafts?.delete(deviceKey);
      this._acceptRefresh(result);
      const savedMapping = this._clone(
        result.configuration?.[MAPPINGS_KEY]?.[deviceKey]
          ?? (section === "planning" ? this._savedDraft[MAPPINGS_KEY]?.[deviceKey] : mapping)
      );
      if (result.configuration) {
        // Room sources are shared. Refresh saved views while retaining other drafts.
        const current = result.configuration[MAPPINGS_KEY] || {};
        for (const [key, updated] of Object.entries(current)) {
          if (key === deviceKey) continue;
          const draft = this._draft[MAPPINGS_KEY]?.[key];
          const previous = this._savedDraft[MAPPINGS_KEY]?.[key];
          if (!this._deviceDirty(key)) {
            this._draft[MAPPINGS_KEY][key] = this._clone(updated);
          } else if (draft && draft.temperature_entity_id === previous?.temperature_entity_id) {
            if (updated.temperature_entity_id === undefined) delete draft.temperature_entity_id;
            else draft.temperature_entity_id = updated.temperature_entity_id;
          }
          this._savedDraft[MAPPINGS_KEY][key] = this._clone(updated);
        }
      }
      if (!this._draft[MAPPINGS_KEY]) this._draft[MAPPINGS_KEY] = {};
      if (!this._savedDraft[MAPPINGS_KEY]) this._savedDraft[MAPPINGS_KEY] = {};
      if (savedMapping) {
        if (section !== "planning" && JSON.stringify(this._draft[MAPPINGS_KEY][deviceKey]) === JSON.stringify(submittedMapping)) this._draft[MAPPINGS_KEY][deviceKey] = this._clone(savedMapping);
        this._savedDraft[MAPPINGS_KEY][deviceKey] = this._clone(savedMapping);
      } else {
        if (section !== "planning" && JSON.stringify(this._draft[MAPPINGS_KEY][deviceKey]) === JSON.stringify(submittedMapping)) delete this._draft[MAPPINGS_KEY][deviceKey];
        delete this._savedDraft[MAPPINGS_KEY][deviceKey];
      }
      const device = this._data.devices.find((item) => item.key === deviceKey);
      this._recordSavedFields(configuration);
      if (result.devices) this._mergePanel(result);
      this._notice = section === "planning"
        ? `${device?.name || deviceKey} planning settings saved.`
        : mapping
        ? `${device?.name || deviceKey} setup saved.`
        : `${device?.name || deviceKey} settings saved.`;
      return true;
    } catch (error) {
      if (error?.code === "refresh_in_progress") this._refreshing = true;
      else {
        this._deviceErrors[deviceKey] = this._errorMessage(error);
        if (error?.code === "connection_unavailable" || error?.configuration?.state === "pending") {
          (this._deviceSaveRequests ||= new Map()).set(deviceKey, this._clone(request));
        } else {
          this._deviceSaveRequests?.delete(deviceKey);
          if (error?.code === "configuration_conflict") (this._deviceConflicts ||= new Set()).add(deviceKey);
          if (error?.field_errors) (this._deviceFieldErrors ||= new Map()).set(deviceKey, error.field_errors);
        }
      }
      return false;
    }
  }

  async _discover() {
    if (!this._entryId || this._loading) return;
    this._loading = true;
    this._error = "";
    this._notice = "";
    this._render();
    try {
      const result = await this._request({
        action: "discover",
        config_entry: this._entryId,
      });
      const sources = this._energySourceSections().flatMap(s => s.fields);
      for (const field of sources) {
        if (JSON.stringify(this._draft[field.key]) !== JSON.stringify(this._savedDraft[field.key])) continue;
        if (field.key in result.configuration) this._draft[field.key] = this._clone(result.configuration[field.key]);
        else delete this._draft[field.key];
      }
      this._discovery = result;
      this._notice =
        "Review the proposed source changes below, then Save or Cancel. Your current selections are still in use.";
    } catch (error) {
      if (error?.code === "refresh_in_progress") this._refreshing = true;
      else { this._refreshing = false; this._error = this._errorMessage(error); }
    } finally {
      this._loading = false;
      this._renderBackground();
    }
  }

  _discard() {
    this._draft = this._clone(this._savedDraft);
    this._roomDrafts?.clear();
    this._doorwayDraft = this._doorwayForm = this._doorwaySaveRequest = null;
    this._doorwayError = "";
    this._error = "";
    this._discovery = null;
    this._notice = "Changes discarded.";
    this._render();
  }

  _goBack() {
    if (
      this._dirty &&
      !window.confirm("Discard the unsaved SHS Energy configuration changes?")
    ) {
      return;
    }
    if (window.history.length > 1) {
      window.history.back();
      return;
    }
    window.location.hash = "overview";
  }

  _deviceDraft(deviceKey) {
    this._deviceDrafts ||= new Map();
    if (!this._deviceDrafts.has(deviceKey)) {
      this._deviceDrafts.set(deviceKey, {revision: this._data.revision, settings: {}});
    }
    return this._deviceDrafts.get(deviceKey);
  }

  _proposedDevice(device) {
    return { ...device, ...this._deviceDrafts?.get(device.key)?.settings };
  }

  _mappingFields(device) {
    if (!this._deviceDrafts?.get(device.key) || !this._data.device_field_catalog) return device.fields || [];
    return projectDeviceFields(this._data.device_field_catalog, this._proposedDevice(device));
  }

  _mapping(deviceKey, create = false) {
    if (create) {
      this._deviceDraft(deviceKey);
      const device = this._data.devices.find(item => item.key === deviceKey);
      this._draft[MAPPINGS_KEY] ||= {};
      this._draft[MAPPINGS_KEY][deviceKey] ||= {control_type: device.control_type};
    }
    return this._draft[MAPPINGS_KEY]?.[deviceKey];
  }

  _setField(scope, key, rawValue, field, deviceKey) {
    let target;
    if (scope === "mapping") {
      target = this._mapping(deviceKey, true);
    } else {
      target = this._draft;
    }
    if (field.kind === "toggle") {
      target[key] = Boolean(rawValue);
      return;
    }
    if (field.kind === "number" || (field.kind === "quantity" && String(rawValue).trim() !== "" && Number.isFinite(Number(rawValue)))) {
      if (rawValue === "") {
        delete target[key];
        return;
      }
      const number = Number(rawValue);
      target[key] = field.scale ? number / field.scale : number;
      return;
    }
    const value = String(rawValue || "").trim();
    if (field.kind === "entities" && field.max_items === 1) {
      if (value) target[key] = [value];
      else delete target[key];
      return;
    }
    if (!value) delete target[key];
    else target[key] = value;
  }

  _removeField(scope, key, deviceKey = "") {
    const target = scope === "mapping" ? this._mapping(deviceKey, true) : this._draft;
    const deviceMeters = scope === "configuration" && this._isIndividualMeterField(key) ? this._deviceMeterIds() : null;
    const retained = deviceMeters && Array.isArray(target[key]) ? target[key].filter(id => deviceMeters.has(id)) : [];
    target[key] = retained.length ? retained : null;
    if (scope === "configuration" && key === "battery_mode_entity") {
      for (const mode of ["charge", "discharge", "idle", "baseline"]) {
        target[`battery_mode_${mode}`] = null;
        this._added.delete(`${scope}:${deviceKey}:battery_mode_${mode}`);
      }
    }
    this._added.delete(`${scope}:${deviceKey}:${key}`);
    this._clearDeviceError(deviceKey);
    this._render();
  }

  _addMulti(scope, key, value, deviceKey) {
    const entityId = String(value || "").trim();
    if (!entityId) return;
    if (scope === "configuration" && this._isIndividualMeterField(key) && this._deviceMeterIds().has(entityId)) {
      this._notice = "This meter is already listed under Devices.";
      this._render();
      return;
    }
    const target = scope === "mapping" ? this._mapping(deviceKey, true) : this._draft;
    const current = Array.isArray(target[key]) ? [...target[key]] : [];
    if (!current.includes(entityId)) current.push(entityId);
    target[key] = current;
    this._clearDeviceError(deviceKey);
    this._notice = "";
    this._render();
  }

  _removeMulti(scope, key, value, deviceKey) {
    const target = scope === "mapping" ? this._mapping(deviceKey, true) : this._draft;
    const current = Array.isArray(target[key]) ? target[key] : [];
    const next = current.filter((item) => item !== value);
    if (next.length) target[key] = next;
    else delete target[key];
    this._clearDeviceError(deviceKey);
    this._notice = "";
    this._render();
  }

  _useSuggestions(deviceKey) {
    const device = this._data.devices.find((item) => item.key === deviceKey);
    if (!device) return;
    const mapping = this._mapping(deviceKey, true);
    const applicable = new Set(this._mappingFields(device).map(field => field.key));
    for (const [key, value] of Object.entries(device.suggested_mapping || {})) {
      if (applicable.has(key) && (mapping[key] === undefined || mapping[key] === "" || mapping[key]?.length === 0)) {
        mapping[key] = this._clone(value);
      }
    }
    this._clearDeviceError(deviceKey);
    this._notice =
      "Suggestions were copied into the draft. Review every value before saving.";
    this._render();
  }

  _clearMapping(deviceKey) {
    if (this._draft[MAPPINGS_KEY]) {
      delete this._draft[MAPPINGS_KEY][deviceKey];
    }
    this._clearDeviceError(deviceKey);
    this._notice =
      "Setup removed from this draft. Save to apply, or Cancel to keep the saved setup.";
    this._render();
  }

  _selectEntry(entryId) {
    this._entryId = entryId;
    const url = new URL(window.location.href);
    url.searchParams.set("config_entry", entryId);
    window.history.replaceState(null, "", url);
    this._data = undefined;
    this._load(true);
  }

  _fieldFromElement(element) {
    const key = element.dataset.fieldKey;
    const scope = element.dataset.scope || "configuration";
    const deviceKey = element.dataset.deviceKey;
    const fields =
      scope === "mapping"
        ? this._mappingFields(this._data.devices.find((device) => device.key === deviceKey))
        : this._data.sections.flatMap((section) => [
            ...(section.toggle ? [section.toggle] : []),
            ...section.fields,
          ]);
    return { key, scope, deviceKey, field: fields.find((item) => item.key === key) };
  }

  _onChange(event) {
    const element = event.target;
    if (!(element instanceof HTMLInputElement || element instanceof HTMLSelectElement)) {
      return;
    }
    if (element.dataset.filter) {
      this["_" + element.dataset.filter] = element.type === "checkbox" ? element.checked : element.value; this._render(); return;
    }
    if (event.type === "input" && (element.type === "checkbox" || element instanceof HTMLSelectElement)) return;
    if (element.dataset.deviceSetting) {
      const key = element.dataset.deviceKey;
      const setting = element.dataset.deviceSetting;
      const device = this._data.devices.find(item => item.key === key);
      const { settings } = this._deviceDraft(key);
      if ((device[setting] || "") === element.value) delete settings[setting];
      else settings[setting] = element.value;
      this._clearDeviceError(key);
      this._render({expandedCard: "controls:" + key});
      this.shadowRoot.querySelector(`[data-device-setting="${setting}"][data-device-key="${CSS.escape(key)}"]`)?.focus();
      return;
    }
    if (element.dataset.phone) {
      const {phone, notice} = element.dataset;
      const chosen = (this._draft[notice] || []).filter(id => id !== phone);
      if (element.checked) chosen.push(phone);
      this._draft[notice] = chosen.length ? chosen.sort() : null;
      this._notice = "";
      this._render();
      this.shadowRoot.querySelector(`[data-notice="${CSS.escape(notice)}"][data-phone="${CSS.escape(phone)}"]`)?.focus();
      return;
    }
    if (element.dataset.share) {
      const excluded = new Set(this._draft.excluded_device_readings || []);
      if (element.checked) excluded.delete(element.dataset.share); else excluded.add(element.dataset.share);
      this._draft.excluded_device_readings = [...excluded];
      this._selectedDevice = element.dataset.share;
      this._saveInclusion(element.dataset.share); return;
    }
    if ("roomSetting" in element.dataset) {
      const key = element.dataset.deviceKey;
      const room = this._data.devices.find(device => device.key === key).meter_room;
      if (element.value === room.area_id) this._roomDrafts.delete(key);
      else this._roomDrafts.set(key, { areaId: element.value, meters: room.meters });
      this._render();
      return;
    }
    if (element.dataset.groupThermometer !== undefined) {
      // Kept through the editor's own refreshes; nothing is saved until the button is pressed.
      this._groupDraft = {room: element.dataset.roomKey, source: element.value};
      return;
    }
    if (element.dataset.roomHumidity !== undefined) {
      this._humidityDraft = {room: element.dataset.roomKey, source: element.value, revision: this._data.revision};
      this._humidityError = null;
      this._render();
      this.shadowRoot.querySelector("[data-room-humidity]")?.focus();
      return;
    }
    if (element.dataset.standaloneProbe !== undefined) {
      const room = element.dataset.roomKey;
      this._standaloneProbeDraft = {room, source: element.value, revision: this._data.revision};
      this._standaloneProbeError = null;
      this._render();
      this.shadowRoot.querySelector("[data-standalone-probe]")?.focus();
      return;
    }
    if (element.dataset.doorwayField && this._doorwayForm) {
      this._doorwayForm[element.dataset.doorwayField] = element.value;
      this._render();
      return;
    }
    if (element.dataset.permission) {
      this._control(element.dataset.permission, element.value); return;
    }
    if (!element.dataset.fieldKey) return;
    const { key, scope, deviceKey, field } = this._fieldFromElement(element);
    if (!field) return;
    const value = field.kind === "toggle" ? element.checked : element.value;
    this._setField(scope, key, value, field, deviceKey);
    if (scope === "mapping") this._clearDeviceError(deviceKey);
    if (scope === "mapping" && key === "control_entity_id" && value) {
      const entity = this._data.entities.find((item) => item.entity_id === value);
      const mapping = this._mapping(deviceKey, true);
      if (mapping.minimum_value === undefined && Number.isFinite(Number(entity?.minimum))) {
        mapping.minimum_value = Number(entity.minimum);
      }
      if (mapping.maximum_value === undefined && Number.isFinite(Number(entity?.maximum))) {
        mapping.maximum_value = Number(entity.maximum);
      }
    }
    this._notice = "";
    if (event.type === "input" || (element instanceof HTMLInputElement && ["text", "number"].includes(element.type))) this._updateSaveState();
    else this._render();
  }

  _openDevice(key, resetFilters = true) {
    const device = this._data.devices.find(d => d.key === key);
    if (!device) return;
    this._tab = "devices";
    if (resetFilters) this._search = this._room = this._category = "";
    if (!device.included) this._showExcluded = true;
    this._selectedDevice = key;
    this._deviceView = "configuration";
    const cardKey = "controls:" + key;
    this._expanded.add(cardKey);
    this._render({ expandedCard: cardKey });
    const card = [...this.shadowRoot.querySelectorAll("details[data-open-key]")]
      .find(node => node.dataset.openKey === cardKey);
    if (card) {
      card.scrollIntoView({ behavior: "smooth", block: "start" });
      card.querySelector("summary").focus({ preventScroll: true });
    }
  }

  _deviceTitle(device, section) {
    const names = { pool: "Pool", ev: "Electric vehicle", battery: "Home battery" };
    return section === "planning" && device.system ? names[device.system] : device.name;
  }

  _sortedDevices(section = "controls") {
    return [...this._data.devices].sort((a, b) =>
      this._deviceTitle(a, section).localeCompare(this._deviceTitle(b, section), this._data?.locale?.language, { sensitivity: "base", numeric: true }) || a.key.localeCompare(b.key));
  }

  _onClick(event) {
    const button = event.target.closest("button");
    if (!button) {
      if (event.target.closest(".workspace-card > summary") && !event.target.closest(".device-inclusion")) event.preventDefault();
      return;
    }
    const action = button.dataset.action;
    if (!action) return;
    if (action === "review-device") this._reviewDevice(button.dataset.deviceKey);
    if (action === "pair-backend") this._backendAction("pair_backend", button.dataset.environment);
    if (action === "select-backend") this._backendAction("select_backend", button.dataset.environment);
    if (action === "edit-field") this._openField(button.dataset.fieldToken);
    if (action === "view-status") this._openStatus(button.dataset.issueKey);
    if (action === "inspect-entity") {
      this._inspectedEntity = button.dataset.entityId; this._render();
      this.shadowRoot.querySelector("dialog")?.showModal();
    }
    if (action === "close-inspector") { this.shadowRoot.querySelector("dialog")?.close(); this._inspectedEntity = null; }
    if (action === "download") this._download();
    if (action === "verification") this._downloadVerification();
    else if (action === "replan") this._replan();
    else if (action === "horizon") { this._fullHorizon = !this._fullHorizon; this._render(); }
    else if (action === "schedule-mode") { this._scheduleMode = button.dataset.mode; this._render(); }
    else if (action === "clear-schedule-filters") {
      this._scheduleSearch = this._scheduleRoom = this._scheduleCategory = this._scheduleMode = "";
      this._render();
    }
    else if (action === "slot") { this._selectedSlot = Number(button.dataset.index); this._render(); }
    else if (action === "edit-device" || action === "select-device") this._openDevice(button.dataset.deviceKey, action === "edit-device");
    else if (action === "device-view") {
      this._deviceView = button.dataset.view;
      this._render();
      this.shadowRoot.querySelector(`[data-view="${this._deviceView}"]`)?.focus();
    }
    else if (action === "open-room") {
      this._doorwayForm = null;
      this._selectedRoom = button.dataset.roomKey;
      this._tab = "rooms";
      this._render();
      this.shadowRoot.querySelector(".workspace-detail h2")?.focus();
    }
    else if (action === "open-room-group") {
      this._doorwayForm = null;
      this._selectedRoom = button.dataset.roomKey;
      this._tab = "rooms";
      this._render();
      const group = this.shadowRoot.querySelector(".thermometer-group");
      group?.scrollIntoView({block: "center"});
      (group?.querySelector("[data-group-thermometer]") || group?.querySelector("h4"))?.focus();
    }
    else if (action === "open-room-humidity") {
      this._doorwayForm = null;
      this._selectedRoom = button.dataset.roomKey;
      this._tab = "rooms";
      this._render();
      const panel = this.shadowRoot.querySelector("[data-room-humidity-panel]");
      panel?.scrollIntoView({block: "center"});
      panel?.querySelector("[data-room-humidity]")?.focus();
    }
    else if (action === "save-room-probe") {
      void this._saveRoomProbe(button.dataset.roomKey);
    }
    else if (action === "save-room-humidity") {
      void this._saveRoomHumidity(button.dataset.roomKey);
    }
    else if (action === "redate-room-thermometer" || action === "remove-room-thermometer") {
      void this._changeRoomThermometer(action.replaceAll("-", "_"), button.dataset.roomKey, Number(button.dataset.index));
    }
    else if (action === "add-room-group-thermometer" || action === "remove-room-group-thermometer" || action === "redate-room-group-thermometer") {
      void this._changeRoomGroup(action.replaceAll("-", "_"), button.dataset.roomKey,
        button.dataset.index === undefined ? null : Number(button.dataset.index));
    }
    else if (action === "open-doorway-form") {
      this._doorwayForm = { room: button.dataset.roomKey, connectedRoom: "" };
      this._render();
      this.shadowRoot.querySelector('[data-doorway-field="connectedRoom"]')?.focus();
    }
    else if (action === "edit-doorway") {
      const index = Number(button.dataset.index);
      const room = button.dataset.roomKey;
      this._doorwayForm = {room, index, connectedRoom: this._roomConnections()[index].rooms.find(key => key !== room)};
      this._render();
      this.shadowRoot.querySelector('[data-doorway-field="connectedRoom"]')?.focus();
    }
    else if (action === "add-doorway" || action === "cancel-doorway") {
      if (action === "add-doorway") {
        const {room, connectedRoom} = this._doorwayForm;
        if (!this._availableDoorwayRooms(room).includes(connectedRoom)) return;
        const edges = this._clone(this._roomConnections());
        const edge = {rooms: [room, connectedRoom]};
        if (this._doorwayForm.index == null) edges.push(edge);
        else edges[this._doorwayForm.index] = edge;
        this._editRoomConnections(edges);
      }
      this._doorwayForm = null;
      this._render();
      this.shadowRoot.querySelector('[data-action="open-doorway-form"]:enabled, [data-action="remove-doorway"]')?.focus();
    }
    else if (action === "remove-doorway") {
      this._editRoomConnections(this._roomConnections().filter((_, index) => index !== Number(button.dataset.index)));
      this._doorwayForm = null;
      this._render();
      this.shadowRoot.querySelector('[data-action="open-doorway-form"]')?.focus();
    }
    else if (action === "save-room-connections") void this._saveRoomConnections();
    else if (action === "discard-room-connections") {
      this._doorwayDraft = this._doorwayForm = this._doorwaySaveRequest = null;
      this._doorwayError = "";
      void this._load(false);
    }
    else if (action === "add-field") { this._added.add(button.dataset.token); this._render(); }
    else if (action === "remove-field") this._removeField(button.dataset.scope, button.dataset.fieldKey, button.dataset.deviceKey);
    else if (action === "cancel-device") this._cancelDevice(button.dataset.deviceKey, button.dataset.section);
    else if (action === "back") this._goBack();
    else if (action === "save") this._save();
    else if (action === "save-device") this._saveDevice(button.dataset.deviceKey, button.dataset.section);
    else if (action === "discard") this._discard();
    else if (action === "refresh" && !this._refreshing) this._load(true);
    else if (action === "retry") this._load(false);
    else if (action === "discover") this._discover();
    else if (action === "tab") {
      if (button.dataset.tab === "status") { this._openStatus(); return; }
      this._tab = button.dataset.tab;
      if (this._tab === "devices") { this._search = this._room = this._category = ""; }
      this._render();
    } else if (action === "select-entry") {
      this._selectEntry(button.dataset.entryId);
    } else if (action === "use-suggestions") {
      this._useSuggestions(button.dataset.deviceKey);
    } else if (action === "clear-mapping") {
      this._clearMapping(button.dataset.deviceKey);
    } else if (action === "add-multi") {
      const editor = button.closest(".multi-editor");
      const input = editor.querySelector("input");
      this._addMulti(
        button.dataset.scope,
        button.dataset.fieldKey,
        input.value,
        button.dataset.deviceKey
      );
    } else if (action === "remove-multi") {
      this._removeMulti(
        button.dataset.scope,
        button.dataset.fieldKey,
        button.dataset.value,
        button.dataset.deviceKey
      );
    }
  }

  async _backendAction(action, environment) {
    if (this._backendBusy) return;
    const pairingCode = this.shadowRoot.querySelector(`[data-backend-code="${environment}"]`)?.value.trim();
    this._backendBusy = true; this._backendError = ""; this._backendFieldErrors = {}; this._render();
    try {
      const data = await this._request({ action, environment, pairing_code: pairingCode,
        backend_revision: this._data.backends.revision });
      this._mergePanel(data);
      this._notice = action === "pair_backend" ? "Backend paired. Reconnecting to start delivery to both systems…"
        : "Plan source saved. Reconnecting; the battery holds its last setting until a fresh execution plan arrives.";
    } catch (error) {
      this._backendError = this._errorMessage(error); this._backendFieldErrors = error.field_errors || {};
    } finally {
      this._backendBusy = false; this._render();
      if (this._backendFieldErrors?.[`backend_${environment}_pairing_code`]) {
        this.shadowRoot.querySelector(`[data-backend-code="${environment}"]`)?.focus();
      }
    }
  }

  _renderBackends() {
    const backends = this._data.backends;
    if (!backends) return "";
    return `<section class="card" aria-label="Planning backends"><h2>Plan source</h2>
      <p>Both paired systems receive your home data. Choose which system supplies the controlling plan.</p>
      <div role="group" aria-label="Controlling plan source">${backends.environments.map(row => {
        const label = row.environment === "production" ? "Production" : "Test";
        const error = this._backendFieldErrors?.[`backend_${row.environment}_pairing_code`];
        return `<div class="backend-row"><h3>${label}${row.selected ? " · Selected" : ""}</h3>
          <p>${row.paired ? "Paired" : "Pairing required"} · ${row.subscription_active === true ? "Subscription active" : row.subscription_active === false ? "Subscription inactive" : "Subscription status pending"}</p>
          <p>Last data delivery: ${this._escape(row.last_delivery ? this._time(row.last_delivery) : "Not yet")}</p>
          ${row.error ? `<p role="alert">${this._escape(row.error)}</p>` : ""}
          <a href="${this._escape(row.website_url)}" target="_blank" rel="noopener noreferrer">Open ${label.toLowerCase()} billing and pairing</a>
          <div class="field"><label for="backend-code-${row.environment}">${label} pairing code</label>
            <input id="backend-code-${row.environment}" data-backend-code="${row.environment}" type="text" autocomplete="off" ${error ? 'aria-invalid="true"' : ""}>
            ${error ? `<p role="alert">${this._escape(error)}</p>` : ""}</div>
          <div class="choices"><button type="button" class="secondary" data-action="pair-backend" data-environment="${row.environment}" ${this._backendBusy ? "disabled" : ""}>${row.paired ? "Replace pairing" : "Pair"} ${label.toLowerCase()}</button>
            <button type="button" class="secondary" data-action="select-backend" data-environment="${row.environment}" aria-pressed="${row.selected}" ${this._backendBusy || row.selected ? "disabled" : ""}>Use ${label.toLowerCase()} plans</button></div>
        </div>`;
      }).join("")}</div>${this._backendBusy ? '<p role="status">Checking backend…</p>' : ""}
      ${this._backendError ? `<p role="alert">${this._escape(this._backendError)}</p>` : ""}</section>`;
  }

  _statusBadge(status, label) {
    return `<span class="badge ${this._escape(status)}">${this._escape(label || this._label(status))}</span>`;
  }

  _fieldLocations() {
    const locations = [];
    const add = (field, scope, deviceKey, tab, card, name = "") => locations.push({ field, scope, deviceKey, tab, card, name, token: `${scope}:${deviceKey}:${field.key}` });
    for (const device of this._data?.devices || []) {
      for (const field of this._mappingFields(device)) add(field, "mapping", device.key, "devices", "controls:" + device.key, device.name);
      if (device.meter_room) for (const [key, label] of DEVICE_SETTINGS) {
        add({key, label}, "device-setting", device.key, "devices", "controls:" + device.key, device.name);
      }
      for (const section of ["controls", "planning"]) for (const field of this._systemFields(device, section)) add(field, "configuration", device.key, "devices", section + ":" + device.key, this._deviceTitle(device, section));
    }
    const owned = new Set(locations.filter(l => l.scope === "configuration").map(l => l.field.key));
    const metering = this._data?.sections && this._energySections(this._deviceMeterIds()).find(section => section.id === "metering");
    for (const section of this._data?.sections || []) {
      const fields = section.id === "metering" && metering ? metering.fields : section.fields;
      for (const field of fields) {
        if (!owned.has(field.key)) add(field, "configuration", "", section.id === "electrical_limits" ? "schedule" : section.tab, "section:" + section.id);
      }
    }
    return locations;
  }

  _fieldTargets(item) {
    const fix = item.fix || {};
    const configuration = this._data.configuration || this._savedDraft || {};
    const deviceMeters = this._deviceMeterIds();
    return this._fieldLocations().flatMap(location => {
      const match = fix.fields?.find(target => target.key === location.field.key && (target.scope || "configuration") === location.scope && (!target.device_key || target.device_key === location.deviceKey));
      const value = location.scope === "mapping" ? configuration.device_control_mappings?.[location.deviceKey]?.[location.field.key]
        : this._energyValue(location.field.key, configuration[location.field.key], deviceMeters);
      const entityMatches = fix.kind === "entity" && fix.entity_id && (value === fix.entity_id || (Array.isArray(value) && value.includes(fix.entity_id)));
      return match || entityMatches ? [{ ...location, message: match?.message || item.items?.join("; ") || item.detail, issue: item }] : [];
    });
  }

  _fieldProblems(key, scope = "configuration", deviceKey = "") {
    const token = `${scope}:${deviceKey}:${key}`;
    return [...this._attention().flatMap(item => this._fieldTargets(item)),
      ...[...(this._deviceFieldErrors?.keys() || [])].flatMap(key => this._deviceErrorTargets(key))]
      .filter(target => target.token === token);
  }

  _deviceErrorTargets(deviceKey) {
    const errors = this._deviceFieldErrors?.get(deviceKey);
    if (!errors) return [];
    const locations = this._fieldLocations();
    return Object.entries(errors).flatMap(([key, messages]) => {
      const location = locations.find(item => item.field.key === key && item.deviceKey === deviceKey)
        || locations.find(item => item.field.key === key && item.scope === "configuration" && !item.deviceKey);
      return location ? [{...location, message: Array.isArray(messages) ? messages.join(" · ") : messages, issue: {}}] : [];
    });
  }

  _fieldProblemText(problems) {
    return [...new Set(problems.flatMap(problem => [problem.message, problem.issue.next_step]).filter(Boolean))].map(message => `<p>${this._escape(message)}</p>`).join("");
  }

  _fieldButtons(targets) {
    return targets.map(target => `<button class="text" data-action="edit-field" data-field-token="${this._escape(target.token)}">Fix ${this._escape([target.name, target.field.label].filter(Boolean).join(" · "))}</button>`).join("");
  }

  _openField(token) {
    const target = this._fieldLocations().find(field => field.token === token);
    if (!target) return;
    this._tab = target.tab;
    if (target.tab === "devices" && target.deviceKey) {
      this._selectedDevice = target.deviceKey;
      this._deviceView = target.card.startsWith("planning:") ? "planning" : "configuration";
    }
    this._search = this._room = this._category = "";
    const device = this._data.devices.find(d => d.key === target.deviceKey);
    if (device && !device.included) this._showExcluded = true;
    this._expanded.add(target.card);
    this._added.add(token);
    this._render({ expandedCard: target.card });
    const field = [...this.shadowRoot.querySelectorAll(".field[data-field-token]")].find(node => node.dataset.fieldToken === token);
    if (field) {
      field.scrollIntoView({ behavior: "smooth", block: "center" });
      field.querySelector("input,select")?.focus({ preventScroll: true });
    }
  }

  _deviceFieldButtons(device) {
    return this._fieldButtons(this._attention().flatMap(item => this._fieldTargets(item)).filter(target => target.deviceKey === device.key));
  }

  _updateAttentionUI() {
    this._updateSaveState();
    const button = this.shadowRoot?.querySelector('button[data-action="tab"][data-tab="status"]');
    if (button) {
      const count = this._attentionForTab("status").length;
      button.classList.toggle("needs-attention", count > 0);
      button.innerHTML = "Status" + this._attentionBadge(count);
    }
    for (const field of this.shadowRoot?.querySelectorAll('.field[data-field-token]') || []) {
      const problems = this._attention().flatMap(item => this._fieldTargets(item)).filter(target => target.token === field.dataset.fieldToken);
      field.classList.toggle("field-problem", problems.length > 0);
      field.querySelector('[data-field-problems]').innerHTML = this._fieldProblemText(problems);
      for (const input of field.querySelectorAll('input,select')) {
        if (problems.length) { input.setAttribute("aria-invalid", "true"); input.setAttribute("aria-describedby", field.querySelector('[data-field-problems]').id); }
        else { input.removeAttribute("aria-invalid"); input.removeAttribute("aria-describedby"); }
      }
    }
    for (const card of this.shadowRoot?.querySelectorAll('details.card[data-open-key]') || []) {
      const badge = card.querySelector('[data-field-count]');
      if (!badge) continue;
      const count = card.querySelectorAll('.field-problem').length;
      badge.hidden = !count;
      badge.textContent = `${count} field${count === 1 ? "" : "s"} need${count === 1 ? "s" : ""} attention`;
      const setup = card.querySelector('[data-setup-status]');
      if (setup) setup.hidden = count > 0;
    }
  }

  _attentionBadge(count) { return count ? `<span class="tab-badge" aria-label="${count} item${count === 1 ? "" : "s"} to fix">${count}</span>` : ""; }

  _renderField(field, value, scope = "configuration", deviceKey = "") {
    const key = this._escape(field.key);
    const label = this._escape(field.label);
    const sensor = typeof value === "string" && value.startsWith("sensor.");
    const entityUnit = sensor ? (this._data?.entities?.find(e => e.entity_id === value)?.unit ?? "") : null;
    const helpText = sensor && ["power", "quantity"].includes(field.kind) ? "Uses the selected sensor's reported unit." : field.help;
    const help = helpText ? `<div class="field-help">${this._escape(helpText)}</div>` : "";
    const token = `${scope}:${deviceKey}:${field.key}`;
    const problems = this._fieldProblems(field.key, scope, deviceKey);
    const issueId = "field-issue-" + encodeURIComponent(token);
    const problemAttributes = problems.length ? `aria-invalid="true" aria-describedby="${issueId}"` : "";
    const required = field.required ? '<span class="required">Required</span>' : "";
    const common = `${problemAttributes} aria-label="${label}" data-field-key="${key}" data-scope="${this._escape(scope)}" data-device-key="${this._escape(deviceKey)}"`;
    let control = "";
    if (field.kind === "toggle") {
      control = `<label class="switch"><input type="checkbox" ${common} ${value ? "checked" : ""}><span></span></label>`;
    } else if (field.kind === "battery_mode") {
      const modeEntity = this._draft?.battery_mode_entity;
      const options = this._data?.entities?.find(e => e.entity_id === modeEntity)?.options || [];
      control = `<select ${common}><option value="">Select a mode…</option>${value && !options.includes(value) ? `<option selected disabled value="${this._escape(value)}">Unavailable option: ${this._escape(value)}</option>` : ""}${options.map(option => `<option value="${this._escape(option)}" ${option === value ? "selected" : ""}>${this._escape(option)}</option>`).join("")}</select>`;
    } else if (field.kind === "select") {
      control = `<select ${common}>
        <option value="">Select…</option>
        ${(field.choices || [])
          .map(
            (choice) =>
              `<option value="${this._escape(choice.value)}" ${choice.value === value ? "selected" : ""}>${this._escape(choice.label)}</option>`
          )
          .join("")}
      </select>`;
    } else if (field.kind === "entities" && field.max_items === 1) {
      control = `<input type="text" list="shs-entity-list" ${common} value="${this._escape((value || []).join(", "))}" placeholder="Search or enter an entity">`;
    } else if (field.kind === "entities") {
      const values = Array.isArray(value) ? value : [];
      control = `<div class="multi-editor">
        <div class="chips">
          ${values
            .map(
              (entityId) => `<span class="chip">${this._escape(this._entityLabel(entityId))}<button type="button" aria-label="Remove ${this._escape(entityId)}" data-action="remove-multi" data-scope="${this._escape(scope)}" data-device-key="${this._escape(deviceKey)}" data-field-key="${key}" data-value="${this._escape(entityId)}">×</button></span>`
            )
            .join("")}
        </div>
        <div class="add-row"><input type="text" ${problemAttributes} aria-label="Add ${label}" list="shs-entity-list" placeholder="Search or enter an entity"><button type="button" class="secondary small" data-action="add-multi" data-scope="${this._escape(scope)}" data-device-key="${this._escape(deviceKey)}" data-field-key="${key}">Add</button></div>
      </div>`;
    } else if (field.kind === "number") {
      const displayed = value === undefined || value === null || value === ""
        ? ""
        : Number(value) * (field.scale || 1);
      control = `<div class="with-unit"><input type="number" ${common} value="${this._escape(displayed)}" ${field.step !== undefined ? `step="${field.step}"` : ""} ${field.minimum !== undefined ? `min="${field.minimum}"` : ""} ${field.maximum !== undefined ? `max="${field.maximum}"` : ""}><span>${this._escape(field.unit || "")}</span></div>`;
    } else if (field.kind === "time") {
      control = `<input type="time" ${common} value="${this._escape(value || "")}">`;
    } else if (["quantity", "power"].includes(field.kind)) {
      const unit = field.unit || "W";
      const displayed = typeof value === "number" ? value * (field.scale || 1) : (value ?? "");
      const list = unit === "W" ? "shs-power-list" : unit === "kWh" ? "shs-energy-list" : "shs-percent-list";
      const placeholder = field.kind === "power" ? "Power entity or watts" : `Search sensor or enter ${unit}`;
      control = `<div class="with-unit"><input type="text" list="${list}" ${common} value="${this._escape(displayed)}" placeholder="${this._escape(placeholder)}"><span>${this._escape(sensor ? entityUnit : unit)}</span></div>`;
    } else {
      control = `<input type="text" ${common} ${field.kind === "entity" ? 'list="shs-entity-list"' : ""} value="${this._escape(value || "")}" placeholder="${field.kind === "entity" ? "Search or enter an entity" : ""}">`;
    }
    return `<div data-field-token="${this._escape(token)}" class="field ${problems.length ? "field-problem" : ""} ${field.kind === "toggle" ? "toggle-field" : ""}">
      <div class="field-label"><label>${label}</label>${required}${!field.required ? `<button type="button" class="text" data-action="remove-field" data-scope="${this._escape(scope)}" data-device-key="${this._escape(deviceKey)}" data-field-key="${key}" aria-label="Remove ${label}">Remove</button>` : ""}</div>
      ${control}${help}<div id="${issueId}" data-field-problems class="field-problems">${this._fieldProblemText(problems)}</div>
    </div>`;
  }

  _mergePanel(data) {
    if (this._draft && data.configuration) {
      for (const key of new Set([...Object.keys(this._savedDraft), ...Object.keys(data.configuration)])) {
        if (key === MAPPINGS_KEY) continue;
        if (JSON.stringify(this._draft[key]) === JSON.stringify(this._savedDraft[key])) {
          if (key in data.configuration) this._draft[key] = this._clone(data.configuration[key]);
          else delete this._draft[key];
        }
        if (key in data.configuration) this._savedDraft[key] = this._clone(data.configuration[key]);
        else delete this._savedDraft[key];
      }
      for (const key of new Set([...Object.keys(this._savedDraft[MAPPINGS_KEY] || {}), ...Object.keys(data.configuration[MAPPINGS_KEY] || {})])) {
        this._draft[MAPPINGS_KEY] ||= {}; this._savedDraft[MAPPINGS_KEY] ||= {};
        if (JSON.stringify(this._draft[MAPPINGS_KEY][key]) === JSON.stringify(this._savedDraft[MAPPINGS_KEY][key])) {
          this._draft[MAPPINGS_KEY][key] = this._clone(data.configuration[MAPPINGS_KEY]?.[key]);
        }
        this._savedDraft[MAPPINGS_KEY][key] = this._clone(data.configuration[MAPPINGS_KEY]?.[key]);
      }
    }
    this._data = data;
    if (!this._draft && data.configuration) {
      this._draft = this._clone(data.configuration);
      this._savedDraft = this._clone(data.configuration);
      if (!data.configuration.configuration_reviewed_at) this._tab = "energy";
    }
  }

  _canPoll() {
    return this._entryId && !this._loading && !this._saving && !this._savingDeviceKey
      && !this._replanning && !document.hidden;
  }

  _roomEditBusy(key) {
    return Boolean(this._loading || this._refreshing || this._saving || this._savingDeviceKey || this._deviceSaveRequests?.has(key));
  }

  _focusRoomSetting(key) {
    this.shadowRoot.querySelector(`[data-room-setting][data-device-key="${CSS.escape(key)}"]`)?.focus();
  }

  async _commitDeviceRoom(key, draft, controlsSaved) {
    delete draft.error;
    this._render();
    try {
      const result = await this._request({action: "device_room", config_entry: this._entryId,
        device_key: key, meters: draft.meters, area_id: draft.areaId});
      this._mergePanel(result);
      this._roomDrafts.delete(key);
      const current = result.devices.find(device => device.key === key);
      if (this._selectedDevice === key && this._room && current && this._room !== current.room_name) this._room = "";
      this._notice = `${current?.name || key} settings saved.`;
    } catch (error) {
      if (error?.code === "refresh_in_progress") this._refreshing = true;
      else {
        this._notice = "";
        draft.error = (controlsSaved ? "Other device settings were saved. " : "") + this._errorMessage(error);
      }
    }
  }

  async _reviewDevice(key) {
    const draft = this._deviceDraft(key);
    const before = this._clone(this._savedDraft[MAPPINGS_KEY]?.[key] || {});
    const edited = this._clone(this._draft[MAPPINGS_KEY]?.[key] || {});
    try {
      const latest = await this._request({action: "get", config_entry: this._entryId});
      this._mergePanel(latest);
      const applied = this._savedDraft[MAPPINGS_KEY]?.[key] || {};
      const merged = this._clone(applied);
      for (const field of new Set([...Object.keys(before), ...Object.keys(edited)])) {
        if (JSON.stringify(before[field]) === JSON.stringify(edited[field])) continue;
        if (Object.hasOwn(edited, field)) merged[field] = edited[field];
        else delete merged[field];
      }
      this._draft[MAPPINGS_KEY][key] = merged;
      this._deviceConflicts.delete(key);
      draft.revision = latest.revision;
      this._deviceErrors[key] = "Latest settings loaded. Review the proposed values before saving.";
    } catch (error) {
      this._deviceErrors[key] = this._errorMessage(error);
    }
    this._render();
  }

  async _poll(refreshRoles = false) {
    if (this._polling || !this._canPoll()) return;
    this._polling = true;
    this._lastPollAt = Date.now();
    const revision = this._pollRevision;
    const entryId = this._entryId;
    try {
      const data = await this._request({ action: "get", config_entry: entryId, refresh_roles: refreshRoles });
      if (!this._canPoll() || revision !== this._pollRevision || entryId !== this._entryId) return;
      if (this._acceptRefresh(data)) {
        this._renderBackground();
        return;
      }
      if (this._editing() || this._dirty) this._data = { ...data, configuration: this._data.configuration, revision: this._data.revision };
      else this._mergePanel(data);
      this._refreshError = "";
      this._refreshFailedAt = null;
      clearTimeout(this._refreshWarningTimer);
      if (this._editing() || this._dirty) this._updateAttentionUI();
      else this._render();
    } catch (error) {
      if (!this._canPoll() || revision !== this._pollRevision || entryId !== this._entryId) return;
      this._refreshing = false;
      this._connectionFailure(error);
      if (this._editing() || this._dirty) this._updateAttentionUI();
      else this._render();
    } finally { this._polling = false; }
  }

  async _replan() {
    if (this._replanning || this._refreshing) return;
    this._replanning = true;
    this._refreshing = true;
    this._replanError = "";
    this._pollRevision = (this._pollRevision || 0) + 1;
    this._render();
    try {
      const data = await this._request({ action: "replan", config_entry: this._entryId });
      this._mergePanel(data);
    } catch (error) {
      this._replanError = this._errorMessage(error);
    } finally {
      this._replanning = false;
      this._refreshing = false;
      this._renderBackground();
      this.shadowRoot?.querySelector('[data-action="replan"]')?.focus();
    }
  }

  async _control(key, mode) {
    if (this._refreshing || this._saving || this._savingDeviceKey) return;
    this._pollRevision = (this._pollRevision || 0) + 1;
    this._savingDeviceKey = key; this._error = ""; this._render();
    try {
      const data = await this._request({ action: "control", config_entry: this._entryId, device_key: key, mode });
      this._mergePanel(data);
      this._notice = "Device mode saved: " + this._label(mode) + ".";
    } catch (error) { this._error = this._errorMessage(error); }
    finally { this._savingDeviceKey = ""; this._renderBackground(); }
  }

  _cancelDevice(key, section) {
    if (this._deviceSaveRequests?.has(key) || this._saving || this._savingDeviceKey) return;
    if (section !== "planning") {
      this._deviceDrafts?.delete(key);
      this._roomDrafts?.delete(key);
    }
    this._deviceConflicts?.delete(key);
    if (section !== "planning" && this._draft[MAPPINGS_KEY]) this._draft[MAPPINGS_KEY][key] = this._clone(this._savedDraft[MAPPINGS_KEY]?.[key]);
    for (const field of this._systemFields(this._data.devices.find(d => d.key === key), section)) {
      if (field.key in this._savedDraft) this._draft[field.key] = this._clone(this._savedDraft[field.key]);
      else delete this._draft[field.key];
    }
    this._clearDeviceError(key); this._render();
  }

  async _downloadVerification() {
    try {
      // The app builds and compresses the file; the browser only saves it.
      const response = await this._backend.download();
      if (!response.ok) throw new Error((await response.text()).trim() || `Controller diagnostics download failed (HTTP ${response.status}).`);
      const summary = JSON.parse(response.headers.get("X-SHS-Diagnostics-Summary") || "null");
      const url = URL.createObjectURL(await response.blob());
      const a = document.createElement("a"); a.href = url; a.download = "shs-controller-diagnostics.json.gz"; a.click(); URL.revokeObjectURL(url);
      this._notice = summary
        ? `Downloaded controller diagnostics for ${summary.devices} devices, with ${summary.runtime_evaluations} evaluations, ${summary.verification_checks} verification checks and ${summary.observation_samples} observation samples this session. Earlier history is included separately.`
        : "Downloaded controller diagnostics.";
    } catch (error) { this._error = this._errorMessage(error); }
    this._render();
  }

  _diagnosticSummary() {
    // Include the displayed failure and correction path; state alone cannot
    // explain a fault. Keep unrelated configuration and recorder rows out.
    return { version: 2, frontend_version: FRONTEND_VERSION, exported_at: new Date().toISOString(),
      attention: this._attention().map(item => ({ key: item.key, severity: item.severity,
        title: item.title, detail: item.detail, items: item.items, message: item.message, reason: item.reason, next_step: item.next_step, fix: item.fix })),
      plan: { state: this._data.operation.state, issued_at: this._data.operation.issued_at,
        binding_until: this._data.operation.binding_until, valid_until: this._data.operation.valid_until },
      devices: this._data.devices.map((d, index) => ({ device: index + 1, key: d.key, name: d.name, included: d.included,
        mode: d.mode, state: d.execution_status?.state, reason: d.execution_status?.reason,
        next_step: d.execution_status?.next_step, fix: d.execution_status?.fix,
        retry_automatically: d.execution_status?.retry_automatically,
        battery_runtime: d.battery_runtime })),
      delivery: { last_daily_push: this._data.diagnostics.last_daily_push,
        last_plan_push: this._data.readiness.last_plan_push, electrical_history_until: this._data.readiness.actuals_accepted_until,
        thermal_history_until: this._data.diagnostics.thermal_slots_accepted_until },
      upgrade: this._data.diagnostics.migration ? Object.fromEntries(["imported", "removed", "needs_attention"].map(k => [k, this._data.diagnostics.migration[k]?.length || 0])) : null };
  }

  _download() {
    const value = this._diagnosticSummary();
    const url = URL.createObjectURL(new Blob([JSON.stringify(value, null, 2)], { type: "application/json" }));
    const a = document.createElement("a"); a.href = url; a.download = "shs-diagnostics.json"; a.click(); URL.revokeObjectURL(url);
  }

  _present(value) { return value !== undefined && value !== null && value !== "" && (!Array.isArray(value) || value.length > 0); }

  _fields(fields, values, scope = "configuration", deviceKey = "", additional = []) {
    const visible = [], optional = [];
    const linked = {
      offset_entity_id: ["offset_minimum", "offset_maximum"],
    };
    for (const group of [{ fields, values, scope, deviceKey }, ...additional]) {
      const { fields, values, scope, deviceKey } = group;
      const dependent = new Set(Object.entries(linked).filter(([key]) => this._present(values[key])).flatMap(([, keys]) => keys));
      for (const field of fields) {
        const token = `${scope}:${deviceKey}:${field.key}`;
        const required = field.required || dependent.has(field.key);
        const populated = this._present(values[field.key]);
        if (required || field.promoted || this._fieldProblems(field.key, scope, deviceKey).length || (values[field.key] !== null && (["power", "quantity"].includes(field.kind) || populated)) || this._added.has(token)) visible.push(this._renderField({ ...field, required }, values[field.key], scope, deviceKey));
        else {
          optional.push(`<button class="text" data-action="add-field" data-token="${this._escape(token)}">Add ${this._escape(field.label.toLowerCase())}</button>`);
        }
        // A heated room's probe is edited here, so its further thermometers are
        // reached from here too. They belong to the room and are kept with it.
        if (scope === "mapping" && field.key === "temperature_entity_id" && populated) {
          const device = (this._data.devices || []).find(item => item.key === deviceKey);
          const room = device ? this._deviceRoom(device) : "";
          if (room) optional.push(`<button class="text" data-action="open-room-group" data-room-key="${this._escape(room)}">Add another room thermometer</button>`);
        }
        // The room's humidity sensor belongs to the room too, and is reached from here.
        if (scope === "mapping" && field.key === "temperature_entity_id") {
          const device = (this._data.devices || []).find(item => item.key === deviceKey);
          const room = device ? this._deviceRoom(device) : "";
          const set = room && this._data.configuration?.rooms?.[room]?.humidity_entity_id;
          if (room) optional.push(`<button class="text" data-action="open-room-humidity" data-room-key="${this._escape(room)}">${set ? "Change room humidity sensor" : "Add room humidity sensor"}</button>`);
        }
      }
    }
    return `<div class="field-grid">${visible.join("")}</div>${optional.length ? `<details class="compact" data-open-key="optional:${this._escape(scope + deviceKey + fields[0]?.key)}"><summary>Add a setting</summary>${optional.join("")}</details>` : ""}`;
  }

  _renderSection(section, values = this._draft) {
    const fields = section.fields;
    const summary = fields.filter(f => this._present(values[f.key])).map(f => {
      const value = values[f.key];
      return Array.isArray(value) ? `${f.label}: ${value.length}` : f.label;
    }).join(" · ") || "No settings configured";
    const issueCount = fields.filter(f => this._fieldProblems(f.key).length).length;
    const id = "section:" + section.id;
    return `<details class="card compact" data-open-key="${id}" ${this._expanded.has(id) ? "open" : ""}>
      <summary>${this._escape(section.title)}<span class="badge warning" data-field-count ${issueCount ? "" : "hidden"}>${issueCount} field${issueCount === 1 ? "" : "s"} need${issueCount === 1 ? "s" : ""} attention</span><span>${this._escape(summary)}</span></summary>
      ${section.description ? `<p class="description">${this._escape(section.description)}</p>` : ""}
      ${this._fields(fields, values)}
    </details>`;
  }

  _renderEnergy() {
    const deviceMeters = this._deviceMeterIds();
    const sections = this._energySections(deviceMeters);
    const values = Object.fromEntries(sections.flatMap(s => s.fields).map(({key}) => [key, this._energyValue(key, this._draft[key], deviceMeters)]));
    const selected = sections.flatMap(s => s.fields).flatMap(field => {
      const value = values[field.key];
      return (Array.isArray(value) ? value : typeof value === "string" && value.includes(".") ? [value] : [])
        .map(id => ({ field, id, entity: this._data.entities.find(e => e.entity_id === id) }));
    });
    return `<div class="page-intro"><h2>Energy shared with SHS</h2><p>Daily energy totals, completed 15-minute readings, device profiles and room temperatures help SHS predict demand. Devices remain counted within the household total.</p></div>
      ${this._discovery ? this._renderSourceReview(deviceMeters) : ""}
      ${sections.map(s => this._renderSection(s, values)).join("")}
      <p class="muted">Planning weather and location use the installation address saved on the SHS website.</p>
      <details class="card compact"><summary>Current readings · ${selected.length} selected sources</summary><div class="table-wrap"><table><thead><tr><th>Source</th><th>Used for</th><th>Reading</th><th>Last update</th><th>Selected in</th></tr></thead><tbody>${selected.map(({ field, entity, id }) => `<tr><td>${this._escape(entity?.name || id)}</td><td>${this._escape(field.label)}</td><td>${this._escape(entity ? `${entity.state} ${entity.unit || ""}` : "Unavailable")}</td><td>${this._time(entity?.last_updated)}</td><td>${this._data.configured_keys?.includes(field.key) ? "SHS configuration" : "HA Energy / discovery"}</td></tr>`).join("")}</tbody></table></div></details>`;
  }

  _renderNotifications() {
    const notices = this._data.sections.find(section => section.id === "notifications")?.fields || [];
    const notifiers = this._data.entities.filter(entity => entity.domain === "notify");
    const phones = notifiers.some(entity => entity.phone) ? notifiers.filter(entity => entity.phone) : notifiers;
    const card = field => {
      const chosen = this._draft[field.key] || [];
      const rows = [...phones, ...chosen.filter(id => !phones.some(phone => phone.entity_id === id)).map(id =>
        notifiers.find(entity => entity.entity_id === id) || {entity_id: id, missing: true})];
      const token = `configuration::${field.key}`;
      return `<section class="card" data-field-token="${this._escape(token)}"><fieldset class="notice-phones"><legend><h2>${this._escape(field.label)}</h2></legend><p class="muted">${this._escape(field.help)}</p>
        ${field.key === "notify_phones_car_plug" ? this._carPlugSetup() : ""}
        ${rows.map(phone => `<label class="check-row"><input type="checkbox" data-notice="${this._escape(field.key)}" data-phone="${this._escape(phone.entity_id)}" ${chosen.includes(phone.entity_id) ? "checked" : ""}><span><strong>${this._escape(phone.name || phone.entity_id)}</strong>${phone.missing ? "<small>No longer in Home Assistant.</small>" : ""}</span></label>`).join("")
          || "<p>No phones found. Install the Home Assistant app on a phone and sign in to this home.</p>"}</fieldset></section>`;
    };
    return `<p class="muted">Choose which phones get each notification. One with no phone ticked is not sent to any phone.</p>${notices.map(card).join("")}`;
  }

  _carPlugSetup() {
    const car = this._data.devices?.find(device => device.key === "$ev" || device.system === "ev");
    const missing = (car?.system_fields || []).filter(field =>
      ["ev_connected_entity", "ev_location_entity"].includes(field.key) && !this._draft[field.key]);
    if (!car) return '<p role="status">SHS has no car to check in this home.</p>';
    return missing.length ? `<p role="status">SHS cannot send this until it can see where the car is and if it is plugged in.</p>${missing.map(field =>
      `<button type="button" class="text" data-action="edit-field" data-field-token="${this._escape(this._fieldLocations().find(target => target.field.key === field.key)?.token || "")}">Add ${this._escape(field.label.toLowerCase())}</button>`).join("")}` : "";
  }

  _renderSourceReview(deviceMeters) {
    const fields = this._energySourceSections().flatMap(s => s.fields);
    const changes = this._patch(fields);
    const rows = fields.filter(({key}) => key in changes).map(({key, label}) => {
      const before = this._savedDraft[key] ?? [];
      const after = changes[key];
      const oldVisible = JSON.stringify(this._energyValue(key, before, deviceMeters));
      const newVisible = JSON.stringify(this._energyValue(key, after ?? [], deviceMeters));
      const details = [];
      if (oldVisible !== newVisible) details.push(`${oldVisible} → ${newVisible}`);
      if (this._isIndividualMeterField(key)) {
        const oldMeters = Array.isArray(before) ? before : [];
        const newMeters = Array.isArray(after) ? after : [];
        const added = newMeters.filter(id => deviceMeters.has(id) && !oldMeters.includes(id)).length;
        const removed = oldMeters.filter(id => deviceMeters.has(id) && !newMeters.includes(id)).length;
        if (added || removed) details.push(`Device meters added: ${added}, removed: ${removed}`);
      }
      if (!details.length) return "";
      return `<li><strong>${this._escape(label)}</strong> · ${this._escape(details.join(" · "))}</li>`;
    }).filter(Boolean);
    return `<section class="card"><h2>Review proposed source changes</h2>${rows.length ? `<ul>${rows.join("")}</ul>` : "No source changes proposed."}<p>Save changes to apply, or Discard to retain your current sources.</p></section>`;
  }

  async _saveInclusion(key) {
    if (this._refreshing || this._saving || this._savingDeviceKey) return;
    const excluded = [...this._draft.excluded_device_readings];
    this._pollRevision = (this._pollRevision || 0) + 1;
    this._saving = true;
    this._error = "";
    this._notice = "";
    this._render();
    try {
      await this._request({ action: "save", config_entry: this._entryId,
        configuration: { excluded_device_readings: excluded } });
      this._savedDraft.excluded_device_readings = excluded;
      if (excluded.includes(key)) this._showExcluded = true;
      await this._load(false);
    } catch (error) {
      if (error?.code === "refresh_in_progress") this._refreshing = true;
      else { this._refreshing = false; this._error = this._errorMessage(error); }
      this._draft.excluded_device_readings = [...(this._savedDraft.excluded_device_readings || [])];
    } finally {
      this._saving = false;
      this._render();
      if (key && this._tab === "devices" && this._selectedDevice === key) {
        this.shadowRoot.querySelector(`[data-share="${CSS.escape(key)}"]`)?.focus();
      }
    }
  }

  _choices(device, section = "schedule") {
    const permission = device.permission;
    if (device.system_member) {
      // A member shares its system owner's grant; a second selector would imply its own.
      const owner = this._data.devices.find(d => d.system === device.system_member);
      const mode = Object.fromEntries(DEVICE_MODES)[device.mode] || this._label(device.mode);
      return section === "schedule" ? `<div class="choices"><div class="choice-row"><span>Device mode</span><span data-mode="${this._escape(device.mode)}">${this._escape(mode)}</span>
      <small>Runs with ${this._escape(owner?.name || "its system")}. Choose Verification or Controlling there.</small></div></div>` : `<div class="choices"></div>`;
    }
    const disabled = Boolean(this._refreshing || this._saving || this._savingDeviceKey);
    const blocked = value => value === "controlling" && (this._refreshError || this._deviceDirty(device.key) || permission.reason);
    return `<div class="choices">
      ${section === "schedule" ? `<div class="choice-row"><span>Device mode</span><select data-mode="${this._escape(device.mode)}" aria-label="Mode for ${this._escape(device.name)}" data-permission="${this._escape(device.key)}" ${disabled ? "disabled" : ""}>
        ${DEVICE_MODES.map(([value, label]) => `<option data-mode="${value}" value="${value}" ${device.mode === value ? "selected" : ""} ${blocked(value) && ["control_verification", "controlling"].includes(value) && device.mode !== value ? "disabled" : ""}>${label}</option>`).join("")}</select>
      <small>${this._escape(permission.reason || (this._deviceDirty(device.key) ? "Save setup changes first" : "Verification logs proposed commands and leaves equipment settings as they are. Controlling applies the plan."))}</small></div>` : ""}
    </div>`;
  }

  _renderDeviceSelectors(device) {
    const proposed = this._proposedDevice(device);
    const choices = [this._data.device_categories, this._data.device_control_types, this._data.device_load_types];
    const pending = this._deviceSaveRequests?.has(device.key) || this._savingDeviceKey === device.key;
    return `<div class="field-grid">${this._renderDeviceRoom(device)}${DEVICE_SETTINGS.map(([key, label], index) => {
      const token = `device-setting:${device.key}:${key}`;
      const problems = this._fieldProblems(key, "device-setting", device.key);
      const issueId = "field-issue-" + encodeURIComponent(token);
      const disabled = pending || (key !== "category" && !this._data.device_setups_ready);
      return `<label class="field ${problems.length ? "field-problem" : ""}" data-field-token="${this._escape(token)}">${label}
        <select aria-label="${label}" data-device-setting="${key}" data-device-key="${this._escape(device.key)}"
          ${disabled ? "disabled" : ""} ${problems.length ? `aria-invalid="true" aria-describedby="${issueId}"` : ""}>
          <option disabled value="" ${proposed[key] ? "" : "selected"}>Choose ${label.toLowerCase()}</option>
          ${(choices[index] || []).map(value => `<option value="${value}" ${value === proposed[key] ? "selected" : ""}>${this._escape(this._label(value))}</option>`).join("")}
        </select><span id="${issueId}" class="field-problems" data-field-problems>${this._fieldProblemText(problems)}</span></label>`;
    }).join("")}</div>${this._data.device_setups_ready ? "" : "<p>Waiting for the website to transfer your existing device settings.</p>"}`;
  }

  _renderDeviceRoom(device) {
    const room = device.meter_room;
    const areas = Object.entries(this._data.rooms || {}).sort((a, b) => a[1].localeCompare(b[1]));
    if (!room.editable || !areas.length) {
      const reason = room.editable ? "Create a room in Home Assistant to assign this device."
        : "Each configured meter needs a Home Assistant entity before its room can be assigned.";
      return `<div class="field"><span>Room</span><span>${this._escape(device.room_name || "No room")}</span><small class="field-help">${reason}</small></div>`;
    }
    const draft = this._roomDrafts?.get(device.key);
    const selected = draft?.areaId || room.area_id;
    const disabled = this._roomEditBusy(device.key) ? "disabled" : "";
    const key = this._escape(device.key);
    const id = "device-room-" + encodeURIComponent(device.key);
    const help = room.different_areas ? "The meters currently have different room assignments."
      : "Assigns this device’s meters to a room in Home Assistant.";
    return `<div class="field${draft?.error ? " field-problem" : ""}" data-room-editor>
      <label for="${id}">Room</label>
      <select id="${id}" data-room-setting data-field-key="meter-room" data-device-key="${key}" ${disabled}
        aria-describedby="${id}-help${draft?.error ? ` ${id}-error` : ""}" ${draft?.error ? 'aria-invalid="true"' : ""}>
        <option value="" disabled ${selected ? "" : "selected"}>Choose a room</option>
        ${areas.map(([areaId, name]) => `<option value="${this._escape(areaId)}" ${areaId === selected ? "selected" : ""}>${this._escape(name)}</option>`).join("")}
      </select>
      <small class="field-help" id="${id}-help">${help}</small>
      ${draft?.error ? `<span id="${id}-error" role="alert" class="field-problems">${this._escape(draft.error)}</span>` : ""}
    </div>`;
  }

  _renderDevice(device, section = "controls", workspace = false) {
    const planning = section === "planning";
    const included = !(this._draft.excluded_device_readings || []).includes(device.key);
    const mapping = this._mapping(device.key) || {};
    const dirty = this._deviceFormDirty(device.key, section);
    const id = section + ":" + device.key;
    const edit = workspace || this._expanded.has(id) || dirty;
    const systemFields = this._systemFields(device, section);
    const mappingFields = planning ? [] : this._mappingFields(device);
    const selectors = !planning && device.meter_room;
    const removedFields = Object.keys(mapping).filter(key => key !== "control_type" &&
      mapping[key] != null && (device.fields || []).some(field => field.key === key)
      && !mappingFields.some(field => field.key === key));
    const retrying = this._deviceSaveRequests?.has(device.key);
    const issueCount = mappingFields.filter(f => this._fieldProblems(f.key, "mapping", device.key).length).length + systemFields.filter(f => this._fieldProblems(f.key, "configuration", device.key).length).length;
    const title = this._deviceTitle(device, section);
    const inclusionHelp = "device-inclusion-" + encodeURIComponent(device.key);
    const members = this._data.devices.filter(d => d.key === device.key || (device.system && d.planning_system === device.system));
    const description = planning
      ? "Model properties and planning participation"
      : `${device.room_name || "No room"} · ${this._label(device.category)}`;
    return `<details class="card device-card ${workspace ? "workspace-card" : ""}" data-open-key="${this._escape(id)}" ${edit ? "open" : ""}>
      <summary ${workspace ? 'tabindex="-1"' : ""}><div><strong>${this._escape(title)}</strong><small>${this._escape(description)}</small></div>
        <div class="device-header-actions"><span class="badge warning" data-field-count ${issueCount ? "" : "hidden"}>${issueCount} field${issueCount === 1 ? "" : "s"} need${issueCount === 1 ? "" : "s"} attention</span>
        ${planning || included ? `<span data-setup-status ${issueCount ? "hidden" : ""}>${planning ? `<span class="badge">${device.planned ? "Planned" : device.included ? "Monitoring" : "Excluded"}</span>` : this._statusBadge(device.mapping_status, device.mapping_status === "ready" ? "Controls configured" : undefined)}</span>` : ""}
        ${!planning ? `<label class="switch device-inclusion"><strong>${included ? "Included" : "Excluded"}</strong><input type="checkbox" role="switch" aria-label="Include ${this._escape(device.name)}" aria-describedby="${inclusionHelp}" data-share="${this._escape(device.key)}" ${this._refreshing || this._saving || this._savingDeviceKey ? "disabled" : ""} ${included ? "checked" : ""}><span aria-hidden="true"></span></label>` : ""}</div></summary>
      <div class="device-body">
        ${workspace && !planning && device.permission ? this._choices(device, "schedule") : ""}
        ${!planning ? `<p class="muted" id="${inclusionHelp}">${included ? "Shares device data with SHS and allows planning and control when configured." : "Sends no individual readings, profiles or metadata to SHS and cannot be planned or controlled. Consumption stays in household totals."}</p>` : ""}
        ${planning ? `<p>Connected equipment: ${members.map(d => this._escape(d.name)).join(", ")}</p>` : mappingFields.length ? `<p>${this._escape(device.name)} · ${this._escape(this._label(device.control_type))}</p>` : ""}
        ${!planning && device.system === "battery" ? this._fieldButtons(this._attention().filter(item => item.key === "battery_control").flatMap(item => this._fieldTargets(item))) : ""}
        ${!planning && device.mapping_error ? `<p class="inline-warning">${this._escape(device.mapping_error)}</p>` : ""}
        ${this._deviceErrors[device.key] ? `<p role="alert" class="inline-error">${this._escape(this._deviceErrors[device.key])}</p>` : ""}
        ${selectors ? this._renderDeviceSelectors(device) : ""}
        ${removedFields.length ? `<p class="muted">Save removes ${removedFields.map(key => this._escape(device.fields.find(field => field.key === key).label)).join(", ")} from this device setup.</p>` : ""}
        ${this._deviceErrors[device.key] ? this._fieldButtons(this._deviceErrorTargets(device.key)) : ""}
        ${this._deviceConflicts?.has(device.key) ? `<button data-action="review-device" data-device-key="${this._escape(device.key)}">Review latest settings</button>` : ""}
        <fieldset class="device-fieldset" ${retrying || this._savingDeviceKey === device.key ? "disabled" : ""}>
        ${this._fields(mappingFields, mapping, "mapping", device.key, [
          { fields: systemFields, values: this._draft, scope: "configuration", deviceKey: device.key },
        ])}
        </fieldset>
        ${!planning && !retrying && !dirty && Object.keys(device.suggested_mapping || {}).some(k => k !== "control_type" && !this._present(mapping[k])) ? `<button class="text" data-action="use-suggestions" data-device-key="${this._escape(device.key)}">Review suggested setup</button>` : ""}
        ${selectors || mappingFields.length || systemFields.length ? `<div class="device-save-row"><span>${dirty ? "Unsaved changes" : "Saved"}</span><button class="secondary" data-action="cancel-device" data-section="${section}" data-device-key="${this._escape(device.key)}" ${dirty && !retrying && !this._saving && !this._savingDeviceKey ? "" : "disabled"}>Discard</button><button class="primary" data-action="save-device" data-section="${section}" data-device-key="${this._escape(device.key)}" ${dirty && !this._loading && !this._refreshing && !this._saving && !this._savingDeviceKey ? "" : "disabled"}>${retrying ? "Retry save" : "Save"}</button></div>` : `<p>Choose a control method in the device settings.</p>`}
        ${!planning ? `<small class="muted">${this._escape(device.meter_entity_id || device.statistic_id || "Equipment settings")}</small>` : ""}
      </div></details>`;
  }

  _deviceFilterKey(key, schedule) {
    return "_" + (schedule ? `schedule${key[0].toUpperCase()}${key.slice(1)}` : key);
  }

  _filterDevices(devices, schedule = false) {
    const value = key => this[this._deviceFilterKey(key, schedule)] || "";
    return devices.filter(d => (!value("search") || `${d.name} ${d.room_name || ""}`.toLowerCase().includes(value("search").trim().toLowerCase()))
      && (!value("room") || (d.room_name || "No room") === value("room"))
      && (!value("category") || d.category === value("category"))
      && (!schedule || !this._scheduleMode || d.mode === this._scheduleMode));
  }

  _renderDeviceFilters(devices, schedule = false) {
    const key = name => this._deviceFilterKey(name, schedule);
    const select = (name, placeholder, values, label) => `<select aria-label="${placeholder}" data-filter="${key(name).slice(1)}"><option value="">${placeholder}</option>${values.map(v => `<option value="${this._escape(v)}" ${this[key(name)] === v ? "selected" : ""}>${this._escape(label(v))}</option>`).join("")}</select>`;
    return `<div class="filters"><input type="text" aria-label="Search devices" placeholder="Search devices" data-filter="${key("search").slice(1)}" value="${this._escape(this[key("search")] || "")}">${select("room", "All rooms", [...new Set(devices.map(d => d.room_name || "No room"))], v => v)}${select("category", "All types", [...new Set(devices.map(d => d.category).filter(Boolean))], v => this._label(v))}</div>`;
  }

  _renderScheduleFilters(devices) {
    const active = this._scheduleMode || this._scheduleSearch || this._scheduleRoom || this._scheduleCategory;
    return `<div class="schedule-filters">${this._renderDeviceFilters(devices, true)}
      <div class="mode-filters" role="group" aria-label="Filter by device mode">${[["", "All modes"], ...DEVICE_MODES].map(([mode, label]) => `<button type="button" class="${(this._scheduleMode || "") === mode ? "primary" : "secondary"} small" data-action="schedule-mode" data-mode="${mode}" aria-pressed="${(this._scheduleMode || "") === mode}">${label}</button>`).join("")}${active ? '<button type="button" class="text small" data-action="clear-schedule-filters">Clear filters</button>' : ""}</div></div>`;
  }

  _renderDevices() {
    const devices = this._sortedDevices();
    const visible = devices.filter(d => this._showExcluded || d.included);
    const filtered = this._filterDevices(visible);
    const device = filtered.find(d => d.key === this._selectedDevice) || filtered[0];
    const equipment = this._data.sections.filter(s => s.toggle && ["battery_enabled", "pool_enabled", "ev_enabled"].includes(s.toggle.key));
    const excludedCount = devices.filter(d => !d.included).length;
    const view = this._deviceView || "configuration";
    const room = device && this._deviceRoom(device);
    const views = [["configuration", "Configuration"], ["measurements", "Measurements"], ["plan", "Plan"]];
    if (device?.system) views.push(["planning", "Planning properties"]);
    return `<div class="workspace-tools">${this._renderDeviceFilters(visible)}
      <label class="choice-row"><span>Show excluded devices${excludedCount ? ` (${excludedCount})` : ""}</span><span class="switch"><input type="checkbox" aria-label="Show excluded devices" data-filter="showExcluded" ${this._showExcluded ? "checked" : ""}><span></span></span></label></div>
      <div class="settings-workspace">
        <nav class="workspace-list" aria-label="Device list">${filtered.map(item =>
          `<button type="button" data-action="edit-device" data-device-key="${this._escape(item.key)}"
            ${item.key === device?.key ? 'aria-current="true"' : ""}>${this._escape(item.name)}
            ${this._deviceFormDirty(item.key) ? "<small>Unsaved changes</small>" : item.included && item.mapping_status === "invalid" ? "<small>Needs setup</small>" : ""}</button>`).join("")}</nav>
        <section class="workspace-detail" aria-label="Selected device">
        ${device ? `<header class="workspace-heading"><div><h2>${this._escape(device.name)}</h2>
          <p>${this._escape(this._label(device.category))} · ${this._escape(device.room_name || "No room")}</p></div>
          ${room ? `<button type="button" class="text" data-action="open-room" data-room-key="${this._escape(room)}">View room</button>` : ""}</header>
          <nav class="workspace-views" aria-label="Device views">
          ${views.map(([id, label]) => `<button type="button" data-action="device-view" data-view="${id}" aria-pressed="${view === id}">${label}</button>`).join("")}</nav>
          ${view === "measurements" ? this._renderDeviceReadings(device)
            : view === "plan" ? this._renderDevicePlan(device)
            : this._renderDevice(device, view === "planning" && device.system ? "planning" : "controls", true)}`
          : "<p>No matching devices.</p>"}</section>
      </div>
      <details class="card compact"><summary>Equipment present in this home</summary><p>Choose what is installed. Planning participation is chosen separately on the website.</p>
        ${equipment.map(s => this._renderField({ ...s.toggle, help: "Describes installed equipment; planning participation and control permission are configured separately." }, this._draft[s.toggle.key])).join("")}</details>`;
  }

  _deviceRoom(device) {
    const key = device.mapping?.room_area_id || device.meter_room?.area_id;
    return key && this._data.rooms?.[key] ? key : "";
  }

  _renderDeviceReadings(device) {
    return `<div class="workspace-panel"><h3>Measurements</h3>
      ${device.meter_entity_id || device.statistic_id ? `<p>Energy meter · ${this._escape(device.meter_entity_id || device.statistic_id)}</p>` : ""}
      ${device.readings?.length ? `<dl>${device.readings.map(reading =>
        `<div><dt>${this._escape(reading.name)}</dt><dd>${this._escape(reading.value)}</dd></div>`).join("")}</dl>` : "<p>No recent measurements reported.</p>"}</div>`;
  }

  _renderDevicePlan(device) {
    const system = device.system || device.planning_system || device.system_member;
    const issues = (this._data.measurement_issues || []).filter(issue => issue.device === system);
    const slots = this._data.timeline?.slots || [];
    const scheduled = slots.some(slot => system === "battery" ? slot.battery_command != null
      : Object.prototype.hasOwnProperty.call(slot.commands || {}, device.key)
        || Object.prototype.hasOwnProperty.call(slot.commands || {}, system && "$" + system));
    const planned = device.planned && scheduled && !issues.length;
    const heading = planned ? "In the plan" : "Not in the plan";
    const reason = issues.length ? "" : !device.included ? "This device is excluded from SHS."
      : !device.planned ? "This device is set to Monitoring on the website."
      : device.mapping_status !== "ready" ? device.mapping_error || "Complete device setup before it can be planned."
      : planned ? "The current plan includes this device."
      : slots.length ? "The current plan has no instructions for this device."
      : this._data.operation?.reason || "No current plan has been received.";
    return `<div class="workspace-panel"><h3>${heading}</h3><p>${this._escape(reason)}</p>
      ${issues.map(issue => `<p>${this._escape(issue.reason)}</p>`).join("")}
      ${planned ? "" : this._deviceFieldButtons(device)}
      ${this._data.website_url ? `<a href="${this._escape(this._data.website_url)}" target="_blank" rel="noopener noreferrer">View planning on the website</a>` : ""}</div>`;
  }

  _renderRooms() {
    const rooms = Object.entries(this._data.rooms || {}).sort(([, left], [, right]) => left.localeCompare(right));
    const [room, name] = rooms.find(([key]) => key === this._selectedRoom) || rooms[0] || [];
    const devices = this._sortedDevices().filter(device => this._deviceRoom(device) === room);
    const target = this._fieldLocations().find(location => location.scope === "mapping" &&
      location.field.key === "temperature_entity_id" && devices.some(device => device.key === location.deviceKey));
    const probe = this._data.configuration?.rooms?.[room]?.temperature_entity_id ??
      (target && this._mapping(target.deviceKey)?.temperature_entity_id);
    const comfort = room && this._data.comfort_website_url ? new URL(this._data.comfort_website_url) : null;
    if (comfort) comfort.searchParams.set("room", room);
    return `<div class="settings-workspace">
      <nav class="workspace-list" aria-label="Room list">${rooms.map(([key, label]) =>
        `<button type="button" data-action="open-room" data-room-key="${this._escape(key)}"
          ${key === room ? 'aria-current="true"' : ""}>${this._escape(label)}</button>`).join("")}</nav>
      <section class="workspace-detail" aria-label="Selected room">
        <header class="workspace-heading"><h2 tabindex="-1">${this._escape(name || "Rooms")}</h2>
          ${comfort ? `<a href="${this._escape(comfort.href)}" target="_blank" rel="noopener noreferrer">Edit comfort on website</a>` : ""}</header>
        ${room ? `<div class="workspace-panel"><h3>Temperature probe</h3>
          ${target ? `<p>${this._escape(probe || "No room temperature probe shown")}</p>
            <button type="button" class="text" data-action="edit-field" data-field-token="${this._escape(target.token)}">Edit room temperature probe</button>`
            : this._renderStandaloneRoomProbe(room, probe)}
          ${this._renderRoomThermometers(room)}
          ${this._renderRoomGroup(room, probe)}</div>
          ${this._renderRoomHumidity(room)}
          ${this._renderRoomConnections(room, rooms)}
          <div class="workspace-panel"><h3>Devices</h3>
          ${devices.length ? devices.map(device => `<button type="button" class="text" data-action="edit-device" data-device-key="${this._escape(device.key)}">${this._escape(device.name)}</button>`).join("") : "<p>No SHS devices in this room.</p>"}</div>`
          : `<p>No Home Assistant rooms found.</p>${this._renderRoomConnections("", rooms)}`}
      </section></div>`;
  }

  _renderStandaloneRoomProbe(room, probe) {
    // A device's own internal temperature, such as a thermometer's chip, is not
    // the room's. It is only listed when it is already the probe, so it can be changed.
    const choices = (this._data.entities || []).filter(entity => entity.area_id === room &&
      entity.domain === "sensor" && entity.device_class === "temperature" &&
      entity.state_class === "measurement" && entity.unit === "°C" && (!entity.diagnostic || entity.entity_id === probe));
    const current = this._standaloneProbeDraft?.room === room ? this._standaloneProbeDraft.source : probe || "";
    const error = this._standaloneProbeError?.room === room ? this._standaloneProbeError.message : "";
    const selected = choice => choice === current ? "selected" : "";
    return `<div class="field"><label>Room temperature probe
      <select data-standalone-probe data-room-key="${this._escape(room)}" ${error ? 'aria-invalid="true" aria-describedby="room-probe-error"' : ""}>
        <option value="">No probe</option>
        ${probe && !choices.some(item => item.entity_id === probe) ? `<option value="${this._escape(probe)}" ${selected(probe)}>${this._escape(probe)} · Unavailable</option>` : ""}
        ${choices.map(entity => `<option value="${this._escape(entity.entity_id)}" ${selected(entity.entity_id)}>${this._escape(entity.name)} · ${this._escape(entity.entity_id)}${entity.diagnostic ? " · Device's internal temperature" : ""}</option>`).join("")}
      </select></label></div>
      ${error ? `<p id="room-probe-error" role="alert">${this._escape(error)}</p>` : ""}
      <button type="button" class="primary" data-action="save-room-probe" data-room-key="${this._escape(room)}"
        ${this._saving || current === (probe || "") ? "disabled" : ""}>Save probe</button>`;
  }

  // Optional. Kept with the room's settings.
  _renderRoomHumidity(room) {
    const saved = this._data.configuration?.rooms?.[room]?.humidity_entity_id || "";
    const choices = (this._data.entities || []).filter(entity => entity.area_id === room &&
      entity.domain === "sensor" && entity.device_class === "humidity" &&
      entity.state_class === "measurement" && entity.unit === "%");
    const current = this._humidityDraft?.room === room ? this._humidityDraft.source : saved;
    const error = this._humidityError?.room === room ? this._humidityError.message : "";
    const selected = choice => choice === current ? "selected" : "";
    return `<div class="workspace-panel" data-room-humidity-panel="${this._escape(room)}"><h3>Humidity</h3>
      <p>Optional. Choose this room's humidity sensor where moisture comes and goes with heat or air: a bathroom, where a shower warms the room as well as wetting the air, or a room whose door to a warmer, damper room is sometimes closed, which the humidity shows. Leave it empty where neither happens.</p>
      ${choices.length || saved ? `<div class="field"><label>Room humidity sensor
        <select data-room-humidity data-room-key="${this._escape(room)}" ${error ? 'aria-invalid="true" aria-describedby="room-humidity-error"' : ""}>
          <option value="">No humidity sensor</option>
          ${saved && !choices.some(item => item.entity_id === saved) ? `<option value="${this._escape(saved)}" ${selected(saved)}>${this._escape(saved)} · Unavailable</option>` : ""}
          ${choices.map(entity => `<option value="${this._escape(entity.entity_id)}" ${selected(entity.entity_id)}>${this._escape(entity.name)} · ${this._escape(entity.entity_id)}</option>`).join("")}
        </select></label></div>
        ${error ? `<p id="room-humidity-error" role="alert">${this._escape(error)}</p>` : ""}
        <button type="button" class="primary" data-action="save-room-humidity" data-room-key="${this._escape(room)}"
          ${this._saving || current === saved ? "disabled" : ""}>Save humidity sensor</button>`
        : "<p>Home Assistant has no humidity sensor in this room.</p>"}</div>`;
  }

  async _saveRoomHumidity(room) {
    const draft = this._humidityDraft;
    if (this._saving || draft?.room !== room) return;
    this._saving = true;
    this._pollRevision = (this._pollRevision || 0) + 1;
    this._humidityError = null;
    this._render();
    try {
      const data = await this._request({action: "save_room_humidity", config_entry: this._entryId,
        expected_revision: draft.revision, room_key: room, humidity_entity_id: draft.source});
      this._humidityDraft = null;
      this._mergePanel(data);
      this._acceptRefresh(data);
    } catch (error) {
      this._humidityError = {room, message: error.field_errors?.humidity_entity_id?.[0] || this._errorMessage(error)};
    } finally {
      this._saving = false;
      this._render();
      this.shadowRoot.querySelector("[data-room-humidity]")?.focus();
    }
  }

  _localInput(value) {
    const at = value ? new Date(value) : null;
    if (!at || Number.isNaN(at.getTime())) return "";
    const pad = number => String(number).padStart(2, "0");
    return `${at.getFullYear()}-${pad(at.getMonth() + 1)}-${pad(at.getDate())}T${pad(at.getHours())}:${pad(at.getMinutes())}`;
  }

  // Which thermometer served the room from when. The app keeps this so that a
  // moved or replaced sensor does not rewrite the room's earlier readings.
  _renderRoomThermometers(room) {
    const record = this._data.room_thermometers?.[room];
    if (!record?.entries?.length) return "";
    const error = this._thermometerError?.room === room ? this._thermometerError.message : "";
    const busy = this._saving ? "disabled" : "";
    return `<div class="thermometer-history" data-room-thermometers="${this._escape(room)}">
      ${record.moved_to ? `<p role="status" data-thermometer-moved>Home Assistant now has this room's thermometer in ${this._escape(record.moved_to)}. If the sensor was moved, choose this room's new thermometer. SHS keeps using this one until you do.</p>` : ""}
      <h4>Thermometers in this room over time</h4>
      <p>When a sensor is moved or replaced, change the room's probe as soon as you can, then set here the time it was put in this room. Readings before that time stay with the earlier thermometer. Remove an entry that was entered by mistake; the one before it then counts for that time.</p>
      <ul>${record.entries.map((entry, index) => `<li>
        <strong>${this._escape(entry.name)}${entry.present ? " (now)" : ""}</strong>
        <label>In this room since
          <input type="datetime-local" data-thermometer-since="${index}" value="${this._escape(this._localInput(entry.from))}"></label>
        ${!entry.from ? "<span>From the beginning.</span>" : ""}
        <button type="button" class="text" data-action="redate-room-thermometer" data-room-key="${this._escape(room)}" data-index="${index}" ${busy}>Save date</button>
        ${entry.present ? "" : `<button type="button" class="text" data-action="remove-room-thermometer" data-room-key="${this._escape(room)}" data-index="${index}" ${busy}>Remove</button>`}
      </li>`).join("")}</ul>
      ${error ? `<p id="room-thermometer-error" role="alert">${this._escape(error)}</p>` : ""}
    </div>`;
  }

  // What one of the room's thermometers is doing for the room's temperature.
  _groupSourceText(source, own) {
    const degrees = value => `${Number(value).toFixed(1)} °C`;
    const facts = [];
    if (!own && source.offset_c !== null && source.offset_c !== undefined) {
      const offset = Number(source.offset_c);
      facts.push(Math.abs(offset) < 0.05 ? "Reads the same as the probe." : `Reads ${degrees(Math.abs(offset))} ${offset > 0 ? "higher" : "lower"} than the probe, which is allowed for.`);
    }
    if (source.step_c !== null && source.step_c !== undefined) facts.push(`Reports in steps of about ${degrees(source.step_c)}.`);
    const states = own ? {
      stuck: "The probe has stopped changing. Its readings are left out until it reports a new temperature.",
      lagging: "The probe is not following the room: it still shows one temperature while the room's other thermometers have moved on. Its readings are left out while that lasts.",
      absent: "The probe is not reporting.",
      left_out: "Left out just now: it reads differently from the room's other thermometers.",
    } : {
      measuring: "Measures the room together with the probe.",
      ready: "Checks the probe, and takes over if the probe stops.",
      standing_in: "Standing in for the probe, which is not giving a usable reading.",
      watching: `Only checks whether the probe has stopped.${source.spread_c !== null && source.spread_c !== undefined ? ` It strays ${degrees(source.spread_c)} from the probe, too far to stand in for it.` : ""}`,
      learning: "Needs a day of readings beside the probe before it is used.",
      stuck: "Has stopped changing. Its readings are left out until it reports a new temperature.",
      lagging: "Not following the room: it still shows one temperature while the room's other thermometers have moved on. Its readings are left out while that lasts.",
      left_out: "Left out just now: it reads differently from the room's other thermometers.",
      absent: "Not reporting.",
    };
    // The probe is only mentioned when something is wrong with it.
    if (own) return states[source.state] ?? "";
    const state = states[source.state] ?? "Waiting for its next readings.";
    return [state, ...(source.state === "watching" ? facts.slice(1) : facts)].join(" ");
  }

  // The room's further thermometers: checked against the probe, and standing in for it.
  _renderRoomGroup(room, probe) {
    if (!probe) return "";
    const record = this._data.room_thermometers?.[room];
    const members = record?.more || [];
    const taken = new Set([probe, ...members.map(member => member.entity_id)]);
    // Not a device's own internal temperature, and not a second reading from the
    // probe's own device: neither is another thermometer for the room.
    const probeDevice = (this._data.entities || []).find(entity => entity.entity_id === probe)?.device_id;
    const choices = (this._data.entities || []).filter(entity => entity.area_id === room &&
      entity.domain === "sensor" && entity.device_class === "temperature" &&
      entity.state_class === "measurement" && entity.unit === "°C" && !taken.has(entity.entity_id) &&
      !entity.diagnostic && !(probeDevice && entity.device_id === probeDevice));
    const draft = this._groupDraft?.room === room && choices.some(entity => entity.entity_id === this._groupDraft.source)
      ? this._groupDraft.source : "";
    const error = this._groupError?.room === room ? this._groupError.message : "";
    const busy = this._saving ? "disabled" : "";
    const reading = record?.reading;
    const trouble = reading?.reason === "disagree" ? "The room's thermometers disagree and nothing says which is right, so no temperature is recorded for the room until they agree again."
      : reading?.reason === "no_source" ? "None of the room's thermometers is giving a usable reading, so no temperature is recorded for the room." : "";
    const own = members.length && record?.own?.state ? this._groupSourceText(record.own, true) : "";
    return `<div class="thermometer-group" data-room-group="${this._escape(room)}">
      <h4 tabindex="-1">More thermometers in this room</h4>
      <p>Add any other temperature sensor that is in this room, such as the one in a smoke alarm. SHS checks the room's thermometers against each other: one that stops reporting is noticed and another takes over, and a reading that only one of them shows is left out. The room's temperature stays on the probe's scale. A sensor counts from when you add it. Set an earlier time only if it has been in this room since then.</p>
      ${trouble ? `<p role="status" data-group-trouble>${this._escape(trouble)}</p>` : ""}
      ${own ? `<p data-group-own>${this._escape(own)}</p>` : ""}
      ${members.length ? `<ul>${members.map((member, index) => `<li>
        <strong>${this._escape(member.name)}</strong> <span data-group-entity>${this._escape(member.entity_id)}</span>
        <span data-group-state>${this._escape(this._groupSourceText(member, false))}</span>
        <label>In this room since
          <input type="datetime-local" data-group-since="${index}" value="${this._escape(this._localInput(member.from))}"></label>
        <button type="button" class="text" data-action="redate-room-group-thermometer" data-room-key="${this._escape(room)}" data-index="${index}" ${busy}>Save date</button>
        <button type="button" class="text" data-action="remove-room-group-thermometer" data-room-key="${this._escape(room)}" data-index="${index}" ${busy}>Remove</button>
      </li>`).join("")}</ul>` : ""}
      ${choices.length ? `<div class="field"><label>Add a thermometer
        <select data-group-thermometer data-room-key="${this._escape(room)}" ${error ? 'aria-invalid="true" aria-describedby="room-group-error"' : ""}>
          <option value="">Choose a sensor</option>
          ${choices.map(entity => `<option value="${this._escape(entity.entity_id)}" ${entity.entity_id === draft ? "selected" : ""}>${this._escape(entity.name)} · ${this._escape(entity.entity_id)}</option>`).join("")}
        </select></label></div>
        <button type="button" class="primary" data-action="add-room-group-thermometer" data-room-key="${this._escape(room)}" ${busy}>Add thermometer</button>`
        : `<p>${members.length ? "Every other room thermometer Home Assistant has in this room is already listed." : "Home Assistant has no other thermometer in this room. A sensor on the same device as the probe, or a device's own internal temperature, does not count."}</p>`}
      ${error ? `<p id="room-group-error" role="alert">${this._escape(error)}</p>` : ""}
    </div>`;
  }

  async _changeRoomGroup(action, room, index) {
    if (this._saving) return;
    const panel = this.shadowRoot.querySelector(`[data-room-group="${CSS.escape(room)}"]`);
    const request = {action, config_entry: this._entryId, room_key: room};
    if (action === "add_room_group_thermometer") {
      request.entity_id = panel?.querySelector("[data-group-thermometer]")?.value || "";
      if (!request.entity_id) {
        this._groupError = {room, message: "Choose a sensor to add."};
        this._render();
        return;
      }
    } else {
      request.index = index;
      if (action === "redate_room_group_thermometer") {
        const input = panel?.querySelector(`[data-group-since="${index}"]`);
        const entered = input?.value ? new Date(input.value) : null;
        if (!entered || Number.isNaN(entered.getTime())) {
          this._groupError = {room, message: "Give the time the thermometer was put in this room."};
          this._render();
          return;
        }
        request.since = entered.toISOString();
      }
    }
    this._saving = true;
    this._pollRevision = (this._pollRevision || 0) + 1;
    this._groupError = null;
    this._render();
    try {
      const data = await this._request(request);
      this._groupDraft = null;
      this._mergePanel(data);
      this._acceptRefresh(data);
    } catch (error) {
      this._groupError = {room, message: error.field_errors?.room_group_thermometer?.[0] || this._errorMessage(error)};
    } finally {
      this._saving = false;
      this._render();
    }
  }

  async _changeRoomThermometer(action, room, index) {
    if (this._saving) return;
    const input = this.shadowRoot.querySelector(`[data-room-thermometers="${CSS.escape(room)}"] [data-thermometer-since="${index}"]`);
    const entered = input?.value ? new Date(input.value) : null;
    if (action === "redate_room_thermometer" && entered && Number.isNaN(entered.getTime())) return;
    this._saving = true;
    this._pollRevision = (this._pollRevision || 0) + 1;
    this._thermometerError = null;
    this._render();
    try {
      const data = await this._request({action, config_entry: this._entryId, room_key: room, index,
        ...(action === "redate_room_thermometer" ? {since: entered ? entered.toISOString() : null} : {})});
      this._mergePanel(data);
      this._acceptRefresh(data);
    } catch (error) {
      this._thermometerError = {room, message: error.field_errors?.room_thermometer?.[0] || this._errorMessage(error)};
    } finally {
      this._saving = false;
      this._render();
    }
  }

  async _saveRoomProbe(room) {
    const draft = this._standaloneProbeDraft;
    if (this._saving || draft?.room !== room) return;
    this._saving = true;
    this._pollRevision = (this._pollRevision || 0) + 1;
    this._standaloneProbeError = null;
    this._render();
    try {
      const data = await this._request({action: "save_room_probe", config_entry: this._entryId,
        expected_revision: draft.revision, room_key: room, temperature_entity_id: draft.source});
      this._standaloneProbeDraft = null;
      this._mergePanel(data);
      this._acceptRefresh(data);
    } catch (error) {
      this._standaloneProbeError = {room, message: error.field_errors?.temperature_entity_id?.[0] || this._errorMessage(error)};
    } finally {
      this._saving = false;
      this._render();
      this.shadowRoot.querySelector("[data-standalone-probe]")?.focus();
    }
  }

  _availableDoorwayRooms(room) {
    const connected = new Set(this._roomConnections().filter((connection, index) =>
      index !== this._doorwayForm?.index && connection.rooms.includes(room)).flatMap(connection => connection.rooms));
    return Object.keys(this._data.rooms || {}).filter(key => key !== room && !connected.has(key));
  }

  _roomConnections() {
    return this._doorwayDraft?.connections ?? this._data.configuration.room_connections?.connections ?? [];
  }

  _editRoomConnections(edges) {
    this._doorwayDraft = {revision: this._doorwayDraft?.revision ?? this._data.revision, connections: edges};
    this._doorwaySaveRequest = null;
    this._doorwayError = "";
  }

  async _saveRoomConnections() {
    if (this._saving || !this._doorwayDraft) return;
    this._doorwaySaveRequest ||= {action: "save_room_connections", config_entry: this._entryId,
      expected_revision: this._doorwayDraft.revision, request_id: newRequestId(),
      connections: this._clone(this._doorwayDraft.connections)};
    this._saving = true;
    this._doorwayError = "";
    this._pollRevision = (this._pollRevision || 0) + 1;
    this._render();
    try {
      const data = await this._request(this._doorwaySaveRequest);
      this._mergePanel(data);
      this._doorwayDraft = this._doorwayForm = this._doorwaySaveRequest = null;
    } catch (error) {
      this._doorwayError = error.field_errors?.connections?.join(" ") || this._errorMessage(error);
    } finally {
      this._saving = false;
      this._render();
      this.shadowRoot.querySelector("[data-connections-editor]")?.focus();
    }
  }

  _renderRoomConnections(room, rooms) {
    const names = this._data.rooms;
    if (!this._data.configuration.room_connections) {
      return `<div class="workspace-panel room-connections"><h3>Room connections</h3>
        <p role="status">Recovering your saved room connections. SHS retries automatically.</p></div>`;
    }
    const available = this._availableDoorwayRooms(room);
    const form = this._doorwayForm?.room === room ? this._doorwayForm : null;
    const connections = this._roomConnections().map(({rooms: pair}, index) => {
      const orphaned = pair.every(key => !names[key]);
      if (!pair.includes(room) && !orphaned) return "";
      const other = pair.find(key => key !== room);
      const label = orphaned ? pair.join(" ↔ ") : names[other] ?? other;
      return `<li><div><strong>${this._escape(label)}</strong>${names[other] ? "" : '<span class="muted">Room no longer in Home Assistant</span>'}</div>
        <div class="doorway-actions">${orphaned ? "" : `<button type="button" class="text" data-action="edit-doorway" data-room-key="${this._escape(room)}" data-index="${index}" aria-label="Edit doorway to ${this._escape(label)}" ${this._saving ? "disabled" : ""}>Edit</button>`}
        <button type="button" class="text" data-action="remove-doorway" data-index="${index}" aria-label="Remove doorway to ${this._escape(label)}" ${this._saving ? "disabled" : ""}>Remove</button></div></li>`;
    }).filter(Boolean);
    return `<details class="workspace-panel room-connections" data-connections-editor tabindex="-1" ${this._doorwayError ? 'aria-invalid="true" aria-describedby="room-connections-error"' : ""} data-open-key="room-connections" ${this._expanded.has("room-connections") ? "open" : ""}>
      <summary>Room connections</summary>
      <div class="section-head doorway-heading"><div><h3>Doorways</h3><p class="muted">Add doorways that let heat move between rooms.</p></div>
        ${form ? "" : `<button type="button" class="secondary" data-action="open-doorway-form" data-room-key="${this._escape(room)}" ${available.length && !this._saving ? "" : "disabled"}>Add doorway</button>`}</div>
      ${connections.length ? `<ul class="doorway-list">${connections.join("")}</ul>` : '<p class="muted">No doorways added.</p>'}
      ${form ? `<div class="doorway-form"><div class="field-grid">
        <label class="field">Connected room<select data-doorway-field="connectedRoom" data-field-key="doorway-room" ${this._saving ? "disabled" : ""}>
          <option value="">Choose a room</option>${rooms.filter(([key]) => available.includes(key)).map(([key, name]) =>
            `<option value="${this._escape(key)}" ${key === form.connectedRoom ? "selected" : ""}>${this._escape(name)}</option>`).join("")}
        </select></label></div>
        <div class="doorway-actions"><button type="button" class="primary" data-action="add-doorway" ${available.includes(form.connectedRoom) && !this._saving ? "" : "disabled"}>${form.index == null ? "Add connection" : "Update connection"}</button>
        <button type="button" class="secondary" data-action="cancel-doorway">Cancel</button></div></div>` : ""}
      ${this._doorwayError ? `<p id="room-connections-error" role="alert">${this._escape(this._doorwayError)}</p>` : ""}
      <div class="doorway-actions"><span role="status">${this._doorwayDraft ? "Unsaved changes" : "Saved in the SHS app"}</span>
        <button type="button" class="primary" data-action="save-room-connections" ${this._doorwayDraft && !this._saving ? "" : "disabled"}>${this._saving ? "Saving…" : "Save connections"}</button>
        <button type="button" class="secondary" data-action="discard-room-connections" ${this._doorwayDraft && !this._saving ? "" : "disabled"}>${this._doorwayError ? "Reload saved connections" : "Discard"}</button></div>
    </details>`;
  }

  _scheduleSlot(device, slot) {
    const system = device.system || device.system_member;
    const owner = system ? "$" + system : device.key;
    return slot.execution_owners?.includes(owner) && slot.execution ? slot.execution : slot;
  }

  _controllerDetails(device) {
    return device.controller_explanation ? `<p class="muted">${this._escape(device.controller_explanation).replaceAll("\n", "<br>")}</p>` : "";
  }

  _batteryOutlook(device) {
    const explanation = device.battery_runtime?.explanation;
    if (!explanation || this._refreshError) return '<p class="muted battery-outlook">Waiting for a current battery plan and measurements.</p>';
    const locale = this._data?.locale?.language;
    const timeZone = this._data?.locale?.timezone;
    const deadline = explanation.deadline_ms == null ? "" : ` Aim to finish by ${new Date(explanation.deadline_ms).toLocaleString(locale, { timeZone, hour: "2-digit", minute: "2-digit", month: "short", day: "numeric" })}.`;
    return `<p class="muted battery-outlook">${this._escape(explanation.plan)}<br>${this._escape(explanation.difference)}<br>${this._escape(explanation.next + deadline)}</p>`;
  }

  _batteryLiveInputs(device) {
    const runtime = device.battery_runtime;
    if (!runtime) {
      const live = device.live_inputs;
      if (!live) return "";
      const labels = {house_consumption_power_entity: "House", solar_production_power_entity: "Solar", battery_power_measurement_entity: "Battery"};
      const readings = Object.entries(labels).map(([key, label]) => {
        const row = live.sources?.[key];
        return `${label}: ${!row || row.state === "unavailable" || live.capture_stale ? "unavailable" : `${(row.watts / 1000).toFixed(2)} kW${row.state === "stale_report" ? " (stale)" : ""}`}`;
      });
      return `<p class="muted">${this._escape(readings.join(" · "))}<br>Waiting for the battery plan and current equipment readings.</p>`;
    }
    const display = runtime.display;
    if (!display) return "";
    return `${display.plan_warning ? `<p class="warning battery-plan-rejection">${this._escape(display.plan_warning)}</p>` : ""}<p class="muted">${this._escape(display.status)}<br>${this._escape(display.now)}${display.loss ? `<br>${this._escape(display.loss)}` : ""}</p>`;
  }

  _scheduleCommand(device, slot) {
    slot = this._scheduleSlot(device, slot);
    const deviceAction = { heating: "heating", cooling: "cooling", hot_water: "heating", pool_heating: "heating", ev_charging: "charging" }[device.category] || "general";
    const result = (text, active = false, action = deviceAction) => ({ text, active, action: active ? action : "idle" });
    const system = device.system || device.system_member;
    if (system && !(slot.capabilities || this._data.timeline?.capabilities)?.[system]) return result("No instruction");
    // A member runs with its system; its own device command was never executable.
    if (device.system_member === "pool") return slot.pool_w > 0 ? result("Runs with pool heating", true, "heating") : result("No heating requested");
    if (device.system_member === "ev") return slot.ev_target_current_a > 0 ? result("Runs with vehicle charging", true, "charging") : result("Charging off");
    if (device.system === "battery") {
      const command = slot.battery_command;
      if (!command || ![2, 3].includes(command.schema_version)) return result("No supported instruction");
      const labels = this._batteryCommandLabels(command);
      // Neither hold nor idle requests anything of the pack, so both stay idle-coloured.
      return result(labels[command.operation] || "No supported instruction",
        Boolean(labels[command.operation]) && !["hold", "idle"].includes(command.operation),
        { solar_charge: "charging", grid_charge: "charging", supply_house: "discharging", export: "discharging" }[command.operation] || "general");
    }
    if (device.system === "ev") return slot.ev_target_current_a > 0 ? result(`Charge ${slot.ev_target_current_a} A`, true, "charging") : result("Charging off");
    if (device.system === "pool") return slot.pool_w > 0 ? result(`Heat · ${slot.pool_w} W planned`, true, "heating") : result("No heating requested");
    const command = slot.commands?.[device.key];
    if (!command) return result("No instruction");
    if (command.type === "setpoint") return result(`Hold ${command.target_c} °C`, true);
    if (command.type === "switch_schedule") return result(command.on_seconds ? "On" : "Off", command.on_seconds > 0);
    if (command.type === "permit_inhibit") return result(command.permitted ? "Allowed to run" : "Paused", command.permitted);
    if (command.type === "variable_power") return result(`${command.value} ${command.unit}`, command.value > 0);
    return result(command.reason || "No supported instruction");
  }

  _scheduleLegend() {
    return `<div class="schedule-legend" aria-label="Requested action colours"><span class="muted">Requested action:</span>${Object.entries(SCHEDULE_ACTIONS).map(([action, { label }]) => `<span><i class="action-swatch" data-schedule-action="${action}" aria-hidden="true"></i>${label}</span>`).join("")}</div>`;
  }

  _batteryCommandLabels(command) {
    const watts = value => `${Math.round(value)} W`;
    return {
      self_consumption: "Solar capture and house supply",
      solar_charge: "Capture surplus · preserve",
      grid_charge: `Charge up to ${watts(command.charge_limit_w)} · grid allowed`,
      supply_house: `Supply house up to ${watts(command.discharge_limit_w)}`,
      export: `Discharge up to ${watts(command.discharge_limit_w)} · export allowed`,
      // Schema 2 held the battery inert; schema 3 keeps absorbing surplus while it holds.
      hold: command.schema_version >= 3 ? "Preserve charge · capture surplus" : "Preserve battery",
      idle: "Preserve charge · export surplus",
    };
  }

  _sameScheduleNumber(left, right) {
    return Number.isFinite(left) && Number.isFinite(right) && Math.abs(left - right) < 0.01;
  }

  _decisionMatchesPlan(device, slot, decision) {
    if (decision.kind === "battery") {
      const command = slot.battery_command;
      return Boolean(command) && decision.operation === command.operation
        && this._sameScheduleNumber(decision.charge_limit_w, command.charge_limit_w)
        && this._sameScheduleNumber(decision.discharge_limit_w, command.discharge_limit_w);
    }
    if (decision.kind === "ev") {
      const current = Number(slot.ev_target_current_a);
      return Number.isFinite(current) && decision.charging === (current > 0)
        && this._sameScheduleNumber(decision.current_a, current);
    }
    if (decision.kind === "pool") return decision.heating === (Number(slot.pool_w) > 0);
    const command = slot.commands?.[device.key];
    if (!command || decision.kind !== command.type) return false;
    if (decision.kind === "setpoint") {
      return Array.isArray(decision.target_c) && decision.target_c.length > 0
        && decision.target_c.every(value => this._sameScheduleNumber(value, command.target_c));
    }
    if (decision.kind === "switch_schedule") return decision.on === (command.on_seconds > 0);
    if (decision.kind === "permit_inhibit") return decision.permitted === command.permitted;
    if (decision.kind === "variable_power") return this._sameScheduleNumber(decision.value, command.value) && decision.unit === command.unit;
    return false;
  }

  _controllerDecisionText(device, slot, decision) {
    const number = value => Number(value.toFixed(6));
    if (decision.kind === "battery") {
      const command = slot.battery_command;
      if (!command || decision.operation !== command.operation) {
        return this._batteryCommandLabels({ ...decision, schema_version: decision.schema_version || 3 })[decision.operation] || "Different battery request";
      }
      const changes = [];
      if (!this._sameScheduleNumber(decision.charge_limit_w, command.charge_limit_w)) changes.push(`Charge limit ${Math.round(decision.charge_limit_w)} W`);
      if (!this._sameScheduleNumber(decision.discharge_limit_w, command.discharge_limit_w)) changes.push(`Discharge limit ${Math.round(decision.discharge_limit_w)} W`);
      return changes.join(" · ");
    }
    if (decision.kind === "ev") return decision.charging ? `Charge ${number(decision.current_a)} A` : `Charging off${decision.reason && decision.reason !== "plan requests charging off" ? ` (${decision.reason})` : ""}`;
    if (decision.kind === "pool") return decision.heating ? "Heating on" : `Heating off${Number.isFinite(decision.water_temperature_c) ? ` at ${number(decision.water_temperature_c)} °C` : ""}`;
    // A room heat pump is switched between Heat and Off; its own temperature setting is not SHS's.
    if (decision.kind === "setpoint" && decision.mode) return decision.mode === "heat" ? "Heat at its own setting" : "Off";
    if (decision.kind === "setpoint") return `Hold ${(decision.target_c || []).map(number).join("/")} °C`;
    if (decision.kind === "switch_schedule") return decision.on ? "On" : "Off";
    if (decision.kind === "permit_inhibit") return decision.permitted ? "Allowed to run" : "Paused";
    if (decision.kind === "variable_power") return `${number(decision.value)} ${decision.unit}`;
    return "";
  }

  _scheduleCommandDetail(device, slot) {
    slot = this._scheduleSlot(device, slot);
    const status = device.execution_status || {};
    const decision = device.system === "battery" ? device.battery_runtime?.decision || status.decision : status.decision;
    if (!decision) return "";
    const start = Date.parse(slot.start);
    const durationHours = Number(slot.duration_hours);
    const now = Date.parse(this._data.operation?.now);
    const statusStart = Date.parse(status.slot_start);
    const current = Number.isFinite(start) && Number.isFinite(durationHours) && durationHours > 0
      && Number.isFinite(now) && start <= now && now < start + durationHours * 3600000;
    if (Number.isFinite(statusStart) ? statusStart !== start : !current) return "";
    if (this._decisionMatchesPlan(device, slot, decision)) return "";
    const text = this._controllerDecisionText(device, slot, decision);
    if (!text) return "";
    const label = device.mode === "control_verification" ? "Controller test" : "Controller";
    return `<span class="command-detail muted"> · ${label}: ${this._escape(text)}</span>`;
  }

  _schedulePrices(slot) {
    // `|| 0` turns a rounded -0 into 0 so a near-zero sell price never reads as -0.00.
    const price = (label, value) => Number.isFinite(value) ? `${label} ${(Math.round(value * 100) / 100 || 0).toFixed(2)} SEK/kWh` : "";
    const prices = [price("Buy", slot.shadow_import_sek_per_kwh), price("Sell", slot.shadow_export_sek_per_kwh)].filter(Boolean);
    return prices.length ? `: ${prices.join(", ")}` : "";
  }

  _scheduleDemand(slot) {
    if (!Number.isFinite(slot.load_w) || slot.load_w < 0) return "";
    return ` · Expected house demand: ${(slot.load_w / 1000).toFixed(2)} kW`;
  }

  _renderSchedule() {
    const status = this._data.operation;
    const now = Date.parse(status.now);
    const available = (this._refreshError ? [] : this._data.timeline?.slots || []).filter(slot => Date.parse(slot.start) + 900000 > now);
    const slots = this._fullHorizon ? available : available.filter(slot => Date.parse(slot.start) < now + 86400000);
    const allDevices = this._sortedDevices().filter(d => d.planned);
    const devices = this._filterDevices(allDevices, true);
    const scheduledDevices = devices;
    const start = Date.parse(slots[0]?.start), end = Date.parse(slots.at(-1)?.start) + 900000;
    const position = (now - start) / (end - start) * 100;
    const selectedIndex = Number.isInteger(this._selectedSlot) && slots[this._selectedSlot] ? this._selectedSlot : 0;
    const selected = slots[selectedIndex];
    return `${this._renderScheduleFilters(allDevices)}<div class="card"><div class="status-heading"><h2>Your schedule</h2>${this._refreshError ? this._statusBadge("unavailable", "Status unconfirmed") : this._statusBadge(status.state, status.label)}</div>
      <p>${this._escape(this._refreshError ? "Current status could not be confirmed. The last received status may be stale." : status.reason)}</p>${status.plan_id ? `<p>Plan <code title="${this._escape(status.plan_id)}">${this._escape(status.plan_id.slice(0, 8))}</code> · Issued ${this._time(status.issued_at)}</p>` : ""}
      ${slots.length && scheduledDevices.length ? `<button class="text" data-action="horizon">${this._fullHorizon ? "Show next 24 hours" : "Show full available plan"}</button>${this._scheduleLegend()}<p class="muted">Solid: published prices · Striped: estimated prices · Red line: now. Select a quarter to inspect its requests.</p><div class="timeline-scroll"><div class="timeline"><div class="timeline-times"><span>${this._time(slots[0].start)}</span><span>${this._time(end)}</span></div>
      ${scheduledDevices.map(d => `<div class="timeline-row"><strong>${this._escape(d.name)}</strong><div class="timeline-track">${slots.map((slot, index) => {
        const { text, active, action } = this._scheduleCommand(d, slot);
        const description = `${SCHEDULE_ACTIONS[action].label} · ${text}`;
        return `<button class="slot ${active ? "running" : ""} ${slot.binding ? "" : "advisory"} ${index === selectedIndex ? "selected" : ""}" data-action="slot" data-index="${index}" data-schedule-action="${action}" aria-pressed="${index === selectedIndex}" aria-label="${this._escape(d.name + ', ' + this._time(slot.start) + ', ' + description + (slot.binding ? ', published prices' : ', estimated prices'))}" title="${this._escape(description)}"></button>`;
      }).join("")}${position >= 0 && position <= 100 ? `<span class="now-line" style="left:${position}%"></span>` : ""}</div></div>`).join("")}</div></div>${selected ? `<div aria-live="polite"><h3>${this._time(selected.start)} · ${selected.binding ? "Published prices" : "Estimated prices"}${this._schedulePrices(selected)}${this._scheduleDemand(selected)}</h3><ul>${scheduledDevices.map(d => `<li>${this._escape(d.name)}: Plan: ${this._escape(this._scheduleCommand(d, selected).text)}${this._scheduleCommandDetail(d, selected)}</li>`).join("")}</ul></div>` : ""}` : `<p>${slots.length ? "No Planned devices match these filters." : "No actionable schedule is available. Details are in Status."}</p>`}
      <p>Details show the plan first and add a differing controller decision. Battery requests follow live demand within their limits. Controller tests are hypothetical. Requests do not prove delivery.</p></div>
      <div class="card"><h2>Controller diagnostics</h2><p>Download every Included device, with its current mode, configuration, readings, plan and controller status. Retained runtime evaluations and real service calls are separate from simulated verification commands and coverage. Verification does not prove physical response. The file contains local entity IDs and configuration. Observations are sampled about once a minute in every mode, with up to 720 samples retained. Energy-counter differences are labelled as interval averages, with missing or stale readings identified. Current-session checks and coverage are summarised separately from older evidence. Repeated checks are grouped; up to 2,000 groups of each kind are retained. Battery execution includes its complete accounting journal and its latest 8,192 execution traces. Downloads are gzip-compressed JSON.</p><button class="secondary" data-action="verification">Download controller diagnostics</button></div>
      ${this._data.sections.filter(s => s.id === "electrical_limits").map(s => this._renderSection({ ...s, title: "House electrical limits", fields: s.fields.filter(f => f.key.startsWith("grid_")) })).join("")}
      <p class="muted">Set each device to Monitoring or Planned on the website. Set it to Verification or Controlling here. Website choices last received ${this._time(this._data.portal.refreshed_at)}.</p>
      ${!devices.length ? '<p role="status">No devices match these filters.</p>' : ""}
      ${devices.map(d => `<article class="card schedule-device"><div class="status-heading"><h2>${this._escape(d.name)}</h2><button class="text" data-action="edit-device" data-device-key="${this._escape(d.key)}">Edit setup</button></div>${this._choices(d)}<div class="device-field-issues">${this._deviceFieldButtons(d)}</div>${d.readings?.length ? `<p class="muted">Observed: ${d.readings.map(r => `<span title="${this._escape(r.name + ", updated " + this._time(r.updated_at))}">${this._escape(r.value + " " + r.unit)}</span>`).join(" · ")}</p>` : ""}<small class="muted">${this._escape(this._label(d.execution_status?.state))}${d.execution_status?.reason ? ` · ${this._escape(d.execution_status.reason)}` : ""}${slots[1] && d.included && d.system !== "battery" ? ` · Next quarter ${this._time(slots[1].start)}: ${this._escape(this._scheduleCommand(d, slots[1]).text)}` : ""}</small>${this._batteryLiveInputs(d)}${d.system === "battery" ? this._batteryOutlook(d) : this._controllerDetails(d)}</article>`).join("")}`;
  }

  _attention() {
    const items = [...(this._data?.attention || [])];
    for (const device of this._data?.devices || []) {
      if (device.included && device.planned && Object.keys(device.field_errors || {}).length) {
        const fields = Object.entries(device.field_errors).map(([key, messages]) => ({
          key, scope: key === "pool_water_temperature_entity" ? "configuration" : "mapping",
          device_key: device.key, message: messages.join("; "),
        })).filter(field => !items.some(item => item.fix?.fields?.some(existing =>
          existing.key === field.key && (existing.scope || "configuration") === field.scope &&
          (!existing.device_key || existing.device_key === field.device_key))));
        if (fields.length) items.push({ key: "setup:" + device.key, severity: "warning",
          title: `${device.name}: setup needs attention`, detail: "Complete the highlighted settings before enabling control.",
          fix: { kind: "fields", fields }, device_key: device.key });
      }
    }
    if (this._data?.portal?.error) items.push({ key: "website_refresh", severity: "warning", title: "Website choices could not be refreshed", detail: this._data.portal.error, next_step: "Refresh website choices to retry. The last received choices remain in use.", fix: { kind: "refresh_choices" } });
    if (this._refreshWarning()) items.push({ key: "status_refresh", severity: "error", title: "Current status could not be refreshed",
      detail: this._refreshError, next_step: "Check the connection to Home Assistant, then retry the status refresh. Displayed states may be stale.", fix: { kind: "refresh" } });
    return items.sort((a, b) => ({error:0, warning:1, info:2}[a.severity] ?? 2) - ({error:0, warning:1, info:2}[b.severity] ?? 2));
  }

  _attentionForTab(tab) { return tab === "status" ? this._attention().filter(i => i.severity !== "info") : []; }

  _openStatus(key) {
    this._tab = "status";
    if (key && !this._attention().some(item => item.key === key)) this._notice = "This warning is no longer reported in the latest status.";
    this._render();
    const cards = [...this.shadowRoot.querySelectorAll("[data-attention-key]")];
    const card = key ? cards.find(node => node.dataset.attentionKey === key) : cards[0];
    if (card) { card.scrollIntoView({ behavior: "smooth", block: "start" }); card.focus({ preventScroll: true }); }
  }

  _attentionActions(item) {
    const fix = item.fix || {};
    const device = this._data.devices.find(d => d.key === (fix.device_key || item.device_key) || (fix.system && d.system === fix.system));
    const targets = this._fieldTargets(item);
    const edit = device && !targets.length && (!fix.kind || fix.kind === "device") ? `<button class="text" data-action="edit-device" data-device-key="${this._escape(device.key)}">Edit ${this._escape(device.name)} setup</button>` : "";
    const affected = this._sortedDevices().filter(d => fix.device_keys?.includes(d.key)).map(d => `<button class="text" data-action="edit-device" data-device-key="${this._escape(d.key)}">Edit ${this._escape(d.name)} setup</button>`).join("");
    let primary = "";
    if (fix.url) primary = `<a href="${this._escape(fix.url)}" target="_blank" rel="noreferrer">Open website settings</a>`;
    else if (fix.kind === "entity" && fix.entity_id) primary = `<button class="text" data-action="inspect-entity" data-entity-id="${this._escape(fix.entity_id)}">Inspect source entity</button>`;
    else if (fix.kind === "entities") primary = fix.entity_ids.map(entity => `<button class="text" data-action="inspect-entity" data-entity-id="${this._escape(entity)}">Inspect ${this._escape(entity)}</button>`).join("");
    else if (fix.kind === "diagnostics") primary = `<button class="secondary" data-action="download">Download diagnostics</button>`;
    else if (fix.kind === "refresh_choices") primary = `<button class="secondary" data-action="refresh">Refresh website choices</button>`;
    else if (fix.kind === "refresh") primary = `<button class="secondary" data-action="retry">Retry status refresh</button>`;
    else if (!device) primary = TABS.filter(([id]) => id !== "status" && (fix.tabs || [fix.tab]).includes(id)).map(([id, name]) => `<button class="text" data-action="tab" data-tab="${id}">Open ${name}</button>`).join("");
    const evidence = item.device_key && fix.kind !== "diagnostics" ? `<button class="text" data-action="${item.verification ? "verification" : "download"}">${item.verification ? "Download verification log" : "Download diagnostics"}</button>` : "";
    return primary + this._fieldButtons(targets) + edit + affected + evidence;
  }

  _renderAttention() {
    return this._attention().map(item => `<article class="attention-item ${this._escape(item.severity)}" data-attention-key="${this._escape(item.key)}" tabindex="-1"><strong>${this._escape(item.title)}</strong><p>${this._escape(item.detail)}</p>${item.next_step ? `<p><strong>What to do:</strong> ${this._escape(item.next_step)}</p>` : ""}${item.items?.length ? `<ul>${item.items.map(i => `<li>${this._escape(i)}</li>`).join("")}</ul>` : ""}
      ${item.slot_start ? `<p class="muted">Plan quarter: ${this._time(item.slot_start)}${item.plan_id ? ` · Plan ${this._escape(item.plan_id)}` : ""}</p>` : ""}
      ${this._attentionActions(item)}</article>`).join("");
  }

  _renderStatus() {
    const status = this._data.operation, values = this._data.diagnostics, readiness = this._data.readiness;
    const rows = (items) => `<dl>${items.map(([label, value]) => `<div><dt>${this._escape(label)}</dt><dd>${this._escape(value ?? "Not yet")}</dd></div>`).join("")}</dl>`;
    const warningCount = this._attentionForTab("status").length;
    const controllers = this._sortedDevices().map(d => [d.name, `${this._label(d.execution_status?.state)}${d.execution_status?.reason ? ': ' + d.execution_status.reason : ''}`]);
    return `<section class="card"><div class="status-heading"><h2>Integration status</h2>${warningCount ? this._statusBadge("warning", "Needs attention") : this._statusBadge(status.state, status.label)}</div><p>Planning: ${this._escape(this._refreshError ? "Current status is unconfirmed." : status.reason)}</p>${warningCount ? `<p>${warningCount} item${warningCount === 1 ? "" : "s"} need${warningCount === 1 ? "s" : ""} attention below.</p>` : ""}${status.recovering ? `<p>Requesting a fresh plan automatically…</p>` : status.retry_at && !status.actionable ? `<p>Automatic recovery will retry at ${this._time(status.retry_at)}.</p>` : ""}${values.last_optimisation_error ? `<p role="alert">Latest planning error: ${this._escape(values.last_optimisation_error)}</p>` : ""}${values.last_runtime_error ? `<p role="alert">Website status delivery failed: ${this._escape(values.last_runtime_error)}</p>` : ""}${this._refreshWarning() ? `<p role="alert">Status refresh failed: ${this._escape(this._refreshError)}. These readings may be stale.</p>` : ""}<button class="secondary" data-action="download">Download redacted diagnostics</button></section>
      ${this._attention().length ? `<div class="attention" aria-label="Status details">${this._renderAttention()}</div>` : ""}
      <details class="card diagnostics compact"><summary>Data delivery</summary>${rows([["Latest status delivered to website", this._time(values.last_runtime_report)], ["Latest daily delivery", this._time(values.last_daily_push)], ["Latest daily error", values.last_daily_push_error], ["Latest planning attempt", this._time(readiness.last_plan_attempt)], ["Latest successful exchange", this._time(readiness.last_plan_push)], ["Electrical readings received through", this._time(readiness.actuals_accepted_until)], ["New electrical quarters in latest exchange", readiness.actual_slots_accepted], ["Room readings received through", this._time(values.thermal_slots_accepted_until)], ["New room quarters in latest exchange", values.last_thermal_slots_accepted], ["Website choices received", this._time(this._data.portal.refreshed_at)]])}<p>Zero new quarters does not erase earlier history.</p></details>
      <details class="card diagnostics compact"><summary>Planner</summary>${rows([["Current plan", status.label], ["Plan identifier", status.plan_id], ["Issued", this._time(status.issued_at)], ["Published prices until", this._time(status.binding_until)], ["Valid until", this._time(status.valid_until)], ["Latest exchange error", values.last_optimisation_error], ["Tariff", this._label(values.tariff_status)], ["Subscription", values.subscription_active ? "Active" : "Inactive or unavailable"]])}${readiness.missing_inputs?.length ? `<ul>${readiness.missing_inputs.map(i => `<li>${this._escape(i)}</li>`).join("")}</ul>` : ""}</details>
      <details class="card diagnostics compact"><summary>Device execution</summary>${rows(controllers)}<p>A confirmed target means Home Assistant accepted the setting. Physical delivery requires a measurement.</p></details>
      ${values.migration ? `<details class="card compact"><summary>Configuration upgrade</summary>${[["imported", "Settings carried forward"], ["removed", "Old fields removed"], ["needs_attention", "Setup gaps found at upgrade"]].map(([key, label]) => `<h3>${label}</h3><ul>${(values.migration[key] || []).map(name => `<li>${this._escape(name)}</li>`).join("")}</ul>`).join("")}</details>` : ""}`;
  }

  _renderMeasurementIssues() {
    const issues = this._data.measurement_issues || [];
    if (!issues.length) return "";
    return `<aside class="card alert warning" role="status" data-measurement-issues><h2>Left out of this plan: sensor readings could not be used</h2><p>Only these devices are affected; the rest of the home is planned as usual. Once a sensor reports a real value again, a manual replan is recommended.</p><ul>${issues.map(issue => `<li>${this._escape(issue.reason)}${issue.entity_id ? ` <button class="text" data-action="inspect-entity" data-entity-id="${this._escape(issue.entity_id)}">Inspect source entity</button>` : ""}</li>`).join("")}</ul></aside>`;
  }

  _renderExecutionReplanning() {
    const state = this._data.readiness?.execution_replanning || {};
    const owners = Object.values(state.owners || {});
    const pending = Boolean(state.in_flight || Object.keys(state.pending || {}).length);
    if (!owners.length && !pending) return "";
    const names = { $ev: "Car", $pool: "Pool heating", $battery: "House battery" };
    const name = owner => names[owner] || this._sortedDevices().find(device => device.key === owner)?.name || "Planned device";
    const progress = state.retry_on_exchange ? "Automatic replanning is awaiting a retry." :
      pending ? "Automatically updating the household plan." : "The plan includes the observed device availability.";
    return `<aside class="card" role="status" data-execution-replanning><h2>Device availability</h2>
      <p>${progress} Other executable loads keep their commitments for the next hour.</p>
      ${owners.length ? `<ul>${owners.map(change => `<li><strong>${this._escape(name(change.owner))}:</strong> ${change.status === "capacity_limited" ? `Charging remains available at ${this._escape(change.maximum_current_a)} A; remaining work is rescheduled.` : change.status === "faulted" ? "Unavailable until recovery is observed." : change.owner === "$ev" ? "Future charging remains conditional on connection." : "The missed interval will be rescheduled."}</li>`).join("")}</ul>` : ""}</aside>`;
  }

  _renderReplanRecommendations() {
    const reasons = this._data.replan_recommendations || [];
    if (!reasons.length && !this._replanning && !this._replanError) return "";
    return `<aside class="card${this._replanning ? "" : " alert warning"}" data-replan>
      <div class="status-heading"><h2>${this._replanning ? "Energy plan" : "Manual replan recommended"}</h2>
        <button type="button" class="secondary replan-button" data-action="replan" aria-busy="${Boolean(this._replanning)}" ${this._replanning || this._refreshing ? "disabled" : ""}>${this._replanning ? '<span class="spinner" aria-hidden="true"></span>Replanning…' : "Replan now"}</button></div>
      ${this._replanning ? "" : `<p>The current schedule is retained. Replan with fresh measurements to update it.</p><details><summary>Reasons and times</summary><ul>${reasons.map(r => `<li>${this._escape(r.reason)} · ${this._time(r.occurred_at)}</li>`).join("")}</ul></details>`}
      ${this._replanError ? `<p role="alert">Could not replan: ${this._escape(this._replanError)}</p>` : ""}</aside>`;
  }

  _renderBody() {
    if (this._tab === "energy") return this._renderEnergy();
    if (this._tab === "devices") return this._renderDevices();
    if (this._tab === "rooms") return this._renderRooms();
    if (this._tab === "notifications") return this._renderNotifications();
    if (this._tab === "schedule") return this._renderSchedule();
    return this._renderStatus();
  }

  _renderEntrySelection() {
    return `<main class="shell"><header class="topbar"><button type="button" class="icon-button" data-action="back" aria-label="Back">←</button><div><h1>SHS Energy configuration</h1><p>Select the Home Assistant connection to configure.</p></div></header><section class="content"><div class="card entry-list">${(this._data.entries || []).map((entry) => `<button type="button" data-action="select-entry" data-entry-id="${this._escape(entry.entry_id)}"><strong>${this._escape(entry.title)}</strong><span>${this._escape(entry.state)}</span></button>`).join("") || "No SHS Energy entries are installed."}</div></section></main>`;
  }

  _entityInspector() {
    const id=this._inspectedEntity, entity=this._data.entities.find(row=>row.entity_id===id);
    return `<dialog aria-label="Source entity"><h2>${this._escape(entity?.name||id)}</h2><p>${this._escape(id)}</p><p>${this._escape(entity?.state??"Unavailable")} ${this._escape(entity?.unit||"")}</p><p>Last update: ${this._escape(entity?.last_updated||"Unknown")}</p><a href="/history?entity_id=${encodeURIComponent(id)}" target="_top">Open history in Home Assistant</a><p><button data-action="close-inspector">Close</button></p></dialog>`;
  }

  _renderDatalist() {
    if (!this._data?.entities) return "";
    const options = (entities) => entities
      .map(
        (entity) =>
          `<option value="${this._escape(entity.entity_id)}">${this._escape(entity.name)}${entity.area_name ? ` · ${this._escape(entity.area_name)}` : " · No area"}${entity.unit ? ` · ${this._escape(entity.unit)}` : ""}</option>`
      )
      .join("");
    const powerEntities = this._data.entities.filter(
      (entity) => entity.domain === "sensor" && ["W", "kW"].includes(entity.unit)
    );
    return `<datalist id="shs-entity-list">${options(this._data.entities)}</datalist><datalist id="shs-power-list">${options(powerEntities)}</datalist><datalist id="shs-energy-list">${options(this._data.entities.filter(e => e.domain === "sensor" && ["Wh", "kWh", "MWh"].includes(e.unit)))}</datalist><datalist id="shs-percent-list">${options(this._data.entities.filter(e => e.domain === "sensor" && e.unit === "%"))}</datalist>`;
  }

  _render({ expandedCard } = {}) {
    if (!this.shadowRoot) return;
    const inspectorOpen = this._inspectedEntity && this.shadowRoot.querySelector("dialog[open]");
    const active = this.shadowRoot.activeElement;
    const focusKey = active?.dataset.fieldKey;
    const focusDevice = active?.dataset.deviceKey;
    const focusFilter = active?.dataset.filter;
    const focusMode = active?.dataset.action === "schedule-mode" ? active.dataset.mode : null;
    const selection = active && "selectionStart" in active ? active.selectionStart : null;
    for (const node of this.shadowRoot.querySelectorAll("details[data-open-key]")) {
      if (node.open) this._expanded.add(node.dataset.openKey); else this._expanded.delete(node.dataset.openKey);
    }
    if (expandedCard) this._expanded.add(expandedCard);
    if (!this._backend || (this._loading && !this._data)) {
      this.shadowRoot.innerHTML = `${this._styles()}<div class="center"><div class="spinner"></div><p>Loading SHS Energy configuration…</p></div>`;
      return;
    }
    if (this._error && !this._data) {
      this.shadowRoot.innerHTML = `${this._styles()}<main class="shell"><header class="topbar"><button type="button" class="icon-button" data-action="back">←</button><div><h1>SHS Energy configuration</h1></div></header><section class="content"><div class="alert error"><strong>Configuration could not be loaded</strong><span>${this._escape(this._error)}</span><button type="button" class="secondary" data-action="retry">Try again</button></div></section></main>`;
      return;
    }
    if (this._data?.requires_entry_selection) {
      this.shadowRoot.innerHTML = `${this._styles()}${this._renderEntrySelection()}`;
      return;
    }
    if (!this._data || !this._draft) {
      if (this._refreshing) this.shadowRoot.innerHTML = `${this._styles()}<main class="shell">${this._refreshBanner()}</main>`;
      return;
    }

    const hideGeneralActions = this._tab !== "energy" && !this._configurationDirty ? "hidden" : "";
    this.shadowRoot.innerHTML = `${this._styles()}
      <main class="shell">
        <header class="topbar">
          <button type="button" class="icon-button" data-action="back" aria-label="Back">←</button>
          <div class="title"><h2>Energy and device settings</h2><p>${this._data.state === "pending" ? "Waiting for Home Assistant to apply changes" : "Settings are applied"}</p></div>
          <div class="toolbar">
            <button type="button" class="secondary" data-action="refresh" ${this._loading || this._refreshing || this._saving || this._savingDeviceKey ? "disabled" : ""}>${this._loading ? "Refreshing…" : "Refresh website choices"}</button>
            <button type="button" class="secondary" data-action="discover" ${this._loading || this._refreshing || this._saving || this._savingDeviceKey ? "disabled" : ""}>Review sources from HA Energy</button>
            <button type="button" class="secondary" data-action="discard" ${hideGeneralActions} ${this._dirty && !this._saving && !this._savingDeviceKey ? "" : "disabled"}>Discard</button>
            <button type="button" class="primary" data-action="save" ${hideGeneralActions} ${this._configurationDirty && !this._refreshing && !this._saving && !this._savingDeviceKey ? "" : "disabled"}>${this._saving ? "Saving…" : "Save changes"}</button>
          </div>
        </header>
        <nav class="tabs" aria-label="Configuration sections">${TABS.map(([id, label]) => { const count = this._attentionForTab(id).length; return `<button type="button" data-action="tab" data-tab="${id}" class="${this._tab === id ? "active" : ""}${count ? " needs-attention" : ""}">${label}${this._attentionBadge(count)}</button>`; }).join("")}</nav>
        <section class="content">
          <div data-refresh-progress>${this._refreshBanner()}</div>
          ${this._error ? `<div class="alert error"><strong>Could not save or refresh</strong><span>${this._escape(this._error)}</span></div>` : ""}
          ${this._notice ? `<div class="alert notice"><span>${this._escape(this._notice)}</span></div>` : ""}
          ${this._tab === "energy" ? this._renderBackends() : ""}${this._renderMeasurementIssues()}${this._renderExecutionReplanning()}${this._renderReplanRecommendations()}${this._renderBody()}
        </section>
        <footer aria-live="polite"><span>${this._dirty ? "Unsaved changes" : "All changes saved"}</span></footer>
        ${this._inspectedEntity ? this._entityInspector() : ""}
        ${this._renderDatalist()}
      </main>`;
    const fields = [...this.shadowRoot.querySelectorAll("input,select")];
    const target = fields.find(el => focusFilter ? el.dataset.filter === focusFilter : focusKey && el.dataset.fieldKey === focusKey && el.dataset.deviceKey === focusDevice);
    if (focusMode !== null) this.shadowRoot.querySelector(`[data-action="schedule-mode"][data-mode="${focusMode}"]`)?.focus();
    if (target) { target.focus(); if (selection !== null && target.type === "text") target.setSelectionRange(selection, selection); }
    if (inspectorOpen) this.shadowRoot.querySelector("dialog")?.showModal();
  }

  _styles() {
    return `<style>
      :host { --primary-text-color:var(--text); --secondary-text-color:var(--muted); --primary-background-color:var(--bg); --secondary-background-color:var(--tint); --card-background-color:var(--surface); --divider-color:var(--line); --primary-color:var(--primary); --error-color:var(--error); --success-color:var(--good); --warning-color:#a96a15; --info-color:var(--primary); --disabled-color:var(--line); --disabled-text-color:var(--muted); --text-primary-color:var(--surface); display:block; min-height:100%; color:var(--primary-text-color); background:var(--primary-background-color); font-family:var(--paper-font-body1_-_font-family, system-ui, sans-serif); }
      * { box-sizing:border-box; }
      button, input, select { font:inherit; }
      button { cursor:pointer; }
      button:disabled { cursor:default; opacity:.48; }
      .shell { min-height:0; margin-bottom:24px; border:1px solid var(--divider-color); border-radius:14px; overflow:clip; }
      button:focus-visible, summary:focus-visible, a:focus-visible { outline:3px solid var(--primary-color); outline-offset:3px; }
      [data-connections-editor]:focus { outline:3px solid var(--primary-color); outline-offset:3px; }
      [data-connections-editor][aria-invalid="true"] { border-color:var(--error-color); }
      .switch input:focus-visible + span { outline:3px solid var(--primary-color); outline-offset:3px; }
      .switch input:disabled + span { opacity:.45; }
      .schedule-device { padding:16px 20px; margin-bottom:12px; }
      .schedule-device h2 { font-size:17px; }
      .schedule-device .choices { margin:6px 0; padding:2px 0; }
      .choice-row { display:grid; grid-template-columns:1fr auto; gap:8px; padding:10px 0; }
      .notice-phones { border:0; margin:0; padding:0; min-width:0; } .notice-phones legend { padding:0; }
      .check-row { display:grid; grid-template-columns:24px 1fr; gap:12px; align-items:start; padding:12px 0; cursor:pointer; }
      .check-row input { width:22px; height:22px; min-height:0; margin:0; padding:0; accent-color:var(--primary-color); }
      .check-row input:focus-visible { outline:3px solid var(--primary-color); outline-offset:3px; }
      .check-row strong, .check-row small { display:block; }
      .check-row small { margin-top:4px; font-size:14px; line-height:1.45; color:var(--secondary-text-color); }
      .choice-row small { grid-column:1/-1; color:var(--secondary-text-color); }
      .choices { border-top:1px solid var(--divider-color); border-bottom:1px solid var(--divider-color); margin:14px 0; padding:8px 0; }
      .filters { display:flex; gap:12px; margin:18px 0; flex-wrap:wrap; }
      .filters > * { flex:1; min-width:150px; }
      .schedule-filters { margin-bottom:18px; }
      .schedule-filters .filters { margin-bottom:10px; }
      .mode-filters { display:flex; gap:8px; flex-wrap:wrap; }
      .compact summary { cursor:pointer; font-weight:600; padding:8px 0; }
      .compact summary span { display:block; font-size:13px; font-weight:400; color:var(--secondary-text-color); margin-top:6px; }
      .source-list { display:grid; gap:8px; margin:15px 0; }
      .source-list small { color:var(--secondary-text-color); }
      .command-detail { overflow-wrap:anywhere; }
      .timeline-scroll { overflow-x:auto; }
      .timeline { min-width:720px; }
      .timeline-row { display:grid; grid-template-columns:160px 1fr; gap:12px; padding:10px 0; align-items:center; }
      .timeline-track { display:flex; height:30px; position:relative; background:var(--secondary-background-color); }
      .slot { flex:1; min-width:2px; padding:0; border:0; border-right:1px solid var(--card-background-color); background:transparent; }
      ${Object.entries(SCHEDULE_ACTIONS).map(([action, { colour }]) => `[data-schedule-action="${action}"] { --schedule-action-colour:${colour}; }`).join("\n")}
      .slot.running { background-color:var(--schedule-action-colour); }
      .slot.advisory { background-image:repeating-linear-gradient(45deg,transparent,transparent 2px,#4a556855 2px,#4a556855 4px); }
      .slot.selected { box-shadow:inset 0 0 0 2px var(--primary-color); z-index:1; }
      .schedule-legend { display:flex; flex-wrap:wrap; gap:8px 16px; margin:12px 0; font-size:13px; }
      .schedule-legend > span { display:inline-flex; align-items:center; gap:6px; }
      .action-swatch { width:12px; height:12px; border-radius:3px; background:var(--schedule-action-colour); border:1px solid var(--divider-color); }
      .now-line { position:absolute; height:100%; width:2px; background:var(--error-color); pointer-events:none; }
      .timeline-times { display:flex; justify-content:space-between; margin-left:172px; color:var(--secondary-text-color); font-size:12px; }
      .status-heading { display:flex; justify-content:space-between; gap:18px; align-items:center; }
      .info { border-color:var(--primary-color) !important; }
      .table-wrap { overflow-x:auto; }
      .muted { color:var(--secondary-text-color); }
      [hidden] { display:none !important; }
      a { color:var(--primary-color); }

      .topbar { min-height:84px; padding:16px 24px; display:flex; align-items:center; gap:16px; position:sticky; top:0; z-index:5; background:var(--app-header-background-color, var(--card-background-color)); color:var(--app-header-text-color, var(--primary-text-color)); border-bottom:1px solid var(--divider-color); }
      .icon-button { width:44px; height:44px; border:0; border-radius:50%; background:transparent; color:inherit; font-size:28px; }
      .icon-button:hover { background:rgba(127,127,127,.14); }
      .title { min-width:220px; flex:1; }
      h1 { font-size:24px; line-height:1.2; margin:0 0 4px; }
      .title p, .topbar p { margin:0; color:var(--secondary-text-color); font-size:14px; }
      .toolbar { display:flex; gap:8px; align-items:center; flex-wrap:wrap; justify-content:flex-end; }
      button.primary, button.secondary, button.text { min-height:40px; padding:0 16px; border-radius:10px; font-weight:600; }
      button.primary { border:1px solid var(--primary-color); color:var(--text-primary-color, white); background:var(--primary-color); }
      button.secondary { border:1px solid var(--divider-color); color:var(--primary-text-color); background:var(--card-background-color); }
      button.text { border:1px solid transparent; color:var(--primary-color); background:transparent; }
      button.danger { color:var(--error-color); }
      button.small { min-height:36px; padding:0 12px; }
      .tabs { display:flex; gap:4px; padding:12px max(24px, calc((100vw - 1280px)/2)); overflow-x:auto; border-bottom:1px solid var(--divider-color); background:var(--primary-background-color); position:sticky; top:84px; z-index:4; }
      .tabs button { white-space:nowrap; border:0; border-radius:10px; padding:11px 16px; color:var(--secondary-text-color); background:transparent; font-weight:600; }
      .tabs button.active { color:var(--primary-text-color); background:var(--secondary-background-color); }
      .tabs button.needs-attention { color:var(--warning-color, #ff9800); }
      .tab-badge { display:inline-flex; align-items:center; justify-content:center; min-width:18px; height:18px; margin-left:7px; padding:0 5px; border-radius:9px; background:var(--warning-color, #ff9800); color:#1c1c1c; font-size:11px; font-weight:700; }
      .attention { display:grid; gap:12px; margin-bottom:18px; }
      .attention-item { min-width:0; overflow-wrap:anywhere; scroll-margin-top:150px; margin:0; border:1px solid var(--warning-color, #ff9800); border-left-width:4px; border-radius:12px; padding:14px 16px; background:var(--card-background-color); }
      .attention-item button { max-width:100%; overflow-wrap:anywhere; }
      .attention-item.info { border-color:var(--divider-color, #ddd); }
      .attention-item.warning > strong { color:var(--warning-color, #ff9800); }
      .attention-item.error { border-color:var(--error-color, #db4437); }
      .attention-top { display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; }
      .attention-item p { margin:6px 0 0; color:var(--secondary-text-color); font-size:13px; }
      .attention-item ul { margin:8px 0 0; padding-left:18px; font-size:13px; }
      .attention-item li { margin:3px 0; }
      .attention-item .fix { flex:none; border:0; border-radius:9px; padding:7px 13px; background:var(--primary-color, #03a9f4); color:var(--text-primary-color, #fff); font-weight:600; font-size:13px; text-decoration:none; cursor:pointer; }
      .attention-item .fix.muted { background:transparent; color:var(--secondary-text-color); font-weight:500; padding:0; }
      .content { width:min(1280px, 100%); margin:0 auto; padding:24px 24px 96px; }
      .card { background:var(--card-background-color); border:1px solid var(--divider-color); border-radius:16px; padding:24px; margin-bottom:20px; box-shadow:var(--ha-card-box-shadow, none); }
      .card h2 { margin:0 0 8px; font-size:20px; }
      .description, .page-intro p, .explanation p { color:var(--secondary-text-color); margin:0 0 22px; line-height:1.55; }
      .page-intro { margin:4px 0 20px; }
      .page-intro h2 { margin:0 0 6px; }
      .summary-card.ready { border-top-color:var(--success-color, #43a047); }
      .summary-card.warning { border-top-color:var(--warning-color, #ff9800); }
      .summary-card.error { border-top-color:var(--error-color, #db4437); }
      .badge { display:inline-flex; align-items:center; padding:4px 9px; border-radius:999px; white-space:nowrap; font-size:12px; font-weight:700; color:var(--secondary-text-color); background:var(--secondary-background-color); }
      .badge.ready, .badge.synchronised, .badge.observations_published { color:var(--success-color, #2e7d32); background:color-mix(in srgb, var(--success-color, #43a047) 14%, transparent); }
      .badge.warning, .badge.not_configured, .badge.device_mappings_required, .badge.outdoor_sources_required, .badge.waiting_for_history { color:var(--warning-color, #ef6c00); background:color-mix(in srgb, var(--warning-color, #ff9800) 14%, transparent); }
      .badge.error, .badge.invalid { color:var(--error-color, #c62828); background:color-mix(in srgb, var(--error-color, #db4437) 12%, transparent); }
      .field-problem { border:2px solid var(--warning-color, #ff9800); border-radius:10px; padding:12px; scroll-margin-top:180px; }
      .field-problems { grid-column:1/-1; color:var(--warning-color, #ff9800); font-size:13px; overflow-wrap:anywhere; }
      .field-problems:empty { display:none; }
      .field-problems p { margin:8px 0 0; }
      .device-field-issues button { border:1px solid var(--warning-color, #ff9800); margin:4px; }
      .field-grid { display:grid; grid-template-columns:repeat(2, minmax(0,1fr)); gap:18px 24px; }
      .field { min-width:0; }
      .field-label { display:flex; justify-content:space-between; gap:8px; align-items:center; min-height:22px; margin-bottom:7px; }
      .field-label label { font-weight:600; }
      .required { color:var(--error-color); font-size:11px; text-transform:uppercase; letter-spacing:.04em; }
      .field-help { margin-top:7px; color:var(--secondary-text-color); font-size:12px; line-height:1.4; }
      input[type=text], input[type=number], input[type=time], select { width:100%; min-height:48px; padding:10px 12px; border:1px solid var(--divider-color); border-radius:10px; color:var(--primary-text-color); background:var(--secondary-background-color); outline:none; }
      /* SHS Silver/Slate, Sky/Nordic Blue, Amber, and Sage/Forest.
         Amber and Forest are darkened for readable text on light surfaces. */
      [data-mode="monitoring"] { color:${this._dark ? "#a2aec0" : "#4a5568"}; }
      [data-mode="planning"] { color:${this._dark ? "#a8cfe8" : "#2c5f8d"}; }
      [data-mode="control_verification"] { color:${this._dark ? "#f6c573" : "#855e20"}; }
      [data-mode="controlling"] { color:${this._dark ? "#9dc4ad" : "#416853"}; }
      option[data-mode] { background:var(--secondary-background-color); }
      option[data-mode]:disabled { color:var(--disabled-text-color); }
      input:focus, select:focus { border-color:var(--primary-color); box-shadow:0 0 0 1px var(--primary-color); }
      .with-unit { display:flex; align-items:center; border:1px solid var(--divider-color); border-radius:10px; background:var(--secondary-background-color); }
      .with-unit:focus-within { border-color:var(--primary-color); box-shadow:0 0 0 1px var(--primary-color); }
      .with-unit input { border:0; box-shadow:none; background:transparent; }
      .with-unit span { padding:0 12px; color:var(--secondary-text-color); white-space:nowrap; }
      .toggle-field { display:grid; grid-template-columns:1fr auto; align-items:center; gap:12px; padding:8px 0; }
      .toggle-field .field-label { margin:0; }
      .toggle-field .field-help { grid-column:1/-1; margin:0; }
      .section-head { display:flex; align-items:center; justify-content:space-between; gap:16px; }
      .section-head h2 { margin:0; }
      .section-switch { flex:0 0 auto; }
      /* A section that is off keeps its heading legible and stops competing
         for attention with the ones that describe equipment this home has. */
      .form-card.section-off h2 { opacity:.7; }
      .form-card.section-off .description { margin-bottom:0; }
      .switch input { position:absolute; opacity:0; }
      .switch span { display:block; width:48px; height:28px; border-radius:20px; background:var(--disabled-color); position:relative; transition:.2s; }
      .switch span:after { content:""; position:absolute; width:22px; height:22px; left:3px; top:3px; border-radius:50%; background:white; box-shadow:0 1px 3px #0005; transition:.2s; }
      .switch input:checked + span { background:var(--primary-color); }
      .switch input:checked + span:after { transform:translateX(20px); }
      .chips { display:flex; flex-wrap:wrap; gap:6px; min-height:8px; margin-bottom:7px; }
      .chip { display:inline-flex; align-items:center; gap:6px; max-width:100%; padding:6px 7px 6px 10px; border-radius:999px; background:var(--secondary-background-color); font-size:12px; overflow-wrap:anywhere; }
      .chip button { border:0; width:20px; height:20px; border-radius:50%; padding:0; color:var(--secondary-text-color); background:transparent; font-size:17px; line-height:1; }
      .add-row { display:flex; gap:8px; }
      .add-row input { flex:1; }
      .device-card { padding:0; overflow:hidden; scroll-margin-top:150px; }
      .device-card summary { list-style:none; padding:18px 22px; display:flex; justify-content:space-between; align-items:center; gap:16px; cursor:pointer; }
      .device-card summary::-webkit-details-marker { display:none; }
      .device-card summary > div:first-child { display:flex; flex-direction:column; min-width:0; }
      .device-card summary small { color:var(--secondary-text-color); overflow:hidden; text-overflow:ellipsis; }
      .device-header-actions { display:flex; flex-wrap:wrap; justify-content:flex-end; align-items:center; gap:4px 12px; }
      .device-inclusion { display:inline-flex; flex:none; align-items:center; gap:8px; min-height:44px; cursor:pointer; }
      .device-inclusion:has(input:disabled) { cursor:default; }
      .device-fieldset { display: contents; }
      .device-body { border-top:1px solid var(--divider-color); padding:22px; }
      .device-body > .choices:first-child { border-top:0; margin-top:0; padding-top:0; }
      .device-save-row { display:flex; flex-wrap:wrap; justify-content:flex-end; align-items:center; gap:12px; margin-top:24px; padding-top:18px; border-top:1px solid var(--divider-color); }
      .device-save-row span { color:var(--secondary-text-color); font-size:13px; }
      .device-save-row button, .room-connections button { min-height:44px; }
      button[data-action="cancel-device"]:enabled, button[data-action="discard"]:enabled { border-color:var(--primary-color); background:var(--secondary-background-color); }
      .inline-warning { padding:11px 13px; margin:10px 0; border-radius:9px; color:var(--warning-color); background:color-mix(in srgb, var(--warning-color) 10%, transparent); }
      .inline-error { display:flex; gap:10px; align-items:center; padding:11px 13px; margin:10px 0; border-radius:9px; color:var(--error-color); background:color-mix(in srgb, var(--error-color) 10%, transparent); }
      .inline-error span { flex:1; }
      table { width:100%; border-collapse:collapse; margin-top:18px; }
      th, td { padding:12px 10px; text-align:left; border-top:1px solid var(--divider-color); }
      th { color:var(--secondary-text-color); font-size:12px; text-transform:uppercase; letter-spacing:.04em; }
      .diagnostics dl { margin:20px 0; }
      .diagnostics dl div { display:grid; grid-template-columns:minmax(180px, 1fr) 2fr; gap:18px; padding:12px 0; border-top:1px solid var(--divider-color); }
      .diagnostics dt { color:var(--secondary-text-color); }
      .diagnostics dd { margin:0; overflow-wrap:anywhere; }
      .alert { width:min(1280px,100%); display:flex; gap:12px; align-items:center; padding:14px 16px; margin:0 0 18px; border:1px solid; border-radius:12px; line-height:1.4; }
      .alert span { flex:1; }
      .alert.error { color:var(--error-color); border-color:color-mix(in srgb, var(--error-color) 45%, transparent); background:color-mix(in srgb, var(--error-color) 10%, transparent); }
      .alert.warning { color:var(--warning-color); border-color:color-mix(in srgb, var(--warning-color) 45%, transparent); background:color-mix(in srgb, var(--warning-color) 10%, transparent); }
      .alert.notice { color:var(--info-color, var(--primary-color)); border-color:color-mix(in srgb, var(--primary-color) 40%, transparent); background:color-mix(in srgb, var(--primary-color) 9%, transparent); }
      .empty { text-align:center; padding:48px 24px; }
      .entry-list { display:flex; flex-direction:column; gap:10px; }
      .entry-list button { display:flex; justify-content:space-between; padding:16px; border:1px solid var(--divider-color); border-radius:10px; background:var(--secondary-background-color); color:var(--primary-text-color); }
      footer { position:static; min-height:48px; padding:10px 24px; display:flex; justify-content:space-between; gap:16px; align-items:center; border-top:1px solid var(--divider-color); background:var(--card-background-color); color:var(--secondary-text-color); font-size:13px; z-index:5; }
      .center { min-height:100vh; display:grid; place-content:center; justify-items:center; color:var(--secondary-text-color); }
      [data-replan] .status-heading { flex-wrap:wrap; }
      .replan-button { display:inline-flex; align-items:center; gap:8px; min-height:44px; }
      .replan-button .spinner, .refresh-progress .spinner { width:16px; height:16px; flex:none; border-width:2px; }
      @media (prefers-reduced-motion: reduce) { .spinner { animation:none !important; } }
      .spinner { width:36px; height:36px; border:3px solid var(--divider-color); border-top-color:var(--primary-color); border-radius:50%; animation:spin .8s linear infinite; }
      @keyframes spin { to { transform:rotate(360deg); } }
      @media (max-width:1000px) { .topbar { flex-wrap:wrap; } .toolbar { width:100%; } .tabs { top:132px; } }
      .workspace-tools { display:flex; flex-wrap:wrap; gap:12px; align-items:center; justify-content:space-between; }
      .settings-workspace { display:grid; grid-template-columns:minmax(10rem,13rem) minmax(0,1fr); min-width:0; border:1px solid var(--divider-color); border-radius:14px; overflow:hidden; margin:12px 0 20px; background:var(--card-background-color); }
      .workspace-list { display:flex; flex-direction:column; gap:4px; padding:12px; border-inline-end:1px solid var(--divider-color); }
      .workspace-list button { text-align:start; display:block; min-height:44px; padding:8px 12px; border:0; background:transparent; white-space:normal; }
      .workspace-list button[aria-current] { background:color-mix(in srgb,var(--primary-color) 15%,var(--card-background-color)); }
      .workspace-list button small { display:block; }
      .workspace-detail { min-width:0; padding:20px; }
      .workspace-heading { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:8px; }
      .workspace-heading h2,.workspace-heading p { margin:0; }
      .workspace-heading p { color:var(--secondary-text-color); }
      .workspace-views { display:flex; flex-wrap:wrap; gap:6px; border-bottom:1px solid var(--divider-color); margin:10px 0 14px; }
      .workspace-views button { min-height:44px; border:0; border-radius:0; background:transparent; }
      .workspace-views button[aria-pressed=true] { border-bottom:2px solid var(--primary-color); }
      .workspace-panel { padding:14px; border:1px solid var(--divider-color); border-radius:10px; margin:10px 0; }
      .workspace-panel h3 { margin:0 0 8px; }
      .workspace-panel p { overflow-wrap:anywhere; }
      .room-connections > summary { cursor:pointer; font-weight:600; padding-block:4px; }
      .doorway-heading { flex-wrap:wrap; align-items:flex-start; margin-top:16px; }
      .doorway-heading p { margin:0; }
      .doorway-list { list-style:none; margin:12px 0; padding:0; }
      .doorway-list li { display:flex; align-items:center; justify-content:space-between; gap:8px; border-top:1px solid var(--divider-color); }
      .doorway-list li span { display:block; }
      .doorway-form { padding:14px; border:1px solid var(--divider-color); border-radius:10px; background:var(--secondary-background-color); }
      .doorway-actions { display:flex; flex-wrap:wrap; gap:8px; margin-top:12px; }
      .workspace-card.card { border:0; padding:0; box-shadow:none; }
      @media (max-width:700px) {
        .settings-workspace { grid-template-columns:minmax(0,1fr); }
        .workspace-list { flex-direction:row; overflow-x:auto; border-inline-end:0; border-bottom:1px solid var(--divider-color); }
        .workspace-list button { flex:none; max-width:15rem; }
        .workspace-detail { padding:14px; }
        .device-card summary { flex-wrap:wrap; gap:4px 12px; }
        .device-header-actions { margin-inline-start:auto; }
      }
      @media (max-width:700px) { .topbar { padding:12px; position:relative; } .tabs { top:0; position:sticky; padding:8px 12px; display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); } .tabs button { white-space:normal; padding:11px 8px; } .content { padding:16px 12px 88px; } .toolbar { display:grid; grid-template-columns:1fr 1fr; } .field-grid { grid-template-columns:1fr; } .card { padding:18px; border-radius:13px; } .device-card { padding:0; } .diagnostics dl div { grid-template-columns:1fr; gap:5px; } }
    </style>`;
  }
}

if (!customElements.get(PANEL_ELEMENT)) {
  customElements.define(PANEL_ELEMENT, ShsEnergyConfigPanel);
}
