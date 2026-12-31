// Shared application state, saved preferences and a tiny event bus.

export const S = {
  user: null,
  config: null,
  instruments: [],
  inst: {},              // sym -> instrument
  und: 'NIFTY',          // selected instrument
  pf: { IN: null, GL: null },   // portfolio state per desk (server is the source of truth)
  chains: {},            // `${sym}|${expiry}` -> chain payload
  expiries: {},          // sym -> latest live expiry list
  spot: {}, perp: {}, perpVenue: {}, prev: {}, spotTime: {},
  active: {},            // sym -> selected expiry code
  chainErr: {},          // sym -> { msg, at }
  lastOk: {},            // sym -> server time of the last successful chain poll
  rollNotice: null,      // { u, from, fromLabel, to, toLabel, tz }
  basket: [],            // option legs being built
  view: 'terminal',
  viewDesk: null,        // desk shown in Portfolio / Analytics / Journal
  health: null,
  costs: null,           // charge rates from the server
  features: {},          // optional features the server has switched on
  replay: null,          // the practice session, while the Time Machine is on (replay.js)
  era: 0,                // goes up when it is entered or left: answers asked for before then are dropped
};

const KEYS = {
  theme: 'paperdesk.theme', motion: 'paperdesk.motion', motionNote: 'paperdesk.motionNote', und: 'paperdesk.und', greeks: 'paperdesk.greeks', chart: 'paperdesk.chart',
  sound: 'paperdesk.sound', nside: 'paperdesk.nside', recent: 'paperdesk.recent', lev: 'paperdesk.lev',
  chainOi: 'paperdesk.chainOi', chainPanel: 'paperdesk.chainPanel', oiShow: 'paperdesk.oiShow',
  costsNote: 'paperdesk.costsNote', watch: 'paperdesk.watch', presetSide: 'paperdesk.presetSide', lastIN: 'paperdesk.lastIN', lastGL: 'paperdesk.lastGL',
  thisOnly: 'paperdesk.thisonly', legacy: 'paperdesk.legacyImported',
};
export function getPref(k, d = null) {
  try { const v = localStorage.getItem(KEYS[k] || k); return v == null ? d : v; } catch { return d; }
}
export function setPref(k, v) {
  try { localStorage.setItem(KEYS[k] || k, String(v)); } catch { /* storage unavailable */ }
}

export const deskOf = sym => (S.inst[sym] ? S.inst[sym].desk : 'IN');
export const curDesk = () => deskOf(S.und);

const subs = {};
export const on = (evt, fn) => { (subs[evt] ||= []).push(fn); };
export const emit = (evt, data) => { (subs[evt] || []).forEach(fn => { try { fn(data); } catch (e) { console.error(e); } }); };
