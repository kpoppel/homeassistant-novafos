const terminal = new Set(["done", "error", "expired", "cancelled"]);
const defaultMessages = {
  starting: "Open and unlock the MitID app.",
  qr: "Scan this QR code in the MitID app, then approve.",
  otp: "Enter this one-time code in the MitID app, then approve.",
  verified: "Approve the request in the MitID app if prompted.",
  syncing: "MitID approved. Syncing data…",
  done: "Data updated.",
  error: "Sign-in or sync failed. Try again.",
  sync_error: "MitID approved, but data could not be updated. Try syncing again.",
  user_not_found: "MitID could not find that user ID. Check it and try again.",
  portal_setup_required: "Complete registration, terms, or identity selection on the utility website, then try again.",
  expired: "This session has expired. Start a new MitID sign-in.",
  cancelling: "Cancelling MitID sign-in. Wait before trying again.",
  cancelled: "MitID sign-in cancelled.",
  reconnecting: "Could not check the MitID status. Retrying…",
  list_error: "Could not load entries.",
  unavailable: "Unavailable",
  fixed_unavailable: "The configured entry is unavailable or not enabled for MitID.",
  none_available: "Enable MitID in the integration settings first.",
  editor_unavailable: "Configured entry unavailable",
};

class MitIDCard extends HTMLElement {
  setConfig(config) {
    this.configEntryId = typeof config.config_entry_id === "string"
      ? config.config_entry_id.trim()
      : "";
    this.titleText = typeof config.title === "string" && config.title.trim()
      ? config.title.trim()
      : this.ui.title;
    if (this.card) {
      this.card.header = this.titleText;
      if (this.entriesLoaded && !this.session && !this.starting) this.updateEntry();
    }
  }

  getCardSize() {
    return 4;
  }

  set hass(hass) {
    this._hass = hass;
    this.initialize();
  }

  connectedCallback() {
    this.initialize();
  }

  disconnectedCallback() {
    clearTimeout(this.pollTimer);
    clearInterval(this.frameTimer);
    this.pollTimer = this.frameTimer = undefined;
    if (this.session && this.status) this.renderChallenge({ status: "starting" });
  }

  call(action, fields = {}) {
    return this._hass.callWS({ type: this.ui.command, action, ...fields });
  }

