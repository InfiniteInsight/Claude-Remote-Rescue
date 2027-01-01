/**
 * @license
 * Copyright 2025 Qwen Team
 * SPDX-License-Identifier: Apache-2.0
 * Modified for Claude-Remote-Rescue (crr), 2026.
 */

/**
 * Shorten a child-process failure for the tray's single status line.
 *
 * Node prefixes these with `Command failed: <full argv>` and repeats the argv
 * inside stderr, which would push the actual reason off the menu.
 *
 * NUL characters are dropped first: a UTF-16LE message from wsl.exe that was
 * read as UTF-8 is NUL-laced, and its last "line" would otherwise be a NUL.
 */
export function summarizeError(raw: string): string {
  const text = raw.replaceAll('\u0000', '');
  const lines = text
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter((l) => l.length > 0);
  const last = lines[lines.length - 1] ?? text.trim();
  return last.length > 90 ? `${last.slice(0, 89)}…` : last;
}

/** The longest message `fullError` returns; past this it is cut with an ellipsis. */
export const FULL_ERROR_MAX = 1000;

/**
 * crr's whole message, for places with room to show it (the Settings tab).
 * A refusal there is a sentence or two saying what to run instead, and the
 * status line's one short line would cut the instruction off. Every non-blank
 * line is kept, trimmed; NULs are dropped as in `summarizeError`.
 */
export function fullError(raw: string): string {
  const text = raw
    .replaceAll('\u0000', '')
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter((l) => l.length > 0)
    .join('\n');
  return text.length > FULL_ERROR_MAX ? `${text.slice(0, FULL_ERROR_MAX - 1)}…` : text;
}
