import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { deleteAccount, signOut } from '../api'
import { mockApi } from '../test/mockFetch'
import { AssignmentPage } from './AssignmentPage'

describe('AssignmentPage', () => {
  afterEach(() => {
    localStorage.clear()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it('shows title, course color, due date, and instructions', async () => {
    mockApi([
      (url) =>
        url.pathname === '/api/assignments/a1'
          ? {
              body: {
                id: 'a1',
                type: 'text',
                name: 'Alg essay',
                description: 'Write a short proof.',
                rubric: {},
                due_date: '2026-03-04T23:59:00-05:00',
                course_id: 'c1',
                course_name: 'Algebra',
                course_color: '#e5446d',
              },
            }
          : null,
      (url) =>
        url.pathname === '/api/assignments/a1/submissions'
          ? { body: [] }
          : null,
    ])

    render(<AssignmentPage assignmentId="a1" onBack={() => undefined} />)

    await waitFor(() => {
      expect(
        screen.getByRole('heading', { name: 'Alg essay' }),
      ).toBeInTheDocument()
    })
    expect(screen.getByText('Algebra')).toBeInTheDocument()
    expect(screen.getByText('Write a short proof.')).toBeInTheDocument()
    expect(screen.getByText(/Due /)).toBeInTheDocument()
    const body = screen.getByRole('heading', { name: 'Alg essay' }).closest(
      '.assignment-page__body',
    )
    expect(body).toHaveStyle({
      ['--assignment-course-color' as string]: '#e5446d',
    })
    expect(
      screen.getByRole('heading', { name: 'Your submission' }),
    ).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Submit' })).toBeDisabled()
  })

  it('shows the latest submission and a count of earlier ones', async () => {
    const posted: string[] = []
    let lists = 0
    mockApi([
      (url) =>
        url.pathname === '/api/assignments/a1'
          ? {
              body: {
                id: 'a1',
                type: 'text',
                name: 'Alg essay',
                description: 'Write a short proof.',
                rubric: {},
                due_date: '2026-03-04T23:59:00-05:00',
                course_id: 'c1',
                course_name: 'Algebra',
                course_color: '#e5446d',
              },
            }
          : null,
      (url, init) => {
        if (url.pathname !== '/api/assignments/a1/submissions') {
          return null
        }
        if (init?.method === 'POST') {
          const text = JSON.parse(String(init.body)).text as string
          posted.push(text)
          return {
            status: 201,
            body: {
              id: 's2',
              assignment_id: 'a1',
              submission_time: '2026-03-05T18:00:00Z',
              content: { text },
              grade: null,
            },
          }
        }
        lists += 1
        if (lists === 1) {
          return { body: [] }
        }
        return {
          body: [
            {
              id: 's2',
              assignment_id: 'a1',
              submission_time: '2026-03-05T18:00:00Z',
              content: { text: 'A short proof.' },
              grade: null,
            },
            {
              id: 's1',
              assignment_id: 'a1',
              submission_time: '2026-03-04T18:00:00Z',
              content: { text: 'older draft' },
              grade: null,
            },
          ],
        }
      },
    ])

    const user = userEvent.setup()
    render(<AssignmentPage assignmentId="a1" onBack={() => undefined} />)

    const field = await screen.findByRole('textbox', {
      name: 'Your submission',
    })
    await waitFor(() => {
      expect(
        screen.queryByText('Loading your submission…'),
      ).not.toBeInTheDocument()
    })
    await user.type(field, 'A short proof.')
    await user.click(screen.getByRole('button', { name: 'Submit' }))

    expect(await screen.findByText('A short proof.')).toBeInTheDocument()
    expect(
      screen.getByRole('region', { name: 'Latest submission' }),
    ).toHaveFocus()
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent('Submission saved')
    })
    expect(screen.getByText(/Submitted /)).toBeInTheDocument()
    expect(screen.getByText('Late')).toBeInTheDocument()
    expect(screen.getByText('1 earlier submission')).toBeInTheDocument()
    expect(localStorage.getItem('ryland-submission-draft:a1')).toBeNull()
    expect(posted).toEqual(['A short proof.'])
    expect(field).toHaveValue('')
  })

  it('announces a failed submit and keeps the draft', async () => {
    mockApi([
      (url) =>
        url.pathname === '/api/assignments/a1'
          ? {
              body: {
                id: 'a1',
                type: 'text',
                name: 'Alg essay',
                description: 'Write a short proof.',
                rubric: {},
                due_date: '2026-03-04T23:59:00-05:00',
                course_id: 'c1',
                course_name: 'Algebra',
                course_color: '#e5446d',
              },
            }
          : null,
      (url, init) => {
        if (url.pathname !== '/api/assignments/a1/submissions') {
          return null
        }
        if (init?.method === 'POST') {
          return { status: 500, body: { detail: 'Could not save' } }
        }
        return { body: [] }
      },
    ])

    const user = userEvent.setup()
    render(<AssignmentPage assignmentId="a1" onBack={() => undefined} />)

    const field = await screen.findByRole('textbox', {
      name: 'Your submission',
    })
    await waitFor(() => {
      expect(
        screen.queryByText('Loading your submission…'),
      ).not.toBeInTheDocument()
    })
    await user.type(field, 'A short proof.')
    await user.click(screen.getByRole('button', { name: 'Submit' }))

    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent('Could not save')
    })
    expect(field).toHaveValue('A short proof.')
    expect(localStorage.getItem('ryland-submission-draft:a1')).toBe(
      'A short proof.',
    )
  })

  it('clears saved drafts on sign-out and account delete', async () => {
    localStorage.setItem('ryland-submission-draft:a1', 'one')
    localStorage.setItem('ryland-submission-draft:a2', 'two')
    localStorage.setItem('ryland-auth-token', 'token')
    mockApi([() => ({ empty: true, status: 204 })])

    await signOut()

    expect(localStorage.getItem('ryland-submission-draft:a1')).toBeNull()
    expect(localStorage.getItem('ryland-submission-draft:a2')).toBeNull()
    expect(localStorage.getItem('ryland-auth-token')).toBeNull()

    localStorage.setItem('ryland-submission-draft:a1', 'kept until delete')
    localStorage.setItem('ryland-auth-token', 'token')
    mockApi([() => ({ empty: true, status: 204 })])

    await deleteAccount('password')

    expect(localStorage.getItem('ryland-submission-draft:a1')).toBeNull()
    expect(localStorage.getItem('ryland-auth-token')).toBeNull()
  })
})
