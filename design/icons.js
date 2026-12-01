/*
 * 视频号评论助手 — inline SVG icon set (36 outline icons).
 *
 * Grid: 24x24 viewBox, 1.5-2px safe margin. Stroke 1.75, round caps and joins,
 * no fills. Every value below is the INNER markup only; wrap it like this:
 *
 *   <svg class="icon" viewBox="0 0 24 24" width="18" height="18" fill="none"
 *        stroke="currentColor" stroke-width="1.75" stroke-linecap="round"
 *        stroke-linejoin="round" aria-hidden="true">${ICONS[name]}</svg>
 *
 * Colour comes from `currentColor`, so icons follow the text colour of their
 * parent and need no theme-specific variants. Decorative icons keep
 * aria-hidden="true"; an icon-only button carries its own aria-label.
 *
 * This file exports nothing. It only defines the global constant ICONS.
 */
const ICONS = {
  // Navigation
  home: '<path d="M3.5 10.5 12 3.5l8.5 7"/><path d="M5.5 9v10a1.5 1.5 0 0 0 1.5 1.5h10a1.5 1.5 0 0 0 1.5-1.5V9"/><path d="M9.75 20.5v-6h4.5v6"/>',
  inbox: '<path d="M3.5 13.5 6.2 5.9a2 2 0 0 1 1.9-1.4h7.8a2 2 0 0 1 1.9 1.4l2.7 7.6"/><path d="M3.5 13.5v4a2 2 0 0 0 2 2h13a2 2 0 0 0 2-2v-4h-5.25l-1.5 2.5h-3.5l-1.5-2.5H3.5Z"/>',
  message: '<path d="M5.5 4.5h13a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H11L6.5 21v-3.5h-1a2 2 0 0 1-2-2v-9a2 2 0 0 1 2-2Z"/><path d="M8 9.5h8M8 13h5"/>',
  reply: '<path d="M9.5 6 4 11.5 9.5 17"/><path d="M4 11.5h9a7 7 0 0 1 7 7v1"/>',
  send: '<path d="M21 3 10.5 13.5"/><path d="M21 3 14.5 21l-4-7.5L3 9.5 21 3Z"/>',

  // Time and playback
  clock: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7v5l3.5 2"/>',
  pause: '<rect x="6.5" y="5" width="3.5" height="14" rx="1"/><rect x="14" y="5" width="3.5" height="14" rx="1"/>',
  play: '<path d="M7.5 5.2v13.6a1 1 0 0 0 1.5.86l11.3-6.8a1 1 0 0 0 0-1.72L9 4.34a1 1 0 0 0-1.5.86Z"/>',
  refresh: '<path d="M20 11.5A8 8 0 0 0 5.6 7.2L4 9"/><path d="M4 4.5V9h4.5"/><path d="M4 12.5a8 8 0 0 0 14.4 4.3L20 15"/><path d="M20 19.5V15h-4.5"/>',

  // Tools
  search: '<circle cx="11" cy="11" r="6.5"/><path d="m20 20-4.4-4.4"/>',
  settings: '<path d="M10.4 5.08 10.61 2.7h2.78l.21 2.38a7.1 7.1 0 0 1 2.16.9l1.83-1.54 1.97 1.97-1.54 1.83a7.1 7.1 0 0 1 .9 2.16l2.38.21v2.78l-2.38.21a7.1 7.1 0 0 1-.9 2.16l1.54 1.83-1.97 1.97-1.83-1.54a7.1 7.1 0 0 1-2.16.9l-.21 2.38h-2.78l-.21-2.38a7.1 7.1 0 0 1-2.16-.9l-1.83 1.54-1.97-1.97 1.54-1.83a7.1 7.1 0 0 1-.9-2.16l-2.38-.21v-2.78l2.38-.21a7.1 7.1 0 0 1 .9-2.16L4.44 6.41l1.97-1.97 1.83 1.54a7.1 7.1 0 0 1 2.16-.9Z"/><circle cx="12" cy="12" r="2.75"/>',
  sliders: '<path d="M4 8h9M18 8h2M4 16h2M11 16h9"/><circle cx="15.5" cy="8" r="2.5"/><circle cx="8.5" cy="16" r="2.5"/>',
  sparkles: '<path d="M10 5.5c.6 4 2 5.9 6.5 7.5-4.5 1.6-5.9 3.5-6.5 7.5-.6-4-2-5.9-6.5-7.5 4.5-1.6 5.9-3.5 6.5-7.5Z"/><path d="M18.5 3v5M16 5.5h5"/>',

  // People and media
  user: '<circle cx="12" cy="8" r="4"/><path d="M4.5 20.5a7.5 7.5 0 0 1 15 0"/>',
  users: '<circle cx="9" cy="8.5" r="3.5"/><path d="M2.5 20a6.5 6.5 0 0 1 13 0"/><path d="M15.5 5.3a3.5 3.5 0 0 1 0 6.4"/><path d="M18 14.2a6.5 6.5 0 0 1 3.5 5.8"/>',
  video: '<rect x="3" y="6" width="12.5" height="12" rx="2.5"/><path d="m15.5 10.5 5-3v9l-5-3"/>',

  // Data
  chart: '<path d="M4 4v14.5A1.5 1.5 0 0 0 5.5 20H20"/><path d="m7.5 15 3.5-4.5 3 2.5 5-6.5"/>',
  'bar-chart': '<path d="M3.5 20.5h17"/><rect x="5" y="11" width="3.5" height="6.5" rx="1"/><rect x="10.25" y="4" width="3.5" height="13.5" rx="1"/><rect x="15.5" y="8" width="3.5" height="9.5" rx="1"/>',
  'trending-up': '<path d="m3 17 6-6 4 4 8-8"/><path d="M15 7h6v6"/>',
  'trending-down': '<path d="m3 7 6 6 4-4 8 8"/><path d="M15 17h6v-6"/>',

  // Status and feedback
  bell: '<path d="M6 16.5V11a6 6 0 0 1 12 0v5.5l1.5 2h-15l1.5-2Z"/><path d="M10 21a2.2 2.2 0 0 0 4 0"/>',
  link: '<path d="M10 7.5H7.5a4.5 4.5 0 0 0 0 9H10"/><path d="M14 7.5h2.5a4.5 4.5 0 0 1 0 9H14"/><path d="M8.5 12h7"/>',
  shield: '<path d="M12 3 4.5 6v5.5c0 4.6 3.1 8 7.5 9.5 4.4-1.5 7.5-4.9 7.5-9.5V6L12 3Z"/><path d="m9 12 2.2 2.2L15 10"/>',
  alert: '<path d="M10.3 4.5 2.9 17.5a2 2 0 0 0 1.7 3h14.8a2 2 0 0 0 1.7-3L13.7 4.5a2 2 0 0 0-3.4 0Z"/><path d="M12 9.5V14"/><path d="M12 17h.01"/>',
  check: '<path d="m4.5 12.5 5 5 10-11"/>',
  x: '<path d="m6 6 12 12M18 6 6 18"/>',

  // Actions
  plus: '<path d="M12 5v14M5 12h14"/>',
  trash: '<path d="M4 6.5h16"/><path d="M9 6.5V5a1.5 1.5 0 0 1 1.5-1.5h3A1.5 1.5 0 0 1 15 5v1.5"/><path d="m6 6.5.8 12.1a2 2 0 0 0 2 1.9h6.4a2 2 0 0 0 2-1.9L18 6.5"/><path d="M10 11v5M14 11v5"/>',
  edit: '<path d="m4 20 1-4.5L16.5 4A2.48 2.48 0 0 1 20 7.5L8.5 19 4 20Z"/><path d="m14.5 6 3.5 3.5"/>',
  download: '<path d="M12 4v11"/><path d="m7.5 10.5 4.5 4.5 4.5-4.5"/><path d="M4.5 19.5h15"/>',
  phone: '<rect x="6.5" y="2.5" width="11" height="19" rx="2.5"/><path d="M10.5 18h3"/>',
  tag: '<path d="M3.5 5.5v5.7a2 2 0 0 0 .6 1.4l7.8 7.8a2 2 0 0 0 2.8 0l5.7-5.7a2 2 0 0 0 0-2.8l-7.8-7.8a2 2 0 0 0-1.4-.6H5.5a2 2 0 0 0-2 2Z"/><circle cx="8" cy="8" r="1.25"/>',
  filter: '<path d="M3.5 5h17L14 13v5.5l-4 2V13L3.5 5Z"/>',

  // Theme and session
  moon: '<path d="M20 14.5A8.5 8.5 0 1 1 9.5 4 8 8 0 0 0 20 14.5Z"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M5.3 18.7l1.4-1.4M17.3 6.7l1.4-1.4"/>',
  'log-out': '<path d="M9.5 20.5h-3a2 2 0 0 1-2-2v-13a2 2 0 0 1 2-2h3"/><path d="M10 12h10.5"/><path d="m16.5 8 4 4-4 4"/>'
};
