import { render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { mockApi } from '../test/mockFetch'
import { CourseResourcesPage } from './CourseResourcesPage'

const COURSE = {
  id: 'course-1',
  name: 'Intro to Algorithms',
  description: 'Sorting and graphs.',
  color: '#e5446d',
  start_date: '2026-01-05',
}

describe('CourseResourcesPage', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it('lists usable resources grouped by week with assignment names', async () => {
    mockApi([
      (url) =>
        url.pathname === `/api/courses/${COURSE.id}/resources`
          ? {
              body: [
                {
                  week_number: 1,
                  assignments: [
                    {
                      id: 'asg-1',
                      name: 'Big-O Warmup',
                      resources: [
                        {
                          id: 'res-1',
                          title: 'Asymptotic notation notes',
                          type: 'article',
                          url: 'https://example.com/bigo',
                        },
                      ],
                    },
                  ],
                },
              ],
            }
          : null,
    ])

    render(
      <CourseResourcesPage course={COURSE} onBack={() => undefined} />,
    )

    expect(
      await screen.findByRole('heading', { name: 'Intro to Algorithms' }),
    ).toBeInTheDocument()
    expect(
      screen.getByRole('heading', { name: 'Week 1' }),
    ).toBeInTheDocument()
    expect(screen.getByText('Big-O Warmup')).toBeInTheDocument()
    const link = screen.getByRole('link', {
      name: 'Asymptotic notation notes',
    })
    expect(link).toHaveAttribute('href', 'https://example.com/bigo')
    expect(screen.getByText('article')).toBeInTheDocument()
  })

  it('shows an empty state when the course has no usable resources', async () => {
    mockApi([
      (url) =>
        url.pathname === `/api/courses/${COURSE.id}/resources`
          ? { body: [] }
          : null,
    ])

    render(
      <CourseResourcesPage course={COURSE} onBack={() => undefined} />,
    )

    expect(
      await screen.findByText('No resources for this course yet.'),
    ).toBeInTheDocument()
  })
})
