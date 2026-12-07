import {
  useEffect,
  useId,
  useRef,
  useState,
  type CSSProperties,
  type FormEvent,
} from 'react'
import {
  ApiError,
  createSubmission,
  fetchAssignment,
  fetchSubmissions,
  type CalendarAssignment,
  type Submission,
} from '../api'
import { SUBMISSION_DRAFT_PREFIX } from '../session'
import './AssignmentPage.css'

type AssignmentPageProps = {
  assignmentId: string
  onBack: () => void
}

type LoadState =
  | { status: 'loading' }
  | { status: 'error'; message: string }
  | { status: 'ready'; assignment: CalendarAssignment }

function formatDueDate(iso: string): string {
  const due = new Date(iso)
  if (Number.isNaN(due.getTime())) {
    return iso
  }
  return due.toLocaleString(undefined, {
    weekday: 'short',
    month: 'short',
    day: 'numeric',
    year: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  })
}

function draftStorageKey(assignmentId: string): string {
  return `${SUBMISSION_DRAFT_PREFIX}${assignmentId}`
}

function readSubmissionDraft(assignmentId: string): string {
  try {
    return localStorage.getItem(draftStorageKey(assignmentId)) ?? ''
  } catch {
    return ''
  }
}

function writeSubmissionDraft(assignmentId: string, text: string): void {
  try {
    if (text) {
      localStorage.setItem(draftStorageKey(assignmentId), text)
    } else {
      localStorage.removeItem(draftStorageKey(assignmentId))
    }
  } catch {
    // localStorage may be unavailable
  }
}

function isSubmissionLate(submittedAt: string, dueAt: string): boolean {
  const submitted = new Date(submittedAt).getTime()
  const due = new Date(dueAt).getTime()
  if (Number.isNaN(submitted) || Number.isNaN(due)) {
    return false
  }
  return submitted > due
}

function earlierLabel(count: number): string {
  return count === 1
    ? '1 earlier submission'
    : `${count} earlier submissions`
}

function errorText(error: unknown, fallback: string): string {
  if (error instanceof ApiError) {
    return error.detail
  }
  if (error instanceof Error) {
    return error.message
  }
  return fallback
}

