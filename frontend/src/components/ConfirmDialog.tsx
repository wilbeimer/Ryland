import { useEffect, useId, useRef, type KeyboardEvent } from 'react'
import './ConfirmDialog.css'

type ConfirmDialogProps = {
  title: string
  message: string
  confirmLabel?: string
  cancelLabel?: string
  busy?: boolean
  password?: string
  onPasswordChange?: (value: string) => void
  passwordError?: string | null
  onConfirm: () => void
  onCancel: () => void
}

export function ConfirmDialog({
  title,
  message,
  confirmLabel = 'Delete',
  cancelLabel = 'Cancel',
  busy = false,
  password,
  onPasswordChange,
  passwordError,
  onConfirm,
  onCancel,
}: ConfirmDialogProps) {
  const titleId = useId()
  const messageId = useId()
  const passwordId = useId()
  const errorId = useId()
  const dialogRef = useRef<HTMLDialogElement>(null)
  const cancelRef = useRef<HTMLButtonElement>(null)
  const passwordRef = useRef<HTMLInputElement>(null)
  const onCancelRef = useRef(onCancel)
  const busyRef = useRef(busy)
  const asksForPassword = onPasswordChange !== undefined
  const confirmDisabled = busy || (asksForPassword && !password?.trim())

  useEffect(() => {
    onCancelRef.current = onCancel
  }, [onCancel])

  useEffect(() => {
    busyRef.current = busy
  }, [busy])

  useEffect(() => {
    const dialog = dialogRef.current
    if (!dialog) {
      return
    }

    if (!dialog.open) {
      dialog.showModal()
    }
    if (passwordRef.current) {
      passwordRef.current.focus()
    } else {
      cancelRef.current?.focus()
    }

    function handleCancel(event: Event) {
      // Keep the dialog mounted while busy; React unmounts after onCancel.
      event.preventDefault()
      if (!busyRef.current) {
        onCancelRef.current()
      }
    }

    function handleBackdropClick(event: MouseEvent) {
      if (event.target === dialog && !busyRef.current) {
        onCancelRef.current()
      }
    }

    dialog.addEventListener('cancel', handleCancel)
    dialog.addEventListener('click', handleBackdropClick)
    return () => {
      dialog.removeEventListener('cancel', handleCancel)
      dialog.removeEventListener('click', handleBackdropClick)
      if (dialog.open) {
        dialog.close()
      }
    }
  }, [])

  function handlePasswordKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key !== 'Enter' || confirmDisabled) {
      return
    }
    event.preventDefault()
    onConfirm()
  }

  return (
    <dialog
      ref={dialogRef}
      className="confirm-dialog"
      role="alertdialog"
      aria-labelledby={titleId}
      aria-describedby={passwordError ? `${messageId} ${errorId}` : messageId}
    >
      <h2 id={titleId} className="confirm-dialog__title">
        {title}
      </h2>
      <p id={messageId} className="confirm-dialog__message">
        {message}
      </p>
      {asksForPassword && (
        <div className="confirm-dialog__field">
          <label className="confirm-dialog__label" htmlFor={passwordId}>
            Password
          </label>
          <input
            ref={passwordRef}
            id={passwordId}
            className="confirm-dialog__input"
            type="password"
            name="password"
            autoComplete="current-password"
            value={password ?? ''}
            disabled={busy}
            aria-invalid={passwordError ? true : undefined}
            aria-describedby={passwordError ? errorId : undefined}
            onChange={(event) => onPasswordChange(event.target.value)}
            onKeyDown={handlePasswordKeyDown}
          />
        </div>
      )}
      {passwordError && (
        <p id={errorId} className="confirm-dialog__error" role="alert">
          {passwordError}
        </p>
      )}
      <div className="confirm-dialog__actions">
        <button
          ref={cancelRef}
          type="button"
          className="confirm-dialog__cancel"
          disabled={busy}
          onClick={onCancel}
        >
          {cancelLabel}
        </button>
        <button
          type="button"
          className="confirm-dialog__confirm"
          disabled={confirmDisabled}
          aria-busy={busy || undefined}
          onClick={onConfirm}
        >
          {busy ? 'Deleting…' : confirmLabel}
        </button>
      </div>
    </dialog>
  )
}
