/* AutoTradeBot dashboard - plain ES modules, no build step.
   Whatever you change here (filters, strategies, scan settings, routing,
   Autopilot) is saved on the server, applied to the bot straight away and
   pushed to every open tab. */
import { refreshState } from "./state.js";
import { initUi } from "./ui.js";
import { initTooltips } from "./tooltips.js";
import { initTopbar } from "./topbar.js";
import { initQuit } from "./quit.js";
import { initAutopilot } from "./autopilot.js";
import { initFilters } from "./filters.js";
import { initScan } from "./scan.js";
import { initPlays } from "./plays.js";
import { initBlotter, loadOpen } from "./blotter.js";
import { initStrategies, loadStrategies } from "./strategies.js";
import { loadOrders } from "./orders.js";
import { initNotes } from "./notes.js";
import { initSettings } from "./settings.js";
import { initReports } from "./reports.js";
import { initResults } from "./results.js";
import { initSignals } from "./signals.js";
import { connect, initTicks } from "./events.js";

[initUi, initTooltips, initTicks, initTopbar, initQuit, initAutopilot, initFilters, initScan, initPlays,
  initBlotter, initStrategies, initSettings, initNotes, initReports, initResults, initSignals].forEach(init => init());
// the drawers' forms are saved by their buttons: Enter in a field mustn't reload the page and lose
// what was typed. Here rather than inline onsubmit, which the Content-Security-Policy blocks
document.addEventListener("submit", e => e.preventDefault());

refreshState();
loadStrategies().catch(() => { /* names fall back to their keys */ });
loadOpen();
loadOrders();
connect();                       // the socket sends the plays as it opens
setInterval(refreshState, 15000);
