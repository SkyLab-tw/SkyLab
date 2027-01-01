// Text helpers for the scene files. Keep this file free of website dependencies:
// backend tests load the scenes without installing playwright-core, so a scene must not import run.mjs.

// Escapes every RegExp metacharacter, for locators that match literal text from the start or as a whole.
export const escapeRegExp = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