  initialize() {
    if (!this.isConnected || !this._hass) return;
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" }).innerHTML = `
        <style>
          main { padding: 16px; }
          form { display: grid; gap: 1rem; }
          label { display: grid; gap: .25rem; }
          input, select, button { font: inherit; padding: .5rem; }
          img { width: min(16rem,100%); }
          output { display: block; font-size: 2rem; letter-spacing: .2em; }
          [hidden] { display: none !important; }
          input, select, button {
            box-sizing: border-box;
            min-height: 42px;
            min-width: 0;
            border: 1px solid var(--divider-color, #ccc);
            border-radius: 8px;
            color: var(--primary-text-color);
            background: var(--card-background-color, #fff);
          }
          button[type="submit"] {
            background: var(--primary-color, #03a9f4);
            color: var(--text-primary-color, #fff);
            font-weight: 600;
            border-color: transparent;
          }
          button:disabled { opacity: .55; }
          .selected-entry { margin: 0 0 8px; color: var(--secondary-text-color); }
          [role="status"] {
            margin: 12px 0 0;
            padding: 10px 12px;
            border-radius: 8px;
            background: var(--secondary-background-color, #eee);
            background: color-mix(in srgb, var(--status-color) 12%, transparent);
            --status-color: var(--primary-color, #03a9f4);
          }
          [role="status"]:empty { margin: 0; padding: 0; }
          [data-state="done"] { --status-color: var(--success-color, #388e3c); }
          [data-state="error"] { --status-color: var(--error-color, #db4437); }
          [data-state="expired"] { --status-color: var(--warning-color, #ed6c02); }
          img {
            display: block;
            margin: 12px auto;
            background: #fff;
            border-radius: 8px;
          }
          output { text-align: center; padding: 12px 0; }
          button[type="button"] { margin-top: 12px; }
        </style>
        <ha-card><main>
          <p class="selected-entry" hidden></p>
          <form>
            <label class="entry-picker"><span></span><select required></select></label>
            <label>MitID user ID <input required autocomplete="off" maxlength="128"></label>
            <button type="submit" disabled>Sync with MitID</button>
          </form>
          <p role="status"></p>
          <img hidden alt="MitID QR code">
          <output hidden></output>
          <button type="button" hidden>Cancel</button>
        </main></ha-card>`;
      const get = (selector) => this.shadowRoot.querySelector(selector);
      get(".entry-picker span").textContent = this.ui.entryLabel;
      this.card = get("ha-card");
      this.card.header = this.titleText;
      this.form = get("form");
      this.select = get("select");
      this.username = get("input");
      this.submit = get("button[type=submit]");
      this.entry = get(".selected-entry");
      this.entryPicker = get(".entry-picker");
      this.status = get("[role=status]");
      this.qr = get("img");
      this.code = get("output");
      this.cancel = get("button[type=button]");
      const isAdmin = this._hass.user?.is_admin !== false;
      this.form.hidden = !isAdmin;
      this.form.addEventListener("submit", (event) => {
        event.preventDefault();
        void this.start();
      });
      this.cancel.addEventListener("click", () => void this.cancelSession());
      if (!isAdmin) this.showStatus("Only Home Assistant administrators can sync with MitID.");
      else void this.list();
    }
    if (this.session && !this.pollTimer && !this.polling) this.schedulePoll(0);
  }

  async list() {
    try {
      const entries = await this.call("list");
      for (const [id, title] of Object.entries(entries)) {
        this.select.add(new Option(title, id));
      }
      this.entriesLoaded = true;
      this.updateEntry();
    } catch {
      this.showStatus(this.ui.messages.list_error, "error");
    }
  }

  updateEntry() {
    const fixed = this.configEntryId;
    this.entryPicker.hidden = Boolean(fixed);
    this.select.disabled = Boolean(fixed);
    if (fixed) this.select.value = fixed;
    else if (this.select.selectedIndex < 0 && this.select.options.length) {
      this.select.selectedIndex = 0;
    }
    const option = this.select.selectedOptions[0];
    this.submit.disabled = !option;
    this.entry.hidden = !fixed;
    const { entryLabel, messages } = this.ui;
    if (fixed) this.entry.textContent = `${entryLabel}: ${option?.text ?? messages.unavailable}`;
    if (this.entriesLoaded && !option) {
      this.showStatus(fixed ? messages.fixed_unavailable : messages.none_available);
    }
  }

  async start() {
    if (this.starting || this.session || this.submit.disabled) return;
    const entryId = this.select.value;
    const username = this.username.value;
    this.starting = true;
    this.activeStatus = "starting";
    this.entry.textContent = `${this.ui.entryLabel}: ${this.select.selectedOptions[0].text}`;
    this.entry.hidden = false;
    this.form.hidden = true;
    this.renderChallenge({ status: "starting" });
    try {
      this.session = await this.call("start", {
        entry_id: entryId,
        username,
      });
      this.username.value = "";
      this.renderChallenge({ status: "starting" });
      this.initialize();
    } catch (error) {
      this.showStatus(error?.message || "Could not start MitID.", "error");
      this.resetForm();
    } finally {
      this.starting = false;
    }
  }

  resetForm() {
    this.form.hidden = false;
    this.updateEntry();
  }

  async cancelSession() {
    this.cancelPending = this.cancel.disabled = true;
    try {
      await this.call("cancel", { session: this.session });
    } catch {
      this.showStatus("Could not cancel the MitID session.", "error");
    } finally {
      this.cancelPending = this.cancel.disabled = false;
    }
  }

  schedulePoll(delay = 1000) {
    this.pollTimer = setTimeout(() => void this.poll(), delay);
  }

  async poll() {
    this.pollTimer = undefined;
    this.polling = true;
    try {
      const challenge = await this.call("status", { session: this.session });
      if (!this.isConnected) return;
      this.renderChallenge(challenge);
      if (terminal.has(challenge.status)) {
        this.session = null;
        this.resetForm();
      }
    } catch {
      if (this.isConnected) {
        this.renderChallenge({ status: "reconnecting" });
      }
    } finally {
      this.polling = false;
      if (this.session && this.isConnected) this.schedulePoll();
    }
  }

  showStatus(message, state = "") {
    this.status.textContent = message;
    this.status.dataset.state = state;
  }

  renderChallenge({ status, reason, frames = [], code = "" }) {
    const { messages } = this.ui;
    const errors = {
      sync_failed: messages.sync_error,
      user_not_found: messages.user_not_found,
      portal_setup_required: messages.portal_setup_required,
    };
    if (status !== "reconnecting") this.activeStatus = status;
    this.showStatus(status === "error" ? (errors[reason] ?? messages.error) : messages[status], status);
    this.cancel.hidden = !this.session || terminal.has(status)
      || ["cancelling", "syncing"].includes(this.activeStatus);
    this.cancel.disabled = this.cancelPending ?? false;
    this.code.hidden = status !== "otp";
    this.code.textContent = status === "otp" ? code : "";
    this.qr.hidden = status !== "qr" || frames.length !== 2;
    if (this.qr.hidden) {
      clearInterval(this.frameTimer);
      this.frameTimer = undefined;
      this.qr.removeAttribute("src");
      this.frames = [];
    } else if (!this.frameTimer || frames.some((frame, index) => frame !== this.frames[index])) {
      clearInterval(this.frameTimer);
      this.frames = frames;
      let index = 0;
      const flip = () => {
        this.qr.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(frames[index])}`;
        index = 1 - index;
      };
      flip();
      this.frameTimer = setInterval(flip, 1000);
    }
  }
}

class MitIDCardEditor extends HTMLElement {
  set hass(hass) {
    if (!this.entriesRequest && hass.user?.is_admin) {
      this.entriesRequest = hass.callWS({ type: this.ui.command, action: "list" })
        .then((entries) => {
          this.entries = entries;
          this.renderEntryOptions();
        })
        .catch(() => {
          this.entryError = this.ui.messages.list_error;
          this.renderEntryOptions();
        });
    }
  }

  setConfig(config) {
    this.config = config;
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" }).innerHTML = `
        <style>
          label { display: grid; gap: 4px; margin: 12px 0; }
          input, select { font: inherit; padding: 8px; }
        </style>
        <label>Title <input type="text"></label>
        <label><span></span><select disabled></select></label>`;
      this.shadowRoot.querySelector("span").textContent = this.ui.entryLabel;
      this.titleInput = this.shadowRoot.querySelector("input");
      this.select = this.shadowRoot.querySelector("select");
      this.titleInput.addEventListener("change", () => this.change("title", this.titleInput.value));
      this.select.addEventListener("change", () => this.change("config_entry_id", this.select.value));
    }
    this.titleInput.value = config.title || "";
    this.renderEntryOptions();
  }

  renderEntryOptions() {
    if (!this.select) return;
    const fixed = this.config.config_entry_id || "";
    this.select.replaceChildren(new Option(this.entryError || "Choose when syncing", ""));
    for (const [id, title] of Object.entries(this.entries || {})) {
      this.select.add(new Option(title, id));
    }
    if (fixed && !Object.hasOwn(this.entries || {}, fixed)) {
      this.select.add(new Option(this.ui.messages.editor_unavailable, fixed));
    }
    this.select.value = fixed;
    this.select.disabled = !this.entries;
  }

  change(key, value) {
    const config = { ...this.config };
    if (value) config[key] = value;
    else delete config[key];
    this.config = config;
    this.dispatchEvent(new CustomEvent("config-changed", {
      detail: { config }, bubbles: true, composed: true,
    }));
  }
}

export function registerMitIDCard({
  domain, name, description, title = `${name} · Sync with MitID`,
  entryLabel = "Entry", messages = {},
}) {
  const cardTag = `${domain}-mitid-card`;
  const editorTag = `${cardTag}-editor`;
  const ui = { command: `${domain}/mitid`, title, entryLabel, messages: { ...defaultMessages, ...messages } };
  if (customElements.get(cardTag)) return;
  customElements.define(editorTag, class extends MitIDCardEditor {
    get ui() { return ui; }
  });
  customElements.define(cardTag, class extends MitIDCard {
    static getConfigElement() { return document.createElement(editorTag); }
    get ui() { return ui; }
  });
  window.customCards = window.customCards || [];
  window.customCards.push({ type: cardTag, name, description });
}
