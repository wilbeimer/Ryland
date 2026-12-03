import { useId, useState, type FormEvent } from 'react'
import { ApiError, requestPasswordReset } from '../api'
import './AuthPages.css'

type ForgotPasswordPageProps = {
  onSignIn: () => void
}

export function ForgotPasswordPage({ onSignIn }: ForgotPasswordPageProps) {
  const emailId = useId()
  const [email, setEmail] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [message, setMessage] = useState<string | null>(null)
  const [submitting, setSubmitting] = useState(false)

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setError(null)
    setSubmitting(true)
    try {
      const detail = await requestPasswordReset(email.trim())
      setMessage(detail)
    } catch (caught) {
      const text =
        caught instanceof ApiError
          ? caught.detail
          : caught instanceof Error
            ? caught.message
            : 'Could not send a reset email'
      setError(text)
      setSubmitting(false)
    }
  }

  return (
    <div className="auth-page">
      <h1 className="auth-page__title">Forgot password</h1>
      {message ? (
        <>
          <p className="auth-page__success" role="status">
            {message}
          </p>
          <p className="auth-page__note">
            When email is not configured, the reset link is printed in the API
            server console. The message includes your username.
          </p>
          <p className="auth-page__switch">
            <button type="button" className="auth-page__link" onClick={onSignIn}>
              Sign in
            </button>
          </p>
        </>
      ) : (
        <>
          <p className="auth-page__note">Enter the email on your account.</p>
          <form className="auth-page__form" onSubmit={handleSubmit}>
            <div className="auth-page__field">
              <label className="auth-page__label" htmlFor={emailId}>
                Email
              </label>
              <input
                id={emailId}
                className="auth-page__input"
                name="email"
                type="email"
                autoComplete="email"
                required
                value={email}
                onChange={(event) => setEmail(event.target.value)}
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
              {submitting ? 'Sending…' : 'Send reset link'}
            </button>
          </form>
          <p className="auth-page__switch">
            <button type="button" className="auth-page__link" onClick={onSignIn}>
              Sign in
            </button>
          </p>
        </>
      )}
    </div>
  )
}
