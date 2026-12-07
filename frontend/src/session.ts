const TOKEN_KEY = 'ryland-auth-token'

export const SUBMISSION_DRAFT_PREFIX = 'ryland-submission-draft:'

export function clearSubmissionDrafts(): void {
  try {
    const stale: string[] = []
    for (let index = 0; index < localStorage.length; index += 1) {
      const key = localStorage.key(index)
      if (key?.startsWith(SUBMISSION_DRAFT_PREFIX)) {
        stale.push(key)
      }
    }
    for (const key of stale) {
      localStorage.removeItem(key)
    }
  } catch {
    // localStorage may be unavailable
  }
}

export function getAuthToken(): string | null {
  try {
    const value = localStorage.getItem(TOKEN_KEY)
    return value && value.trim() ? value : null
  } catch {
    return null
  }
}

export function setAuthToken(token: string | null): void {
  try {
    if (token) {
      localStorage.setItem(TOKEN_KEY, token)
    } else {
      localStorage.removeItem(TOKEN_KEY)
    }
  } catch {
    // localStorage may be unavailable
  }
}
