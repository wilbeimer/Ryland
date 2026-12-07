import { useEffect, useState } from 'react'
import {
  ApiError,
  fetchPendingResources,
  reviewPendingResource,
  type PendingResource,
} from '../api'
import './SettingsPage.css'

export function AdminResourcesPage() {
  const [resources, setResources] = useState<PendingResource[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busyId, setBusyId] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    fetchPendingResources()
      .then((rows) => {
        if (!cancelled) {
          setResources(rows)
        }
      })
      .catch((caught: unknown) => {
        if (!cancelled) {
          const message =
            caught instanceof ApiError
              ? caught.detail
              : caught instanceof Error
                ? caught.message
                : 'Failed to load pending resources'
          setError(message)
          setResources([])
        }
      })
    return () => {
      cancelled = true
    }
  }, [])

  async function decide(id: string, decision: 'approve' | 'reject') {
    setBusyId(id)
    setError(null)
    try {
      await reviewPendingResource(id, decision)
      setResources((current) => current?.filter((item) => item.id !== id) ?? [])
    } catch (caught: unknown) {
      const message =
        caught instanceof ApiError
          ? caught.detail
          : caught instanceof Error
            ? caught.message
            : 'Could not update that resource'
      setError(message)
    } finally {
      setBusyId(null)
    }
  }

  return (
    <div className="settings-page">
      {resources === null && (
        <p className="settings-page__note" role="status">
          Loading pending resources…
        </p>
      )}
      {error && (
        <p className="settings-page__note" role="alert">
          {error}
        </p>
      )}
      {resources !== null && resources.length === 0 && !error && (
        <p className="settings-page__note">No resources waiting for review.</p>
      )}
      {resources?.map((resource) => (
        <section key={resource.id} className="settings-page__section">
          <h2 className="settings-page__heading">{resource.title}</h2>
          <p className="settings-page__hint">
            {resource.type} · {resource.topics.join(', ') || 'No topics'}
          </p>
          {resource.assignment_name && (
            <p className="settings-page__hint">
              For {resource.course_name ? `${resource.course_name}: ` : ''}
              {resource.assignment_name}
            </p>
          )}
          <a
            href={resource.url}
            target="_blank"
            rel="noopener noreferrer"
          >
            {resource.url}
          </a>
          <div>
            <button
              type="button"
              className="settings-page__button"
              disabled={busyId === resource.id}
              onClick={() => decide(resource.id, 'approve')}
            >
              Approve
            </button>{' '}
            <button
              type="button"
              className="settings-page__button settings-page__button--danger"
              disabled={busyId === resource.id}
              onClick={() => decide(resource.id, 'reject')}
            >
              Reject
            </button>
          </div>
        </section>
      ))}
    </div>
  )
}
