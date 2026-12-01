import { useId, useState, type FormEvent } from 'react'
import { ApiError, resetPassword } from '../api'
import './AuthPages.css'

type ResetPasswordPageProps = {
  onReset: () => void
  onSignIn: () => void
}

function readResetToken(): string | null {
  try {
    return new URLSearchParams(window.location.search).get('token')
  } catch {
    return null
  }
}

export function ResetPasswordPage({ onReset, onSignIn }: ResetPasswordPageProps) {
  const passwordId = useId()
  const token = readResetToken()
  const [password, setPassword] = useState('')
  const [error, setError] = useState<string | null>(
    token ? null : 'This reset link is missing a token.',
  )
  const [submitting, setSubmitting] = useState(false)

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!token) {
      return
    }
    setError(null)
    setSubmitting(true)
    try {
      await resetPassword(token, password)
      onReset()
    } catch (caught) {
      const text =
        caught instanceof ApiError
          ? caught.detail
          : caught instanceof Error
            ? caught.message
            : 'Could not reset the password'
      setError(text)
      setSubmitting(false)
    }
  }

  return (
    <div className="auth-page">
      <h1 className="auth-page__title">Reset password</h1>
      {token ? (
        <>
          <p className="auth-page__note">Choose a new password.</p>
          <form className="auth-page__form" onSubmit={handleSubmit}>
            <div className="auth-page__field">
              <label className="auth-page__label" htmlFor={passwordId}>
                New password
              </label>
              <input
                id={passwordId}
                className="auth-page__input"
                name="password"
                type="password"
                autoComplete="new-password"
                required
                minLength={8}
                maxLength={128}
                value={password}
                onChange={(event) => setPassword(event.target.value)}
              />
            </div>
            {error && (
              <p className="auth-page__error" role="alert">
                {error}
              </p>
            )}
            <button
              className="auth-page__submit"
              type="submit"
              disabled={submitting}
            >
              {submitting ? 'Updating…' : 'Update password'}
            </button>
          </form>
        </>
      ) : (
        <p className="auth-page__error" role="alert">
          {error}
        </p>
      )}
      <p className="auth-page__switch">
        <button type="button" className="auth-page__link" onClick={onSignIn}>
          Sign in
        </button>
      </p>
    </div>
  )
}
