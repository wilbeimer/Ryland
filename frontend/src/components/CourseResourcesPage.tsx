import { useEffect, useRef, useState } from 'react'
import {
  fetchCourseResources,
  type Course,
  type CourseResourceWeek,
} from '../api'
import './CourseResourcesPage.css'

type CourseResourcesPageProps = {
  course: Course
  onBack: () => void
}

type LoadState =
  | { status: 'loading' }
  | { status: 'error'; message: string }
  | { status: 'ready'; weeks: CourseResourceWeek[] }

export function CourseResourcesPage({
  course,
  onBack,
}: CourseResourcesPageProps) {
  const [state, setState] = useState<LoadState>({ status: 'loading' })
  const [retryToken, setRetryToken] = useState(0)
  const titleRef = useRef<HTMLHeadingElement>(null)

  useEffect(() => {
    titleRef.current?.focus()
  }, [course.id])

  useEffect(() => {
    let cancelled = false

    fetchCourseResources(course.id)
      .then((weeks) => {
        if (!cancelled) {
          setState({ status: 'ready', weeks })
        }
      })
      .catch((error: unknown) => {
        if (!cancelled) {
          const message =
            error instanceof Error
              ? error.message
              : 'Failed to load course resources'
          setState({ status: 'error', message })
        }
      })

    return () => {
      cancelled = true
    }
  }, [course.id, retryToken])

  return (
    <div className="course-resources">
      <button type="button" className="course-resources__back" onClick={onBack}>
        Back
      </button>
      <h1 ref={titleRef} className="course-resources__title" tabIndex={-1}>
        {course.name}
      </h1>
      <p className="course-resources__subtitle">Resources</p>

      {state.status === 'loading' && (
        <p className="course-resources__status" role="status">
          Loading resources…
        </p>
      )}

      {state.status === 'error' && (
        <div className="course-resources__error" role="alert">
          <p className="course-resources__status course-resources__status--error">
            {state.message}
          </p>
          <button
            type="button"
            className="course-resources__retry"
            onClick={() => {
              setState({ status: 'loading' })
              setRetryToken((token) => token + 1)
            }}
          >
            Retry
          </button>
        </div>
      )}

      {state.status === 'ready' && state.weeks.length === 0 && (
        <p className="course-resources__status">
          No resources for this course yet.
        </p>
      )}

      {state.status === 'ready' &&
        state.weeks.map((week) => (
          <section
            key={week.week_number}
            className="course-resources__week"
            aria-labelledby={`course-resources-week-${week.week_number}`}
          >
            <h2
              id={`course-resources-week-${week.week_number}`}
              className="course-resources__week-title"
            >
              Week {week.week_number}
            </h2>
            {week.assignments.map((assignment) => (
              <div
                key={assignment.id}
                className="course-resources__assignment"
              >
                <h3 className="course-resources__assignment-name">
                  {assignment.name}
                </h3>
                <ul className="course-resources__list">
                  {assignment.resources.map((resource) => (
                    <li key={resource.id} className="course-resources__item">
                      <a
                        className="course-resources__link"
                        href={resource.url}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        {resource.title}
                      </a>
                      <span className="course-resources__type">
                        {resource.type}
                      </span>
                    </li>
                  ))}
                </ul>
              </div>
            ))}
          </section>
        ))}
    </div>
  )
}