export function AssignmentPage({ assignmentId, onBack }: AssignmentPageProps) {
  const [state, setState] = useState<LoadState>({ status: 'loading' })
  const [retryToken, setRetryToken] = useState(0)
  const [submissions, setSubmissions] = useState<Submission[] | null>(null)
  const [submissionsError, setSubmissionsError] = useState<string | null>(null)
  const [draft, setDraft] = useState(() => readSubmissionDraft(assignmentId))
  const [submitting, setSubmitting] = useState(false)
  const [submitError, setSubmitError] = useState<string | null>(null)
  const [notice, setNotice] = useState('')
  const titleRef = useRef<HTMLHeadingElement>(null)
  const latestRef = useRef<HTMLDivElement>(null)
  const responseRef = useRef<HTMLTextAreaElement>(null)
  const focusLatest = useRef(false)
  const announceTimer = useRef<number | null>(null)
  const submissionId = useId()
  const submissionHeadingId = `${submissionId}-heading`

  useEffect(() => {
    return () => {
      if (announceTimer.current !== null) {
        window.clearTimeout(announceTimer.current)
      }
    }
  }, [])

  function announce(message: string) {
    if (announceTimer.current !== null) {
      window.clearTimeout(announceTimer.current)
    }
    // Clear first so a repeated "Submission saved" is announced again.
    setNotice('')
    announceTimer.current = window.setTimeout(() => {
      setNotice(message)
      announceTimer.current = null
    }, 0)
  }

  useEffect(() => {
    let cancelled = false

    fetchAssignment(assignmentId)
      .then((assignment) => {
        if (cancelled) {
          return
        }
        setState({ status: 'ready', assignment })
        if (assignment.type !== 'text') {
          return
        }
        fetchSubmissions(assignmentId)
          .then((rows) => {
            if (!cancelled) {
              setSubmissions(rows)
            }
          })
          .catch((error: unknown) => {
            if (!cancelled) {
              setSubmissionsError(
                errorText(error, 'Failed to load submissions'),
              )
            }
          })
      })
      .catch((error: unknown) => {
        if (!cancelled) {
          setState({
            status: 'error',
            message: errorText(error, 'Failed to load assignment'),
          })
        }
      })

    return () => {
      cancelled = true
    }
  }, [assignmentId, retryToken])

  useEffect(() => {
    if (!focusLatest.current || latestRef.current === null) {
      return
    }
    latestRef.current.focus()
    focusLatest.current = false
  }, [submissions])

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const text = draft.trim()
    if (!text || submitting) {
      return
    }
    setSubmitting(true)
    setSubmitError(null)
    try {
      const created = await createSubmission(assignmentId, text)
      setDraft('')
      writeSubmissionDraft(assignmentId, '')
      try {
        const rows = await fetchSubmissions(assignmentId)
        if (rows.some((row) => row.id === created.id)) {
          setSubmissions(rows)
        } else {
          setSubmissions([created, ...rows])
        }
        setSubmissionsError(null)
      } catch (error: unknown) {
        setSubmissions((current) => [
          created,
          ...(current ?? []).filter((row) => row.id !== created.id),
        ])
        setSubmissionsError(errorText(error, 'Failed to load submissions'))
      }
      focusLatest.current = true
      announce('Submission saved')
    } catch (error: unknown) {
      const message = errorText(error, 'Failed to submit')
      setSubmitError(message)
      announce(message)
      responseRef.current?.focus()
    } finally {
      setSubmitting(false)
    }
  }

  useEffect(() => {
    if (state.status === 'ready') {
      titleRef.current?.focus()
    }
  }, [state])

  return (
    <div className="assignment-page">
      <button type="button" className="assignment-page__back" onClick={onBack}>
        Back
      </button>

      {state.status === 'loading' && (
        <p className="assignment-page__status" role="status">
          Loading assignment…
        </p>
      )}

      {state.status === 'error' && (
        <div className="assignment-page__error" role="alert">
          <p className="assignment-page__status assignment-page__status--error">
            {state.message}
          </p>
          <button
            type="button"
            className="assignment-page__retry"
            onClick={() => {
              setState({ status: 'loading' })
              setSubmissions(null)
              setSubmissionsError(null)
              setSubmitError(null)
              setNotice('')
              setRetryToken((token) => token + 1)
            }}
          >
            Retry
          </button>
        </div>
      )}

      {state.status === 'ready' && (
        <article
          className="assignment-page__body"
          style={
            {
              '--assignment-course-color': state.assignment.course_color,
            } as CSSProperties
          }
        >
          <p className="assignment-page__course">
            <span
              className="assignment-page__course-swatch"
              aria-hidden="true"
            />
            <span className="assignment-page__course-name">
              {state.assignment.course_name}
            </span>
          </p>
          <h1
            ref={titleRef}
            className="assignment-page__title"
            tabIndex={-1}
          >
            {state.assignment.name}
          </h1>
          <p className="assignment-page__meta">
            <span className="assignment-page__type">
              {state.assignment.type === 'quiz' ? 'Quiz' : 'Assignment'}
            </span>
            <span aria-hidden="true"> · </span>
            <span>
              Due {formatDueDate(state.assignment.due_date)}
            </span>
          </p>
          <div className="assignment-page__description">
            <h2 className="assignment-page__description-label">
              Instructions
            </h2>
            <p className="assignment-page__description-text">
              {state.assignment.description}
            </p>
          </div>
          {(state.assignment.resources?.length ?? 0) > 0 && (
            <div className="assignment-page__resources">
              <h2 className="assignment-page__description-label">Resources</h2>
              <ul className="assignment-page__resource-list">
                {state.assignment.resources?.map((resource) => (
                  <li key={resource.id} className="assignment-page__resource">
                    <a
                      className="assignment-page__resource-link"
                      href={resource.url}
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      {resource.title}
                    </a>
                    <span className="assignment-page__resource-type">
                      {resource.type}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          )}
          {state.assignment.type === 'text' && (
            <section className="assignment-page__submission">
              <h2
                id={submissionHeadingId}
                className="assignment-page__description-label"
              >
                Your submission
              </h2>
              <p className="visually-hidden" role="status" aria-live="polite">
                {notice}
              </p>
              <form
                className="assignment-page__submission-form"
                onSubmit={handleSubmit}
              >
                <textarea
                  ref={responseRef}
                  id={`${submissionId}-text`}
                  className="assignment-page__textarea"
                  value={draft}
                  onChange={(event) => {
                    const next = event.target.value
                    setDraft(next)
                    writeSubmissionDraft(assignmentId, next)
                  }}
                  maxLength={20000}
                  rows={6}
                  aria-labelledby={submissionHeadingId}
                />
                <button
                  type="submit"
                  className="assignment-page__submit"
                  disabled={submitting || draft.trim() === ''}
                >
                  Submit
                </button>
              </form>
              {submitError && (
                <p className="assignment-page__submit-error">{submitError}</p>
              )}
              {submissionsError && (
                <p className="assignment-page__submit-error" role="alert">
                  {submissionsError}
                </p>
              )}
              {submissions === null && !submissionsError && (
                <p className="assignment-page__submission-meta" role="status">
                  Loading your submission…
                </p>
              )}
              {submissions && submissions.length > 0 && (
                <div
                  ref={latestRef}
                  className="assignment-page__latest"
                  tabIndex={-1}
                  role="region"
                  aria-label="Latest submission"
                >
                  <p className="assignment-page__latest-text">
                    {submissions[0].content?.text ?? ''}
                  </p>
                  <p className="assignment-page__submission-meta">
                    Submitted {formatDueDate(submissions[0].submission_time)}
                    {isSubmissionLate(
                      submissions[0].submission_time,
                      state.assignment.due_date,
                    ) && <span className="assignment-page__late">Late</span>}
                  </p>
                  {submissions.length > 1 && (
                    <p className="assignment-page__submission-meta">
                      {earlierLabel(submissions.length - 1)}
                    </p>
                  )}
                </div>
              )}
            </section>
          )}
        </article>
      )}
    </div>
  )
}
