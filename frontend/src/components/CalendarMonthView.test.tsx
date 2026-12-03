import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { CalendarMonthView } from './CalendarMonthView'

describe('CalendarMonthView', () => {
  it('places coursework on the due day with course color accent', () => {
    const today = new Date()
    const year = today.getFullYear()
    const month = today.getMonth()
    const title = new Date(year, month, 1).toLocaleDateString(undefined, {
      month: 'long',
      year: 'numeric',
    })
    const due = new Date(year, month, 4, 12, 0, 0).toISOString()
    const earlier = new Date(year, month - 1, 4, 12, 0, 0).toISOString()

    render(
      <CalendarMonthView
        weeks={[
          {
            start_date: '2026-03-02',
            end_date: '2026-03-08',
            assignments: [
              {
                id: 'earlier',
                type: 'text',
                name: 'Earlier essay',
                description: 'Write',
                rubric: {},
                due_date: earlier,
                course_id: 'c1',
                course_name: 'Algebra',
                course_color: '#e5446d',
              },
              {
                id: 'a1',
                type: 'text',
                name: 'Alg essay',
                description: 'Write',
                rubric: {},
                due_date: due,
                course_id: 'c1',
                course_name: 'Algebra',
                course_color: '#e5446d',
              },
            ],
          },
        ]}
      />,
    )

    expect(screen.getByRole('heading', { name: title })).toBeInTheDocument()
    expect(screen.queryByText('Earlier essay')).not.toBeInTheDocument()
    expect(screen.getByText('Alg essay')).toBeInTheDocument()
    expect(screen.getByText('Algebra')).toBeInTheDocument()
    const item = screen.getByText('Alg essay').closest('.calendar-month__item')
    expect(item).toHaveStyle({
      ['--assignment-course-color' as string]: '#e5446d',
    })
  })
})
