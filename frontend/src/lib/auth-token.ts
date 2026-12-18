/**
 * Tracks the last-known authenticated user id so per-user client caches (such as
 * the resolved workspace) cannot leak across sign-out or account switches.
 */
let currentUserId: string | null = null;

/** Read the last-known authenticated user id. */
export function getCurrentUserId(): string | null {
  return currentUserId;
}

/** Update the tracked authenticated user id. Pass `null` on sign-out. */
export function setCurrentUserId(userId: string | null) {
  currentUserId = userId;
}
