import { registerMitIDUI } from "./mitid-ui.js";

registerMitIDUI({
  domain: "novafos",
  name: "Novafos MitID",
  title: "Novafos · Sync with MitID",
  description: "Approve with MitID and import Novafos consumption data from your dashboard.",
  entryLabel: "Meter",
  messages: {
    syncing: "MitID approved. Importing consumption data…",
    done: "Consumption data updated.",
    error: "Sign-in or sync failed. Try again, or sign in on the utility website and use a manual token.",
    sync_error: "MitID approved, but consumption data could not be updated. Try syncing again.",
    setup_done: "MitID approved. Return to the Novafos setup dialog and select Submit.",
    panel_idle: "Use the Novafos MitID dashboard card to sync, or open this approval panel from integration setup.",
    list_error: "Could not load Novafos meters.",
    fixed_unavailable: "The configured meter is unavailable or not enabled for MitID.",
    none_available: "Enable MitID in the Novafos integration settings first.",
    editor_unavailable: "Configured meter unavailable",
  },
});
